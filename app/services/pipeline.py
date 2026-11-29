"""Video analysis pipeline with bounded retries and concurrency."""

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.orm import Session

from ..config import Settings, get_settings
from ..db import SessionLocal
from ..models import Job, Project, Shot
from ..observability import current_request_id, request_id_ctx
from ..schemas import ShotAnalysis
from . import asr, capacity, fusion, media, vision
from . import recipe as recipe_service
from .llm import LLMGateway
from .redaction import redact_exception
from .retry import is_retryable_exception, retry_delay

logger = logging.getLogger(__name__)


class JobCancelled(Exception):
    """Internal signal used when a user cancels an analysis job."""

    pass


def project_dir(project_id: str, settings: Settings | None = None) -> Path:
    """Return the managed media directory for one project."""
    settings = settings or get_settings()
    return settings.data_dir / "projects" / project_id


def _update_job(
    db: Session,
    job: Job,
    *,
    status: str | None = None,
    step: str | None = None,
    progress: float | None = None,
    error: str | None = None,
) -> None:
    """Persist job status and clamp progress into the public 0..1 range."""
    # 仅覆盖调用方显式传入的字段，未指定的保持原值
    if status is not None:
        job.status = status
    if step is not None:
        job.step = step
    if progress is not None:
        # 进度夹紧到 0..1，避免越界数值推给前端
        job.progress = max(0.0, min(1.0, progress))
    if error is not None:
        job.error = error
    # 立即提交：SSE 进度流与前端轮询读的都是库里的最新值
    job.updated_at = datetime.now(timezone.utc)
    db.commit()


def run_pipeline(
    project_id: str,
    job_id: str,
    request_id: str | None = None,
    *,
    reserved: bool = False,
) -> None:
    """Run the reverse-analysis job with admission control and retries."""
    settings = get_settings()
    trace_id = request_id or f"job-{job_id}"
    # 绑定请求上下文：后续日志与 metrics 都带上 trace_id 便于追踪
    token = request_id_ctx.set(trace_id)
    # 准入控制：请求已预留槽位（参数或 claimed 上下文）则直接用，否则尝试占一个 analysis 槽
    slot_held = reserved or capacity.is_reserved("analysis")
    if not slot_held:
        slot_held = capacity.acquire_job(settings.max_active_jobs, kind="analysis")
        if not slot_held:
            # 拿不到槽位：直接判失败并提示繁忙，不入队等待
            with SessionLocal() as db:
                project = db.get(Project, project_id)
                job = db.get(Job, job_id)
                if project is not None and job is not None:
                    project.status = "failed"
                    job.status = "failed"
                    job.step = "failed"
                    job.error = "系统繁忙，当前并发分析任务已达上限，请稍后重试"
                    job.updated_at = datetime.now(timezone.utc)
                    db.commit()
            # 此分支在 try/finally 之前返回，需手动恢复请求上下文
            request_id_ctx.reset(token)
            return
    try:
        with SessionLocal() as db:
            project = db.get(Project, project_id)
            job = db.get(Job, job_id)
            # 项目或任务记录已被删除：无事可做，直接返回
            if project is None or job is None:
                logger.error("project or job missing: %s / %s", project_id, job_id)
                return
            attempt = 1
            while True:
                try:
                    # 执行一次完整分析（_execute 设计为幂等，可安全重跑）
                    _execute(db, project, job, settings)
                    break
                except JobCancelled:
                    # 用户取消：回滚未提交的改动，项目与任务都置 cancelled
                    db.rollback()
                    project.status = "cancelled"
                    job.status = "cancelled"
                    job.step = "cancelled"
                    job.error = "用户已取消任务"
                    job.updated_at = datetime.now(timezone.utc)
                    db.commit()
                    break
                except Exception as exc:
                    # 其他异常：先回滚，再重取记录（期间可能被其他请求改动或删除）
                    db.rollback()
                    project = db.get(Project, project_id)
                    job = db.get(Job, job_id)
                    if project is None or job is None:
                        logger.error("project or job disappeared during retry")
                        break
                    # 重试间隙被用户取消：按取消收尾，不再重试
                    if job.status == "cancelled" or project.status == "cancelled":
                        job.status = "cancelled"
                        job.step = "cancelled"
                        job.error = "用户已取消任务"
                        job.updated_at = datetime.now(timezone.utc)
                        db.commit()
                        break
                    retryable = is_retryable_exception(exc)
                    # 可重试且预算未耗尽：标记 retrying，退避后进入下一轮
                    if retryable and attempt < settings.retry_max_attempts:
                        delay = retry_delay(
                            attempt,
                            settings.retry_base_delay_s,
                            settings.retry_max_delay_s,
                        )
                        logger.warning(
                            "pipeline transient failure project=%s attempt=%s delay=%.2fs",
                            project_id,
                            attempt,
                            delay,
                        )
                        job.status = "running"
                        job.step = "retrying"
                        job.error = redact_exception(exc, settings, limit=500)
                        job.updated_at = datetime.now(timezone.utc)
                        db.commit()
                        # 指数退避（随尝试次数翻倍、封顶 max_delay）后再试
                        time.sleep(delay)
                        attempt += 1
                        continue

                    # 不可重试或预算耗尽：终态失败，错误信息脱敏后落库
                    logger.exception("pipeline failed for project %s", project_id)
                    project.status = "failed"
                    job.status = "failed"
                    job.step = "failed"
                    job.error = redact_exception(exc, settings)
                    job.updated_at = datetime.now(timezone.utc)
                    db.commit()
                    break
    finally:
        # 无论成败：只释放本函数自己申请的槽位（请求预留的由 task_queue 归还），并恢复上下文
        if slot_held and not capacity.is_owned("analysis"):
            capacity.release_job("analysis")
        request_id_ctx.reset(token)


