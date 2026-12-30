"""台账第 99 项：persistence _ENGINES/_MIGRATED 按 URL 缓存须有淘汰上限。

基线实测（2026-12-30）：全量 pytest 一轮 _ENGINES 0→57 键、_MIGRATED 57 键，
全为各测试自建临时库 URL，改前无任何淘汰路径。口径＝有界 FIFO：超
MAX_CACHED_ENGINES 时淘汰最旧引擎（dispose＋同步清 _MIGRATED），被淘汰 URL
下次使用重建并重新迁移；常用 URL 的缓存命中语义不变。
"""
from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.services.persistence import engine as eng_mod


@pytest.fixture(autouse=True)
def _restore_engine_cache():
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


def _url(tmp_path, name: str) -> str:
    return f"sqlite:///{tmp_path / name}"


def test_cache_is_bounded_and_evicts_oldest(tmp_path):
    cap = eng_mod.MAX_CACHED_ENGINES
    urls = [_url(tmp_path, f"db{i}.db") for i in range(cap + 5)]
    for u in urls:
        eng_mod.get_engine(u)
    assert len(eng_mod._ENGINES) == cap
    for u in urls[:5]:  # 最旧 5 个已被淘汰
        assert u not in eng_mod._ENGINES
    for u in urls[5:]:  # 其余仍在缓存
        assert u in eng_mod._ENGINES


def test_cached_engine_identity_is_stable(tmp_path):
    u = _url(tmp_path, "one.db")
    assert eng_mod.get_engine(u) is eng_mod.get_engine(u)


def test_eviction_clears_migrated_and_recreates_on_next_use(tmp_path):
    target = tmp_path / "victim.db"
    target.touch()
    url = f"sqlite:///{target}"
    first = eng_mod.ensure_migrated(url)
    assert url in eng_mod._MIGRATED
    # 用足量新 URL 把 victim 挤出缓存
    for i in range(eng_mod.MAX_CACHED_ENGINES + 1):
        eng_mod.get_engine(_url(tmp_path, f"flood{i}.db"))
    assert url not in eng_mod._ENGINES
    assert url not in eng_mod._MIGRATED
    # 下次使用重建引擎并重新迁移，功能面可用
    second = eng_mod.ensure_migrated(url)
    assert second is not first
    assert url in eng_mod._MIGRATED
    maker = sessionmaker(bind=second, expire_on_commit=False)
    s = maker()
    try:
        assert s.execute(text("select 1")).scalar() == 1
    finally:
        s.close()
