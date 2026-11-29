"""Pydantic request, response, and persisted-domain schemas shared across layers."""

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# 镜头来源判定的封闭枚举
Origin = Literal["filmed", "ai_generated", "code_generated", "unknown"]
# 生成提示词的输出语言
PromptLanguage = Literal["en", "zh"]
# 参考逆向项目的模式：只取风格 / 只取结构 / 全量参考
ReferenceMode = Literal["style", "structure", "full"]
# 模板套用时可选择覆盖的字段集合
TemplateField = Literal[
    "shot_type",
    "camera_movement",
    "lighting",
    "color_palette",
    "transition",
    "prompt",
    "negative_prompt",
    "remake_notes",
]


class ShotAnalysis(BaseModel):
    """Normalized per-shot visual analysis stored on a ``Shot`` row."""

    shot_type: str = Field(default="中景", description="景别")
    camera_movement: str = Field(default="固定", description="运镜")
    subject: str = Field(default="", description="画面主体")
    scene: str = Field(default="", description="场景环境")
    visual_style: str = Field(default="", description="视觉风格")
    lighting: str = Field(default="", description="光线")
    color_palette: list[str] = Field(default_factory=list, description="主要颜色")
    origin: Origin = Field(default="unknown", description="镜头来源判定")
    confidence: float = Field(default=0.0, ge=0, le=1, description="来源判定置信度")
    evidence: list[str] = Field(default_factory=list, description="判定依据")
    prompt: str = Field(default="", description="复刻该镜头的英文提示词")
    remake_notes: str = Field(default="", description="复刻注意事项")


class TranscriptSegment(BaseModel):
    """A speech-to-text segment with start and end offsets in seconds."""

    start: float
    end: float
    text: str


class RecipeShot(BaseModel):
    """A shot entry in the derived, exportable production recipe."""

    index: int
    start_s: float
    end_s: float
    duration: float
    shot_type: str
    camera_movement: str
    subject: str
    scene: str
    visual_style: str
    lighting: str
    color_palette: list[str] = Field(default_factory=list)
    origin: str
    confidence: float
    evidence: list[str] = Field(default_factory=list)
    prompt: str
    remake_notes: str
    transcript: str = ""


class Recipe(BaseModel):
    """A complete reverse-engineering recipe derived from a finished analysis."""

    # 前七项直接取自项目与镜头数据
    title: str
    source_filename: str
    duration: float
    width: int
    height: int
    fps: float
    shots: list[RecipeShot]
    # 以下为汇总统计：切点数、每分钟切点数、平均镜头时长、节奏结论、来源分布
    cut_count: int
    cuts_per_minute: float
    avg_shot_seconds: float
    pacing: str
    origin_counts: dict[str, int]
    summary: str
    generated_at: datetime


class ReferenceContext(BaseModel):
    """The frozen reference recipe inherited by a prompt-generation project."""

    project_id: str
    mode: ReferenceMode = "style"
    # 创建提示词项目时从源分析项目冻结的配方快照
    recipe: Recipe


class EntityItem(BaseModel):
    """A reusable character, product, wardrobe item, or scene definition."""

    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=1000)
    appearance: str = Field(default="", max_length=1000)
    # 生成时必须保留的外观特征清单（跨镜头一致性硬约束）
    must_keep: list[str] = Field(default_factory=list)


class EntityBible(BaseModel):
    """Continuity definitions applied across all shots in a prompt plan."""

    # 四类实体的定义清单，生成计划时注入各镜头保持一致
    characters: list[EntityItem] = Field(default_factory=list)
    products: list[EntityItem] = Field(default_factory=list)
    wardrobe: list[EntityItem] = Field(default_factory=list)
    scenes: list[EntityItem] = Field(default_factory=list)
    # 额外的一致性规则文本（如"全程同一发型"）
    consistency_rules: list[str] = Field(default_factory=list)


class PromptBrief(BaseModel):
    """User-provided generation brief and optional reverse-project reference."""

    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(default="", max_length=200)
    idea: str = Field(min_length=2, max_length=2000)
    target_model: str = Field(default="generic", max_length=80)
    language: PromptLanguage = "en"
    # 时长限 3~120 秒、镜头数限 1~8，约束生成计划的规模
    duration_s: float = Field(default=15.0, ge=3.0, le=120.0)
    aspect_ratio: str = Field(default="16:9", max_length=20)
    shot_count: int = Field(default=4, ge=1, le=8)
    style: str = Field(default="", max_length=500)
    mood: str = Field(default="", max_length=500)
    audience: str = Field(default="", max_length=500)
    negative_prompt: str = Field(default="", max_length=1000)
    constraints: list[str] = Field(default_factory=list)
    # 可选：引用某个逆向分析项目作为参考，并选择参考模式
    reference_project_id: str | None = None
    reference_mode: ReferenceMode = "style"
    entity_bible: EntityBible = Field(default_factory=EntityBible)


class ShotAnalysisUpdate(BaseModel):
    """Partial manual edits for one shot; omitted fields remain unchanged."""

    model_config = ConfigDict(str_strip_whitespace=True)

    # PATCH 语义：None 表示不修改该字段，传值才覆盖
    shot_type: str | None = Field(default=None, max_length=80)
    camera_movement: str | None = Field(default=None, max_length=100)
    subject: str | None = Field(default=None, max_length=500)
    scene: str | None = Field(default=None, max_length=500)
    visual_style: str | None = Field(default=None, max_length=300)
    lighting: str | None = Field(default=None, max_length=200)
    color_palette: list[str] | None = Field(default=None, max_length=16)
    origin: Origin | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)
    evidence: list[str] | None = Field(default=None, max_length=20)
    prompt: str | None = Field(default=None, max_length=8000)
    remake_notes: str | None = Field(default=None, max_length=2000)
    transcript: str | None = Field(default=None, max_length=5000)


