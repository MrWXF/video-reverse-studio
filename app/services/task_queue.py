"""Durable background-task queue with atomic claims, leases, and restart recovery."""

from __future__ import annotations

import logging
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Callable

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from ..config import get_settings
from ..db import SessionLocal
from ..models import (
    DeliveryReview,
    GenerationJob,
    Job,
    Project,
    PromptProject,
    TaskRun,
)
from . import capacity

logger = logging.getLogger(__name__)

# 本进程专属 worker 标识：任务归属校验与租约续期都依赖它
WORKER_ID = f"worker-{uuid.uuid4().hex[:10]}"
# 仍占用队列的活跃状态（可被领取、取消或恢复）
_ACTIVE_STATUSES = {"queued", "running"}
# 业务实体的终态集合：已处于终态的记录不再被覆盖写入
_TERMINAL_STATUSES = {"done", "failed", "cancelled", "succeeded", "partial"}
# 任务类型 → 容量池映射：analysis 与 timeline 共用同一个 analysis 池
_CAPACITY_KIND = {
    "analysis": "analysis",
    "timeline": "analysis",
    "prompt": "prompt",
    "review": "review",
    "generation": "generation",
}
# 进程内单例的后台调度线程及其停止信号
_dispatcher_stop = threading.Event()
_dispatcher_thread: threading.Thread | None = None


def _now() -> datetime:
    """Return an aware UTC timestamp used by queue state transitions."""
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    """Normalize SQLite's naive datetimes back to aware UTC values."""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _factory(db: Session):
    """Build a session factory bound to the same engine as an open request session."""
    # 请求会话在响应后即关闭，后台任务须用同一引擎的独立会话访问数据库
    return sessionmaker(bind=db.get_bind(), autoflush=False, expire_on_commit=False)


def enqueue(
    db: Session,
    kind: str,
    ref_id: str,
    *,
    payload: dict | None = None,
    request_id: str = "",
    max_attempts: int | None = None,
) -> TaskRun:
    """Persist a queued task or reuse the existing active task for the same reference."""
    # 幂等去重：同一 kind+ref 已有排队/运行中的任务时直接复用，避免重复入队
    existing = db.scalar(
        select(TaskRun).where(
            TaskRun.kind == kind,
            TaskRun.ref_id == ref_id,
            TaskRun.status.in_(list(_ACTIVE_STATUSES)),
        )
    )
    if existing is not None:
        return existing
    settings = get_settings()
    # 新建 queued 任务：max_attempts 未显式指定时沿用全局配置
    task = TaskRun(
        id=str(uuid.uuid4()),
        kind=kind,
        ref_id=ref_id,
        request_id=request_id[:80],
        payload_json=payload or {},
        status="queued",
        attempts=0,
        max_attempts=max_attempts or settings.task_max_attempts,
        available_at=_now(),
    )
    # 提交并刷新，取回数据库持久化后的完整行
    db.add(task)
    db.commit()
    db.refresh(task)
    return task


def schedule(background, db: Session, task: TaskRun) -> None:
    """Claim a task in the request and run it immediately after the response."""
    settings = get_settings()
    now = _now()
    # 只有仍处于 queued 的任务才能在请求内直接抢占，否则说明已被其他 worker 领取
    if task.status != "queued":
        raise RuntimeError("任务已被其他 worker 领取")
    # 就地完成抢占：置 running、尝试次数 +1、绑定本 worker 并发放租约
    task.status = "running"
    task.attempts += 1
    task.worker_id = WORKER_ID
    task.lease_until = now + timedelta(seconds=settings.task_lease_s)
    task.updated_at = now
    db.commit()
    attempts = task.attempts
    # 响应返回后由后台执行；expected_attempts 用于防止租约过期重派后旧执行者误写结果
    background.add_task(
        run_claimed,
        task.id,
        expected_attempts=attempts,
        reserved=True,
        reserved_kind=task.kind,
        session_factory=_factory(db),
    )


