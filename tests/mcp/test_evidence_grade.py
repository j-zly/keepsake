"""证据分级（2026-12 ks_read_temporal）—— memory_search 弃权闸的契约测试。

任务书 G2 指定验收点（≥3 例）：
  1. **空 hits → none**（查无证据），且带弃权提示行
  2. **低分 → weak**（top1 相似度低于存储层地板 `_v2_min_score`），且带提示行
  3. **正常 → ok 且无提示行**（`evidence_hint` 键不出现）

全部进程内、零网络、零真实外呼：`memory_search()` 直调 + 自造替身 provider
（不建 MCP server、不碰 sqlite —— 判级逻辑只吃 hits 列表与 provider 的
`_v2_min_score` 属性，替身是这里最薄的验证面）。
"""

from __future__ import annotations

from typing import Any, Dict, List

from keepsake.mcp_server.tools import EVIDENCE_HINT, memory_search

Q = "发布 回滚 流程"


class _StubProvider:
    """最小检索替身：按构造参数回放固定 hits。

    `search` 签名带 `caller_agent_id` / `caller_role` / `since` / `until`
    （与 keepsake 自家 provider 同形 ⇒ `_caller_kwargs` / `_search_supports_window`
    都判支持），`_v2_min_score` 显式给 0.05 —— 与存储层缺省同一把尺子。
    """

    def __init__(self, hits: List[Dict[str, Any]], *,
                 min_score: float = 0.05) -> None:
        self._hits = hits
        self._v2_min_score = min_score

    def search(self, query: str, *, limit: int = 10,
               caller_agent_id: str = "", caller_role: str = "",
               since: str = "", until: str = "") -> List[Dict[str, Any]]:
        return list(self._hits)[:limit]


def test_空hits判none且带弃权提示():
    out = memory_search(_StubProvider([]), Q)
    assert out["evidence"] == "none"
    assert out["evidence_hint"] == EVIDENCE_HINT
    assert out["count"] == 0 and out["results"] == []


def test_低分top1判weak且带弃权提示():
    # `_sim=0.01` 低于地板 0.05 ⇒ weak（碎片在场但不像答案）
    hits = [{"key": "memory:frag:low", "content": f"{Q} 碎片",
             "tags": "", "_combined_score": 0.01, "_sim": 0.01}]
    out = memory_search(_StubProvider(hits), Q)
    assert out["evidence"] == "weak"
    assert out["evidence_hint"] == EVIDENCE_HINT
    assert out["count"] == 1


def test_正常命中判ok且无提示行():
    hits = [{"key": "memory:frag:hi", "content": f"{Q} 完整记录",
             "tags": "", "_combined_score": 0.9, "_sim": 0.9}]
    out = memory_search(_StubProvider(hits), Q)
    assert out["evidence"] == "ok"
    assert "evidence_hint" not in out, out          # 🔴 ok 时提示行绝不出现
    assert out["results"][0]["key"] == "memory:frag:hi"


def test_地板取自provider属性而非硬编码():
    # `_v2_min_score=0.95` 的后端：_sim=0.5 在缺省尺子下算 ok，在这家算 weak
    # —— 判级必须读存储层自己的地板，不许写死 0.05。
    hits = [{"key": "k", "content": f"{Q}", "tags": "",
             "_combined_score": 0.5, "_sim": 0.5}]
    strict = memory_search(_StubProvider(hits, min_score=0.95), Q)
    assert strict["evidence"] == "weak"


def test_无sim字段退回综合分判级():
    # 外部 provider 的命中没有 `_sim`：综合分 > 0 ⇒ ok；= 0 ⇒ weak（硬凑）
    hits_ok = [{"key": "k1", "content": f"{Q}", "tags": "",
                "_combined_score": 0.3}]
    assert memory_search(_StubProvider(hits_ok), Q)["evidence"] == "ok"
    hits_zero = [{"key": "k2", "content": f"{Q}", "tags": "",
                  "_combined_score": 0.0}]
    out = memory_search(_StubProvider(hits_zero), Q)
    assert out["evidence"] == "weak" and out["evidence_hint"] == EVIDENCE_HINT


def test_时间窗透传到provider_search():
    # since/until 非空且 provider 签名支持 ⇒ 必须原样透传（这里只验透传本身，
    # 窗口过滤语义由 tests/core/test_temporal_search.py 在真存储层钉死）
    seen: Dict[str, Any] = {}

    class _Spy(_StubProvider):
        def search(self, query: str, *, limit: int = 10,
                   caller_agent_id: str = "", caller_role: str = "",
                   since: str = "", until: str = "") -> List[Dict[str, Any]]:
            seen.update(since=since, until=until, query=query)
            return []

    memory_search(_Spy([]), Q, since="2025-03-01", until="2025-06-01")
    assert seen == {"since": "2025-03-01", "until": "2025-06-01", "query": Q}

    # 缺省（两端都空串）⇒ 不带窗口参数，provider 收到的是空串缺省值
    seen.clear()
    memory_search(_Spy([]), Q)
    assert seen["since"] == "" and seen["until"] == ""
