"""SQLAlchemy persistence models for analysis, prompt, review, and generation data."""

from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    """Return the timezone-aware UTC timestamp used by persisted rows."""
    return datetime.now(timezone.utc)


class Project(Base):
    """A source video and its owned analysis, job, and audit records."""

    __tablename__ = "projects"

    # 36 位字符串 UUID 主键，由应用层生成而非依赖数据库自增
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    title: Mapped[str] = mapped_column(String(200), default="未命名项目")
    # 源视频文件在服务器磁盘上的存储路径
    source_path: Mapped[str] = mapped_column(String(500))
    # 项目状态（uploaded/analyzing/done/failed）；建索引供列表过滤与轮询查询
    status: Mapped[str] = mapped_column(String(30), default="uploaded", index=True)
    # 以下四项为 ffprobe 探测出的媒体元数据：时长（秒）、宽高（像素）、帧率
    duration: Mapped[float] = mapped_column(Float, default=0.0)
    width: Mapped[int] = mapped_column(Integer, default=0)
    height: Mapped[int] = mapped_column(Integer, default=0)
    fps: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # 任意字段更新时由 onupdate 自动刷新时间戳
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    # 从属记录一律级联删除（delete-orphan）：删项目时连带清理，避免孤儿行
    # shots 按时间轴序号排序，保证顺序稳定
    shots: Mapped[list["Shot"]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        order_by="Shot.index",
    )
    jobs: Mapped[list["Job"]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
    )
    # 手工编辑产生的审计事件流，供分析质量看板统计
    edit_events: Mapped[list["ShotEditEvent"]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
    )


class Shot(Base):
    """One ordered, contiguous interval of an analyzed source video."""

    __tablename__ = "shots"

    # 自增整型主键，镜头在库内的唯一标识
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # 所属项目外键；数据库层同样声明 CASCADE，与 ORM 级联双保险
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    # 时间轴序号（从 0 开始），关系加载时按它排序
    index: Mapped[int] = mapped_column(Integer)
    # 镜头起止时间，单位秒
    start_s: Mapped[float] = mapped_column(Float)
    end_s: Mapped[float] = mapped_column(Float)
    # 关键帧图片路径，空串表示尚未提取
    keyframe_path: Mapped[str] = mapped_column(String(500), default="")
    # 该镜头时间范围内的台词（ASR 结果），无则为空串
    transcript: Mapped[str] = mapped_column(Text, default="")
    # 来源判定：filmed / ai_generated / code_generated / unknown
    origin: Mapped[str] = mapped_column(String(30), default="unknown")
    # 来源判定置信度，取值 0~1
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    # 规范化视觉分析结果，结构对应 schemas.ShotAnalysis
    analysis: Mapped[dict] = mapped_column(JSON, default=dict)

    project: Mapped["Project"] = relationship(back_populates="shots")


class Job(Base):
    """A durable full-analysis or targeted timeline re-analysis job."""

    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    # 细粒度进度：step 是当前阶段名，progress 是 0~1 完成度，供前端轮询展示
    status: Mapped[str] = mapped_column(String(30), default="queued", index=True)
    step: Mapped[str] = mapped_column(String(50), default="queued")
    progress: Mapped[float] = mapped_column(Float, default=0.0)
    # 失败原因文本，成功时为空串
    error: Mapped[str] = mapped_column(Text, default="")
    # 执行指标杂项（耗时、token 用量、降级原因等）
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    project: Mapped["Project"] = relationship(back_populates="jobs")


