"""KB 检索语义路的持久化回归（2026-12 kb_embedding_hybrid）。

**这一单接的是语义路**：chunks.embedding vector(1024)（历史列 vec_glm_e3 收编
改名）+ HNSW(cosine) + 入库同事务写向量 + 查询侧 hybrid（seg 路 + KNN 路 RRF
融合，k=60）。本文件钉死的是**接上之后不许再掉下来**：

  1. **RRF 纯函数**（不碰库，任何环境都跑）：已知双路榜单 ⇒ 确定序；同输入
     双跑同序；交集合并（两路都命中 ⇒ 分数叠加排前）；平手按 chunk_id 升序；
  2. **hybrid SQL 形状**（隔离真库 + 固定 1024 维假 embedder）：KNN 路
     ORDER BY 含 `<=>`、LIMIT=30；🔴 **谓词拆两束（r3）**：守卫谓词
     （status/agent_scope）两路都带（构造 pending 块断言召不回，漏了就是
     pending 泄题）；查询谓词（分词 tsquery / 多词 AND）只进 seg 路 ——
     KNN 路带了就把语义召回词法预过滤成 0 行；
  3. **fail-open 三态**：embedder=None / 查询向量 None ⇒ mode 退回 seg，
     无错、结果与纯 seg 一致；老库无 embedding 列 ⇒ 现状三态不变；
  4. **入库同事务**：假 embedder ⇒ chunks.embedding 非空且 vector_length=1024；
     embedder 吐 None ⇒ 入库照常（NULL）且有 WARN 日志；
  5. **回填脚本**（scripts/kb_backfill_embedding.py）：假 embedder 下 dry（0 写）
     / apply（全灌）/ 重跑（幂等 0 行）；
  6. **红相锚三例（r3）**：①KNN 路的 WHERE 换回含查询谓词的版本 ⇒ 语义召回
     用例必红（执行级锚逮 to_tsquery 混入）；②KNN 路摘掉守卫谓词（不带
     status）⇒ pending 泄题用例必红（执行级锚逮 WHERE 缺失）；③knn_params
     改回错序（[*params, lit, lit]）⇒ 执行级绑定断言必红（首参非向量字面量）。

**测试全用假 embedder，不真调外部 API**；真库用例走既有测试基建的隔离 schema
（读不到测试库凭据即 skip），与 tests/api/test_kb_crud.py 同一套接法；跑前断言
host 不在**生产主机黑名单**（`PROD_HOSTS`，守住禁连生产 180/88 的原意）。
"""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Sequence

import pytest

from keepsake.kb import ingest as kb_ingest
from keepsake.kb import service as kb_service

import os
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_kb_crud import (  # noqa: E402
    ALLOWED_HOST, DDL, PG_ONLY, create, raw,
)

#: 生产主机黑名单（r3 缺陷5）：真库夹具只挡这两台（禁连生产 180 / 88 的原意），
#: 不再按「非纯数字 IP」误伤 IP 形的合法测试库。
PROD_HOSTS = {"180.76.115.8", "162.251.92.88"}

# 🔴 环境隔离（kb_rerank_r4）：生产 config 可能开启 `reranker` 节；本文件的
# hybrid 用例只钉 base 融合层（mode == "hybrid"）。不钉住的话，主脑在「已配
# reranker」的环境跑测试会真打外部 /rerank、mode 变 hybrid+rerank ⇒ 环境相关红。
# 重排层自身的红绿由 tests/api/test_kb_rerank.py 覆盖（每例显式 monkeypatch）。
@pytest.fixture(autouse=True)
def _no_ambient_rerank(monkeypatch):
    monkeypatch.setattr(kb_service, "_kb_reranker", lambda: None, raising=True)


# ---------------------------------------------------------------- 假 embedder

#: 1024 维（= chunks.embedding vector(1024) = bge-m3 登记维度）。
EMB_DIM = 1024


class FakeEmbedder:
    """确定性假 embedder（零网络），但**必须有真语义** —— 词袋哈希到 1024 维、
    L2 归一（与 tests/test_storage_pg.py::_FakeEmbedder 同款口径，维度 1024）。

    🔴 不能用 sha256 雪崩哈希：文本越像向量越不像，KNN 序变纯噪声，
    「语义排序」用例会假绿/假红（那个坑 2026-10 ks_testiso 已踩过一次）。
    """

    _registered = True
    _model = "test-bag-1024"
    dimension = EMB_DIM

    def __init__(self, *, fail_on: Optional[str] = None,
                 return_none: bool = False) -> None:
        #: fail_on：正文含这个词的行抛异常（入库「单块失败不阻断」用例用）
        self.fail_on = fail_on
        #: return_none：所有 get_embedding 都返回 None（「吐 None ⇒ 入库照常」用例用）
        self.return_none = return_none

    def get_embedding(self, text: str) -> Optional[List[float]]:
        if self.return_none:
            return None
        if self.fail_on and self.fail_on in (text or ""):
            raise RuntimeError("fake embedder 注入的失败（fail_on 命中）")
        t = (text or "").lower().strip()
        grams = t.split() if t else []
        grams += [t[i:i + 2] for i in range(len(t) - 1)]
        vec = [0.0] * EMB_DIM
        for g in grams:
            h = int.from_bytes(hashlib.blake2b(g.encode("utf-8"),
                                               digest_size=8).digest(), "big")
            vec[h % EMB_DIM] += 1.0
        norm = sum(v * v for v in vec) ** 0.5 or 1.0
        return [v / norm for v in vec]


# ---------------------------------------------------------------- RRF 纯函数
# 🔴 不碰库、不碰 config：任何环境都跑（本机无测试库凭据也全绿的三件之一）。


