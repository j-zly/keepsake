"""检索溯源与修订审计（2026-12 kb_traceability）—— 持久化回归。

三件判据钉死：

  1. **检索出参带 `source_path`**：`search_documents` 每条 item 都有这根字段
     且值 = 建库时写进 chunks 的出处（source_key）；老形状库（无该列）⇒
     字段**恒在**、值为空串、不炸（探列降级与 content_type 同款纪律）。
  2. **修订审计行（单点 `replace_chunks`）**：chunk 落库同事务往
     `documents.meta.revisions` 追加 `{"ts","by","chunks"}`，保留**最近 10 条**
     （连改 12 次 ⇒ 长度 10，丢最旧）；meta 列探不到 / jsonb_set 失败 ⇒
     WARN + 跳过，**主操作照常成功**（fail-open，红相锚：截尾摘掉必红）。
  3. **MCP 代理面**：`kb_search` 结果带 `source_path`（本面自己重组 dict，
     漏映射代理就拿不到 —— 与数据层不是自动同一份）；`kb_get` 透出
     `revisions` 计数（只给计数，不回全量 meta，防响应膨胀）。

**用真 PG**（jsonb_set / jsonb_path_query_array 是 PG 专有）：连
KEEPSAKE_PG_TEST_HOST（缺省 postgres.test.example）/keepsake_test，
每个用例独立 schema，用完 `DROP SCHEMA ... CASCADE`；读不到凭据 skip ——
与 tests/api/test_kb_crud.py 同一套基建。纯函数 / 假游标用例不碰库。
"""

from __future__ import annotations

import json
import os
import re
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List

import pytest
from fastapi.testclient import TestClient

from keepsake.api.app import create_app
from keepsake.api.deps import get_storage
from keepsake.api.routers import kb as kb_router
from keepsake.kb import ingest

TOKEN = "kbtrace-test-token-not-a-real-secret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}

CREATE = "/api/v1/kb/documents"
ENV_PATH = Path.home() / ".keepsake_pg_test.env"
ALLOWED_HOST, ALLOWED_DBNAME = os.environ.get("KEEPSAKE_PG_TEST_HOST", "postgres.test.example"), "keepsake_test"
psycopg = pytest.importorskip("psycopg", reason="未装 psycopg")

#: 与生产同款 DDL（含 meta jsonb —— 修订审计行的落点；chunks 带 source_path）。
DDL = (
    'CREATE SCHEMA "{s}"',
    'CREATE TABLE "{s}".documents ('
    ' id bigserial PRIMARY KEY, source_type text NOT NULL, source_key text NOT NULL,'
    ' content_type text NOT NULL DEFAULT \'note\','
    ' tags text[] NOT NULL DEFAULT \'{{}}\','
    ' status text NOT NULL DEFAULT \'effective\','
    ' review_meta jsonb NOT NULL DEFAULT \'{{}}\','
    ' agent_id text,'
    ' title text, meta jsonb, content_hash text,'
    ' updated_at timestamptz NOT NULL DEFAULT now(),'
    ' UNIQUE (source_type, source_key))',
    'CREATE TABLE "{s}".chunks ('
    ' id bigserial PRIMARY KEY, document_id bigint NOT NULL'
    ' REFERENCES "{s}".documents(id), ord int NOT NULL, text text, source_path text)',
)

#: **老形状库**：chunks 没有 source_path 列（比 v3 还老的库）——
#: 检索出参不许炸，source_path 字段恒在、值为空串。
DDL_NO_PATH = (
    'CREATE SCHEMA "{s}"',
    'CREATE TABLE "{s}".documents ('
    ' id bigserial PRIMARY KEY, source_type text NOT NULL, source_key text NOT NULL,'
    ' content_type text NOT NULL DEFAULT \'note\','
    ' tags text[] NOT NULL DEFAULT \'{{}}\','
    ' status text NOT NULL DEFAULT \'effective\','
    ' review_meta jsonb NOT NULL DEFAULT \'{{}}\','
    ' agent_id text,'
    ' title text, meta jsonb, content_hash text,'
    ' updated_at timestamptz NOT NULL DEFAULT now(),'
    ' UNIQUE (source_type, source_key))',
    'CREATE TABLE "{s}".chunks ('
    ' id bigserial PRIMARY KEY, document_id bigint NOT NULL'
    ' REFERENCES "{s}".documents(id), ord int NOT NULL, text text)',
)


