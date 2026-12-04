"""HTTP endpoints for video upload, analysis, timeline editing, and media delivery."""

import json
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session, selectinload

from ..config import Settings, get_settings
from ..db import get_db
from ..models import Job, Project, PromptProject, Shot, ShotEditEvent
from ..observability import current_request_id
from ..schemas import (
    ShotAnalysis,
    ShotAnalysisUpdate,
    TimelineBoundaryUpdate,
    TimelineMergeRequest,
    TimelineSplitRequest,
)
from ..serializers import job_payload, project_payload, shot_payload
from ..services import (
    asr,
    capacity,
    generation,
    media,
    pipeline,
    sse,
    task_queue,
    timeline,
    uploads,
)
from ..services.http_range import range_file_response
from ..services.reference import (
    aspect_ratio_for,
    build_reference_context,
    rebuild_project_recipe,
)

router = APIRouter()
ALLOWED_SUFFIXES = uploads.VIDEO_SUFFIXES


def _project_media_path(project_id: str, stored_path: str, settings: Settings) -> Path:
    """Resolve a stored path and reject files outside the project's media directory."""
    # 项目媒体根目录，解析为绝对路径便于后续前缀比对
    root = pipeline.project_dir(project_id, settings).resolve()
    path = Path(stored_path)
    # 相对路径则拼接到数据目录下再解析
    if not path.is_absolute():
        path = settings.data_dir / path
    path = path.resolve()
    # 必须位于项目目录内且真实存在，防止路径穿越读到任意文件
    if root not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return path


@router.get("/healthz")
def healthz(db: Session = Depends(get_db)) -> dict:
    """Return service readiness, provider configuration, media tools, and job capacity."""
    settings = get_settings()
    # 数据库探活：失败不让接口崩溃，降级为返回诊断信息
    try:
        db.execute(text("SELECT 1"))
        database_ok = True
    except Exception:
        database_ok = False
    # mock 提供方或未配置 API Key 时走 mock 分析，否则走真实 LLM
    analysis_mode = (
        "mock"
        if settings.llm_provider.lower() == "mock" or not settings.llm_api_key
        else "live"
    )
    # 汇总诊断：LLM/鉴权配置、ffmpeg 工具可用性、并发与队列积压
    payload = {
        "status": "ok" if database_ok else "error",
        "llm_provider": settings.llm_provider,
        "llm_enabled": bool(settings.llm_api_key) and settings.llm_provider.lower() != "mock",
        "analysis_mode": analysis_mode,
        "auth_enabled": bool(settings.app_password),
        "insecure_no_auth": bool(settings.allow_insecure_no_auth and not settings.app_password),
        "database": "ok" if database_ok else "unavailable",
        "ffmpeg": bool(media.resolve_ffmpeg(settings.ffmpeg_bin)),
        "ffprobe": bool(media.resolve_ffprobe(settings.ffprobe_bin)),
        "api_version": "v1",
        "max_upload_mb": settings.max_upload_mb,
        "active_jobs": capacity.active_jobs(),
        "active_jobs_by_kind": capacity.active_by_kind(),
        "queue": task_queue.pending_counts(),
    }
    # 数据库不可用时以 503 返回诊断，便于探活/负载均衡摘除实例
    if not database_ok:
        return JSONResponse(status_code=503, content=payload)
    return payload