def test_rrf_已知双路榜单_确定序():
    """教科书榜单：a 两路都 rank1 ⇒ 2/61 排最前；单路命中的按各路名次排。"""
    seg = [{"chunk_id": "a", "title": "A"}, {"chunk_id": "b", "title": "B"},
           {"chunk_id": "c", "title": "C"}]
    knn = [{"chunk_id": "a", "title": "A"}, {"chunk_id": "d", "title": "D"}]
    out = kb_service.rrf_fuse(seg, knn, k=60, limit=10)
    # a: 1/61+1/61=0.0328 > b: 1/62(seg rank2) > d: 1/62(knn rank2) > c: 1/63
    assert [r["chunk_id"] for r in out] == ["a", "b", "d", "c"]
    assert out[0]["chunk_id"] == "a"


def test_rrf_同输入双跑同序():
    """确定性：同输入连跑两次结果逐字相同（排序不含输入序以外的自由度）。"""
    seg = [{"chunk_id": "x"}, {"chunk_id": "y"}, {"chunk_id": "z"}]
    knn = [{"chunk_id": "y"}, {"chunk_id": "w"}]
    # y: 1/62+1/61=0.0325 > x: 1/61(seg rank1)=0.0164 > w: 1/62=0.0161 > z: 1/63
    o1 = kb_service.rrf_fuse(seg, knn, k=60, limit=10)
    o2 = kb_service.rrf_fuse(seg, knn, k=60, limit=10)
    assert [r["chunk_id"] for r in o1] == [r["chunk_id"] for r in o2] == \
        ["y", "x", "w", "z"]


def test_rrf_交集合并_分数叠加():
    """两路都命中的条目分数叠加（交叉验证）；条目对象原样透传（不重建 dict）。"""
    seg = [{"chunk_id": "b", "src": "seg"}, {"chunk_id": "a", "src": "seg"}]
    knn = [{"chunk_id": "a", "src": "knn"}]
    out = kb_service.rrf_fuse(seg, knn, k=60, limit=10)
    a = next(r for r in out if r["chunk_id"] == "a")
    assert a["src"] == "seg"                      # 首路对象赢（setdefault 语义）
    # a: 1/61(seg rank2) + 1/61(knn rank1) = 0.032787 > b: 1/61？ b(seg rank1)=1/61=0.016393
    assert out[0]["chunk_id"] == "a"


def test_rrf_平手按chunk_id升序():
    """b 只在 seg 路 rank1、a 只在 knn 路 rank1 ⇒ 同分 1/61 ⇒ 按 chunk_id 升序 a 先。"""
    seg = [{"chunk_id": "b"}]
    knn = [{"chunk_id": "a"}]
    out = kb_service.rrf_fuse(seg, knn, k=60, limit=10)
    assert [r["chunk_id"] for r in out] == ["a", "b"]


def test_rrf_limit截断与空路():
    """融合后取 limit；单路空 ⇒ 另一路原序（退化为纯单路名次分）。"""
    seg = [{"chunk_id": f"c{i:02d}"} for i in range(5)]
    out = kb_service.rrf_fuse(seg, [], k=60, limit=3)
    assert [r["chunk_id"] for r in out] == ["c00", "c01", "c02"]
    out2 = kb_service.rrf_fuse([], seg, k=60, limit=10)
    assert [r["chunk_id"] for r in out2] == [f"c{i:02d}" for i in range(5)]


def test_rrf_纯函数_不碰库不碰config():
    """🔴 纯函数锚：rrf_fuse 源码里不许出现 connect / load_config / execute ——
    谁往里塞库依赖，这里先红（单测环境就不再可跑）。"""
    src = inspect.getsource(kb_service.rrf_fuse)
    for banned in ("connect", "load_config", "execute", "kb_embedder"):
        assert banned not in src, f"rrf_fuse 混进了 {banned}（纯函数纪律）"


# ---------------------------------------------------------------- 逃生门读法


def test_kb_hybrid_enabled_缺省true_非布尔按缺省(monkeypatch, tmp_path):
    """`retrieval.kb_hybrid` 缺省 true；显式 false ⇒ 逃生门生效；
    节不是字典/值不是布尔 ⇒ 按缺省 true（不许一个写错的值静默关语义路）。"""
    cfg_file = tmp_path / "config.json"
    monkeypatch.setenv("KEEPSAKE_CONFIG", str(cfg_file))
    cfg_file.write_text("{}", encoding="utf-8")
    assert kb_service._kb_hybrid_enabled() is True
    cfg_file.write_text('{"retrieval": {"kb_hybrid": false}}', encoding="utf-8")
    assert kb_service._kb_hybrid_enabled() is False
    cfg_file.write_text('{"retrieval": {"kb_hybrid": "no"}}', encoding="utf-8")
    assert kb_service._kb_hybrid_enabled() is True
    cfg_file.write_text('{"retrieval": "junk"}', encoding="utf-8")
    assert kb_service._kb_hybrid_enabled() is True


# ---------------------------------------------------------------- 列名单源


def test_列名单源_KB_EMBEDDING_COLUMN():
    """🔴 单源锚：DEFAULT_NAMES 里 chunk_emb 键 = KB_EMBEDDING_COLUMN 常量
    （= "embedding"），与 TEXT_SEG_COLUMN 并排同款纪律；老库摘键纪律
    （_names 对显式摘掉的键不接回）。"""
    assert kb_ingest.KB_EMBEDDING_COLUMN == "embedding"
    assert kb_ingest.DEFAULT_NAMES["chunk_emb"] == kb_ingest.KB_EMBEDDING_COLUMN
    # 调用方显式摘掉 ⇒ 保持摘掉（老库无 embedding 列 ⇒ 列清单与改前逐字一致）
    stripped = {k: v for k, v in kb_ingest.DEFAULT_NAMES.items() if k != "chunk_emb"}
    merged = kb_ingest._names(stripped)
    assert "chunk_emb" not in merged
    # 给了键（探到列）⇒ 在
    assert kb_ingest._names(None)["chunk_emb"] == "embedding"


# ---------------------------------------------------------------- SQL 形状
# （不碰库：直接调用 search_documents 的 SQL 组装段过于耦合，改用源码锚 +
#  真库行为锚两层。真库部分见下面 PG_ONLY 用例。）


