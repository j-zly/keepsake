"""写时冲突封边（2026-12 ks_write_conflict_sealing）—— memory_add `on_conflict` 契约测试。

任务书验收点（≥10 例，假 provider / 假存储，零网络零 LLM）：

  1. **强相似** ⇒ 新条目写入 + 旧条 `superseded_by` / `superseded_at` 被置
     + `conflict_sealed` 在场；
  2. **弱相似** ⇒ 写入但不封，`conflict_candidates` 报出（含 sim）；
  3. **缺省 / `on_conflict="none"`** ⇒ 不探测不封不报，返回键集合恰为 `{key,tags,rev}`；
  4. **`on_conflict="reject"`** ⇒ 不写入、结构化回 `{"error":"conflict","candidates":[…]}`（不抛 ToolError）；
  5. **边界**：`_sim=0.60` 归强、`0.35` 归弱、`0.3499` 不报；
  6. 已带 `superseded_by` 的旧条不二次封、不进 candidates；
  7. 同哈希命中（含 `base:<epoch>` 变体）不触发封边；
  8. 可见性：别的代理名下高相似条目不封不报（替身按 caller 过滤模拟）；
  9. 封边抛错 ⇒ 写入成功 + `conflict_seal_errors` 在场；
 10. 探测抛错 ⇒ 写入成功 + `conflict_probe_error` 在场；
 11. **seal 档只探测一次**（r2 修正钉子：写前探测结果直接传给写后封边，
     替身 `search` 计数 == 1）。

替身纪律：`search` 只模拟**可见性过滤**（caller 过滤），**不**模拟
`superseded_by` 读侧过滤 —— 后者的剔除逻辑是 `_conflict_probe` 的防御性
双保险（provider.search 不滤时兜底），必须直接被钉住，不能用替身自证。
"""

from __future__ import annotations

from typing import Any, Dict, List

from keepsake.core.shared import fragment_key_for
from keepsake.mcp_server.tools import memory_add

_CREATED = "2026-12-01T00:00:00+00:00"


class _FakeStorage:
    """假存储：`update_fragment_fields` 直接改内存字典（真签名同形）。"""

    def __init__(self, frags: Dict[str, Dict[str, Any]]) -> None:
        self._frags = frags

    def update_fragment_fields(self, key: str, fields: Dict[str, Any]) -> bool:
        frag = self._frags.get(key)
        if frag is None:
            return False
        frag.update(fields)
        return True


class _FakeProvider:
    """替身 provider：检索回放固定 hits + 内存字典当库。

    `search` 签名带 `caller_agent_id` / `caller_role` / `since` / `until`
    （与 keepsake 自家 provider 同形 ⇒ `_caller_kwargs` 判支持），
    `_v2_min_score` 显式给 0.05 —— 与存储层缺省同一把尺子。
    """

    def __init__(self, hits: List[Dict[str, Any]], *,
                 min_score: float = 0.05) -> None:
        self._hits = hits
        self._v2_min_score = min_score
        self.search_calls = 0
        # 内存库：命中条目（旧条）本就躺在库里 —— 种进去，封边才有落点。
        self._frags: Dict[str, Dict[str, Any]] = {
            str(h.get("key") or ""): dict(h)
            for h in hits if h.get("key")
        }
        self._storage = _FakeStorage(self._frags)

    def search(self, query: str, *, limit: int = 10,
               caller_agent_id: str = "", caller_role: str = "",
               since: str = "", until: str = "") -> List[Dict[str, Any]]:
        self.search_calls += 1
        out: List[Dict[str, Any]] = []
        for h in self._hits:
            # 只模拟可见性过滤：条目标了 `_owner` 且不等于 caller ⇒ 看不见。
            owner = str(h.get("_owner") or "")
            if owner and owner != caller_agent_id:
                continue
            out.append(dict(h))
        return out[:limit]

    def add(self, text: str, tags: str = "", core_direct: bool = False,
            caller_role: Any = None, caller_agent_id: str = "") -> str:
        key = fragment_key_for(text)
        self._frags.setdefault(key, {
            "key": key, "content": text, "tags": tags, "rev": "r1",
            "created": _CREATED,
        })
        return key

    def get(self, key: str, caller_agent_id: str = "",
            caller_role: str = "") -> Any:
        return self._frags.get(key)


def _boom_search(p: "_FakeProvider") -> None:
    """把替身检索换成必炸（保持计数语义一致）。"""
    def _search(query: str, *, limit: int = 10,
                caller_agent_id: str = "", caller_role: str = "",
                since: str = "", until: str = "") -> List[Dict[str, Any]]:
        p.search_calls += 1
        raise RuntimeError("检索炸了")
    p.search = _search                                               # noqa: SLF001


def _hit(key: str, sim: float, *, content: str = "主脑服务器 IP 是 10.0.0.8",
         superseded_by: str = "", owner: str = "") -> Dict[str, Any]:
    h: Dict[str, Any] = {"key": key, "content": content, "tags": "ops",
                         "_combined_score": sim, "_sim": sim}
    if superseded_by:
        h["superseded_by"] = superseded_by
    if owner:
        h["_owner"] = owner
    return h