def cancel_for(db: Session, kind: str, ref_ids: list[str], reason: str) -> int:
    """Cancel queued/running queue rows for deleted or user-cancelled references."""
    if not ref_ids:
        return 0
    # 查出这些引用下仍处于排队/运行态的队列行
    tasks = db.scalars(
        select(TaskRun).where(
            TaskRun.kind == kind,
            TaskRun.ref_id.in_(ref_ids),
            TaskRun.status.in_(list(_ACTIVE_STATUSES)),
        )
    ).all()
    # 逐条置为 cancelled：截断原因、清空租约让执行方不再续期
    for task in tasks:
        task.status = "cancelled"
        task.last_error = reason[:1000]
        task.lease_until = None
        task.updated_at = _now()
    if tasks:
        db.commit()
    return len(tasks)


def pending_counts(session_factory: Callable[[], Session] | None = None) -> dict:
    """Return queue depth grouped by active task kind for health checks."""
    factory = session_factory or SessionLocal
    counts: dict[str, int] = {}
    try:
        # 拉取全部活跃任务，按 kind 汇总队列深度
        with factory() as db:
            tasks = db.scalars(
                select(TaskRun).where(TaskRun.status.in_(list(_ACTIVE_STATUSES)))
            ).all()
            for task in tasks:
                counts[task.kind] = counts.get(task.kind, 0) + 1
    except Exception:
        # 健康检查不能因读队列失败而报错，降级返回已统计到的部分
        logger.exception("could not read task queue depth")
    return counts


def _claim_with_factory(
    task_id: str,
    session_factory: Callable[[], Session],
    *,
    lease_s: int,
) -> bool:
    """Atomically move one queued task to running and lease it to this worker."""
    now = _now()
    with session_factory() as db:
        task = db.get(TaskRun, task_id)
        # 前置检查：任务不存在或已被领取则放弃
        if task is None or task.status != "queued":
            return False
        available = _aware(task.available_at)
        # 退避延迟未到（available_at 在未来）则本轮不可执行
        if available is not None and available > now:
            return False
        # 条件 UPDATE 抢占：仅在仍为 queued 时生效，由数据库保证原子性，避免多 worker 重复领取
        result = db.execute(
            update(TaskRun)
            .where(TaskRun.id == task_id, TaskRun.status == "queued")
            .values(
                status="running",
                attempts=TaskRun.attempts + 1,
                worker_id=WORKER_ID,
                lease_until=now + timedelta(seconds=lease_s),
                updated_at=now,
            )
        )
        db.commit()
        # rowcount==1 表示抢占成功；0 表示被其他 worker 抢先
        return result.rowcount == 1


def claim_next(
    session_factory: Callable[[], Session],
    *,
    lease_s: int,
) -> str | None:
    """Claim the oldest ready task, returning its id or ``None`` when the queue is idle."""
    with session_factory() as db:
        # 按"最早可用、最早创建"取前 20 个候选，避免全表加载
        candidates = db.scalars(
            select(TaskRun)
            .where(TaskRun.status == "queued")
            .order_by(TaskRun.available_at, TaskRun.created_at)
            .limit(20)
        ).all()
        now = _now()
        # 过滤出退避时间已到、真正可执行的候选 id（需在会话关闭前取出）
        ids = [
            task.id
            for task in candidates
            if task.available_at is None or _aware(task.available_at) <= now
        ]
    # 逐个尝试原子抢占，抢到第一个即返回
    for task_id in ids:
        if _claim_with_factory(task_id, session_factory, lease_s=lease_s):
            return task_id
    return None


def complete(
    task_id: str,
    session_factory: Callable[[], Session],
    *,
    expected_attempts: int | None = None,
) -> None:
    """Mark a successfully executed task as done when this worker still owns it."""
    with session_factory() as db:
        # 归属条件：只有任务仍在运行且属于本 worker 时才允许置 done
        statement = update(TaskRun).where(
            TaskRun.id == task_id,
            TaskRun.status == "running",
            TaskRun.worker_id == WORKER_ID,
        )
        # attempts 匹配：租约过期被重派后，旧执行者的完成写入会被拒绝
        if expected_attempts is not None:
            statement = statement.where(TaskRun.attempts == expected_attempts)
        # 完成后清空租约与 worker 归属
        db.execute(
            statement.values(
                status="done",
                lease_until=None,
                worker_id="",
                updated_at=_now(),
            )
        )
        db.commit()


