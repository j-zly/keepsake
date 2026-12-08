# /// script
# requires-python = ">=3.12"
# ///
"""LongMemEval 数据集装载器（oracle / s 变体共用同一形状）。

只依赖标准库。**读题器输入面**：把官方 JSON（xiaowu0162/longmemeval-cleaned）
解析成「逐题 + 逐轮」两种视图：

* ``load_questions(path)``  → 整题列表（原 dict 透传，字段名校验）
* ``iter_turns(question)``  → 轮级展开，每轮一个 :class:`Turn` 记录

轮级金标签口径（协议偏差清单第 2 条，见 README）：官方 ``has_answer=true`` 的
轮 = 检索金标轮（oracle 变体每题约 1~5 轮）；没有 ``has_answer`` 字段的轮一律
gold=False。弃权题（``question_id`` 以 ``_abs`` 结尾）照常展开、照常灌库——
它的 haystack 里 **没有任何** gold 轮，检索侧天然 0 金标命中，这正是弃权
判定的证据形态。

时间戳：``haystack_dates`` 里的原串形如 ``2023/04/10 (Mon) 17:50``，**逐字保留**
（不许丢时间信息），渲染成会话头 ``[Conversation date: …]``；条目时间戳另由
:func:`parse_session_date` 解析成 ISO 供存储层做时间衰减。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

#: 数据集 JSON 必须出现的顶层字段（缺一个就是数据形状错，宁可报错不静默）
REQUIRED_FIELDS = (
    "question_id", "question", "answer", "question_date",
    "haystack_session_ids", "haystack_dates", "haystack_sessions",
)

#: 会话日期头模板 —— 与 LongMemEval 官方 prompt 口径一致
DATE_HEADER_FMT = "[Conversation date: {date}]"

#: 摘要条目（G 形态）的日期头模板 —— 视觉上与真轮次区分（防 reader 把
#: 「summary:」行当对话原文引用），模板括号对齐 DATE_HEADER_FMT
SUMM_HEADER_FMT = "[Session summary date: {date}]"

#: 摘要条目的会话内轮次号（0 = 排在真轮次之前 —— 真轮次从 1 起）
SUMM_TURN_NO = 0

#: haystack_dates 原串形如 ``2023/04/10 (Mon) 17:50`` —— 日期与时间之间隔着
#: ``(Mon)`` 星期中缀，正则必须跳过它（漏了就是把时间整个丢了）
_DATE_LEAD_RE = re.compile(
    r"^\s*(\d{4}/\d{2}/\d{2})(?:\s*\([A-Za-z]+\))?(?:\s+(\d{2}:\d{2}))?")

#: question_type 的六类（官方划分；未知值原样透传、不报错，metrics 按出现值分组）
KNOWN_QUESTION_TYPES = (
    "single-session-user", "single-session-assistant", "single-session-preference",
    "multi-session", "temporal-reasoning", "knowledge-update",
)


@dataclass(frozen=True)
class Turn:
    """一轮对话 = 检索与灌库的最小单元（协议：检索粒度是 turn，不是 session）。"""

    question_id: str
    session_id: str
    session_date: str      # haystack_dates 原串（逐字保留，如 "2023/04/10 (Mon) 17:50"）
    session_date_iso: str  # 解析失败为 ""（存储层条目时间戳为空 ⇒ 衰减按最坏档处理）
    turn_index: int        # 全题内轮序（跨 session 连续编号，0 起）
    session_turn_no: int   # session 内轮次（1 起，人类口径）——金标对照/续跑判重用它，
                           # turn_index 是跨题共享库下的全局 0 基序号，两者语义不同
    role: str
    content: str
    gold: bool             # has_answer=true ⇒ 检索金标轮

    @property
    def date_header(self) -> str:
        """该轮渲染用的会话日期头（逐字保留原题日期表达）。"""
        return DATE_HEADER_FMT.format(date=self.session_date)

    def with_header(self) -> str:
        """正文 + 日期头（检索命中的片段拼上下文时逐条带）。"""
        return f"{self.date_header}\n{self.role}: {self.content}"


def load_questions(path: str | Path) -> List[Dict[str, Any]]:
    """读数据集 JSON，校验字段形状后原样返回题目列表。

    文件不存在 / 不是 JSON 数组 / 缺必需字段 ⇒ 抛 ``ValueError``（带定位信息），
    绝不静默返回空列表 —— 那会让「跑了个寂寞」的评测看起来像全对。
    """
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"数据集文件不存在: {p}")
    with p.open(encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise ValueError(f"数据集顶层必须是数组，得到 {type(data).__name__}: {p}")
    for i, q in enumerate(data):
        if not isinstance(q, dict):
            raise ValueError(f"数据集第 {i} 项不是对象: {p}")
        missing = [k for k in REQUIRED_FIELDS if k not in q]
        if missing:
            raise ValueError(
                f"数据集第 {i} 题 (question_id={q.get('question_id')!r}) 缺字段: {missing}")
    return data


def parse_session_date(raw: str) -> str:
    """``2023/04/10 (Mon) 17:50`` → ``2023-04-10T17:50+00:00``；解析失败回空串。

    存储层只认 ISO 形态的 ``created``（时间衰减按 ``datetime.fromisoformat``），
    所以这里做一次转换；数据集原串不带时区 ⇒ **统一按 UTC 落时区**
    （所有 session 同一基准，衰减的相对序不受影响）。**原串本身另存**
    （``session_date`` / 日期头），不丢任何题面时间信息。
    """
    m = _DATE_LEAD_RE.match(raw or "")
    if not m:
        return ""
    date, hhmm = m.group(1), m.group(2)
    iso = date.replace("/", "-")
    if hhmm:
        iso = f"{iso}T{hhmm}"
    return f"{iso}+00:00"


def parse_question_date(raw: str) -> Optional[datetime]:
    """question_date 原串 → aware datetime（UTC）；解析失败回 None。

    用途：run_bench 把评分时钟（时间衰减的「现在」）钉在**每题提问时刻**
    —— 检索语义 = 「若该题在原题日期被问出，keepsake 会召回什么」，
    且跨轮跨天可复现（镜像: core/shared.py::frozen_scoring_now 的评测器用法）。
    """
    iso = parse_session_date(raw)
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso)
    except ValueError:
        return None


def is_abstention(q: Dict[str, Any]) -> bool:
    """弃权题判据：question_id 以 ``_abs`` 结尾（官方约定）。"""
    return str(q.get("question_id", "")).endswith("_abs")


def iter_turns(question: Dict[str, Any]) -> Iterator[Turn]:
    """一题 → 轮级序列（跨 session 连续编号）。

    形状契约（官方 cleaned 版）：``haystack_sessions`` 与 ``haystack_session_ids`` /
    ``haystack_dates`` 等长；每个 session 是 ``[{"role", "content"(, "has_answer")}]``。
    不等长是数据事故 ⇒ 抛 ``ValueError``，不静默截齐。
    """
    qid = str(question["question_id"])
    sessions = question["haystack_sessions"]
    sids = question["haystack_session_ids"]
    dates = question["haystack_dates"]
    if not (len(sessions) == len(sids) == len(dates)):
        raise ValueError(
            f"{qid}: haystack_sessions/session_ids/dates 长度不等 "
            f"({len(sessions)}/{len(sids)}/{len(dates)})")
    turn_index = 0
    for sid, date, session in zip(sids, dates, sessions):
        date_str = str(date or "")
        date_iso = parse_session_date(date_str)
        for stno, t in enumerate(session, start=1):
            role = str(t.get("role", ""))
            content = str(t.get("content", ""))
            gold = bool(t.get("has_answer", False))
            yield Turn(
                question_id=qid,
                session_id=str(sid),
                session_date=date_str,
                session_date_iso=date_iso,
                turn_index=turn_index,
                session_turn_no=stno,
                role=role,
                content=content,
                gold=gold,
            )
            turn_index += 1


def turns_with_header(question: Dict[str, Any]) -> List[str]:
    """一题全部轮的「日期头 + 正文」列表（closed-book 模式的候选上下文顺序）。"""
    return [t.with_header() for t in iter_turns(question)]


def gold_turn_keys(question: Dict[str, Any]) -> set:
    """金标轮的 ``(session_id, session_turn_no)`` 集合 —— 检索命中率对照的真值。

    用 session 内 1 基轮次（session_id + 该 session 里第几轮）而不是跨 session
    连续的 turn_index：真数据里金标集中在 1~3 个 session，session 侧人类口径
    的轮号才跨题稳定可比（turn_index 随前序 session 轮数漂移）。
    """
    return {(t.session_id, t.session_turn_no) for t in iter_turns(question) if t.gold}