@router.get(
    "/api/settings/model",
    summary="查看模型配置状态与接入指引",
    description=(
        "返回文本/视觉、语音转写、视频生成三类提供方的当前配置状态"
        "（仅布尔与名称，不泄露密钥），以及切换到真实模型的 .env 配置指引。"
    ),
)
def model_settings() -> dict:
    """Return non-secret provider configuration status plus setup guidance."""
    settings = get_settings()
    llm_enabled = settings.llm_provider.lower() != "mock" and bool(settings.llm_api_key)
    analysis_mode = "live" if llm_enabled else "mock"
    pricing_configured = bool(
        settings.llm_input_price_per_million or settings.llm_output_price_per_million
    )
    return {
        "analysis_mode": analysis_mode,
        "llm": {
            "provider": settings.llm_provider,
            "model": settings.llm_model,
            "vision_model": settings.vision_model,
            "base_url_set": bool(settings.llm_base_url),
            "api_key_set": bool(settings.llm_api_key),
            "enabled": llm_enabled,
        },
        "asr": {
            "provider": settings.asr_provider,
            "model": settings.asr_model,
            "api_key_set": bool(settings.asr_api_key),
            "enabled": settings.asr_provider.lower() != "none" and bool(settings.asr_api_key),
        },
        "video_generation": generation.capabilities(settings),
        "pricing": {
            "configured": pricing_configured,
            "currency": settings.cost_currency,
        },
        "setup": {
            "env_file": ".env（仓库根目录，改完需重启服务）",
            "steps": [
                {
                    "goal": "启用真实文本与视觉分析",
                    "vars": [
                        {
                            "name": "LLM_PROVIDER",
                            "example": "openai",
                            "note": "任何 OpenAI 兼容网关（OpenAI / DeepSeek / 通义 / 私有网关）",
                        },
                        {"name": "LLM_API_KEY", "example": "sk-...", "note": "网关密钥"},
                        {
                            "name": "LLM_BASE_URL",
                            "example": "https://api.deepseek.com/v1",
                            "note": "自定义网关时必填，注意带 /v1",
                        },
                        {
                            "name": "LLM_MODEL",
                            "example": "gpt-4o-mini",
                            "note": "文本模型，负责提示词生成",
                        },
                        {
                            "name": "VISION_MODEL",
                            "example": "gpt-4o",
                            "note": "可选；视觉模型，负责上传视频的逐镜画面分析",
                        },
                    ],
                },
                {
                    "goal": "启用语音转写（可选，分析台词）",
                    "vars": [
                        {"name": "ASR_PROVIDER", "example": "openai", "note": "none 表示关闭"},
                        {"name": "ASR_API_KEY", "example": "sk-...", "note": "转写服务密钥"},
                    ],
                },
                {
                    "goal": "接入真实视频生成平台（适配器验证中）",
                    "vars": [
                        {
                            "name": "VIDEO_PROVIDER",
                            "example": "mock",
                            "note": "当前仅支持 mock 本地占位；真实平台适配完成后开放",
                        },
                    ],
                },
            ],
        },
    }