def _execute(db: Session, project: Project, job: Job, settings: Settings) -> None:
    """Perform one full analysis attempt. The operation is idempotent."""
    root = project_dir(project.id, settings)
    source = Path(project.source_path)
    if not source.exists():
        raise FileNotFoundError(f"源视频不存在：{source}")

    # 每个阶段开始前检查取消，让用户请求能及时中断流水线
    _check_cancelled(db, job)
    # 阶段一：探测视频元数据（进度 0.03）
    _update_job(db, job, status="running", step="probing", progress=0.03)
    project.status = "running"
    db.commit()

    meta = media.probe(source, settings)
    # 探测结果写回项目记录，供前端展示时长/分辨率/帧率
    project.duration = meta.duration
    project.width = meta.width
    project.height = meta.height
    project.fps = meta.fps
    db.commit()
    _check_cancelled(db, job)

    # 阶段二：镜头切分（进度 0.1）
    _update_job(db, job, step="segmenting", progress=0.1)
    segments = media.detect_shots(source, meta, settings)
    if not segments:
        raise RuntimeError("未能生成任何分镜")
    _check_cancelled(db, job)

    ffmpeg = media.resolve_ffmpeg(settings.ffmpeg_bin)
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg，请安装 imageio-ffmpeg 或系统 ffmpeg")

    # 阶段三：逐镜头抽取关键帧（进度 0.15→0.45，随完成比例推进）
    _update_job(db, job, step="extracting", progress=0.15)
    frames_dir = root / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    keyframes: list[Path] = []
    for index, (start, end) in enumerate(segments):
        # 取镜头中点时刻的画面，最能代表该镜头内容
        midpoint = start + max(0.0, end - start) / 2
        frame = frames_dir / f"shot_{index + 1:04d}.jpg"
        media.extract_keyframe(ffmpeg, source, midpoint, frame)
        keyframes.append(frame)
        _update_job(db, job, progress=0.15 + 0.3 * (index + 1) / len(segments))
    _check_cancelled(db, job)

    # 阶段四：转写音频（进度 0.47；ASR 失败仅降级、不中断整个任务）
    _update_job(db, job, step="transcribing", progress=0.47)
    transcripts, asr_status = _transcribe(root, source, ffmpeg, settings)
    _check_cancelled(db, job)

    # 阶段五：并发调用视觉模型分析各关键帧（进度 0.5→0.88）
    _update_job(db, job, step="analyzing", progress=0.5)
    gateway = LLMGateway(settings)
    analyses = _analyze_shots(
        gateway, keyframes, segments, transcripts, meta, settings, db, job
    )
    _check_cancelled(db, job)

    # 阶段六：融合结果并落库（进度 0.9）。先清空旧镜头保证重跑幂等
    _update_job(db, job, step="fusing", progress=0.9)
    shot_rows: list[dict] = []
    db.query(Shot).filter(Shot.project_id == project.id).delete()
    for index, (start, end) in enumerate(segments):
        analysis: ShotAnalysis = analyses[index]
        # 把与镜头时间区间重叠的转写文本挂到该镜头
        transcript = fusion.attach_transcript(transcripts, start, end)
        # 关键帧以 data_dir 的相对路径入库，避免绝对路径泄漏
        keyframe_rel = keyframes[index].relative_to(settings.data_dir).as_posix()
        db.add(
            Shot(
                project_id=project.id,
                index=index + 1,
                start_s=start,
                end_s=end,
                keyframe_path=keyframe_rel,
                transcript=transcript,
                origin=analysis.origin,
                confidence=analysis.confidence,
                analysis=analysis.model_dump(),
            )
        )
        # 同步收集内存副本，供后续生成逆向拆解报告（recipe）使用
        shot_rows.append(
            {
                "index": index + 1,
                "start_s": start,
                "end_s": end,
                "analysis": analysis,
                "transcript": transcript,
            }
        )
    db.commit()
    _check_cancelled(db, job)

    # 融合所有结果生成拆解报告，markdown 与 json 双格式落盘
    recipe = fusion.build_recipe(
        title=project.title,
        source_filename=source.name,
        meta=meta,
        shot_rows=shot_rows,
    )
    output_dir = root / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "video.md").write_text(
        recipe_service.render_markdown(recipe), encoding="utf-8"
    )
    (output_dir / "video.json").write_text(
        recipe_service.render_json(recipe), encoding="utf-8"
    )

    # 记录 LLM 调用统计与 ASR 执行情况，作为任务的执行元数据
    job.metrics = {
        **gateway.stats(),
        **gateway.execution_metadata(asr_status=asr_status),
        "request_id": current_request_id(),
    }
    # 收尾：任务与项目都置 done，进度推到 100%
    _update_job(db, job, status="done", step="done", progress=1.0, error="")
    project.status = "done"
    db.commit()


