"""pytest 会话级 DB 隔离。

pytest 在 collection 之前先加载 conftest.py，因此这里设置的 DEALDESK_DB
对所有测试模块生效（含 collection 阶段就 import app.main 的模块）。
配合 app/db.py 的连接时懒读（_db_path），测试数据永远写不到仓库根的
开发库 dealdesk.db —— 不再需要"跑前手动 rm -f dealdesk.db"。
"""
import atexit
import os
import tempfile

import pytest

_TMPDIR = tempfile.mkdtemp(prefix="dealdesk-test-")
_SESSION_DB = os.path.join(_TMPDIR, "dealdesk-test.db")
os.environ["DEALDESK_DB"] = _SESSION_DB


def _cleanup() -> None:
    try:
        if os.path.exists(_SESSION_DB):
            os.remove(_SESSION_DB)
        os.rmdir(_TMPDIR)
    except OSError:
        pass


atexit.register(_cleanup)


@pytest.fixture(autouse=True)
def _restore_session_db():
    # 记住测试开始前的 DEALDESK_DB（通常是会话级 tmp 库；test_v11 等
    # 在 setUpClass 里覆盖成自己的临时库），结束后原样恢复。
    # 注意：不能无脑重置回会话库——那样会破坏 setUpClass 的类级覆盖。
    if "DEALDESK_DB" not in os.environ:
        os.environ["DEALDESK_DB"] = _SESSION_DB
    before = os.environ["DEALDESK_DB"]
    yield
    os.environ["DEALDESK_DB"] = before


@pytest.fixture(autouse=True)
def _reset_auth_throttle():
    # 令牌失败限流是进程级状态：每个测试从零计数，避免前面测试的错令牌把后面测试封成 429
    from app.core.hardening import AUTH_THROTTLE
    AUTH_THROTTLE.reset()
    yield


@pytest.fixture(autouse=True)
def _isolate_process_globals():
    # 进程级可变全局隔离（台账第 98 项普查收口，与第 97 项 _ACCESS_STATE 同族）：
    # _robots_cache 此前靠 5 个模块各自在 install helper 里手工 clear，漏清的
    # 模块会按 host 继承前测规则（24h TTL）；RECENT_ERRORS 此前无系统复位、
    # 靠相对计数/[0] 断言凑合。统一在 conftest 前后双清，模块内手工 clear
    # 保留无害。普查全表见 tests/test_global_state_isolation.py 文件头。
    from app.core import observability
    from app.services import research_pipeline as rp
    rp._robots_cache.clear()
    observability.RECENT_ERRORS.clear()
    yield
    rp._robots_cache.clear()
    observability.RECENT_ERRORS.clear()
