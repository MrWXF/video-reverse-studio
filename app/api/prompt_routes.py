"""HTTP endpoints for prompt projects, versions, reviews, exports, and shares."""

import copy
import json
import secrets
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from ..config import get_settings
from ..db import get_db
from ..models import (
    DeliveryReview,
    GenerationJob,
    Project,
    PromptProject,
    PromptShare,
    PromptVersion,
)
from ..observability import current_request_id
from ..schemas import EntityBible, PromptBrief, PromptPlan, PromptShotUpdate, ShareCreate
from ..serializers import (
    prompt_project_payload,
    review_payload,
    share_payload,
)
from ..services import (
    capacity,
    comparison,
    delivery_zip,
    model_profiles,
    prompt_export,
    prompt_generation,
    prompt_versions,
    qr_codes,
    sse,
    task_queue,
    uploads,
    version_comparison,
)
from ..services.reference import build_reference_context

router = APIRouter()
REVIEW_SUFFIXES = uploads.VIDEO_SUFFIXES


def _get_project(db: Session, project_id: str) -> PromptProject:
    """Load a prompt project or raise a 404 for the API caller."""
    project = db.get(PromptProject, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="提示词项目不存在")
    return project


def _get_done_plan(project: PromptProject) -> PromptPlan:
    """Parse the completed plan or raise a conflict when it is unavailable or corrupt."""
    if project.status != "done" or not project.plan_json:
        raise HTTPException(status_code=409, detail="提示词方案尚未生成完成")
    try:
        return PromptPlan.model_validate(project.plan_json)
    except Exception as exc:
        raise HTTPException(status_code=500, detail="提示词方案数据损坏") from exc


@router.post(
    "/api/prompt-projects",
    status_code=201,
    summary="创建提示词生成项目",
    description=(
        "根据创意简报生成逐镜视频提示词，可关联已完成的逆向项目作为风格或结构参考。"
    ),
    responses={
        201: {"description": "提示词项目已创建并开始生成"},
        409: {"description": "参考项目尚未完成分析"},
        503: {"description": "当前并发任务已达上限"},
    },
)
def create_prompt_project(
    brief: PromptBrief,
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
) -> dict:
    """Snapshot the brief and optional reference, then queue prompt generation."""
    settings = get_settings()
    # 先抢占 prompt 类型并发配额，满载直接 503，不落库
    if not capacity.reserve("prompt", settings.max_active_jobs):
        raise HTTPException(status_code=503, detail="当前生成任务已达并发上限，请稍后重试")
    # 标记任务是否已成功移交后台；未移交时 finally 才归还配额
    handed_off = False
    try:
        # 解析可选参考项目：必须存在且已完成分析（含镜头）才允许引用
        reference = None
        if brief.reference_project_id:
            source = db.scalar(
                select(Project)
                .options(selectinload(Project.shots))
                .where(Project.id == brief.reference_project_id)
            )
            if source is None:
                raise HTTPException(status_code=404, detail="参考项目不存在")
            if source.status != "done" or not source.shots:
                raise HTTPException(status_code=409, detail="参考项目尚未完成分析")
            reference = build_reference_context(source, brief.reference_mode)

        # 建项目行：参考上下文/实体圣经/简报全部固化为 JSON 快照，之后源项目变化不影响本项目
        project = PromptProject(
            id=str(uuid.uuid4()),
            title=uploads.clean_text(brief.title, default=brief.idea[:60], limit=200),
            source_project_id=brief.reference_project_id,
            reference_mode=brief.reference_mode,
            reference_snapshot_json=reference.model_dump(mode="json") if reference else {},
            entity_bible_json=brief.entity_bible.model_dump(mode="json"),
            brief_json=brief.model_dump(mode="json"),
            status="queued",
            step="queued",
        )
        db.add(project)
        db.commit()
        # 先提交 queued 状态再登记任务，交给 BackgroundTasks 在响应返回后执行
        task = task_queue.enqueue(
            db,
            "prompt",
            project.id,
            request_id=current_request_id(),
        )
        task_queue.schedule(background, db, task)
        handed_off = True
        return {"prompt_project_id": project.id, "status": "queued"}
    finally:
        # 中途失败（404/409 等）说明任务未移交，归还并发配额
        if not handed_off:
            capacity.release_job("prompt")


