"""Public, token-scoped endpoints for read-only and comment-enabled prompt shares."""

import hashlib
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import PROJECT_ROOT, get_settings
from ..db import get_db
from ..models import PromptComment, PromptShare, PromptVersion
from ..schemas import CommentCreate
from ..serializers import comment_payload, prompt_project_payload

router = APIRouter()
templates = Jinja2Templates(directory=str(PROJECT_ROOT / "app" / "templates"))

_comment_lock = threading.Lock()
_comment_hits: dict[str, deque[float]] = {}


def _comment_key(request: Request, token: str) -> str:
    """Build a bounded rate-limit key without retaining the raw share token."""
    # 客户端 IP 作为限流维度之一；截断控长防御异常超长值
    client = request.client.host if request.client else "unknown"
    # token 只存 SHA-256 前 16 位摘要：限流键不保留原始分享令牌
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
    return f"{client[:80]}:{digest}"


def _comment_retry_after(key: str) -> int:
    """Return seconds until another comment is allowed, or zero when allowed."""
    settings = get_settings()
    # 用单调时钟，避免系统时间回拨影响窗口计算
    now = time.monotonic()
    cutoff = now - settings.share_comment_window_s
    with _comment_lock:
        entries = _comment_hits.setdefault(key, deque())
        # 滑动窗口：清掉窗口外的旧时间戳
        while entries and entries[0] <= cutoff:
            entries.popleft()
        # 未超配额则记下本次命中并放行
        if len(entries) < settings.share_comment_limit:
            entries.append(now)
            return 0
        # 超限：返回最早一条过期所需的等待秒数（至少 1 秒），供 Retry-After 使用
        return max(1, int(entries[0] + settings.share_comment_window_s - now) + 1)


def reset_comment_limits_for_tests() -> None:
    """Reset the process-local public-comment rate limiter."""
    with _comment_lock:
        _comment_hits.clear()


def _utc(value: datetime | None) -> datetime | None:
    """Treat naive persisted datetimes as UTC for expiry comparisons."""
    if value is None:
        return None
    # 朴素时间统一补上 UTC 时区，才能与带时区的当前时间比较
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def get_active_share(db: Session, token: str) -> PromptShare:
    """Load a share token and reject revoked or expired links."""
    share = db.scalar(select(PromptShare).where(PromptShare.token == token))
    # 已吊销的链接等同于不存在（404，不泄露吊销状态）
    if share is None or share.revoked_at is not None:
        raise HTTPException(status_code=404, detail="分享链接不存在或已失效")
    expires_at = _utc(share.expires_at)
    # 过期用 410 Gone，与“从未存在”的 404 语义区分
    if expires_at and expires_at < datetime.now(timezone.utc):
        raise HTTPException(status_code=410, detail="分享链接已过期")
    return share


def _shared_project_payload(share: PromptShare, db: Session) -> dict:
    """Build a read-only payload, preferring the pinned version when one exists."""
    # 以项目当前内容为底
    payload = prompt_project_payload(share.project, include_plan=True)
    version = db.get(PromptVersion, share.version_id) if share.version_id else None
    # 固定了版本且归属一致时，用该版本快照覆盖（访问者看到的不再随项目更新）
    if version is not None and version.prompt_project_id == share.prompt_project_id:
        payload["title"] = version.title or payload["title"]
        payload["plan"] = version.plan_json or {}
        payload["brief"] = version.brief_json or {}
        payload["entity_bible"] = version.entity_bible_json or {}
        payload["version_number"] = version.version
    else:
        # 未固定版本：动态跟随项目最新内容
        payload["version_number"] = None
    # 共享视图一律只读
    payload["read_only"] = True
    # 附上分享元信息：权限、过期时间、固定版本号
    payload["share"] = {
        "permission": share.permission,
        "expires_at": share.expires_at.isoformat() if share.expires_at else None,
        "version_number": payload["version_number"],
    }
    return payload


@router.get("/share/{token}", response_class=HTMLResponse)
def share_page(token: str, request: Request, db: Session = Depends(get_db)):
    """Render the standalone share shell for a live token."""
    share = get_active_share(db, token)
    return templates.TemplateResponse(
        request,
        "share.html",
        {
            "request": request,
            "token": token,
            "title": share.project.title,
            "permission": share.permission,
        },
    )


@router.get("/api/shares/{token}")
def get_shared_prompt(token: str, db: Session = Depends(get_db)) -> dict:
    """Return the read-only project view exposed by a share token."""
    share = get_active_share(db, token)
    return _shared_project_payload(share, db)


@router.get("/api/shares/{token}/comments")
def list_shared_comments(token: str, db: Session = Depends(get_db)) -> list[dict]:
    """List comments attached to a live share in chronological order."""
    share = get_active_share(db, token)
    comments = db.scalars(
        select(PromptComment)
        .where(PromptComment.share_id == share.id)
        .order_by(PromptComment.created_at)
    ).all()
    return [comment_payload(comment) for comment in comments]


@router.post("/api/shares/{token}/comments", status_code=201)
def create_shared_comment(
    token: str,
    comment: CommentCreate,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    """Add a comment when the share token grants comment permission."""
    share = get_active_share(db, token)
    # 仅 comment 权限的链接可写，只读链接 403
    if share.permission != "comment":
        raise HTTPException(status_code=403, detail="该分享链接仅支持只读浏览")
    # 滑动窗口限流：超限返回 429 并附 Retry-After 秒数
    retry_after = _comment_retry_after(_comment_key(request, token))
    if retry_after:
        raise HTTPException(
            status_code=429,
            detail="评论过于频繁，请稍后再试",
            headers={"Retry-After": str(retry_after)},
        )
    # 作者名去空白后为空则兜底为“访客”
    item = PromptComment(
        id=str(uuid.uuid4()),
        share_id=share.id,
        author=comment.author.strip() or "访客",
        content=comment.content,
        created_at=datetime.now(timezone.utc),
    )
    # 落库后立即返回新评论
    db.add(item)
    db.commit()
    return comment_payload(item)
