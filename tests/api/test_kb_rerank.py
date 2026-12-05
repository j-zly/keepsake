"""KB 检索重排层的持久化回归（2026-12 kb_rerank）。

**这一单接的是重排层**：hybrid（seg+KNN RRF 融合）之后接 rerank
（config `reranker` 节 → core.reranker，OpenAI 兼容 /rerank 协议）。钉死的是
接上之后不许再掉下来：

  1. **重排生效**：假 reranker 回乱序 score ⇒ 结果按 relevance_score 降序、
     `mode` 带 `+rerank`、`score` 字段值来自 reranker（不再时 RRF 分）；
  2. **fail-open 四态**：reranker=None / rerank 返 None / 抛异常 / 超时 ⇒
     结果序与不带本单时逐字一致、`mode` 不变、有 WARN（warned-once）；
  3. **送排上限**：候选 31 条 ⇒ 只送前 30（假 reranker 收 docs 长度断言）；
  4. **不可见块不进输入**：pending 文档块 ⇒ 假 reranker 的 docs 里无该文本；
  5. **回归**：`mode="seg"` 三态路（无向量列）不带重排 —— reranker 缺席时
     旧三态行为一字不变；
  6. **红相锚两例**：①重排方向写反（升序）⇒ 排序用例必红；②摘掉 None 守卫
     ⇒ fail-open 用例必红。

**测试全用假 reranker（monkeypatch `kb_service._kb_reranker` 测试接缝），
不真调外部 API**；候选集用**假连接**（hermetic，不连任何库）；跑前断言
host 非生产（`PROD_HOSTS`，守住禁连生产 180/88 的原意 —— 与
test_kb_embedding_hybrid 同款纪律）。
"""

from __future__ import annotations

import inspect
import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence

import pytest

from keepsake.core import reranker as rr_mod
from keepsake.kb import service as kb_service

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_kb_embedding_hybrid import PROD_HOSTS  # noqa: E402

from test_kb_crud import ALLOWED_HOST  # noqa: E402

# ---------------------------------------------------------------- 假 reranker


class FakeReranker:
    """确定性假 reranker（零网络）。

    * `scores`：docs 下标 → relevance_score（缺省 = 倒序给分，让重排方向可辨）；
    * `behavior`：None（正常）/ "none"（rerank 返 None）/ "raise"（抛异常）/
      "timeout"（抛超时型异常）；
    * 收到的 (query, docs, top_n) 记进调用方给的 `calls` 列表供断言。
    """

    def __init__(self, *, scores: Optional[Dict[int, float]] = None,
                 behavior: str = "", reverse: bool = False,
                 calls: Optional[List[Dict[str, Any]]] = None) -> None:
        self._scores = scores or {}
        self._behavior = behavior
        self._reverse = reverse
        self._calls = calls if calls is not None else []

    @property
    def calls(self) -> List[Dict[str, Any]]:
        return self._calls

    @property
    def _registered(self) -> bool:
        return True

    def rerank(self, query: str, docs: Sequence[str],
               top_n: Optional[int] = None) -> Optional[list[tuple[int, float]]]:
        self._calls.append({"query": query, "docs": list(docs), "top_n": top_n})
        if self._behavior == "none":
            return None
        if self._behavior == "raise":
            raise RuntimeError("假 reranker 注入的异常")
        if self._behavior == "timeout":
            raise TimeoutError("假 reranker 注入的超时")
        n = len(docs)
        # 缺省：给分与位置反相关（docs 越靠前分越低）⇒ 重排后顺序必须翻转，
        # 「方向写反」的假实现给不出这个翻转（红相锚①依赖这一点）。
        pairs = [(i, float(self._scores.get(i, n - 1 - i))) for i in range(n)]
        if self._reverse:
            pairs = sorted(pairs, key=lambda p: p[1])          # 升序 = 方向反
        else:
            pairs = sorted(pairs, key=lambda p: -p[1])         # 降序 = 正确方向
        return pairs[:top_n] if top_n is not None else pairs


# ---------------------------------------------------------------- 夹具
# 🔴 跑前断言 host 非生产（禁连生产 180/88 的原意）—— 本文件全程不连库，
#    断言守的是「这套夹具永远不会被改成连生产」的护栏。