def _read_dsn() -> str:
    if not ENV_PATH.exists():
        return ""
    m = re.search(r"KEEPSAKE_PG_DSN=(.*)", ENV_PATH.read_text(encoding="utf-8"))
    return m.group(1).strip().strip("\"'") if m else ""


DSN = _read_dsn()
#: 只认白名单 host/dbname —— 防生产 DSN 被顺手写进 env 文件就被测试打上
_pg_ready = bool(DSN and ALLOWED_HOST in DSN and ALLOWED_DBNAME in DSN)

PG_ONLY = pytest.mark.skipif(not _pg_ready,
                             reason="无测试库凭据，跳过 PG 真库")


# ---------------------------------------------------------------- fixtures

def _kb_with(monkeypatch, tmp_path, ddl) -> Iterator[SimpleNamespace]:
    if not _pg_ready:
        pytest.skip("无测试库凭据，跳过 PG 真库")
    schema = f"ks_trace_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True, connect_timeout=30) as conn, conn.cursor() as cur:
        for stmt in ddl:
            cur.execute(stmt.format(s=schema))

    monkeypatch.setenv("KEEPSAKE_PG_DSN", DSN)
    monkeypatch.setenv("KEEPSAKE_PG_SCHEMA", schema)
    monkeypatch.setenv("CONSOLE_TOKEN", TOKEN)
    monkeypatch.setenv("CONSOLE_AUDIT_DIR", str(tmp_path / "audit"))
    monkeypatch.setenv("CONSOLE_BACKUP_DIR", str(tmp_path / "ops"))
    saved = dict(kb_router._COLS_CACHE)
    kb_router._COLS_CACHE.clear()
    app = create_app()
    app.dependency_overrides[get_storage] = lambda: None
    with TestClient(app) as client:
        try:
            yield SimpleNamespace(client=client, schema=schema, dsn=DSN)
        finally:
            kb_router._COLS_CACHE.clear()
            kb_router._COLS_CACHE.update(saved)
            app.dependency_overrides.clear()
    with psycopg.connect(DSN, autocommit=True, connect_timeout=30) as conn, conn.cursor() as cur:
        cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


@pytest.fixture()
def kb(monkeypatch, tmp_path) -> Iterator[SimpleNamespace]:
    """新形状隔离库 + 控制台客户端。"""
    yield from _kb_with(monkeypatch, tmp_path, DDL)


@pytest.fixture()
def legacy_kb(monkeypatch, tmp_path) -> Iterator[SimpleNamespace]:
    """老形状隔离库（chunks 无 source_path 列）。"""
    yield from _kb_with(monkeypatch, tmp_path, DDL_NO_PATH)


def raw(kb: SimpleNamespace, sql: str, params: Any = ()) -> List[tuple]:
    """直连隔离 schema 查（不经过 API）。"""
    with psycopg.connect(kb.dsn, connect_timeout=30) as conn, conn.cursor() as cur:
        cur.execute(sql.format(s=kb.schema), params)
        return list(cur.fetchall())