@router.patch("/api/prompt-projects/{project_id}/shots/{shot_index}")
def update_prompt_shot(
    project_id: str,
    shot_index: int,
    update: PromptShotUpdate,
    db: Session = Depends(get_db),
) -> dict:
    """Patch one prompt shot, preserve locked fields, and create a version snapshot."""
    project = _get_project(db, project_id)
    plan = _get_done_plan(project)
    # 在方案中按镜头序号定位目标镜头，找不到即视为越界
    shot = next((item for item in plan.shots if item.index == shot_index), None)
    if shot is None:
        raise HTTPException(status_code=404, detail="镜头不存在")

    # exclude_unset：只覆盖用户本次显式提交的字段，避免误清空未传字段
    changes = update.model_dump(exclude_unset=True)
    # 锁定字段单独取出，不参与普通字段覆盖
    locked_fields = changes.pop("locked_fields", None)
    for field, value in changes.items():
        setattr(shot, field, value)
    # 锁定字段需经服务层清洗后再写入
    if locked_fields is not None:
        shot.locked_fields = prompt_generation._clean_locked_fields(locked_fields)
    # 回写整个方案 JSON，并以 shot_edit 为来源落版本快照（与本次提交一并持久化）
    project.plan_json = plan.model_dump(mode="json")
    prompt_versions.create_prompt_version(db, project, "shot_edit")
    db.commit()
    return prompt_project_payload(project, include_plan=True)


@router.post("/api/prompt-projects/{project_id}/shots/{shot_index}/regenerate")
def regenerate_prompt_shot(
    project_id: str,
    shot_index: int,
    db: Session = Depends(get_db),
) -> dict:
    """Regenerate one shot synchronously while preserving timing and locked fields."""
    project = _get_project(db, project_id)
    _get_done_plan(project)
    # 请求内同步重生成单个镜头：服务层保留时长与锁定字段，返回新方案和用量指标
    try:
        plan, metrics = prompt_generation.regenerate_prompt_shot(
            project, shot_index, get_settings()
        )
    except ValueError as exc:
        # 服务层用 ValueError 表示镜头不存在等输入问题，映射为 404
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    # 回写新方案与用量指标，并以 shot_regenerate 为来源落版本快照
    project.plan_json = plan.model_dump(mode="json")
    project.metrics = metrics
    prompt_versions.create_prompt_version(db, project, "shot_regenerate")
    db.commit()
    return prompt_project_payload(project, include_plan=True)


@router.get("/api/prompt-projects/{project_id}/versions")
def list_prompt_versions(project_id: str, db: Session = Depends(get_db)) -> list[dict]:
    """List immutable prompt-plan snapshots newest-first."""
    _get_project(db, project_id)
    versions = db.scalars(
        select(PromptVersion)
        .where(PromptVersion.prompt_project_id == project_id)
        .order_by(PromptVersion.version.desc())
    ).all()
    return [prompt_versions.version_payload(version) for version in versions]


@router.get(
    "/api/prompt-projects/{project_id}/versions/compare",
    summary="对比两个提示词版本",
    description="按镜头序号比较两个版本快照，返回字段变化、镜头差异和方案级变化。",
)
def compare_prompt_versions(
    project_id: str,
    left_id: str,
    right_id: str,
    db: Session = Depends(get_db),
) -> dict:
    """Compare two snapshots from the same project by shot and field changes."""
    _get_project(db, project_id)
    if left_id == right_id:
        raise HTTPException(status_code=400, detail="请选择两个不同的版本进行对比")
    # 一次查询取回两个版本，并限定属于本项目，防止跨项目 ID 越权对比
    versions = {
        version.id: version
        for version in db.scalars(
            select(PromptVersion).where(
                PromptVersion.id.in_([left_id, right_id]),
                PromptVersion.prompt_project_id == project_id,
            )
        ).all()
    }
    left = versions.get(left_id)
    right = versions.get(right_id)
    if left is None or right is None:
        raise HTTPException(status_code=404, detail="版本不存在")
    try:
        # 服务层按镜头序号逐字段对比，输出变更明细与统计
        return version_comparison.build_version_comparison(left, right)
    except ValueError as exc:
        # 快照结构损坏、无法解析时映射为 409
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/api/prompt-projects/{project_id}/versions/{version_id}")
def get_prompt_version(
    project_id: str,
    version_id: str,
    db: Session = Depends(get_db),
) -> dict:
    """Return one version with its full plan and brief snapshot."""
    # 版本必须属于该项目，防止跨项目越权读取
    version = db.get(PromptVersion, version_id)
    if version is None or version.prompt_project_id != project_id:
        raise HTTPException(status_code=404, detail="版本不存在")
    return prompt_versions.version_payload(version, include_plan=True)


