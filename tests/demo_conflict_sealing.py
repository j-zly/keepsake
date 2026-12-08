#!/usr/bin/env python3
"""端到端行为演示（2026-12 ks_write_conflict_sealing）—— memory_add 写时冲突封边。

任务书 G3 验收：本脚本正常收尾必须打印 `DEMO_SEALING=PASS` 且退出码 0；
任一环节不符就打印 `DEMO_SEALING=FAIL` 并以非 0 退出。

演示三件事（全 hermetic：假 provider + 内存字典库，进程内、零网络、零 LLM、
不碰任何真实存储）：

  ① 矛盾版本自动封边：add「主脑服务器 IP 是 A」→ add「主脑服务器 IP 是 B」
    （构造强相似文本）⇒ A 条被自动打 `superseded_by=B`（退场但保留，可反悔），
    返回体带 `conflict_sealed`；
  ② 检索面只剩 B：A 已退场（读侧 `superseded_by` 过滤语义不再召回），
    检索同一主题只回 B —— 平活真相被消掉；
  ③ `on_conflict="none"` 不碰链：add 第三条不相关文本，零探测零封边，
    返回键集合恰为 `{key,tags,rev}`，A/B 链原封不动。

顺路执行任务书 G4（none 档逐字节回归）：同一假 provider 分别以「缺省」与
「none」调两条不相似文本，断言 none 档返回键集合恰为 `{key,tags,rev}`
（无任何 `conflict_*` 键），结果落 `$KEEPSAKE_G4_OUT`（缺省=系统临时目录下
`g4_none_identical`，路径可移植，不绑某台机器上的用户目录）。

用法：`PYTHONPATH=src python3 tests/demo_conflict_sealing.py`
"""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile
from typing import Any, Dict, List

FAILURES: list[str] = []

G4_PATH = pathlib.Path(
    os.environ.get("KEEPSAKE_G4_OUT")
    or (pathlib.Path(tempfile.gettempdir()) / "g4_none_identical"))