def _check_cancelled(db: Session, job: Job) -> None:
    """Raise when the user cancelled the job from another request."""
    # refresh 重读数据库最新状态，能看到其他请求（如取消接口）刚提交的变更
    db.refresh(job)
    if job.status == "cancelled":
        raise JobCancelled()


def _transcribe(
    root: Path, source: Path, ffmpeg: str, settings: Settings
) -> tuple[list[dict], str]:
    """Optionally transcribe audio; ASR failure must not fail the whole job."""
    # 未配置 ASR 供应商：直接跳过，返回"disabled"
    if settings.asr_provider.lower().strip() in ("", "none"):
        return [], "disabled"
    audio_path = root / "audio.wav"
    try:
        # 先抽成 16k 单声道 wav，再交给转写服务
        media.extract_audio(ffmpeg, source, audio_path)
        return asr.transcribe(audio_path, settings), "ok"
    except Exception as exc:
        # 降级路径：ASR 失败不让整个分析任务失败，仅记日志并标记"failed"
        logger.warning("ASR skipped: %s", exc)
        return [], "failed"


def _analyze_shots(
    gateway: LLMGateway,
    keyframes: list[Path],
    segments: list[tuple[float, float]],
    transcripts: list[dict],
    meta: media.VideoMeta,
    settings: Settings,
    db: Session,
    job: Job,
) -> list[ShotAnalysis]:
    """Analyze keyframes concurrently while preserving timeline order."""
    results: list[ShotAnalysis] = []

    def work(index: int) -> ShotAnalysis:
        """Analyze one indexed keyframe and attach overlapping transcript text."""
        start, end = segments[index]
        transcript = fusion.attach_transcript(transcripts, start, end)
        return vision.analyze_shot(
            gateway, keyframes[index], index + 1, start, end, transcript, meta
        )

    # 并发上限取配置值并夹在 1~8 之间，避免打爆 LLM 配额
    workers = max(1, min(settings.llm_concurrency, 8))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        # map 按提交顺序产出结果，天然保序；每完成一个就更新进度并检查取消
        for done, result in enumerate(executor.map(work, range(len(segments))), start=1):
            results.append(result)
            # 分析进度占 0.5~0.88 区间
            _update_job(db, job, progress=0.5 + 0.38 * done / len(segments))
            _check_cancelled(db, job)
    return results
