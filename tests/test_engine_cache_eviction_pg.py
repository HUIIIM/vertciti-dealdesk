"""台账第 100 项：Postgres 池化引擎被缓存淘汰时对在途会话的影响实测。

第 99 项 FIFO 淘汰对 SQLite（NullPool）已实证安全；非 SQLite 引擎走
QueuePool（pool_size=5＋max_overflow=5），dispose 对已借出连接的回收语义
此前仅据 SQLAlchemy 文档口径（归还时关闭）、无实测。本文件在 PG 环境
可用时实测验收口径：淘汰后在途会话完成提交、新会话走重建引擎。

跑法（AGENTS.md 的 pg_plugin 同口径，PG_ADMIN_URL 指向管理库；本文件已列入
AGENTS.md 的 PG 跑法清单与 CI quality.yml 的 postgres job 常设面，台账第 101 项）：
    PG_ADMIN_URL=postgresql://dd@127.0.0.1:55432/postgres \
        pytest -p tests.pg_plugin tests/test_engine_cache_eviction_pg.py
未设 PG_ADMIN_URL 或管理连接失败时整文件 skip（不冒充实测）。
"""
from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

from app.services.persistence import engine as eng_mod

ADMIN_URL = os.environ.get("PG_ADMIN_URL", "")

pytestmark = pytest.mark.skipif(
    not ADMIN_URL, reason="未设 PG_ADMIN_URL：无 PG 环境，不冒充实测（台账第 100 项）"
)


@pytest.fixture(autouse=True)
def _restore_engine_cache() -> Iterator[None]:
    saved_engines = dict(eng_mod._ENGINES)
    saved_migrated = dict(eng_mod._MIGRATED)
    yield
    for url, eng in list(eng_mod._ENGINES.items()):
        if url not in saved_engines:
            eng_mod._ENGINES.pop(url, None)
            try:
                eng.dispose()
            except Exception:
                pass
    eng_mod._ENGINES.update(saved_engines)
    eng_mod._MIGRATED.clear()
    eng_mod._MIGRATED.update(saved_migrated)


@pytest.fixture()
def pg_url() -> Iterator[str]:
    """建一个专用测试库，返回 postgresql+psycopg URL；结束删库。"""
    try:
        admin = psycopg.connect(ADMIN_URL, autocommit=True)
    except Exception as exc:  # PG 不可达：如实 skip，不冒充实测
        pytest.skip(f"PG_ADMIN_URL 不可达：{exc}")
    name = "t100_" + uuid.uuid4().hex[:12]
    with admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    u = urlsplit(ADMIN_URL)
    url = urlunsplit(u._replace(scheme="postgresql+psycopg", path=f"/{name}", query=""))
    yield url
    eng = eng_mod._ENGINES.pop(url, None)
    if eng is not None:
        eng.dispose()
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_pg_eviction_preserves_inflight_session_and_rebuilds(pg_url: str) -> None:
    eng = eng_mod.ensure_migrated(pg_url)
    # 前提：PG 面走 QueuePool 池化（非 SQLite 的 NullPool），且迁移身份在册
    assert isinstance(eng.pool, QueuePool)
    assert pg_url in eng_mod._MIGRATED

    maker = sessionmaker(bind=eng, expire_on_commit=False)
    setup = maker()
    try:
        setup.execute(text("CREATE TABLE t100_probe (id int)"))
        setup.commit()
    finally:
        setup.close()

    inflight = maker()
    try:
        # 在途会话：插入一行，事务保持未提交（连接已借出）
        inflight.execute(text("INSERT INTO t100_probe VALUES (1)"))

        # 用足量新 URL 把目标 PG 引擎挤出缓存（触发 dispose）
        for i in range(eng_mod.MAX_CACHED_ENGINES + 1):
            eng_mod.get_engine(f"{pg_url}?application_name=flood{i}")
        assert pg_url not in eng_mod._ENGINES
        assert pg_url not in eng_mod._MIGRATED

        # 新会话走重建引擎：与旧引擎不同对象，且可独立提交
        rebuilt = eng_mod.ensure_migrated(pg_url)
        assert rebuilt is not eng
        maker2 = sessionmaker(bind=rebuilt, expire_on_commit=False)
        s2 = maker2()
        try:
            s2.execute(text("INSERT INTO t100_probe VALUES (2)"))
            s2.commit()
        finally:
            s2.close()

        # 在途会话在淘汰后仍可继续执行并完成提交（借出连接不被 dispose 强关）；
        # READ COMMITTED 下它能看到重建会话已提交的 2 与自己未提交的 1
        seen = inflight.execute(text("SELECT id FROM t100_probe ORDER BY id")).scalars().all()
        assert seen == [1, 2]
        inflight.commit()
    finally:
        inflight.close()

    # 两行均已落库（在途的 1 与重建引擎的 2）
    maker3 = sessionmaker(bind=eng_mod.get_engine(pg_url), expire_on_commit=False)
    s3 = maker3()
    try:
        ids = s3.execute(text("SELECT id FROM t100_probe ORDER BY id")).scalars().all()
        assert ids == [1, 2]
    finally:
        s3.close()