class PromptProject(Base):
    """Prompt-generation inputs, reference snapshot, output plan, and lifecycle state."""

    __tablename__ = "prompt_projects"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    title: Mapped[str] = mapped_column(String(200), default="未命名提示词")
    # 溯源的源分析项目；SET NULL：源项目被删后提示词项目本身保留
    source_project_id: Mapped[str | None] = mapped_column(
        ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # 参考模式：style 只取风格 / structure 取结构 / full 全量参考
    reference_mode: Mapped[str] = mapped_column(String(20), default="style")
    # 创建时冻结的参考配方快照，隔离源项目后续修改对提示词的影响
    reference_snapshot_json: Mapped[dict] = mapped_column(JSON, default=dict)
    # 实体一致性设定（角色/产品/服装/场景），结构对应 schemas.EntityBible
    entity_bible_json: Mapped[dict] = mapped_column(JSON, default=dict)
    # 用户填写的生成需求，结构对应 schemas.PromptBrief
    brief_json: Mapped[dict] = mapped_column(JSON, default=dict)
    # 生成的提示词计划，结构对应 schemas.PromptPlan
    plan_json: Mapped[dict] = mapped_column(JSON, default=dict)
    # 计划生成任务的进度与错误字段，语义同 Job
    status: Mapped[str] = mapped_column(String(30), default="queued", index=True)
    step: Mapped[str] = mapped_column(String(50), default="queued")
    progress: Mapped[float] = mapped_column(Float, default=0.0)
    error: Mapped[str] = mapped_column(Text, default="")
    metrics: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    # 从属资源全部级联删除；versions 按版本号升序，generation_jobs 按创建时间倒序
    versions: Mapped[list["PromptVersion"]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        order_by="PromptVersion.version",
    )
    reviews: Mapped[list["DeliveryReview"]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
    )
    shares: Mapped[list["PromptShare"]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
    )
    generation_jobs: Mapped[list["GenerationJob"]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        order_by="GenerationJob.created_at.desc()",
    )


class PromptVersion(Base):
    """An immutable snapshot of a prompt project's brief, bible, and plan."""

    __tablename__ = "prompt_versions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    prompt_project_id: Mapped[str] = mapped_column(
        ForeignKey("prompt_projects.id", ondelete="CASCADE"), index=True
    )
    # 同一提示词项目内递增的版本号，从 1 开始
    version: Mapped[int] = mapped_column(Integer)
    # 快照来源标记（manual 手动保存、regenerate 重新生成等）
    source: Mapped[str] = mapped_column(String(40), default="manual")
    title: Mapped[str] = mapped_column(String(200), default="")
    # 三份 JSON 均为创建时的深拷贝，保证版本一经落库不再随项目变化
    brief_json: Mapped[dict] = mapped_column(JSON, default=dict)
    entity_bible_json: Mapped[dict] = mapped_column(JSON, default=dict)
    plan_json: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    project: Mapped["PromptProject"] = relationship(back_populates="versions")


class DeliveryReview(Base):
    """A delivered-video upload evaluated against the current prompt plan."""

    __tablename__ = "delivery_reviews"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    prompt_project_id: Mapped[str] = mapped_column(
        ForeignKey("prompt_projects.id", ondelete="CASCADE"), index=True
    )
    # 交付视频的展示文件名与磁盘存储路径
    filename: Mapped[str] = mapped_column(String(300), default="")
    source_path: Mapped[str] = mapped_column(String(500), default="")
    status: Mapped[str] = mapped_column(String(30), default="queued", index=True)
    step: Mapped[str] = mapped_column(String(50), default="queued")
    progress: Mapped[float] = mapped_column(Float, default=0.0)
    error: Mapped[str] = mapped_column(Text, default="")
    # 评审详情（与提示词计划的对比结论、逐镜头评估等）
    result_json: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    project: Mapped["PromptProject"] = relationship(back_populates="reviews")


class PromptShare(Base):
    """A tokenized, optionally expiring read or comment share link."""

    __tablename__ = "prompt_shares"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    prompt_project_id: Mapped[str] = mapped_column(
        ForeignKey("prompt_projects.id", ondelete="CASCADE"), index=True
    )
    # 固定到的历史版本；SET NULL：版本被删后分享回退展示当前内容
    version_id: Mapped[str | None] = mapped_column(
        ForeignKey("prompt_versions.id", ondelete="SET NULL"), nullable=True
    )
    # 随机令牌，充当分享 URL 的 bearer 凭证；唯一索引加速按令牌查询
    token: Mapped[str] = mapped_column(String(48), unique=True, index=True)
    # read 只读 / comment 允许留言
    permission: Mapped[str] = mapped_column(String(20), default="read")
    # 过期与撤销时间戳；为空分别表示永不过期、未撤销
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    project: Mapped["PromptProject"] = relationship(back_populates="shares")
    comments: Mapped[list["PromptComment"]] = relationship(
        back_populates="share",
        cascade="all, delete-orphan",
    )