@router.post(
    "/api/projects",
    status_code=201,
    summary="创建视频逆向项目",
    description=(
        "上传视频并启动分镜检测、关键帧抽取和逐镜分析。"
        "支持 MP4、MOV、WebM、MKV、AVI、M4V，服务端会校验文件头。"
    ),
    responses={
        201: {"description": "项目与分析任务已创建"},
        400: {"description": "格式或文件内容不合法"},
        413: {"description": "文件超过大小限制"},
        503: {"description": "当前并发任务已达上限"},
    },
)
def create_project(
    request: Request,
    background: BackgroundTasks,
    file: UploadFile = File(...),
    title: str = Form(""),
    db: Session = Depends(get_db),
) -> dict:
    """Validate and persist an upload, then queue the full analysis pipeline."""
    settings = get_settings()
    # 规范化文件名并校验扩展名白名单，不合法直接 400
    original_name = uploads.safe_filename(file.filename or "")
    suffix = Path(original_name).suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise HTTPException(
            status_code=400, detail=f"不支持的视频格式：{suffix or '未知'}"
        )
    # 预占一个分析并发槽位，达到 max_active_jobs 上限则拒绝（503）
    if not capacity.reserve("analysis", settings.max_active_jobs):
        raise HTTPException(status_code=503, detail="当前分析任务已达并发上限，请稍后重试")

    handed_off = False
    try:
        # 生成项目 ID 并创建专属目录，源文件固定存为 source.<扩展名>
        project_id = str(uuid.uuid4())
        root = settings.data_dir / "projects" / project_id
        root.mkdir(parents=True, exist_ok=True)
        target = root / f"source{suffix}"
        # 上传大小上限：MB 配置换算为字节
        limit = settings.max_upload_mb * 1024 * 1024
        # 流式落盘并校验文件头（魔数），拦截伪造扩展名的非法文件
        try:
            uploads.save_validated_upload(file, target, limit)
        # 超过大小限制 → 413，并清理已创建的项目目录
        except uploads.UploadTooLargeError as exc:
            shutil.rmtree(root, ignore_errors=True)
            raise HTTPException(
                status_code=413,
                detail=f"文件超过 {settings.max_upload_mb}MB 限制",
            ) from exc
        # 内容校验失败 → 400，同样清理目录避免残留
        except uploads.UploadValidationError as exc:
            shutil.rmtree(root, ignore_errors=True)
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # 其余未知异常原样抛出，但先清理目录
        except Exception:
            shutil.rmtree(root, ignore_errors=True)
            raise

        # 标题清洗后缺省取上传文件名（去扩展名）；项目与任务初始状态均为 queued
        project = Project(
            id=project_id,
            title=uploads.clean_text(
                title,
                default=Path(original_name).stem or "未命名项目",
                limit=200,
            ),
            source_path=str(target),
            status="queued",
        )
        job = Job(
            id=str(uuid.uuid4()), project_id=project_id, status="queued", step="queued"
        )
        # 先持久化记录再投递队列，保证后台 worker 能读到任务
        db.add_all([project, job])
        db.commit()
        # 写入持久化任务表并绑定请求 ID，便于日志追踪
        task = task_queue.enqueue(
            db,
            "analysis",
            job.id,
            payload={"project_id": project_id},
            request_id=current_request_id(),
        )
        # 调度后台 worker 在响应返回后立即执行
        task_queue.schedule(background, db, task)
        handed_off = True
        return {"project_id": project_id, "job_id": job.id, "status": "queued"}
    finally:
        # 投递失败或中途异常时归还预占的并发槽位
        if not handed_off:
            capacity.release_job("analysis")


@router.get("/api/projects")
def list_projects(db: Session = Depends(get_db)) -> list[dict]:
    """List projects newest-first with their latest job summary and shot data."""
    # 关联子查询：每个项目最新一条任务的 ID
    latest_job_id = (
        select(Job.id)
        .where(Job.project_id == Project.id)
        .order_by(Job.created_at.desc())
        .limit(1)
        .correlate(Project)
        .scalar_subquery()
    )
    # 关联子查询：每个项目的镜头总数
    shot_count = (
        select(func.count(Shot.id))
        .where(Shot.project_id == Project.id)
        .correlate(Project)
        .scalar_subquery()
    )
    # 一次查询取回项目与两项统计列，按创建时间倒序
    rows = db.execute(
        select(
            Project,
            latest_job_id.label("latest_job_id"),
            shot_count.label("shot_count"),
        )
        .order_by(Project.created_at.desc())
    ).all()
    # 收集任务 ID 做一次 IN 批量查询，避免逐项目 N+1
    job_ids = [job_id for _, job_id, _ in rows if job_id]
    jobs = {
        job.id: job
        for job in db.scalars(select(Job).where(Job.id.in_(job_ids))).all()
    } if job_ids else {}
    # 组装列表摘要：项目信息 + 最新任务状态 + 镜头数
    payload: list[dict] = []
    for project, job_id, count in rows:
        job = jobs.get(job_id)
        payload.append(
            project_payload(
                project,
                job,
                timeline_min_shot_seconds=get_settings().min_shot_seconds,
                shot_count=count,
            )
        )
    return payload