def fail(
    task_id: str,
    message: str,
    session_factory: Callable[[], Session],
    *,
    retryable: bool = True,
    delay_s: float | None = None,
    expected_attempts: int | None = None,
) -> None:
    """Retry a failed task within its attempt budget when this worker still owns it."""
    settings = get_settings()
    with session_factory() as db:
        task = db.get(TaskRun, task_id)
        # 归属校验：任务丢失、不再运行、worker 不符或次数不匹配则直接放弃写入
        if (
            task is None
            or task.status != "running"
            or task.worker_id != WORKER_ID
            or (
                expected_attempts is not None
                and task.attempts != expected_attempts
            )
        ):
            return
        # 与上面校验一致的 where 条件：并发下状态若已变化则本次 UPDATE 落空
        owned = (
            TaskRun.id == task_id,
            TaskRun.status == "running",
            TaskRun.worker_id == WORKER_ID,
            TaskRun.attempts == task.attempts,
        )
        now = _now()
        # 是否重试：异常可重试且尝试次数未超预算
        retrying = retryable and task.attempts < task.max_attempts
        # 公共字段：记录错误（截断到 1000 字符）、清空租约与 worker 归属
        values = {
            "last_error": message[:1000],
            "lease_until": None,
            "worker_id": "",
            "updated_at": now,
        }
        if retrying:
            # 重新入队：available_at 推迟一个退避延迟（默认基础延迟，可被显式覆盖）
            values.update(
                status="queued",
                available_at=now
                + timedelta(
                    seconds=settings.retry_base_delay_s
                    if delay_s is None
                    else delay_s
                ),
            )
        else:
            # 重试预算耗尽：置为终态 failed
            values["status"] = "failed"
        result = db.execute(update(TaskRun).where(*owned).values(**values))
        db.commit()
        # 仅当确定进入终态且本次写入生效时，才把失败同步到用户可见的业务实体
        if result.rowcount == 1 and not retrying:
            mark_entity_failed(db, task, message)


def mark_entity_failed(
    db: Session,
    task: TaskRun,
    message: str,
    *,
    status: str = "failed",
) -> None:
    """Mirror a terminal queue failure onto the user-visible job record."""
    now = _now()
    # prompt 任务：把失败镜像到提示词项目记录
    if task.kind == "prompt":
        project = db.get(PromptProject, task.ref_id)
        # 只覆盖非终态记录，避免回写已成功/已取消的对象
        if project is not None and project.status not in _TERMINAL_STATUSES:
            project.status = status
            project.step = status
            project.error = message[:1000]
            project.updated_at = now
        db.commit()
        return
    # review 任务：镜像到交付评审记录（同样只覆盖非终态）
    if task.kind == "review":
        review = db.get(DeliveryReview, task.ref_id)
        if review is not None and review.status not in _TERMINAL_STATUSES:
            review.status = status
            review.step = status
            review.error = message[:1000]
            review.updated_at = now
        db.commit()
        return
    # generation 任务：镜像到生成任务记录（同样只覆盖非终态）
    if task.kind == "generation":
        generation = db.get(GenerationJob, task.ref_id)
        if generation is not None and generation.status not in _TERMINAL_STATUSES:
            generation.status = status
            generation.step = status
            generation.error = message[:1000]
            generation.updated_at = now
        db.commit()
        return

    # 其余 kind（analysis/timeline）：镜像到分析 Job，并级联失败所属项目
    job = db.get(Job, task.ref_id)
    if job is not None and job.status not in _TERMINAL_STATUSES:
        job.status = status
        job.step = status
        job.error = message[:1000]
        job.updated_at = now
        # payload 里有 project_id 时优先直接定位，否则回退到关系属性
        project_id = (task.payload_json or {}).get("project_id")
        project = db.get(Project, project_id) if project_id else job.project
        if project is not None and project.status not in _TERMINAL_STATUSES:
            project.status = status
    db.commit()