def test_夹具护栏_host非生产():
    assert ALLOWED_HOST not in PROD_HOSTS, f"禁连生产 {ALLOWED_HOST}"


def _mk_items(n: int) -> List[Dict[str, Any]]:
    """RRF 融合形状的候选条目（chunk_id 递增 ⇒ RRF 序已知确定）。"""
    return [{"chunk_id": f"c{i:02d}", "doc_id": f"d{i}", "title": f"文档{i}",
             "snippet": f"片段{i}", "content_type": "", "tags": [],
             "score": 0.01 * (n - i)} for i in range(n)]


@pytest.fixture()
def no_rr(monkeypatch) -> None:
    """reranker 缺席（缺节口径）⇒ _apply_rerank 原样透传。"""
    monkeypatch.setattr(kb_service, "_kb_reranker", lambda: None, raising=True)


# ---------------------------------------------------------------- ① 重排生效


def test_重排生效_按score降序_mode带rerank_score来自reranker(monkeypatch):
    """假 reranker 回乱序 score ⇒ 结果按 relevance_score 降序、mode=hybrid+rerank、
    score 字段值 = reranker 给的分（6 位）。🔴 红相锚①：方向写反（升序）⇒
    本用例必红（见 test_红相锚1_方向写反_排序用例必红）。"""
    items = _mk_items(5)                       # RRF 序 c00..c04
    rr = FakeReranker(scores={0: 0.11, 1: 0.95, 2: 0.33, 3: 0.77, 4: 0.5})
    monkeypatch.setattr(kb_service, "_kb_reranker", lambda: rr, raising=True)
    out = kb_service._apply_rerank("测试查询", items, mode="hybrid")
    assert out["mode"] == "hybrid+rerank"
    # score 降序：c01(0.95) > c03(0.77) > c04(0.5) > c02(0.33) > c00(0.11)
    assert [it["chunk_id"] for it in out["items"]] == ["c01", "c03", "c04", "c02", "c00"]
    assert [it["score"] for it in out["items"]] == [0.95, 0.77, 0.5, 0.33, 0.11]
    # 送排输入 = snippet 截断文本（doc 文本 = snippet）
    call = rr.calls[0]
    assert call["query"] == "测试查询"
    assert call["docs"] == [f"片段{i}" for i in range(5)]
    assert call["top_n"] == 5


def test_重排送排上限_候选31条只送前30(monkeypatch):
    """候选 31 条 ⇒ 假 reranker 收到的 docs 恰 30 条（且是前 30），返回 31 条。"""
    items = _mk_items(31)
    rr = FakeReranker()
    monkeypatch.setattr(kb_service, "_kb_reranker", lambda: rr, raising=True)
    out = kb_service._apply_rerank("上限", items, mode="hybrid")
    call = rr.calls[0]
    assert len(call["docs"]) == 30                       # 送排上限
    assert call["docs"][0] == "片段0" and call["docs"][-1] == "片段29"
    assert out["mode"] == "hybrid+rerank"
    # 条目不丢：31 条全在回参里（送排的 30 条按分重排，第 31 条垫底）
    assert len(out["items"]) == 31


def test_旧三态seg路_不带重排_行为一字不变(monkeypatch):
    """`mode="seg"`（旧三态）路径**不接重排** —— reranker 在也不碰 seg 路序。
    search_documents 源码锚：重排只挂在 hybrid 融合分支上。"""
    assert kb_service._apply_rerank("q", _mk_items(3), mode="seg") is not None
    # 源码锚：search_documents 里 _apply_rerank 只出现在 knn_rows 分支
    src = inspect.getsource(kb_service.search_documents)
    assert src.count("_apply_rerank") == 1
    assert src.index("_apply_rerank") > src.index("if knn_rows:")


# ---------------------------------------------------------------- ② fail-open


@pytest.mark.parametrize("behavior", ["none", "raise", "timeout"])
def test_failopen_rerank异常路径_原序mode不变(monkeypatch, caplog, behavior):
    """rerank 返 None / 抛异常 / 超时 ⇒ 结果序与 reranker 缺席时逐字一致、
    mode 不变；异常路径有 WARN（None 是正常降级，不刷 WARN）。"""
    items = _mk_items(4)
    rr = FakeReranker(behavior=behavior)
    monkeypatch.setattr(kb_service, "_kb_reranker", lambda: rr, raising=True)
    with caplog.at_level(logging.WARNING, logger="keepsake.reranker"):
        out = kb_service._apply_rerank("失败探针", items, mode="hybrid")
    assert out["mode"] == "hybrid"                        # mode 不变
    assert out["items"] == items                          # 原序逐字一致
    if behavior in ("raise", "timeout"):
        assert any(r.levelno >= logging.WARNING for r in caplog.records)
    else:
        assert not any(r.levelno >= logging.WARNING for r in caplog.records)