class PromptComment(Base):
    """A comment attached to one active share token."""

    __tablename__ = "prompt_comments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    share_id: Mapped[str] = mapped_column(
        ForeignKey("prompt_shares.id", ondelete="CASCADE"), index=True
    )
    # 分享页匿名访客的昵称，未填写时默认"访客"
    author: Mapped[str] = mapped_column(String(80), default="访客")
    content: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    share: Mapped["PromptShare"] = relationship(back_populates="comments")


class ShotTemplate(Base):
    """A reusable shot style saved from a completed reverse-analysis shot."""

    __tablename__ = "shot_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # 模板库中用户可见的元数据（名称/描述/分类/标签）；名称与分类建索引供筛选
    name: Mapped[str] = mapped_column(String(100), index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(50), default="自定义", index=True)
    tags: Mapped[list[str]] = mapped_column(JSON, default=list)

    # 从已完成镜头的分析中复制的风格参数，套用到其他镜头时逐字段覆盖
    shot_type: Mapped[str] = mapped_column(String(80), default="")
    camera_movement: Mapped[str] = mapped_column(String(100), default="")
    lighting: Mapped[str] = mapped_column(String(200), default="")
    visual_style: Mapped[str] = mapped_column(String(300), default="")
    color_palette: Mapped[list[str]] = mapped_column(JSON, default=list)
    prompt_template: Mapped[str] = mapped_column(Text, default="")
    negative_prompt: Mapped[str] = mapped_column(Text, default="")
    transition: Mapped[str] = mapped_column(String(100), default="")
    remake_notes: Mapped[str] = mapped_column(Text, default="")

    # 出处仅作展示（无外键约束）：源项目删除后模板仍然保留
    source_project_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True
    )
    source_shot_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class ShotEditEvent(Base):
    """Immutable audit record used by the future analysis-quality dashboard."""

    __tablename__ = "shot_edit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    # 目标镜头可能已被合并/删除，故两列均可空；shot_index 冗余记录便于追溯
    shot_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    shot_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 事件来源：manual_edit 手工编辑 / split 拆分 / merge 合并等
    source: Mapped[str] = mapped_column(String(40), default="manual_edit")
    # 本次编辑的字段级变更明细（改了哪些字段、前后值）
    changes: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    project: Mapped["Project"] = relationship(back_populates="edit_events")


class GenerationJob(Base):
    """A durable video-generation run for one prompt project."""

    __tablename__ = "generation_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    prompt_project_id: Mapped[str] = mapped_column(
        ForeignKey("prompt_projects.id", ondelete="CASCADE"), index=True
    )
    # 视频生成提供方（mock 或真实厂商）及具体模型名
    provider: Mapped[str] = mapped_column(String(40), default="mock")
    model: Mapped[str] = mapped_column(String(80), default="")
    status: Mapped[str] = mapped_column(String(30), default="queued", index=True)
    step: Mapped[str] = mapped_column(String(50), default="queued")
    progress: Mapped[float] = mapped_column(Float, default=0.0)
    error: Mapped[str] = mapped_column(Text, default="")
    # 提交的生成参数与逐镜头产出结果
    request_json: Mapped[dict] = mapped_column(JSON, default=dict)
    result_json: Mapped[dict] = mapped_column(JSON, default=dict)
    # 幂等键：唯一约束拦截客户端重试导致的重复建任务
    idempotency_key: Mapped[str | None] = mapped_column(
        String(120), nullable=True, unique=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    project: Mapped["PromptProject"] = relationship(back_populates="generation_jobs")


class TaskRun(Base):
    """A durable queue entry used to claim and recover background work."""

    __tablename__ = "task_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    # 任务类型（analysis / prompt_generation / generation / review 等）
    kind: Mapped[str] = mapped_column(String(40), index=True)
    # 关联的业务对象 ID（项目或提示词项目），领取后据此加载上下文
    ref_id: Mapped[str] = mapped_column(String(36), index=True)
    # 触发该任务的请求 ID，用于链路追踪
    request_id: Mapped[str] = mapped_column(String(80), default="")
    payload_json: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(30), default="queued", index=True)
    # 已尝试次数与上限，超过上限标记为失败不再重试
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=2)
    # 下次可被领取的时间：失败重试时会推后该时间以实现退避
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # 租约截止时间：超时未续期视为 worker 崩溃，任务可被其他 worker 回收重跑
    lease_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 当前持有租约的 worker 标识与最近一次失败原因
    worker_id: Mapped[str] = mapped_column(String(80), default="")
    last_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