def _handler(task: TaskRun):
    """Resolve and invoke the service function for one queued task."""
    payload = task.payload_json or {}
    # 按 kind 分发到对应服务；import 放在分支内以避免模块级循环依赖
    if task.kind == "analysis":
        from . import pipeline

        return pipeline.run_pipeline(
            str(payload["project_id"]),
            task.ref_id,
            request_id=task.request_id or None,
        )
    if task.kind == "timeline":
        from . import timeline

        return timeline.run_timeline_reanalysis(
            str(payload["project_id"]),
            task.ref_id,
            [int(value) for value in payload.get("shot_ids", [])],
        )
    if task.kind == "prompt":
        from . import prompt_generation

        return prompt_generation.run_prompt_generation(
            task.ref_id,
            request_id=task.request_id or None,
        )
    if task.kind == "review":
        from . import delivery_review

        return delivery_review.run_delivery_review(
            task.ref_id,
            request_id=task.request_id or None,
        )
    if task.kind == "generation":
        from . import generation

        return generation.run_generation_job(
            task.ref_id,
            request_id=task.request_id or None,
        )
    # 未登记的任务类型直接抛错，交由上层 fail() 处理
    raise ValueError(f"未知任务类型：{task.kind}")


def _invoke_handler(task: TaskRun, *, reserved: bool):
    """Invoke a task handler while marking a request-reserved capacity slot."""
    if not reserved:
        # 非请求预留的任务（调度器领取）无需占用容量槽
        return _handler(task)
    # 请求预留的任务：执行期间在对应容量池显式占一个槽位
    kind = _CAPACITY_KIND.get(task.kind, task.kind)
    with capacity.claimed(kind):
        return _handler(task)


@contextmanager
def _lease_heartbeat(
    task_id: str,
    *,
    expected_attempts: int,
    session_factory: Callable[[], Session],
    lease_s: int,
):
    """Extend the lease of a long-running task without risking a stolen claim."""
    stop = threading.Event()
    # 心跳间隔取租约时长的 1/3 且不低于 5 秒，确保租约到期前能续上
    interval = max(5.0, lease_s / 3)

    def beat() -> None:
        # 周期性续租；stop.wait 同时充当可被停止信号打断的休眠
        while not stop.wait(interval):
            now = _now()
            with session_factory() as db:
                result = db.execute(
                    update(TaskRun)
                    .where(
                        TaskRun.id == task_id,
                        TaskRun.status == "running",
                        TaskRun.worker_id == WORKER_ID,
                        TaskRun.attempts == expected_attempts,
                    )
                    .values(
                        lease_until=now + timedelta(seconds=lease_s),
                        updated_at=now,
                    )
                )
                db.commit()
                # 续租落空说明任务已被收回或重派，心跳线程自行退出
                if result.rowcount != 1:
                    return

    # 守护线程后台续租，防止长任务租约过期被 recover_expired 误重派
    thread = threading.Thread(
        target=beat,
        name=f"task-lease-{task_id[:8]}",
        daemon=True,
    )
    thread.start()
    try:
        yield
    finally:
        # 任务结束时通知心跳线程退出并短暂等待收尾
        stop.set()
        thread.join(timeout=2.0)


def _execute_claimed(
    task_id: str,
    session_factory: Callable[[], Session],
    *,
    reserved: bool,
    reserved_kind: str | None = None,
    expected_attempts: int | None = None,
) -> None:
    """Execute one already-claimed task and persist its terminal queue state."""
    task_snapshot: TaskRun | None = None
    try:
        with session_factory() as db:
            task = db.get(TaskRun, task_id)
            # 执行前复核归属：状态、worker、attempts 任一不符说明已被重派，直接放弃
            if (
                task is None
                or task.status != "running"
                or task.worker_id != WORKER_ID
                or (
                    expected_attempts is not None
                    and task.attempts != expected_attempts
                )
            ):
                return
            # 复制一份脱管快照：后续执行不再依赖数据库会话的生命周期
            task_snapshot = TaskRun(
                id=task.id,
                kind=task.kind,
                ref_id=task.ref_id,
                request_id=task.request_id,
                payload_json=dict(task.payload_json or {}),
                status=task.status,
                attempts=task.attempts,
                max_attempts=task.max_attempts,
            )
        # 心跳续租的保护下真正执行任务处理器
        with _lease_heartbeat(
            task_id,
            expected_attempts=task_snapshot.attempts,
            session_factory=session_factory,
            lease_s=get_settings().task_lease_s,
        ):
            _invoke_handler(task_snapshot, reserved=reserved)
    except Exception as exc:
        # 异常统一走 fail()：可重试则按退避重新入队，否则终态并同步业务实体
        if task_snapshot is not None:
            logger.exception(
                "task failed kind=%s ref=%s",
                task_snapshot.kind,
                task_snapshot.ref_id,
            )
        fail(
            task_id,
            f"{type(exc).__name__}: {exc}",
            session_factory,
            retryable=True,
            expected_attempts=task_snapshot.attempts if task_snapshot else None,
        )
        return
    else:
        # 成功路径：置 done（内部仍有归属校验兜底）
        complete(
            task_id,
            session_factory,
            expected_attempts=task_snapshot.attempts if task_snapshot else None,
        )
    finally:
        # 请求预留的容量槽在任务结束后统一归还，防止占位泄漏
        if reserved:
            kind = reserved_kind
            if task_snapshot is not None:
                kind = _CAPACITY_KIND.get(task_snapshot.kind, task_snapshot.kind)
            capacity.release_job(
                _CAPACITY_KIND.get(kind, kind) if kind else "analysis"
            )


