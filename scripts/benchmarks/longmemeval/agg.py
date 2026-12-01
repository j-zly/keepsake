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
      → 限槽轮转填充（首屏 cap 条，未满续轮补取）       ④
      → 会话内按原始轮次顺序                            ⑤
    → 返回 (results, trace)，results 形状与 recall 契约一致 [(key, score, gold)]

让 reader 一次看到一个完整故事（会话内时序保序）而不是碎片拼盘。全程确定性：
同输入同输出，无线程/随机因素，零 LLM 零网络零新依赖。

**v2（限槽轮转）与 v1（依序整会话填充）的行为差异**：v1 让每个会话不限量
地占用窗口 —— 头部会话常占 10+ 条，把 k=10 的槽位整组占满（2025-12-01 全量
500 题实测：D 形态总分 51.9，对照 B 臂平铺 77.5；multi-session 60.8→9.2；
sessions_kept=1 的题占 133 道里的 ~70%）。v2 给每个会话设
``per_session_cap``（缺省按公式动态），填充改为轮转多轮，跨会话公平。
``n_sessions==1``（或组数恰好为 1）时 cap=kf ⇒ 逐字等价 v1，单会话零回归。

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

import math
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
        "cap": int(trace.get("cap") or 0),
        "rounds_used": int(trace.get("rounds_used") or 0),
    }


class SessionAggregator:
    """包装任何 ``recall(query, k)`` + ``session_of(keys)`` store 的会话聚合检索器。

    参数:
        base_store:  两臂通用（MemoryStore / PGQuestionStore / 同形假 store）。
                     键→会话映射需要 ``session_of(keys)``；缺失时全部键退化为
                     pseudo-session（每键一组，不聚合但不报错）。
        k1_pool_mul: 候选池放大倍数（池大小 = k1_pool_mul * k_final）。
        k_final:     ``recall(query)`` 未显式给 k 时的最终条数。
        per_session_cap: 单会话入选上限（0 = 缺省动态；>0 = 显式覆盖）。
                     v1 没有这个概念 —— 依序整会话填充不限量，头部会话把
                     k=10 槽位整组占满（全量 500 题实测总分 51.9、
                     multi-session 9.2，崩盘见 README-realscore.md D 形态 v2 段）。
                     缺省公式 ``max(2, ceil(kf / min(n_sessions, 4)))``：把
                     窗口均分给前 4 个会话且保底 2 条 —— 数据依据
                     （gold_session_stats.py，multi-session 133 题）：金标证据
                     60.9% 的题散在 2 会话（avg 2.32, max 5）、每会话金标条数
                     max 3、金标总条数 max 6 ⇒ kf=10 时 cap∈[4,5] 装得下全部
                     金标（coverable_ratio=1.0）。``n_sessions==1`` ⇒ cap=kf
                     逐字等价 v1。

    ``recall(query, k)`` 返回 ``(results, trace)``：results 形状与
    ``base_store.recall`` 完全一致 ``[(key, score, gold)]``（score/gold 原样
    取自池内该键，不改打分口径）；trace 见 :func:`agg_summary`。
    """

    def __init__(self, base_store: Any, k1_pool_mul: int = 3, k_final: int = 10,
                 per_session_cap: int = 0):
        self._base = base_store
        self._mul = max(1, int(k1_pool_mul))
        self._k_final = max(1, int(k_final))
        self._cap_override = max(0, int(per_session_cap))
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
                                 "sessions_kept": 0, "evicted_partial": 0,
                                 "cap": 0, "rounds_used": 0}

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

        # ---- ③④⑤ 限槽轮转填充（v2）--------------------------------------
        # cap 是**首屏限槽**：第一轮每会话至多取 cap 条；第一轮装不满 kf 时进入
        # 下一轮，每会话再各续取至多 cap 条（仍按 order_sessions 序轮转），直到
        # kf 装满或全部取尽。cap 不是硬上限 —— 硬上限会让第二轮永远无条可取
        # （轮转成死代码），且组数×cap < kf 时窗口留空槽，违背「装满或取尽」。
        n_groups = len(groups)
        # cap：显式覆盖 > 动态公式；组数为 0 时记 0（无条目可填）
        if n_groups == 0:
            cap = 0
        elif self._cap_override > 0:
            cap = self._cap_override
        elif n_groups == 1:
            cap = kf                # 单会话 ⇒ 逐字等价 v1 整会话填充（零回归）
        else:
            cap = max(2, math.ceil(kf / min(n_groups, 4)))
        trace["cap"] = cap
        trace["n_sessions"] = n_groups

        # 预取各会话的「会话内序」成员（⑤），轮转时按此序取条
        order = order_sessions(groups)
        ordered = {sid: _in_session_order(groups[sid]) for sid in order}
        taken: Dict[str, int] = {sid: 0 for sid in order}   # sid → 已取条数

        results: List[Tuple[str, float, Optional[bool]]] = []
        rounds_used = 0
        if self._cap_override == 0 and n_groups == 1:
            # 单会话 + 动态 cap ⇒ 逐字等价 v1「整会话填充」：装得下按会话内序
            # 全装；装不下按池名次序截到 kf（v1 末组截断语义，保单会话零回归）。
            sid0 = order[0]
            members = groups[sid0]
            room = min(kf, len(members))
            for _rank, key, score, gold, _tn in \
                    (ordered[sid0] if room == len(members) else members)[:room]:
                results.append((key, score, gold))
            taken[sid0] = room
            rounds_used = 1 if room else 0
        else:
            while len(results) < kf:
                got_this_round = 0
                for sid in order:   # 每轮按 order_sessions 序遍历未取尽会话
                    if len(results) >= kf:
                        break
                    remaining = len(ordered[sid]) - taken[sid]
                    if remaining <= 0:
                        continue    # 该会话已取尽（首轮限 cap，续轮各续取 cap）
                    room = min(cap, kf - len(results), remaining)
                    for _rank, key, score, gold, _tn in \
                            ordered[sid][taken[sid]:taken[sid] + room]:
                        results.append((key, score, gold))
                    taken[sid] += room
                    got_this_round += room
                if got_this_round == 0:  # 全部会话取尽 ⇒ 防死循环退出
                    break
                rounds_used += 1         # 只计有产出的轮次（空转轮不入账）
        trace["rounds_used"] = rounds_used
        trace["sessions_kept"] = sum(1 for sid in order if taken[sid] > 0)
        trace["evicted_partial"] = sum(len(ordered[sid]) - taken[sid]
                                       for sid in order if taken[sid] >= cap)
        return results, trace
