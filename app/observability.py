"""Request-scoped logging context, structured JSON logs, and request-id middleware."""

import json
import logging
import re
import time
import uuid
from contextvars import ContextVar

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .services.redaction import redact_text

# 当前请求 ID：ContextVar 保证并发请求各自持值、互不串号
request_id_ctx: ContextVar[str] = ContextVar("request_id", default="")

# 匹配带令牌的分享路径：/share/<token>... 或 /api/shares/<token>...
_SHARE_PATH = re.compile(r"^(/share/|/api/shares/)[^/]+(.*)$")


def current_request_id() -> str:
    """Return the request id bound to the current execution context."""
    return request_id_ctx.get()


def safe_log_path(path: str) -> str:
    """Hide share tokens, which are bearer credentials, from access logs."""
    # 分享令牌等同 bearer 凭证，写日志前替换为 <token> 占位
    match = _SHARE_PATH.match(path)
    if match is None:
        return path
    return f"{match.group(1)}<token>{match.group(2)}"


class RequestIdFilter(logging.Filter):
    """Attach the current request id to every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Attach the active request id to the log record."""
        record.request_id = current_request_id() or "-"
        return True


class JsonFormatter(logging.Formatter):
    """Emit structured, redacted JSON log lines for application and access logs."""

    def format(self, record: logging.LogRecord) -> str:
        """Render one redacted JSON log record."""
        payload = {
            "time": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            # 消息与异常栈都先脱敏再输出，超长按 4000/8000 字符截断
            "message": redact_text(record.getMessage(), limit=4000),
            "request_id": getattr(record, "request_id", "-"),
        }
        if record.exc_info:
            payload["exception"] = redact_text(
                self.formatException(record.exc_info), limit=8000
            )
        return json.dumps(payload, ensure_ascii=False)


def configure_logging() -> None:
    """Install the JSON stream handler as the single root log handler."""
    # 清空 uvicorn 等预设 handler，保证全进程只有 JSON 一种日志格式
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    handler.addFilter(RequestIdFilter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.INFO)


def _clean_request_id(value: str | None) -> str:
    """Sanitize a caller-supplied request id or generate a new one."""
    if not value:
        return uuid.uuid4().hex
    # 只保留字母数字与 -_. 并截断 64 字符，防止恶意 ID 造成日志注入
    cleaned = "".join(char for char in value if char.isalnum() or char in "-_.")[:64]
    return cleaned or uuid.uuid4().hex


class RequestContextMiddleware:
    """Attach request tracing, API version aliasing and cache headers."""

    def __init__(self, app: ASGIApp):
        """Store the wrapped ASGI application."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Bind request tracing, rewrite versioned API paths, and log durations."""
        # 非 HTTP 作用域（websocket/lifespan）直接放行
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # 读取调用方传入的 x-request-id，便于跨服务链路串联
        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        supplied = headers.get(b"x-request-id", b"").decode("latin-1")
        request_id = _clean_request_id(supplied)
        token = request_id_ctx.set(request_id)
        started = time.monotonic()
        path = scope.get("path", "")
        api_version = "v1"

        # 版本别名：把 /api/v1/* 在内部改写为 /api/*，路由层只需注册一份
        if path == "/api/v1" or path.startswith("/api/v1/"):
            # 复制 scope 再改，避免污染原始对象
            scope = dict(scope)
            rewritten = "/api" + path[len("/api/v1") :]
            scope["path"] = rewritten
            scope["raw_path"] = rewritten.encode("latin-1")

        logger = logging.getLogger("app.request")

        async def send_with_headers(message: Message) -> None:
            """Attach tracing/security headers and static-file cache policy."""
            if message["type"] == "http.response.start":
                response_headers = list(message.get("headers", []))
                # 回显 request-id 与 API 版本，方便客户端对账
                response_headers.append((b"x-request-id", request_id.encode("latin-1")))
                response_headers.append((b"x-api-version", api_version.encode("ascii")))
                # 基础安全响应头：禁 MIME 嗅探 / 禁 iframe 嵌入 / 不带 referrer / 禁用摄像头等权限
                response_headers.append((b"x-content-type-options", b"nosniff"))
                response_headers.append((b"x-frame-options", b"DENY"))
                response_headers.append((b"referrer-policy", b"no-referrer"))
                response_headers.append(
                    (
                        b"permissions-policy",
                        b"camera=(), microphone=(), geolocation=()",
                    )
                )
                # 静态资源（带内容哈希的构建产物）允许缓存 1 小时并 stale-while-revalidate 1 天
                if path.startswith("/static/"):
                    response_headers.append(
                        (b"cache-control", b"public, max-age=3600, stale-while-revalidate=86400")
                    )
                message["headers"] = response_headers
            await send(message)

        # 访问日志：开始/结束各一条，路径先脱敏；结束日志带耗时
        logger.info(
            "request_started method=%s path=%s",
            scope.get("method", ""),
            safe_log_path(path),
        )
        try:
            await self.app(scope, receive, send_with_headers)
        finally:
            # finally 确保异常请求也会记录结束日志并恢复 ContextVar，防止串号
            logger.info(
                "request_finished method=%s path=%s duration_ms=%.1f",
                scope.get("method", ""),
                safe_log_path(path),
                (time.monotonic() - started) * 1000,
            )
            request_id_ctx.reset(token)