def test_failopen_reranker缺席_原序mode不变_无warn(monkeypatch, caplog):
    """reranker=None（缺节/构造失败口径）⇒ 原序、mode 不变、无 WARN
    （缺席是常态不是故障 —— 与 embedder 红线同口径）。"""
    monkeypatch.setattr(kb_service, "_kb_reranker", lambda: None, raising=True)
    items = _mk_items(4)
    with caplog.at_level(logging.WARNING, logger="keepsake.reranker"):
        out = kb_service._apply_rerank("缺席探针", items, mode="hybrid")
    assert out == {"mode": "hybrid", "items": items}
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


def test_红相锚1_方向写反_排序用例必红(monkeypatch):
    """🔴 红相锚①（r3 随 F1 契约收紧）：`_apply_rerank` 的排序判据落在
    **服务层**（relevance_score 降序，/rerank 协议不约定回包有序）⇒
    reranker 把同一组分数按升序回包（reverse=True）也**绝不能**改变输出序
    —— 输出只由分数决定。🔴 突变检测：服务层摘掉 `pairs = sorted(...)`
    （退回 r1「信任上游序」的缺陷）⇒ bad 与 ok 的序分道扬镳，本锚必红；
    服务层排序方向写反（升序）⇒ T1 的严格降序判据必红。"""
    items = _mk_items(5)
    scores = {0: 0.11, 1: 0.95, 2: 0.33, 3: 0.77, 4: 0.5}
    good = FakeReranker(scores=scores)                    # 回包降序
    bad = FakeReranker(scores=scores, reverse=True)       # 回包升序（方向反）
    monkeypatch.setattr(kb_service, "_kb_reranker", lambda: good, raising=True)
    ok_ids = [it["chunk_id"] for it in
              kb_service._apply_rerank("方向", items, mode="hybrid")["items"]]
    monkeypatch.setattr(kb_service, "_kb_reranker", lambda: bad, raising=True)
    bad_ids = [it["chunk_id"] for it in
               kb_service._apply_rerank("方向", items, mode="hybrid")["items"]]
    # 正确方向 = 重排生效主用例钉的那条序（分最高 c01 打头）
    assert ok_ids == ["c01", "c03", "c04", "c02", "c00"]
    # 🔴 服务层契约：输出与回包顺序无关（同分数 ⇒ 同序）—— 摘掉服务层
    # sorted 就是在这里分叉（r1 缺陷 F1 的突变锚）。
    assert bad_ids == ok_ids
    assert bad_ids[0] == "c01"                            # 「首条=分最高者」恒成立


def test_红相锚2_摘掉None守卫_failopen用例必红(monkeypatch):
    """🔴 红相锚②（r3 随 B-4 收紧）：摘掉 `_apply_rerank` 的 `if rr is None`
    守卫 ⇒ fail-open 用例必红（None.rerank 炸成 AttributeError 而不是原序
    透传）。r3 起 fail-open 分支的透传统一走 `_cap`（回参截断契约），字面
    锚随实现演进。"""
    src = inspect.getsource(kb_service._apply_rerank)
    assert "if rr is None:" in src, "None 守卫被摘 ⇒ fail-open 用例必红"
    assert "_cap(items)" in src, \
        "reranker 缺席的原序透传分支被摘 ⇒ fail-open 用例必红"
    # 行为级：reranker=None 时若真摘了守卫，下面这行会 AttributeError
    monkeypatch.setattr(kb_service, "_kb_reranker", lambda: None, raising=True)
    out = kb_service._apply_rerank("锚", _mk_items(2), mode="hybrid")
    assert out["mode"] == "hybrid" and len(out["items"]) == 2


# ---------------------------------------------------------------- ③ 输入纯净


