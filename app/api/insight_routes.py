"""Phase 1 insight APIs: spend summaries, shot templates, and edit audit."""

from __future__ import annotations

from collections import Counter

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ..config import Settings, get_settings
from ..db import get_db
from ..models import Job, Project, PromptProject, Shot, ShotEditEvent, ShotTemplate
from ..schemas import (
    CostEstimateRequest,
    PromptPlan,
    ShotTemplateApply,
    ShotTemplateSave,
)
from ..serializers import prompt_project_payload
from ..services import cost, prompt_versions, quality
from ..services import shot_templates as template_service

router = APIRouter()


def _prompt_plan(project: PromptProject) -> PromptPlan:
    """Parse a completed prompt plan or map missing/corrupt data to HTTP errors."""
    if project.status != "done" or not project.plan_json:
        raise HTTPException(status_code=409, detail="提示词方案尚未生成完成")
    try:
        return PromptPlan.model_validate(project.plan_json)
    except Exception as exc:
        raise HTTPException(status_code=500, detail="提示词方案数据损坏") from exc


@router.get("/api/projects/{project_id}/cost")
def project_cost(project_id: str, db: Session = Depends(get_db)) -> dict:
    """Return the latest analysis job's usage metrics and estimated cost."""
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    # 取该项目最新一次分析任务（创建时间倒序第一条）
    job = db.scalar(
        select(Job)
        .where(Job.project_id == project_id)
        .order_by(Job.created_at.desc())
        .limit(1)
    )
    # 无任务或任务未记录指标时按空指标计价
    metrics = (job.metrics if job else {}) or {}
    settings: Settings = get_settings()
    return {
        "project_id": project_id,
        "job_id": job.id if job else None,
        "metrics": metrics,
        "cost": cost.estimate_usage(metrics, settings),
    }


@router.get("/api/prompt-projects/{project_id}/cost")
def prompt_project_cost(project_id: str, db: Session = Depends(get_db)) -> dict:
    """Return prompt-generation usage metrics and estimated cost."""
    project = db.get(PromptProject, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="提示词项目不存在")
    metrics = project.metrics or {}
    settings: Settings = get_settings()
    return {
        "project_id": project_id,
        "metrics": metrics,
        "cost": cost.estimate_usage(metrics, settings),
    }


@router.post(
    "/api/projects/estimate-cost",
    summary="预估视频分析成本",
    description=(
        "按视频时长、镜头数和配置的 token 单价粗估视觉分析成本。"
        "不包含 ASR 与真实视频生成费用，结果不代表供应商账单。"
    ),
)
def estimate_project_cost(payload: CostEstimateRequest) -> dict:
    """Estimate analysis cost from video duration, shot count, and configured prices."""
    return cost.estimate_project_cost(
        payload.video_duration,
        payload.estimated_shots,
        get_settings(),
    )


@router.get(
    "/api/insights/quality",
    summary="分析质量仪表盘",
    description=(
        "聚合窗口内活跃项目的镜头修正率、来源判定修正、字段修正频率、"
        "分析耗时和 token 消耗。指标基于人工编辑事件，不等同于模型真实准确率。"
    ),
)
def quality_dashboard(
    days: int = Query(default=30, ge=7, le=90),
    db: Session = Depends(get_db),
) -> dict:
    """Aggregate edit rates, correction fields, latency, and spend for a time window."""
    # days 为聚合时间窗口（7~90 天，默认 30），聚合逻辑在服务层完成
    return quality.build_quality_dashboard(db, days=days)


@router.get("/api/projects/{project_id}/edit-events")
def list_edit_events(
    project_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
) -> list[dict]:
    """List manual and timeline edit events for one project, newest-first."""
    if db.get(Project, project_id) is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    # 按创建时间倒序，id 作次序键保证同一秒内事件顺序稳定；limit 截断返回条数
    events = db.scalars(
        select(ShotEditEvent)
        .where(ShotEditEvent.project_id == project_id)
        .order_by(ShotEditEvent.created_at.desc(), ShotEditEvent.id.desc())
        .limit(limit)
    ).all()
    # 展平为前端字典，changes 为字段级修改差异
    return [
        {
            "id": event.id,
            "shot_id": event.shot_id,
            "shot_index": event.shot_index,
            "source": event.source,
            "changes": event.changes or {},
            "created_at": event.created_at.isoformat()
            if event.created_at
            else None,
        }
        for event in events
    ]


@router.post(
    "/api/projects/{project_id}/shots/{shot_id}/save-template",
    status_code=201,
)
def save_shot_template(
    project_id: str,
    shot_id: int,
    payload: ShotTemplateSave,
    db: Session = Depends(get_db),
) -> dict:
    """Create a reusable shot template from an existing analyzed shot."""
    # 镜头必须属于该项目，防止跨项目保存
    shot = db.scalar(
        select(Shot).where(
            Shot.id == shot_id,
            Shot.project_id == project_id,
        )
    )
    if shot is None:
        raise HTTPException(status_code=404, detail="镜头不存在")
    # 由镜头分析结果加用户填写的元数据构建模板行并入库
    template = template_service.template_from_shot(shot, payload)
    db.add(template)
    db.commit()
    # 提交后重取，拿回数据库端生成的默认字段
    db.refresh(template)
    return template_service.template_payload(template)