def run_task(
    task_id: str,
    *,
    reserved: bool = False,
    session_factory: Callable[[], Session] | None = None,
) -> bool:
    """Claim and run one task; return ``False`` when another worker already claimed it."""
    factory = session_factory or SessionLocal
    settings = get_settings()
    # 先原子抢占任务；已被其他 worker 领走则返回 False
    if not _claim_with_factory(task_id, factory, lease_s=settings.task_lease_s):
        return False
    _execute_claimed(task_id, factory, reserved=reserved)
    return True


def run_claimed(
    task_id: str,
    *,
    expected_attempts: int,
    reserved: bool = False,
    reserved_kind: str | None = None,
    session_factory: Callable[[], Session] | None = None,
) -> bool:
    """Execute a task already claimed by the request that created it."""
    factory = session_factory or SessionLocal
    with factory() as db:
        task = db.get(TaskRun, task_id)
        # 复核请求期间的抢占仍有效（未被租约超时回收或重派）
        if (
            task is None
            or task.status != "running"
            or task.worker_id != WORKER_ID
            or task.attempts != expected_attempts
        ):
            if reserved:
                # 抢占已失效：归还请求预留的容量槽，避免占位泄漏
                capacity.release_job(
                    _CAPACITY_KIND.get(
                        reserved_kind or (task.kind if task is not None else "analysis"),
                        reserved_kind or (task.kind if task is not None else "analysis"),
                    )
                )
            return False
    _execute_claimed(
        task_id,
        factory,
        reserved=reserved,
        reserved_kind=reserved_kind,
        expected_attempts=expected_attempts,
    )
    return True


def recover_expired(session_factory: Callable[[], Session] | None = None) -> int:
    """Return expired leases to the queue or fail them after exhausting attempts."""
    factory = session_factory or SessionLocal
    now = _now()
    recovered = 0
    with factory() as db:
        # 扫描所有 running 任务，逐个检查租约是否已过期
        tasks = db.scalars(select(TaskRun).where(TaskRun.status == "running")).all()
        for task in tasks:
            lease_until = _aware(task.lease_until)
            # 租约未过期：任务仍在正常执行，跳过
            if lease_until is not None and lease_until > now:
                continue
            # 租约过期：清空归属信息
            task.lease_until = None
            task.worker_id = ""
            task.updated_at = now
            if task.attempts < task.max_attempts:
                # 预算未耗尽：立即重新入队等待重试
                task.status = "queued"
                task.available_at = now
            else:
                # 预算耗尽：置终态 failed 并注明原因
                task.status = "failed"
                task.last_error = "任务租约过期且重试次数已用尽"
            recovered += 1
        db.commit()
        # 找出因"租约过期且重试耗尽"而 failed 的任务，把失败镜像到业务实体
        failed_ids = [
            task.id
            for task in db.scalars(
                select(TaskRun).where(TaskRun.status == "failed")
            ).all()
            if task.last_error == "任务租约过期且重试次数已用尽"
        ]
        for task_id in failed_ids:
            task = db.get(TaskRun, task_id)
            if task is not None:
                mark_entity_failed(db, task, task.last_error)
    return recovered