def test_不可见块不进rerank输入(monkeypatch):
    """不可见块不进 rerank 输入 —— search_documents 的送排输入只来自守卫束
    （status/可见性谓词）过滤后的融合候选：重排只吃 fused、不吃原始行；
    pending 块在 SQL 守卫束就被挡掉，到不了送排这一步。"""
    src = inspect.getsource(kb_service.search_documents)
    # 重排只吃融合产物 fused（两路守卫谓词已生效），不吃原始行
    assert "return _apply_rerank(q, fused" in src
    # 守卫谓词两路同带的既有锚（test_kb_embedding_hybrid 已钉，这里复述防摘）
    assert 'where = f"{q_where} AND {g_where}"' in src
    assert 'g_clause = f" WHERE {g_where}"' in src


# ---------------------------------------------------------------- ④ 取用口与构造


def test_kb_reranker_缺config_返回None(monkeypatch, tmp_path):
    """config 缺 `reranker` 节 / 读不到 ⇒ `_kb_reranker()` 返回 None
    （检索照常，= 改前行为）。"""
    cfg_file = tmp_path / "config.json"
    monkeypatch.setenv("KEEPSAKE_CONFIG", str(cfg_file))
    cfg_file.write_text("{}", encoding="utf-8")
    assert kb_service._kb_reranker() is None
    cfg_file.write_text('{"reranker": "junk"}', encoding="utf-8")
    assert kb_service._kb_reranker() is None
    cfg_file.write_text('{"reranker": {"base_url": "x"}}', encoding="utf-8")
    assert kb_service._kb_reranker() is None              # model 缺失


def test_kb_reranker_配置齐全_构造可用(monkeypatch, tmp_path):
    """`reranker` 节齐全（模型已登记）⇒ 构造出可用实例；api_key_file 复用
    embedder 同款解析。"""
    key_file = tmp_path / "key.pass"
    key_file.write_text("fake-key-for-test", encoding="utf-8")
    cfg_file = tmp_path / "config.json"
    monkeypatch.setenv("KEEPSAKE_CONFIG", str(cfg_file))
    cfg_file.write_text(
        '{"reranker": {"provider": "openai", "base_url": "https://rerank.invalid/v1",'
        '"api_key_file": "' + str(key_file) + '", "model": "bge-reranker-v2-m3"}}',
        encoding="utf-8")
    rr = kb_service._kb_reranker()
    assert rr is not None and rr._registered is True


def test_reranker_模型未登记_实例在_恒None(monkeypatch, caplog):
    """模型未登记 ⇒ 实例构造成功但 `_registered=False`、rerank 恒 None
    （与 embedder「未知维度 → 实例在但恒 None」同一形状）+ 构造期 WARN。"""
    with caplog.at_level(logging.WARNING, logger="keepsake.reranker"):
        rr = rr_mod.reranker_from_config(
            {"reranker": {"model": "未登记模型", "base_url": "https://x.invalid/v1",
                          "api_key": "k"}})
    assert rr is not None and rr._registered is False
    assert rr.rerank("q", ["a"]) is None
    assert any(r.levelno >= logging.WARNING for r in caplog.records)


def test_reranker_空key_warn一次(monkeypatch, caplog):
    """无 API key ⇒ rerank 返 None 且只 WARN 一次（第二次不再刷）。"""
    rr = rr_mod.OpenAIReranker(api_key="", base_url="https://x.invalid/v1",
                               model="bge-reranker-v2-m3")
    with caplog.at_level(logging.WARNING, logger="keepsake.reranker"):
        assert rr.rerank("q", ["a", "b"]) is None
        assert rr.rerank("q", ["a", "b"]) is None
    warns = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warns) == 1


def test_reranker_空query或空docs_恒None无请求():
    """空 query / 空 docs ⇒ 直接 None（不发请求）。"""
    rr = rr_mod.OpenAIReranker(api_key="k", base_url="https://x.invalid/v1",
                               model="bge-reranker-v2-m3")
    assert rr.rerank("", ["a"]) is None
    assert rr.rerank("q", []) is None


def test_reranker_服务端回包越界下标_None(monkeypatch):
    """服务端回包引用不存在的下标 ⇒ None（不静默透传成错排）。"""
    rr = rr_mod.OpenAIReranker(api_key="k", base_url="https://x.invalid/v1",
                               model="bge-reranker-v2-m3")

    class _Resp:
        content = b'{"results": [{"index": 5, "relevance_score": 0.9}]}'

        def raise_for_status(self) -> None:
            return None

    class _Client:
        def post(self, url, content=None, headers=None):  # noqa: ARG002
            return _Resp()

    monkeypatch.setattr(rr_mod, "get_client", lambda base_url, timeout: _Client())
    assert rr.rerank("q", ["a", "b"]) is None


