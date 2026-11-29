"""Speech-to-text provider integration used by full and targeted analysis pipelines."""

import logging
from pathlib import Path

import httpx

from ..config import Settings

logger = logging.getLogger(__name__)


def transcribe(audio_path: Path, settings: Settings) -> list[dict]:
    """Dispatch to the configured ASR provider and return timed text segments."""
    provider = settings.asr_provider.lower().strip()
    # 未启用 ASR 或音频文件不存在：返回空列表表示"无台词"，不视为错误
    if provider in ("", "none") or not audio_path.exists():
        return []
    # OpenAI 兼容的一族提供方（含 dashscope/deepseek）共用同一实现
    if provider in {"openai", "openai-compatible", "compatible", "dashscope", "deepseek"}:
        return _transcribe_openai(audio_path, settings)
    logger.warning("unknown ASR provider: %s", provider)
    return []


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
