"""KB 修订回滚（2026-12 kb_revision_rollback）—— 持久化回归。

钉死任务书点名的六件判据（G1）：

  1. **首次改动 ⇒ 改前版落 seq=1**：建一篇（创建时表里已有历史，seq 从 2 起），
     灌入器/老库文档首次被重灌时 MAX 为 0 ⇒ seq=1 就是改前当前版。
  2. **连改 12 次 ⇒ 截尾留 10**：kb_doc_revisions 只留最近 10 条，丢最旧。
  3. **无表（老库）⇒ 正文照常入库 + WARN**、S5 审计旧行为不变（探表
     `to_regclass` 探不到 ⇒ 零 INSERT，fail-open）。
  4. **revert 后正文 = 目标版** 且**新增一行 revert 记录**（写回走正常更新链，
     自身也生成 revision 行 ⇒ 回滚可再回滚）。
  5. **revert 不存在的 seq ⇒ 404**（快照被截尾/从未记录，不猜不兜底）。
  6. **快照 INSERT 抛 ⇒ 主操作不回滚**（fail-open 方向正确：切块照常落库）。

**用真 PG**（to_regclass / 截尾 DELETE 都是 PG 专有）：连
KEEPSAKE_PG_TEST_HOST（缺省 postgres.test.example）/keepsake_test，
每个用例独立 schema，用完 `DROP SCHEMA ... CASCADE`；读不到凭据 skip ——
与 tests/api/test_kb_traceability.py 同一套基建。假游标用例不碰库，任何环境都跑。
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator, List

import pytest
from fastapi.testclient import TestClient

from keepsake.api.app import create_app
from keepsake.api.deps import get_storage
from keepsake.api.routers import kb as kb_router
from keepsake.kb import ingest

TOKEN = "kbrev-test-token-not-a-real-secret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CREATE = "/api/v1/kb/documents"
ENV_PATH = Path.home() / ".keepsake_pg_test.env"
ALLOWED_HOST, ALLOWED_DBNAME = os.environ.get("KEEPSAKE_PG_TEST_HOST", "postgres.test.example"), "keepsake_test"
psycopg = pytest.importorskip("psycopg", reason="未装 psycopg")

#: 与生产同款 DDL（documents 带 meta jsonb —— S5 审计行的落点；chunks 带 source_path）。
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

#: 修订快照表（生产迁移 SQL `docs/sql/20261207_kb_revisions.sql` 的形状，逐字一致）
DDL_REVISIONS = (
    'CREATE TABLE IF NOT EXISTS "{s}".kb_doc_revisions ('
    ' doc_id bigint NOT NULL, seq int NOT NULL, body text, content_type text,'
    ' ts timestamptz NOT NULL DEFAULT now(), by text, PRIMARY KEY (doc_id, seq))',
    'CREATE INDEX IF NOT EXISTS kb_doc_revisions_doc_seq_idx'
    ' ON "{s}".kb_doc_revisions (doc_id, seq DESC)',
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

def _kb_with(monkeypatch, tmp_path, *, revisions: bool) -> Iterator[SimpleNamespace]:
    """隔离 schema + 控制台客户端；`revisions=False` 模拟老库（无快照表）。"""
    if not _pg_ready:
        pytest.skip("无测试库凭据，跳过 PG 真库")
    schema = f"ks_rev_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(DSN, autocommit=True, connect_timeout=30) as conn, conn.cursor() as cur:
        for stmt in DDL:
            cur.execute(stmt.format(s=schema))
        if revisions:
            for stmt in DDL_REVISIONS:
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
    """新形状隔离库（含快照表）+ 控制台客户端。"""
    yield from _kb_with(monkeypatch, tmp_path, revisions=True)


@pytest.fixture()
def legacy_kb(monkeypatch, tmp_path) -> Iterator[SimpleNamespace]:
    """老库形状（无 kb_doc_revisions 表）。"""
    yield from _kb_with(monkeypatch, tmp_path, revisions=False)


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


def update(client: TestClient, doc_id: Any, content: str) -> Dict[str, Any]:
    r = client.post(f"/api/v1/kb/documents/{doc_id}/update",
                    json={"confirm": True, "content": content}, headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


def snaps(kb: SimpleNamespace, doc_id: Any) -> List[Dict[str, Any]]:
    """直读该文档的快照行（判据的真源，不经过 API）。"""
    rows = raw(kb, "SELECT seq, body, content_type, by FROM \"{s}\".kb_doc_revisions"
                   " WHERE doc_id=%s ORDER BY seq ASC", [int(doc_id)])
    return [{"seq": r[0], "body": r[1], "content_type": r[2], "by": r[3]} for r in rows]


def chunks_of(kb: SimpleNamespace, doc_id: Any) -> List[str]:
    rows = raw(kb, "SELECT text FROM \"{s}\".chunks WHERE document_id=%s ORDER BY ord",
               [int(doc_id)])
    return [r[0] for r in rows]


def revisions_meta(kb: SimpleNamespace, doc_id: Any) -> List[Dict[str, Any]]:
    """S5 审计旧行（documents.meta.revisions）—— 用例③要它「行为不变」。"""
    rows = raw(kb, "SELECT meta->'revisions' FROM \"{s}\".documents WHERE id=%s", [int(doc_id)])
    return rows[0][0] or []


# ---------------------------------------------------------------- G1① 首次改动 ⇒ seq=1

@PG_ONLY
def test_首次改动_改前版落seq1(kb):
    """🔴 判据①（任务书点名）：表里无该文档历史时 MAX=0 ⇒ seq=1 就是改前当前版。
    灌入器/老文档路径首次被重灌（直调 ingest）时同样成立。"""
    # 直塞一篇文档 + 旧块（模拟「迁移前就在库里的老文档」—— 它没经过创建端点）
    with psycopg.connect(kb.dsn, autocommit=True, connect_timeout=30) as conn, conn.cursor() as cur:
        cur.execute(
            f'INSERT INTO "{kb.schema}".documents'
            "(source_type, source_key, title, meta, content_hash) VALUES"
            " ('manual','manual:rev01','老文档','{}'::jsonb,'sha:rev01') RETURNING id")
        doc_id = cur.fetchone()[0]
        cur.execute(f'INSERT INTO "{kb.schema}".chunks(document_id, ord, text, source_path)'
                    " VALUES (%s, 0, %s, %s)", [doc_id, "改前的那份老正文", "manual:rev01"])
    from keepsake.kb import service as kb_service
    names = kb_service.write_names(kb.schema)
    with kb_service.write_conn() as conn, conn.cursor() as cur:
        ingest.replace_chunks(cur, kb.schema, int(doc_id), "重灌后的新正文",
                              names=names, source_path="manual:rev01", revision_by="tester")
    ss = snaps(kb, doc_id)
    assert len(ss) == 1, ss
    assert ss[0]["seq"] == 1, "首次改动必须落 seq=1"
    assert ss[0]["body"] == "改前的那份老正文", ss[0]
    assert ss[0]["by"] == "tester"
    # 主操作照常：新正文已切块
    assert chunks_of(kb, doc_id) == ["重灌后的新正文"]


@PG_ONLY
def test_控制台创建_快照与审计行同事务起步(kb):
    """控制台创建路径：创建时表里无历史 ⇒ seq=1 = 创建前（空正文）。"""
    body = create(kb.client, "值班手册", "联系人是张三")
    ss = snaps(kb, body["id"])
    assert ss and ss[0]["seq"] == 1, ss
    assert ss[0]["body"] == "", "创建前的正文是空（尚无切片）"


# ---------------------------------------------------------------- G1② 连改 12 次 ⇒ 截尾留 10

@PG_ONLY
def test_连改12次_截尾留10_丢最旧(kb):
    """🔴 判据②（任务书点名）：快照表每文档最多 10 条，第 11 次起丢最旧。"""
    body = create(kb.client, "值班手册", "第0版联系人是张三")
    doc_id = body["id"]
    for i in range(1, 12):
        update(kb.client, doc_id, f"第{i}版联系人是张三")
    ss = snaps(kb, doc_id)
    seqs = [x["seq"] for x in ss]
    assert len(ss) == 10, f"截尾后必须正好 10 条: {len(ss)}"
    assert seqs == sorted(seqs), "保留段必须按 seq 升序"
    # 丢的是最旧：seq 从某截断点起连续到当前 max（首条 seq > 1）
    assert seqs[0] > 1 and seqs[-1] == len(seqs) + seqs[0] - 1, seqs
    # 截尾后留下的最后一条 = 改前最后一版（第 11 版）
    assert ss[-1]["body"] == "第10版联系人是张三", ss[-1]


# ---------------------------------------------------------------- G1③ 无表（老库）⇒ 照常入库 + WARN

@PG_ONLY
def test_无表老库_正文照常入库_WARN_审计旧行为不变(legacy_kb, caplog):
    """🔴 判据③（任务书点名）：老库无 kb_doc_revisions ⇒ 探表零 INSERT、
    正文照常切块入库、WARN 一条；S5 的 meta.revisions 审计旧行为不变。"""
    body = create(legacy_kb.client, "老库手记", "老库正文联系人是李四")
    doc_id = int(body["id"])
    # 正文照常入库
    assert chunks_of(legacy_kb, doc_id) == ["老库正文联系人是李四"]
    # 快照表压根不存在（老库）：审计旧行为不变
    assert len(revisions_meta(legacy_kb, doc_id)) == 1
    # WARN 落 log（再触发一次编辑，创建那次在 TestClient 里 log 不一定收得到）
    with caplog.at_level(logging.WARNING, logger="keepsake.kb.ingest"):
        update(legacy_kb.client, doc_id, "改后的新正文联系人是李四")
    assert any("快照表不存在" in r.message for r in caplog.records), \
        "老库无表必须 WARN（fail-open 不是静默吞）"
    assert chunks_of(legacy_kb, doc_id) == ["改后的新正文联系人是李四"]
    assert len(revisions_meta(legacy_kb, doc_id)) == 2, "S5 审计行照常追加"
    # 老库无表 ⇒ 快照列表回空、revert 404（不是 500）
    r = legacy_kb.client.get(f"/api/v1/kb/documents/{doc_id}/revisions", headers=AUTH)
    assert r.status_code == 200 and r.json()["items"] == []
    r = legacy_kb.client.post(f"/api/v1/kb/documents/{doc_id}/revert",
                              json={"seq": 1}, headers=AUTH)
    assert r.status_code == 404, r.text


def test_老库无快照表_零INSERT_审计SQL照发(monkeypatch, caplog):
    """假游标判据：names 正常、表不存在 ⇒ to_regclass 回 NULL，快照 INSERT 一个不发，
    S5 审计 jsonb_set UPDATE 照发（旧行为不变）。不碰库，任何环境都跑。"""

    class _Cur:
        def __init__(self) -> None:
            self.sql: List[str] = []

        def execute(self, sql: str, args: Any = None) -> None:
            self.sql.append(sql)

        def fetchone(self) -> Any:
            # 探表 → NULL；其余（取正文 MAX 等）不该被走到
            if "to_regclass" in self.sql[-1]:
                return {"ok": False}
            return None

        def fetchall(self) -> List[Any]:
            return []          # 取改前正文：无切片

    cur = _Cur()
    with caplog.at_level(logging.WARNING, logger="keepsake.kb.ingest"):
        ingest.replace_chunks(cur, "ks", 1, "正文", names=dict(ingest.DEFAULT_NAMES),
                              revision_by="tester")
    assert any("INSERT INTO ks.kb_doc_revisions" in s for s in cur.sql) is False, \
        "表不存在必须零快照 INSERT"
    assert any("jsonb_set" in s for s in cur.sql), "S5 审计旧行为不变（UPDATE 照发）"
    assert any("快照表不存在" in r.message for r in caplog.records)


# ---------------------------------------------------------------- G1④ revert 后正文=目标版 + 新增 revert 记录

@PG_ONLY
def test_revert后正文等于目标版_且新增revert记录(kb):
    """🔴 判据④（任务书点名 + 红相锚）：还原后正文=目标版、检索可命中；
    写回自身也生成 revision 行（by=revert:...）⇒ 回滚可再回滚。"""
    body = create(kb.client, "值班手册", "阿里云版联系人是张三")
    doc_id = body["id"]
    update(kb.client, doc_id, "火山引擎版联系人是李四")
    # 还原到 seq=2（阿里云版 = 首次编辑前那份）
    ss = snaps(kb, doc_id)
    assert [x["seq"] for x in ss] == [1, 2], ss
    r = kb.client.post(f"/api/v1/kb/documents/{doc_id}/revert",
                       json={"seq": 2}, headers=AUTH)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["chunks_count"] == 1
    # 正文 = 目标版（chunks 里找得到旧词、找 not 新词 —— 双向，防「索引整个空了」假绿）
    texts = chunks_of(kb, doc_id)
    assert any("阿里云版联系人是张三" in t for t in texts), texts
    assert not any("火山引擎" in t for t in texts), texts
    # 检索可命中（重切过了，检索索引活的）
    sr = kb.client.get("/api/v1/kb/search?q=阿里云版", headers=AUTH)
    assert sr.status_code == 200 and sr.json()["items"], sr.text
    # 新增一行 revert 记录：seq=3、by=revert:...、body=还原**前**那份（火山版）
    ss2 = snaps(kb, doc_id)
    assert len(ss2) == 3, ss2
    assert ss2[-1]["seq"] == 3 and ss2[-1]["by"].startswith("revert:"), ss2[-1]
    assert ss2[-1]["body"] == "火山引擎版联系人是李四", ss2[-1]
    # 回滚可再回滚：还原到 seq=3 ⇒ 回到火山版
    r2 = kb.client.post(f"/api/v1/kb/documents/{doc_id}/revert",
                        json={"seq": 3}, headers=AUTH)
    assert r2.status_code == 200, r2.text
    assert any("火山引擎版联系人是李四" in t for t in chunks_of(kb, doc_id))


@PG_ONLY
def test_revisions列表_不回body_只给大小(kb):
    """列表出参形状：[{seq, ts, by, content_type, size}]，size=length(body)；
    🔴 不回 body（防膨胀）。"""
    body = create(kb.client, "值班手册", "正文联系人是王五")
    update(kb.client, body["id"], "第二版联系人是王五")
    r = kb.client.get(f"/api/v1/kb/documents/{body['id']}/revisions", headers=AUTH)
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert len(items) == 2
    assert [i["seq"] for i in items] == [2, 1], "列表按 seq 降序（最新的在最上）"
    for i in items:
        assert set(i.keys()) == {"seq", "ts", "by", "content_type", "size"}, i
        assert "body" not in i
    assert items[1]["size"] == 0, "创建前那份（空正文）大小 0"


# ---------------------------------------------------------------- G1⑤ revert 不存在的 seq ⇒ 4xx

@PG_ONLY
def test_revert不存在的seq_404_不猜不兜底(kb):
    """🔴 判据⑤：快照被截尾掉/从未记录 ⇒ 404 kb_revision_missing（不拿别的版本冒充）。"""
    body = create(kb.client, "值班手册", "第0版联系人是赵六")
    doc_id = body["id"]
    r = kb.client.post(f"/api/v1/kb/documents/{doc_id}/revert",
                       json={"seq": 99}, headers=AUTH)
    assert r.status_code == 404, r.text
    assert r.json()["detail"]["error"] == "kb_revision_missing", r.text
    # seq 非法（0 / 负数）⇒ 400
    r = kb.client.post(f"/api/v1/kb/documents/{doc_id}/revert",
                       json={"seq": 0}, headers=AUTH)
    assert r.status_code == 400, r.text
    # 文档不存在 ⇒ 404
    r = kb.client.post("/api/v1/kb/documents/999999/revert",
                       json={"seq": 1}, headers=AUTH)
    assert r.status_code == 404, r.text
    # 灌入器域（skill）还原 ⇒ 409（写域闸门）
    with psycopg.connect(kb.dsn, autocommit=True, connect_timeout=30) as conn, conn.cursor() as cur:
        cur.execute(
            f'INSERT INTO "{kb.schema}".documents'
            "(source_type, source_key, title, meta, content_hash, content_type) VALUES"
            " ('skill','skill:x','技能文档','{}'::jsonb,'sha:sk','skill') RETURNING id")
        sk_id = cur.fetchone()[0]
    r = kb.client.post(f"/api/v1/kb/documents/{sk_id}/revert",
                       json={"seq": 1}, headers=AUTH)
    assert r.status_code == 409, r.text


# ---------------------------------------------------------------- G1⑥ 快照 INSERT 抛 ⇒ 主操作不回滚

@PG_ONLY
def test_快照INSERT抛_主操作照常落库不回滚(kb):
    """🔴 判据⑥（fail-open 方向）：把快照表改名（模拟探到、执行时没了）⇒
    replace_chunks 主操作照常落库、WARN 一条。"""
    body = create(kb.client, "值班手册", "正文联系人是钱七")
    doc_id = int(body["id"])
    with psycopg.connect(kb.dsn, autocommit=True, connect_timeout=30) as conn, conn.cursor() as cur:
        cur.execute(f'ALTER TABLE "{kb.schema}".kb_doc_revisions RENAME TO kb_doc_revisions_moved')
    from keepsake.kb import service as kb_service
    kb_service._COLS_CACHE.clear()
    with kb_service.write_conn() as conn, conn.cursor() as cur:
        ingest.replace_chunks(cur, kb.schema, doc_id, "新正文联系人是钱七",
                              names=kb_service.write_names(kb.schema),
                              source_path="manual:x", revision_by="tester")
    assert chunks_of(kb, doc_id) == ["新正文联系人是钱七"], "切块主操作必须照常成功（fail-open）"


def test_快照INSERT抛_假游标注入WARN_主操作返回块数(monkeypatch, caplog):
    """假游标注入快照 INSERT 炸点：WARN 落 log、调用不抛、块数照常返回（fail-open 日志判据）。"""

    class _Cur:
        def __init__(self) -> None:
            self.sql: List[str] = []

        def execute(self, sql: str, args: Any = None) -> None:
            self.sql.append(sql)
            if "INSERT INTO ks.kb_doc_revisions" in sql:
                raise RuntimeError("模拟快照 INSERT 失败（表被改名）")

        def fetchone(self) -> Any:
            last = self.sql[-1]
            if "to_regclass" in last:
                return {"ok": True}
            if "MAX(seq)" in last:
                return {"top": 0}
            if "COUNT(*)" in last:
                return {"n": 0}
            return None

        def fetchall(self) -> List[Any]:
            return []          # 取改前正文：无切片（首次重灌）

    cur = _Cur()
    with caplog.at_level(logging.WARNING, logger="keepsake.kb.ingest"):
        n = ingest.replace_chunks(cur, "ks", 1, "正文", names=dict(ingest.DEFAULT_NAMES),
                                  revision_by="tester")
    assert n == 1                          # 主操作照常返回块数
    assert any("修订快照写入失败" in r.message for r in caplog.records), \
        "失败必须 WARN（fail-open 不是静默吞）"


# ---------------------------------------------------------------- G2 红相锚

def test_红相锚_摘掉快照写入_用例1判据必红(monkeypatch):
    """🔴 G2 红相锚一：monkeypatch 掉 `_snapshot_revision` ⇒ seq=1 判据必红。
    用假游标钉在 SQL 文本上：快照函数被摘 ⇒ kb_doc_revisions 的 INSERT 不再发出。"""
    cap_sql: List[str] = []

    class _Cur:
        def execute(self, sql: str, args: Any = None) -> None:
            cap_sql.append(sql)

        def fetchone(self) -> Any:
            if "to_regclass" in cap_sql[-1]:
                return {"ok": True}        # 表在：快照 INSERT 必须发出
            if "MAX(seq)" in cap_sql[-1]:
                return {"top": 0}
            return None

        def fetchall(self) -> List[Any]:
            return []

    ingest.replace_chunks(_Cur(), "ks", 1, "正文", names=dict(ingest.DEFAULT_NAMES),
                          revision_by="tester")
    assert any("INSERT INTO ks.kb_doc_revisions" in s for s in cap_sql), \
        "快照写入必须发出 INSERT（摘掉 _snapshot_revision 此断言红 ⇒ 复绿即锚成立）"
    monkeypatch.setattr(ingest, "_snapshot_revision", lambda *a, **k: None)
    cap_sql.clear()
    ingest.replace_chunks(_Cur(), "ks", 1, "正文", names=dict(ingest.DEFAULT_NAMES),
                          revision_by="tester")
    assert not any("INSERT INTO ks.kb_doc_revisions" in s for s in cap_sql), \
        "摘掉快照写入后 INSERT 必须消失（用例①的 seq=1 断言在此形状下必红）"


def test_红相锚_revert写回链必须走replace_chunks_不许直写SQL():
    """🔴 G2 红相锚二：revert 必须走正常更新链（ingest.update_document +
    ingest.replace_chunks，写回自身生成 revision 行）；换成直写 SQL（裸 UPDATE/INSERT
    chunks）⇒ 用例④的「新增 revert 记录」断言真红。钉在路由源码上。"""
    import inspect
    src = inspect.getsource(kb_router.kb_revert_document)
    assert "ingest.replace_chunks" in src, "revert 写回必须经 replace_chunks（revision 链的写点）"
    assert "ingest.update_document" in src, "revert 必须经 update_document 刷新键与 hash"
    assert 'revision_by=f"revert:' in src, "写回的操作者必须带 revert 前缀（回滚可再回滚的判据）"


# ---------------------------------------------------------------- 链路外判据

def test_快照写入单点_只长在replace_chunks():
    """🔴 快照写入只长在 `replace_chunks` 一处（纪律同 S5 的 jsonb_set 单点）：
    控制台创建/编辑/批准与灌入器全走它，不许第二处再写一份快照 INSERT。"""
    src = inspect.getsource(ingest)
    assert src.count("INSERT INTO {schema}.{KB_REVISIONS_TABLE}") == 1, \
        "快照 INSERT 必须只在 _snapshot_revision 一处"


def test_快照列定义单点_迁移SQL同形状():
    """列定义只此一处（KB_REVISIONS_TABLE / REVISION_SNAPSHOT_KEEP），
    截尾保留数与审计行同值 10。"""
    assert ingest.KB_REVISIONS_TABLE == "kb_doc_revisions"
    assert ingest.REVISION_SNAPSHOT_KEEP == 10 == ingest.REVISIONS_KEEP
    import inspect
    src = inspect.getsource(ingest._snapshot_revision)
    assert "to_regclass" in src, "探表必须用 to_regclass（老库无表零改动）"
    assert f"REVISION_SNAPSHOT_KEEP" in src, "截尾必须用常量（不许魔法数字）"


import inspect  # noqa: E402 —— 上面几个用例共用，放文件尾避免与顶部 import 区打架