class TimelineBoundaryUpdate(BaseModel):
    """Request body for moving the boundary after one shot, in seconds."""

    boundary_s: float = Field(gt=0)


class TimelineSplitRequest(BaseModel):
    """Request body for splitting one shot at an absolute timestamp in seconds."""

    split_at: float = Field(gt=0)


class TimelineMergeRequest(BaseModel):
    """Request body identifying exactly two shots to merge."""

    # 恰好两个镜头 ID：min/max 长度双重约束请求体
    shot_ids: list[int] = Field(min_length=2, max_length=2)


class ShotTemplateSave(BaseModel):
    """Editable metadata used when saving a shot as a reusable template."""

    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=1000)
    category: str = Field(default="自定义", max_length=50)
    tags: list[str] = Field(default_factory=list, max_length=20)
    prompt_template: str | None = Field(default=None, max_length=8000)


class ShotTemplateApply(BaseModel):
    """Template and target-shot selection for a template application."""

    template_id: int = Field(ge=1)
    # 目标镜头序号列表；为空表示应用到全部镜头
    shot_indices: list[int] = Field(default_factory=list)
    # 默认只套用视觉相关字段，不含提示词正文，避免覆盖手工润色
    fields: list[TemplateField] = Field(
        default_factory=lambda: [
            "shot_type",
            "camera_movement",
            "lighting",
            "color_palette",
            "transition",
        ]
    )


class PromptShot(BaseModel):
    """One timed, editable shot in a generated prompt plan."""

    index: int = Field(default=1, ge=1)
    start_s: float = Field(default=0.0, ge=0.0)
    end_s: float = Field(default=0.0, ge=0.0)
    duration: float = Field(default=0.0, ge=0.0)
    shot_type: str = Field(default="中景")
    camera_movement: str = Field(default="固定")
    subject: str = Field(default="")
    action: str = Field(default="")
    scene: str = Field(default="")
    lighting: str = Field(default="")
    color_palette: list[str] = Field(default_factory=list)
    prompt: str = Field(default="")
    negative_prompt: str = Field(default="")
    transition: str = Field(default="")
    remake_notes: str = Field(default="")
    # 溯源的参考镜头序号（从 1 起）；锁定字段后重新生成时不会被覆盖
    source_shot_index: int | None = Field(default=None, ge=1)
    locked_fields: list[str] = Field(default_factory=list)


class PromptShotUpdate(BaseModel):
    """Partial prompt-shot edits; omitted fields remain unchanged."""

    model_config = ConfigDict(str_strip_whitespace=True)

    # PATCH 语义：None 表示不修改该字段，传值才覆盖
    shot_type: str | None = Field(default=None, max_length=80)
    camera_movement: str | None = Field(default=None, max_length=100)
    subject: str | None = Field(default=None, max_length=500)
    action: str | None = Field(default=None, max_length=1000)
    scene: str | None = Field(default=None, max_length=500)
    lighting: str | None = Field(default=None, max_length=200)
    color_palette: list[str] | None = Field(default=None, max_length=16)
    prompt: str | None = Field(default=None, max_length=8000)
    negative_prompt: str | None = Field(default=None, max_length=4000)
    transition: str | None = Field(default=None, max_length=100)
    remake_notes: str | None = Field(default=None, max_length=2000)
    locked_fields: list[str] | None = Field(default=None, max_length=30)


class GenerationJobCreate(BaseModel):
    """Selection and idempotency controls for creating a video-generation job."""

    model_config = ConfigDict(str_strip_whitespace=True)

    # 选择的镜头序号；为空表示生成全部镜头
    shot_indices: list[int] = Field(default_factory=list, max_length=100)
    aspect_ratio: str = Field(default="", max_length=20)
    model: str = Field(default="", max_length=80)
    # 幂等键：相同键的重复提交会返回已存在的任务而非新建
    idempotency_key: str | None = Field(default=None, max_length=120)


class CostEstimateRequest(BaseModel):
    """Inputs for pre-upload analysis cost estimation."""

    # 视频时长（秒），上限 10800 即 3 小时
    video_duration: float = Field(gt=0, le=10800)
    # 用户已知的镜头数；不填则按默认秒/镜头估算
    estimated_shots: int | None = Field(default=None, ge=1, le=1000)


class ShareCreate(BaseModel):
    """Share permission, optional expiry, and optional pinned version."""

    permission: Literal["read", "comment"] = "read"
    # 有效期天数；None 表示创建永久链接
    expires_in_days: int | None = Field(default=None, ge=1, le=365)
    # 固定到的版本 ID；None 表示分享始终跟随当前内容
    version_id: str | None = None


class CommentCreate(BaseModel):
    """A comment submitted through a comment-enabled share token."""

    model_config = ConfigDict(str_strip_whitespace=True)

    author: str = Field(default="访客", max_length=80)
    content: str = Field(min_length=1, max_length=2000)


class PromptPlan(BaseModel):
    """The complete, normalized output of prompt generation."""

    title: str = Field(default="")
    summary: str = Field(default="")
    target_model: str = Field(default="generic")
    language: PromptLanguage = "en"
    duration_s: float = Field(default=15.0, ge=0.0)
    aspect_ratio: str = Field(default="16:9")
    global_style: str = Field(default="")
    # 目标模型的适配参数（不同 provider 的生成建议差异）
    target_profile: dict = Field(default_factory=dict)
    shots: list[PromptShot] = Field(default_factory=list)
    # 生成过程中的假设与告警，前端原样展示给用户
    assumptions: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    # 默认取当前 UTC 时间作为计划生成时刻
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