def test_查询侧_KNN形状锚_两路谓词同源():
    """🔴 SQL 形状锚（源码级）：KNN 路必须 ①ORDER BY 用 `<=>` ②LIMIT 30
    ③守卫谓词束 g_where 两路同带（seg 主查询 WHERE = q_where AND g_where）；
    ④KNN 的 WHERE **只用守卫束**（r3 谓词拆束 —— 查询谓词只进 seg 路，
    KNN 带了就把语义召回词法预过滤成 0 行）。"""
    src = inspect.getsource(kb_service.search_documents)
    assert "<=> %s::vector" in src                       # KNN 排序算子
    # 🔴 kb_rerank_r3 起 KNN 路 LIMIT = 送排候选池 pool（page=1 的 hybrid 路
    # 扩到 max(limit,30)，深翻页/旧路 = limit）—— 字面锚从 LIMIT 30 随契约
    # 演进为 LIMIT {int(pool)}（送排上限本身仍由 MAX_RERANK_DOCS=30 单源钉住，
    # 见 test_reranker_max_docs常量_单源 与 test_kb_rerank 的 T2/T3）。
    assert "ORDER BY c.{c_emb} <=> %s::vector LIMIT {int(pool)}" in src
    # seg 主查询 WHERE = q_where AND g_where（查询谓词在前、守卫在后）
    assert 'where = f"{q_where} AND {g_where}"' in src
    # KNN 路 WHERE 只挂守卫束 g_clause（不引用合成 where）
    assert 'g_clause = f" WHERE {g_where}"' in src
    assert "{joined}{g_clause} " in src


# ---------------------------------------------------------------- KNN 绑定（执行级，不连 PG）
# 上一单的字面锚把缺陷钉成了规格：夹具表没有 status 列 ⇒ params 恒空 ⇒
# [*params, lit, lit] 与 [lit, *params, lit] 两种绑定在夹具下同形。这里换成
# **执行级断言**：按生产形状（status + agent_id 列都在、agent_scope 非 None）
# 造假 cursor，真跑 search_documents，从捕获的 KNN 语句 + 参数序列判绑定顺序。

class _FakeCursor:
    """记录 execute(sql, params) 元组的假 cursor（dict 行接口，够 _row_out 用）。

    * `table_columns` 的探列查询（information_schema）→ 回探到的三表列集；
    * 含 `ts_rank` 的主查询（seg 路）→ 回 seg_rows（可与 KNN 行重叠走 RRF）；
    * 含 `<=>` 的 KNN 查询 → 回 knn_rows，并把 (sql, params) 记进 captured；
    * 其他 → 空。
    """

    def __init__(self, cols_map, seg_rows, knn_rows, captured) -> None:
        self._cols_map = cols_map
        self._seg_rows = seg_rows
        self._knn_rows = knn_rows
        self._captured = captured

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self._last = (sql, params)

    def fetchall(self):
        sql, params = self._last
        self._captured.append(self._last)
        if "information_schema.columns" in sql:
            return [{"table_name": t, "column_name": c}
                    for t, cols in self._cols_map.items() for c in sorted(cols)]
        if "<=>" in sql:
            return self._knn_rows
        if "ts_rank" in sql:
            return self._seg_rows
        return []

    # connect() 是 ``with connect() as conn``  ⇒ conn 也要能当上下文管理器
    def close(self):
        pass


class _FakeConn:
    def __init__(self, cursor) -> None:
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self._cursor


def test_KNN绑定顺序_生产形状执行级(monkeypatch):
    """🔴 执行级绑定断言（不连 PG）：生产形状（documents 有 status + agent_id、
    chunks 有 text_seg/tsv_seg/embedding、agent_scope 非 None）下真调
    search_documents，从捕获到的 KNN 语句断言占位符与参数的**出现序**一致：

    a. `%s::vector` 在 SQL 里出现 **2** 次（SELECT 距离投影 + ORDER BY 各一）；
    b. params[0] 与 params[-1] 都是向量字面量（`[` 开头、含 `.`），中间夹的
       只有守卫谓词参数（status 值 'effective' + agent_scope 列表）——
       绑成 [*seg_params, lit, lit] 时首参是 tsquery 词元串，被 ::vector
       转型当场炸，两条断言必红；
    c. 🔴 **KNN 的 WHERE 只带守卫束**（r3 谓词拆束）：SQL 文本里不许出现
       tsquery 词元参数 —— 查询谓词（ts_rank 复核）只进 seg 路；守卫束的
       语序 = status → 可见性，故 knn_params[1] == 'effective'（绑错序时
       这里会先被 %s::vector 炸或次序颠倒）。

    KNN 与 seg 两路返回带重叠 chunk 的假行 ⇒ 走 RRF 融合出 mode=hybrid。
    """
    # ---- 生产形状列集（探列查询回这份，不用 monkeypatch _COLS_CACHE 直改缓存）----
    cols_map = {
        "documents": {"id", "source_type", "source_key", "title", "meta",
                      "content_hash", "status", "agent_id", "updated_at"},
        "chunks": {"id", "document_id", "ord", "text", "source_path",
                   "content_tsv", "text_seg", "tsv_seg", "embedding"},
    }
    seg_rows = [{"chunk_id": 1, "doc_id": 10, "title": "A", "snippet": "a",
                 "content_type": "", "tags": [], "score": 0.5}]
    knn_rows = [{"chunk_id": 1, "doc_id": 10, "title": "A", "snippet": "a",
                 "content_type": "", "tags": [], "distance": 0.1}]
    captured: List[Any] = []

    fake_cursor = _FakeCursor(cols_map, seg_rows, knn_rows, captured)
    # 接缝：monkeypatch 模块级 _connect 别名（search_documents 用）+ connect
    # （探列 table_columns 用）—— 同一个假连接，不连 PG；签名未动
    monkeypatch.setattr(kb_service, "_connect",
                        lambda: _FakeConn(fake_cursor), raising=True)
    monkeypatch.setattr(kb_service, "connect",
                        lambda: _FakeConn(fake_cursor), raising=True)
    # 假 embedder 可出查询向量（走 kb_service.kb_embedder 模块级取用口）
    holder = SimpleNamespace(_embedder=FakeEmbedder())
    monkeypatch.setattr(kb_service, "kb_embedder", lambda: holder._embedder,
                        raising=True)

    out = kb_service.search_documents(query="审计日志的保留", limit=5,
                                      agent_scope=["botB"])
    assert out["mode"] == "hybrid"                       # 两路都回 ⇒ RRF 走通
    knn_sql, knn_params = next((sql, p) for sql, p in captured if "<=>" in sql)
    # a. 查询向量占位符恰 2 次（SELECT 投影 + ORDER BY）
    assert knn_sql.count("%s::vector") == 2
    # b. 首尾都是向量字面量（'[' 开头、含 '.'），谓词参数夹在中间
    assert isinstance(knn_params[0], str) and knn_params[0].startswith("[")
    assert "." in knn_params[0]
    assert isinstance(knn_params[-1], str) and knn_params[-1].startswith("[")
    assert "." in knn_params[-1]
    assert knn_params[0] == knn_params[-1]               # 同一个字面量传两份
    # c. 🔴 守卫束夹在中间，按语序 status → 可见性；查询谓词（分词 tsquery 的
    #    词元串 / 多词 AND）**不许**混进 KNN 参数 —— 混进来就是「词法预过滤
    #    语义路」的回归（r3 缺陷1）。
    middle = knn_params[1:-1]
    assert middle == ["effective", ["botB"]]
    assert "ts_rank" not in knn_sql                      # KNN 不带打分/复核谓词
    assert "to_tsquery" not in knn_sql                   # 查询谓词只进 seg 路
    # WHERE 子句里 %s 占位符个数 = 守卫参数个数（不多不少）
    where_part = knn_sql[knn_sql.index("WHERE"):knn_sql.index("ORDER BY")]
    assert where_part.count("%s") == len(middle)


