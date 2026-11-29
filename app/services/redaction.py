"""Remove credentials and local paths from user-visible error messages."""

import re
from pathlib import Path

from ..config import PROJECT_ROOT, Settings

# 通用脱敏规则：Bearer 令牌 / sk- 密钥 / key、password 赋值 / 分享令牌 URL
_SECRET_PATTERNS = (
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1***"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "sk-***"),
    (re.compile(r"(?i)(api[_-]?key\s*[=:]\s*)[^\s,;]+"), r"\1***"),
    (re.compile(r"(?i)(password\s*[=:]\s*)[^\s,;]+"), r"\1***"),
    (re.compile(r"(?i)(/share/|/api/shares/)[A-Za-z0-9_-]+"), r"\1<token>"),
)


def redact_text(
    value: object,
    settings: Settings | None = None,
    *,
    limit: int = 2000,
) -> str:
    """Remove local paths and credentials from user-visible error text."""
    text = str(value or "")
    # 路径脱敏的替换优先级：data_dir > 应用根 > 用户主目录（越具体的越先替换）
    roots: list[tuple[Path, str]] = [(PROJECT_ROOT, "<APP_ROOT>")]
    if settings is not None:
        roots.insert(0, (settings.data_dir, "<DATA_DIR>"))
    roots.append((Path.home(), "<HOME>"))

    for root, replacement in roots:
        # 同一路径尝试 Windows 与 posix 两种字符串写法；先替换更长的形式避免残留半截路径
        candidates = {str(root), root.as_posix()}
        for candidate in sorted(candidates, key=len, reverse=True):
            if candidate:
                text = re.sub(
                    re.escape(candidate),
                    replacement,
                    text,
                    flags=re.IGNORECASE,
                )

    if settings is not None:
        # 已配置的真实密钥明文直接整串替换，防止其出现在异常消息里
        for secret in (
            settings.llm_api_key,
            settings.asr_api_key,
            settings.video_api_key,
            settings.app_password,
        ):
            if secret:
                text = text.replace(secret, "***")

    # 最后用通用正则兜底：覆盖未配置的密钥、token= 之类的拼接形式
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    # 截断输出，限制单条日志/响应体积
    return text[:limit]


def redact_exception(
    exc: BaseException,
    settings: Settings | None = None,
    *,
    limit: int = 2000,
) -> str:
    """Redact an exception message before exposing it through logs or the API."""
    return redact_text(exc, settings, limit=limit)
