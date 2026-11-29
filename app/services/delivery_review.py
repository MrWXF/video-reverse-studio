"""Evaluate delivered videos against the structure and timing of a prompt plan."""

import logging
import math
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from ..config import get_settings
from ..db import SessionLocal
from ..models import DeliveryReview, PromptProject
from ..observability import request_id_ctx
from ..schemas import PromptPlan
from . import capacity, media
from .redaction import redact_exception
from .retry import retry_call

logger = logging.getLogger(__name__)


def _update_review(
    db,
    review: DeliveryReview,
    *,
    status: str | None = None,
    step: str | None = None,
    progress: float | None = None,
    error: str | None = None,
) -> None:
    """Update review progress, clamp the ratio, and commit immediately."""
    if status is not None:
        review.status = status
    if step is not None:
        review.step = step
    if progress is not None:
        # 进度钳制到 [0, 1]，防止越界值入库
        review.progress = max(0.0, min(1.0, progress))
    if error is not None:
        review.error = error
    review.updated_at = datetime.now(timezone.utc)
    db.commit()


def run_delivery_review(
    review_id: str,
    request_id: str | None = None,
    *,
    reserved: bool = False,
) -> None:
    """Evaluate a delivered video against its prompt plan."""
    settings = get_settings()
    # 绑定日志追踪 ID：优先沿用请求 ID
    token = request_id_ctx.set(request_id or f"review-{review_id}")
    # 并发槽位：外部已预留或当前已持有则跳过申请
    slot_held = reserved or capacity.is_reserved("review")
    if not slot_held:
        slot_held = capacity.acquire_job(settings.max_active_jobs, kind="review")
        if not slot_held:
            # 回测并发已达上限：直接置为失败并提示稍后重试
            with SessionLocal() as db:
                review = db.get(DeliveryReview, review_id)
                if review is not None:
                    review.status = "failed"
                    review.step = "failed"
                    review.error = "系统繁忙，当前回测任务已达并发上限，请稍后重试"
                    review.updated_at = datetime.now(timezone.utc)
                    db.commit()
            request_id_ctx.reset(token)
            return
    try:
        with SessionLocal() as db:
            review = db.get(DeliveryReview, review_id)
            if review is None:
                return
            try:
                project = db.get(PromptProject, review.prompt_project_id)
                if project is None:
                    review.status = "failed"
                    review.error = "提示词方案不存在"
                    db.commit()
                    return
                plan = PromptPlan.model_validate(project.plan_json or {})
                # 进入探测阶段，进度 8%
                _update_review(
                    db, review, status="running", step="probing", progress=0.08
                )
                # 探测/抽帧偶发失败自动重试（指数退避）
                result = retry_call(
                    lambda: evaluate_delivery(Path(review.source_path), plan, settings),
                    attempts=settings.retry_max_attempts,
                    base_delay=settings.retry_base_delay_s,
                    max_delay=settings.retry_max_delay_s,
                )
                # 成功后一次性写入评测结果并收尾为 done
                review.result_json = result
                _update_review(
                    db,
                    review,
                    status="done",
                    step="done",
                    progress=1.0,
                    error="",
                )
            except Exception as exc:
                # 任何异常统一置 failed，错误信息脱敏后入库
                logger.exception("delivery review failed: %s", review_id)
                review.status = "failed"
                review.step = "failed"
                review.error = redact_exception(exc, settings)
                review.updated_at = datetime.now(timezone.utc)
                db.commit()
    finally:
        # 释放本次申请的槽位；外部预留的不在此处释放
        if slot_held and not capacity.is_owned("review"):
            capacity.release_job("review")
        request_id_ctx.reset(token)


