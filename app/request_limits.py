"""ASGI middleware that rejects oversized request bodies before they are buffered."""

from __future__ import annotations

import json

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import Settings, get_settings

# 只有这三类方法可能携带请求体，其余方法直接放行
_BODY_METHODS = {"POST", "PUT", "PATCH"}
# 上传接口在 max_upload_mb 之外再放宽 16MB，容纳 multipart 边界与表单字段开销
_UPLOAD_OVERHEAD_BYTES = 16 * 1024 * 1024


class _BodyTooLarge(Exception):
    """Internal control-flow signal raised after a 413 response has been sent."""


def _limit_for(path: str, method: str, settings: Settings) -> int:
    """Return the byte limit for one request path and method."""
    # 非携带请求体的方法不会被实际计数（__call__ 已提前放行）
    if method not in _BODY_METHODS:
        return settings.max_request_mb * 1024 * 1024
    # 与路由层一致地把 /api/v1 前缀归一化为 /api 再匹配
    if path == "/api/v1" or path.startswith("/api/v1/"):
        path = "/api" + path[len("/api/v1") :]
    # 去掉尾部斜杠统一路径形式
    path = path.rstrip("/") or "/"
    # 视频上传接口（创建项目、交付评审上传）：上传上限 + multipart 开销
    if path == "/api/projects":
        return settings.max_upload_mb * 1024 * 1024 + _UPLOAD_OVERHEAD_BYTES
    if path.startswith("/api/prompt-projects/") and path.endswith("/reviews"):
        return settings.max_upload_mb * 1024 * 1024 + _UPLOAD_OVERHEAD_BYTES
    # 分享评论：独立的 KB 级小限额
    if path.startswith("/api/shares/") and path.endswith("/comments"):
        return settings.max_comment_body_kb * 1024
    # 其余 JSON 请求走通用限额
    return settings.max_request_mb * 1024 * 1024


class RequestBodyLimitMiddleware:
    """Enforce a per-route request-body cap for both declared and streamed sizes.

    ``Content-Length`` is checked first so ordinary oversized uploads are rejected
    without reading the body. Wrapping ``receive`` also covers chunked requests or
    clients that provide a forged/missing length header.
    """

    def __init__(self, app: ASGIApp):
        """Store the wrapped ASGI application."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Reject requests whose body exceeds the configured route limit."""
        # 非 HTTP 或不携带请求体的方法直接放行
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "").upper()
        if method not in _BODY_METHODS:
            await self.app(scope, receive, send)
            return

        settings = get_settings()
        path = scope.get("path", "")
        limit = _limit_for(path, method, settings)
        headers = Headers(scope=scope)
        # 第一道防线：核对 Content-Length，普通超大请求无需读 body 即可拒绝
        declared = headers.get("content-length")
        if declared:
            try:
                declared_length = int(declared)
                if declared_length < 0:
                    await _send_bad_length(send)
                    return
                if declared_length > limit:
                    await _send_413(send, limit)
                    return
            except ValueError:
                await _send_bad_length(send)
                return

        # 第二道防线：包装 receive 累计真实收到的字节数，
        # 覆盖 chunked 传输与伪造/缺失 Content-Length 的情况
        received = 0
        # 标记下游是否已开始回响应：决定超限时还能否补发 413
        response_started = False

        async def limited_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    # 响应尚未开始才能补发 413，否则只能直接中断
                    if not response_started:
                        await _send_413(limited_send, limit)
                    raise _BodyTooLarge()
            return message

        try:
            await self.app(scope, limited_receive, limited_send)
        except _BodyTooLarge:
            # 异常仅作控制流信号（413 已发出），此处吞掉即可
            return


async def _send_413(send: Send, limit: int) -> None:
    """Send a JSON 413 response for an oversized body."""
    # 按限额量级选择 MB/KB 作为提示单位
    label = (
        f"{limit / (1024 * 1024):.0f}MB"
        if limit >= 1024 * 1024
        else f"{limit // 1024}KB"
    )
    payload = json.dumps(
        {"detail": f"请求体超过 {label} 限制"},
        ensure_ascii=False,
    ).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(payload)).encode("ascii")),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


async def _send_bad_length(send: Send) -> None:
    """Send a JSON 400 response for an invalid Content-Length header."""
    payload = json.dumps({"detail": "Content-Length 不合法"}, ensure_ascii=False).encode(
        "utf-8"
    )
    await send(
        {
            "type": "http.response.start",
            "status": 400,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(payload)).encode("ascii")),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})
