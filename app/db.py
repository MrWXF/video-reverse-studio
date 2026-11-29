"""Database engine setup, session lifecycle, and lightweight SQLite migrations.

项目数据库为 PostgreSQL（DATABASE_URL 必填）；SQLite 仅作为测试与嵌入式场景的兼容
目标保留——相关代码全部有方言判断，对 PG 运行时是空操作。
"""

from collections.abc import Callable, Generator
from dataclasses import dataclass

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.schema import CreateIndex, CreateTable

from .config import get_settings

settings = get_settings()
_is_sqlite = settings.db_url.startswith("sqlite")
if _is_sqlite:
    # SQLite 默认禁止跨线程复用连接，需关闭校验以适配 FastAPI 的线程池；文件库也无需连接池
    connect_args = {"check_same_thread": False}
    pool_kwargs: dict = {}
else:
    # PostgreSQL：小连接池 + 可溢出，兼顾并发请求与数据库 max_connections 上限
    connect_args = {}
    pool_kwargs = {"pool_size": 5, "max_overflow": 10, "pool_timeout": 30}
# pool_pre_ping：借出连接前先探活，自动丢弃失效连接（如数据库重启后）
engine = create_engine(
    settings.db_url, connect_args=connect_args, pool_pre_ping=True, **pool_kwargs
)
# autoflush=False 避免隐式刷新打断调用节奏；expire_on_commit=False 让提交后对象仍可读，
# 响应序列化无需回库刷新属性
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


if _is_sqlite:

    @event.listens_for(engine, "connect")
    def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
        """Enable SQLite foreign-key enforcement on every new connection."""
        cursor = dbapi_connection.cursor()
        try:
            # SQLite 默认不启用外键约束，必须逐连接显式打开
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()


class Base(DeclarativeBase):
    """Declarative base shared by all persisted models."""

    pass


def init_db() -> None:
    """Create missing tables and apply lightweight SQLite migrations on startup."""
    # 导入 models 触发所有表类注册进 Base.metadata
    from . import models  # noqa: F401

    # 先按当前模型建缺失的表，再对 SQLite 执行补丁式迁移
    Base.metadata.create_all(bind=engine)
    if engine.dialect.name == "sqlite":
        _apply_sqlite_migrations()