# ---------------------------------------------------------------------------
# ① 三档主语义
# ---------------------------------------------------------------------------

def test_强相似_写入并自动封边():
    p = _FakeProvider([_hit("memory:frag:old", 0.80)])
    out = memory_add(p, "主脑服务器 IP 是 10.0.0.9", "ops", on_conflict="seal")
    new_key = out["key"]
    assert new_key in p._frags, out                                  # 新条目写入
    old = p._frags["memory:frag:old"]
    assert old["superseded_by"] == new_key, old                      # 旧条被封边指向新条
    assert old["superseded_at"] == p._frags[new_key]["created"], old  # 取新条 created
    assert [s["key"] for s in out["conflict_sealed"]] == ["memory:frag:old"], out
    assert out["conflict_sealed"][0]["preview"].startswith("主脑服务器"), out
    assert "conflict_candidates" not in out and "conflict_seal_errors" not in out, out


def test_弱相似_写入但不封_报candidates含sim():
    p = _FakeProvider([_hit("memory:frag:mid", 0.42)])
    out = memory_add(p, "主脑服务器 IP 是 10.0.0.9", "ops", on_conflict="seal")
    assert out["key"] in p._frags, out                               # 照常写入
    assert "superseded_by" not in p._frags["memory:frag:mid"], out   # 不封
    cands = out["conflict_candidates"]
    assert [c["key"] for c in cands] == ["memory:frag:mid"], out
    assert cands[0]["sim"] == 0.42, cands
    assert "conflict_sealed" not in out, out


def test_none档_不封不报_返回键恰为key_tags_rev():
    p = _FakeProvider([_hit("memory:frag:old", 0.90)])
    out = memory_add(p, "完全无关的另一条记录文本", "", on_conflict="none")
    assert set(out.keys()) == {"key", "tags", "rev"}, out            # 无 conflict_* 键
    assert p.search_calls == 0, p.search_calls                       # 零探测
    assert out["key"] in p._frags, out                               # 照常写入
    assert "superseded_by" not in p._frags.get("memory:frag:old", {}), out


def test_reject档_强相似拒写_结构化回不抛ToolError():
    p = _FakeProvider([_hit("memory:frag:old", 0.90)])
    # 不抛 ToolError 本身就是断言的一部分：结构化 conflict 直接返回
    out = memory_add(p, "主脑服务器 IP 是 10.0.0.9", "ops", on_conflict="reject")
    assert out["error"] == "conflict", out
    assert [c["key"] for c in out["candidates"]] == ["memory:frag:old"], out
    assert fragment_key_for("主脑服务器 IP 是 10.0.0.9") not in p._frags, p._frags
    assert "superseded_by" not in p._hits[0], out                    # 不封


def test_reject档_弱相似不拒照常写入():
    """reject 档只拒**强相似**；弱相似照常写入，返回形状与基线一致
    （`conflict_*` 键是缺省档专属 —— 任务书只钉 reject 的强相似行为）。"""
    p = _FakeProvider([_hit("memory:frag:mid", 0.42)])
    out = memory_add(p, "主脑服务器 IP 是 10.0.0.9", "ops", on_conflict="reject")
    assert out["key"] in p._frags, out                               # 只报不拒
    assert set(out.keys()) == {"key", "tags", "rev"}, out


# ---------------------------------------------------------------------------
# ② 边界值（>=0.60 强 / >=0.35 弱 / 之下不报）
# ---------------------------------------------------------------------------

def test_边界0点60归强():
    p = _FakeProvider([_hit("memory:frag:old", 0.60)])
    out = memory_add(p, "主脑服务器 IP 是 10.0.0.9", "ops", on_conflict="seal")
    assert p._frags["memory:frag:old"]["superseded_by"] == out["key"], (out, p._frags)


def test_边界0点35归弱():
    p = _FakeProvider([_hit("memory:frag:mid", 0.35)])
    out = memory_add(p, "主脑服务器 IP 是 10.0.0.9", "ops", on_conflict="seal")
    assert out["conflict_candidates"][0]["sim"] == 0.35, out
    assert "superseded_by" not in p._frags["memory:frag:mid"], out


def test_边界0点3499不报():
    p = _FakeProvider([_hit("memory:frag:low", 0.3499)])
    out = memory_add(p, "主脑服务器 IP 是 10.0.0.9", "ops", on_conflict="seal")
    assert set(out.keys()) == {"key", "tags", "rev"}, out            # 低于弱线 ⇒ 不报
    assert "superseded_by" not in p._frags.get("memory:frag:low", {}), out


# ---------------------------------------------------------------------------
# ③ 剔除规则（_conflict_probe 的防御性双保险，替身不模拟读侧过滤）
# ---------------------------------------------------------------------------

