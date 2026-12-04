"""Speech-to-text provider integration used by full and targeted analysis pipelines."""

import logging
import secrets
import threading
import time
from pathlib import Path

import httpx

from ..config import Settings

logger = logging.getLogger(__name__)

# dashscope filetrans 异步转写：轮询间隔与整体截止（几分钟的短视频通常数十秒完成）
_DASHSCOPE_POLL_INTERVAL_S = 3.0
_DASHSCOPE_DEADLINE_S = 300.0
# 音频临时公网令牌有效期：覆盖一次转写任务的"提交→阿里云拉取→出结果"窗口
_AUDIO_TOKEN_TTL_S = 3600.0

# dashscope 官方域名与默认模型；仅当 asr_base_url/asr_model 仍是 openai 默认值时替换，
# 避免用户只切 provider 忘改地址/模型时把请求打到 openai 端点上
_DASHSCOPE_DEFAULT_BASE = "https://dashscope.aliyuncs.com"
_DASHSCOPE_DEFAULT_MODEL = "qwen3-asr-flash-filetrans"
_OPENAI_DEFAULT_BASE = "https://api.openai.com/v1"
_OPENAI_DEFAULT_MODEL = "whisper-1"

# 进程内音频令牌注册表：token -> (音频绝对路径, 过期时间戳)。
# 令牌在转写发起时生成、1 小时后自动过期；服务重启即全部失效（只影响在途转写，可安全重跑）。
# 生产为单进程 uvicorn，注册表与后台转写任务天然同进程，无需持久化。
_audio_lock = threading.Lock()
_audio_tokens: dict[str, tuple[Path, float]] = {}


def transcribe(audio_path: Path, settings: Settings) -> list[dict]:
    """Dispatch to the configured ASR provider and return timed text segments."""
    provider = settings.asr_provider.lower().strip()
    # 未启用 ASR 或音频文件不存在：返回空列表表示"无台词"，不视为错误
    if provider in ("", "none") or not audio_path.exists():
        return []
    # 阿里云百炼 filetrans：异步提交-轮询，句级时间戳（需音频临时公网回调地址）
    if provider in {"dashscope", "dashscope-filetrans"}:
        return _transcribe_dashscope(audio_path, settings)
    # OpenAI 兼容的一族提供方（OpenAI/SiliconFlow/Groq 等）共用 multipart transcriptions 实现
    if provider in {"openai", "openai-compatible", "compatible", "deepseek"}:
        return _transcribe_openai(audio_path, settings)
    logger.warning("unknown ASR provider: %s", provider)
    return []


def register_audio_token(audio_path: Path, ttl_s: float = _AUDIO_TOKEN_TTL_S) -> str:
    """Register an audio file for token-scoped public access and return the token."""
    token = secrets.token_urlsafe(24)
    with _audio_lock:
        _prune_audio_tokens(time.time())
        _audio_tokens[token] = (audio_path.resolve(), time.time() + ttl_s)
    return token


def resolve_audio_token(token: str) -> Path | None:
    """Return the audio path bound to a live token, or ``None`` when unknown/expired."""
    with _audio_lock:
        _prune_audio_tokens(time.time())
        entry = _audio_tokens.get(token)
    return entry[0] if entry else None


def _prune_audio_tokens(now: float) -> None:
    """Drop expired entries. Caller must already hold the registry lock."""
    expired = [t for t, (_, deadline) in _audio_tokens.items() if deadline <= now]
    for token in expired:
        _audio_tokens.pop(token, None)


def _transcribe_openai(audio_path: Path, settings: Settings) -> list[dict]:
    """Call an OpenAI-compatible transcription endpoint, returning ``[]`` on failure."""
    # 允许复用 LLM 的 API Key；两边都没配置则跳过转写
    api_key = settings.asr_api_key or settings.llm_api_key
    if not api_key:
        logger.warning("ASR skipped: missing api key")
        return []

    url = settings.asr_base_url.rstrip("/") + "/audio/transcriptions"
    try:
        with httpx.Client(timeout=settings.request_timeout_s) as client:
            with audio_path.open("rb") as handle:
                response = client.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}"},
                    # verbose_json 才会返回带时间戳的 segments
                    data={"model": settings.asr_model, "response_format": "verbose_json"},
                    # 管线先把音频抽成 wav，这里统一按 audio/wav 提交
                    files={"file": (audio_path.name, handle, "audio/wav")},
                )
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:
        # ASR 失败只降级为"无台词"，不阻断整个分析流程
        logger.warning("ASR request failed: %s", exc)
        return []

    return _openai_segments(payload)


def _openai_segments(payload: dict) -> list[dict]:
    """Map a verbose_json transcription payload onto the shared segment shape."""
    segments: list[dict] = []
    for item in payload.get("segments") or []:
        # 跳过空文本段；时间戳缺失按 0 处理
        text = (item.get("text") or "").strip()
        if not text:
            continue
        segments.append(
            {
                "start": float(item.get("start") or 0.0),
                "end": float(item.get("end") or 0.0),
                "text": text,
            }
        )
    # 接口只返回整段文本（无分段）时，用一个 0~0 的兜底段承接
    if not segments and payload.get("text"):
        segments.append({"start": 0.0, "end": 0.0, "text": payload["text"].strip()})
    return segments