@router.get("/api/shot-templates")
def list_shot_templates(
    search: str = "",
    category: str = "",
    tags: list[str] | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
) -> list[dict]:
    """Search templates by category, all requested tags, and free-text fields."""
    # 模板量级有限：最多取最近 1000 条，筛选在内存中完成
    templates = db.scalars(
        select(ShotTemplate).order_by(ShotTemplate.created_at.desc()).limit(1000)
    ).all()
    # 检索条件统一 casefold，搜索与筛选均不区分大小写
    query = search.strip().casefold()
    selected_category = category.strip().casefold()
    # tags 参数支持逗号分隔多值：拆分、去空白、归一化去重
    raw_tags = [
        item.strip()
        for value in (tags or [])
        for item in str(value).split(",")
        if item.strip()
    ]
    selected_tags = {
        item.casefold() for item in template_service.normalize_tags(raw_tags)
    }
    result: list[dict] = []
    for template in templates:
        # 类别不匹配则跳过
        if selected_category and template.category.casefold() != selected_category:
            continue
        template_tags = {
            str(tag).strip().casefold() for tag in (template.tags or []) if str(tag).strip()
        }
        # 标签为 AND 语义：须包含所选的全部标签
        if selected_tags and not selected_tags.issubset(template_tags):
            continue
        # 关键词在全部文本字段拼接后做包含匹配
        if query:
            haystack = " ".join(
                [
                    template.name,
                    template.description,
                    template.category,
                    template.shot_type,
                    template.camera_movement,
                    template.lighting,
                    template.visual_style,
                    template.prompt_template,
                    template.negative_prompt,
                    template.remake_notes,
                    " ".join(template.tags or []),
                ]
            ).casefold()
            if query not in haystack:
                continue
        result.append(template_service.template_payload(template))
        # 收满 limit 条即提前退出，避免无谓遍历
        if len(result) >= limit:
            break
    return result


@router.get("/api/shot-templates/facets")
def shot_template_facets(db: Session = Depends(get_db)) -> dict:
    """Return template counts grouped by category and tag for filter controls."""
    # 全量读出后内存聚合：类别缺失归入“自定义”，空白标签忽略
    templates = db.scalars(select(ShotTemplate)).all()
    categories: Counter[str] = Counter()
    tags: Counter[str] = Counter()
    for template in templates:
        categories[template.category or "自定义"] += 1
        for tag in template.tags or []:
            normalized = str(tag).strip()
            if normalized:
                tags[normalized] += 1
    # 分面排序：数量降序，同数量按名称不区分大小写升序
    return {
        "total": len(templates),
        "categories": [
            {"value": value, "count": count}
            for value, count in sorted(
                categories.items(), key=lambda item: (-item[1], item[0].casefold())
            )
        ],
        "tags": [
            {"value": value, "count": count}
            for value, count in sorted(
                tags.items(), key=lambda item: (-item[1], item[0].casefold())
            )
        ],
    }


@router.delete("/api/shot-templates/{template_id}")
def delete_shot_template(template_id: int, db: Session = Depends(get_db)) -> dict:
    """Delete a reusable shot template."""
    template = db.get(ShotTemplate, template_id)
    if template is None:
        raise HTTPException(status_code=404, detail="模板不存在")
    db.delete(template)
    db.commit()
    return {"deleted": template_id}


@router.post("/api/prompt-projects/{project_id}/apply-template")
def apply_shot_template(
    project_id: str,
    payload: ShotTemplateApply,
    db: Session = Depends(get_db),
) -> dict:
    """Apply a template to a prompt shot, merge warnings, and snapshot the plan."""
    project = db.scalar(
        select(PromptProject)
        .options(selectinload(PromptProject.versions))
        .where(PromptProject.id == project_id)
    )
    if project is None:
        raise HTTPException(status_code=404, detail="提示词项目不存在")
    plan = _prompt_plan(project)
    template = db.get(ShotTemplate, payload.template_id)
    if template is None:
        raise HTTPException(status_code=404, detail="模板不存在")
    # 只应用用户在 payload 中勾选的字段，返回需要展示给用户的冲突警告
    warnings = template_service.apply_template(plan, template, payload)
    # 警告与方案已有警告合并去重后写入方案
    plan.warnings = list(dict.fromkeys([*(plan.warnings or []), *warnings]))
    project.plan_json = plan.model_dump(mode="json")
    # 模板应用也生成版本快照（来源 template_apply），与本次提交一并落库
    prompt_versions.create_prompt_version(db, project, "template_apply")
    db.commit()
    db.refresh(project)
    return prompt_project_payload(project, include_plan=True)