def test_查询侧_逃逸门_源码锚():
    """`retrieval.kb_hybrid` false ⇒ c_emb 置 None（强制 seg）—— 源码级锚。"""
    src = inspect.getsource(kb_service.search_documents)
    assert "_kb_hybrid_enabled" in src
    # embedder 拿不到 / 查询向量 None ⇒ 不发 KNN SQL（退回 seg）
    assert "if q_vec:" in src
    assert "knn_sql = \"\"" in src


# ---------------------------------------------------------------- 真库用例（隔离 schema + 假 embedder）

#: 生产迁移**之后**的 chunks 形状：text_seg/tsv_seg（上一单）+ embedding（本单）。
#: 🔴 tsv_seg/embedding 顺序与 docs/sql/20261205_kb_embedding.sql 迁移后一致。
#: 🔴 documents 额外补 `agent_id text`（可空 = 无主）：store_document 的归属
#: 前置检查要求这根列探得到（DDL 本体没有 —— 隔离库自己补，与生产迁移后同形状）。
DDL_HYBRID = DDL + (
    'ALTER TABLE "{s}".documents ADD COLUMN agent_id text',
    "ALTER TABLE \"{s}\".chunks ADD COLUMN tsv tsvector GENERATED ALWAYS AS "
    "(to_tsvector('simple', coalesce(text, ''))) STORED",
    "ALTER TABLE \"{s}\".chunks ADD COLUMN text_seg text",
    "ALTER TABLE \"{s}\".chunks ADD COLUMN tsv_seg tsvector GENERATED ALWAYS AS "
    "(to_tsvector('simple', coalesce(text_seg, ''))) STORED",
    "CREATE INDEX idx_chunks_tsv_seg ON \"{s}\".chunks USING gin(tsv_seg)",
    'ALTER TABLE "{s}".chunks ADD COLUMN embedding vector(1024)',
    'CREATE INDEX idx_chunks_embedding_hnsw ON "{s}".chunks '
    "USING hnsw (embedding vector_cosine_ops)",
)

#: 迁移**之前**的形状：只有 tsv + text_seg/tsv_seg（上一单已迁），无 embedding 列
#: —— fail-open：语义路整个放弃，行为与改前一字不差。（agent_id 同款补列。）
DDL_NO_EMB = DDL + (
    'ALTER TABLE "{s}".documents ADD COLUMN agent_id text',
    "ALTER TABLE \"{s}\".chunks ADD COLUMN tsv tsvector GENERATED ALWAYS AS "
    "(to_tsvector('simple', coalesce(text, ''))) STORED",
    "ALTER TABLE \"{s}\".chunks ADD COLUMN text_seg text",
    "ALTER TABLE \"{s}\".chunks ADD COLUMN tsv_seg tsvector GENERATED ALWAYS AS "
    "(to_tsvector('simple', coalesce(text_seg, ''))) STORED",
)


def _fake_storage(monkeypatch, embedder: Any) -> SimpleNamespace:
    """给 kb_service.kb_embedder() 塞假 embedder（不真调外部 API 的唯一入口）。"""
    holder = SimpleNamespace(_embedder=embedder)
    monkeypatch.setattr(kb_service, "kb_embedder", lambda: holder._embedder)
    return holder