def _transcribe_dashscope(audio_path: Path, settings: Settings) -> list[dict]:
    """Transcribe via DashScope filetrans (submit-poll), returning ``[]`` on failure."""
    # 允许复用 LLM 的 API Key；两边都没配置则跳过转写
    api_key = settings.asr_api_key or settings.llm_api_key
    if not api_key:
        logger.warning("ASR skipped: missing api key")
        return []
    # filetrans 只接受公网可访问的音频 URL，必须配置本服务的公网入口
    if not settings.asr_public_base_url:
        logger.warning("ASR skipped: dashscope requires ASR_PUBLIC_BASE_URL")
        return []

    base = settings.asr_base_url.rstrip("/")
    if base == _OPENAI_DEFAULT_BASE:
        base = _DASHSCOPE_DEFAULT_BASE
    model = settings.asr_model or _DASHSCOPE_DEFAULT_MODEL
    if model == _OPENAI_DEFAULT_MODEL:
        model = _DASHSCOPE_DEFAULT_MODEL

    # 注册短时令牌并拼出阿里云回调拉取音频的公网地址
    token = register_audio_token(audio_path)
    file_url = f"{settings.asr_public_base_url.rstrip('/')}/asr-audio/{token}"
    try:
        result = _dashscope_submit_and_wait(base, api_key, model, file_url, settings)
        return _dashscope_segments(result) if result else []
    except Exception as exc:
        # 与 OpenAI 兼容路径一致：转写失败只降级为"无台词"
        logger.warning("ASR request failed: %s", exc)
        return []
    finally:
        # 任务结束即作废令牌，缩短音频的公网暴露窗口
        with _audio_lock:
            _audio_tokens.pop(token, None)


def _dashscope_submit_and_wait(
    base: str, api_key: str, model: str, file_url: str, settings: Settings
) -> dict | None:
    """Submit a filetrans job, poll it to completion, and fetch the result JSON."""
    headers = {"Authorization": f"Bearer {api_key}"}
    with httpx.Client(timeout=settings.request_timeout_s) as client:
        # 第一步：提交异步任务（X-DashScope-Async 声明异步模式），拿 task_id
        response = client.post(
            f"{base}/api/v1/services/audio/asr/transcription",
            headers={**headers, "X-DashScope-Async": "enable"},
            json={
                "model": model,
                "input": {"file_url": file_url},
                # 单音轨 + ITN（中文数字转阿拉伯数字），字幕更可读
                "parameters": {"channel_id": [0], "enable_itn": True},
            },
        )
        response.raise_for_status()
        task_id = (response.json().get("output") or {}).get("task_id")
        if not task_id:
            logger.warning("ASR submit missing task_id: %s", response.text[:200])
            return None

        # 第二步：轮询任务状态直到成功/失败/超时
        deadline = time.monotonic() + _DASHSCOPE_DEADLINE_S
        while time.monotonic() < deadline:
            time.sleep(_DASHSCOPE_POLL_INTERVAL_S)
            poll = client.get(f"{base}/api/v1/tasks/{task_id}", headers=headers)
            poll.raise_for_status()
            output = poll.json().get("output") or {}
            status = str(output.get("task_status") or "").upper()
            if status == "SUCCEEDED":
                # 第三步：结果 JSON 在 24 小时有效的 transcription_url 上，直接读取
                result_url = (output.get("result") or {}).get("transcription_url")
                if not result_url:
                    logger.warning("ASR task succeeded without transcription_url")
                    return None
                result = client.get(result_url)
                result.raise_for_status()
                return result.json()
            if status in {"FAILED", "UNKNOWN"}:
                logger.warning("ASR task %s: %s", status, output.get("message") or "")
                return None
        logger.warning("ASR task timed out after %.0fs", _DASHSCOPE_DEADLINE_S)
        return None


def _dashscope_segments(result: dict) -> list[dict]:
    """Map filetrans sentences (millisecond timestamps) onto the shared segment shape."""
    segments: list[dict] = []
    for transcript in result.get("transcripts") or []:
        for sentence in transcript.get("sentences") or []:
            text = (sentence.get("text") or "").strip()
            if not text:
                continue
            segments.append(
                {
                    # filetrans 的 begin_time/end_time 是毫秒，统一换算成秒
                    "start": float(sentence.get("begin_time") or 0) / 1000.0,
                    "end": float(sentence.get("end_time") or 0) / 1000.0,
                    "text": text,
                }
            )
    # 无句级结果时退回整段文本（与 OpenAI 兼容路径的兜底一致）
    if not segments:
        for transcript in result.get("transcripts") or []:
            text = (transcript.get("text") or "").strip()
            if text:
                segments.append({"start": 0.0, "end": 0.0, "text": text})
                break
    return segments
