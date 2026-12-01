# /// script
# requires-python = ">=3.12"
# ///
"""会话分组聚合检索（session aggregation，D 形态）—— LongMemEval 第四检索形态。

痛点（与 C 形态同源）：multi-session 类的答案证据散在 2~5 个会话，逐轮平铺
top-10 经常装不下全部证据。本形态不做第二轮检索，而是把**一个放大候选池**
按「证据属于同一会话」归组重排：

    base.recall(query, k1_pool_mul * k_final)         ① 放大池（缺省 3 倍 k）
      → 按 session_id 归组（store.session_of 提供）    ②
      → 会话排序键 = (组内最好名次, session_id 字典序)  ③
      → 依序整会话填充，会话内按原始轮次顺序           ④
      → 末组装不下整组时按组内名次序装到满             ⑤
    → 返回 (results, trace)，results 形状与 recall 契约一致 [(key, score, gold)]

让 reader 一次看到一个完整故事（会话内时序保序）而不是碎片拼盘。全程确定性：
同输入同输出，无线程/随机因素，零 LLM 零网络零新依赖。

包装任何已实现 ``recall(query, k)`` + ``session_of(keys)`` 的 store（A 臂
sqlite / B 臂 PG 通用）。store 无 ``session_of`` 或个别键查不到会话 ⇒ 该键归
pseudo-session（每键一组）——行为退化为放大池截断（与平铺 top-k 同序），
不聚合但不报错。会话内「原始轮次顺序」需要 ``turn_no_of(keys)``（可选）；
缺失时该会话内退回池名次序。

**与 C 形态（multihop）互斥**：D 的池名次语义按单轮 ``recall`` 设计，C 的
二轮融合是把多查询名次揉进一个窗口 —— 两者叠加的名次口径未在基准上验证过，
harness 入口直接拒绝组合（``--multihop`` 与 ``--agg session`` 同传报错）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

#: 伪会话哨兵前缀：键→会话映射查不到的键每键一组（\x00 保证不与真会话 id 撞名）
_PSEUDO_PREFIX = "\x00pseudo:"


def order_sessions(groups: Dict[str, List[tuple]]) -> List[str]:
    """会话排序（机制③）：(组内最好名次, session_id 字典序) 升序。

    ``groups``: ``{session_id: [(rank, key, score, gold, turn_no), ...]}``，
    组内条目按池名次升序存放（构造序）⇒ ``groups[sid][0][0]`` = 组内最好名次。
    次键 session_id 字典序保证全序（防同名次时 sort 不稳）—— 全程无随机因素。
    """
    return sorted(groups, key=lambda sid: (groups[sid][0][0], sid))


def _in_session_order(members: List[tuple]) -> List[tuple]:
    """会话内条目序（机制④）：有轮次号 → 按轮次号升序（会话内原始时序）；
    无轮次号的条目退回池名次序、排在有号条目之后（老数据形状的兜底）。"""
    return sorted(members, key=lambda m: (m[4] is None,
                                          m[4] if m[4] is not None else 0,
                                          m[0]))


def agg_summary(trace: Dict[str, Any]) -> Dict[str, Any]:
    """trace → retrieval.jsonl 行里的 ``agg`` 摘要字段（数字卫生，与 multihop 同款）。"""
    return {
        "pool_size": int(trace.get("pool_size") or 0),
        "n_sessions": int(trace.get("n_sessions") or 0),
        "sessions_kept": int(trace.get("sessions_kept") or 0),
        "evicted_partial": int(trace.get("evicted_partial") or 0),
    }


class SessionAggregator:
    """包装任何 ``recall(query, k)`` + ``session_of(keys)`` store 的会话聚合检索器。

    参数:
        base_store:  两臂通用（MemoryStore / PGQuestionStore / 同形假 store）。
                     键→会话映射需要 ``session_of(keys)``；缺失时全部键退化为
                     pseudo-session（每键一组，不聚合但不报错）。
        k1_pool_mul: 候选池放大倍数（池大小 = k1_pool_mul * k_final）。
        k_final:     ``recall(query)`` 未显式给 k 时的最终条数。

    ``recall(query, k)`` 返回 ``(results, trace)``：results 形状与
    ``base_store.recall`` 完全一致 ``[(key, score, gold)]``（score/gold 原样
    取自池内该键，不改打分口径）；trace 见 :func:`agg_summary`。
    """

    def __init__(self, base_store: Any, k1_pool_mul: int = 3, k_final: int = 10):
        self._base = base_store
        self._mul = max(1, int(k1_pool_mul))
        self._k_final = max(1, int(k_final))
        self._session_of = getattr(base_store, "session_of", None)
        self._turn_no_of = getattr(base_store, "turn_no_of", None)

    def _key_maps(self, keys: List[str]) -> Tuple[Dict[str, str], Dict[str, int]]:
        """键 → (会话映射, 轮次映射)。store 缺方法 ⇒ 空映射（全走伪会话兜底）。"""
        smap: Dict[str, str] = {}
        tmap: Dict[str, int] = {}
        if self._session_of is not None:
            smap = dict(self._session_of(keys) or {})
        if self._turn_no_of is not None:
            tmap = dict(self._turn_no_of(keys) or {})
        return smap, tmap

    def recall(self, query: str, k: Optional[int] = None
               ) -> Tuple[List[Tuple[str, float, Optional[bool]]], Dict[str, Any]]:
        """会话聚合主流程（同输入同输出，无线程/随机因素）。"""
        kf = self._k_final if k is None else max(1, int(k))
        trace: Dict[str, Any] = {"pool_size": 0, "n_sessions": 0,
                                 "sessions_kept": 0, "evicted_partial": 0}

        # ---- ① 放大池 -----------------------------------------------------
        raw = list(self._base.recall(query, self._mul * kf))
        deduped: List[Tuple[str, float, Optional[bool]]] = []
        seen: set = set()
        for key, score, gold in raw:
            if key in seen:            # 池内同 key 只认首现（base 正常不重键，保险）
                continue
            seen.add(key)
            deduped.append((key, score, gold))
        trace["pool_size"] = len(deduped)
        if not deduped:
            return [], trace

        # ---- ② 归组 -------------------------------------------------------
        smap, tmap = self._key_maps([key for key, _s, _g in deduped])
        groups: Dict[str, List[tuple]] = {}
        for rank, (key, score, gold) in enumerate(deduped, start=1):
            sid = smap.get(key) or (_PSEUDO_PREFIX + key)
            groups.setdefault(sid, []).append((rank, key, score, gold, tmap.get(key)))
        trace["n_sessions"] = len(groups)

        # ---- ③④⑤ 依序填充 ------------------------------------------------
        results: List[Tuple[str, float, Optional[bool]]] = []
        kept = 0
        for sid in order_sessions(groups):
            if len(results) >= kf:     # 装满即停（不给后续会话误记截断）
                break
            members = groups[sid]
            room = kf - len(results)
            if len(members) <= room:
                # 整会话装得下：全组按会话内原始轮次顺序装入（④）
                for _rank, key, score, gold, _tn in _in_session_order(members):
                    results.append((key, score, gold))
                kept += 1
            else:
                # 末组装不下整组：按组内名次序装到满为止，停止（⑤）
                for _rank, key, score, gold, _tn in members[:room]:
                    results.append((key, score, gold))
                kept += 1
                trace["evicted_partial"] = len(members) - room
                break
        trace["sessions_kept"] = kept
        return results, trace
