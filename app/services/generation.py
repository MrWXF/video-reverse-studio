"""Durable video-generation job orchestration."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import Settings, get_settings
from ..db import SessionLocal
from ..models import GenerationJob, PromptProject
from ..observability import request_id_ctx
from ..schemas import GenerationJobCreate, PromptPlan, PromptShot
from . import capacity
from .generation_adapters import (
    SUPPORTED_ASPECT_RATIOS,
    GenerationProviderError,
    VideoGenerationRequest,
    create_adapter,
)
from .generation_adapters import capabilities as adapter_capabilities
from .redaction import redact_exception
from .retry import retry_call

logger = logging.getLogger(__name__)
# 任务终态集合：进入这些状态后不可再取消，也不允许重复执行
TERMINAL_STATUSES = {"succeeded", "partial", "failed", "cancelled"}


class GenerationPlanError(RuntimeError):
    """The prompt plan cannot be used to create a generation job."""

    pass


class GenerationSelectionError(ValueError):
    """The requested shots, ratio, or provider capability are invalid."""

    pass


def capabilities(settings: Settings) -> dict:
    """Expose provider capabilities without leaking credentials."""
    return adapter_capabilities(settings)


def _now() -> datetime:
    """Return an aware UTC timestamp for persisted job fields."""
    return datetime.now(timezone.utc)


def _load_plan(project: PromptProject) -> PromptPlan:
    """Parse a completed prompt plan or raise a generation-specific error."""
    if project.status != "done" or not project.plan_json:
        raise GenerationPlanError("提示词方案尚未生成完成，暂不能生成视频")
    try:
        return PromptPlan.model_validate(project.plan_json)
    except Exception as exc:
        raise GenerationPlanError("提示词方案数据损坏，无法生成视频") from exc


def _selected_shots(plan: PromptPlan, requested: list[int]) -> list[PromptShot]:
    """Select requested shots in stable order, or all shots when none are specified."""
    available = {shot.index: shot for shot in plan.shots}
    if not available:
        raise GenerationPlanError("提示词方案没有可生成的镜头")
    # 未指定编号时按编号升序返回全部镜头
    if not requested:
        return [available[index] for index in sorted(available)]
    # 去重并保持用户传入顺序（dict.fromkeys 保序去重）
    indices = list(dict.fromkeys(int(index) for index in requested))
    # 指定了不存在的镜头编号则报错
    missing = [index for index in indices if index not in available]
    if missing:
        raise GenerationSelectionError(
            "镜头不存在：" + ", ".join(str(index) for index in missing)
        )
    return [available[index] for index in indices]


def create_generation_job(
    db: Session,
    project: PromptProject,
    payload: GenerationJobCreate,
    settings: Settings,
) -> tuple[GenerationJob, bool]:
    """Create a durable generation job or reuse one matched by idempotency key.

    Returns ``(job, reused)``. The boolean tells the caller whether a new
    background worker must be started. Concurrent key collisions are resolved
    by reloading the winning row after ``IntegrityError``.
    """
    adapter = create_adapter(settings)
    plan = _load_plan(project)
    selected = _selected_shots(plan, payload.shot_indices)
    # 画幅取值优先级：请求显式指定 > 方案默认 > 16:9
    aspect_ratio = payload.aspect_ratio or plan.aspect_ratio or "16:9"
    if aspect_ratio not in SUPPORTED_ASPECT_RATIOS:
        raise GenerationSelectionError(f"不支持的画面比例：{aspect_ratio}")

    # 幂等键去空白，为空则视为未提供
    idempotency_key = (payload.idempotency_key or "").strip() or None
    if idempotency_key:
        # 命中同键的已有任务则直接复用（reused=True，调用方无需再启动 worker）
        existing = db.scalar(
            select(GenerationJob).where(
                GenerationJob.idempotency_key == idempotency_key
            )
        )
        if existing is not None:
            if existing.prompt_project_id != project.id:
                raise GenerationSelectionError("幂等键已被其他项目使用")
            return existing, True

    # 新建任务：初始 queued；request_json 记录参数快照，供后台 worker 重放
    job = GenerationJob(
        id=str(uuid.uuid4()),
        prompt_project_id=project.id,
        provider=adapter.name,
        model=payload.model or settings.video_model,
        status="queued",
        step="queued",
        progress=0.0,
        request_json={
            "shot_indices": [shot.index for shot in selected],
            "aspect_ratio": aspect_ratio,
            "model": payload.model or settings.video_model,
        },
        result_json={"provider": adapter.name, "shots": []},
        idempotency_key=idempotency_key,
    )
    db.add(job)
    try:
        db.commit()
    except IntegrityError:
        # 并发插入同键任务触发唯一约束冲突：回滚后重查取胜者行复用
        db.rollback()
        existing = db.scalar(
            select(GenerationJob).where(
                GenerationJob.idempotency_key == idempotency_key
            )
        )
        if existing is None:
            raise
        if existing.prompt_project_id != project.id:
            raise GenerationSelectionError("幂等键已被其他项目使用") from None
        return existing, True
    db.refresh(job)
    return job, False


def _job_directory(project_id: str, job_id: str, settings: Settings) -> Path:
    """Return the resolved storage directory for one generation job."""
    # 产物目录布局：{data_dir}/generations/{项目ID}/{任务ID}
    return (settings.data_dir / "generations" / project_id / job_id).resolve()


def _store_output(
    project_id: str,
    job_id: str,
    shot_index: int,
    extension: str,
    data: bytes,
    settings: Settings,
) -> str:
    """Atomically persist generated media and return its filename."""
    # 扩展名白名单校验，防止写入任意类型文件
    suffix = extension.lower().lstrip(".")
    if suffix not in {"mp4", "webm", "mov", "svg"}:
        raise GenerationSelectionError("生成结果格式不受支持")
    directory = _job_directory(project_id, job_id, settings)
    directory.mkdir(parents=True, exist_ok=True)
    # 文件名固定为 shot-{两位镜头编号}.{扩展名}
    filename = f"shot-{shot_index:02d}.{suffix}"
    target = directory / filename
    # 先写 .tmp 临时文件再原子替换，避免读到半成品文件
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_bytes(data)
    temporary.replace(target)
    return filename


def generation_media_path(
    project_id: str,
    job_id: str,
    filename: str,
    settings: Settings,
) -> Path | None:
    """Resolve a generated file only when it stays inside the job's output root."""
    root = _job_directory(project_id, job_id, settings)
    # resolve 后要求仍位于任务目录内，防止 ../ 路径穿越
    path = (root / filename).resolve()
    if root not in path.parents or not path.is_file():
        return None
    return path


