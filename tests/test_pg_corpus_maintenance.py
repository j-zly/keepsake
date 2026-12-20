"""PG 语料维护（generate_jieba_dict）测试 —— 2026-10 ks_pg_syn。

## 为什么要有这个文件

PG 侧该方法此前是 `NotImplementedError` 留桩。本文件锁死「补齐之后」的两件事：

  1. **行为**：词典格式与确定性（逐条对齐 `tests/test_storage_sqlite.py` 的批 3 段）。
  2. **单一实现**：`PgStorage` 与 `SqliteStorage` 绑的是 `storage_shared` 里
     **同一批函数对象**（对象身份断言），不是各写一份。

（discover_synonyms 及其同义词判定链已于 2026-12-20 退役 —— 行为/等价性用例
随退役单移除，退役拒收行为见 tests/test_retired_synonym_bus.py。）

## 隔离与凭据

* DSN 只从 `~/.keepsake_pg_test.env` 读；host/dbname 必须是 KEEPSAKE_PG_TEST_HOST（缺省 postgres.test.example） /
  keepsake_test，否则整模块 skip（防手滑连生产）。
* 每个用例在**独立 schema**（`ks_syn_*`）里建表，跑完 `DROP SCHEMA ... CASCADE`
  并复查残留 = 0 —— 与 `test_pg_legacy_maintenance.py` 同一套办法，
  **public 的 3701 行真语料一行都不碰**。
"""

from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path

import pytest

from keepsake import storage_shared
from keepsake.storage_pg import PgStorage
from keepsake.storage_sqlite import SqliteStorage

ENV_PATH = Path.home() / ".keepsake_pg_test.env"
ALLOWED_HOST = os.environ.get("KEEPSAKE_PG_TEST_HOST", "postgres.test.example")
ALLOWED_DBNAME = "keepsake_test"

psycopg = pytest.importorskip("psycopg", reason="未装 psycopg（pip install 'keepsake-memory[postgres]'）")


def _read_dsn() -> str:
    if not ENV_PATH.exists():
        return ""
    m = re.search(r"KEEPSAKE_PG_DSN=(.*)", ENV_PATH.read_text(encoding="utf-8"))
    return m.group(1).strip().strip("\"'") if m else ""


DSN = _read_dsn()
if not (DSN and ALLOWED_HOST in DSN and ALLOWED_DBNAME in DSN):
    pytest.skip(f"无测试库凭据或指向非 {ALLOWED_HOST}/{ALLOWED_DBNAME}，跳过 PG 语料维护真库测试",
                allow_module_level=True)

_PROBE_SCHEMAS: list[str] = []

# 语料：每条都含同一批词 ⇒ 共现数 4 ≥ min_co_occurrence(3)，成对必然成立。
# 阈值**不用默认**（默认 min_word_freq=10 会把 4 条语料全筛掉 ⇒ 空转）。
_CORPUS = "备份 策略 轮换 保留 天数 校验 恢复 演练"


def _rows(n: int = 4, content: str = _CORPUS) -> list[dict]:
    return [{"key": f"memory:frag:{i:04d}", "content": content} for i in range(n)]


def _dsn_for(schema: str) -> str:
    """把 `search_path` 钉到本用例的隔离 schema（public 保留：pgvector 装在那）。"""
    return DSN + f"?options=-csearch_path%3D{schema},public"