@router.get("/api/projects/{project_id}")
def get_project(project_id: str, db: Session = Depends(get_db)) -> dict:
    """Return a project, its shots, and prompt projects linked to this analysis."""
    # 预加载镜头关系，避免序列化时逐条懒加载
    project = db.scalar(
        select(Project)
        .options(selectinload(Project.shots))
        .where(Project.id == project_id)
    )
    if project is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    # 取最新一条任务用于展示当前进度
    job = db.scalar(
        select(Job)
        .where(Job.project_id == project_id)
        .order_by(Job.created_at.desc())
        .limit(1)
    )
    payload = project_payload(
        project,
        job,
        include_shots=True,
        timeline_min_shot_seconds=get_settings().min_shot_seconds,
    )
    # 附带由该项目派生的提示词项目摘要（倒序）
    prompt_projects = db.scalars(
        select(PromptProject)
        .where(PromptProject.source_project_id == project_id)
        .order_by(PromptProject.created_at.desc())
    ).all()
    payload["prompt_projects"] = [
        {
            "id": item.id,
            "title": item.title,
            "status": item.status,
            "reference_mode": item.reference_mode,
        }
        for item in prompt_projects
    ]
    return payload


@router.get("/api/projects/{project_id}/reference-context")
def get_reference_context(project_id: str, db: Session = Depends(get_db)) -> dict:
    """Return reusable reference context plus suggested prompt-project defaults."""
    project = db.scalar(
        select(Project)
        .options(selectinload(Project.shots))
        .where(Project.id == project_id)
    )
    if project is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    # 仅分析完成且已有镜头的项目能提供参考上下文，否则 409
    if project.status != "done" or not project.shots:
        raise HTTPException(status_code=409, detail="项目尚未完成分析")
    # 构建可复用的逆向参考上下文，从中取出“复刻配方”
    context = build_reference_context(project)
    recipe = context.recipe
    return {
        "reference": context.model_dump(mode="json"),
        # suggested：由配方推导新提示词方案的默认参数
        "suggested": {
            "title": f"{recipe.title} · 新方案",
            "duration_s": round(recipe.duration, 1),
            "aspect_ratio": aspect_ratio_for(recipe.width, recipe.height),
            # 建议镜头数夹在 1~8 之间，避免方案过长
            "shot_count": min(max(len(recipe.shots), 1), 8),
            # 取第一个标注了视觉风格的镜头作为默认风格
            "style": next(
                (shot.visual_style for shot in recipe.shots if shot.visual_style), ""
            ),
            "mood": recipe.summary,
        },
    }


