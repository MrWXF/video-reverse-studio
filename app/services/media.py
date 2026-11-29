"""ffmpeg/ffprobe helpers for probing, segmentation, keyframes, and audio extraction."""

import json
import logging
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ..config import Settings

logger = logging.getLogger(__name__)


@dataclass
class VideoMeta:
    """Basic video metadata required by segmentation and prompt analysis."""

    duration: float = 0.0
    width: int = 0
    height: int = 0
    fps: float = 0.0


def _run(cmd: list[str], timeout: int = 300) -> subprocess.CompletedProcess:
    """Run a media command with decoded output and a hard timeout."""
    # 统一的子进程封装：捕获输出、UTF-8 解码（坏字符替换）、强制超时防止 ffmpeg 挂死
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def resolve_ffmpeg(configured: str = "ffmpeg") -> str | None:
    """Resolve ffmpeg from PATH or the bundled imageio-ffmpeg package."""
    # 优先找 PATH 里的可执行文件
    found = shutil.which(configured)
    if found:
        return found
    # 降级：改用 imageio-ffmpeg 包自带的二进制
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def resolve_ffprobe(configured: str = "ffprobe") -> str | None:
    """Resolve ffprobe from PATH or beside the resolved ffmpeg executable."""
    found = shutil.which(configured)
    if found:
        return found
    # PATH 没有 ffprobe 时，尝试在 ffmpeg 可执行文件同目录下找（捆绑发行版的常见布局）
    ffmpeg = resolve_ffmpeg("ffmpeg")
    if not ffmpeg:
        return None
    suffix = "ffprobe.exe" if ffmpeg.lower().endswith(".exe") else "ffprobe"
    candidate = Path(ffmpeg).with_name(suffix)
    return str(candidate) if candidate.exists() else None


def _parse_rate(value: str | None) -> float:
    """Parse ffprobe's fractional or decimal frame-rate notation."""
    if not value:
        return 0.0
    # 分数形式（如 "30000/1001"）：分子/分母分别转 float 后相除，分母为 0 视为无效
    if "/" in value:
        num, _, den = value.partition("/")
        try:
            return float(num) / float(den) if float(den) else 0.0
        except ValueError:
            return 0.0
    try:
        return float(value)
    except ValueError:
        return 0.0


def probe(path: Path, settings: Settings) -> VideoMeta:
    """Read duration, dimensions, and FPS, falling back to ffmpeg stderr parsing."""
    # 首选 ffprobe：结构化 JSON 输出，最可靠
    ffprobe = resolve_ffprobe(settings.ffprobe_bin)
    if ffprobe:
        # -v error 抑制噪声；只取第一条视频流的宽高/帧率 + 容器级时长
        cmd = [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,avg_frame_rate:format=duration",
            "-of",
            "json",
            str(path),
        ]
        try:
            completed = _run(cmd, timeout=60)
            data = json.loads(completed.stdout or "{}")
            # streams[0] 即第一条视频流；duration 位于 format（容器）层级
            stream = (data.get("streams") or [{}])[0]
            container = data.get("format") or {}
            return VideoMeta(
                duration=float(container.get("duration") or 0.0),
                width=int(stream.get("width") or 0),
                height=int(stream.get("height") or 0),
                fps=_parse_rate(stream.get("avg_frame_rate")),
            )
        except Exception as exc:
            # ffprobe 失败不致命：降级到解析 ffmpeg stderr 的路径
            logger.warning("ffprobe failed, falling back to ffmpeg: %s", exc)

    # 降级路径：ffprobe 缺失/失败时，用 ffmpeg -i 的输出横幅做正则解析
    ffmpeg = resolve_ffmpeg(settings.ffmpeg_bin)
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg，请安装 imageio-ffmpeg 或系统 ffmpeg")

    completed = _run([ffmpeg, "-hide_banner", "-i", str(path)], timeout=60)
    text = completed.stderr or ""
    duration = 0.0
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if match:
        # 时:分:秒 换算成秒
        duration = (
            int(match.group(1)) * 3600
            + int(match.group(2)) * 60
            + float(match.group(3))
        )
    # 从 "Video: ... 1920x1080 ... 25 fps" 中提取分辨率与帧率
    size = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", text)
    fps_match = re.search(r"([\d.]+)\s*fps", text)
    return VideoMeta(
        duration=duration,
        width=int(size.group(1)) if size else 0,
        height=int(size.group(2)) if size else 0,
        fps=float(fps_match.group(1)) if fps_match else 0.0,
    )


def merge_short_shots(
    boundaries: list[float], min_seconds: float
) -> list[tuple[float, float]]:
    """Remove interior cut points that would create shots below the minimum duration."""
    # 去重并排序切点；round 到 3 位小数消除浮点抖动导致的重复
    points = sorted({round(point, 3) for point in boundaries})
    if len(points) < 2:
        return []
    merged = [points[0]]
    # 贪心扫描内部切点：距上一个保留点不足 min_seconds 的切点直接丢弃
    for point in points[1:-1]:
        if point - merged[-1] >= min_seconds:
            merged.append(point)
    # 末尾切点与上一保留点间距过短时删掉该保留点，让尾段并入前一段
    if len(merged) > 1 and points[-1] - merged[-1] < min_seconds:
        merged.pop()
    merged.append(points[-1])
    # 相邻切点两两配对，组成 (start, end) 区间列表
    return [(merged[i], merged[i + 1]) for i in range(len(merged) - 1)]


