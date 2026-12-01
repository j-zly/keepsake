# /// script
# requires-python = ">=3.12"
# ///
"""二轮词法聚合检索（multihop）—— LongMemEval 第三检索形态（C 形态）。

痛点：答案证据散在 2~5 个不同会话（multi-session 类），单轮 top-10 装不下
全部证据。业界先例：SAG-Mem 的查询时扩展、Mnemon 的线索聚合。本实现**纯词法、
零 LLM、零新依赖、确定性**：

    第一轮 recall(question, k1)
      → 从命中片段文本抽线索（日期表达式 / 大写专名与引号词 / 高频词差集）
      → 每条线索组一条扩展查询（原问题 + 线索拼接），逐条 recall
      → 两轮命中按 RRF（k=60，标准倒数排名融合）合并去重，截断 k_final
      → 返回 (results, trace)，trace 供 retrieval.jsonl 取证

包装任何已实现 ``recall(query, k)`` 的 store（A 臂 sqlite / B 臂 PG 通用），
线索抽取还需要 store 暴露 ``render_texts(keys)``（两臂都有；缺失时优雅降级
为单轮透传）。生产接入是下一张单 —— 前提是本基准先证明有增益
（见 README-realscore.md「C 形态」节）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

#: RRF 常数（标准公式 score = Σ 1/(RRF_K + rank)，任务书钉死 k=60）
RRF_K = 60

# ---------------------------------------------------------------------------
# 线索抽取正则（纯 stdlib；四类日期表达式 + 相对词 + 专名/引号 + 高频词）
# ---------------------------------------------------------------------------

# ① CJK：2023年7月12日（日可省）
_DATE_CJK_RE = re.compile(r"(\d{4})年(\d{1,2})月(?:(\d{1,2})日)?")
# ② 英文长格式：July 12, 2023
_DATE_EN_RE = re.compile(r"\b([A-Z][a-z]+)\s+(\d{1,2}),\s*(\d{4})\b")
# ③ ISO：2023-07-12
_DATE_ISO_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
# ④ 美式斜杠：07/12/2023（基准语料英文 ⇒ 按月/日/年解读）
_DATE_SLASH_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")
# 相对词：last May / next Friday …
_DATE_REL_EN_RE = re.compile(
    r"\b(?:last|past|previous|next|coming|this)\s+[A-Z][a-z]+\b")
# 相对词（CJK）：上周 / 去年 / 明天 …
_DATE_REL_CJK_RE = re.compile(
    r"上周|本周|下周|上月|上个月|下个月|去年|前年|今年|明年|今天|明天|昨天|后天")

# 大写开头的多词专名（英文段）：Effective Time Management
_PROPER_MULTI_RE = re.compile(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+\b")
# 引号内词（英文段，首字母大写以避开 don't 类缩读）；单双引号各一枝
_QUOTED_RE = re.compile(r"\"([A-Z][^\"]{1,60}?)\"|'([A-Z][^']{2,60}?)'")

# 高频差集词：字母开头（纯数字年份不进来），撇号收尾剥掉
_FREQ_WORD_RE = re.compile(r"[A-Za-z][A-Za-z']+")

#: 月份名 → 序号（含常见三字母缩写；日期归一到 ISO 用）
_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11,
    "december": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8,
    "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}

#: 高频差集词的停用表（英文功能词 + 片段日期头/role 的机械词）。
# ponytail: 手工小表是刻意的 —— 换 NLTK/TF-IDF 阈值属于引入依赖，等真需要再说。
_STOPWORDS = frozenset({
    "the", "a", "an", "and", "or", "but", "if", "then", "so", "because",
    "of", "to", "in", "on", "at", "by", "for", "with", "about", "from",
    "as", "is", "are", "was", "were", "be", "been", "being", "am",
    "do", "does", "did", "have", "has", "had", "will", "would", "can",
    "could", "should", "shall", "may", "might", "must",
    "i", "you", "he", "she", "it", "we", "they", "me", "him", "her",
    "us", "them", "my", "your", "his", "its", "our", "their",
    "this", "that", "these", "those", "there", "here", "what", "which",
    "who", "when", "where", "how", "why", "not", "no", "yes",
    "said", "says", "say", "told", "asked", "mentioned", "talked",
    # 片段渲染的机械头（[Conversation date: …] / role 前缀）——不是内容词
    "conversation", "date", "user", "assistant", "host", "guest",
    # 星期（日期头的机械中缀，跨片段高频但零线索价值）
    "mon", "monday", "tue", "tues", "tuesday", "wed", "wednesday",
    "thu", "thur", "thurs", "thursday", "fri", "friday",
    "sat", "saturday", "sun", "sunday",
    # 月份名（日期归一由 date 线索负责，词面本身不再当高频线索）
    "january", "february", "march", "april", "may", "june", "july",
    "august", "september", "october", "november", "december",
    "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept",
    "oct", "nov", "dec",
})

#: 线索种类 → 排序优先级（日期最精确 > 专名 > 高频差集词）
_KIND_RANK = {"date": 0, "proper": 1, "freq": 2}


@dataclass(frozen=True)
class Clue:
    """一条检索线索。

    kind  : date | proper | freq
    text  : 进扩展查询的词面（date = 规范 ISO；其余 = 原词面）
    norm  : 归一键（同指称去重用，小写）
    src   : 来源片段序号（第一轮命中序，1 起 —— 取证用）
    count : 出现次数（同 norm 跨片段合并后取总强度）
    """

    kind: str
    text: str
    norm: str
    src: int
    count: int

    @property
    def tokens(self) -> Tuple[str, ...]:
        """线索词元（差集判据用：全部词元都已在原问题里 ⇒ 该线索是废话）。"""
        return tuple(re.findall(r"\w+", self.norm))


def _norm_date(y: int, m: int, d: int) -> Optional[str]:
    """年月日 → 规范 ISO（YYYY-MM-DD 或 YYYY-MM）；非法月份/日期回 None。"""
    if not (1 <= m <= 12):
        return None
    if d and not (1 <= d <= 31):
        return None
    return f"{y:04d}-{m:02d}-{d:02d}" if d else f"{y:04d}-{m:02d}"


def _extract_dates(text: str, src: int, out: List[Clue]) -> None:
    """四类日期表达式 + 相对词 → date 线索（norm 归一，同日期异写法天然合并）。"""
    for y, m, d in _DATE_CJK_RE.findall(text):
        iso = _norm_date(int(y), int(m), int(d or 0))
        if iso:
            out.append(Clue("date", iso, iso, src, 1))
    for name, day, y in _DATE_EN_RE.findall(text):
        m = _MONTHS.get(name.lower())
        if m:
            iso = _norm_date(int(y), m, int(day))
            if iso:
                out.append(Clue("date", iso, iso, src, 1))
    for y, m, d in _DATE_ISO_RE.findall(text):
        iso = _norm_date(int(y), int(m), int(d))
        if iso:
            out.append(Clue("date", iso, iso, src, 1))
    for m1, d1, y in _DATE_SLASH_RE.findall(text):
        iso = _norm_date(int(y), int(m1), int(d1))    # US 月/日/年
        if iso:
            out.append(Clue("date", iso, iso, src, 1))
    for m in _DATE_REL_EN_RE.finditer(text):
        low = m.group(0).lower()
        out.append(Clue("date", m.group(0), low, src, 1))
    for m in _DATE_REL_CJK_RE.finditer(text):
        out.append(Clue("date", m.group(0), m.group(0), src, 1))


def _extract_proper(text: str, src: int, out: List[Clue]) -> None:
    """大写多词专名 + 引号内词 → proper 线索（norm = 小写词面，去重天然合并）。"""
    for m in _QUOTED_RE.finditer(text):
        word = (m.group(1) or m.group(2) or "").strip()
        if word:
            out.append(Clue("proper", word, word.lower(), src, 1))
    for m in _PROPER_MULTI_RE.finditer(text):
        name = re.sub(r"^(The|A|An)\s+", "", m.group(0))   # 掐头冠词，专名更纯
        if name:
            out.append(Clue("proper", name, name.lower(), src, 1))


def _clue_tokens(clue: Clue) -> Tuple[str, ...]:
    return clue.tokens


def extract_clues(question: str, texts: Sequence[str]) -> List[Clue]:
    """第一轮命中片段文本 → 全部原始线索（含跨片段重复；去重归 select_clues）。

    ``texts[i]`` 的来源片段序号 = i+1（调用方按第一轮命中序排列）。
    """
    clues: List[Clue] = []
    for i, raw_text in enumerate(texts, start=1):
        text = _strip_date_header(raw_text)
        _extract_dates(text, i, clues)
        _extract_proper(text, i, clues)
    # 高频差集词：词频统计基于全部片段（同样剥头）；已在原问题/已用词元里的一律排除
    q_tokens = {t for t in re.findall(r"\w+", (question or "").lower())}
    used: set = set(q_tokens)
    for c in clues:
        used.update(_clue_tokens(c))
    freq: Dict[str, List[int]] = {}       # word -> [总次数, 首现 src]
    for i, raw_text in enumerate(texts, start=1):
        for m in _FREQ_WORD_RE.finditer(_strip_date_header(raw_text)):
            word = m.group(0).rstrip("'").lower()
            if len(word) < 3 or word in _STOPWORDS or word in used:
                continue
            slot = freq.setdefault(word, [0, i])
            slot[0] += 1
            slot[1] = min(slot[1], i)
    for word, (cnt, src) in freq.items():
        clues.append(Clue("freq", word, word, src, cnt))
    return clues


def select_clues(clues: List[Clue], cap: int,
                 question: str = "") -> List[Clue]:
    """合并去重 → 差集过滤（整条线索的词元都已在原问题 ⇒ 丢弃）→ 排序 → 截断。

    排序键：(kind 优先级, 强度降序, norm 升序) —— 全序、无随机因素。
    ``question`` 给原问题词面；不给则差集过滤退化为不滤（只有 freq 线索在
    extract_clues 阶段被滤过，date/proper 类可能仍与问句重叠）。
    """
    q_tokens = {t for t in re.findall(r"\w+", (question or "").lower())}
    merged: Dict[Tuple[str, str], Clue] = {}
    for c in clues:
        key = (c.kind, c.norm)
        prev = merged.get(key)
        if prev is None:
            merged[key] = c
        else:
            merged[key] = Clue(c.kind, c.text, c.norm,
                               min(prev.src, c.src), prev.count + c.count)
    selected: List[Clue] = []
    for c in merged.values():
        # 差集：线索的每个词元都已在原问题里 ⇒ 加进查询不带来新证据面，丢
        toks = _clue_tokens(c)
        new_tokens = [t for t in toks if t not in q_tokens]
        if toks and not new_tokens:
            continue
        selected.append(c)
    selected.sort(key=lambda c: (_KIND_RANK.get(c.kind, 9), -c.count, c.norm))
    return selected[: max(0, int(cap))]


def compose_query(question: str, clue: Clue) -> str:
    """扩展查询 = 原问题 + 线索词面拼接（单空格；BM25 OR 语义自会展开）。"""
    return f"{question} {clue.text}".strip()


_HEADER_PREFIX = "[Conversation date:"


def _strip_date_header(text: str) -> str:
    """剥掉片段渲染文本开头的会话日期头（harness 注入的样板，不是片段内容）。

    不剥的话，每个片段的日期头都会被日期正则抽成线索 —— 挤占 max_clues
    名额、稀释 RRF，桥接增益会被自家 harness 的样板吃掉。
    """
    if text.startswith(_HEADER_PREFIX):
        _head, sep, rest = text.partition("\n")
        return rest if sep else ""
    return text


def trace_summary(trace: Dict[str, Any]) -> Dict[str, Any]:
    """trace → retrieval.jsonl 行里的 ``multihop`` 摘要字段（数字卫生）。"""
    final_n = len(trace.get("key_rounds") or {})
    r2_keys = trace.get("keys_from_round2") or []
    share = (round(len(r2_keys) / final_n, 4)) if final_n else 0.0
    return {
        "round2_queries": len(trace.get("round2_queries") or []),
        "round2_hits": sum(trace.get("round2_hits") or []),
        "round2_share": share,
        "clues": len(trace.get("clues") or []),
        "noop": bool(trace.get("noop")),
    }


class MultiHopRecall:
    """包装任何 ``recall(query, k)`` store 的二轮词法聚合检索器。

    参数:
        base_store: 两臂通用（MemoryStore / PGQuestionStore / 同形假 store）。
                    线索抽取需要 ``render_texts(keys)``；缺失时降级单轮透传。
        k1:         第一轮与每条扩展查询的取回条数。
        k_final:    ``recall(query)`` 未显式给 k 时的最终条数。
        max_clues:  扩展查询上限（每条线索一条扩展查询）。

    ``recall(query, k)`` 返回 ``(results, trace)``：results 形状与
    ``base_store.recall`` 完全一致 ``[(key, score, gold)]``（score = RRF 融合分，
    只作名次依据）；trace 见模块 docstring / 下文字段。
    """

    def __init__(self, base_store: Any, k1: int = 10, k_final: int = 10,
                 max_clues: int = 3, bridge_slots: int = 3,
                 strong_rank: int = 3):
        self._base = base_store
        self._k1 = max(1, int(k1))
        self._k_final = max(1, int(k_final))
        self._max_clues = max(0, int(max_clues))
        # 保位融合参数：末尾 bridge_slots 个槽可被强桥接新键替换
        self._bridge_slots = max(0, int(bridge_slots))
        self._strong_rank = max(1, int(strong_rank))
        self._render = getattr(base_store, "render_texts", None)

    # ------------------------------------------------------------------

    def recall(self, query: str, k: Optional[int] = None
               ) -> Tuple[List[Tuple[str, float, Optional[bool]]], Dict[str, Any]]:
        """二轮检索主流程（同输入同输出，无线程/随机因素）。"""
        kf = self._k_final if k is None else max(1, int(k))
        trace: Dict[str, Any] = {
            "round1_hits": 0, "clues": [], "round2_queries": [],
            "round2_hits": [], "key_rounds": {}, "keys_from_round2": [],
            "noop": False,
        }
        # ---- 第一轮 -------------------------------------------------------
        r1 = list(self._base.recall(query, self._k1))
        trace["round1_hits"] = len(r1)
        if not r1:
            trace["noop"] = True      # 第一轮零命中 ⇒ 第二轮零调用（省一次空转）
            return [], trace

        # ---- 线索抽取（render_texts 缺失 ⇒ 无线索 ⇒ 不做第二轮）-----------
        texts: List[str] = []
        if self._render is not None:
            rendered = self._render([key for key, _s, _g in r1]) or {}
            texts = [rendered[key] for key, _s, _g in r1 if key in rendered]
        selected = select_clues(extract_clues(query, texts), self._max_clues,
                                question=query)
        trace["clues"] = [
            {"kind": c.kind, "text": c.text, "src": c.src, "count": c.count}
            for c in selected]

        # ---- 保位融合（v2，11-30 双臂实测后改）：一轮前排钉住，二轮只准以
        # 强桥接证据（任一扩展查询前 strong_rank 名）替换一轮尾部槽位。
        # 旧纯 RRF 实测负增益：3 条扩展查询的票海把一轮 rank1 挤出去
        # （round2_share=100%×500 题，multi recall@10 -3.1），已弃。
        r2_lists: List[List[Tuple[str, float, Optional[bool]]]] = []
        gold2: Dict[str, Optional[bool]] = {}
        for clue in selected:
            q2 = compose_query(query, clue)
            hits = list(self._base.recall(q2, self._k1))
            trace["round2_queries"].append(q2)
            trace["round2_hits"].append(len(hits))
            for key, _s, g in hits:
                if g is not None or key not in gold2:
                    gold2[key] = g
            r2_lists.append(hits)

        keep = max(1, kf - self._bridge_slots)
        final: List[Tuple[str, float, Optional[bool], List[int]]] = []
        for rank, (key, _s, g) in enumerate(r1, start=1):
            final.append((key, 1.0 / rank, g, [1]))
        del final[kf:]
        infinal: set = {item[0] for item in final}
        # 强桥接新键：仅取当前不在场、且在任一扩展查询里排进前 strong_rank 的
        bridge: Dict[str, int] = {}
        for hits in r2_lists:
            for rank, (key, _s, g) in enumerate(hits, start=1):
                if key in infinal or rank > self._strong_rank:
                    continue
                if key not in bridge or rank < bridge[key]:
                    bridge[key] = rank
        # 替换一轮尾部：先记下让位的 r1 尾巴，桥接不够时按原序回填（不缩水）
        r1_tail = final[keep:]
        del final[keep:]
        infinal = {item[0] for item in final}
        for key, rank in sorted(bridge.items(), key=lambda kv: (kv[1], kv[0])):
            if len(final) >= kf:
                break
            if key in infinal:
                continue
            final.append((key, 1.0 / (RRF_K + rank), gold2.get(key), [2]))
            infinal.add(key)
        for item in r1_tail:                      # 回填：无强桥接时=纯一轮前 kf
            if len(final) >= kf:
                break
            if item[0] not in infinal:
                final.append(item)
                infinal.add(item[0])
        ordered = final
        trace["key_rounds"] = {key: rounds for key, _s, _g, rounds in ordered}
        trace["keys_from_round2"] = [key for key, _s, _g, rounds in ordered
                                     if 2 in rounds]
        return [(key, score, g) for key, score, g, _r in ordered], trace
