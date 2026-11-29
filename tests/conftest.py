"""Shared pytest defaults for local, authentication-free test clients."""

import os
import tempfile
from pathlib import Path

# 项目数据库为 PostgreSQL，但测试不依赖外部服务：在任何 app 模块导入之前，
# 把 DATABASE_URL 指到本次 pytest 进程专属的临时 SQLite（conftest 先于测试模块加载，
# 此处 setdefault 优先级高于 .env 文件，且不影响显式导出该变量的场景）。
_TEST_DB = Path(tempfile.gettempdir()) / f"vrs-test-{os.getpid()}.db"
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB.as_posix()}")

import pytest  # noqa: E402

from app.api.share_routes import reset_comment_limits_for_tests  # noqa: E402
from app.security import reset_auth_failures_for_tests  # noqa: E402


@pytest.fixture(autouse=True)
def explicit_insecure_test_mode(monkeypatch):
    """Opt tests into the same explicit local-development switch as ``.env``.

    Production remains fail-closed; individual security tests clear this variable
    to verify that a missing password is rejected.
    """
    monkeypatch.setenv("ALLOW_INSECURE_NO_AUTH", "true")
    reset_auth_failures_for_tests()
    reset_comment_limits_for_tests()
    yield
    reset_auth_failures_for_tests()
    reset_comment_limits_for_tests()
