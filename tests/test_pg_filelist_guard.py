"""PG 跑法文件面双面漂移守卫（台账第 102 项）。

PG 测试文件面同登两处：AGENTS.md 的 Postgres 跑法行与
.github/workflows/quality.yml 的 postgres job。第 101 项正是两面漏登
一处（test_engine_cache_eviction_pg.py）而成——此前靠人工同步，日后任一
面增删文件另一面漏改即静默漂移。本守卫解析两面文件集断言一致，并断言
tests/test_engine_cache_eviction_pg.py 在两面均在位；任一面漂移即红。

跑法：pytest tests/test_pg_filelist_guard.py（纯文件解析、无需 PG 环境，
随全量套件常设运行）。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_TOKEN_RE = re.compile(r"tests/[\w.*]+\.py")
EVICTION_FILE = "tests/test_engine_cache_eviction_pg.py"


def _expand(tokens: list[str]) -> set[str]:
    out: set[str] = set()
    for tok in tokens:
        if "*" in tok:
            out.update(p.relative_to(ROOT).as_posix() for p in ROOT.glob(tok))
        else:
            out.add(tok)
    return out


def _agents_pg_files() -> set[str]:
    for line in (ROOT / "AGENTS.md").read_text(encoding="utf-8").splitlines():
        if "PG_ADMIN_URL" in line and "pytest" in line:
            # 只解析反引号内的命令段，行内说明文字提及的文件名不入面
            commands = [seg for seg in line.split("`") if "PG_ADMIN_URL" in seg]
            return _expand(_TOKEN_RE.findall(commands[0] if commands else line))
    raise AssertionError("AGENTS.md 未找到 PG 跑法行（PG_ADMIN_URL＋pytest）")


def _ci_pg_files() -> set[str]:
    text = (ROOT / ".github" / "workflows" / "quality.yml").read_text(encoding="utf-8")
    start = text.index("\n  postgres:\n")
    end = text.index("\n  frontend:", start)
    return _expand(_TOKEN_RE.findall(text[start:end]))


def test_pg_filelist_agents_matches_ci() -> None:
    agents = _agents_pg_files()
    ci = _ci_pg_files()
    assert agents, "AGENTS.md PG 跑法行未解析出任何测试文件"
    assert ci, "quality.yml postgres job 未解析出任何测试文件"
    assert agents == ci, (
        "PG 跑法文件面双面漂移：仅 AGENTS.md 有 "
        f"{sorted(agents - ci)}；仅 CI 有 {sorted(ci - agents)}"
        "（增删 PG 测试文件须两面同改）"
    )


def test_pg_eviction_file_in_both_faces() -> None:
    assert EVICTION_FILE in _agents_pg_files(), "AGENTS.md PG 跑法行缺第 100 项 PG 淘汰实测文件"
    assert EVICTION_FILE in _ci_pg_files(), "quality.yml postgres job 缺第 100 项 PG 淘汰实测文件"
