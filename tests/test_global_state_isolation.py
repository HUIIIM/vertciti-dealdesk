"""进程级可变全局测试隔离普查（台账第 98 项）＋守卫用例。

普查口径：app/ 内全部「模块级定义、运行时被写」的进程级可变全局，
逐个核对写入点与既有测试复位口径（2026-12-29 实查）：

| 全局 | 写入点 | 复位口径 | 判定 |
|---|---|---|---|
| tophap._ACCESS_STATE | 计费链 _set_access_state | test_tophap autouse 快照/恢复（第 97 项） | 已守 |
| hardening.AUTH_THROTTLE._fails | observability 中间件 fail() | conftest autouse reset() | 已守 |
| research_pipeline._robots_cache | _robots_rules 按 host 写、24h TTL | 此前仅 5 模块 install helper 手工 clear | 本项收口：conftest autouse 前后双清 |
| observability.RECENT_ERRORS | _report appendleft（deque maxlen=100） | 此前无系统复位、靠相对计数/[0] 断言 | 本项收口：conftest autouse 前后双清 |
| persistence.engine._ENGINES/_MIGRATED | get_engine/ensure_migrated 按 URL 缓存 | 按 URL 分键＋SQLite inode 身份失效＋NullPool，自守设计 | 无需复位 |
| google_auth._jwks (lru_cache 单例) | _jwks() 懒建 | 测试以 monkeypatch 替换模块属性 _jwks、自动还原 | 无需复位 |
| providers._labels_registered / render FONT 注册旗 | 单向幂等注册（False→True） | 注册本身幂等、无数据面 | 无需复位 |
| render.charts._RGB | 仅 import 期回填品牌色 | 运行时不写 | 非可变面 |

守卫对：polluter 先写两处全局，victim 后断言两处皆空——任一隔离失效
（conftest fixture 被删/改名）victim 立即变红；文件内顺序即定义顺序。
"""
import time

from app.core import observability
from app.services import research_pipeline as rp

_MARKER = {"request_id": "global-state-leak-marker", "error": "polluter"}
_HOST = "leak.example"


def test_polluter_writes_process_globals():
    rp._robots_cache[_HOST] = (time.monotonic(), [("User-agent: *", "Disallow: /")])
    observability.RECENT_ERRORS.appendleft(dict(_MARKER))
    assert _HOST in rp._robots_cache
    assert observability.RECENT_ERRORS[0]["request_id"] == "global-state-leak-marker"


def test_victim_starts_with_clean_process_globals():
    assert _HOST not in rp._robots_cache
    assert all(e.get("request_id") != "global-state-leak-marker"
               for e in observability.RECENT_ERRORS)
    assert len(observability.RECENT_ERRORS) == 0