def fail_orphaned_entities(session_factory: Callable[[], Session] | None = None) -> int:
    """Fail legacy queued/running rows that have no durable queue entry."""
    factory = session_factory or SessionLocal
    message = "任务没有可恢复的队列记录，请重新提交"
    changed = 0
    with factory() as db:
        # 队列中仍活跃的 (kind, ref_id) 集合，作为"实体是否有可靠恢复路径"的判据
        active = db.scalars(
            select(TaskRun).where(TaskRun.status.in_(list(_ACTIVE_STATUSES)))
        ).all()
        active_refs = {(task.kind, task.ref_id) for task in active}
        now = _now()
        jobs = db.scalars(select(Job).where(Job.status.in_(["queued", "running"]))).all()
        for job in jobs:
            # 分析 Job 可能由 analysis 或 timeline 两类队列行驱动，任一仍活跃即跳过
            kinds = {"analysis", "timeline"}
            if any((kind, job.id) in active_refs for kind in kinds):
                continue
            job.status = "failed"
            job.step = "failed"
            job.error = message
            job.updated_at = now
            # 级联失败所属项目（仅当项目仍处于排队/运行态）
            project = db.get(Project, job.project_id)
            if project is not None and project.status in {"queued", "running"}:
                project.status = "failed"
            changed += 1
        # 提示词项目 / 交付评审 / 生成任务：同样的孤儿判定——活跃却无队列记录则判失败
        prompts = db.scalars(
            select(PromptProject).where(PromptProject.status.in_(["queued", "running"]))
        ).all()
        for project in prompts:
            if ("prompt", project.id) in active_refs:
                continue
            project.status = "failed"
            project.step = "failed"
            project.error = message
            project.updated_at = now
            changed += 1
        reviews = db.scalars(
            select(DeliveryReview).where(DeliveryReview.status.in_(["queued", "running"]))
        ).all()
        for review in reviews:
            if ("review", review.id) in active_refs:
                continue
            review.status = "failed"
            review.step = "failed"
            review.error = message
            review.updated_at = now
            changed += 1
        generations = db.scalars(
            select(GenerationJob).where(GenerationJob.status.in_(["queued", "running"]))
        ).all()
        for job in generations:
            if ("generation", job.id) in active_refs:
                continue
            job.status = "failed"
            job.step = "failed"
            job.error = message
            job.updated_at = now
            changed += 1
        # 有变更才提交，减少无谓的写事务
        if changed:
            db.commit()
    return changed


def _dispatch_loop() -> None:
    """Continuously claim queued tasks until application shutdown."""
    settings = get_settings()
    # 以轮询间隔驱动调度循环；wait 同时充当可被停止信号打断的休眠
    while not _dispatcher_stop.wait(settings.task_poll_interval_s):
        try:
            # 每轮先回收过期租约，再领取并执行新任务
            recover_expired(SessionLocal)
            # 单轮最多连做 8 个任务以消化积压，队列空了就提前结束本轮
            for _ in range(8):
                task_id = claim_next(SessionLocal, lease_s=settings.task_lease_s)
                if task_id is None:
                    break
                _execute_claimed(task_id, SessionLocal, reserved=False)
        except Exception:
            # 单轮异常只记日志，调度循环本身不退出
            logger.exception("task dispatcher iteration failed")


def start_dispatcher() -> None:
    """Recover expired work and start the process-local dispatcher thread once."""
    global _dispatcher_thread
    # 启动即恢复：先回收过期租约、清理无队列记录的孤儿实体
    recover_expired()
    fail_orphaned_entities()
    # 幂等保护：调度线程已存活则不再重复启动
    if _dispatcher_thread is not None and _dispatcher_thread.is_alive():
        return
    _dispatcher_stop.clear()
    # 守护线程：随主进程退出，不阻塞应用关闭
    _dispatcher_thread = threading.Thread(
        target=_dispatch_loop,
        name="task-dispatcher",
        daemon=True,
    )
    _dispatcher_thread.start()


def stop_dispatcher() -> None:
    """Signal the dispatcher thread to stop during application shutdown."""
    # 置停止信号并等待线程退出；最多等 2 秒，超时则随进程一起结束
    _dispatcher_stop.set()
    if _dispatcher_thread is not None and _dispatcher_thread.is_alive():
        _dispatcher_thread.join(timeout=2.0)