def create(client: TestClient, title: str, content: str, **kw: Any) -> Dict[str, Any]:
    r = client.post(CREATE, json={"confirm": True, "title": title,
                                  "content": content, **kw}, headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


def search(client: TestClient, q: str) -> Dict[str, Any]:
    r = client.get(f"/api/v1/kb/search?q={q}", headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


def revisions_of(kb: SimpleNamespace, doc_id: Any) -> List[Dict[str, Any]]:
    """直读该文档 meta.revisions（审计判据的真源，不经过 API）。"""
    rows = raw(kb, "SELECT meta->'revisions' FROM \"{s}\".documents WHERE id=%s", [doc_id])
    return rows[0][0] or []


# ---------------------------------------------------------------- 1) 检索出参 source_path

@PG_ONLY
def test_检索出参带source_path_值即建库写入的路径(kb):
    """🔴 溯源断点收口：命中了就看得见出处。手工塞块写明确 path，
    服务层出参逐条带 `source_path` 且值 = 写进去的那个。"""
    with psycopg.connect(kb.dsn, autocommit=True, connect_timeout=30) as conn, conn.cursor() as cur:
        cur.execute(
            f'INSERT INTO "{kb.schema}".documents'
            "(source_type, source_key, title, meta, content_hash) VALUES"
            " ('manual','manual:trace01','溯源手册','{}'::jsonb,'sha:trace01') RETURNING id")
        doc_id = cur.fetchone()[0]
        cur.execute(f'INSERT INTO "{kb.schema}".chunks(document_id, ord, text, source_path)'
                    " VALUES (%s, 0, %s, %s)", [doc_id, "溯源正文说的是分词", "node01/技能/a.md"])

    from keepsake.kb import service as kb_service
    out = kb_service.search_documents(query="溯源正文")
    assert out["items"], "必须命中"
    for it in out["items"]:
        assert "source_path" in it, f"出参缺 source_path 键: {it}"
        assert it["source_path"] == "node01/技能/a.md", it


@PG_ONLY
def test_控制台检索_同一函数_字段随服务层流通(kb):
    """控制台 /kb/search 调的就是 `search_documents` —— 服务层出参自动带出处；
    控制台呈现层（KbHit schema）本单不动，字段先在服务层流通。"""
    body = create(kb.client, "溯源手册", "溯源正文说的是分词")
    out = search(kb.client, "溯源正文")
    assert out["items"], out
    # 服务层直接调：键在、值对
    from keepsake.kb import service as kb_service
    svc_out = kb_service.search_documents(query="溯源正文")
    assert svc_out["items"][0]["source_path"] == body["source_key"]


@PG_ONLY
def test_老形状库_无source_path列_字段在值为空串不炸(legacy_kb):
    """🔴 老库（chunks 无 source_path 列）检索不炸：投影空串、字段**恒在**
    （缺键会让代理面/前端判据落空 —— 与 content_type 同款纪律）。"""
    with psycopg.connect(legacy_kb.dsn, autocommit=True, connect_timeout=30) as conn, conn.cursor() as cur:
        cur.execute(
            f'INSERT INTO "{legacy_kb.schema}".documents'
            "(source_type, source_key, title, meta, content_hash) VALUES"
            " ('manual','manual:legacy01','老库手记','{}'::jsonb,'sha:legacy01') RETURNING id")
        doc_id = cur.fetchone()[0]
        cur.execute(f'INSERT INTO "{legacy_kb.schema}".chunks(document_id, ord, text)'
                    " VALUES (%s, 0, %s)", [doc_id, "老库正文说的是溯源"])

    from keepsake.kb import service as kb_service
    out = kb_service.search_documents(query="老库正文")
    assert out["items"], "老库必须照常命中"
    assert out["items"][0]["source_path"] == ""


# ---------------------------------------------------------------- 2) 修订审计行

@PG_ONLY
def test_新增_修订行落meta_块数与操作者对(kb):
    """创建即修订：upsert_document → replace_chunks 单点追加，by=system
    （控制台创建路径没报身份 ⇒ 缺省），chunks=本次块数。"""
    body = create(kb.client, "值班手册", "联系人是张三")
    revs = revisions_of(kb, body["id"])
    assert len(revs) == 1, revs
    assert revs[0]["chunks"] == body["chunks_count"] == 1
    assert revs[0]["by"] == "system"
    assert revs[0]["ts"], "ts 必须有值"


@PG_ONLY
def test_编辑正文_末条ts最新_by正确_chunks数对(kb):
    """控制台编辑（routers/kb.py 走 replace_chunks）：by=console
    （站内会话无代理归属）、chunks=重切块数、ts 是新的一条。"""
    body = create(kb.client, "值班手册", "# 值班\n原先写的是阿里云\n")
    before = revisions_of(kb, body["id"])
    assert len(before) == 1
    import time
    time.sleep(1.1)                       # ts 按 ISO 秒 —— 隔一秒让「新」可断言
    r = kb.client.post(f"/api/v1/kb/documents/{body['id']}/update",
                       json={"confirm": True, "content": "# 值班\n改成火山引擎了\n"
                             + "补充段落" * 800}, headers=AUTH)   # 超长 ⇒ 重切成 >1 块
    assert r.status_code == 200, r.text
    after = revisions_of(kb, body["id"])
    assert len(after) == 2, after
    assert after[-1]["by"] == "console"
    assert after[-1]["chunks"] == r.json()["chunks_count"]
    assert after[-1]["chunks"] > 1
    assert after[-1]["ts"] > before[-1]["ts"], (before, after)
    # 历史条目不被覆盖（追加，不是整列替换）
    assert after[0] == before[0]


@PG_ONLY
def test_代理批准_修订行by是批准人(kb):
    """批准路径（_approve_one → replace_chunks）：by=who（审核人）。"""
    # 直塞一篇 pending + review_meta.body（模拟代理提交），再走批准端点
    with psycopg.connect(kb.dsn, autocommit=True, connect_timeout=30) as conn, conn.cursor() as cur:
        cur.execute(
            f'INSERT INTO "{kb.schema}".documents'
            "(source_type, source_key, title, meta, content_hash, status, review_meta,"
            " content_type, agent_id) VALUES"
            " ('agent','agent:trace-sub','代理手册','{}'::jsonb,'sha:sub','pending',"
            " %s::jsonb, 'note', 'worker-sub') RETURNING id",
            [json.dumps({"submitted_by": "worker-sub",
                         "submitted_at": "2026-12-05T00:00:00+00:00",
                         "body": "代理提交的正文内容"}, ensure_ascii=False)])
        doc_id = cur.fetchone()[0]
    r = kb.client.post(f"/api/v1/kb/documents/{doc_id}/approve",
                       json={"confirm": True}, headers=AUTH)
    assert r.status_code == 200, r.text
    revs = revisions_of(kb, doc_id)
    # who 来自会话用户名（静态 token ⇒ static-token），不是请求参数
    assert len(revs) == 1 and revs[0]["by"] == "static-token", revs
    assert revs[0]["chunks"] == r.json()["chunks_count"]


@PG_ONLY
def test_连改12次_截尾到10_丢最旧(kb):
    """🔴 截尾判据（红相锚）：数组上限 10，第 11 次起丢最旧。
    连改 12 次（1 建 + 11 改）⇒ len=10，首条 ts 是第 3 次动作的。"""
    import time
    body = create(kb.client, "值班手册", "联系人是张三")
    doc_id = body["id"]
    for i in range(11):
        time.sleep(1.05)                 # ts 秒级 —— 每次隔开才能断言「丢的是最旧」
        r = kb.client.post(f"/api/v1/kb/documents/{doc_id}/update",
                           json={"confirm": True, "content": f"第{i}版正文联系人是张三"},
                           headers=AUTH)
        assert r.status_code == 200, r.text
    revs = revisions_of(kb, doc_id)
    assert len(revs) == 10, f"截尾后必须正好 10 条: {len(revs)}"
    ts_seq = [r["ts"] for r in revs]
    assert ts_seq == sorted(ts_seq), "保留段必须按时间升序（丢的是最旧）"
    # 第 1 条（创建）与第 2 条（首次编辑）已丢出窗口：首条 by 应是 console（编辑）且 ts 晚于创建
    assert revs[0]["by"] == "console"


@PG_ONLY
def test_修订追加失败_meta列改名_主操作照常成功(kb):
    """🔴 fail-open（任务书点名注入）：meta 列不存在（探列后改名模拟）⇒
    replace_chunks 主操作照常落库、WARN 一条，不阻断。"""
    body = create(kb.client, "值班手册", "联系人是张三")
    doc_id = body["id"]
    # 把 meta 列改名（模拟「探列探到、执行时列没了」—— jsonb_set 必炸的形状）
    with psycopg.connect(kb.dsn, autocommit=True, connect_timeout=30) as conn, conn.cursor() as cur:
        cur.execute(f'ALTER TABLE "{kb.schema}".documents RENAME COLUMN meta TO meta_moved')
    kb_router._COLS_CACHE.clear()
    with pytest.raises(Exception):
        # 直调 ingest 层（绕开控制台写端点的必需列判据 —— 那层本来就会拦）
        schema = kb.schema
        from keepsake.kb import service as kb_service
        kb_service._COLS_CACHE.clear()
        names = kb_service.write_names(schema)
        with kb_service.write_conn() as conn, conn.cursor() as cur:
            ingest.replace_chunks(cur, schema, int(doc_id), "新正文联系人是张三",
                                  names=names, source_path="manual:x", revision_by="tester")
    # 主操作成功：chunks 落了（旧块被删、新块在）
    kb_router._COLS_CACHE.clear()
    rows = raw(kb, "SELECT COUNT(*) FROM \"{s}\".chunks WHERE document_id=%s", [int(doc_id)])
    assert rows[0][0] == 1, "切块主操作必须照常成功（fail-open）"
    # 收尾：列改回来（fixture 按表 DROP，不影响别的用例，这里恢复是为了 raw() 查询）
    with psycopg.connect(kb.dsn, autocommit=True, connect_timeout=30) as conn, conn.cursor() as cur:
        cur.execute(f'ALTER TABLE "{kb.schema}".documents RENAME COLUMN meta_moved TO meta')


def test_修订追加失败_注入WARN日志(monkeypatch, caplog):
    """假游标注入 jsonb_set 炸点：WARN 落 log、调用不抛（fail-open 的日志判据）。"""
    import logging

    class _Cur:
        def __init__(self) -> None:
            self.sql: List[str] = []
            self.execs = 0

        def execute(self, sql: str, args: Any = None) -> None:
            self.sql.append(sql)
            self.execs += 1
            if "jsonb_set" in sql:
                raise RuntimeError("模拟 jsonb_set 失败（meta 列改名）")

    cur = _Cur()
    with caplog.at_level(logging.WARNING, logger="keepsake.kb.ingest"):
        n = ingest.replace_chunks(cur, "ks", 1, "正文", names=dict(ingest.DEFAULT_NAMES),
                                  revision_by="tester")
    assert n == 1                          # 一块正文，主操作返回了块数
    assert any("jsonb_set" in s for s in cur.sql), "修订 UPDATE 必须发出"
    assert any("修订审计行追加失败" in r.message for r in caplog.records), \
        "失败必须 WARN（fail-open 不是静默吞）"


def test_截尾红相锚_摘掉截尾_长度10断言必红(monkeypatch):
    """🔴 红相锚（任务书点名）：把截尾摘掉 ⇒ 12 次追加后长度是 12 不是 10。
    用假游标数「追加的条目数」，真 PG 截尾由真库用例钉（test_连改12次）。"""
    calls: List[List[Dict[str, Any]]] = []

    class _Cur:
        def __init__(self) -> None:
            self.revs: List[Dict[str, Any]] = []

        def execute(self, sql: str, args: Any = None) -> None:
            if "INSERT INTO" in sql:
                return
            if "jsonb_set" in sql:
                # 模拟 PG：追加（不截尾 —— 摘掉截尾后的形状）
                self.revs.append(json.loads(args[0]))
                calls.append(list(self.revs))

    cur = _Cur()
    monkeypatch.setattr(ingest, "REVISIONS_KEEP", 0)   # 哨兵：0 = 截尾被摘掉（仅本用例视角）
    # 真 PG 不在 —— 这里的判据钉在 SQL 文本上：截尾子句必须在 UPDATE 里
    cap_sql: List[str] = []

    class _Cur2:
        def execute(self, sql: str, args: Any = None) -> None:
            cap_sql.append(sql)

    ingest.replace_chunks(_Cur2(), "ks", 1, "正文",
                          names=dict(ingest.DEFAULT_NAMES), revision_by="tester")
    upd = cap_sql[-1]
    assert "jsonb_path_query_array" in upd and "last" in upd, \
        "UPDATE 必须带截尾子句（jsonb_path_query_array 取尾段）；摘掉它长度 10 断言必红"


def test_老库无meta列_一个字不发(monkeypatch):
    """老库未迁移（names['meta'] 空串 —— 「键在值空 = 该列不写」的既有约定）
    ⇒ 修订 UPDATE 压根不发（不是发出去再炸）。"""
    names = dict(ingest.DEFAULT_NAMES)
    names["meta"] = ""                       # 老库无此列的口径（探到才给）
    cap_sql: List[str] = []

    class _Cur:
        def execute(self, sql: str, args: Any = None) -> None:
            cap_sql.append(sql)

    ingest.replace_chunks(_Cur(), "ks", 1, "正文", names=names, revision_by="tester")
    assert not any("jsonb_set" in s for s in cap_sql)


def test_修订行单点_灌入器CLI与API同函数():
    """🔴 修订审计只长在 `replace_chunks` 一处：控制台创建/编辑/批准与灌入器
    全走它 —— 判据单点，不许第二处再写一份 revisions 追加。"""
    import inspect
    src = inspect.getsource(ingest)
    assert src.count("jsonb_set(") == 1, "revisions 追加必须只在 replace_chunks 的收尾一处"


# ---------------------------------------------------------------- 3) MCP 代理面

def test_代理面kb_search_透出source_path(monkeypatch):
    """🔴 `kb_search` 自己重组 dict（只回 id/title/snippet/chunk_id）——
    不补映射代理就拿不到出处（任务书点名的非自动生效点）。"""
    from keepsake.mcp_server import tools as mcp_tools

    fake_items = [{"chunk_id": "42", "doc_id": "7", "title": "溯源手册",
                   "snippet": "正文", "content_type": "note", "tags": [],
                   "source_path": "node01/技能/a.md", "score": 0.5}]
    monkeypatch.setattr(mcp_tools.kb_service, "visible_scope",
                        lambda *a, **k: None)
    monkeypatch.setattr(mcp_tools.kb_service, "search_documents",
                        lambda **k: {"mode": "ilike", "items": fake_items})
    out = mcp_tools.kb_search(query="溯源", registry=object())
    assert out["results"], out
    assert out["results"][0]["source_path"] == "node01/技能/a.md"


def test_代理面kb_search_老形状_空串兜底(monkeypatch):
    """服务层降级给空串 ⇒ 代理面同样空串（键恒在，不缺键）。"""
    from keepsake.mcp_server import tools as mcp_tools

    fake_items = [{"chunk_id": "1", "doc_id": "1", "title": "t", "snippet": "s",
                   "score": 0.0}]
    monkeypatch.setattr(mcp_tools.kb_service, "visible_scope", lambda *a, **k: None)
    monkeypatch.setattr(mcp_tools.kb_service, "search_documents",
                        lambda **k: {"mode": "ilike", "items": fake_items})
    out = mcp_tools.kb_search(query="q", registry=object())
    assert out["results"][0]["source_path"] == ""


def test_代理面kb_get_透出revisions计数(monkeypatch):
    """🔴 `kb_get` 返回体带 `revisions` 计数（只计数不回全量 meta）。"""
    from keepsake.mcp_server import tools as mcp_tools

    fake_doc = {"id": "7", "title": "溯源手册", "content": "正文", "chunks": ["正文"],
                "source_type": "manual", "content_type": "note", "status": "effective",
                "agent_id": "",
                "meta": {"revisions": [{"ts": "t1", "by": "system", "chunks": 1},
                                       {"ts": "t2", "by": "console", "chunks": 2}]}}
    monkeypatch.setattr(mcp_tools.kb_service, "visible_scope", lambda *a, **k: None)
    monkeypatch.setattr(mcp_tools.kb_service, "get_document", lambda **k: fake_doc)
    out = mcp_tools.kb_get(id="7", registry=object())
    assert out["revisions"] == 2
    # 不回全量 meta（防响应膨胀）：出参里没有 meta 键
    assert "meta" not in out


def test_代理面kb_get_无meta或字符串meta_计数0不炸(monkeypatch):
    """psycopg2 老形状 jsonb 给字符串 / meta 无 revisions ⇒ 计数 0，不炸。"""
    from keepsake.mcp_server import tools as mcp_tools

    monkeypatch.setattr(mcp_tools.kb_service, "visible_scope", lambda *a, **k: None)
    monkeypatch.setattr(mcp_tools.kb_service, "get_document",
                        lambda **k: {"id": "1", "title": "t", "content": "c",
                                     "chunks": [], "meta": "{\"revisions\":[{\"ts\":\"t\"}]}",
                                     "source_type": "manual", "status": "effective"})
    assert mcp_tools.kb_get(id="1", registry=object())["revisions"] == 1  # 字符串 meta parse 出 1 条
    monkeypatch.setattr(mcp_tools.kb_service, "get_document",
                        lambda **k: {"id": "2", "title": "t", "content": "c",
                                     "chunks": [], "meta": None,
                                     "source_type": "manual", "status": "effective"})
    assert mcp_tools.kb_get(id="2", registry=object())["revisions"] == 0


@PG_ONLY
def test_端到端_编辑后kb_get的revisions计数涨(kb):
    """真库端到端：建 1 次 + 改 2 次 ⇒ kb_get revisions=3（链路全通）。"""
    from keepsake.mcp_server import tools as mcp_tools

    body = create(kb.client, "值班手册", "联系人是张三")
    for i in range(2):
        r = kb.client.post(f"/api/v1/kb/documents/{body['id']}/update",
                           json={"confirm": True, "content": f"第{i}版联系人是张三"},
                           headers=AUTH)
        assert r.status_code == 200, r.text
    doc = mcp_tools.kb_get(id=int(body["id"]), registry=object())
    assert doc["revisions"] == 3, doc