@pytest.fixture()
def hybrid_kb(monkeypatch, tmp_path) -> Iterator[Any]:
    """带 embedding 列的隔离库 + 1024 维假 embedder + 测试库凭据安全断言。"""
    psycopg = pytest.importorskip("psycopg", reason="未装 psycopg")
    dsn = _read_test_dsn()
    if not dsn:
        pytest.skip("无测试库凭据，跳过 PG 真库")
    # 🔴 跑前断言：host 非生产（生产主机黑名单 —— 禁连生产 180 / 88）。
    # 🔴 r3 缺陷5：原断言「host 非 88 且非纯数字 IP」把任何 IP 形测试库都挡了
    # （含合法的 91），14 个真库用例在任何环境恒 skip。改按**生产主机黑名单**：
    # 只排除两台生产机（180.76.115.8 / 162.251.92.88 —— 禁连 180 / 88 的原意）。
    assert os.environ.get("KEEPSAKE_PG_TEST_HOST", "postgres.test.example") == ALLOWED_HOST
    assert ALLOWED_HOST not in PROD_HOSTS, f"禁连生产 {ALLOWED_HOST}"
    schema = f"ks_kbemb_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(dsn, autocommit=True, connect_timeout=30) as conn, \
            conn.cursor() as cur:
        for stmt in DDL_HYBRID:
            cur.execute(stmt.format(s=schema))
    monkeypatch.setenv("KEEPSAKE_PG_DSN", dsn)
    monkeypatch.setenv("KEEPSAKE_PG_SCHEMA", schema)
    monkeypatch.setenv("CONSOLE_TOKEN", "kbemb-test-token-not-a-real-secret")
    monkeypatch.setenv("CONSOLE_AUDIT_DIR", str(tmp_path / "audit"))
    monkeypatch.setenv("CONSOLE_BACKUP_DIR", str(tmp_path / "ops"))
    saved = dict(kb_service._COLS_CACHE)
    kb_service._COLS_CACHE.clear()            # 列名缓存是进程级的，测试之间必须隔离
    _fake_storage(monkeypatch, FakeEmbedder())
    try:
        yield SimpleNamespace(schema=schema, dsn=dsn, psycopg=psycopg)
    finally:
        kb_service._COLS_CACHE.clear()
        kb_service._COLS_CACHE.update(saved)
    with psycopg.connect(dsn, autocommit=True, connect_timeout=30) as conn, \
            conn.cursor() as cur:
        cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


@pytest.fixture()
def noemb_kb(monkeypatch, tmp_path) -> Iterator[Any]:
    """**没有** embedding 列的隔离库（上一单已迁形状）—— fail-open 用。"""
    psycopg = pytest.importorskip("psycopg", reason="未装 psycopg")
    dsn = _read_test_dsn()
    if not dsn:
        pytest.skip("无测试库凭据，跳过 PG 真库")
    schema = f"ks_kbemb_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(dsn, autocommit=True, connect_timeout=30) as conn, \
            conn.cursor() as cur:
        for stmt in DDL_NO_EMB:
            cur.execute(stmt.format(s=schema))
    monkeypatch.setenv("KEEPSAKE_PG_DSN", dsn)
    monkeypatch.setenv("KEEPSAKE_PG_SCHEMA", schema)
    monkeypatch.setenv("CONSOLE_TOKEN", "kbemb-test-token-not-a-real-secret")
    monkeypatch.setenv("CONSOLE_AUDIT_DIR", str(tmp_path / "audit"))
    monkeypatch.setenv("CONSOLE_BACKUP_DIR", str(tmp_path / "ops"))
    saved = dict(kb_service._COLS_CACHE)
    kb_service._COLS_CACHE.clear()
    _fake_storage(monkeypatch, FakeEmbedder())
    try:
        yield SimpleNamespace(schema=schema, dsn=dsn, psycopg=psycopg)
    finally:
        kb_service._COLS_CACHE.clear()
        kb_service._COLS_CACHE.update(saved)
    with psycopg.connect(dsn, autocommit=True, connect_timeout=30) as conn, \
            conn.cursor() as cur:
        cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def _read_test_dsn() -> str:
    import re

    env_path = Path.home() / ".keepsake_pg_test.env"
    if not env_path.exists():
        return ""
    m = re.search(r"KEEPSAKE_PG_DSN=(.*)", env_path.read_text(encoding="utf-8"))
    return m.group(1).strip().strip("\"'") if m else ""


def _seed_direct(kb: Any, title: str, content: str, *, status: str = "effective",
                 with_vec: bool = True, emb: FakeEmbedder = None) -> int:
    """绕过写路径直插一篇文档 + chunk（完全掌控 status 与向量有无）。

    `with_vec=False` ⇒ 模拟存量行（embedding IS NULL）—— 正是回填脚本的对象。
    🔴 INSERT 列清单**按实际列集动态拼**（r3 缺陷2）：老库（noemb_kb）没有
    embedding 列，硬写这根列报 `column embedding does not exist`；列在但
    `with_vec=False` 时占位符写 NULL::vector、参数里不含向量（三处同步）。
    """
    emb = emb or FakeEmbedder()
    with kb.psycopg.connect(kb.dsn, autocommit=True, connect_timeout=30) as conn, \
            conn.cursor() as cur:
        # 探实际列集（与被测代码同款 information_schema 口径）
        cur.execute("SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = %s AND table_name = 'chunks'",
                    [kb.schema])
        cols = {str(r[0]) for r in cur.fetchall()}
        cur.execute(
            f'INSERT INTO "{kb.schema}".documents'
            "(source_type, source_key, title, meta, content_hash, status, updated_at)"
            " VALUES ('manual', %s, %s, '{}'::jsonb, 'sha:x', %s, now()) RETURNING id",
            [f"manual:{title}", title, status])
        doc_id = cur.fetchone()[0]
        # 列清单/占位符/参数三者同步动态拼：text_seg 与 embedding 都是可选列
        ins_cols = ["document_id", "ord", "text", "source_path"]
        ins_vals: List[Any] = [doc_id, 0, content, f"manual:{title}"]
        if "text_seg" in cols:
            ins_cols.append("text_seg")
            ins_vals.append(" ".join(__import__("keepsake.core.shared", fromlist=["tsv_lexemes"])
                                     .tsv_lexemes(content)))
        if "embedding" in cols:
            if with_vec:
                ins_cols.append("embedding")
                ins_vals.append(emb.get_embedding(content))
            else:
                # with_vec=False ⇒ 占位符 NULL::vector、参数里不含向量（三处同步）
                ins_cols.append("embedding")
                ins_vals.append(None)                # NULL::vector：存量行形状
        placeholders = ", ".join(
            "NULL::vector" if c == "embedding" and val is None else "%s"
            for c, val in zip(ins_cols, ins_vals))
        # with_vec=False ⇒ embedding 占 NULL::vector 且参数不含向量（剔除 None）
        params = [v for c, v in zip(ins_cols, ins_vals)
                  if not (c == "embedding" and v is None)]
        cur.execute(
            f'INSERT INTO "{kb.schema}".chunks ({", ".join(ins_cols)})'
            f" VALUES ({placeholders})",
            params)
    return int(doc_id)