def _mark_failed(
    db: Session,
    job: GenerationJob,
    message: str,
    *,
    step: str = "failed",
) -> None:
    """Move a job to a terminal failed state with a bounded error message."""
    job.status = "failed"
    job.step = step
    # 错误信息截断到 1000 字符，避免超长异常写入数据库
    job.error = message[:1000]
    job.updated_at = _now()
    db.commit()


def run_generation_job(
    job_id: str,
    request_id: str | None = None,
    *,
    reserved: bool = False,
) -> None:
    """Run one generation job sequentially and persist each shot."""
    settings = get_settings()
    # 绑定日志追踪 ID：优先沿用请求 ID，否则按任务 ID 生成
    trace_id = request_id or f"generation-{job_id}"
    token = request_id_ctx.set(trace_id)
    # 并发槽位：外部已预留或当前已持有则直接使用，否则尝试申请
    slot_held = reserved or capacity.is_reserved("generation")
    if not slot_held:
        slot_held = capacity.acquire_job(
            settings.max_active_generation_jobs, kind="generation"
        )
        if not slot_held:
            # 并发已达上限：非终态任务直接置为失败并提示稍后重试
            with SessionLocal() as db:
                job = db.get(GenerationJob, job_id)
                if job is not None and job.status not in TERMINAL_STATUSES:
                    _mark_failed(
                        db,
                        job,
                        "系统繁忙，当前同时视频生成任务已达上限，请稍后重试",
                    )
            request_id_ctx.reset(token)
            return
    try:
        try:
            with SessionLocal() as db:
                job = db.get(GenerationJob, job_id)
                if job is None:
                    logger.error("generation job missing: %s", job_id)
                    return
                # 任务已被取消则直接退出，不再执行
                if job.status == "cancelled":
                    return
                project = db.get(PromptProject, job.prompt_project_id)
                if project is None:
                    _mark_failed(db, job, "提示词项目不存在")
                    return
                # 方案数据或供应商配置不可用：属于无法恢复的失败
                try:
                    plan = _load_plan(project)
                    adapter = create_adapter(settings)
                except GenerationPlanError as exc:
                    _mark_failed(db, job, str(exc))
                    return
                except GenerationProviderError as exc:
                    _mark_failed(db, job, str(exc))
                    return

                # 从任务创建时的参数快照还原待生成镜头列表
                request_data = job.request_json or {}
                requested = [int(index) for index in request_data.get("shot_indices", [])]
                try:
                    selected = _selected_shots(plan, requested)
                except (GenerationPlanError, GenerationSelectionError) as exc:
                    _mark_failed(db, job, str(exc))
                    return

                aspect_ratio = str(request_data.get("aspect_ratio") or plan.aspect_ratio)
                model = str(request_data.get("model") or job.model or settings.video_model)
                # 进入 running 态并清空旧错误，进度从 2% 起步
                job.status = "running"
                job.step = "submitting"
                job.progress = 0.02
                job.error = ""
                job.updated_at = _now()
                db.commit()

                # 逐镜头串行生成，results 累积每个镜头的执行结果
                results: list[dict] = []
                total = len(selected)
                for position, shot in enumerate(selected, start=1):
                    # 每镜开始前刷新状态，及时发现用户取消
                    db.refresh(job)
                    if job.status == "cancelled":
                        return
                    job.step = f"shot-{shot.index}-{position}-of-{total}"
                    # 进度映射到 5%–95% 区间，剩余留给终态收尾
                    job.progress = min(0.96, 0.05 + 0.9 * (position - 1) / max(total, 1))
                    job.updated_at = _now()
                    db.commit()

                    # 时长优先用镜头标注值，缺省用结束-开始时间差
                    duration = shot.duration or (shot.end_s - shot.start_s)
                    generation_request = VideoGenerationRequest(
                        shot_index=shot.index,
                        title=shot.subject or project.title,
                        prompt=shot.prompt,
                        negative_prompt=shot.negative_prompt,
                        # 时长钳制在 1–10 秒，无时长数据时按 3 秒
                        duration_s=max(1.0, min(float(duration or 3.0), 10.0)),
                        aspect_ratio=aspect_ratio,
                        model=model,
                    )
                    try:
                        # 供应商调用自动重试（指数退避）；默认参数锁定当前请求对象
                        generated = retry_call(
                            lambda request=generation_request: adapter.generate(request),
                            attempts=settings.generation_retry_attempts,
                            base_delay=settings.retry_base_delay_s,
                            max_delay=settings.retry_max_delay_s,
                        )
                        filename = _store_output(
                            project.id,
                            job.id,
                            shot.index,
                            generated.extension,
                            generated.data,
                            settings,
                        )
                        results.append(
                            {
                                "shot_index": shot.index,
                                "status": "succeeded",
                                "filename": filename,
                                "media_type": generated.media_type,
                                "size_bytes": len(generated.data),
                                "duration_s": generation_request.duration_s,
                                "provider_job_id": generated.provider_job_id,
                                "warnings": generated.warnings,
                                "metadata": generated.metadata,
                                "error": "",
                            }
                        )
                    except Exception as exc:
                        # 单镜头失败不中断整批：记录日志和脱敏错误后继续下一镜
                        logger.exception(
                            "generation shot failed project=%s job=%s shot=%s",
                            project.id,
                            job.id,
                            shot.index,
                        )
                        results.append(
                            {
                                "shot_index": shot.index,
                                "status": "failed",
                                "filename": "",
                                "media_type": "",
                                "size_bytes": 0,
                                "duration_s": generation_request.duration_s,
                                "provider_job_id": "",
                                "warnings": [],
                                "metadata": {},
                                # 错误脱敏并截断到 400 字符
                                "error": redact_exception(exc, settings, limit=400),
                            }
                        )
                    db.refresh(job)
                    if job.status == "cancelled":
                        return
                    # 每镜完成后立即落盘中间结果，取消或崩溃时已完成部分不丢失
                    job.result_json = {"provider": adapter.name, "shots": results}
                    job.progress = min(0.98, 0.05 + 0.9 * position / max(total, 1))
                    job.updated_at = _now()
                    db.commit()

                db.refresh(job)
                if job.status == "cancelled":
                    return
                succeeded = sum(item["status"] == "succeeded" for item in results)
                job.result_json = {"provider": adapter.name, "shots": results}
                job.progress = 1.0
                job.updated_at = _now()
                # 按成功数量收尾：全部成功 / 部分成功 / 全部失败
                if succeeded == len(results) and results:
                    job.status = "succeeded"
                    job.step = "done"
                    job.error = ""
                elif succeeded:
                    job.status = "partial"
                    job.step = "partial"
                    job.error = f"部分镜头生成失败：成功 {succeeded} / {len(results)}"
                else:
                    job.status = "failed"
                    job.step = "failed"
                    job.error = "所有镜头生成失败，请检查 Prompt 或平台配置"
                db.commit()
        finally:
            # 释放本次申请的槽位；外部预留的不在此处释放
            if slot_held and not capacity.is_owned("generation"):
                capacity.release_job("generation")
    except Exception as exc:
        # 兜底：主流程未处理的异常统一置为 failed（错误脱敏、800 字符上限）
        logger.exception("generation job crashed: %s", job_id)
        with SessionLocal() as db:
            job = db.get(GenerationJob, job_id)
            if job is not None and job.status not in TERMINAL_STATUSES:
                _mark_failed(db, job, redact_exception(exc, settings, limit=800))
    finally:
        request_id_ctx.reset(token)


def cancel_generation_job(db: Session, job: GenerationJob) -> GenerationJob:
    """Cancel a queued or running job and persist its terminal state."""
    # 仅排队或运行中的任务可取消；已进入终态的任务拒绝重复操作
    if job.status not in {"queued", "running"}:
        raise GenerationSelectionError("该生成任务当前不可取消")
    job.status = "cancelled"
    job.step = "cancelled"
    job.error = "用户已取消生成"
    job.updated_at = _now()
    db.commit()
    db.refresh(job)
    return job
