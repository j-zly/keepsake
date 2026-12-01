# /// script
# requires-python = ">=3.12"
# ///
"""证据充分性闸门（evidence-sufficiency gate，E 形态）—— LongMemEval 第五检索形态。

🔴 **本单口径（为什么不许用 combined/_sim/热分做「装几条」的判据）**：
六因综合分（sim × decay × emotion × feedback × hot × attention）是「记忆热分」，
六个因子里除 sim 外全部与当下输入无关，而 sim 本身是**候选集内 min-max 相对
归一**（本批最高分恒 = 1.0）⇒ 这套分数只能回答「同等相关时谁排前」，不能回答
「本题该装几条」。拿热分当条数判据，等于用一个跨查询不可比、且被候选集大小
反向左右的量去决定预算 —— 热分正是本单要绕开的东西。

**正解：查询无关归一化的绝对证据充分性信号。** 信号 =「问题关键实词在按名次
顺序累加的返回证据里的覆盖度」：

    ① base.recall(query, pool_mul * k_max)      放大池（缺省 60 条，保证统计有池）
    ② qtoks = content_tokens(query)             问题实词集合（确定性切词）
    ③ reachable = qtoks ∩ 全池可达词            qtoks 中至少出现在一条候选里的子集
                                                （覆盖不到的词不该赖给窗口太小）
    ④ 按池内名次逐条把 doc 词集累进 covered，首次达到
       coverage_target × |reachable| 的条数 = need（证据凑齐的最早名次）
    ⑤ k_final = clamp(need, k_min, k_max)（再按池实际大小收口），results = 池前
       k_final 条；score/gold 原样透传，**不改打分口径**

为什么覆盖率**跨查询可比**：它只依赖 query↔doc 的词面关系，不做候选集内归一
（min-max / RRF / softmax 全没有）——同一道题换候选池大小、换库，覆盖度曲线
形状不变；不同题、不同候选集大小之间直接可比。multi-session 题的论据散在多条
候选里 → 覆盖度爬到 target 天然需要更多条 → 自动多装；单点事实题首 1~2 条
就凑齐 → 自动少装。这正是「固定 k=20 对简单题是纯浪费」的解法。

**与 B/C/D 形态互斥**：D 的池名次语义按单轮 recall 设计、C 的二轮融合把多查询
名次揉进一个窗口 —— E 在 D/C 产物上做覆盖统计的口径未验证过，harness 入口
直接拒绝组合（``--gate coverage`` 与 ``--agg session`` / ``--multihop`` 同传报错）。

全程确定性：同输入同输出，无随机、无时钟、无网络、零 LLM、零新依赖；
分词用标准库（英文按非字母数字切、中文 2-gram），不 import src/ 私有件。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

#: 英文/数字段：小写化后按非字母数字切（don't → don + t，t 被长度地板滤掉）
_EN_WORD_RE = re.compile(r"[a-z0-9]+")
#: CJK 段：汉字区（扩展 A + 统一表意 + 兼容 + 扩展 B/C，覆盖基准语料足够）
_CJK_RE = re.compile(r"[㐀-鿿豈-﫿\U00020000-\U0002A6DF]+")

#: 文档文本抽取点（渲染视图里的日期头/role 样板不是内容词）
_HEADER_PREFIX = "[Conversation date:"

#: 最小词长（<2 过滤：单字噪声/英文单字母 a/I）
_MIN_TOKEN_LEN = 2


def content_tokens(text: str) -> set:
    """确定性中英文关键实词集合（零依赖零网络；同输入恒同输出）。

    * 英文：先转小写，再按非字母数字切段。
    * 中文：按 2-gram 切（无外部分词器时的标准做法；单字不成 token）。
    * 过滤：长度 <2 与纯数字 token（年份/编号不是判据词面）。
    * 返回 ``set[str]``（词频不进覆盖统计 —— 问题里重复念叨同一词不改变
      「这个论据需要装几条证据」）。
    """
    if not text:
        return set()
    low = text.lower()
    out: set = set()
    for m in _EN_WORD_RE.finditer(low):
        w = m.group(0)
        if len(w) >= _MIN_TOKEN_LEN and not w.isdigit():
            out.add(w)
    for m in _CJK_RE.finditer(low):
        seg = m.group(0)
        for i in range(len(seg) - 1):
            out.add(seg[i:i + 2])
    return out


def gate_summary(trace: Dict[str, Any]) -> Dict[str, Any]:
    """trace → retrieval.jsonl 行里的 ``gate`` 摘要字段（数字卫生，与 agg_summary 同款）。"""
    return {
        "pool_size": int(trace.get("pool_size") or 0),
        "need": int(trace.get("need") or 0),
        "k_final": int(trace.get("k_final") or 0),
        "coverage_ratio": float(trace.get("coverage_ratio") or 0.0),
    }


class EntityQuery:
    """包装任何 ``recall(query, k)`` store 的证据充分性闸门检索器（E 形态）。

    参数:
        base_store:      两臂通用（MemoryStore / PGQuestionStore / 同形假 store），
                         只需要 ``recall(query, k)``；文档词集从命中键对应的
                         ``render_texts(keys)`` 渲染文本取（两臂都有；缺失时
                         覆盖统计无从下手 ⇒ reachable 空 ⇒ 退化装 k_min 条）。
        k_min:           下限（单点事实题自动少装的保底条数）。
        k_max:           上限（封顶；k20 全量实测证明 20 是「该多给」的合理帽）。
        pool_mul:        放大池倍数（池 = pool_mul * k_max，缺省 3 ⇒ 60 条）。
        coverage_target: 覆盖度达标线（(0, 1]；need = 首次达到该比例的条数）。

    ``recall(query, k)`` 返回 ``(results, trace)``：results 形状与
    ``base_store.recall`` 完全一致 ``[(key, score, gold)]``（score/gold 原样
    取自池内该键，**不改打分口径**）；trace 见 :func:`gate_summary`。

    ``k`` 参数仅兼容签名：本形态的条数判据来自覆盖度信号，不来自调用方预算
    （传入的 k 被忽略 —— 语义见 harness 侧 ``--gate`` 说明）。
    """

    def __init__(self, base_store: Any, *, k_min: int = 3, k_max: int = 20,
                 pool_mul: int = 3, coverage_target: float = 0.9):
        self._base = base_store
        self._k_min = max(1, int(k_min))
        self._k_max = max(self._k_min, int(k_max))
        self._pool_mul = max(1, int(pool_mul))
        if not (0.0 < float(coverage_target) <= 1.0):
            raise ValueError("coverage_target 必须落在 (0, 1]")
        self._target = float(coverage_target)
        self._render = getattr(base_store, "render_texts", None)

    # ------------------------------------------------------------------

    def _doc_tokens(self, keys: List[str]) -> Dict[str, set]:
        """{key: 该片段渲染文本的词集}（日期头/role 样板剥掉，不是内容词）。"""
        if self._render is None:
            return {}
        try:
            texts = self._render(keys) or {}
        except Exception:               # noqa: BLE001 — 渲染视图缺失 ⇒ 按空词集兜底
            texts = {}
        out: Dict[str, set] = {}
        for key in keys:
            t = texts.get(key) or ""
            if t.startswith(_HEADER_PREFIX):
                _head, sep, rest = t.partition("\n")
                if sep:
                    t = rest
            out[key] = content_tokens(t)
        return out

    # ------------------------------------------------------------------

    def recall(self, query: str, k: Optional[int] = None
               ) -> Tuple[List[Tuple[str, float, Optional[bool]]], Dict[str, Any]]:
        """证据充分性闸门主流程（同输入同输出，无线程/随机因素）。"""
        del k                          # 条数判据来自覆盖度信号，不来自调用方预算
        trace: Dict[str, Any] = {
            "pool_size": 0, "q_tokens": 0, "reachable": 0, "covered": 0,
            "need": 0, "k_final": 0, "coverage_ratio": 0.0, "degenerate": False,
        }

        # ---- ① 放大池 -----------------------------------------------------
        raw = list(self._base.recall(query, self._pool_mul * self._k_max))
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

        # ---- ② 切词（空 ⇒ 退化装 k_min 条，degenerate 置位）----------------
        qtoks = content_tokens(query)
        trace["q_tokens"] = len(qtoks)
        if not qtoks:
            trace["degenerate"] = True
            results = deduped[: self._k_min]
            trace["k_final"] = len(results)
            return results, trace

        # ---- ③ reachable（全池可达词）--------------------------------------
        dtokens = self._doc_tokens([key for key, _s, _g in deduped])
        pool_words: set = set()
        for d in dtokens.values():
            pool_words |= d
        reachable = qtoks & pool_words
        trace["reachable"] = len(reachable)
        need_target = self._target * len(reachable)

        # ---- ④ 边际覆盖：首次达标名次 ---------------------------------------
        covered: set = set()
        need = len(deduped)            # 全池爬不满 target ⇒ need = 池实际大小
        for i, (key, _s, _g) in enumerate(deduped, start=1):
            covered |= dtokens.get(key, set())
            if len(covered & reachable) >= need_target:
                need = i
                break

        # ---- ⑤ clamp + 截断 -------------------------------------------------
        k_final = min(max(self._k_min, min(self._k_max, need)), len(deduped))
        results = deduped[:k_final]
        trace["need"] = need
        trace["k_final"] = k_final
        # 窗口覆盖 = 实际装进 k_final 条的证据覆盖了多少问题词（诊断口径）
        win_covered: set = set()
        for key, _s, _g in results:
            win_covered |= dtokens.get(key, set())
        trace["covered"] = len(win_covered & reachable)
        trace["coverage_ratio"] = (round(trace["covered"] / len(reachable), 6)
                                   if reachable else 0.0)
        return results, trace