@router.get("/api/projects/{project_id}/video")
def get_project_video(
    project_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Stream the source video with byte-range support for browser seeking."""
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    # 校验源文件位于项目媒体目录内，再交给支持 Range 的响应（浏览器拖动进度条）
    path = _project_media_path(project_id, project.source_path, get_settings())
    return range_file_response(path, request)


@router.get("/api/projects/{project_id}/shots/{shot_id}/keyframe")
def get_shot_keyframe(
    project_id: str,
    shot_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    """Stream a shot keyframe with byte-range support."""
    shot = db.scalar(
        select(Shot).where(Shot.id == shot_id, Shot.project_id == project_id)
    )
    # 镜头必须存在且已抽出关键帧（否则 404）
    if shot is None or not shot.keyframe_path:
        raise HTTPException(status_code=404, detail="文件不存在")
    path = _project_media_path(project_id, shot.keyframe_path, get_settings())
    return range_file_response(path, request)


@router.get("/asr-audio/{token}")
def get_asr_audio(token: str, request: Request):
    """Serve token-scoped audio for external ASR fetchers (public, short-lived).

    阿里云 filetrans 异步转写只能经公网 URL 拉取音频：转写发起时注册随机令牌，
    本路由即该回调地址。令牌一次性绑定单个音频文件、约 1 小时自动过期，
    无效/过期一律 404，不泄露任何路径信息。
    """
    path = asr.resolve_audio_token(token)
    if path is None or not path.is_file():
        raise HTTPException(status_code=404, detail="音频令牌无效或已过期")
    return range_file_response(path, request)


@router.patch("/api/projects/{project_id}/shots/{shot_id}")
def update_shot_analysis(
    project_id: str,
    shot_id: int,
    update: ShotAnalysisUpdate,
    db: Session = Depends(get_db),
) -> dict:
    """Apply manual shot edits, record changed fields, and rebuild the project recipe.

    Editing is rejected while the project has an active analysis job. The
    database commit happens before the derived recipe is rebuilt.
    """
    project = db.scalar(
        select(Project)
        .options(selectinload(Project.shots))
        .where(Project.id == project_id)
    )
    if project is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    # 分析进行中禁止编辑（409），避免与流水线写入冲突
    if project.status in {"queued", "running"}:
        raise HTTPException(status_code=409, detail="项目正在分析，暂时不能编辑")
    shot = next((item for item in project.shots if item.id == shot_id), None)
    if shot is None:
        raise HTTPException(status_code=404, detail="镜头不存在")

    # 只取请求显式传入的字段；台词单独拆出（存于镜头列而非 analysis JSON）
    changes = update.model_dump(exclude_unset=True)
    transcript = changes.pop("transcript", None)
    # 旧值与新值合并生成更新后的 analysis，保留前后快照供差异比对
    before = ShotAnalysis.model_validate(shot.analysis or {}).model_dump(mode="json")
    analysis = ShotAnalysis.model_validate({**before, **changes})
    after = analysis.model_dump(mode="json")
    # 逐字段比对，只记录真正发生变化的 before/after
    changed_fields = {
        field: {"before": before.get(field), "after": after.get(field)}
        for field in changes
        if before.get(field) != after.get(field)
    }
    # 台词变化也纳入变更集
    if transcript is not None and shot.transcript != transcript:
        changed_fields["transcript"] = {
            "before": shot.transcript,
            "after": transcript,
        }
    # 回写 analysis JSON、派生列（origin/confidence）与台词
    shot.analysis = after
    shot.origin = analysis.origin
    shot.confidence = analysis.confidence
    if transcript is not None:
        shot.transcript = transcript
    # 有实际变更时留存手动编辑审计事件，供追溯
    if changed_fields:
        db.add(
            ShotEditEvent(
                project_id=project.id,
                shot_id=shot.id,
                shot_index=shot.index,
                source="manual_edit",
                changes=changed_fields,
            )
        )
    # 编辑生效后项目回到 done 状态；先提交数据库再重建派生配方
    project.status = "done"
    db.commit()
    # 配方重建放在事务提交之后，失败不影响已保存的编辑
    rebuild_project_recipe(project, get_settings())
    return shot_payload(shot)


def _timeline_response(mutation: timeline.TimelineMutation) -> dict:
    """Serialize a queued timeline mutation for the HTTP response."""
    return {
        "job_id": mutation.job_id,
        "status": "queued",
        "action": mutation.action,
        "affected_shot_ids": mutation.affected_shot_ids,
        "prompt_projects_invalidated": mutation.prompt_projects_invalidated,
    }


def _queue_timeline_task(
    background: BackgroundTasks,
    db: Session,
    project_id: str,
    mutation: timeline.TimelineMutation,
) -> None:
    """Persist a durable timeline task and schedule its immediate execution."""
    task = task_queue.enqueue(
        db,
        "timeline",
        mutation.job_id,
        payload={
            "project_id": project_id,
            "shot_ids": mutation.affected_shot_ids,
        },
        request_id=current_request_id(),
    )
    task_queue.schedule(background, db, task)


def _timeline_error(exc: timeline.TimelineError) -> HTTPException:
    """Map timeline domain errors to their public HTTP status codes."""
    # 具体映射：不存在 404 / 状态冲突 409 / 并发已满 503 / 其余视为参数问题 422
    if isinstance(exc, timeline.TimelineNotFoundError):
        status_code = 404
    elif isinstance(exc, timeline.TimelineConflictError):
        status_code = 409
    elif isinstance(exc, timeline.TimelineCapacityError):
        status_code = 503
    else:
        status_code = 422
    return HTTPException(status_code=status_code, detail=str(exc))


def _timeline_project(db: Session, project_id: str) -> Project:
    """Load a project or raise a 404 for timeline endpoints."""
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    return project


@router.patch(
    "/api/projects/{project_id}/shots/{shot_id}/boundary",
    status_code=202,
    summary="调整相邻镜头边界",
)
def update_timeline_boundary(
    project_id: str,
    shot_id: int,
    payload: TimelineBoundaryUpdate,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
) -> dict:
    """Move a boundary between adjacent shots and queue targeted re-analysis.

    The service commits the timeline mutation and queues a job before the
    background task starts. Linked prompt projects are warned that their
    reference mapping may have changed.
    """
    project = _timeline_project(db, project_id)
    settings = get_settings()
    # 预占一个分析并发槽位，满则 503
    if not capacity.reserve("analysis", settings.max_active_jobs):
        raise HTTPException(status_code=503, detail="当前分析任务已达并发上限，请稍后重试")
    handed_off = False
    try:
        # 服务层校验边界并提交时间线变更（capacity_reserved 表示槽位已在路由层预占）
        mutation = timeline.update_boundary(
            db,
            project,
            shot_id,
            payload.boundary_s,
            settings,
            capacity_reserved=True,
        )
        # 投递持久化任务并调度后台对受影响镜头重分析
        _queue_timeline_task(background, db, project_id, mutation)
        handed_off = True
    except timeline.TimelineError as exc:
        # 领域错误：回滚本次事务并映射为对应 HTTP 状态码
        db.rollback()
        raise _timeline_error(exc) from exc
    finally:
        # 未移交成功则释放槽位
        if not handed_off:
            capacity.release_job("analysis")
    return _timeline_response(mutation)


@router.post(
    "/api/projects/{project_id}/shots/{shot_id}/split",
    status_code=202,
    summary="拆分镜头",
)
def split_timeline_shot(
    project_id: str,
    shot_id: int,
    payload: TimelineSplitRequest,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
) -> dict:
    """Split one shot at a validated timestamp and queue targeted re-analysis."""
    project = _timeline_project(db, project_id)
    settings = get_settings()
    # 预占一个分析并发槽位，满则 503
    if not capacity.reserve("analysis", settings.max_active_jobs):
        raise HTTPException(status_code=503, detail="当前分析任务已达并发上限，请稍后重试")
    handed_off = False
    try:
        # 服务层校验拆分点并提交时间线变更（capacity_reserved 表示槽位已在路由层预占）
        mutation = timeline.split_shot(
            db,
            project,
            shot_id,
            payload.split_at,
            settings,
            capacity_reserved=True,
        )
        # 投递持久化任务并调度后台重分析
        _queue_timeline_task(background, db, project_id, mutation)
        handed_off = True
    except timeline.TimelineError as exc:
        # 领域错误：回滚本次事务并映射为对应 HTTP 状态码
        db.rollback()
        raise _timeline_error(exc) from exc
    finally:
        # 未移交成功则释放槽位
        if not handed_off:
            capacity.release_job("analysis")
    return _timeline_response(mutation)


@router.post(
    "/api/projects/{project_id}/shots/merge",
    status_code=202,
    summary="合并相邻镜头",
)
def merge_timeline_shots(
    project_id: str,
    payload: TimelineMergeRequest,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
) -> dict:
    """Merge two adjacent shots and queue re-analysis for the merged shot."""
    project = _timeline_project(db, project_id)
    settings = get_settings()
    # 预占一个分析并发槽位，满则 503
    if not capacity.reserve("analysis", settings.max_active_jobs):
        raise HTTPException(status_code=503, detail="当前分析任务已达并发上限，请稍后重试")
    handed_off = False
    try:
        # 服务层校验相邻性并提交合并（capacity_reserved 表示槽位已在路由层预占）
        mutation = timeline.merge_shots(
            db,
            project,
            payload.shot_ids,
            settings,
            capacity_reserved=True,
        )
        # 投递持久化任务并调度后台重分析
        _queue_timeline_task(background, db, project_id, mutation)
        handed_off = True
    except timeline.TimelineError as exc:
        # 领域错误：回滚本次事务并映射为对应 HTTP 状态码
        db.rollback()
        raise _timeline_error(exc) from exc
    finally:
        # 未移交成功则释放槽位
        if not handed_off:
            capacity.release_job("analysis")
    return _timeline_response(mutation)


@router.post(
    "/api/projects/{project_id}/shots/{shot_id}/reanalyze",
    status_code=202,
    summary="重抽关键帧并重新分析镜头",
)
def reanalyze_timeline_shot(
    project_id: str,
    shot_id: int,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
) -> dict:
    """Queue keyframe extraction and analysis for one existing shot."""
    project = _timeline_project(db, project_id)
    settings = get_settings()
    # 预占一个分析并发槽位，满则 503
    if not capacity.reserve("analysis", settings.max_active_jobs):
        raise HTTPException(status_code=503, detail="当前分析任务已达并发上限，请稍后重试")
    handed_off = False
    try:
        # 服务层创建单镜头重分析任务并落库（capacity_reserved 表示槽位已在路由层预占）
        mutation = timeline.queue_reanalysis(
            db,
            project,
            shot_id,
            settings,
            capacity_reserved=True,
        )
        # 投递持久化任务并调度后台重分析
        _queue_timeline_task(background, db, project_id, mutation)
        handed_off = True
    except timeline.TimelineError as exc:
        # 领域错误：回滚本次事务并映射为对应 HTTP 状态码
        db.rollback()
        raise _timeline_error(exc) from exc
    finally:
        # 未移交成功则释放槽位
        if not handed_off:
            capacity.release_job("analysis")
    return _timeline_response(mutation)


@router.post(
    "/api/projects/{project_id}/analyze",
    status_code=202,
    summary="重新分析项目",
    responses={202: {"description": "任务已排队"}, 409: {"description": "已有任务进行中"}},
)
def reanalyze(
    project_id: str,
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
) -> dict:
    """Queue a full analysis when no project job is active and capacity is available."""
    settings = get_settings()
    # 预占一个分析并发槽位，满则 503
    if not capacity.reserve("analysis", settings.max_active_jobs):
        raise HTTPException(status_code=503, detail="当前分析任务已达并发上限，请稍后重试")
    handed_off = False
    try:
        project = db.get(Project, project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="项目不存在")
        # 已有排队/运行中的任务则拒绝（409），防止重复分析
        active = db.scalar(
            select(Job).where(
                Job.project_id == project_id,
                Job.status.in_(["queued", "running"]),
            )
        )
        if active is not None:
            raise HTTPException(status_code=409, detail="该项目已有分析任务在进行")
        # 新建 queued 任务并把项目状态拨回 queued
        job = Job(
            id=str(uuid.uuid4()), project_id=project_id, status="queued", step="queued"
        )
        project.status = "queued"
        # 先提交记录再投递，保证后台 worker 能读到任务
        db.add(job)
        db.commit()
        # 写入持久化任务（绑定请求 ID）并调度后台执行
        task = task_queue.enqueue(
            db,
            "analysis",
            job.id,
            payload={"project_id": project_id},
            request_id=current_request_id(),
        )
        task_queue.schedule(background, db, task)
        handed_off = True
        return {"job_id": job.id, "status": "queued"}
    finally:
        # 未移交成功则释放槽位
        if not handed_off:
            capacity.release_job("analysis")


@router.get("/api/projects/{project_id}/recipe")
def get_recipe(
    project_id: str,
    format: str = "md",
    db: Session = Depends(get_db),
):
    """Download the generated recipe as Markdown or JSON."""
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    # 配方产物固定存放在项目目录的 output/ 子目录
    output_dir = pipeline.project_dir(project_id, get_settings()) / "output"

    # JSON 分支：返回 video.json 附件；分析未完成则没有产物（404）
    if format.lower() == "json":
        path = output_dir / "video.json"
        if not path.exists():
            raise HTTPException(status_code=404, detail="配方尚未生成")
        return JSONResponse(
            content=json.loads(path.read_text(encoding="utf-8")),
            headers={"Content-Disposition": f'attachment; filename="{project_id}.json"'},
        )

    # 默认 Markdown 分支：返回 video.md 附件
    path = output_dir / "video.md"
    if not path.exists():
        raise HTTPException(status_code=404, detail="配方尚未生成")
    return PlainTextResponse(
        path.read_text(encoding="utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{project_id}.md"'},
    )


@router.get("/api/jobs/{job_id}")
def get_job(job_id: str, db: Session = Depends(get_db)) -> dict:
    """Return the current status, progress, and metrics for one job."""
    job = db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return job_payload(job) or {}


@router.get("/api/jobs/{job_id}/events")
def job_events(job_id: str, request: Request, db: Session = Depends(get_db)):
    """Stream job status changes as server-sent events."""
    # 任务不存在直接 404，避免建立无效的长连接
    if db.get(Job, job_id) is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    # SSE 流式推送任务状态；禁用代理/服务器缓冲保证事件实时到达
    return StreamingResponse(
        sse.job_event_stream(request, job_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/api/projects/{project_id}/cancel", status_code=202)
def cancel_project(project_id: str, db: Session = Depends(get_db)) -> dict:
    """Mark the active project job cancelled and mirror that state on the project."""
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    # 找最新一条排队/运行中的任务；没有可取消的任务则 409
    job = db.scalar(
        select(Job)
        .where(
            Job.project_id == project_id,
            Job.status.in_(["queued", "running"]),
        )
        .order_by(Job.created_at.desc())
        .limit(1)
    )
    if job is None:
        raise HTTPException(status_code=409, detail="该项目没有可取消的任务")
    # 任务与项目双写 cancelled 状态
    job.status = "cancelled"
    job.step = "cancelled"
    job.error = "用户已取消任务"
    job.updated_at = datetime.now(timezone.utc)
    project.status = "cancelled"
    db.commit()
    # 同步取消持久化队列中尚未执行的 analysis / timeline 任务
    task_queue.cancel_for(db, "analysis", [job.id], "用户已取消任务")
    task_queue.cancel_for(db, "timeline", [job.id], "用户已取消任务")
    return {"project_id": project_id, "job_id": job.id, "status": "cancelled"}


@router.delete("/api/projects/{project_id}")
def delete_project(project_id: str, db: Session = Depends(get_db)) -> dict:
    """Delete a project record and its managed media directory.

    The filesystem removal is restricted to the configured projects root and
    happens only after the database deletion succeeds.
    """
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="项目不存在")
    # 找出该项目所有进行中的任务，准备级联取消
    active_jobs = list(
        db.scalars(
            select(Job).where(
                Job.project_id == project_id,
                Job.status.in_(["queued", "running"]),
            )
        ).all()
    )
    # 逐个标记为已取消（原因：项目已删除）
    for job in active_jobs:
        job.status = "cancelled"
        job.step = "cancelled"
        job.error = "项目已删除"
        job.updated_at = datetime.now(timezone.utc)
    project.status = "cancelled"
    # 解除派生提示词项目对源项目的引用，避免悬空外键
    db.execute(
        update(PromptProject)
        .where(PromptProject.source_project_id == project_id)
        .values(source_project_id=None)
    )
    # 先提交取消与解引用，再清理队列和删除记录
    db.commit()
    # 清掉持久化队列中残留的待执行任务
    task_queue.cancel_for(db, "analysis", [job.id for job in active_jobs], "项目已删除")
    task_queue.cancel_for(db, "timeline", [job.id for job in active_jobs], "项目已删除")
    # 数据库记录删除成功后，才动文件系统
    db.delete(project)
    db.commit()

    settings = get_settings()
    # 仅允许删除 projects 根目录之内的目录，防止误删任意路径
    root = pipeline.project_dir(project_id, settings).resolve()
    projects_root = (settings.data_dir / "projects").resolve()
    if root.exists() and projects_root in root.parents:
        shutil.rmtree(root, ignore_errors=True)
    return {"deleted": project_id}