def test_已封边旧条不二次封不进candidates():
    p = _FakeProvider([
        _hit("memory:frag:gone", 0.80, superseded_by="memory:frag:另链"),
        _hit("memory:frag:mid2", 0.42, superseded_by="memory:frag:又一条"),
    ])
    out = memory_add(p, "主脑服务器 IP 是 10.0.0.9", "ops", on_conflict="seal")
    assert set(out.keys()) == {"key", "tags", "rev"}, out            # 强弱全被剔除
    # 旧封边指向不许被改写（不许二次封）
    assert p._frags["memory:frag:gone"]["superseded_by"] == "memory:frag:另链", out


def test_同哈希命中不触发封边():
    text = "主脑服务器 IP 是 10.0.0.9"
    p = _FakeProvider([_hit(fragment_key_for(text), 0.95)])
    out = memory_add(p, text, "", on_conflict="seal")
    assert set(out.keys()) == {"key", "tags", "rev"}, out            # R6 领地，不封


def test_同哈希epoch变体不触发封边():
    text = "主脑服务器 IP 是 10.0.0.9"
    p = _FakeProvider([_hit(fragment_key_for(text) + ":1766000000", 0.95)])
    out = memory_add(p, text, "", on_conflict="seal")
    assert set(out.keys()) == {"key", "tags", "rev"}, out


def test_别的代理名下高相似条目不封不报():
    p = _FakeProvider([_hit("memory:frag:b", 0.90, owner="agent-b")])
    out = memory_add(p, "主脑服务器 IP 是 10.0.0.9", "ops",
                     caller_agent_id="agent-a", caller_role="sub",
                     on_conflict="seal")
    assert set(out.keys()) == {"key", "tags", "rev"}, out
    assert "superseded_by" not in p._frags["memory:frag:b"], out     # 没被碰


# ---------------------------------------------------------------------------
# ④ 错误语义（探测不挡写 / 封边不回滚）
# ---------------------------------------------------------------------------

def test_封边抛错_写入成功且conflict_seal_errors在场():
    p = _FakeProvider([_hit("memory:frag:old", 0.80)])

    class _BoomStorage:
        def update_fragment_fields(self, key: str, fields: Dict[str, Any]) -> bool:
            raise RuntimeError("存储炸了")

    p._storage = _BoomStorage()
    out = memory_add(p, "主脑服务器 IP 是 10.0.0.9", "ops", on_conflict="seal")
    assert out["key"] in p._frags, out                               # 写入成功（不回滚）
    errs = out["conflict_seal_errors"]
    assert errs[0]["key"] == "memory:frag:old" and \
        "RuntimeError" in errs[0]["reason"], errs


def test_探测抛错_写入成功且conflict_probe_error在场():
    p = _FakeProvider([_hit("memory:frag:old", 0.80)])
    _boom_search(p)
    out = memory_add(p, "主脑服务器 IP 是 10.0.0.9", "ops", on_conflict="seal")
    assert out["key"] in p._frags, out                               # 写入成功
    assert "RuntimeError" in out["conflict_probe_error"], out
    assert "conflict_sealed" not in out and "conflict_candidates" not in out, out


# ---------------------------------------------------------------------------
# ⑤ r2 修正钉子：缺省档全程只付一次探测检索
# ---------------------------------------------------------------------------

def test_seal档全程只探测一次():
    p = _FakeProvider([_hit("memory:frag:old", 0.80)])
    memory_add(p, "主脑服务器 IP 是 10.0.0.9", "ops", on_conflict="seal")
    assert p.search_calls == 1, p.search_calls    # 🔴 v2 修正：写前写后共用同一次探测


def test_探测抛错档也只探测一次():
    p = _FakeProvider([_hit("memory:frag:old", 0.80)])
    _boom_search(p)
    memory_add(p, "主脑服务器 IP 是 10.0.0.9", "ops", on_conflict="seal")
    assert p.search_calls == 1, p.search_calls

# ---------------------------------------------------------------------------
# ⑥ 缺省档（不探测）—— 2026-12-01 主脑亲验后改的保守缺省：
#    `_sim` 是 min-max 相对归一（top-1 恒 1.0），真库上实测一条「主脑服务器IP」
#    add 会同时命中 ≥0.60 的 3 条无关旧条；缺省自动封边=批量退场，不可接受。
# ---------------------------------------------------------------------------

def test_缺省档不探测_返回形状与基线逐字节一致():
    p = _FakeProvider([_hit("memory:frag:old", 0.95)])
    out = memory_add(p, "主脑服务器 IP 是 10.0.0.9", "ops")
    assert set(out.keys()) == {"key", "tags", "rev"}, out   # 无任何 conflict_* 键
    assert p.search_calls == 0, p.search_calls              # 缺省零探测
    assert "superseded_by" not in p._frags["memory:frag:old"], p._frags


def test_未知档位按缺省不探测():
    p = _FakeProvider([_hit("memory:frag:old", 0.95)])
    out = memory_add(p, "主脑服务器 IP 是 10.0.0.9", "ops", on_conflict="auto")
    assert set(out.keys()) == {"key", "tags", "rev"}, out
    assert p.search_calls == 0, p.search_calls
    assert "superseded_by" not in p._frags["memory:frag:old"], p._frags
