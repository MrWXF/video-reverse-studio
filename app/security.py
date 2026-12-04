"""HTTP Basic authentication helpers and fail-closed middleware."""

import base64
import secrets
import threading
import time
from collections import deque

from starlette.datastructures import Headers
from starlette.responses import Response

from .config import get_settings

# 401/429 统一响应头：WWW-Authenticate 触发浏览器 Basic 弹窗；no-store 防止缓存认证响应
_UNAUTHORIZED_HEADERS = {
    "WWW-Authenticate": 'Basic realm="ReelReverse", charset="UTF-8"',
    "Cache-Control": "no-store",
}

# 进程内滑动窗口失败计数：客户端标识 -> 失败时间戳队列（锁保护并发读写）
_failure_lock = threading.Lock()
_failures: dict[str, deque[float]] = {}


def _client_key(scope) -> str:
    """Return a bounded client identifier used for authentication throttling."""
    client = scope.get("client")
    # 取对端 IP 作为限流键；截断到 80 字符防御异常超长地址
    return str(client[0])[:80] if client else "unknown"


def _prune_failures(entries: deque[float], now: float, window_s: int) -> None:
    """Discard authentication failures outside the sliding window."""
    cutoff = now - window_s
    # 时间戳队列按写入顺序排列，队首最旧：把窗口外的旧记录弹出即可
    while entries and entries[0] <= cutoff:
        entries.popleft()


def _retry_after(client_key: str, limit: int, window_s: int) -> int:
    """Return seconds until authentication can be retried, or zero when allowed."""
    now = time.monotonic()
    with _failure_lock:
        entries = _failures.setdefault(client_key, deque())
        _prune_failures(entries, now, window_s)
        # 未达失败上限，允许继续尝试
        if len(entries) < limit:
            return 0
        # 已超限：返回最早一条失败记录解禁的剩余秒数（+1 向上取整，至少 1 秒）
        return max(1, int(entries[0] + window_s - now) + 1)


def _record_failure(client_key: str, window_s: int) -> None:
    """Record one failed authentication attempt for the client."""
    now = time.monotonic()
    with _failure_lock:
        entries = _failures.setdefault(client_key, deque())
        _prune_failures(entries, now, window_s)
        entries.append(now)


def _clear_failures(client_key: str) -> None:
    """Clear failure history after a successful authentication."""
    with _failure_lock:
        _failures.pop(client_key, None)


def reset_auth_failures_for_tests() -> None:
    """Reset the process-local authentication failure tracker."""
    with _failure_lock:
        _failures.clear()


def decode_basic_auth(header: str) -> tuple[str, str] | None:
    """Decode an HTTP Basic header into username/password, or return ``None``."""
    # 拆分认证方案与 base64 凭据两部分
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "basic" or not token:
        return None
    try:
        # 严格校验 base64 再按 UTF-8 解码，任何格式错误都按无效凭据处理
        decoded = base64.b64decode(token, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    # RFC 7617：用户名与密码用第一个冒号分隔，密码本身允许含冒号
    username, separator, password = decoded.partition(":")
    if not separator:
        return None
    return username, password


def verify_basic_auth(header: str, username: str, password: str) -> bool:
    """Compare supplied Basic credentials in constant time."""
    credentials = decode_basic_auth(header)
    if credentials is None:
        return False
    supplied_username, supplied_password = credentials
    # compare_digest 常量时间比较：防止时序侧信道逐字节猜解用户名/密码
    user_ok = secrets.compare_digest(
        supplied_username.encode("utf-8"), username.encode("utf-8")
    )
    password_ok = secrets.compare_digest(
        supplied_password.encode("utf-8"), password.encode("utf-8")
    )
    return user_ok and password_ok


_MISSING_PASSWORD_MESSAGE = (
    "服务尚未配置 APP_PASSWORD。为防止误将无认证服务暴露到网络，"
    "默认拒绝访问；仅本地开发可显式设置 ALLOW_INSECURE_NO_AUTH=true。"
)


class BasicAuthMiddleware:
    """Require HTTP Basic credentials unless authentication is explicitly disabled.

    Health checks, static files, and token-scoped share endpoints remain public.
    An empty ``APP_PASSWORD`` is treated as a configuration error rather than an
    invitation to serve the application without authentication.
    """

    def __init__(self, app):
        """Store the wrapped ASGI application."""
        self.app = app

    async def __call__(self, scope, receive, send):
        """Allow public paths or require valid Basic credentials."""
        # 非 HTTP 作用域（websocket/lifespan）不归本中间件管，直接放行
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        settings = get_settings()
        # 公开白名单：健康检查、令牌式分享页/接口、静态资源、
        # 以及 ASR 临时音频回调（随机令牌本身就是凭据，与分享令牌同级）
        public_path = (
            scope["path"] == "/healthz"
            or scope["path"].startswith("/share/")
            or scope["path"].startswith("/api/shares/")
            or scope["path"].startswith("/static/")
            or scope["path"].startswith("/asr-audio/")
        )
        if public_path:
            await self.app(scope, receive, send)
            return

        if not settings.app_password:
            # 未配置密码时默认 fail-closed；仅显式声明允许才放行（本地开发）
            if settings.allow_insecure_no_auth:
                await self.app(scope, receive, send)
                return
            # 返回 503 配置错误，而不是静默提供无认证服务
            response = Response(
                _MISSING_PASSWORD_MESSAGE,
                status_code=503,
                headers=_UNAUTHORIZED_HEADERS,
            )
            await response(scope, receive, send)
            return

        client_key = _client_key(scope)
        retry_after = _retry_after(
            client_key,
            settings.auth_max_failures,
            settings.auth_failure_window_s,
        )
        if retry_after:
            # 已被限流的客户端直接 429，并用 Retry-After 告知还需等待的秒数
            response = Response(
                "Too Many Requests",
                status_code=429,
                headers={
                    **_UNAUTHORIZED_HEADERS,
                    "Retry-After": str(retry_after),
                },
            )
            await response(scope, receive, send)
            return

        headers = Headers(scope=scope)
        if verify_basic_auth(
            headers.get("authorization", ""),
            settings.app_username,
            settings.app_password,
        ):
            # 认证通过：清空该客户端的失败计数后放行
            _clear_failures(client_key)
            await self.app(scope, receive, send)
            return

        # 认证失败：计入滑动窗口并返回 401
        _record_failure(client_key, settings.auth_failure_window_s)
        response = Response(
            "Unauthorized",
            status_code=401,
            headers=_UNAUTHORIZED_HEADERS,
        )
        await response(scope, receive, send)
