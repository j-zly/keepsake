"""会话限槽聚合（session aggregation，F 形态）—— 生产热注入路径的装法移植。

来源与口径锁定：LongMemEval 六臂终表冠军 **F 形态**（会话限槽聚合 + 放大池），
bench 实测（c698591 时点，oracle 500 题，同 reader/judge）：总分 85.1 vs
生产现状（B 平铺）77.5，multi-session 60.8→83.9（+23.1，远超 ±4 噪声地板）。
机制原型 = ``scripts/benchmarks/longmemeval/agg.py`` 的 v2 限槽轮转
（``SessionAggregator`` / ``order_sessions`` / ``_in_session_order``，15+ 用例
护着）；本文件把它**移植**进 src —— 生产代码不许 import scripts/（包边界），
移植后语义与 bench 一致，但**数据形状不同**（差异见下）。

bench 与生产的形状差异（不许在两个文件里互串口径）：
  * bench 有 ``turn_no``（灌库时登记的会话内轮次号），会话内排序按轮次号；
    生产**没有 turn_no** —— 条目按 ``tags`` 里的 ``sess:<session_id>`` 标签归组
    （写侧 ``provider.sync_turn`` 给会话来源条目追加），组内按 ``created``
    毫秒精度 ISO-8601 UTC 字符串（底层落库格式，固定宽度）升序 ——
    固定宽度 ISO 字符串的**字典序即时序**，与 SQL ``ORDER BY created`` 同口径。
  * bench 的输入是 ``recall(query, k)`` 的 ``[(key, score, gold)]`` 三元组；
    生产的输入是存储层 ``search()`` 的 ``list[dict]`` 命中行
    （``{"content":…, "tags":…, "created":…, "_key":…, …}``），输出**原样**
    传行（不改打分口径、不删字段，渲染 formatter 吃什么形状就回什么形状）。
  * bench 用 ``session_of(keys)`` 查映射；生产用 ``_has_tag`` 同款逗号边界
    判据从 ``tags`` 提取 ``sess:<id>`` 标签，无标签条目**每条自成伪组**
    （键用该行 key，与 bench pseudo-session 同理）—— 存量无标签数据自动
    退化为「放大池截断」，组序=池名次序，与平铺 top-k 同序，无害。

🔴 口径漂移禁令：本文件是**实测冠军装法**的移植件，cap 公式
（``max(2, ceil(kf / min(n_groups, 4)))``）、会话排序键、轮转填充语义都是
六臂表上验证过的口径 —— 禁止在此文件里凭感觉调整（要改先回 bench 重跑
全量对照，见 ``scripts/benchmarks/longmemeval/README-realscore.md``）。
纯函数、零 IO、零 LLM、零线程/随机因素：同输入同输出。
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List

# ---------------------------------------------------------------------------
# 标签口径
# ---------------------------------------------------------------------------

#: 会话标签前缀：写侧（``provider.sync_turn``）给会话来源条目追加
#: ``sess:<session_id>``，读侧按它归组。前缀只此一处（与写侧同一字面量）。
SESSION_TAG_PREFIX = "sess:"

#: ``sess:<id>`` 提取正则：``tags`` 串（逗号分隔，容忍空格）里取会话标签的
#: id 连续段（**不锚定结尾** —— 超长 id 先整段取出再截 64，锚了结尾会让
#: 80 字符 id 整体不匹配而退化成伪组）。``[A-Za-z0-9._:-]+`` 覆盖常见会话 id
#: （UUID/时间戳/平台 id）；写侧已把 id 截到 64 字符，读侧 64 封顶兜底。
_SESSION_TAG_RE = re.compile(r"(?:^|,)\s*" + SESSION_TAG_PREFIX
                             + r"([A-Za-z0-9._:-]+)")

#: 伪组哨兵前缀：无标签行的伪组键 = 哨兵 + 行 key（bench ``_PSEUDO_PREFIX``
#: 同理）—— 保证不与真会话 id 撞名（撞了会把两条无关行并进一组）。
_PSEUDO_PREFIX = "\x00pseudo:"

#: ``sess:<id>`` id 段的读侧长度上限（写侧已截 64，这里兜底防御）。
_SESSION_ID_MAX = 64


def session_of_row(row: Dict[str, Any]) -> str:
    """从命中行 ``tags``（逗号串）提取 ``sess:<id>`` 的 ``<id>``；无标签回 ""。

    判据与 ``provider._has_tag`` 同款：逗号边界的完整标签，不做子串匹配
    （``sess:x`` 不命中 ``xsess:x``）。一行带多个会话标签时取第一个
    （写侧只会打一个；多出的是未来扩展位，读侧不猜）。
    """
    tags = row.get("tags") or ""
    m = _SESSION_TAG_RE.search(str(tags))
    sid = m.group(1) if m else ""
    return sid[:_SESSION_ID_MAX]


# ---------------------------------------------------------------------------
# 归组
# ---------------------------------------------------------------------------

def group_by_session(fragments: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """把存储层检索命中按会话归组：``{sid | 伪组键: [行, ...]}``。

    * 有 ``sess:<id>`` 标签 ⇒ 归 ``<id>`` 组（同 id 多行进同组）；
    * 无标签 ⇒ **每条自成伪组**（键 = :data:`_PSEUDO_PREFIX` + 行 key，
      与 bench pseudo-session 同理；哨兵防与真会话 id 撞名）——
      全库存量无标签时组数=条数，聚合自动退化平铺。

    组内条目保持**输入相对序**（构造序 = 存储层检索名次序）；
    组间无序（dict 构造序），排序由 :func:`session_interleave` 统一做。
    """
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for row in fragments:
        sid = session_of_row(row)
        if not sid:
            sid = _PSEUDO_PREFIX + str(row.get("_key") or row.get("key") or id(row))
        groups.setdefault(sid, []).append(row)
    return groups


def _in_session_order(members: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """会话内条目序：按 ``created``（ISO-8601 UTC 字符串）升序 = 原始时序。

    生产没有 turn_no（bench 形态差异），``created`` 是唯一时序锚：底层写入落
    固定宽度 ISO 字符串 ⇒ 字典序即时序（与存储层 SQL ``ORDER BY created`` 同口径）。
    ``created`` 缺失/空的行排**在最后**且互相按池名次序（旧行兜底，不猜时间）。
    稳定排序 ⇒ 同 ``created`` 的行保持池名次序（确定性）。
    """
    return sorted(members, key=lambda m: (0 if m.get("created") else 1,
                                          str(m.get("created") or "")))


def order_sessions(groups: Dict[str, List[Dict[str, Any]]]) -> List[str]:
    """会话排序键（bench 机制③同口径）： ``(组内最好名次, sid 字典序)`` 升序。

    「组内最好名次」= 该组**首条**行在池里的名次；:func:`group_by_session`
    按池序构造 dict，各组插入序号恰是「该组首条池名次」的升序（首条池名次
    越小插入越早）⇒ 用插入序号作组内最好名次，与 bench
    ``sorted(groups, key=(groups[sid][0][0], sid))`` 逐条等价。
    次键 sid 字典序保证全序（同名次时排序仍确定）。
    """
    rank_of = {sid: i for i, sid in enumerate(groups)}
    return sorted(groups, key=lambda sid: (rank_of[sid], sid))


def session_interleave(fragments: List[Dict[str, Any]], *,
                       k_final: int, pool: int) -> List[Dict[str, Any]]:
    """F 形态主流程：归组 → 会话排序 → 限槽轮转填充，装到 ``k_final`` 或取尽。

    输入 = 存储层已排序的**放大候选**（调用方 ``search(..., limit=pool)`` 的
    输出，list[dict]，池名次序）；输出 = 重排后的行列表（原行原样透传）。

    机制（与 bench ``agg.SessionAggregator.recall`` v2 逐条对应）：
      ① 归组（:func:`group_by_session`，无标签伪组）；
      ② 会话排序键 = (组内最好名次, sid 字典序)；
      ③ **轮转限槽填充**：每轮按会话序各取 ``cap`` 条（组内按 created 升序），
        未装满 k_final 进下一轮续取，直到装满或全部取尽 —— cap 是首屏限槽
        不是硬上限（硬上限会让第二轮永远无条可取）；
      ④ ``n_groups == 1``（单真会话或全伪组单条）⇒ cap = k_final，整组按
        created 升序顺序装 = 平铺（退化零回归，逐条等价原池序）。

    cap 公式（**实测口径，禁改**）：``max(2, ceil(kf / min(n_groups, 4)))``
    —— 数据依据见 bench ``README-realscore.md`` D 形态 v2 段（金标证据
    60.9% 散在 2 会话、每会话金标 ≤3 条 ⇒ kf=10 时 cap∈[3,5] 装得下全部金标）。
    ``pool`` 形参只用于文档语义对齐（输入池大小由调用方的 ``search(limit=pool)``
    决定），本函数不截输入 —— 池该多大是调用方的事。

    确定性：纯内存、无随机、无时钟 —— 同输入同输出。
    """
    if not fragments:
        return []
    kf = max(1, int(k_final))

    # ---- ① 归组（无标签伪组） ------------------------------------------
    groups = group_by_session(fragments)
    n_groups = len(groups)

    # ---- ④ 退化：单组 ⇒ v1「整组填充」语义（与 bench 逐字对齐） ----------
    # 装得下：整组按 created 升序（会话内时序）全装；装不下：按池名次序截到
    # kf（bench v1 末组截断语义 —— 截断时保相关性序，不按 created 丢头部证据）。
    if n_groups == 1:
        sid0 = next(iter(groups))
        members = groups[sid0]
        room = min(kf, len(members))
        seq = _in_session_order(members) if room == len(members) else members
        return list(seq[:room])

    # ---- ② cap 与会话排序 ----------------------------------------------
    cap = max(2, math.ceil(kf / min(n_groups, 4)))
    order = order_sessions(groups)
    ordered = {sid: _in_session_order(groups[sid]) for sid in order}
    taken: Dict[str, int] = {sid: 0 for sid in order}

    # ---- ③ 轮转限槽填充 --------------------------------------------------
    results: List[Dict[str, Any]] = []
    while len(results) < kf:
        got_this_round = 0
        for sid in order:            # 每轮按会话序遍历未取尽会话
            if len(results) >= kf:
                break
            remaining = len(ordered[sid]) - taken[sid]
            if remaining <= 0:
                continue             # 该会话已取尽
            room = min(cap, kf - len(results), remaining)
            results.extend(ordered[sid][taken[sid]:taken[sid] + room])
            taken[sid] += room
            got_this_round += room
        if got_this_round == 0:      # 全部会话取尽 ⇒ 防死循环退出
            break
    return results