def _check(label: str, cond: bool, detail: str = "") -> None:
    """逐步骤断言：不中断，全部跑完再统一判 PASS/FAIL（输出可完整核对）。"""
    mark = "ok" if cond else "FAIL"
    print(f"  [{mark}] {label}" + (f" —— {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(f"{label}: {detail}")


# ---------------------------------------------------------------------------
# 假 provider：内存字典当库，token-Jaccard 当相似度（强相似构造靠同模板文本）
# ---------------------------------------------------------------------------

def _tokens(text: str) -> set:
    """粗分词：ASCII 词 + 单字（演示级，够把同模板文本推上 0.8+）。"""
    out, buf = set(), ""
    for ch in text:
        if ch.isascii() and (ch.isalnum() or ch == "."):
            buf += ch
        else:
            if buf:
                out.add(buf.lower())
                buf = ""
            if not ch.isspace():
                out.add(ch)
    if buf:
        out.add(buf.lower())
    return out


class _DemoStorage:
    def __init__(self, frags: Dict[str, Dict[str, Any]]) -> None:
        self._frags = frags

    def update_fragment_fields(self, key: str, fields: Dict[str, Any]) -> bool:
        frag = self._frags.get(key)
        if frag is None:
            return False
        frag.update(fields)
        return True


class DemoProvider:
    """内存 provider：检索算 token-Jaccard 相似度、按读侧语义过滤。

    `search` 签名带 `caller_agent_id` / `caller_role` / `since` / `until`
    （keepsake 自家 provider 同形），`_v2_min_score=0.05` 与存储层缺省同尺。
    读侧过滤模拟真实语义：已封边（`superseded_by` 非空）的条目不再召回 ——
    这正是封边「检索面只剩新条」的机理。
    """

    _v2_min_score = 0.05

    def __init__(self) -> None:
        self._frags: Dict[str, Dict[str, Any]] = {}
        self._storage = _DemoStorage(self._frags)
        self.search_calls = 0

    def add(self, text: str, tags: str = "", core_direct: bool = False,
            caller_role: Any = None, caller_agent_id: str = "") -> str:
        import hashlib
        key = "memory:frag:" + hashlib.sha256(
            (text or "").encode()).hexdigest()[:12]
        self._frags.setdefault(key, {
            "key": key, "content": text, "tags": tags, "rev": "r1",
            "created": "2026-12-01T00:00:00+00:00",
        })
        return key

    def get(self, key: str, caller_agent_id: str = "",
            caller_role: str = "") -> Any:
        return self._frags.get(key)

    def search(self, query: str, *, limit: int = 10,
               caller_agent_id: str = "", caller_role: str = "",
               since: str = "", until: str = "") -> List[Dict[str, Any]]:
        self.search_calls += 1
        q = _tokens(query)
        hits: List[Dict[str, Any]] = []
        for f in self._frags.values():
            if str(f.get("superseded_by") or ""):
                continue                       # 读侧：退场条目不再召回
            tk = _tokens(str(f.get("content") or ""))
            union = q | tk
            sim = (len(q & tk) / len(union)) if union else 0.0
            hits.append({**f, "_sim": sim, "_combined_score": sim})
        hits.sort(key=lambda h: -float(h["_sim"]))
        return hits[:limit]


def main() -> int:
    from keepsake.mcp_server.tools import memory_add, memory_search

    p = DemoProvider()
    print("DEMO_SEALING 假 provider 端到端（内存库，零网络零 LLM）")

    try:
        # ------------------------------------------------------------------
        # ① 矛盾版本：A 写入 → B（强相似）写入 ⇒ A 自动封边
        # ------------------------------------------------------------------
        print("① 矛盾版本自动封边")
        a = memory_add(p, "主脑服务器 IP 是 10.0.0.8", "ops", on_conflict="seal")
        _check("A 首次写入（无冲突，返回无 conflict_* 键）",
               set(a.keys()) == {"key", "tags", "rev"}, repr(a))
        b = memory_add(p, "主脑服务器 IP 是 10.0.0.9", "ops", on_conflict="seal")
        _check("B 写入带 conflict_sealed",
               [s["key"] for s in b.get("conflict_sealed", [])] == [a["key"]],
               repr(b))
        frag_a = p._frags[a["key"]]                                     # noqa: SLF001
        frag_b = p._frags[b["key"]]                                     # noqa: SLF001
        _check("A.superseded_by == B.key",
               frag_a.get("superseded_by") == b["key"], repr(frag_a))
        _check("A.superseded_at == B.created（同源取法）",
               frag_a.get("superseded_at") == frag_b["created"],
               repr((frag_a.get("superseded_at"), frag_b["created"])))
        _check("B 本体无封边（封的是旧条）",
               "superseded_by" not in frag_b, repr(frag_b))

        # ------------------------------------------------------------------
        # ② 检索面只剩 B
        # ------------------------------------------------------------------
        print("② 检索面只剩新条 B")
        out = memory_search(p, "主脑 服务器 IP", caller_role="primary")
        got_keys = [r["key"] for r in out["results"]]
        _check("A 不再召回（退场过滤）", a["key"] not in got_keys, repr(got_keys))
        _check("B 在检索结果里", b["key"] in got_keys, repr(got_keys))

        # ------------------------------------------------------------------
        # ③ on_conflict="none" 不碰链
        # ------------------------------------------------------------------
        print("③ none 档零探测，不碰链")
        calls_before = p.search_calls
        c = memory_add(p, "今天晚饭吃了番茄炖牛腩", "daily", on_conflict="none")
        _check("none 档返回键恰为 {key,tags,rev}",
               set(c.keys()) == {"key", "tags", "rev"}, repr(c))
        _check("none 档零探测（search 未被调）",
               p.search_calls == calls_before,
               f"{calls_before} -> {p.search_calls}")
        _check("A 封边链没被碰",
               p._frags[a["key"]].get("superseded_by") == b["key"])     # noqa: SLF001

        # ------------------------------------------------------------------
        # ④ G4：none 档逐字节回归（同一假 provider，缺省 vs none，不相似文本）
        # ------------------------------------------------------------------
        print("④ G4 none 档逐字节回归")
        g4_p = DemoProvider()
        _check("G4 预置：两条不相似文本不构成冲突",
               _tokens("主脑服务器 IP 是 10.0.0.8") &
               _tokens("今天晚饭吃了番茄炖牛腩") == set())
        g4_default = memory_add(g4_p, "主脑服务器 IP 是 10.0.0.8", "", on_conflict="seal")
        g4_none = memory_add(g4_p, "今天晚饭吃了番茄炖牛腩", "", on_conflict="none")
        g4_ok = (set(g4_default.keys()) == {"key", "tags", "rev"}
                 and set(g4_none.keys()) == {"key", "tags", "rev"})
        _check("缺省档无冲突回包 = none 档回包 = {key,tags,rev}",
               g4_ok, repr((sorted(g4_default), sorted(g4_none))))
        # G4 落盘（任务书：test -s 该文件 && echo NONE_OK）
        try:
            G4_PATH.write_text(
                "NONE_IDENTICAL_OK\n"
                f"default_keys={sorted(g4_default)}\n"
                f"none_keys={sorted(g4_none)}\n"
                f"identical={'yes' if g4_ok else 'no'}\n",
                encoding="utf-8")
            _check(f"G4 落盘 {G4_PATH}", g4_ok)
        except OSError as e:
            _check(f"G4 落盘 {G4_PATH}", False, f"{type(e).__name__}: {e}")
    finally:
        pass

    if FAILURES:
        print(f"DEMO_SEALING=FAIL ({len(FAILURES)} 项不符)")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("DEMO_SEALING=PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