@pytest.fixture
def pg_store():
    """独立 schema 的空 PG 库；用例结束 DROP 掉并复查残留。"""
    schema = f"ks_syn_{uuid.uuid4().hex[:12]}"
    _PROBE_SCHEMAS.append(schema)
    with psycopg.connect(DSN, autocommit=True, connect_timeout=30) as conn, conn.cursor() as cur:
        cur.execute(f'CREATE SCHEMA "{schema}"')
    storage = PgStorage(dsn=_dsn_for(schema), connect_timeout=30, embed_dim=4,
                        synonym_min_word_freq=2, synonym_min_co_occurrence=2)
    assert storage.ensure_index() is True
    try:
        yield storage
    finally:
        storage.close()
        with psycopg.connect(DSN, autocommit=True, connect_timeout=30) as conn, conn.cursor() as cur:
            cur.execute(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.fixture(autouse=True)
def _no_schema_residue():
    """teardown 后复查：本轮建过的 schema 一个都不许留在库里。"""
    yield
    with psycopg.connect(DSN, connect_timeout=30) as conn, conn.cursor() as cur:
        cur.execute("SELECT nspname FROM pg_namespace WHERE nspname = ANY(%s)",
                    (_PROBE_SCHEMAS,))
        assert not cur.fetchall(), f"隔离 schema 残留: {cur.fetchall()}"


# ------------------------------------------------------------------ 一、行为

def test_scan_coverage_shortfall_is_reported_as_degraded(pg_store, monkeypatch, tmp_path):
    """🔴 铁律「不许静默跳过」：分页原语 fail-open ⇒ 覆盖不全必须进 `degraded`。

    制造「只扫到 2 条、库里有 4 条」：让 `get_fragments_batch` 对一半 key 返回空
    （这正是它 fail-open 的形态 —— 只打 WARNING，不抛错）。断言 degraded 点名覆盖度。
    （discover_synonyms 写面已退役 —— 同一条覆盖度自检挂在 generate_jieba_dict
    上验，它走同一组 `_iter_fragment_contents` / `_scan_coverage_note`。）
    """
    pg_store.write_fragments_batch(_rows())
    orig = pg_store.get_fragments_batch
    monkeypatch.setattr(
        pg_store, "get_fragments_batch",
        lambda keys: {k: v for k, v in orig(keys).items() if k.endswith(("0", "1"))})

    stats = pg_store.generate_jieba_dict(str(tmp_path / "degraded_dict.txt"))
    assert any("扫描覆盖不全" in r for r in stats["degraded"]), stats
    assert any("扫到 2 条" in r for r in stats["degraded"]), stats


def test_generate_jieba_dict_format_and_determinism(pg_store, tmp_path):
    """词典格式 = `词 词频 nz`，末尾带换行，同语料重跑**逐字节相同**。"""
    pg_store.write_fragments_batch(_rows())

    out = tmp_path / "dicts" / "jieba_dict.txt"
    stats = pg_store.generate_jieba_dict(str(out))
    assert stats["degraded"] == [], stats["degraded"]
    assert stats["written_terms"] > 0
    text = out.read_text(encoding="utf-8")
    assert text.endswith("\n")
    for line in text.splitlines():
        parts = line.split()
        assert len(parts) == 3 and parts[1].isdigit() and parts[2] == "nz", repr(line)
    assert {"备份", "策略"} <= {l.split()[0] for l in text.splitlines()}

    again = tmp_path / "again.txt"
    pg_store.generate_jieba_dict(str(again))
    assert again.read_text(encoding="utf-8") == text, "同语料重跑必须逐字节相同"


def test_generate_jieba_dict_includes_synonym_terms(pg_store, tmp_path):
    """同义词表里的 term 至少算 3 次：手工加的词不该被词频筛掉。"""
    pg_store.write_fragments_batch(_rows(2))
    with pg_store._tx() as cur:
        cur.execute("INSERT INTO ks_synonym (term, synonyms) VALUES (%s, %s::jsonb)",
                    ("罕见手工词", json.dumps(["伙伴"], ensure_ascii=False)))

    out = tmp_path / "d.txt"
    pg_store.generate_jieba_dict(str(out))
    words = {l.split()[0] for l in out.read_text(encoding="utf-8").splitlines()}
    assert "罕见手工词" in words, sorted(words)


# ------------------------------------------------------------- 二、单一实现

def test_pg_and_sqlite_bind_the_same_shared_corpus_maintenance_functions():
    """🔴 最强证据：两个后端用的**是同一批函数对象**（不是「代码长得像」）。"""
    for func_name in ("jieba_dict_words", "accumulate_word_freq", "jieba_dict_entries"):
        impl = getattr(storage_shared, func_name)
        assert impl.__module__ == "keepsake.core.shared", func_name
        assert Path(impl.__code__.co_filename).resolve() == Path(storage_shared.__file__).resolve()
    # 阈值默认值三处同源（PG / SQLite / Redis 各自 __init__ 的形参）
    import inspect
    for cls in (PgStorage, SqliteStorage):
        sig = inspect.signature(cls.__init__)
        assert sig.parameters["synonym_min_word_freq"].default == 10, cls
        assert sig.parameters["synonym_jaccard_threshold"].default == 0.5, cls
        assert sig.parameters["synonym_min_co_occurrence"].default == 3, cls


# --------------------------------------------------------------- 三、配置接线

def test_storage_from_config_pg_reads_synonym_thresholds():
    """PG 分支的同义词三阈值必须**真的读配置**（与 redis/sqlite 分支同键同默认）。"""
    from keepsake.storage import storage_from_config

    cfg = {"storage": {"backend": "postgres"},
           "synonym_min_word_freq": 7, "synonym_jaccard_threshold": 0.75,
           "synonym_min_co_occurrence": 5}
    s = storage_from_config(config=cfg)
    assert (s._synonym_min_word_freq, s._synonym_jaccard_threshold,      # noqa: SLF001
            s._synonym_min_co_occurrence) == (7, 0.75, 5)

    d = storage_from_config(config={"storage": {"backend": "postgres"}})
    assert (d._synonym_min_word_freq, d._synonym_jaccard_threshold,      # noqa: SLF001
            d._synonym_min_co_occurrence) == (10, 0.5, 3)   # 缺省 ⇒ 与另两侧同一个默认

    k = storage_from_config(config=cfg, synonym_min_word_freq=99)       # kwargs 胜出
    assert k._synonym_min_word_freq == 99                               # noqa: SLF001
    assert k._synonym_min_co_occurrence == 5                            # noqa: SLF001