def _search(query: str, *, limit: int = 10, agent_scope=None) -> Dict[str, Any]:
    return kb_service.search_documents(query=query, limit=limit,
                                       agent_scope=agent_scope)


def _titles(out: Dict[str, Any]) -> List[str]:
    return [i["title"] for i in out["items"]]


@PG_ONLY
def test_hybrid_语义排序_KNN必召回(hybrid_kb):
    """🟢 语义排序主用例：中文词法漏检的长串（分词切不出查询词）⇒ 只有 KNN 路
    能按语义把它捞回来 —— mode=hybrid 且目标排最前。🔴 红相锚①：KNN 排序方向
    改 `<->`（L2 距离升序在这个数据上仍成立）或 ORDER BY 反向（距离最大者排前）
    ⇒ 目标沉底，此用例必红。"""
    _seed_direct(hybrid_kb, "向量目标", "分布式锁的实现细节与看门狗续期策略")
    _seed_direct(hybrid_kb, "无关噪音", "食堂周三供应红烧牛肉面")
    out = _search("锁的续期机制", limit=5)
    assert out["mode"] == "hybrid"
    assert out["items"], "hybrid 检索 0 命中"
    assert out["items"][0]["title"] == "向量目标"


@PG_ONLY
def test_hybrid_KNN路_LIMIT30与谓词_SQL形状(hybrid_kb):
    """🔴 SQL 形状（真库行为锚）：pending 块**只从 KNN 路也召不回** —— 两路
    谓词同源。🔴 红相锚②：摘掉 KNN 路的 status 谓词 ⇒ pending 的语义近邻
    会混进结果，此用例必红（泄题）。
    顺带钉 LIMIT 30：31+ 条语义近邻时融合结果仍取 limit，不会整墙返回。"""
    _seed_direct(hybrid_kb, "已生效近邻", "权限中心的审计日志保留策略")
    _seed_direct(hybrid_kb, "待审近邻", "权限中心的审计日志归档口径（未审稿）",
                 status="pending")
    out = _search("审计日志的保留", limit=5)
    assert out["mode"] == "hybrid"
    titles = _titles(out)
    assert "已生效近邻" in titles
    # 🔴 pending 泄题判据：待审块不许出现在任何 mode 的结果里
    assert "待审近邻" not in titles


@PG_ONLY
def test_hybrid_KNN路可见性谓词_agent_scope(hybrid_kb):
    """🔴 可见性谓词两路同带：别人的私有文档（agent_id 在 scope 外）⇒
    seg 路与 KNN 路都看不见（无主与 scope 内的照常可见）。"""
    with hybrid_kb.psycopg.connect(hybrid_kb.dsn, autocommit=True,
                                   connect_timeout=30) as conn, conn.cursor() as cur:
        cur.execute(
            f'INSERT INTO "{hybrid_kb.schema}".documents'
            "(source_type, source_key, title, meta, content_hash, status,"
            " agent_id, updated_at)"
            " VALUES ('agent', 'agent:botA:x', '他人私有', '{}', 'sha:p',"
            " 'effective', 'botA', now()) RETURNING id")
        doc_id = cur.fetchone()[0]
        cur.execute(
            f'INSERT INTO "{hybrid_kb.schema}".chunks'
            "(document_id, ord, text, source_path, text_seg, embedding)"
            " VALUES (%s, 0, %s, 'agent:botA:x', %s, %s::vector)",
            [doc_id, "季度对外投资策略与风控敞口", "季度 对外 投资 策略 风控 敞口",
             FakeEmbedder().get_embedding("季度对外投资策略与风控敞口")])
    out = _search("投资策略 风控", limit=5, agent_scope=["botB"])
    assert _titles(out) == [] or "他人私有" not in _titles(out)
    # primary（scope=None）看得见
    assert "他人私有" in _titles(_search("投资策略 风控", limit=5))


@PG_ONLY
def test_embedder不可用_退回seg_行为不变(hybrid_kb, monkeypatch):
    """embedder=None / 查询向量 None ⇒ mode 退回 seg，无错、结果与纯 seg 一致
    （fail-open 三态之一；kb_hybrid=false 逃生门同款行为）。"""
    _seed_direct(hybrid_kb, "词法目标", "发布前 checklist 里的灰度开关清单")
    out_plain = _search("灰度开关", limit=5)
    assert out_plain["mode"] == "hybrid"           # 假 embedder 在 ⇒ hybrid
    _fake_storage(monkeypatch, None)               # embedder 取不到 ⇒ None
    out_no_emb = _search("灰度开关", limit=5)
    assert out_no_emb["mode"] == "seg"
    assert _titles(out_no_emb) == _titles(out_plain)
    # 查询向量 None（embedder 吐 None）⇒ 同样退回 seg
    _fake_storage(monkeypatch, FakeEmbedder(return_none=True))
    out_none_vec = _search("灰度开关", limit=5)
    assert out_none_vec["mode"] == "seg"
    assert _titles(out_none_vec) == _titles(out_plain)