@router.post("/api/prompt-projects/{project_id}/versions/{version_id}/restore")
def restore_prompt_version(
    project_id: str,
    version_id: str,
    db: Session = Depends(get_db),
) -> dict:
    """Validate and restore a snapshot, then record the restore as a new version."""
    project = _get_project(db, project_id)
    version = db.get(PromptVersion, version_id)
    if version is None or version.prompt_project_id != project_id:
        raise HTTPException(status_code=404, detail="版本不存在")
    # 恢复前先校验快照中的方案与简报仍能通过 schema，损坏数据拒绝恢复（409）
    try:
        PromptPlan.model_validate(version.plan_json or {})
        PromptBrief.model_validate(version.brief_json or {})
    except Exception as exc:
        raise HTTPException(status_code=409, detail="版本快照无法恢复") from exc

    # 深拷贝回填各快照字段，避免项目与历史版本共享可变引用
    project.title = version.title or project.title
    project.plan_json = copy.deepcopy(version.plan_json or {})
    project.brief_json = copy.deepcopy(version.brief_json or {})
    project.entity_bible_json = copy.deepcopy(version.entity_bible_json or {})
    # 恢复后强制回到完成态并清掉残留错误信息
    project.status = "done"
    project.step = "done"
    project.progress = 1.0
    project.error = ""
    # 恢复动作本身也生成新版本（来源 restore），保证这次恢复同样可回溯
    prompt_versions.create_prompt_version(db, project, "restore")
    db.commit()
    return prompt_project_payload(project, include_plan=True)


@router.get("/api/prompt-projects/{project_id}/entity-bible")
def get_entity_bible(project_id: str, db: Session = Depends(get_db)) -> dict:
    """Return the continuity bible used for subject, scene, and product consistency."""
    project = _get_project(db, project_id)
    return {"entity_bible": project.entity_bible_json or {}}


@router.patch("/api/prompt-projects/{project_id}/entity-bible")
def update_entity_bible(
    project_id: str,
    bible: EntityBible,
    db: Session = Depends(get_db),
) -> dict:
    """Update the continuity bible and mirror it into the source brief.

    When a completed plan already exists, the edit creates a version snapshot
    before commit so the previous plan can be restored.
    """
    project = _get_project(db, project_id)
    # 新圣经写入项目行，并镜像进源简报保持两处一致
    data = bible.model_dump(mode="json")
    project.entity_bible_json = data
    brief = dict(project.brief_json or {})
    brief["entity_bible"] = data
    project.brief_json = brief
    # 已有生成方案时先落 entity_edit 版本快照，编辑前的方案可回滚
    if project.plan_json:
        prompt_versions.create_prompt_version(db, project, "entity_edit")
    db.commit()
    return prompt_project_payload(project, include_plan=True)


@router.get("/api/prompt-projects/{project_id}/comparison")
def get_prompt_comparison(project_id: str, db: Session = Depends(get_db)) -> dict:
    """Compare the completed plan with the reference video captured at creation."""
    project = _get_project(db, project_id)
    plan = _get_done_plan(project)
    # 创建时未关联参考项目则没有参考快照，无法对比（409）
    if not project.reference_snapshot_json:
        raise HTTPException(status_code=409, detail="该方案没有参考项目")
    return comparison.build_reference_comparison(
        project.reference_snapshot_json,
        project.reference_mode or "style",
        plan,
    )


