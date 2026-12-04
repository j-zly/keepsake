"""KB 检索分词对齐的持久化回归（2026-12 kb_seg_recall_fix）。

**为什么要有这一层**：`chunks.tsv = to_tsvector('simple', text)` 对无空格中文
整串成一个 token，`plainto_tsquery` 同样整串一个 token ⇒ 搜「记忆」大面积漏检
（生产实测 180 库 354 含词块只召 37）。修法是把 KB 接回分词单源
（`core.shared.tsv_lexemes/query_lexemes`，与记忆侧同一个）。本文件钉死的是
**接回去之后不许再掉下来**：

  1. 同一批种子数据，**旧表形状（只有 tsv）必漏检、新表形状（+text_seg/tsv_seg）
     必召回** —— 红绿成对，谁把分词路改回 raw text 都会当场红；
  2. 入库侧 `replace_chunks` 必须**同事务**填 text_seg（词元串与 tsv_lexemes 逐字同形）；
  3. 多词 AND 复核闸：只命中部分词元的块不许混进结果；
  4. 词干对称（英文单复数/进行时同形命中）；
  5. fail-open：老库无分词列 ⇒ 退回旧 tsvector/ILIKE，行为与改前一致、不炸；
  6. 存量 NULL 行由 `scripts/kb_backfill_text_seg.py` 回填后可召回（dry 不写、apply 写）。

**不连生产库**：真库用例走既有测试基建的隔离 schema（读不到测试库凭据即 skip），
与 test_kb_tags_filter 同一套接法。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest

from keepsake.core.shared import query_lexemes, tsv_lexemes
from keepsake.kb import service as kb_service
from keepsake.kb.ingest import chunk_text_seg

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_kb_crud import (  # noqa: E402
    DDL, PG_ONLY, _kb_with, create, raw,
)

# ---------------------------------------------------------------- 表形状

#: 生产 180 库 chunks 的同款基础列 + 旧 tsv 生成列（simple/raw text）。
_CHUNKS_BASE = (
    ' CREATE TABLE "{s}".chunks ('
    ' id bigserial PRIMARY KEY, document_id bigint NOT NULL'
    ' REFERENCES "{s}".documents(id), ord int NOT NULL, text text NOT NULL,'
    ' source_path text NOT NULL,'
    " tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', text)) STORED)"
)

#: 迁移**之后**的生产形状：text_seg（代码填）+ tsv_seg（PG 生成列）+ GIN
#: （列顺序与 docs/sql/20261204_kb_text_seg.sql 迁移后的生产一致）。
DDL_SEG = (
    'CREATE SCHEMA "{s}"',
    DDL[1], DDL[2], DDL[3],
    'CREATE TABLE "{s}".chunks ('
    ' id bigserial PRIMARY KEY, document_id bigint NOT NULL'
    ' REFERENCES "{s}".documents(id), ord int NOT NULL, text text NOT NULL,'
    ' source_path text NOT NULL,'
    " tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', text)) STORED,"
    ' text_seg text,'
    " tsv_seg tsvector GENERATED ALWAYS AS"
    " (to_tsvector('simple', coalesce(text_seg, ''))) STORED)",
    'CREATE INDEX idx_chunks_tsv_seg ON "{s}".chunks USING gin(tsv_seg)',
)

#: 迁移**之前**的生产形状：只有旧 tsv（用来钉「不迁移就还是漏检」的红相 + fail-open）。
DDL_LEGACY_TSV: tuple = (
    'CREATE SCHEMA "{s}"',
    DDL[1], DDL[2], DDL[3],
    _CHUNKS_BASE.format(s="{s}"),
)

# 中文「记忆」藏在长词元串中间的种子（旧 simple 必漏）；另一块不含该词（负例）。
DOC_A = "系统概述与记忆存储层的边界设计"
DOC_B = "本周例会的会议纪要与行动项跟进"
DOC_BOTH = "身份凭证的授权链路按角色分级"
DOC_ONLY_CRED = "生命周期报表里的凭证导出说明"


@pytest.fixture()
def seg_kb(monkeypatch, tmp_path) -> Iterator[Any]:
    yield from _kb_with(monkeypatch, tmp_path, DDL_SEG)


@pytest.fixture()
def legacy_kb(monkeypatch, tmp_path) -> Iterator[Any]:
    yield from _kb_with(monkeypatch, tmp_path, DDL_LEGACY_TSV)


def _titles(hits: Dict[str, Any]) -> List[str]:
    return [i["title"] for i in hits["items"]]


# ---------------------------------------------------------------- 红绿成对


@PG_ONLY
def test_旧表形状中文长串必漏检(legacy_kb):
    """红相锚①（持久版）：只有 raw tsv 的旧形状，「记忆」嵌在无空格长串里 ⇒ 0 命中。
    这条不是在测新功能，是把**病**钉在测试里：哪天有人以为旧路够用，这里就是证据。"""
    create(legacy_kb.client, "记忆架构", DOC_A)
    out = kb_service.search_documents(query="记忆")
    assert out["mode"] == "tsvector"
    assert out["items"] == []          # 整串一个 token，查不到


@PG_ONLY
def test_分词对齐后同一数据必召回(seg_kb):
    """绿相：同一批种子数据接上 tsv_seg ⇒ mode=seg 且必召回；
    不含该词的文档不许混进来。"""
    create(seg_kb.client, "记忆架构", DOC_A)
    create(seg_kb.client, "会议纪要", DOC_B)
    out = kb_service.search_documents(query="记忆")
    assert out["mode"] == "seg"
    assert _titles(out) == ["记忆架构"]


# ---------------------------------------------------------------- 写入侧


@PG_ONLY
def test_入库同事务填词元串(seg_kb):
    """text_seg 与 chunk 同事务落库，且与单源 `tsv_lexemes` 逐字同形
    （KB 侧不许养第二份分词）。"""
    create(seg_kb.client, "记忆架构", DOC_A)
    rows = raw(seg_kb, "SELECT text, text_seg FROM \"{s}\".chunks")
    assert len(rows) == 1
    text, seg = rows[0]
    assert seg == " ".join(tsv_lexemes(text))
    assert "记忆" in seg.split()


@PG_ONLY
def test_回填后的存量行可召回(seg_kb):
    """存量行（绕过写路径直接 INSERT、text_seg NULL）先召不回，
    回填后必可召回 —— 钉 scripts/kb_backfill_text_seg.py 的语义。
    顺带：dry 不写、apply 才写；重跑幂等。"""
    doc_id = create(seg_kb.client, "记忆架构", DOC_A)["id"]
    raw(seg_kb, 'UPDATE "{s}".chunks SET text_seg = NULL RETURNING id')   # 模拟存量
    assert kb_service.search_documents(query="记忆")["items"] == []

    bf = _load_backfill()
    need, done = bf._backfill(seg_kb.dsn, apply=False, batch=10, limit=0,
                              schema=seg_kb.schema)
    assert (need, done) == (1, 0)      # dry 只报告，不写库
    assert kb_service.search_documents(query="记忆")["items"] == []

    need, done = bf._backfill(seg_kb.dsn, apply=True, batch=10, limit=0,
                              schema=seg_kb.schema)
    assert (need, done) == (1, 1)
    assert _titles(kb_service.search_documents(query="记忆")) == ["记忆架构"]
    assert bf._backfill(seg_kb.dsn, apply=True, batch=10, limit=0,
                        schema=seg_kb.schema) == (0, 0)      # 幂等 no-op


def _load_backfill() -> Any:
    p = Path(__file__).resolve().parents[2] / "scripts" / "kb_backfill_text_seg.py"
    spec = importlib.util.spec_from_file_location("kb_backfill_text_seg", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)       # type: ignore[union-attr]
    return mod


# ---------------------------------------------------------------- 查询语义


@PG_ONLY
def test_多词_AND_复核闸_部分命中不许混(seg_kb):
    """查询「凭证 授权」：两块里只有含**全部**词元的块能出（AND 复核）。"""
    create(seg_kb.client, "授权链路", DOC_BOTH)          # 凭证+授权 都有
    create(seg_kb.client, "凭证导出", DOC_ONLY_CRED)      # 只有凭证
    out = kb_service.search_documents(query="凭证 授权")
    assert out["mode"] == "seg"
    assert _titles(out) == ["授权链路"]


@PG_ONLY
def test_英文词干对称(seg_kb):
    """索引与查询同走 stem：running/processes 的词干形态互查必中。"""
    create(seg_kb.client, "procs", "the running processes consume memory")
    assert _titles(kb_service.search_documents(query="process")) == ["procs"]
    assert _titles(kb_service.search_documents(query="RUNNING")) == ["procs"]


@PG_ONLY
def test_老库无分词列_failopen_行为不变(legacy_kb):
    """无 text_seg 的库：退回旧 tsvector 路，英文照常（旧行为一字不变）、不报错。"""
    create(legacy_kb.client, "procs", "the running processes consume memory")
    out = kb_service.search_documents(query="processes")
    assert out["mode"] == "tsvector"
    assert _titles(out) == ["procs"]


# ---------------------------------------------------------------- 单源纪律


def test_词元串函数就是单源的两个半边():
    """chunk_text_seg 必须逐字等于 `" ".join(tsv_lexemes(...))`，
    查询侧词元必须是 query_lexemes 的产物 —— 谁在 KB 侧另养一份分词，这里先红。"""
    t = "用户的记忆条目按主题聚合"
    assert chunk_text_seg(t) == " ".join(tsv_lexemes(t))
    assert query_lexemes(tsv_lexemes("记忆 存储")) == query_lexemes(["记忆", "存储"])
    assert chunk_text_seg("") == ""