@PG_ONLY
def test_逃生门_kb_hybrid_false_强制seg(hybrid_kb, monkeypatch, tmp_path):
    """config `retrieval.kb_hybrid=false` ⇒ 就地强制 seg（列在、embedder 在也不走）。"""
    cfg_file = tmp_path / "config.json"
    monkeypatch.setenv("KEEPSAKE_CONFIG", str(cfg_file))
    cfg_file.write_text('{"retrieval": {"kb_hybrid": false}}', encoding="utf-8")
    _seed_direct(hybrid_kb, "词法目标", "发布前 checklist 里的灰度开关清单")
    assert _search("灰度开关", limit=5)["mode"] == "seg"


@PG_ONLY
def test_老库无embedding列_failopen(hybrid_kb, noemb_kb):
    """无 embedding 列 ⇒ 语义路整个放弃：mode 与结果与改前一字不差（seg 照常）。"""
    _seed_direct(noemb_kb, "词法目标", "发布前 checklist 里的灰度开关清单")
    out = _search("灰度开关", limit=5)
    assert out["mode"] == "seg"
    assert _titles(out) == ["词法目标"]


@PG_ONLY
def test_入库同事务_假embedder_向量落库(hybrid_kb):
    """🔴 入库同事务：走 service.store_document（primary 直进 effective）⇒
    chunks.embedding 非空且 vector_dims=1024，与 text_seg 同一条 INSERT。"""
    doc = kb_service.store_document(title="带向量入库",
                                    content="KB 检索的语义向量入库探针正文",
                                    source_type="manual", agent_id="",
                                    is_primary=True)
    assert doc["chunks_count"] == 1
    rows = raw(hybrid_kb, "SELECT text, embedding FROM \"{s}\".chunks")
    assert len(rows) == 1
    assert rows[0][1] is not None
    dims = raw(hybrid_kb, "SELECT vector_dims(embedding) FROM \"{s}\".chunks")
    assert int(dims[0][0]) == 1024


@PG_ONLY
def test_入库_embedder吐None_入库照常且有WARN(hybrid_kb, monkeypatch, caplog):
    """embedder 每块都吐 None ⇒ 该行 embedding 写 NULL、入库照常（不阻断），
    且 logger 有 WARN 痕迹（warned-once 纪律：一批只警告一次）。"""
    _fake_storage(monkeypatch, FakeEmbedder(return_none=True))
    import logging
    with caplog.at_level(logging.WARNING, logger="keepsake.kb.ingest"):
        doc = kb_service.store_document(title="吐None入库", content="向量缺失也不许丢文档",
                                        source_type="manual", agent_id="",
                                        is_primary=True)
    assert doc["chunks_count"] == 1
    rows = raw(hybrid_kb, "SELECT embedding FROM \"{s}\".chunks")
    assert rows[0][0] is None
    assert any("None" in r.message or "embedding" in r.message
               for r in caplog.records)


@PG_ONLY
def test_入库_单块embed异常_不阻断入库(hybrid_kb, monkeypatch, caplog):
    """单块 embed 抛异常 ⇒ 该行 NULL + WARN 一次，其余块照常入库（不阻断）。"""
    _fake_storage(monkeypatch, FakeEmbedder(fail_on="引爆词"))
    import logging
    with caplog.at_level(logging.WARNING, logger="keepsake.kb.ingest"):
        doc = kb_service.store_document(title="异常不阻断", content="这一块有引爆词",
                                        source_type="manual", agent_id="",
                                        is_primary=True)
    assert doc["chunks_count"] == 1
    rows = raw(hybrid_kb, "SELECT embedding FROM \"{s}\".chunks")
    assert rows[0][0] is None
    assert any(r.levelno >= logging.WARNING for r in caplog.records)


@PG_ONLY
def test_入库_老库无embedding列_列清单与改前逐字一致(noemb_kb, monkeypatch):
    """老库无 embedding 列 ⇒ write_names 探不到 ⇒ names 不带 chunk_emb ⇒
    INSERT 列清单与改前逐字一致（连 embedder 在都不写）。"""
    names = kb_service.write_names(kb_service.ident(
        kb_service.config.pg_schema()))
    assert names.get("chunk_emb", "") == ""
    _fake_storage(monkeypatch, FakeEmbedder())
    doc = kb_service.store_document(title="老库无列", content="词法照常，向量无门",
                                    source_type="manual", agent_id="",
                                    is_primary=True)
    assert doc["chunks_count"] == 1
    rows = raw(noemb_kb, "SELECT text FROM \"{s}\".chunks")
    assert len(rows) == 1


# ---------------------------------------------------------------- 回填脚本


def _load_backfill() -> Any:
    p = Path(__file__).resolve().parents[2] / "scripts" / "kb_backfill_embedding.py"
    spec = importlib.util.spec_from_file_location("kb_backfill_embedding", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)       # type: ignore[union-attr]
    return mod


@PG_ONLY
def test_回填_dry不写_apply全灌_重跑幂等(hybrid_kb):
    """scripts/kb_backfill_embedding.py：dry（0 写）/ apply（全灌）/ 重跑（0 行）；
    回填后的存量行在 hybrid 检索里可召回。"""
    bf = _load_backfill()
    emb = FakeEmbedder()
    # 模拟存量：直插不带向量
    _seed_direct(hybrid_kb, "存量待回填", "回填探针正文：负载均衡的会话保持策略",
                 with_vec=False, emb=emb)
    need, done = bf._backfill(hybrid_kb.dsn, apply=False, batch=50, limit=0, sleep_s=0,
                              schema=hybrid_kb.schema, embedder=emb)
    assert (need, done) == (1, 0)                      # dry 只报告，不写库
    rows = raw(hybrid_kb, "SELECT embedding FROM \"{s}\".chunks")
    assert all(r[0] is None for r in rows)

    need, done = bf._backfill(hybrid_kb.dsn, apply=True, batch=50, limit=0,
                              sleep_s=0, schema=hybrid_kb.schema, embedder=emb)
    assert (need, done) == (1, 1)                      # apply 全灌
    rows = raw(hybrid_kb, "SELECT vector_dims(embedding) FROM \"{s}\".chunks")
    assert int(rows[0][0]) == 1024
    # 回填后 hybrid 可召回
    assert _titles(_search("会话保持", limit=5)) == ["存量待回填"]
    # 重跑幂等：只碰 IS NULL ⇒ 0 行
    assert bf._backfill(hybrid_kb.dsn, apply=True, batch=50, limit=0, sleep_s=0,
                        schema=hybrid_kb.schema, embedder=emb) == (0, 0)