def _ensure_sqlite_columns(target_engine=None) -> None:
    """Add the reference columns used by prompt plans.

    The function is intentionally idempotent so it can also be called directly
    by migration tooling or maintenance scripts.
    """
    target_engine = target_engine or engine
    table = "prompt_projects"
    # 表不存在说明是全新库，create_all 已按最新结构建表，无需补列
    if table not in inspect(target_engine).get_table_names():
        return
    # 收集现有列名，只补齐缺失的列（幂等：已存在的跳过）
    columns = {column["name"] for column in inspect(target_engine).get_columns(table)}
    additions = {
        "source_project_id": "VARCHAR(36)",
        "reference_mode": "VARCHAR(20) DEFAULT 'style'",
        "reference_snapshot_json": "JSON DEFAULT '{}'",
        "entity_bible_json": "JSON DEFAULT '{}'",
    }
    with target_engine.begin() as connection:
        for name, definition in additions.items():
            if name not in columns:
                connection.execute(
                    text(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                )


def _ensure_prompt_project_foreign_key(target_engine=None) -> None:
    """Rebuild legacy ``prompt_projects`` tables so their source FK is enforced.

    SQLite cannot add a foreign key with ``ALTER TABLE``. The rebuild copies all
    existing rows to a new table, drops the old one, and restores indexes. The
    operation is skipped for incomplete legacy fixtures that never had the
    current model's non-reference columns.
    """
    target_engine = target_engine or engine
    table_name = "prompt_projects"
    inspector = inspect(target_engine)
    if table_name not in inspector.get_table_names():
        return
    existing_columns = {column["name"] for column in inspector.get_columns(table_name)}
    foreign_keys = inspector.get_foreign_keys(table_name)
    # 已存在指向 projects 的 source_project_id 外键则无需重建
    if any(
        fk.get("constrained_columns") == ["source_project_id"]
        and fk.get("referred_table") == "projects"
        for fk in foreign_keys
    ):
        return

    from . import models  # noqa: F401

    table = Base.metadata.tables[table_name]
    reference_columns = {
        "source_project_id",
        "reference_mode",
        "reference_snapshot_json",
        "entity_bible_json",
    }
    required_columns = {column.name for column in table.columns} - reference_columns
    # 老旧残缺表（缺当前模型的核心列）无法安全迁移，直接跳过
    if not required_columns <= existing_columns:
        return

    # SQLite 不能用 ALTER TABLE 加外键，只能整表重建：
    # 建影子表 -> 拷数据 -> 删旧表 -> 改名 -> 重建索引
    rebuild_name = "prompt_projects__fk_rebuild"
    create_sql = str(CreateTable(table).compile(dialect=target_engine.dialect)).strip()
    # 把建表语句的目标表名替换为影子表名
    create_sql = create_sql.replace(
        f"CREATE TABLE {table.name}", f"CREATE TABLE {rebuild_name}", 1
    )
    # 只拷贝新旧表共有的列，容忍迁移中途的结构差异
    copy_columns = [column.name for column in table.columns if column.name in existing_columns]
    column_list = ", ".join(copy_columns)

    with target_engine.connect() as connection:
        # 先关外键约束才能 DROP 旧表；结束（含异常）后必须恢复
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.commit()
        try:
            with connection.begin():
                # 清掉可能残留的半成品影子表
                connection.exec_driver_sql(f"DROP TABLE IF EXISTS {rebuild_name}")
                connection.exec_driver_sql(create_sql)
                # 搬运全部存量数据
                connection.exec_driver_sql(
                    f"INSERT INTO {rebuild_name} ({column_list}) "
                    f"SELECT {column_list} FROM {table_name}"
                )
                connection.exec_driver_sql(f"DROP TABLE {table_name}")
                connection.exec_driver_sql(
                    f"ALTER TABLE {rebuild_name} RENAME TO {table_name}"
                )
                # 表重建会连带丢失索引，此处按模型定义补回
                for index in table.indexes:
                    connection.exec_driver_sql(
                        str(CreateIndex(index).compile(dialect=target_engine.dialect))
                    )
        finally:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            connection.commit()


@dataclass(frozen=True)
class _Migration:
    """One ordered, idempotent SQLite schema migration."""

    version: int
    name: str
    apply: Callable[[object], None]


# 按版本号顺序执行的迁移清单；新增迁移时追加到元组末尾
_SQLITE_MIGRATIONS = (
    _Migration(1, "add_prompt_reference_columns", _ensure_sqlite_columns),
    _Migration(2, "enforce_prompt_source_foreign_key", _ensure_prompt_project_foreign_key),
)


def _apply_sqlite_migrations(target_engine=None) -> list[int]:
    """Apply pending SQLite migrations once and record their versions."""
    target_engine = target_engine or engine
    with target_engine.begin() as connection:
        # 迁移账本表：记录已应用的版本号，实现"只跑一次"
        connection.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name VARCHAR(200) NOT NULL,
                    applied_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        )
    with target_engine.connect() as connection:
        # 读取已应用版本集合
        applied = {
            int(row[0])
            for row in connection.execute(text("SELECT version FROM schema_migrations"))
        }

    newly_applied: list[int] = []
    # 逐条执行未应用的迁移并登记版本号
    for migration in _SQLITE_MIGRATIONS:
        if migration.version in applied:
            continue
        migration.apply(target_engine)
        # INSERT OR IGNORE 防止并发场景下重复登记
        with target_engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT OR IGNORE INTO schema_migrations (version, name) "
                    "VALUES (:version, :name)"
                ),
                {"version": migration.version, "name": migration.name},
            )
        newly_applied.append(migration.version)
    return newly_applied


def get_db() -> Generator[Session, None, None]:
    """Yield one request-scoped session and always close it afterwards."""
    # 供 FastAPI Depends 注入：每请求一个会话；
    # 这里只负责关闭，提交/回滚由路由层的会话边界决定
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