def cap_shots(
    segments: list[tuple[float, float]], max_shots: int
) -> list[tuple[float, float]]:
    """Evenly resplit a timeline when scene detection exceeds the shot limit."""
    if not segments or len(segments) <= max_shots:
        return segments
    # 超出镜头数上限：放弃检测到的切点，改为在总时长上等宽重切
    start = segments[0][0]
    end = segments[-1][1]
    step = (end - start) / max_shots
    return [(start + i * step, start + (i + 1) * step) for i in range(max_shots)]


def fallback_segments(
    duration: float, max_shots: int, target_seconds: float = 6.0
) -> list[tuple[float, float]]:
    """Create evenly spaced fallback segments when scene detection cannot run."""
    # 时长未知：退化为单个固定 6 秒的区间
    if duration <= 0:
        return [(0.0, target_seconds)]
    # 镜头数 = min(上限, 时长/目标秒数)；round 结果为 0 时至少 1 段
    count = max(1, min(max_shots, round(duration / target_seconds) or 1))
    step = duration / count
    return [(i * step, (i + 1) * step) for i in range(count)]


def detect_shots(path: Path, meta: VideoMeta, settings: Settings) -> list[tuple[float, float]]:
    """Detect scene cuts with ffmpeg and normalize them into valid shot intervals."""
    ffmpeg = resolve_ffmpeg(settings.ffmpeg_bin)
    cuts: list[float] = []
    if ffmpeg and meta.duration > 0:
        # 场景检测滤镜：只保留场景变化分数超过阈值的帧，showinfo 打印其时间戳
        # -an 丢弃音频加速分析；输出到 null 设备（只为拿 stderr 日志）
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-nostats",
            "-i",
            str(path),
            "-an",
            "-filter:v",
            f"select='gt(scene,{settings.scene_threshold})',showinfo",
            "-f",
            "null",
            "-",
        ]
        try:
            completed = _run(cmd, timeout=600)
            # showinfo 的时间戳输出在 stderr，用正则提取 pts_time 作为切点
            cuts = [
                float(value)
                for value in re.findall(r"pts_time:\s*([0-9.]+)", completed.stderr or "")
            ]
        except Exception as exc:
            # 检测失败不致命：后面走均匀切分的降级路径
            logger.warning("scene detection failed: %s", exc)

    # 没有可用切点（检测失败或无场景变化）：降级为按目标时长均匀切分
    if not cuts or meta.duration <= 0:
        return fallback_segments(meta.duration, settings.max_shots)

    boundaries = [0.0]
    # 过滤掉距首尾 0.15 秒以内的切点（片头片尾抖动易误检），再排序去重
    boundaries.extend(sorted({cut for cut in cuts if 0.15 < cut < meta.duration - 0.15}))
    boundaries.append(meta.duration)
    # 先合并过短镜头；仍为空则再次降级，最后限制镜头总数
    segments = merge_short_shots(boundaries, settings.min_shot_seconds)
    if not segments:
        segments = fallback_segments(meta.duration, settings.max_shots)
    return cap_shots(segments, settings.max_shots)


def extract_keyframe(ffmpeg: str, video: Path, timestamp: float, output: Path) -> None:
    """Extract and downscale one JPEG keyframe, raising when ffmpeg produces no file."""
    output.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg,
        # 覆盖已存在的输出文件
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        # -ss 放在 -i 之前：先跳到目标时间再解码，抽帧更快；负数钳为 0
        "-ss",
        f"{max(0.0, timestamp):.3f}",
        "-i",
        str(video),
        # 只取 1 帧画面
        "-frames:v",
        "1",
        # 缩放到宽 768、高度按比例取偶数（-2），控制送 LLM 的图片体积
        "-vf",
        "scale=768:-2",
        # JPEG 质量取 3（2~5 档，数值越小越清晰）
        "-q:v",
        "3",
        str(output),
    ]
    completed = _run(cmd, timeout=120)
    # 返回码非 0 或没生成文件都视为失败；错误信息只保留 stderr 末尾 300 字符
    if completed.returncode != 0 or not output.exists():
        raise RuntimeError(f"关键帧抽取失败: {(completed.stderr or '')[-300:]}")


def extract_audio(ffmpeg: str, video: Path, output: Path) -> None:
    """Extract mono 16 kHz PCM audio for speech-to-text providers."""
    output.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg,
        # 覆盖已存在的输出文件
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(video),
        # 丢弃视频流，只留音频
        "-vn",
        # 单声道、16 kHz 采样、16 位 PCM——主流语音识别服务要求的格式
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(output),
    ]
    completed = _run(cmd, timeout=300)
    # 返回码非 0 或没生成文件都视为失败；错误信息只保留 stderr 末尾 300 字符
    if completed.returncode != 0 or not output.exists():
        raise RuntimeError(f"音频抽取失败: {(completed.stderr or '')[-300:]}")