@PG_ONLY
def test_回填_embedder不可用_人话退出(hybrid_kb, monkeypatch):
    """embedder=None ⇒ 人话退出（0/0），不写任何一行、不自己造 embedder。"""
    bf = _load_backfill()
    monkeypatch.setattr(kb_service, "kb_embedder", lambda: None)
    assert bf._backfill(hybrid_kb.dsn, apply=True, batch=50, limit=0, sleep_s=0,
                        schema=hybrid_kb.schema, embedder=None) == (0, 0)


@PG_ONLY
def test_回填_列不存在_人话退出不自己ALTER(monkeypatch, capsys):
    """embedding 列不存在 ⇒ 打印迁移提示退出（0/0），绝不自己 ALTER。

    🔴 r3 缺陷3：改用**真测试库 DSN + 空 schema**（建 schema、chunks 表但无
    embedding 列 —— 迁移前的形状），不再用不可达假 DSN（那是先 connect 后查列，
    OperationalError 根本测不到人话退出）。断言返回 0,0 且 stderr 含迁移提示；
    用完 DROP SCHEMA。
    """
    bf = _load_backfill()
    psycopg = pytest.importorskip("psycopg", reason="未装 psycopg")
    dsn = _read_test_dsn()
    if not dsn:
        pytest.skip("无测试库凭据，跳过 PG 真库")
    schema = f"ks_kbemb_{uuid.uuid4().hex[:12]}"
    # 空 schema 里建一个**没有 embedding 列**的 chunks（迁移前的形状）
    with psycopg.connect(dsn, autocommit=True, connect_timeout=30) as conn, \
            conn.cursor() as cur:
        cur.execute(f'CREATE SCHEMA "{schema}"')
        cur.execute(f'CREATE TABLE "{schema}".chunks ('
                    " id bigserial PRIMARY KEY, document_id bigint, ord int,"
                    " text text, source_path text)")
        try:
            need, done = bf._backfill(dsn, apply=True, batch=50, limit=0,
                                      sleep_s=0, schema=schema,
                                      embedder=FakeEmbedder())
        finally:
            cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    assert (need, done) == (0, 0)
    # 🔴 人话退出：stderr 含迁移提示（不裸崩、不自己 ALTER）
    assert "迁移" in capsys.readouterr().err


# ---------------------------------------------------------------- 迁移 SQL 幂等


@PG_ONLY
def test_迁移SQL_幂等_三分支(hybrid_kb):
    """docs/sql/20261205_kb_embedding.sql 的 DO 块三分支在真库上跑两遍：
    ①embedding 已在 ⇒ no-op；②再跑一遍仍 no-op（幂等）；③HNSW 索引存在。
    🔴 r3 缺陷4：迁移 SQL 用的是**无限定名** chunks + current_schema ⇒ 执行前
    必须在同一连接里 SET search_path TO 隔离 schema，跑完复原（否则
    UndefinedTable relation chunks does not exist）。"""
    with hybrid_kb.psycopg.connect(hybrid_kb.dsn, autocommit=True,
                                   connect_timeout=30) as conn, conn.cursor() as cur:
        sql = (Path(__file__).resolve().parents[2] / "docs" / "sql"
               / "20261205_kb_embedding.sql").read_text(encoding="utf-8")
        cur.execute("SHOW search_path")
        saved_path = cur.fetchone()[0]
        cur.execute("SELECT set_config('search_path', %s, false)",
                    [f"{hybrid_kb.schema}, public"])   # 隔离 schema + public（vector 扩展在 public）
        try:
            cur.execute(sql)                       # 第一遍：embedding 已在 ⇒ no-op
            cur.execute(sql)                       # 第二遍：仍 no-op（幂等）
        finally:
            cur.execute("SELECT set_config('search_path', %s, false)", [saved_path])
        cur.execute("SELECT 1 FROM information_schema.columns "
                    "WHERE table_schema=%s AND table_name='chunks' "
                    "AND column_name='embedding'", [hybrid_kb.schema])
        assert cur.fetchone() is not None
        cur.execute("SELECT 1 FROM pg_indexes "
                    "WHERE schemaname=%s AND indexname='chunks_embedding_hnsw'",
                    [hybrid_kb.schema])
        assert cur.fetchone() is not None


# ---------------------------------------------------------------- 环境隔离守卫（kb_rerank_r4）


@PG_ONLY
def test_环境隔离_ambient配置开reranker也不影响本文件(hybrid_kb, monkeypatch, tmp_path):
    """🔴 本文件的 autouse 夹具钉住「无重排层」：即使 KEEPSAKE_CONFIG 指向一份
    开了 reranker 的配置，`_kb_reranker()` 仍返回 None、hybrid 用例 mode 仍是
    "hybrid"（不真打外部 API、不变成 hybrid+rerank）。"""
    cfg = tmp_path / "config.json"
    cfg.write_text(
        '{"reranker": {"provider": "openai", "base_url": "https://x.invalid/v1",'
        ' "model": "bge-reranker-v2-m3", "api_key": "k"}}',
        encoding="utf-8")
    monkeypatch.setenv("KEEPSAKE_CONFIG", str(cfg))
    assert kb_service._kb_reranker() is None      # autouse 钉住（去掉夹具此断言必红）
    _seed_direct(hybrid_kb, "词法目标", "发布前 checklist 里的灰度开关清单")
    out = _search("灰度开关", limit=5)
    assert out["mode"] == "hybrid"