def test_reranker_max_docs常量_单源():
    """送排上限常量单源：kb/service 引的就是 core.reranker.MAX_RERANK_DOCS。"""
    assert rr_mod.MAX_RERANK_DOCS == 30
    assert kb_service.MAX_RERANK_DOCS is rr_mod.MAX_RERANK_DOCS


# ---------------------------------------------------------------- ⑤ timeout 常量


def test_rerank_timeout_8s():
    """超时 8s（任务口径）—— `RERANK_TIMEOUT_S` 是请求超时的唯一来源。"""
    assert rr_mod.RERANK_TIMEOUT_S == 8.0
    src = inspect.getsource(rr_mod.OpenAIReranker.rerank)
    assert "RERANK_TIMEOUT_S" in src


# ================================================== kb_rerank_r3 追加（只 append）
# 🔴 T1 钉 F1（服务层排序判据）、T2/T3 钉 F2（送排候选池 = max(limit,30)，
# 回参仍 = limit）。三例全走**真实链路口径**：不复用内部已 sorted 的
# FakeReranker（那正是 r1 漏判根因），T2/T3 走假连接全链路（_FakeCursor/
# _FakeConn/FakeEmbedder 直接复用 test_kb_embedding_hybrid.py 的同款实现，
# sys.path 已在文件头注入）。


class UnsortedReranker:
    """回包 = 下标升序原样吐出、分数故意乱序 —— **内部绝不 sorted**。

    与 FakeReranker 的差别：FakeReranker 自己把回包排好序，恰好盖住了
    `_apply_rerank` 缺排序的缺陷（r1 漏判根因）；本替身严格模拟「/rerank
    协议只约定 results[{index, relevance_score}]、不约定回包有序」的最坏
    合法实现，排序责任必须落在服务层。
    """

    def __init__(self, scores: Dict[int, float],
                 calls: Optional[List[Dict[str, Any]]] = None) -> None:
        self._scores = scores
        self._calls = calls if calls is not None else []

    @property
    def calls(self) -> List[Dict[str, Any]]:
        return self._calls

    @property
    def _registered(self) -> bool:
        return True

    def rerank(self, query: str, docs: Sequence[str],
               top_n: Optional[int] = None) -> list[tuple[int, float]]:
        self._calls.append({"query": query, "docs": list(docs), "top_n": top_n})
        pairs = [(i, float(self._scores.get(i, 0.5))) for i in range(len(docs))]
        return pairs[:top_n] if top_n is not None else pairs


def test_T1_回包乱序_服务层必须按score降序_平手按下标升序(monkeypatch):
    """🔴 T1（F1 红相锚）：UnsortedReranker 回包下标升序、分数故意乱序
    （0.9,0.1,0.5,0.3,0.7，绝不 sorted）⇒ 输出 score 序列必须严格降序；
    平手时按原下标升序（与 rrf_fuse 平手按 chunk_id 升序同一纪律）。"""
    items = _mk_items(5)
    rr = UnsortedReranker({0: 0.9, 1: 0.1, 2: 0.5, 3: 0.3, 4: 0.7})
    # 替身自证：原样回包非降序（内部没偷偷排，排序责任只能落在服务层）
    raw = rr.rerank("q", [f"片段{i}" for i in range(5)])
    assert [s for _, s in raw] == [0.9, 0.1, 0.5, 0.3, 0.7]
    monkeypatch.setattr(kb_service, "_kb_reranker", lambda: rr, raising=True)
    out = kb_service._apply_rerank("乱序回包", items, mode="hybrid")
    assert out["mode"] == "hybrid+rerank"
    seq = [it["score"] for it in out["items"]]
    assert seq == sorted(seq, reverse=True) and len(set(seq)) == len(seq)
    assert seq == [0.9, 0.7, 0.5, 0.3, 0.1]
    assert [it["chunk_id"] for it in out["items"]] == ["c00", "c04", "c02", "c03", "c01"]
    # 平手：c00/c02 同分 ⇒ 原下标升序（c00 在 c02 前，不靠 sort 稳定性）
    rr2 = UnsortedReranker({0: 0.5, 1: 0.9, 2: 0.5})
    monkeypatch.setattr(kb_service, "_kb_reranker", lambda: rr2, raising=True)
    out2 = kb_service._apply_rerank("平手", _mk_items(3), mode="hybrid")
    assert [it["chunk_id"] for it in out2["items"]] == ["c01", "c00", "c02"]