@router.get("/api/prompt-projects")
def list_prompt_projects(db: Session = Depends(get_db)) -> list[dict]:
    """List prompt projects newest-first without embedding full plans."""
    # 左连接一次性统计每个项目的版本数；列表不内嵌完整方案，控制响应体积
    rows = db.execute(
        select(PromptProject, func.count(PromptVersion.id))
        .outerjoin(
            PromptVersion,
            PromptVersion.prompt_project_id == PromptProject.id,
        )
        .group_by(PromptProject.id)
        .order_by(PromptProject.created_at.desc())
    ).all()
    return [
        prompt_project_payload(project, version_count=count)
        for project, count in rows
    ]


@router.get("/api/prompt-projects/{project_id}")
def get_prompt_project(project_id: str, db: Session = Depends(get_db)) -> dict:
    """Return one prompt project with its plan and current status."""
    return prompt_project_payload(_get_project(db, project_id), include_plan=True)


@router.post("/api/prompt-projects/{project_id}/regenerate", status_code=202)
def regenerate_prompt_project(
    project_id: str,
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
) -> dict:
    """Clear the current plan and queue a full prompt regeneration.

    The endpoint rejects active projects and returns 503 when shared capacity
    is exhausted. The queued state is committed before the task is started.
    """
    settings = get_settings()
    # 全量重生成同样先抢占并发配额，满载直接 503
    if not capacity.reserve("prompt", settings.max_active_jobs):
        raise HTTPException(status_code=503, detail="当前生成任务已达并发上限，请稍后重试")
    # 未成功移交后台时 finally 才归还配额
    handed_off = False
    try:
        project = _get_project(db, project_id)
        # 排队/生成中的项目不允许重复触发重生成
        if project.status in {"queued", "running"}:
            raise HTTPException(status_code=409, detail="该提示词项目正在生成")

        # 清空旧方案、状态回到 queued，进度归零并清掉历史错误
        project.status = "queued"
        project.step = "queued"
        project.progress = 0.0
        project.error = ""
        project.plan_json = {}
        db.commit()
        # 先提交重置后的状态再入队，确保后台任务读到干净数据
        task = task_queue.enqueue(
            db,
            "prompt",
            project.id,
            request_id=current_request_id(),
        )
        task_queue.schedule(background, db, task)
        handed_off = True
        return {"prompt_project_id": project.id, "status": "queued"}
    finally:
        # 校验失败等未移交情形，归还并发配额
        if not handed_off:
            capacity.release_job("prompt")


@router.post("/api/prompt-projects/{project_id}/cancel", status_code=202)
def cancel_prompt_project(project_id: str, db: Session = Depends(get_db)) -> dict:
    """Cancel a queued or running prompt-generation project."""
    project = _get_project(db, project_id)
    # 只有排队/生成中的任务可取消，其余终态一律 409
    if project.status not in {"queued", "running"}:
        raise HTTPException(status_code=409, detail="该任务当前不可取消")
    # 先落库置为 cancelled，再撤销队列里同项目排队/执行中的任务
    project.status = "cancelled"
    project.step = "cancelled"
    project.error = "用户已取消生成"
    project.updated_at = datetime.now(timezone.utc)
    db.commit()
    task_queue.cancel_for(db, "prompt", [project.id], "用户已取消生成")
    return {"prompt_project_id": project.id, "status": "cancelled"}