def evaluate_delivery(path: Path, plan: PromptPlan, settings) -> dict:
    """Compare delivered shot count, timing, ratio, and palette with the plan.

    The function probes and segments the uploaded video, samples average colours,
    and returns a structured review. It does not persist the result.
    """
    if not path.exists():
        raise FileNotFoundError("成片文件不存在")
    # 依次读取媒体元信息与镜头切分边界
    meta = media.probe(path, settings)
    segments = media.detect_shots(path, meta, settings)
    ffmpeg = media.resolve_ffmpeg(settings.ffmpeg_bin)
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg，无法抽帧回测")

    # 逐镜头在时间中点抽一帧采样平均色，作为该镜头主色
    actual = []
    for start, end in segments:
        midpoint = start + max(0.0, end - start) / 2
        actual.append(
            {
                "start_s": round(start, 3),
                "end_s": round(end, 3),
                "duration": round(max(0.0, end - start), 3),
                "color": _average_color(ffmpeg, path, midpoint),
            }
        )

    aspect_score = _aspect_score(plan.aspect_ratio, meta.width, meta.height)
    expected = plan.shots
    rows = []
    duration_scores = []
    # 实际与期望镜头按顺序一一对齐；实际镜头不足时缺失镜头计 0 分
    for index, expected_shot in enumerate(expected):
        actual_shot = actual[index] if index < len(actual) else None
        if actual_shot is None:
            rows.append(
                {
                    "index": expected_shot.index,
                    "expected_duration": expected_shot.duration,
                    "actual_duration": None,
                    "duration_score": 0.0,
                    "color": "",
                    "color_score": 0.0,
                    "execution_score": 0.0,
                }
            )
            duration_scores.append(0.0)
            continue
        # 时长得分 = 1 - 相对误差（分母下限 0.1 秒防除零）
        duration_score = 1.0 - min(
            1.0,
            abs(actual_shot["duration"] - expected_shot.duration)
            / max(expected_shot.duration, 0.1),
        )
        color_score = _nearest_palette_score(
            actual_shot["color"], expected_shot.color_palette
        )
        # 单镜头执行分权重：时长 70%、主色 20%、画幅 10%
        execution_score = round(
            0.7 * duration_score + 0.2 * color_score + 0.1 * aspect_score, 3
        )
        duration_scores.append(duration_score)
        rows.append(
            {
                "index": expected_shot.index,
                "expected_duration": expected_shot.duration,
                "actual_duration": actual_shot["duration"],
                "duration_score": round(duration_score, 3),
                "color": actual_shot["color"],
                "color_score": round(color_score, 3),
                "execution_score": execution_score,
            }
        )

    # 镜头覆盖率：实际识别镜头数 / 方案镜头数，封顶 100%
    coverage = min(1.0, len(actual) / len(expected)) if expected else 0.0
    # 整体执行分权重：平均时长分 80%、覆盖率 15%、画幅 5%
    execution_score = round(
        (sum(duration_scores) / len(duration_scores) if duration_scores else 0.0)
        * 0.8
        + coverage * 0.15
        + aspect_score * 0.05,
        3,
    )
    # 汇总两侧全部颜色，做整体风格相似度
    expected_palette = [
        color for shot in expected for color in (shot.color_palette or [])
    ]
    actual_palette = [shot["color"] for shot in actual if shot["color"]]
    style_score = _palette_similarity(expected_palette, actual_palette)
    warnings = []
    # 镜头数不一致时按顺序对齐，需向用户明示
    if len(actual) != len(expected):
        warnings.append(
            f"成片识别到 {len(actual)} 个镜头，方案规划 {len(expected)} 个；已按顺序对齐。"
        )
    if not actual_palette:
        warnings.append("未能从成片抽帧读取颜色，风格相似度仅供参考。")
    warnings.append("回测基于镜头时长、画幅和抽帧主色，不等同于视觉语义审核。")
    # 综合分 = 执行分 55% + 风格分 45%；风格分缺失时用执行分兜底
    overall = round(
        execution_score * 0.55
        + (style_score if style_score is not None else execution_score) * 0.45,
        3,
    )
    return {
        "summary": {
            "execution_score": execution_score,
            "style_score": style_score,
            "overall_score": overall,
            "expected_shots": len(expected),
            "actual_shots": len(actual),
            "expected_duration": round(plan.duration_s, 3),
            "actual_duration": round(meta.duration, 3),
            "width": meta.width,
            "height": meta.height,
            "aspect_score": round(aspect_score, 3),
        },
        # 色板去重后各取前 8 个用于展示
        "style": {
            "expected_palette": list(dict.fromkeys(expected_palette))[:8],
            "actual_palette": list(dict.fromkeys(actual_palette))[:8],
        },
        "shots": rows,
        "warnings": warnings,
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
    }


def _aspect_score(ratio: str, width: int, height: int) -> float:
    """Score how closely the delivered dimensions match the requested ratio."""
    if not width or not height:
        return 0.0
    try:
        left, right = ratio.split(":", 1)
        target = float(left) / float(right)
    except (ValueError, ZeroDivisionError):
        return 0.0
    actual = width / height
    # 得分 = 1 - 实际与目标比例的相对偏差
    return max(0.0, 1.0 - abs(actual - target) / max(target, 0.1))


def _average_color(ffmpeg: str, video: Path, timestamp: float) -> str:
    """Sample one frame and return its average color as a hex string."""
    # 定位到时间点抽 1 帧，缩放到 1x1 即整帧平均色，以 raw RGB 输出
    command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{max(0.0, timestamp):.3f}",
        "-i",
        str(video),
        "-frames:v",
        "1",
        "-vf",
        "scale=1:1",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]
    try:
        completed = subprocess.run(command, capture_output=True, timeout=60)
        # 前 3 字节即 RGB；失败或输出不足时返回空串，由上层按 0 分处理
        data = completed.stdout[:3]
        if completed.returncode != 0 or len(data) < 3:
            return ""
        return "#{:02x}{:02x}{:02x}".format(data[0], data[1], data[2])
    except Exception as exc:
        logger.warning("average color failed: %s", exc)
        return ""


def _hex_rgb(value: str) -> tuple[int, int, int] | None:
    """Parse a six-digit hex color, returning ``None`` for invalid input."""
    text = str(value or "").strip().lstrip("#")
    if len(text) != 6:
        return None
    try:
        return tuple(int(text[index : index + 2], 16) for index in (0, 2, 4))
    except ValueError:
        return None


def _nearest_palette_score(color: str, palette: list[str]) -> float:
    """Score a sampled color by its distance to the nearest expected palette color."""
    actual = _hex_rgb(color)
    if actual is None:
        return 0.0
    candidates = [rgb for item in palette if (rgb := _hex_rgb(item))]
    if not candidates:
        return 0.0
    # 取与色板中最接近颜色的 RGB 欧氏距离
    closest = min(
        math.sqrt(
            sum(
                (left - right) ** 2
                for left, right in zip(actual, candidate, strict=False)
            )
        )
        for candidate in candidates
    )
    # 满距离 = RGB 立方体对角线 sqrt(3*255^2)，得分 = 1 - 归一化距离
    return max(0.0, 1.0 - closest / math.sqrt(3 * 255**2))


def _palette_similarity(expected: list[str], actual: list[str]) -> float | None:
    """Average nearest-color scores across the expected palette."""
    # 过滤无效颜色；任一侧为空则无法评估风格，返回 None
    colors = [color for color in expected if _hex_rgb(color)]
    if not colors or not actual:
        return None
    # 每个期望色取与实际色板的最接近得分后求平均
    scores = [_nearest_palette_score(color, actual) for color in colors]
    return round(sum(scores) / len(scores), 3)