def _rerank_chain_rows():
    """40 条 seg + 40 条**互不重叠**的 knn 假行（SELECT 投影同形，够 _row_out）。"""
    seg_rows = [{"chunk_id": f"s{i:02d}", "doc_id": f"d{i}", "title": f"S{i}",
                 "snippet": f"seg片段{i}", "content_type": "", "tags": [],
                 "score": 0.5 - i * 0.001} for i in range(40)]
    knn_rows = [{"chunk_id": f"k{i:02d}", "doc_id": f"d{i}", "title": f"K{i}",
                 "snippet": f"knn片段{i}", "content_type": "", "tags": [],
                 "distance": 0.1 + i * 0.001} for i in range(40)]
    return seg_rows, knn_rows


def _run_chain(monkeypatch, *, limit: int):
    """真实链路：假连接（探列 + seg + KNN 两路）+ 假 embedder + 假 reranker
    ⇒ `search_documents` 全链跑通，返回 (out, reranker 的 calls)。"""
    from test_kb_embedding_hybrid import _FakeConn, _FakeCursor, FakeEmbedder
    cols_map = {
        "documents": {"id", "source_type", "source_key", "title", "meta",
                      "content_hash", "status", "agent_id", "updated_at"},
        "chunks": {"id", "document_id", "ord", "text", "source_path",
                   "content_tsv", "text_seg", "tsv_seg", "embedding"},
    }
    seg_rows, knn_rows = _rerank_chain_rows()
    captured: List[Any] = []
    fake_cursor = _FakeCursor(cols_map, seg_rows, knn_rows, captured)
    monkeypatch.setattr(kb_service, "_connect",
                        lambda: _FakeConn(fake_cursor), raising=True)
    monkeypatch.setattr(kb_service, "connect",
                        lambda: _FakeConn(fake_cursor), raising=True)
    monkeypatch.setattr(kb_service, "kb_embedder", lambda: FakeEmbedder(),
                        raising=True)
    rr = UnsortedReranker({})
    monkeypatch.setattr(kb_service, "_kb_reranker", lambda: rr, raising=True)
    out = kb_service.search_documents(query="审计日志的保留", limit=limit,
                                      agent_scope=["botB"])
    return out, rr.calls


def test_T2_生产链路_送排30_回参limit(monkeypatch):
    """🔴 T2（F2 生产链路口径）：假连接 40 seg + 40 knn、limit=10 ⇒
    ①假 reranker 收到 len(docs)==30 且 top_n==30（池 = max(10,30)，融合
    不再被 limit 先截断）；②mode=hybrid+rerank；③回参恰 10 条（= limit，
    池扩容只影响送排、不动回参契约）。"""
    out, calls = _run_chain(monkeypatch, limit=10)
    assert len(calls) == 1
    assert len(calls[0]["docs"]) == 30                    # 送排 = min(池, 30)
    assert calls[0]["top_n"] == 30
    assert out["mode"] == "hybrid+rerank"
    assert len(out["items"]) == 10                        # 回参 = limit


def test_T3_边界_limit5与limit50(monkeypatch):
    """🔴 T3（边界回归）：limit=5 ⇒ 送排 30、回参 5；limit=50 ⇒ 送排 30
    （MAX_RERANK_DOCS 封顶）、回参 50（80 条唯一候选够 50 条回参）。"""
    out5, calls5 = _run_chain(monkeypatch, limit=5)
    assert len(calls5[0]["docs"]) == 30 and calls5[0]["top_n"] == 30
    assert out5["mode"] == "hybrid+rerank" and len(out5["items"]) == 5
    out50, calls50 = _run_chain(monkeypatch, limit=50)
    assert len(calls50[0]["docs"]) == 30 and calls50[0]["top_n"] == 30
    assert out50["mode"] == "hybrid+rerank" and len(out50["items"]) == 50
