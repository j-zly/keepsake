"""质量闸接线端到端（distill_quality_gate_wire）—— G2 六例起步。

钉死六件事：

  1. suspect 打标落库：pipeline / buses.distill 写面 junk 命中 ⇒ **照常写入**
     且 tags 带 `tier:quality-suspect`（不丢不删）；
  2. 检索默认排除：suspect 件对 search / search_bm25 隐身（真 SQLite 后端）；
  3. include_suspect=True 显式可见（两道闸同时放行才真的可见）；
  4. 高相似 ADD 转调和裁决（fake embedder + 真 PG 形状桩）：不新增条目；
  5. config 缺省值：没配 `quality_gate` 节 ⇒ 三键全按缺省跑（地板/闸开、0.92）；
  6. dry_run 只列不动：班车 dedup 预演 ⇒ 列簇零写（行未删、标签未动）。

fixture：真 SQLite（suspect 闸走的是真 SQL 谓词）；sim 闸用假存储（只答
`_text_to_vector` / `search_knn` —— 钉协议分支，不掺检索排序）。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import pytest

from keepsake.core.junk_filter import (
    QUALITY_GATE_DEFAULTS,
    invalidate_quality_gate_cache,
    junk_verdict,
    load_quality_gate,
    resolve_quality_gate,
)
from keepsake.core.pipeline import Fact, Pipeline
from keepsake.core.shared import (
    QUALITY_SUSPECT_TAG,
    apply_v2_filters,
    has_quality_suspect_tag,
)
from keepsake.core.sqlite import SqliteStorage
from keepsake.core.tiering import run_tiering


# ---------------------------------------------------------------------------
# 配置隔离：KEEPSAKE_CONFIG 指到 tmp_path（缺省值用例就吃这份）
# ---------------------------------------------------------------------------

@pytest.fixture()
def cfg_path(tmp_path, monkeypatch) -> Any:
    p = tmp_path / "config.json"
    monkeypatch.setenv("KEEPSAKE_CONFIG", str(p))
    invalidate_quality_gate_cache()
    yield p
    invalidate_quality_gate_cache()


@pytest.fixture()
def storage(tmp_path):
    s = SqliteStorage(path=str(tmp_path / "qg.db"), embedder=None, embed_dim=8,
                      is_primary=True)
    assert s.ensure_index() is not False
    return s


# ---------------------------------------------------------------------------
# 1) suspect 打标落库（pipeline 写面）
# ---------------------------------------------------------------------------

class _StoreOnly:
    """只记 store 调用的最小存储面（pipeline 写面用例）。"""

    def __init__(self) -> None:
        self.stored: List[Dict[str, Any]] = []

    def store(self, text: str, tags: str = "", **kwargs: Any) -> bool:
        self.stored.append({"text": text, "tags": tags})
        return True

    def search_bm25(self, query: str, tag_filter: str = "",
                    **kwargs: Any) -> List[Dict[str, Any]]:
        return []


def test_pipeline_junk命中_照常入库打suspect标(cfg_path):
    st = _StoreOnly()
    p = Pipeline(storage=st, llm_fn=None)
    # 假 LLM 走不通（llm_fn=None ⇒ v1 兜底）⇒ 直接打 _store_fact 这一层
    p._store_fact(Fact(content="回测参数" * 60, kind="fact"))
    assert len(st.stored) == 1, "junk 命中也必须照常写入（不丢不删）"
    assert has_quality_suspect_tag(st.stored[0]["tags"])


def test_pipeline_干净条不打标(cfg_path):
    st = _StoreOnly()
    p = Pipeline(storage=st, llm_fn=None)
    p._store_fact(Fact(content="用户决定把回测框架的入场条件改成二十日均线", kind="decision"))
    assert len(st.stored) == 1
    assert not has_quality_suspect_tag(st.stored[0]["tags"])


def test_distill_bus_junk命中_照常入库打suspect标(cfg_path, monkeypatch):
    from keepsake.core import factory
    from keepsake.buses.distill import store_items

    captured: List[Dict[str, Any]] = []

    class _Cap:
        def store(self, text: str, tags: str = "", **kwargs: Any) -> bool:
            captured.append({"text": text, "tags": tags})
            return True

        def search_knn(self, *a: Any, **k: Any) -> List[Dict[str, Any]]:
            return []                     # 无近邻 ⇒ sim 闸放行

        def close(self) -> None:
            pass

    monkeypatch.setattr(factory, "load_config", lambda *a, **k: {})
    monkeypatch.setattr(factory, "storage_from_config", lambda *a, **k: _Cap())
    n = store_items([{"content": "accept fragment " * 12, "category": "lesson"}])
    assert n == 1
    assert has_quality_suspect_tag(captured[0]["tags"])


# ---------------------------------------------------------------------------
# 2) 检索默认排除（真 SQLite 后端，真 SQL 谓词）
# ---------------------------------------------------------------------------

def test_sqlite_suspect默认不可见_include可二放行(storage):
    junk_text = "回测参数" * 60            # junk_verdict 命中（char_stacking）
    clean_text = "用户决定把回测框架的入场条件改成二十日均线"
    assert storage.store(junk_text, tags="fact") is True
    assert storage.store(clean_text, tags="fact") is True
    # 写面同款打标：junk 件补 suspect 标
    from keepsake.core.shared import fragment_key_for
    storage.update_fragment_fields(fragment_key_for(junk_text),
                                   {"tags": f"fact,{QUALITY_SUSPECT_TAG}"})

    probe = "回测参数"
    # 默认：suspect 件隐身、干净件照常
    hits = storage.search_bm25(probe)
    assert hits and all(not has_quality_suspect_tag(h.get("tags")) for h in hits)
    assert not any(has_quality_suspect_tag(h.get("tags")) for h in hits)
    # 显式 include_suspect=True ⇒ 两道闸同时放行，suspect 件可见
    hits_open = storage.search_bm25(probe, include_suspect=True)
    assert any(has_quality_suspect_tag(h.get("tags")) for h in hits_open)
    # search() 统一入口同口径
    assert all(not has_quality_suspect_tag(h.get("tags"))
               for h in storage.search(probe))
    assert any(has_quality_suspect_tag(h.get("tags"))
               for h in storage.search(probe, include_suspect=True))


def test_apply_v2_filters_suspect闸_行级与钩子双路():
    """共用闸：行内 tags 与 `_fetch_tags` 兜底钩子两路都能剔 suspect 件。"""
    class _Thin:
        _v2_min_score = 0.0

        def _fetch_superseded_by(self, keys: List[str]) -> Dict[str, str]:
            return {}

        def _fetch_tags(self, keys: List[str]) -> Dict[str, str]:
            return {"k_thin_suspect": QUALITY_SUSPECT_TAG, "k_thin_live": "core"}

    frags = [{"_key": "k_thin_suspect", "content": "md5fake", "_sim": 0.9,
              "_combined_score": 0.9},
             {"_key": "k_thin_live", "content": "md5fake", "_sim": 0.9,
              "_combined_score": 0.9}]
    assert [f["_key"] for f in apply_v2_filters(_Thin(), frags)] == ["k_thin_live"]
    # 显式放行（include_suspect=True）⇒ 两行都留
    assert len(apply_v2_filters(_Thin(), frags, include_suspect=True)) == 2


# ---------------------------------------------------------------------------
# 4) 高相似 ADD 转调和裁决（fake embedder / 假 KNN 桩）
# ---------------------------------------------------------------------------

class _SimGateStore:
    """sim 闸协议桩：KNN 返回近邻（cosine 可控），store 只记调用。"""

    def __init__(self, sim: float, knn_key: str = "memory:frag:old") -> None:
        self.sim = sim
        self.knn_key = knn_key
        self.stored: List[Dict[str, Any]] = []
        self.supersede_calls: List[tuple] = []

    def store(self, text: str, tags: str = "", **kwargs: Any) -> bool:
        self.stored.append({"text": text, "tags": tags})
        return True

    def search_bm25(self, query: str, tag_filter: str = "",
                    **kwargs: Any) -> List[Dict[str, Any]]:
        return [{"_key": self.knn_key, "content": "旧条正文", "tags": ""}]

    def search_knn(self, query: str, tag_filter: str = "",
                   **kwargs: Any) -> List[Dict[str, Any]]:
        # KNN 重排后的 `_sim` = cosine（1 - 距离/2）
        return [{"_key": self.knn_key, "content": "旧条正文", "tags": "",
                 "_sim": self.sim, "_combined_score": self.sim}]

    def _text_to_vector(self, text: str) -> Optional[List[float]]:
        return [0.1, 0.2]             # 有向量面 ⇒ 闸生效

    def get_fragment(self, key: str) -> Optional[Dict[str, Any]]:
        return {"key": key, "content": "旧条正文", "tags": ""}

    def fragment_exists(self, key: str) -> bool:
        return True

    def set_supersedes(self, new_key: str, old_key: str) -> bool:
        return True

    def supersede_fragment(self, old_key: str, new_key: str, reason: str = "") -> bool:
        self.supersede_calls.append((old_key, new_key, reason))
        return True


def test_sim闸_高相似ADD转调和裁决(cfg_path):
    """cosine ≥ 阈值 ⇒ 不新增、改走 UPDATE 封边链（不新造第二套合并语义）。"""
    st = _SimGateStore(sim=0.97)
    calls = {"n": 0}

    def llm(messages: Any, model: Any) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            return '{"facts":[{"content":"用户常驻上海张江","kind":"fact"}]}'
        return '{"action":"ADD","target_key":"","subject":"用户","reason":""}'

    p = Pipeline(storage=st, llm_fn=llm)
    from keepsake.core.pipeline import Turn
    result = p._process_window([Turn("用户常驻上海张江", "", 0.0)], [])
    assert result.adds == 0, "高相似 ADD 不许落新条"
    assert result.noops == 1, "闸吞掉的 ADD 计入 noops"
    assert len(st.stored) == 1
    assert st.supersede_calls, "必须走既有调和裁决（UPDATE 封边链）"


def test_sim闸_低相似照常ADD(cfg_path):
    st = _SimGateStore(sim=0.30)
    calls = {"n": 0}

    def llm(messages: Any, model: Any) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            return '{"facts":[{"content":"用户常驻上海张江","kind":"fact"}]}'
        return '{"action":"ADD","target_key":"","subject":"用户","reason":""}'

    p = Pipeline(storage=st, llm_fn=llm)
    from keepsake.core.pipeline import Turn
    result = p._process_window([Turn("用户常驻上海张江", "", 0.0)], [])
    assert result.adds == 1, "低相似照常 ADD"
    assert not st.supersede_calls


def test_sim闸_关掉即放行(cfg_path):
    cfg_path.write_text(json.dumps(
        {"quality_gate": {"sim_gate_enabled": False}}, ensure_ascii=False),
        encoding="utf-8")
    invalidate_quality_gate_cache()
    st = _SimGateStore(sim=0.99)
    calls = {"n": 0}

    def llm(messages: Any, model: Any) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            return '{"facts":[{"content":"用户常驻上海张江","kind":"fact"}]}'
        return '{"action":"ADD","target_key":"","subject":"用户","reason":""}'

    p = Pipeline(storage=st, llm_fn=llm)
    from keepsake.core.pipeline import Turn
    result = p._process_window([Turn("用户常驻上海张江", "", 0.0)], [])
    assert result.adds == 1, "sim_gate_enabled=false ⇒ 闸放行"
    assert not st.supersede_calls


def test_sim闸_SQLite无向量放行(cfg_path):
    """真 SQLite（无 `_text_to_vector` 原语）⇒ 闸跳过，ADD 照落（不算缺陷）。"""
    cfg_path.write_text("{}", encoding="utf-8")
    invalidate_quality_gate_cache()
    storage2 = SqliteStorage(path=str(cfg_path.parent / "novector.db"),
                             embedder=None, embed_dim=8, is_primary=True)
    assert storage2.ensure_index() is True
    try:
        calls = {"n": 0}

        def llm(messages: Any, model: Any) -> str:
            calls["n"] += 1
            if calls["n"] == 1:
                return '{"facts":[{"content":"用户常驻上海张江的办公地点","kind":"fact"}]}'
            return '{"action":"ADD","target_key":"","subject":"用户","reason":""}'

        p = Pipeline(storage=storage2, llm_fn=llm)
        from keepsake.core.pipeline import Turn
        result = p._process_window([Turn("用户常驻上海张江的办公地点", "", 0.0)], [])
        assert result.adds == 1
        assert storage2.get_fragment(storage2._fragment_key_for(  # noqa: SLF001
            "用户常驻上海张江的办公地点")) is not None
    finally:
        storage2.close()


# ---------------------------------------------------------------------------
# 5) config 缺省值
# ---------------------------------------------------------------------------

def test_config缺省_三键全按缺省(cfg_path):
    assert cfg_path.exists() is False          # 没配文件
    assert load_quality_gate() == QUALITY_GATE_DEFAULTS
    assert resolve_quality_gate({}) == QUALITY_GATE_DEFAULTS
    assert load_quality_gate()["similarity_threshold"] == 0.92


# ---------------------------------------------------------------------------
# 6) dry_run 只列不动（班车 dedup 轨）
# ---------------------------------------------------------------------------

def _tiering_cfg() -> Dict[str, Any]:
    return {"tiering": {"enabled": True, "batch_cap": 50},
            "retrieval": {"core_char_budget": 100000}}


def test_dedup_dry_run_只列簇不合并(storage, cfg_path):
    """预演：列簇 + keeper，零写（行未删、标签未动）。"""
    a = "用户常驻上海张江高科技园区，办公地点在博云路二号"
    b = "用户常驻上海张江高科技园区，办公地点在博云路2号"     # 换皮（数字写法不同）
    assert storage.store(a, tags="fact") is True
    assert storage.store(b, tags="fact") is True
    from keepsake.core.shared import fragment_key_for
    ka, kb = fragment_key_for(a), fragment_key_for(b)
    storage.update_fragment_fields(ka, {"tags": "fact,agent:x"})
    storage.update_fragment_fields(kb, {"tags": "fact,agent:x"})

    # 向量面替身：两条互为近邻（cosine ≥ 0.92）；打桩在实例上（真后端 + 假 KNN 面）
    def fake_knn(query: str, tag_filter: str = "", **kwargs: Any) -> List[Dict[str, Any]]:
        out = []
        for key, doc in ((ka, a), (kb, b)):
            if str(doc) == query:
                continue
            out.append({"_key": key, "content": doc, "tags": "fact",
                        "_sim": 0.95, "_combined_score": 0.95})
        return out

    storage.search_knn = fake_knn              # type: ignore[method-assign]
    stats = run_tiering(storage, _tiering_cfg(), dry_run=True,
                        now=__import__("datetime").datetime(2026, 12, 8, tzinfo=None))
    dedup = stats["dedup"]
    assert dedup["dry_run"] is True
    assert dedup["clusters"]["count"] == 1
    assert set(dedup["clusters"]["groups"][0]["members"]) == {ka, kb}
    # 零写：两行都还在、标签一字未动（没有 superseded-by 链标）
    for key in (ka, kb):
        row = storage.get_fragment(key) or {}
        tags = [t.strip() for t in str(row.get("tags", "")).split(",")]
        assert not any(t.startswith("tier:superseded-by") for t in tags)
        assert row.get("content"), "dry 不删行"


def test_dedup_批量近邻对_不逐条search_knn(storage, cfg_path):
    """dedup 走批量近邻对（`fetch_dedup_pairs`，服务端自连接、一次往返一个块）。

    `search_knn`（逐条、每条两条往返 + 水合）一旦被调即失败 —— 生产 7616 条
    逐条实测 ≈ 14 分钟，远超班车 600s 总窗；批量面半分钟级。
    这条是性能闸的红相锚：回退成逐条 search_knn ⇒ 本用例真红。"""
    a = "用户常驻上海张江高科技园区，办公地点在博云路二号"
    b = "用户常驻上海张江高科技园区，办公地点在博云路2号"
    assert storage.store(a, tags="fact") is True
    assert storage.store(b, tags="fact") is True
    from keepsake.core.shared import fragment_key_for
    ka, kb = fragment_key_for(a), fragment_key_for(b)
    calls = {"pairs": 0}

    def fake_pairs(keys, threshold, **kwargs):
        calls["pairs"] += 1
        keyset = set(keys)
        if ka in keyset and kb in keyset:
            return [(ka, kb, 0.95), (kb, ka, 0.95)]
        return []

    def forbidden_search_knn(*args, **kwargs):
        raise AssertionError("dedup 不应逐条 search_knn（批量近邻对已就位）")

    storage.fetch_dedup_pairs = fake_pairs          # type: ignore[method-assign]
    storage.search_knn = forbidden_search_knn      # type: ignore[method-assign]

    stats = run_tiering(storage, _tiering_cfg(), dry_run=True,
                        now=__import__("datetime").datetime(2026, 12, 8, tzinfo=None))
    dedup = stats["dedup"]
    assert dedup["clusters"]["count"] == 1
    assert set(dedup["clusters"]["groups"][0]["members"]) == {ka, kb}
    assert calls["pairs"] == 1, "应走一次批量近邻对（全量一次成对）"


def test_dedup_实跑_簇内留最新其余打链标(storage, cfg_path):
    a = "用户常驻上海张江高科技园区，办公地点在博云路二号"
    b = "用户常驻上海张江高科技园区，办公地点在博云路2号"
    assert storage.store(a, tags="fact") is True
    assert storage.store(b, tags="fact") is True
    from keepsake.core.shared import fragment_key_for
    ka, kb = fragment_key_for(a), fragment_key_for(b)
    storage.update_fragment_fields(ka, {"tags": "fact,agent:x"})
    # 实合并开关（默认关）显式打开 —— 开关是唯一入口，不靠任务名区分。
    cfg_path.write_text(json.dumps({"quality_gate": {"dedup_apply": True}},
                                   ensure_ascii=False), encoding="utf-8")
    invalidate_quality_gate_cache()

    def fake_knn(query: str, tag_filter: str = "", **kwargs: Any) -> List[Dict[str, Any]]:
        out = []
        for key, doc in ((ka, a), (kb, b)):
            if str(doc) == query:
                continue
            out.append({"_key": key, "content": doc, "tags": "fact",
                        "_sim": 0.95, "_combined_score": 0.95})
        return out

    storage.search_knn = fake_knn              # type: ignore[method-assign]
    stats = run_tiering(storage, _tiering_cfg(), dry_run=False,
                        now=__import__("datetime").datetime(2026, 12, 8, tzinfo=None))
    dedup = stats["dedup"]
    assert dedup["clusters"]["count"] == 1
    assert dedup["superseded"]["count"] == 1
    # 落败方带上链标（指向 keeper），行仍在（摘标不删行）
    keeper = dedup["clusters"]["groups"][0]["keeper"]
    for loser in (ka, kb):
        if loser == keeper:
            continue
        row = storage.get_fragment(loser) or {}
        assert row.get("content"), "链合并不删行"
        assert f"tier:superseded-by:{keeper}" in str(row.get("tags", ""))
