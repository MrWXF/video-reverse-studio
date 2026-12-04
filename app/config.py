"""Environment-backed application settings and shared path constants."""

from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# 仓库根目录：app/ 包的上一级，用于锚定 .env、数据目录与静态资源
PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Validated runtime configuration loaded from environment variables and ``.env``."""

    model_config = SettingsConfigDict(
        # 从仓库根的 .env 读取；忽略未声明的环境变量，避免无关变量导致启动失败
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "ReelReverse"
    # Basic 认证账号；密码留空时安全中间件会 fail-closed 拒绝服务
    app_username: str = "admin"
    app_password: str = ""
    allow_insecure_no_auth: bool = False
    # 登录失败限流：滑动窗口 60 秒内最多 10 次失败，超限返回 429
    auth_max_failures: int = Field(default=10, ge=1, le=1000)
    auth_failure_window_s: int = Field(default=60, ge=1, le=3600)
    # 运行数据目录（上传文件、生成产物等）；相对路径按仓库根解析
    data_dir: Path = Field(default_factory=lambda: PROJECT_ROOT / "data")
    # PostgreSQL 连接串，格式 postgresql+psycopg://user:pass@host:5432/dbname；
    # 通过环境变量 DATABASE_URL 或 .env 提供，模板见 .env.example；留空则回退 SQLite
    database_url: str = ""

    # 文本/视觉模型提供方；mock 表示不调用外部服务，全部走确定性模拟
    llm_provider: str = "mock"
    llm_api_key: str = ""
    llm_base_url: str = ""
    llm_model: str = "gpt-4o-mini"
    vision_model: str = ""
    # 计费单价（每百万 token），用于上传前成本估算
    llm_input_price_per_million: float = Field(default=0.0, ge=0)
    llm_output_price_per_million: float = Field(default=0.0, ge=0)
    cost_currency: str = "USD"
    # 估价假设：平均每镜头 3.5 秒，消耗输入 1500 / 输出 450 token
    cost_estimate_seconds_per_shot: float = Field(default=3.5, ge=0.5, le=60.0)
    cost_estimate_prompt_tokens_per_shot: int = Field(default=1500, ge=1)
    cost_estimate_completion_tokens_per_shot: int = Field(default=450, ge=0)

    # 视频生成提供方：单请求超时 180s、2s 轮询、整体超时 600s
    video_provider: str = "mock"
    video_model: str = "mock-v1"
    video_api_key: str = ""
    video_base_url: str = ""
    video_request_timeout_s: int = Field(default=180, ge=10, le=1800)
    video_poll_interval_s: float = Field(default=2.0, ge=0.2, le=60.0)
    video_timeout_s: int = Field(default=600, ge=30, le=7200)
    # 最多 2 个并发生成任务，失败最多重试 2 次
    max_active_generation_jobs: int = Field(default=2, ge=1, le=16)
    generation_retry_attempts: int = Field(default=2, ge=1, le=5)

    # none 表示禁用语音转写，分析结果将没有台词
    asr_provider: str = "none"
    asr_api_key: str = ""
    asr_base_url: str = "https://api.openai.com/v1"
    asr_model: str = "whisper-1"
    # 本服务的公网入口（如 http://<服务器IP>:9004）。仅 dashscope filetrans 模式需要：
    # 阿里云异步转写要求公网可访问的音频 URL，应用据此拼出 /asr-audio/<随机令牌> 回调地址
    asr_public_base_url: str = ""

    ffmpeg_bin: str = "ffmpeg"
    ffprobe_bin: str = "ffprobe"
    # 请求体限额：视频上传 500MB、普通 JSON 16MB、分享评论 32KB
    max_upload_mb: int = 500
    max_request_mb: int = Field(default=16, ge=1, le=4096)
    max_comment_body_kb: int = Field(default=32, ge=1, le=1024)
    # 单项目最多 24 个镜头，防止超长视频把分析结果撑到无限大
    max_shots: int = 24
    # 场景检测阈值 0.32（ffmpeg select 场景分数）；短于 0.8s 的碎片并入相邻镜头
    scene_threshold: float = 0.32
    min_shot_seconds: float = 0.8
    # 视觉分析并发 2；单次模型请求超时 90s；同时最多 4 个分析任务
    llm_concurrency: int = 2
    request_timeout_s: int = 90
    max_active_jobs: int = Field(default=4, ge=1, le=32)
    # 应用级重试：最多 3 次，指数退避从 0.8s 起步、封顶 8s
    retry_max_attempts: int = Field(default=3, ge=1, le=8)
    retry_base_delay_s: float = Field(default=0.8, ge=0.0, le=30.0)
    retry_max_delay_s: float = Field(default=8.0, ge=0.0, le=120.0)
    prompt_catalog_file: str = ""
    # mock 故障注入：fail 全部失败 / fail_shot 到指定镜头失败 / slow 注入延迟
    mock_scenario: str = "success"
    mock_fail_shot: int = Field(default=0, ge=0)
    # SSE：15s 心跳防断连，单连接最长 900s，全局最多 32 个连接
    sse_heartbeat_s: float = Field(default=15.0, ge=2.0, le=120.0)
    sse_max_seconds: float = Field(default=900.0, ge=30.0, le=86400.0)
    sse_max_connections: int = Field(default=32, ge=1, le=1000)
    # 分享评论限流：每令牌 60 秒内最多 10 条
    share_comment_limit: int = Field(default=10, ge=1, le=1000)
    share_comment_window_s: int = Field(default=60, ge=1, le=3600)
    # 持久化任务队列：租约 120s（超期视为 worker 崩溃），2s 轮询，最多尝试 2 次
    task_lease_s: int = Field(default=120, ge=10, le=3600)
    task_poll_interval_s: float = Field(default=2.0, ge=0.2, le=60.0)
    task_max_attempts: int = Field(default=2, ge=1, le=5)

    @field_validator("data_dir")
    @classmethod
    def _resolve_data_dir(cls, value: Path) -> Path:
        """Resolve relative data paths against the repository root."""
        return value if value.is_absolute() else (PROJECT_ROOT / value).resolve()

    @property
    def db_url(self) -> str:
        """Return the configured database URL, falling back to local SQLite."""
        if self.database_url:
            return self.database_url
        # 未配置 PostgreSQL 时回退本地 SQLite（data/app.db），便于本地开发
        return f"sqlite:///{(self.data_dir / 'app.db').as_posix()}"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Load cached settings once and ensure the data directory exists."""
    settings = Settings()
    # 首次构建时顺手创建数据目录，省去部署前手动建目录
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    return settings
