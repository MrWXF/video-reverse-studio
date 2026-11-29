"""Convert SQLAlchemy models into JSON-safe API payloads."""

from .models import (
    DeliveryReview,
    GenerationJob,
    Job,
    Project,
    PromptComment,
    PromptProject,
    PromptShare,
    Shot,
)


def shot_payload(shot: Shot) -> dict:
    """Serialize a shot and derive its keyframe URL when a file exists."""
    # 已提取关键帧文件时才生成下载地址，否则置空串让前端隐藏缩略图
    keyframe_url = (
        f"/api/projects/{shot.project_id}/shots/{shot.id}/keyframe"
        if shot.keyframe_path
        else ""
    )
    return {
        "id": shot.id,
        "index": shot.index,
        "start_s": shot.start_s,
        "end_s": shot.end_s,
        "keyframe_url": keyframe_url,
        "transcript": shot.transcript,
        "origin": shot.origin,
        "confidence": shot.confidence,
        # 兜底为空 dict，兼容历史行里 analysis 为 None 的旧数据
        "analysis": shot.analysis or {},
    }


def job_payload(job: Job | None) -> dict | None:
    """Serialize the latest analysis job, preserving ``None`` for projects without one."""
    # 从未创建过任务的项目保持 null，前端据此区分"尚未分析"
    if job is None:
        return None
    return {
        "id": job.id,
        "status": job.status,
        "step": job.step,
        "progress": job.progress,
        "error": job.error,
        "metrics": job.metrics or {},
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
    }


def project_payload(
    project: Project,
    job: Job | None = None,
    include_shots: bool = False,
    timeline_min_shot_seconds: float | None = None,
    shot_count: int | None = None,
) -> dict:
    """Build a project summary, optionally embedding its ordered shots."""
    payload = {
        "id": project.id,
        "title": project.title,
        "status": project.status,
        "duration": project.duration,
        "width": project.width,
        "height": project.height,
        "fps": project.fps,
        "timeline_min_shot_seconds": timeline_min_shot_seconds,
        # 优先使用调用方预查好的计数，避免列表页为此加载整个 shots 关系
        "shot_count": (
            shot_count
            if shot_count is not None
            else (len(project.shots) if project.shots else 0)
        ),
        "created_at": project.created_at.isoformat() if project.created_at else None,
        "video_url": f"/api/projects/{project.id}/video",
        "recipe_url": f"/api/projects/{project.id}/recipe",
        "job": job_payload(job),
    }
    # 详情场景才内嵌全部镜头；列表页只给摘要字段
    if include_shots:
        payload["shots"] = [shot_payload(shot) for shot in project.shots]
    return payload


def prompt_project_payload(
    project: PromptProject,
    include_plan: bool = False,
    version_count: int | None = None,
) -> dict:
    """Serialize prompt metadata and optionally reveal the full plan and reference recipe."""
    # 快照类 JSON 字段统一做空值兜底，兼容历史行
    brief = project.brief_json or {}
    plan = project.plan_json or {}
    snapshot = project.reference_snapshot_json or {}
    reference_recipe = snapshot.get("recipe") or {}
    reference_shots = reference_recipe.get("shots") or []
    reference = None
    # 仅当指定了源项目且冻结快照非空时，才输出参考摘要
    if project.source_project_id and snapshot:
        reference = {
            "project_id": project.source_project_id,
            "project_url": f"/api/projects/{project.source_project_id}",
            "mode": project.reference_mode or snapshot.get("mode") or "style",
            "title": reference_recipe.get("title", ""),
            "shot_count": len(reference_shots),
            "pacing": reference_recipe.get("pacing", ""),
            "summary": reference_recipe.get("summary", ""),
            # 汇总全部参考镜头的调色板颜色，最多展示 8 个
            "palette": [
                color
                for shot in reference_shots
                for color in (shot.get("color_palette") or [])
            ][:8],
        }
    payload = {
        "id": project.id,
        "title": project.title,
        "status": project.status,
        "step": project.step,
        "progress": project.progress,
        "error": project.error,
        "metrics": project.metrics or {},
        "target_model": brief.get("target_model", ""),
        "shot_count": len(plan.get("shots") or []),
        "brief": brief,
        "entity_bible": project.entity_bible_json or {},
        "version_count": version_count if version_count is not None else len(project.versions),
        "source_project_id": project.source_project_id,
        "reference_mode": project.reference_mode or "style",
        "reference": reference,
        "export_url": f"/api/prompt-projects/{project.id}/export",
        "created_at": project.created_at.isoformat() if project.created_at else None,
        "updated_at": project.updated_at.isoformat() if project.updated_at else None,
    }
    # 详情场景附带完整计划，并把整份参考配方挂到 reference 上
    if include_plan:
        payload["plan"] = plan
        if reference is not None:
            reference["recipe"] = reference_recipe
    return payload


def generation_job_payload(job: GenerationJob) -> dict:
    """Serialize a generation job and replace storage filenames with download URLs."""
    result = job.result_json or {}
    shots: list[dict] = []
    # 逐镜头处理结果：把服务器内部文件名替换为下载 URL
    for stored in result.get("shots") or []:
        item = dict(stored)
        # 文件名属于存储细节，从对外 payload 中移除
        filename = item.pop("filename", "")
        # 仅生成成功的镜头才提供下载地址
        if item.get("status") == "succeeded" and filename:
            item["download_url"] = (
                f"/api/generation-jobs/{job.id}/shots/{item.get('shot_index')}/video"
            )
        else:
            item["download_url"] = ""
        shots.append(item)
    request_data = job.request_json or {}
    return {
        "id": job.id,
        "prompt_project_id": job.prompt_project_id,
        "provider": job.provider,
        "model": job.model,
        "status": job.status,
        "step": job.step,
        "progress": job.progress,
        "error": job.error,
        "request": request_data,
        # 把请求里的镜头序号单独展开，前端无需再解析 request 结构
        "shot_indices": request_data.get("shot_indices") or [],
        "shot_count": len(request_data.get("shot_indices") or []),
        "result": {"provider": result.get("provider", job.provider), "shots": shots},
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
    }


def review_payload(review: DeliveryReview, include_result: bool = False) -> dict:
    """Serialize delivery-review progress and optionally its detailed result."""
    payload = {
        "id": review.id,
        "filename": review.filename,
        "status": review.status,
        "step": review.step,
        "progress": review.progress,
        "error": review.error,
        "created_at": review.created_at.isoformat() if review.created_at else None,
        "updated_at": review.updated_at.isoformat() if review.updated_at else None,
    }
    if include_result:
        payload["result"] = review.result_json or {}
    return payload


def share_payload(share: PromptShare, version_number: int | None = None) -> dict:
    """Serialize a share link together with its pinned version number, when known."""
    return {
        "id": share.id,
        "token": share.token,
        # url 是前端分享页路由（非 API 地址），可直接拼到站点域名后使用
        "url": f"/share/{share.token}",
        "permission": share.permission,
        "version_id": share.version_id,
        "version_number": version_number,
        "expires_at": share.expires_at.isoformat() if share.expires_at else None,
        "revoked_at": share.revoked_at.isoformat() if share.revoked_at else None,
        "created_at": share.created_at.isoformat() if share.created_at else None,
    }


def comment_payload(comment: PromptComment) -> dict:
    """Serialize a public share comment."""
    return {
        "id": comment.id,
        "author": comment.author,
        "content": comment.content,
        "created_at": comment.created_at.isoformat() if comment.created_at else None,
    }