@router.get("/api/prompt-projects/{project_id}/events")
def prompt_project_events(
    project_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Stream prompt-project status changes as server-sent events."""
    _get_project(db, project_id)
    # SSE 流式推送状态变化；X-Accel-Buffering: no 禁用 Nginx 等代理缓冲，保证事件实时到达
    return StreamingResponse(
        sse.prompt_event_stream(request, project_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/api/model-profiles")
def list_model_profiles() -> list[dict]:
    """Return the target video-model profiles and their prompt constraints."""
    return model_profiles.model_profile_options()


@router.post(
    "/api/prompt-projects/{project_id}/reviews",
    status_code=202,
    summary="上传成片并回测",
    description="将已生成视频按镜头时长、画幅和主色与提示词方案进行结构一致性回测。",
    responses={
        202: {"description": "回测任务已创建"},
        400: {"description": "格式或文件内容不合法"},
        413: {"description": "文件超过大小限制"},
    },
)
def create_delivery_review(
    project_id: str,
    request: Request,
    background: BackgroundTasks,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
) -> dict:
    """Validate a delivered video, persist it, and queue structural review."""
    settings = get_settings()
    project = _get_project(db, project_id)
    # 回测必须基于已生成完成的提示词方案
    _get_done_plan(project)
    # 清洗文件名后校验扩展名，仅接受视频容器格式
    original_name = uploads.safe_filename(file.filename or "")
    suffix = Path(original_name).suffix.lower()
    if suffix not in REVIEW_SUFFIXES:
        raise HTTPException(status_code=400, detail=f"不支持的视频格式：{suffix or '未知'}")
    # 每次回测使用独立目录 data/reviews/<review_id>/，文件名固定为 delivery.<原后缀>
    review_id = str(uuid.uuid4())
    root = settings.data_dir / "reviews" / review_id
    root.mkdir(parents=True, exist_ok=True)
    target = root / f"delivery{suffix}"
    # 大小上限从 MB 换算为字节
    limit = settings.max_upload_mb * 1024 * 1024
    # 流式落盘并校验容器魔数（不信任扩展名）；任何失败都要清理已建目录
    try:
        uploads.save_validated_upload(file, target, limit)
    except uploads.UploadTooLargeError as exc:
        # 超限映射 413
        shutil.rmtree(root, ignore_errors=True)
        raise HTTPException(
            status_code=413,
            detail=f"文件超过 {settings.max_upload_mb}MB 限制",
        ) from exc
    except uploads.UploadValidationError as exc:
        # 内容/格式校验失败映射 400
        shutil.rmtree(root, ignore_errors=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception:
        # 其他意外错误：清目录后原样抛出，交给全局异常处理
        shutil.rmtree(root, ignore_errors=True)
        raise

    # 文件落盘成功后再抢占 review 并发配额；满载时同样回收目录并 503
    if not capacity.reserve("review", settings.max_active_jobs):
        shutil.rmtree(root, ignore_errors=True)
        raise HTTPException(status_code=503, detail="当前任务已达并发上限，请稍后重试")
    handed_off = False
    try:
        # 落回测记录（queued）并投递后台结构一致性回测任务
        review = DeliveryReview(
            id=review_id,
            prompt_project_id=project.id,
            filename=original_name or target.name,
            source_path=str(target),
            status="queued",
            step="queued",
        )
        db.add(review)
        db.commit()
        # 提交记录后登记任务，交 BackgroundTasks 在响应后执行
        task = task_queue.enqueue(
            db,
            "review",
            review.id,
            request_id=current_request_id(),
        )
        task_queue.schedule(background, db, task)
        handed_off = True
        return review_payload(review)
    finally:
        # 未成功移交：删除上传目录并归还配额，不留半成品
        if not handed_off:
            shutil.rmtree(root, ignore_errors=True)
            capacity.release_job("review")


@router.get("/api/prompt-projects/{project_id}/reviews")
def list_delivery_reviews(
    project_id: str,
    db: Session = Depends(get_db),
) -> list[dict]:
    """List delivery reviews for a prompt project newest-first."""
    _get_project(db, project_id)
    reviews = db.scalars(
        select(DeliveryReview)
        .where(DeliveryReview.prompt_project_id == project_id)
        .order_by(DeliveryReview.created_at.desc())
    ).all()
    return [review_payload(review) for review in reviews]


@router.get("/api/prompt-projects/{project_id}/reviews/{review_id}")
def get_delivery_review(
    project_id: str,
    review_id: str,
    db: Session = Depends(get_db),
) -> dict:
    """Return one delivery review including its computed comparison result."""
    review = db.get(DeliveryReview, review_id)
    if review is None or review.prompt_project_id != project_id:
        raise HTTPException(status_code=404, detail="回测记录不存在")
    return review_payload(review, include_result=True)


@router.delete("/api/prompt-projects/{project_id}/reviews/{review_id}")
def delete_delivery_review(
    project_id: str,
    review_id: str,
    db: Session = Depends(get_db),
) -> dict:
    """Delete a delivery review record and its managed upload directory."""
    review = db.get(DeliveryReview, review_id)
    if review is None or review.prompt_project_id != project_id:
        raise HTTPException(status_code=404, detail="回测记录不存在")
    # 先撤销队列中排队/执行中的回测任务，避免记录删除后任务还回来写数据
    task_queue.cancel_for(db, "review", [review_id], "回测记录已删除")
    db.delete(review)
    db.commit()
    # 删除托管的上传目录；确认目录位于 reviews 根之下再删，防路径逃逸
    root = (get_settings().data_dir / "reviews" / review_id).resolve()
    reviews_root = (get_settings().data_dir / "reviews").resolve()
    if root.exists() and reviews_root in root.parents:
        shutil.rmtree(root, ignore_errors=True)
    return {"deleted": review_id}


@router.get("/api/prompt-projects/{project_id}/export/zip")
def export_prompt_zip(project_id: str, db: Session = Depends(get_db)) -> Response:
    """Package the plan, version history, and available reference assets as a ZIP."""
    project = _get_project(db, project_id)
    plan = _get_done_plan(project)
    # 版本历史按版本号升序一并打入包内
    versions = db.scalars(
        select(PromptVersion)
        .where(PromptVersion.prompt_project_id == project.id)
        .order_by(PromptVersion.version)
    ).all()
    # 关联了参考源项目时带出其镜头数据，用于打包参考资产
    source_project = None
    if project.source_project_id:
        source_project = db.scalar(
            select(Project)
            .options(selectinload(Project.shots))
            .where(Project.id == project.source_project_id)
        )
    content = delivery_zip.build_prompt_zip(
        project,
        plan,
        list(versions),
        get_settings(),
        source_project=source_project,
    )
    filename = f"prompt-{project.id}.zip"
    return Response(
        content=content,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/api/prompt-projects/{project_id}/shares", status_code=201)
def create_prompt_share(
    project_id: str,
    payload: ShareCreate,
    db: Session = Depends(get_db),
) -> dict:
    """Create a tokenized share for the current or a specific immutable version."""
    project = _get_project(db, project_id)
    _get_done_plan(project)
    # 指定 version_id 则分享该不可变快照（版本须属于本项目），否则分享当前方案
    version_number = None
    if payload.version_id:
        version = db.get(PromptVersion, payload.version_id)
        if version is None or version.prompt_project_id != project.id:
            raise HTTPException(status_code=404, detail="分享版本不存在")
        version_number = version.version
    # 未填有效期则永久（None）；否则按天数计算到期时间
    expires_at = None
    if payload.expires_in_days:
        expires_at = datetime.now(timezone.utc) + timedelta(days=payload.expires_in_days)
    # token 用密码学随机生成（24 字节），出现在分享 URL 中
    share = PromptShare(
        id=str(uuid.uuid4()),
        prompt_project_id=project.id,
        version_id=payload.version_id,
        token=secrets.token_urlsafe(24),
        permission=payload.permission,
        expires_at=expires_at,
    )
    db.add(share)
    db.commit()
    return share_payload(share, version_number=version_number)


@router.get("/api/prompt-projects/{project_id}/shares")
def list_prompt_shares(project_id: str, db: Session = Depends(get_db)) -> list[dict]:
    """List share links with their permission, expiry, and optional version number."""
    _get_project(db, project_id)
    shares = db.scalars(
        select(PromptShare)
        .where(PromptShare.prompt_project_id == project_id)
        .order_by(PromptShare.created_at.desc())
    ).all()
    # 预取本项目全部版本的 id→版本号映射，避免逐条分享再查库
    versions = {
        version.id: version.version
        for version in db.scalars(
            select(PromptVersion).where(PromptVersion.prompt_project_id == project_id)
        ).all()
    }
    return [
        share_payload(share, version_number=versions.get(share.version_id or ""))
        for share in shares
    ]


@router.get(
    "/api/prompt-projects/{project_id}/shares/{share_id}/qr.svg",
    summary="生成分享二维码",
    description="按当前访问域名生成只读分享链接的 SVG 二维码，不调用第三方服务。",
)
def prompt_share_qr(
    project_id: str,
    share_id: str,
    request: Request,
    db: Session = Depends(get_db),
) -> Response:
    """Render an SVG QR code for a live share URL without a third-party service."""
    _get_project(db, project_id)
    share = db.get(PromptShare, share_id)
    if share is None or share.prompt_project_id != project_id:
        raise HTTPException(status_code=404, detail="分享链接不存在")
    if share.revoked_at is not None:
        raise HTTPException(status_code=410, detail="分享链接已撤销")
    # 兼容库里可能存的 naive 时间：补 UTC 后再比较，过期同样 410
    expires_at = share.expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at is not None and expires_at < datetime.now(timezone.utc):
        raise HTTPException(status_code=410, detail="分享链接已过期")
    # 按当前访问域名拼出只读分享 URL，本地渲染 SVG 二维码（不调用第三方服务）
    target = str(request.base_url).rstrip("/") + f"/share/{share.token}"
    try:
        svg = qr_codes.qr_svg(target)
    except ValueError as exc:
        # 链接为空或超过二维码容量上限（1000 字节）映射 413
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    return Response(
        content=svg,
        media_type="image/svg+xml",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'inline; filename="share-{share.id}.svg"',
        },
    )


@router.delete("/api/prompt-projects/{project_id}/shares/{share_id}")
def revoke_prompt_share(
    project_id: str,
    share_id: str,
    db: Session = Depends(get_db),
) -> dict:
    """Revoke a share link without deleting its historical record."""
    share = db.get(PromptShare, share_id)
    if share is None or share.prompt_project_id != project_id:
        raise HTTPException(status_code=404, detail="分享链接不存在")
    share.revoked_at = datetime.now(timezone.utc)
    db.commit()
    return {"revoked": share_id}


@router.get("/api/prompt-projects/{project_id}/export")
def export_prompt_project(
    project_id: str,
    format: str = "md",
    db: Session = Depends(get_db),
):
    """Download a completed prompt plan as Markdown or JSON."""
    project = _get_project(db, project_id)
    if project.status != "done" or not project.plan_json:
        raise HTTPException(status_code=404, detail="提示词方案尚未生成")

    plan = PromptPlan.model_validate(project.plan_json)
    filename = f"{project.id}.md"
    # format=json：先渲染为 JSON 文本再解析回对象，交 JSONResponse 统一输出为附件下载
    if format.lower() == "json":
        return JSONResponse(
            content=json.loads(prompt_export.render_prompt_json(plan)),
            headers={"Content-Disposition": f'attachment; filename="{filename[:-3]}.json"'},
        )

    return PlainTextResponse(
        prompt_export.render_prompt_markdown(plan),
        media_type="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.delete("/api/prompt-projects/{project_id}")
def delete_prompt_project(project_id: str, db: Session = Depends(get_db)) -> dict:
    """Delete a prompt project, its dependents, and all managed output files."""
    project = _get_project(db, project_id)
    # 先收集依赖记录的 id：回测与视频生成任务在删除前需逐类取消
    review_ids = list(
        db.scalars(
            select(DeliveryReview.id).where(
                DeliveryReview.prompt_project_id == project_id
            )
        ).all()
    )
    generation_ids = list(
        db.scalars(
            select(GenerationJob.id).where(
                GenerationJob.prompt_project_id == project_id
            )
        ).all()
    )
    # 先置 cancelled 并提交，再撤销三类队列任务，避免后台任务引用将被删除的数据
    project.status = "cancelled"
    project.step = "cancelled"
    db.commit()
    task_queue.cancel_for(db, "prompt", [project_id], "提示词项目已删除")
    task_queue.cancel_for(db, "review", review_ids, "提示词项目已删除")
    task_queue.cancel_for(db, "generation", generation_ids, "提示词项目已删除")
    # 删除项目行；版本/回测/分享等依赖记录由外键级联一并清理
    db.delete(project)
    db.commit()

    # 清理托管文件：目录 resolve 后确认位于对应根目录之下（防路径逃逸）再删除
    settings = get_settings()
    generations_root = (settings.data_dir / "generations").resolve()
    generation_dir = (generations_root / project_id).resolve()
    if generation_dir.exists() and generations_root in generation_dir.parents:
        shutil.rmtree(generation_dir, ignore_errors=True)
    reviews_root = (settings.data_dir / "reviews").resolve()
    for review_id in review_ids:
        review_dir = (reviews_root / review_id).resolve()
        if review_dir.exists() and reviews_root in review_dir.parents:
            shutil.rmtree(review_dir, ignore_errors=True)
    return {"deleted": project_id}
