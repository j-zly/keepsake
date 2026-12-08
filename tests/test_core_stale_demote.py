"""规则四·**时效降级轨**（S10-r2）：常驻条目窗口内冷到阈值 ⇒ 提名退居 / 到期自动降。

## 这块钉死的六件事（任务书 G1）

  1. 命中 0、窗口满 ⇒ 提名标 + `tier:demote-nominated:<日>` 日戳，**core 标仍在**；
     （退层轨有自己的日戳前缀，**绝不复用** `tier:auto-hot:` —— 那是晋升链的提名日）
  2. 阈值边界：hits == 阈值 ⇒ 提名，== 阈值+1 ⇒ 不提名；
  3. `exempt_tag`（`core:permanent`）⇒ 永不提名（auto_execute=true 也不动）；
  4. 提名满 buffer + auto_execute=false ⇒ 标签原样、行未删（只进 pending）；
  5. auto_execute=true ⇒ 摘 core 标、加 `tier:auto-demoted:<日>`、行仍在且正文没变；
  6. 临时 config 热读新值 + 非法值回落缺省（warning，不抛）。

fixture 与 `test_tiering.py` / `test_tiering_signal.py` 同款：真 SQLite 临时库 +
审计/备份/状态文件全指 tmp_path；命中事件直写 `ks_hit_event`（`record_hits`
只认真实时钟，窗口两端用「远小于/远大于窗口」拉开，不依赖挂钟）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

import pytest

from keepsake.core.tiering import (
    CORE_PERMANENT_TAG,
    CORE_TAG,
    AUTO_HOT_PREFIX,
    DEMOTE_CANDIDATE_TAG,
    DEMOTE_NOMINATED_PREFIX,
    resolve_tiering,
    run_tiering,
)

NOW = datetime(2026, 10, 16, 12, 0, tzinfo=timezone.utc)
TOKEN = "tiering-stale-test-token-not-a-real-secret"


# ---------------------------------------------------------------------------
# fixture：与 test_tiering.py 同款（真 SQLite + 三处外部路径全指 tmp_path）
# ---------------------------------------------------------------------------

@pytest.fixture()
def storage(tmp_path):
    from keepsake.core.sqlite import SqliteStorage

    s = SqliteStorage(path=str(tmp_path / "stale.db"), embedder=None, embed_dim=8)
    assert s.ensure_index() is not False
    return s


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("CONSOLE_AUDIT_DIR", str(tmp_path / "audit"))
    monkeypatch.setenv("CONSOLE_BACKUP_DIR", str(tmp_path / "backup"))
    monkeypatch.setenv("KEEPSAKE_TIERING_STATE", str(tmp_path / "tiering_state.json"))
    monkeypatch.setenv("CONSOLE_TOKEN", TOKEN)


def _seed(storage: Any, rows: List[Dict[str, Any]]) -> None:
    assert storage.write_fragments_batch([dict(r) for r in rows]) == len(rows)


def _seed_hits(storage: Any, key: str, n: int, *, days_ago: float = 0.0) -> None:
    """直写打点表造 n 条命中（理由同 test_tiering._seed_hits 的注释）。"""
    ts = (NOW - timedelta(days=days_ago)).isoformat()
    with storage._write() as cur:      # noqa: SLF001 —— 测试直写打点表造数据
        cur.executemany("INSERT INTO ks_hit_event (key, ts) VALUES (?, ?)",
                        [(key, ts)] * n)


def _tags(storage: Any, key: str) -> List[str]:
    row = storage.get_fragment(key) or {}
    return [t.strip() for t in str(row.get("tags", "")).split(",") if t.strip()]


def _cfg(budget: int = 100000, **stale: Any) -> Dict[str, Any]:
    return {"tiering": {"enabled": True, "batch_cap": 50, "demote_stale": stale},
            "retrieval": {"core_char_budget": budget}}


def _core(key: str, *, tags: str = "", content: str = "字" * 100,
          age_days: float = 400) -> Dict[str, Any]:
    """age_days 缺省 400（> 缺省窗口 90）：时效轨要求「挂常驻满一个窗口」，
    新条目天然 0 命中不该被提名，所以种子一律造老条目。"""
    extra = f",{tags}" if tags else ""
    created = (NOW - timedelta(days=age_days)).isoformat()
    return {"key": key, "content": content, "tags": f"{CORE_TAG}{extra}",
            "created": created}


# ① 命中 0、窗口满 ⇒ 提名标 + **退层**日戳，core 标仍在
def test_nominate_when_cold(storage):
    _seed(storage, [_core("memory:frag:a")])
    _seed_hits(storage, "memory:frag:a", 3, days_ago=400)  # 90 天窗外
    stats = run_tiering(storage, _cfg(), dry_run=False, now=NOW)
    out = stats["demote_stale"]
    assert out["nominated"]["count"] == 1
    tags = _tags(storage, "memory:frag:a")
    assert CORE_TAG in tags
    assert DEMOTE_CANDIDATE_TAG in tags
    assert f"{DEMOTE_NOMINATED_PREFIX}:2026-10-16" in tags


# ①b 红相锚：条目自带一条**晋升**日戳（真常驻条目的常态）不得被读成退层提名
def test_promote_stamp_not_read_as_stale_nomination(storage):
    """晋升戳 `tier:auto-hot:2026-10-17` 是几个月前「被提名升常驻」的痕迹。

    退层轨若复用它当自己的提名日戳，这条常驻会被判「已满 14 天缓冲」，
    auto_execute=true 时**当轮直接摘 core**（绕过缓冲期）。本用例把它钉死：
    首轮只提名、绝不降级。
    """
    key = "memory:frag:hotstamp"
    row = _core(key, tags=f"{AUTO_HOT_PREFIX}:2026-10-17")
    _seed(storage, [row])
    out = run_tiering(storage, _cfg(auto_execute=True), dry_run=False, now=NOW)["demote_stale"]
    assert out["nominated"]["count"] == 1, "首轮只能提名"
    assert out["demoted"]["count"] == 0, "不得凭晋升戳当轮降级"
    tags = _tags(storage, key)
    assert CORE_TAG in tags, "core 标必须还在"
    assert f"{DEMOTE_NOMINATED_PREFIX}:2026-10-16" in tags
    assert f"{AUTO_HOT_PREFIX}:2026-10-17" in tags, "晋升戳是历史，不动它"


# ② 阈值边界：== 阈值提名，== 阈值+1 不提名
def test_threshold_boundary(storage):
    _seed(storage, [_core("memory:frag:eq"), _core("memory:frag:over")])
    _seed_hits(storage, "memory:frag:eq", 1)   # == hit_threshold(1)
    _seed_hits(storage, "memory:frag:over", 2)  # == 阈值+1
    stats = run_tiering(storage, _cfg(), dry_run=False, now=NOW)
    out = stats["demote_stale"]
    nom = out["nominated"]["keys"]
    assert "memory:frag:eq" in nom
    assert "memory:frag:over" not in nom
    assert DEMOTE_CANDIDATE_TAG in _tags(storage, "memory:frag:eq")
    assert DEMOTE_CANDIDATE_TAG not in _tags(storage, "memory:frag:over")


# ③ core:permanent ⇒ 永不提名（auto_execute=true 也不动）
def test_exempt_tag_never_touched(storage):
    _seed(storage, [_core("memory:frag:perm", tags=CORE_PERMANENT_TAG)])
    stats = run_tiering(storage, _cfg(auto_execute=True), dry_run=False, now=NOW)
    out = stats["demote_stale"]
    assert out["exempt"] == 1
    assert out["nominated"]["count"] == 0
    assert out["demoted"]["count"] == 0
    tags = _tags(storage, "memory:frag:perm")
    assert CORE_TAG in tags
    assert DEMOTE_CANDIDATE_TAG not in tags


def _nominate(storage: Any, key: str, *, days_ago: int) -> None:
    """造一条「退层轨已提名 days_ago 天」的条目（候选标 + **退层**日戳）。"""
    stamp = (NOW - timedelta(days=days_ago)).strftime(f"{DEMOTE_NOMINATED_PREFIX}:%Y-%m-%d")
    row = _core(key, tags=f"tier:demote-candidate,{stamp}")
    _seed(storage, [row])


# ④ 提名满 buffer + auto_execute=false ⇒ 标签原样、行未删
def test_buffer_full_but_auto_execute_off(storage):
    key = "memory:frag:wait"
    _nominate(storage, key, days_ago=14)  # 恰满缺省 buffer=14
    before = storage.get_fragment(key)
    stats = run_tiering(storage, _cfg(), dry_run=False, now=NOW)
    out = stats["demote_stale"]
    assert out["pending"]["count"] == 1
    assert out["demoted"]["count"] == 0
    after = storage.get_fragment(key)
    assert after is not None                    # 行未删
    assert after["tags"] == before["tags"]      # 标签原样
    assert CORE_TAG in _tags(storage, key)      # core 标未摘


# ⑤ auto_execute=true ⇒ 摘 core、加 auto-demoted 日戳、行仍在且正文未变
def test_auto_execute_demotes(storage):
    key = "memory:frag:go"
    content = "常驻很久没人检索的正文"
    stamp = (NOW - timedelta(days=20)).strftime(f"{DEMOTE_NOMINATED_PREFIX}:%Y-%m-%d")
    row = _core(key, tags=f"tier:demote-candidate,{stamp}")
    row["content"] = content
    _seed(storage, [row])
    stats = run_tiering(storage, _cfg(auto_execute=True), dry_run=False, now=NOW)
    out = stats["demote_stale"]
    assert out["demoted"]["count"] == 1
    row = storage.get_fragment(key)
    assert row is not None                      # 行仍在（只摘标不删行）
    assert str(row["content"]) == content       # 正文未变
    tags = _tags(storage, key)
    assert CORE_TAG not in tags                 # core 标已摘
    assert DEMOTE_CANDIDATE_TAG not in tags     # 候选标一并摘
    assert "tier:auto-demoted:2026-10-16" in tags
    assert key not in [str(r["key"]) for r in storage.list_by_tag(CORE_TAG)]


# ⑤b 缓冲满但窗口内又热回来 ⇒ 不降（到期 ≠ 该降）
def test_hot_again_at_due_keeps_core(storage):
    """提名 20 天（> buffer 14），但窗口内刚被命中 5 次（> 阈值 1）。

    到期只说明「等人审的时间够了」，不说明「它还冷」。末日径必须再核资格，
    否则一条上周被搜过 200 次的常驻会被三个月前的提名戳摘掉 core。
    """
    key = "memory:frag:hotagain"
    _nominate(storage, key, days_ago=20)
    _seed_hits(storage, key, 5)             # 窗口内热回来
    out = run_tiering(storage, _cfg(auto_execute=True), dry_run=False, now=NOW)["demote_stale"]
    assert out["demoted"]["count"] == 0, "热回来的条目到期也不许降"
    # 命中数已回到阈值之上 ⇒ 在「hits > threshold ⇒ continue」这一关就出轨了
    # （既不提名也不再算 pending），与轨道 docstring 的「冷回来了就继续留常驻」一致。
    assert out["nominated"]["count"] == 0
    assert out["pending"]["count"] == 0
    tags = _tags(storage, key)
    assert CORE_TAG in tags
    assert DEMOTE_CANDIDATE_TAG in tags, "候选标不摘（摘标留给人在审核页做）"


# ⑥ 临时 config 热读新值 + 非法值回落
def test_config_hot_values_and_fallback(storage, caplog):
    _seed(storage, [_core("memory:frag:cfg")])
    # 热读新值：窗口 1 天时 3 条全在窗外（=0 命中 ⇒ 冷）反而提名；
    # 把窗口放宽到 90（3 条全进来 > 阈值）就不提名 —— 阈值确实吃的是热值。
    _seed_hits(storage, "memory:frag:cfg", 3, days_ago=30)
    stats = run_tiering(storage, _cfg(window_days=90, hit_threshold=2),
                        dry_run=False, now=NOW)
    assert stats["demote_stale"]["nominated"]["count"] == 0
    stats2 = run_tiering(storage, _cfg(window_days=1, hit_threshold=3),
                         dry_run=False, now=NOW)
    assert stats2["demote_stale"]["nominated"]["count"] == 1
    assert stats2["demote_stale"]["window_days"] == 1
    # 非法值：越界数字 / 看不懂的字符串都回落缺省（resolve 层 warning）
    resolved = resolve_tiering({"tiering": {"demote_stale": {
        "window_days": 0, "hit_threshold": "abc", "auto_execute": "sure",
        "exempt_tag": 123}}})
    ds = resolved["demote_stale"]
    assert ds == {"window_days": 90, "hit_threshold": 1,
                  "nominated_buffer_days": 14, "auto_execute": False,
                  "exempt_tag": "core:permanent"}


# ---------------------------------------------------------------------------
# G2 · PG 真库双跑（91 keepsake_test 隔离 schema；无凭据/指向不符则 skip）
# ---------------------------------------------------------------------------

import os
import re
import uuid
from pathlib import Path

ENV_PATH = Path.home() / ".keepsake_pg_test.env"
ALLOWED_HOST, ALLOWED_DBNAME = (os.environ.get("KEEPSAKE_PG_TEST_HOST",
                                               "postgres.test.example"), "keepsake_test")
psycopg = pytest.importorskip("psycopg", reason="未装 psycopg")


def _read_dsn() -> str:
    if not ENV_PATH.exists():
        return ""
    m = re.search(r"KEEPSAKE_PG_DSN=(.*)", ENV_PATH.read_text(encoding="utf-8"))
    return m.group(1).strip().strip("\"'") if m else ""


DSN = _read_dsn()
_pg_ready = bool(DSN and ALLOWED_HOST in DSN and ALLOWED_DBNAME in DSN)


def _dsn_url(schema: str) -> str:
    """把 `.keepsake_pg_test.env` 的 DSN 转成「带隔离 search_path」的 URL 形。

    兼容两形（各机 .keepsake_pg_test.env 不同）：
    * URL 形（`postgresql://user:pw@host:port/db`，主脑 91 / 生产同款）→ 追加/合并
      options query（已有 query 用 `&` 拼，否则 `?`）；
    * keyword 形（`host=… port=… dbname=… user=…`，108 本机 PG）→ 转 URL 再拼 options。
    密码原样保留（URL 形不动；keyword 形 password= 也带上，测试库免密时为空）。
    """
    opt = f"-csearch_path%3D{schema},public"
    if "://" in DSN:
        sep = "&" if "?" in DSN else "?"
        return f"{DSN}{sep}options={opt}"
    parts = dict(p.split("=", 1) for p in DSN.split() if "=" in p)
    host = parts.get("host", "127.0.0.1")
    port = parts.get("port", "5432")
    dbname = parts.get("dbname", ALLOWED_DBNAME)
    user = parts.get("user", "")
    pw = parts.get("password", "")
    if user and pw:
        auth = f"{user}:{pw}@"
    elif user:
        auth = f"{user}@"
    else:
        auth = ""
    return f"postgresql://{auth}{host}:{port}/{dbname}?options={opt}"


@pytest.fixture()
def pgs():
    if not _pg_ready:
        pytest.skip("无测试库凭据，跳过 PG 真库")
    from keepsake.storage_pg import PgStorage

    schema = f"ks_stale_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True, connect_timeout=30) as conn, \
            conn.cursor() as cur:
        cur.execute(f'CREATE SCHEMA "{schema}"')
    pg = PgStorage(dsn=_dsn_url(schema), connect_timeout=30,
                   embed_dim=4, is_primary=True)
    assert pg.ensure_index() is True
    yield pg
    with psycopg.connect(DSN, autocommit=True, connect_timeout=30) as conn, \
            conn.cursor() as cur:
        cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    pg.close()


def test_pg_nominate_and_auto_demote(pgs):
    """PG 双跑核心路径：提名（①）+ 到期自动降（⑤）。"""
    pg = pgs
    created = (NOW - timedelta(days=400)).isoformat()
    rows = [
        {"key": "memory:frag:pg1", "content": "字" * 100, "tags": CORE_TAG,
         "created": created},
        {"key": "memory:frag:pg2", "content": "字" * 100,
         "tags": f"{CORE_TAG},tier:demote-candidate,"
                 f"{DEMOTE_NOMINATED_PREFIX}:{(NOW - timedelta(days=20)):%Y-%m-%d}",
         "created": created},
    ]
    assert pg.write_fragments_batch(rows) == len(rows)
    stats = run_tiering(pg, _cfg(), dry_run=False, now=NOW)
    out = stats["demote_stale"]
    assert out["nominated"]["count"] == 1
    assert out["pending"]["count"] == 1       # auto_execute=false：只统计待退
    assert "tier:demote-candidate" in _tags(pg, "memory:frag:pg1")
    assert "tier:demote-candidate" in _tags(pg, "memory:frag:pg2")
    assert CORE_TAG in _tags(pg, "memory:frag:pg2")

    stats2 = run_tiering(pg, _cfg(auto_execute=True), dry_run=False, now=NOW)
    out2 = stats2["demote_stale"]
    assert out2["demoted"]["count"] == 1
    row = pg.get_fragment("memory:frag:pg2")
    assert row is not None                    # 行未删
    tags = _tags(pg, "memory:frag:pg2")
    assert CORE_TAG not in tags
    assert "tier:auto-demoted:2026-10-16" in tags
