"""常驻层自动分级班车（core tiering）—— 提名 / 自动升 / 压力降 三条规则。

调度**不在本文件**：`run_tiering()` 只跑一轮、纯同步、无线程无定时器；
每天的 cron 由 `scripts/tiering_cron.py` 发起（挂 cron 是运维接线的事，本模块不碰）。

## 默认关死

`tiering.enabled` **缺省 false**，缺这一节 / `enabled=false` ⇒ `run_tiering()`
第一行就返回 `{"skipped": "disabled"}`，**一条都不写**（连状态文件都不碰）。
上线 ≠ 机制启动：观察期用 `--dry`（`enabled=true` + dry）人肉跑几天，
看清 stats 再由人在设置弹框里开总开关。这是本模块的第一条红线。

## 命中数据为什么对全库一视同仁（别误以为要按 agent 分域）

「升提名只统计非 primary 可检索域」这个问题**不成立**，本模块也不按 agent 分域。
提名对全库一视同仁，「别把我的手写常驻记忆降掉」这件事由 `is_explicit_core()`
豁免判据挡（见下），而不是靠分域。

## 三条规则

1. **升提名**：检索层条目（非 `core`、非已带 `core_candidate`）在
   `promote_nominate.window_days` 内命中 ≥ `promote_nominate.nominate_min_hits`
   （默认 3000）⇒ 打 `core_candidate` + `tier:auto-hot:<提名日>`（reason 写进
   tags，审核页一眼看出是哪来的申请）。**不新造表**：复用既有候选审核队列。
   阈值取 3000 是口语碎片凭高频检索打点也能进的现实压力 —— 现流量下基本
   等于关死本轨，但核心层手动 promote 端点不受影响（人批走另一条路）。
   **孤儿命中不进提名**：条目已删、命中事件还留着的，提名时静默跳过，
   **不计 failed**（否则次日班车无谓地红）。存在性判据复用
   `get_fragments_batch`（三后端语义一致：缺失的 key 不出现在结果里）。
2. **自动审核通过 / 驳回（替换旧 auto_promote）**：候选自提名日起满
   `promote_auto.review_window_days` 天（默认 7），评估**自提名日起累计命中**
   ≥ `promote_auto.promote_approve_hits`（默认 5000）⇒
   **自动打 core**（与手动 promote 同一存储路径 `_with_core`+`_apply`，加
   `tier:auto-promoted` 痕迹）；不足 ⇒ **自动驳回**：摘 `core_candidate`、
   保留 `tier:auto-hot:<提名日>` 历史戳、加 `tier:auto-rejected:<驳回日>`
   短戳，条目留检索层。未满窗的候选**不动**（人也可手动先批/驳）。
   **命中窗口的锚点是提名日**（`hits_stats(since=提名日)`），不是
   「现在减 7 天」的滚动窗 —— 见下「基数与复核口径」；阈值数字不动，
   动的只是**数哪一段**。
   **预算护栏**：自动批准的那一步 `used + len(content) > budget` ⇒ 本轮
   跳过、留在队列里等下一轮 —— 绝不硬塞；驳回不耗预算、不受这条护栏约束。
3. **降级三轨**（全部只**提名** + 进审核队列；只有「强降」是自动动作）：
   * **信号轨**（`_rule_signal_demote`，**不看水位**，本模块新增）：常驻条目的
     `feedback_score` 解析为负（人工点「没用」-2 / 已纠正 -1）⇒ 直接打
     `tier:demote-candidate`。**不受 `explicit_core` 豁免**（豁免只保护
     「自动降级」这个动作，见下）；已带建议标的跳过（幂等）。stats 键
     `signal_nominate`。
   * **压力轨**（`_rule_demote`）：`used/budget ≥ warn_ratio` ⇒ 按「最不活跃先走」提名退居候选
     （`tier:demote-candidate`），降到 `release_ratio` 为止或 `batch_cap` 到顶。
     排序分 = 近 90 天命中数**升序** → `last_hit` 旧 → `updated` 旧。
     （**信号弱化注释**：常驻条目绝大多数命中为 0（它们是被**注入**的，不是靠
     检索召回的），所以「最不活跃」在多数时候退化成「最旧的那条」——
     这是有意的保守：宁可降旧不降新、也不要用一个根本不存在的热度差去排序。）
   * **强降**：占比达 100% 且 `force_at_full` ⇒ 队列里**最尾部的一条**自动 demote。
     保守到只降 1 条：一次只让水位回到可谈判的区间，其余仍走人工审核。
   * **豁免**：`demote_exempt.explicit_core` 命中的条目**只进建议、永不自动降**
     （可被提名、可被人审核掉，但班车不许替人决定）；自动升进来的
     （`tier:auto-promoted`）**不豁免** —— 它是机器放进来的，机器也该能请出去。
     豁免挡的是**自动动作**（强降），不挡**提名**：信号轨对手写条目照样提名
     （见上），否则「这条误导」这句人话在常驻层里没人听得到。

## 常驻层写入口：core 不再直写 + 提名即带基数

1. **任何写入都不直接进 core**：写 `core` 意图 ⇒ 落普通记忆条目 + 打候选标，
   进既有的待审核队列。常驻层从此只有两个入口：**审核页人工批准**、
   **候选满观察期自动通过**。
   写闸在 `adapters/hermes/provider.py::_apply_write_gate`（本模块只提供
   候选标与提名函数，**判据不在两处各写一份**）：
   * 非 primary 写 core ⇒ 也落 `core_candidate` + 提名日戳（子代理自荐常驻
     与主代理同流程；此前「降级但不打戳」等于**死候选**，班车永远不审它）；
   * primary 写 core ⇒ 也落 `core_candidate` + 提名日戳（**不再直通**）；
   * 人工显式直写（控制台 promote / CoreView / MCP `memory_add` 显式 core）
     ⇒ 仍是直写 —— 那是「人在批」的等价动作，但**只对 primary 生效**
     （MCP 侧按凭据反查的角色判）—— 外部代理带 core 标签进来不许绕审核进常驻。
2. **提名即带基数**（`tiering.nominate_backfill_hits`，默认 3000，0 = 关闭）：
   成为候选的**瞬间**给该 key 补写这么多条**命中事件**（批量 INSERT，
   分块，不逐条）。为什么是「打点」而不是「打个标」：规则二判的是
   **窗口内命中数**（`hits_stats` 数的是事件行数），基数必须是它能数到的东西。
   驳回摘候选标时**基数不回滚** —— 打点是历史事实，不是可撤销的额度。

**基数与复核口径**（**阈值一律不动**）：复核数的是「**自提名日起累计命中**」，窗口锚点是**提名日**
（`hits_stats(since=提名日)`），不是「现在减 7 天」的滚动窗。
为什么必须这样：复核发生在「提名满 7 天」之后，若还数滚动 7 天窗，
提名那刻补的 3000 条基数**早已滑出窗口** ⇒ 基数白补、候选永远攒不到
批准门槛（5000）。改成「提名日→今」后，基数在复核那一刻**仍然计入**，
对历史命中**不封顶**。改的是**数哪一段**，不是「判多热」——
3000/5000/7 天三个数字原封不动。

（此前这里记过「基数滑出窗口、自动批准仍看真实命中」的那个边界，按本节口径取消。）

## 为什么降级建议**不进** `retrieval.exclude_tags`（与晋升候选方向相反）

检索出口默认排除 `core_candidate`（未审的晋升候选会污染注入、还会抢召回），
而 `tier:demote-candidate` 恰恰**不排除**：降级建议存在的意义就是「提醒人这条
常驻在吃预算、建议退位」，藏进排除区它就永远没人看得见 —— 一个没人看得见的
提醒等于没有提醒。两个方向处理不同，是刻意的，不是漏配。

## 写路径纪律

升/降/打标**一律**经既有单条路径（`api/routers/ops.py` 的 `_with_core` /
`_apply`，隐含「写前备份 + 写后回读 + 审计」）：本模块**不自拼 UPDATE SQL**、
不自己开 PG 连接（静态自检把关）。层次上 `core` 反向 `import api` 看着别扭，
但在这里让「打标签的语义只有一份」比层次洁癖重要 —— 那是防漂移的唯一办法。
（`api.routers.ops` 也不 import 本模块的写路径，只用它的**配置 schema**，
没有环。）"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("keepsake.core.tiering")

# --------------------------------------------------------------------------
# 标签与阈值常量
# --------------------------------------------------------------------------

#: 常驻标签（与 `adapters/hermes/provider.py::_CORE_TAG`、`api/routers/core.py`
#: 同名字面量）。三处任一改动都必须三处一起改，否则「打上了但注入排不掉」。
CORE_TAG = "core"

#: 晋升候选标（与 `provider.CORE_CANDIDATE_TAG` 同名）：子代理写 core 被降级后的
#: 待审层，**复用既有候选审核队列**，本模块不新造表。
CANDIDATE_TAG = "core_candidate"

#: 退居建议标（压力轨提名）。**刻意不是 `core_candidate`** —— 那是晋升方向的
#: 徽标，混进同一个队列会让审核页分不清「批准=升常驻」还是「批准=降常驻」。
DEMOTE_CANDIDATE_TAG = "tier:demote-candidate"

#: 为什么要日期：规则二判「自提名日满 review_window_days」，而打标签**不动**条目时间戳
#: （`update_fragment_fields` 不刷 `updated`；PG 侧压根没有 `updated_at` 列）。
#: 没有一个跨后端可读的「打标时刻」，就没有跨后端可比的「挂多久了」。
AUTO_HOT_PREFIX = "tier:auto-hot"

#: 自动升进来的痕迹（压力轨**不豁免**它们，见模块 docstring 规则 3）。
AUTO_PROMOTED_TAG = "tier:auto-promoted"

#: 驳回**不动** `tier:auto-hot:<提名日>` 历史戳（那是哪条提的、什么时候提的）；
#: 这一段只回答「这条被班车驳了、什么时候驳的」，给回看用。
AUTO_REJECTED_PREFIX = "tier:auto-rejected"

#: 冲突证据标前缀，**带 key**：`tier:evid:memory:frag:xxxx`。
#: 谁打的：写侧管线（`core/pipeline.py`）判 UPDATE/DELETE 且目标是常驻条目时 ——
#: 那正是「这条常驻与更新的事实冲突」的一手证据，写侧不该自己封常驻（那是人的
#: 前缀的**唯一定义在这里**，pipeline 反向 import 本常量（G5 单点闸）。
EVID_PREFIX = "tier:evid"

#: （退层≠删除：条目落回普通检索层，仍可检索回流）。提名标沿用
#: `DEMOTE_CANDIDATE_TAG`（同一张审核队列，审核页无需认新徽标）。
#:
#: `AUTO_HOT_PREFIX`（=`tier:auto-hot:<日>`，那是**晋升**提名日戳），结果
#: 「这条什么时候被退层提名」与「这条当年什么时候被提名升常驻」串成一条线 ——
#: `nominated_on()` 按标签顺序返回**第一个**匹配，常驻条目几乎都带一条几个月前的
#: 晋升戳 ⇒ 刚退层提名就被判「已满缓冲」，`auto_execute=true` 时当轮直接摘 core
#: **绕过 14 天缓冲**；只读面板 `/api/v1/core/stale` 则把 22 条正常常驻显示成
#: 「已到期可降」。改用独立前缀后两条时间线互不干扰（晋升链
#: `nominated_on()` 语义一字未动）。
DEMOTE_NOMINATED_PREFIX = "tier:demote-nominated"
AUTO_DEMOTED_PREFIX = "tier:auto-demoted"

#: `core:permanent`（时效降级轨的豁免标）：带它的常驻条目**永不提名、永不
#: 自动退层**——那是人明说「这条钉死在常驻层」的意思。作为 config
#: `core_demote.exempt_tag` 的**缺省值**；改值只改 config，判据在这里。
CORE_PERMANENT_TAG = "core:permanent"

#: `explicit_core` 豁免判据的三个信号（判据本体见 `is_explicit_core`）：
EXEMPT_TAG = "memory"        # Hermes 显式写 core 时 tags 恒含它（provider `_core_write`）
DISTILL_TAG = "auto-distill" # 提炼产物恒含它 ⇒ 非人手写
AGENT_PREFIX = "agent:"

#: 阈值缺省（= config 里 `tiering` 节写不写都一样；见模块 docstring）
#: `promote_nominate.nominate_min_hits` 默认 3000 是用户在带流量验证后定的
#: 严口径 —— 口语碎片高频打点也能进的旧值（5）会污染候选队列。
#: `promote_auto` 现在只两个键（review_window_days=7、promote_approve_hits=5000），
#: 旧 age_days/recent_window_days/recent_min_hits 已不再使用 —— config.json 里
DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "promote_nominate": {"window_days": 7, "nominate_min_hits": 3000},
    "promote_auto": {"review_window_days": 7, "promote_approve_hits": 5000},
    "demote_pressure": {"warn_ratio": 0.90, "release_ratio": 0.80, "force_at_full": True},
    "demote_exempt": {"explicit_core": True},
    "batch_cap": 50,
    # 命中事件条数。默认 3000（与提名阈值同量级）＝「这条至少这么热」；
    # 0 = 关闭（只提名，不补基数）。见模块 docstring「提名即带基数」。
    "nominate_backfill_hits": 3000,
    # 时效降级轨（S10-r2）：常驻条目窗口内命中数 ≤ hit_threshold 且提名满
    # nominated_buffer_days 才真降；auto_execute=false 时只统计待退（默认关）。
    # exempt_tag 命中的条目永不提名（用户明说「这条是常驻」的豁免口径）。
    "demote_stale": {
        "window_days": 90,
        "hit_threshold": 1,
        "nominated_buffer_days": 14,
        "auto_execute": False,
        "exempt_tag": "core:permanent",
    },
}

#: 各值域（校验与回落用同一份，PUT 与读配置两条路径不许各写一套区间）。
#: 上限按口语复活语境评分时打点峰值（单条历史最高 83 次/7d 是历史峰值；
#: 提名阈值 3000/批 5000 给上限 100000，足够未来扩 20 倍仍不撞墙）。
BOUNDS = {
    "window_days": (1, 365, int),
    "nominate_min_hits": (1, 100000, int),
    "review_window_days": (1, 365, int),
    "promote_approve_hits": (1, 100000, int),
    "warn_ratio": (0.01, 1.0, float),
    "release_ratio": (0.0, 1.0, float),
    "batch_cap": (1, 10000, int),
    # 基数条数：下限 **0**（0 = 关闭补基数，是合法取值不是非法值）
    "nominate_backfill_hits": (0, 100000, int),
    # 时效降级轨（S10-r2）：`hit_threshold` 下限 1（0 ⇒ 永远 hits>阈值，轨就死了）
    "hit_threshold": (1, 100000, int),
    "nominated_buffer_days": (1, 365, int),
}

#: 压力轨的排序窗口（命中数 / last_hit 都看这么远）。90 天 = 打点事件的保留期，
#: 超过这个窗口连事件都被 prune 了，再往回看只会读到「更早但已删」的假冷。
PRESSURE_WINDOW_DAYS = 90

#: stats 明细里最多回带多少个 key（够人核账，又不至于把日志撑爆）。
DETAIL_KEYS = 20

#: 规则一要拉多宽的热榜（`hits_stats` 的 limit）。取 batch_cap 的 10 倍：候选层
#: 绝大多数会被「已是 core / 已带候选标」筛掉，10 倍余量够筛完又不至于全表扫。
HOT_SCAN_FACTOR = 10
HOT_SCAN_MIN = 500

#: `hits_stats(keys=…)` 一次最多塞多少个 key（SQLite 的参数上限 999，留一半余量；
#: 超过就分块问，见 `_hits_by_key`）。
HITS_KEY_CHUNK = 400


# --------------------------------------------------------------------------
# 配置：读（容错回落）/ 写（严格拒绝）
# --------------------------------------------------------------------------

def _parse_bool(value: Any, default: bool) -> bool:
    """布尔解析：只认真布尔与 `true/1/yes/on`（大小写不敏感）的字符串。

     **数字不认**（`enabled: 1` 到底是开还是关不该猜），其它一律回落缺省 ——
    对 `enabled` 来说回落就是 `false`，也就是「关」：把一个看不懂的值猜成
    「开」，等于让班车在用户没说要开的时候每天动常驻层。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    return default


def _parse_num(value: Any, name: str, default: Any) -> Any:
    """数值解析 + 值域校验；非法 ⇒ warning + 回落缺省（风格同 `exclude_tags`）。

    **键缺省不走这条路**（`value is None` 静默回落）：「没配」是正常状态，
    为它 warning 一次会让每次读配置都刷一屏噪音，噪音里真正的非法值反而看不见了。
    """
    lo, hi, kind = BOUNDS[name]
    if value is None:
        return default
    if isinstance(value, bool):
        logger.warning("keepsake: tiering.%s=%r 非法，回落 %r", name, value, default)
        return default
    try:
        n = kind(value)
    except (TypeError, ValueError):
        logger.warning("keepsake: tiering.%s=%r 非法，回落 %r", name, value, default)
        return default
    if not (lo <= n <= hi):
        logger.warning("keepsake: tiering.%s=%r 越界(%s~%s)，回落 %r",
                       name, value, lo, hi, default)
        return default
    return n


def _section(raw: Any, name: str) -> Dict[str, Any]:
    """取 `tiering` 的子节；不是 dict 一律当空节（配置坏了不该让班车崩）。"""
    if not isinstance(raw, dict):
        return {}
    sub = raw.get(name)
    return sub if isinstance(sub, dict) else {}


def resolve_tiering(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """从 config dict（整份 config.json）解析出**完整**的 `tiering` 节。

    任何缺失 / 非法值都回落缺省并 warning（风格照 `retrieval.exclude_tags`）：
    配置坏了的代价是「按缺省跑」，不是「班车崩掉」。
    `enabled` 是总开关，**非法值回落 false**（回落成 true 才是事故）。
    """
    raw = _section(config if isinstance(config, dict) else {}, "tiering")
    pn = _section(raw, "promote_nominate")
    pa = _section(raw, "promote_auto")
    dp = _section(raw, "demote_pressure")
    de = _section(raw, "demote_exempt")
    ds = _section(raw, "demote_stale")
    return {
        "enabled": _parse_bool(raw.get("enabled"), DEFAULTS["enabled"]),
        "promote_nominate": {
            "window_days": _parse_num(pn.get("window_days"), "window_days",
                                      DEFAULTS["promote_nominate"]["window_days"]),
            "nominate_min_hits": _parse_num(pn.get("nominate_min_hits"),
                                            "nominate_min_hits",
                                            DEFAULTS["promote_nominate"]["nominate_min_hits"]),
        },
        "promote_auto": {
            "review_window_days": _parse_num(pa.get("review_window_days"),
                                             "review_window_days",
                                             DEFAULTS["promote_auto"]["review_window_days"]),
            "promote_approve_hits": _parse_num(pa.get("promote_approve_hits"),
                                               "promote_approve_hits",
                                               DEFAULTS["promote_auto"]["promote_approve_hits"]),
        },
        "demote_pressure": {
            "warn_ratio": _parse_num(dp.get("warn_ratio"), "warn_ratio",
                                     DEFAULTS["demote_pressure"]["warn_ratio"]),
            "release_ratio": _parse_num(dp.get("release_ratio"), "release_ratio",
                                        DEFAULTS["demote_pressure"]["release_ratio"]),
            "force_at_full": _parse_bool(dp.get("force_at_full"),
                                         DEFAULTS["demote_pressure"]["force_at_full"]),
        },
        "demote_exempt": {
            "explicit_core": _parse_bool(de.get("explicit_core"),
                                         DEFAULTS["demote_exempt"]["explicit_core"]),
        },
        "demote_stale": {
            "window_days": _parse_num(ds.get("window_days"), "window_days",
                                      DEFAULTS["demote_stale"]["window_days"]),
            "hit_threshold": _parse_num(ds.get("hit_threshold"), "hit_threshold",
                                        DEFAULTS["demote_stale"]["hit_threshold"]),
            "nominated_buffer_days": _parse_num(ds.get("nominated_buffer_days"),
                                                "nominated_buffer_days",
                                                DEFAULTS["demote_stale"]["nominated_buffer_days"]),
            "auto_execute": _parse_bool(ds.get("auto_execute"),
                                        DEFAULTS["demote_stale"]["auto_execute"]),
            # 豁免标签是字面量（进 tags 匹配），不是数值：非 str ⇒ 回落缺省。
            "exempt_tag": (ds.get("exempt_tag")
                           if isinstance(ds.get("exempt_tag"), str) and ds.get("exempt_tag")
                           else DEFAULTS["demote_stale"]["exempt_tag"]),
        },
        "batch_cap": _parse_num(raw.get("batch_cap"), "batch_cap",
                                DEFAULTS["batch_cap"]),
        "nominate_backfill_hits": _parse_num(raw.get("nominate_backfill_hits"),
                                             "nominate_backfill_hits",
                                             DEFAULTS["nominate_backfill_hits"]),
    }


def validate_tiering(payload: Any) -> Dict[str, Any]:
    """`PUT /api/v1/settings/tiering` 的**严格**校验：非法 ⇒ `ValueError`。

    与 `resolve_tiering` 的容错回落是两层、不是两套判据：
    * 手改 config.json（人肉写错）→ 回落缺省 + warning，班车照跑；
    * 走控制台端点（机器提交）→ **400 拒绝**，不许把半截阈值写进配置。
    未知键一律拒收：写进去就是一条没人读、还会在下回合被规范化悄悄吃掉的垃圾。
    """
    if not isinstance(payload, dict):
        raise ValueError("tiering 必须是 JSON 对象")
    unknown = set(payload) - set(DEFAULTS)
    if unknown:
        raise ValueError(f"未知键：{sorted(unknown)}（允许：{sorted(DEFAULTS)}）")
    out = resolve_tiering({"tiering": payload})
    # 回落过的值就是非法值：逐键比一遍，命中即拒
    def _walk(flat: Dict[str, Any], given: Dict[str, Any]) -> None:
        for name, value in flat.items():
            raw = given.get(name, "<缺省>")
            if isinstance(value, dict):
                _walk(value, raw if isinstance(raw, dict) else {})
            elif raw != "<缺省>" and raw != value:
                raise ValueError(f"{name}={raw!r} 非法或越界")
    _walk(out, payload)
    for name in ("promote_nominate", "promote_auto", "demote_pressure",
                 "demote_exempt", "demote_stale"):
        if name in payload and not isinstance(payload[name], dict):
            raise ValueError(f"{name} 必须是 JSON 对象")
    if out["demote_pressure"]["release_ratio"] > out["demote_pressure"]["warn_ratio"]:
        raise ValueError("release_ratio 不得大于 warn_ratio（降级水位高于告警水位 ⇒ 永远降不动）")
    return out


# --------------------------------------------------------------------------
# 豁免判据（钉死的可判据）
# --------------------------------------------------------------------------

def tag_list(tags: Any) -> List[str]:
    """逗号串 → 标签数组（去空白、丢空项）。与 ops._tag_list / 前端 splitTags 同口径。"""
    return [t.strip() for t in str(tags or "").split(",") if t.strip()]


def is_explicit_core(tags: Any, *, exempt: bool = True) -> bool:
    """判据（三个条件全中才算，写死在这里 + 单测双向钉）：
      1. tags 里有**完整标签** `memory` —— Hermes `memory` 工具写 core 时 tags 恒为
         `core,{target}`，target 缺省就是 `memory`（provider `_core_write`）；
      2. **不含** `auto-distill` —— 自动提炼产物恒带这个标（有则说明是机器写的）；
      3. **不含** `agent:` 前缀标签 —— 那是子代理的第三方域声明。

    反面（MCP add、控制台新增/导入带 promote）**不豁免**：它们写的 tags 里没有
    `memory` 标 —— 机器写进来的东西就该能被机器请出去，只有「人自己写的」才享有
    豁免。`exempt=False` 时整条豁免关掉（配置项本身可关）。"""
    if not exempt:
        return False
    ts = tag_list(tags)
    return EXEMPT_TAG in ts and DISTILL_TAG not in ts and not any(
        t.startswith(AGENT_PREFIX) for t in ts)


# --------------------------------------------------------------------------
# 小工具：时间 / 标签串 / 状态文件
# --------------------------------------------------------------------------

def _now_dt(now: Any = None) -> datetime:
    """本轮的「现在」。**所有 age / 窗口判据都吃这个参数**（别去 monkeypatch 时钟造 flaky）。"""
    if isinstance(now, datetime):
        return now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def _parse_ts(value: Any) -> Optional[datetime]:
    """ISO8601 时刻 → datetime（UTC）；解析不出来返回 None（不是 0 时刻）。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _row_time(row: Dict[str, Any]) -> Optional[datetime]:
    """条目时间戳（`updated_at` → `updated` → `created`，各后端字段名不同）。"""
    for field in ("updated_at", "updated", "created"):
        dt = _parse_ts(row.get(field))
        if dt:
            return dt
    return None


def _drop_tag(tags: List[str], tag: str) -> List[str]:
    return [t for t in tags if t != tag]


def _add_tag(tags: List[str], tag: str) -> List[str]:
    return tags if tag in tags else tags + [tag]


def nominated_on(row: Dict[str, Any]) -> Optional[datetime]:
    """**晋升**链的提名时刻：所有 `tier:auto-hot:<日期>` 戳里的**最新日期**；没有则 None。

     只服务 `promote_nominate` / `promote_auto` 两条链。时效降级轨的提名时刻
    走 `stale_nominated_on()`（前缀 `tier:demote-nominated`）—— 两者语义不同，
    共用一个前缀会让「几个月前被提名升常驻」被读成「刚被提名退层」。

    取 **max** 而非首个：提名写标只追加新日期、不清旧戳（12-19 实弹事故
    `memory:frag:9302cda20415` 实证），按 tag 序取首个会把「驳回后再提名」
    的钟锚在**首次**提名日 ⇒ 观察期归零、当日即批。用户 12-19 定案口径 =
    「再提名日起重新数满 7 天」（10-18 拍板原文的落地）。命中锚点
    `_hits_since_nomination` 随本函数走，自动同址。"""
    latest: Optional[datetime] = None
    for t in tag_list(row.get("tags")):
        if t.startswith(AUTO_HOT_PREFIX + ":"):
            day = _parse_ts(t.rsplit(":", 1)[-1] + "T00:00:00+00:00")
            if day and (latest is None or day > latest):
                latest = day
    return latest


def stale_nominated_on(row: Dict[str, Any]) -> Optional[datetime]:
    """**时效降级轨**的提名时刻：`tier:demote-nominated:<日期>`；没有则 None。

    没有这一戳的条目（含只有晋升戳 `tier:auto-hot:*` 的常规常驻条目、以及
    被压力轨/信号轨打了候选标的人肉队列）在本轨里一律算「未提名」——"""
    for t in tag_list(row.get("tags")):
        if t.startswith(DEMOTE_NOMINATED_PREFIX + ":"):
            day = _parse_ts(t.rsplit(":", 1)[-1] + "T00:00:00+00:00")
            if day:
                return day
    return None


def stale_eligible(row: Dict[str, Any], *, now: datetime, window: timedelta,
                   hits: int, threshold: int, exempt_tag: str = "") -> bool:
    """**时效轨的资格判据单点**：这条常驻条目此刻算不算「冷到该提名」。

    三个条件全中才算（与 `_rule_core_stale_demote` 同一份判据，面板
    `/api/v1/core/stale` 直接调它 —— 两处各写一遍迟早一套显示「已到期可降」、
    另一套班车根本不提名，出过这种假信号）：

    1. 没被 `exempt_tag`（缺省 `core:permanent`）豁免；
    2. **挂常驻满一个窗口**（`_row_time` 起算）：新入常驻的条目天然 0 命中，
       只看命中数会把刚上来的热条目当冷条提名；
    3. 窗口命中数 `≤ threshold`。

    时间戳解析不出来 ⇒ 判不满窗（宁可漏不可错）。"""
    tags = tag_list(row.get("tags"))
    if exempt_tag and exempt_tag in tags:
        return False
    row_ts = _row_time(row)
    if row_ts is None or (now - row_ts) < window:
        return False
    return int(hits or 0) <= int(threshold)


def feedback_of(row: Dict[str, Any]) -> float:
    """`feedback_score`（**文本列**）→ 数值；解析不出来一律当 **0**，不是负。

    文本列的脏形态是常态：空串 / NULL / `'-2'`（人工负反馈）/ `'-1'`（已纠正）/
    `'−2'`（U+2212 减号，人手输的）等。判据是「**确实解析出负数**」才算负反馈：
    把读不懂的值猜成负反馈会凭空提名一批常驻条目（误伤），漏判只少一个建议 ——
    这个方向上宁可漏、不误伤。
    """
    raw = str((row or {}).get("feedback_score") or "").strip()
    if not raw:
        return 0.0
    text = raw.replace("−", "-").replace("﹣", "-").replace("－", "-").replace(" ", "")
    try:
        return float(text)
    except ValueError:
        return 0.0


def _age_days(row: Dict[str, Any], now: datetime) -> float:
    """挂了候选标的天数。

    有提名日标就用它；**没有的（老数据 / 收紧前子代理打的 `core_candidate`）回落到
    条目的 `updated_at`/`created`** —— 与条目同生共死，判据偏保守（老条目算挂得久），
    但绝不因此崩掉或当成刚挂上（那会让老候选第二天集体自动升）。
    """
    since = nominated_on(row) or _row_time(row)
    return (now - since).total_seconds() / 86400.0 if since else -1.0


def state_path() -> Path:
    """班车状态文件（`GET /api/v1/tiering/status` 的 `last_run` / `last_stats` 来源）。

    env `KEEPSAKE_TIERING_STATE` 可改路径；缺省 `~/.keepsake/tiering_last.json`。
    """
    env = (os.environ.get("KEEPSAKE_TIERING_STATE") or "").strip()
    return Path(env).expanduser() if env else Path.home() / ".keepsake" / "tiering_last.json"


def write_state(payload: Dict[str, Any]) -> str:
    """落本轮 stats 状态。**写不成不算失败**（记忆数据没动，只是一行遥测丢了）。"""
    path = state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    except OSError as e:      # noqa: PERF203 —— 一条 warning，不许因遥测中止班车
        logger.warning("keepsake: tiering 状态文件写失败 %s: %s", path, e)
        return ""
    return str(path)


def read_state() -> Dict[str, Any]:
    """读状态文件；没有 / 坏 JSON ⇒ `{}`（看板显示「还没跑过」，不是报错）。"""
    try:
        raw = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _hits_since_nomination(storage: Any, rows: List[Dict[str, Any]]) -> Dict[str, int]:
    """每条候选「**自提名日起**累计命中」→ `{key: hits}`。

    * 复核发生在「提名满 review_window_days」之后，若还数滚动 7 天窗，
      提名那刻补的基数（`tiering.nominate_backfill_hits`，默认 3000 条）
      早已滑出窗口 ⇒ 基数白补，候选永远攒不到批准门槛；
    * 改成「提名日→今」⇒ 基数在复核那一刻**仍然计入**，
      阈值数字（3000/5000/7 天）一个不动，改的只是**数哪一段**；
    * 「对历史命中不封顶」：窗口不设上限，名义上从提名日至今都算数。

    实现按**提名日分组**发查询（提名日戳是日期粒度，组数很少），
    每组一次 `hits_stats(since=提名日)` —— 锚点是**绝对时刻**，
    不受「挂钟 vs 注入的 now」的漂移影响（滚动窗做不到这点）。

    没有提名日戳的（老数据 / 收紧前子代理降级落的候选）⇒ 不在本函数里算数，
    调用方按「仍待审」处理（它们本来也不该被自动批）。"""
    groups: Dict[datetime, List[str]] = {}
    for row in rows:
        key = str(row.get("key") or "")
        nominated = nominated_on(row)
        if not key or nominated is None:
            continue
        groups.setdefault(nominated, []).append(key)
    hits: Dict[str, int] = {}
    for nominated, group in groups.items():
        got, _ = _hits_by_key(storage, group, since=nominated)
        hits.update(got)
    return hits


def candidates_progress(
    storage: Any,
    keys: List[str],
    *,
    t: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """一批候选「离批准还差什么」→ 审核页用（**只读，一个字段都不写**）。

     数法必须与班车**完全同一份实现**：自动提名的候选走
    `_hits_since_nomination()`（窗口锚在提名日，含提名时补的基数），
    人工/子代理提名（无 `tier:auto-hot:` 戳）走滚动窗，并且**不给窗口与百分比** ——
    它们本来就不参与自动复核，编个进度等于骗人。

    `now` 可注入（缺省取当前时刻）：与规则一「窗口锚点接上注入 now」同口径，
    否则跨午夜的用例在测试里永远对不上。

    返回：`{approve_hits, review_window_days, enabled, items:[…]}`，
    items 每项只有 key 与数字/日期，**不含正文**（审核页已经有正文，这个端点是遥测）。

    `verdict`（班车到点会怎么处理）：

    * `waiting`  —— 未满观察窗，班车现在不动它；
    * `approve` —— 已到窗且命中 ≥ 阈值 ⇒ 下一班会自动打 core；
    * `reject`  —— 已到窗且命中 < 阈值 ⇒ 下一班会自动驳回（摘候选标，留检索层）；
    * `manual`  —— 无提名日戳，只能人批。"""
    cfg = t or resolve_tiering()
    pa = cfg.get("promote_auto") or {}
    approve_hits = int(pa.get("promote_approve_hits") or DEFAULTS["promote_auto"]["promote_approve_hits"])
    review_days = int(pa.get("review_window_days") or DEFAULTS["promote_auto"]["review_window_days"])
    nom_window = int((cfg.get("promote_nominate") or {}).get("window_days")
                     or DEFAULTS["promote_nominate"]["window_days"])
    moment = now or datetime.now(timezone.utc)

    wanted = [str(k) for k in (keys or []) if str(k).strip()]
    rows_map = storage.get_fragments_batch(wanted) if wanted else {}
    rows: List[Dict[str, Any]] = []
    for key in wanted:
        row = rows_map.get(key)
        if not row:
            continue                      # 已删的碎片：命中事件可能还在，但条目没了
        if CANDIDATE_TAG not in tag_list(row.get("tags")):
            continue                      # 已经不是候选（批过/驳过/被摘标），不报进度
        row = dict(row)
        row.setdefault("key", key)
        rows.append(row)

    auto_rows = [r for r in rows if nominated_on(r) is not None]
    hits: Dict[str, int] = dict(_hits_since_nomination(storage, auto_rows))
    manual_keys = [str(r.get("key")) for r in rows if nominated_on(r) is None]
    if manual_keys:
        # 此前漏传 ⇒ manual 分支数的是真实钟滚动窗，now 注入只保护了 auto 分支。
        # 后果=测试按固定 NOW 写，跨过「NOW+窗口」那一刻起必红且永久红（生产上
        # now=None ⇒ moment=真实 UTC now，语义与改前逐字相同，零行为变化）。
        got, _ = _hits_by_key(storage, manual_keys, window_days=nom_window,
                              since=moment - timedelta(days=nom_window))
        hits.update(got)

    items: List[Dict[str, Any]] = []
    for r in rows:
        key = str(r.get("key"))
        nominated = nominated_on(r)
        got = int(hits.get(key) or 0)
        if nominated is None:
            items.append({"key": key, "source": "manual", "hits": got,
                          "window_days": nom_window, "nominated_at": "", "review_at": "",
                          "due": False, "pct": None, "gap": None, "verdict": "manual"})
            continue
        review_at = nominated + timedelta(days=review_days)
        due = moment >= review_at
        verdict = ("approve" if got >= approve_hits else "reject") if due else "waiting"
        items.append({
            "key": key, "source": "auto", "hits": got,
            "window_days": None, "nominated_at": nominated.strftime("%Y-%m-%d"),
            "review_at": review_at.strftime("%Y-%m-%d"), "due": due,
            "pct": round(min(1.0, got / approve_hits), 4) if approve_hits else None,
            "gap": max(0, approve_hits - got), "verdict": verdict,
        })
    return {"approve_hits": approve_hits, "review_window_days": review_days,
            "enabled": bool(cfg.get("enabled")), "items": items}


def _hits_by_key(storage: Any, keys: List[str], window_days: Optional[int] = None,
                 since: Optional[datetime] = None) -> Tuple[Dict[str, int], Dict[str, str]]:
    """一批 key 的窗口命中数 / 最近命中时刻 → `({key: hits}, {key: last_hit})`。

     **分块问存储层**：三个后端的 `hits_stats(keys=...)` 都把 keys 摊成一条
    `IN (?,?,…)`，而 SQLite 的参数上限是 999（PG 同理有上限）。一次把上千个
    常驻条目的 key 丢过去 ⇒ 查询直接炸 ⇒ 班车一整个跑不起来。常驻层上百条时
    平时不炸，正是「平时没事、攒够就整轮挂掉」的那种坏，所以这里固定分块。

    `since`（绝对时刻）= 窗口锚点，给了就从那一刻起算（`window_days` 作废）；
    不给才是「现在减 window_days」的滚动窗（规则一提名、降级排序用滚动窗）。"""
    hits: Dict[str, int] = {}
    last_hit: Dict[str, str] = {}
    uniq = [k for k in dict.fromkeys(keys) if k]
    for i in range(0, len(uniq), HITS_KEY_CHUNK):
        kwargs: Dict[str, Any] = {"keys": uniq[i:i + HITS_KEY_CHUNK],
                                  "limit": HITS_KEY_CHUNK}
        if since is not None:
            kwargs["since"] = since
        else:
            kwargs["window_days"] = int(window_days or 0)
        rows = storage.hits_stats(**kwargs) or []
        for row in rows:
            key = str(row.get("key") or "")
            if key:
                hits[key] = int(row.get("hits") or 0)
                last_hit[key] = str(row.get("last_hit") or "")
    return hits, last_hit


# --------------------------------------------------------------------------
# 候选标 / 提名基数（写闸与班车共用的两个原语）
#
# 为什么放这里而不是各写一份：候选标签的字面量（`core_candidate`）与
# `tier:auto-hot:<提名日>` 的格式**只有一份定义**，写闸（provider）与
# 班车（本模块）都必须用同一份 —— 两处各写一遍，迟早出现「一边打了标、
# 另一边按另一个名字找」的漂移（打上了但审核页看不见）。
# --------------------------------------------------------------------------

def candidate_tags(tags: Any, now: Optional[datetime] = None) -> str:
    """候选标签形态：`core` → `core_candidate`；给了 `now` 就补提名日戳。

    * 给了 `now` ⇒ 追加 `tier:auto-hot:<提名日>`（规则二判「挂多久了」与
      审核页显示「哪来的申请」都靠这个戳）—— **primary 与子代理都走这一支**
    * `now=None` ⇒ **只换标签不补戳**（不提名 ⇒ 班车规则二不去自动审它；
      保留这个口子给「只是打个候选标、没打算提名」的调用方）。

    其余标签原样保留、顺序不变（只把 `core` 那一项换掉）。"""
    parts = [t.strip() for t in str(tags or "").split(",") if t.strip()]
    kept = [CANDIDATE_TAG if t == CORE_TAG else t for t in parts]
    if CANDIDATE_TAG not in kept:
        kept.append(CANDIDATE_TAG)
    if now is not None:
        stamp = f"{AUTO_HOT_PREFIX}:{now:%Y-%m-%d}"
        if stamp not in kept:
            kept.append(stamp)
    return ",".join(kept)


def backfill_nominate_hits(storage: Any, key: str, count: int) -> int:
    """提名基数：给 `key` 补 `count` 条命中事件，返回实际写入条数。

     **批量写，不逐条 insert**：`storage.record_hits_repeat` 一次落
    N 行（PG 走多行 INSERT 并按参数上限分块，SQLite 同款）。逐条 insert 3000 次 = 3000 次往返，班车一轮 50 条提名
    就是 15 万次往返 —— 那不是「慢」，那是把定时任务变成事故。

    **fail-open**：后端不可达 / 未实现该原语 ⇒ warning + 返回 0，
    绝不把「补基数失败」升级成「提名失败」（提名已经落库了，基数是附属品）。"""
    try:
        n = int(count or 0)
    except (TypeError, ValueError):
        n = 0
    if n <= 0 or not key:
        return 0
    try:
        return int(storage.record_hits_repeat(key, n) or 0)
    except Exception as e:      # noqa: BLE001 —— 附属品失败不许掀翻主流程
        logger.warning("keepsake: 提名基数回填失败（忽略，key=%s）: %s: %s",
                       key, type(e).__name__, e)
        return 0


# --------------------------------------------------------------------------
# 写路径：全部复用 api/routers/ops.py 的单条路径（隐含备份 + 回读 + 审计）
# --------------------------------------------------------------------------

def _write_tags(storage: Any, key: str, tags: str, action: str) -> None:
    """打标签（提名 / 摘标）：`ops._apply` —— 局部字段写 + 写后回读校验 + 审计。

    延迟 import：层次上是 `core` 反向引用 `api`（见模块 docstring 末段），
    延迟引用还顺带保证了 `api.routers.ops` ↔ 本模块之间**没有 import 环**。
    """
    from keepsake.api.routers.ops import _apply

    _apply(storage, key, {"tags": tags}, action)


def _promote(storage: Any, key: str, action: str, extra: List[str],
             drop: List[str]) -> None:
    """升常驻 = 单条 promote 的**存储路径**（`_with_core` + `_apply`）。

    与界面批准 `POST /api/v1/core/{key}/promote` 逐条同款：同标签口径
    （`core` 放最前）、同备份、同写后回读。`extra`/`drop` 是分级附带的痕迹
    （`tier:auto-promoted` / 摘 `core_candidate`）—— 合成一次写，不做两趟。
    """
    from keepsake.api import audit
    from keepsake.api.routers.ops import _apply, _with_core

    row = storage.get_fragment(key) or {}
    tags = tag_list(_with_core(row.get("tags"), True))
    for t in drop:
        tags = _drop_tag(tags, t)
    for t in extra:
        tags = _add_tag(tags, t)
    audit.backup_fragment(key, row)      # 备份写不成功 ⇒ 抛，整条不做
    _apply(storage, key, {"tags": ",".join(tags)}, action)


def _demote(storage: Any, key: str, action: str, extra: List[str],
            drop: List[str]) -> None:
    """降常驻 = 单条 demote 的存储路径（`_with_core(tags, False)` + `_apply`）。"""
    from keepsake.api import audit
    from keepsake.api.routers.ops import _apply, _with_core

    row = storage.get_fragment(key) or {}
    tags = tag_list(_with_core(row.get("tags"), False))
    for t in drop:
        tags = _drop_tag(tags, t)
    for t in extra:
        tags = _add_tag(tags, t)
    audit.backup_fragment(key, row)
    _apply(storage, key, {"tags": ",".join(tags)}, action)


# --------------------------------------------------------------------------
# 规则一：升提名
# --------------------------------------------------------------------------

def _rule_nominate(storage: Any, t: Dict[str, Any], now: datetime, *,
                   dry_run: bool, stats: Dict[str, Any]) -> None:
    """窗口内够热 ⇒ 打候选标（进既有审核队列，不直接升常驻）。

     **孤儿命中（条目已删、命中残留）静默跳过**：不进提名、不计 failed
    （三后端同一入口 ⇒ 一处改好；判据见 `get_fragments_batch` 的契约）。"""
    cfg = t["promote_nominate"]
    cap = t["batch_cap"]
    backfill = int(t.get("nominate_backfill_hits") or 0)
    limit = max(HOT_SCAN_MIN, cap * HOT_SCAN_FACTOR)
# **窗口锚点必须吃注入的 `now`**（规则一同规则二；漏接 = 测试红 +
    # 未来可注入时钟做回填/对照实验时静默失真）：`since` 给了就从那一刻起算，
    # `window_days` 作废（见 StorageBase.hits_stats）。不传 `since` ⇒ 三后端
    # 内部退回「真挂钟减 window_days」，注入时钟形同虚设（生产语义不变：
    # 生产 now_dt 就是真挂钟，窗口起点与现状等价 —— 只差「挂钟读在调用前
    # 一点」那几微秒）。
    since = now - timedelta(days=int(cfg["window_days"]))
    hot = storage.hits_stats(window_days=cfg["window_days"],
                             min_hits=cfg["nominate_min_hits"],
                             keys=None, limit=limit, since=since) or []
    keys = [str(r.get("key") or "") for r in hot if r.get("key")]
    rows = storage.get_fragments_batch(keys) if keys else {}
    if keys and not rows:
# 整批读回来一条都没有 ⇒ 更像**后端读失败**（Redis 侧
        # `get_fragments_batch` 失败只打 warning 并返回空 dict），不是
        # 「所有 key 都是孤儿」⇒ 留一条痕迹，免得班车安安静静一条不提名。
        logger.warning("keepsake: 提名候选批量读回空（%d 个 key）—— 可能后端读失败，"
                       "本轮按孤儿命中跳过", len(keys))
    picked: List[str] = []
    skipped_candidate = 0
    orphaned = 0
    backed_up = 0
    for key in keys:
        row = rows.get(key)
        if row is None:
            #   **静默跳过**：不进提名、**不计 failed**（否则次日班车无谓地红）。
            #   存在性判据用 `get_fragments_batch` 的同一份读（契约：缺失的 key
            #   不出现在结果里）⇒ PG / SQLite 两个后端一处改好。
            #   数据层已清过 3312 条孤儿命中，本条防的是**未来**「删条目 →
            #   命中残留 → 次日班车红」重现。
            orphaned += 1
            continue
        tags = tag_list(row.get("tags"))
        if CORE_TAG in tags or CANDIDATE_TAG in tags:
            skipped_candidate += 1
            continue
        if len(picked) >= cap:
            break
        picked.append(key)
        if not dry_run:
            new_tags = ",".join(_add_tag(tags, CANDIDATE_TAG) + [
                f"{AUTO_HOT_PREFIX}:{now:%Y-%m-%d}"])
            try:
                _write_tags(storage, key, new_tags, "tiering.nominate")
            except Exception as e:      # noqa: BLE001 —— 单条失败不中断整轮
                picked.pop()
                stats["failed"].append({"rule": "nominate", "key": key,
                                        "reason": type(e).__name__})
                continue
            # 没进候选队列的条目不该凭空多出 3000 次召回。
            if backfill > 0:
                backed_up += backfill_nominate_hits(storage, key, backfill)
    stats["nominate"] = {"count": len(picked), "keys": picked[:DETAIL_KEYS],
                         "already": skipped_candidate, "window_days": cfg["window_days"],
                         "nominate_min_hits": cfg["nominate_min_hits"],
                         "backfill_hits": backfill, "backfilled": backed_up,
                         "orphaned": orphaned,
                         "dry_run": dry_run}


# --------------------------------------------------------------------------
# 规则二：自动审核通过 / 驳回（替换旧 auto_promote）
# --------------------------------------------------------------------------

def _rule_auto_review(storage: Any, t: Dict[str, Any], now: datetime, *,
                      budget_total: int, used: int, dry_run: bool,
                      stats: Dict[str, Any]) -> int:
    """候选自提名日起满 review_window_days ⇒ **自动审核**（批 / 驳 二选一）。

    * **自提名日起累计命中** ≥ `promote_approve_hits` ⇒ 自动打 core
      （走手动 promote 同一条存储路径：`_with_core` + `_apply` + 加
      `tier:auto-promoted`），与规则三的「机器放进来的不豁免」天然兼容）；
       命中口径的窗口锚点是**提名日**（`_hits_since_nomination`），
      不是「现在减 review_window_days」—— 基数（提名瞬间补的那 3000 条）
      在复核那一刻**仍然计入**；
    * 不足 ⇒ 自动驳回：摘 `core_candidate`、保留 `tier:auto-hot:<提名日>`
      历史戳、加 `tier:auto-rejected:<驳回日>`，**条目留检索层**（不进降级队列、
      不打 `tier:demote-candidate`）—— 驳回与降级是两件事；
    * 未满窗的候选**不动**（人可手动先批/驳；本轮也不计入 approved/rejected，
      计入 still_pending）。

    返回本轮因自动批准产生的占用字符数（驳回不增占用，故不入 used）。"""
    cfg = t["promote_auto"]
    review_days = int(cfg["review_window_days"])
    approve_hits = int(cfg["promote_approve_hits"])
    rows = [r for r in storage.list_by_tag(CANDIDATE_TAG) or [] if r.get("key")]
    recent = _hits_since_nomination(storage, rows)
    used_now = used
    approved: List[str] = []
    rejected: List[str] = []
    pending: List[str] = []
    held: List[str] = []
    for row in rows:
        key = str(row["key"])
        nominated_dt = nominated_on(row)
        if nominated_dt is None:
            pending.append(key)
            continue
        age = (now - nominated_dt).total_seconds() / 86400.0
        if age < review_days:
            pending.append(key)
            continue
        hits = int(recent.get(key, 0))
        if hits >= approve_hits:
            # 批准：预算护栏留给这一分支；驳回不耗预算、不受护栏约束。
            length = len(str(row.get("content") or ""))
            if budget_total > 0 and used_now + length > budget_total:
                held.append(key)        # 留队列，下一轮再试
                continue
            if not dry_run:
                try:
                    _promote(storage, key, "tiering.auto_review_approved",
                             extra=[AUTO_PROMOTED_TAG], drop=[CANDIDATE_TAG])
                except Exception as e:      # noqa: BLE001
                    stats["failed"].append({"rule": "auto_review_approved",
                                            "key": key,
                                            "reason": type(e).__name__})
                    continue
            approved.append(key)
            used_now += length
        else:
            # 驳回：摘 core_candidate + 加 tier:auto-rejected:<驳回日>；
            # tier:auto-hot:<提名日> 不动（哪条提的、什么时候提的历史）。
            current_tags = tag_list(row.get("tags"))
            current_tags = _drop_tag(current_tags, CANDIDATE_TAG)
            new_tags = ",".join(current_tags + [
                f"{AUTO_REJECTED_PREFIX}:{now:%Y-%m-%d}"])
            if not dry_run:
                try:
                    _write_tags(storage, key, new_tags, "tiering.auto_review_rejected")
                except Exception as e:      # noqa: BLE001
                    stats["failed"].append({"rule": "auto_review_rejected",
                                            "key": key,
                                            "reason": type(e).__name__})
                    continue
            rejected.append(key)
    stats["auto_review"] = {
        "approved": approved[:DETAIL_KEYS],
        "approved_count": len(approved),
        "rejected": rejected[:DETAIL_KEYS],
        "rejected_count": len(rejected),
        "still_pending": len(pending),
        "held_for_budget": held[:DETAIL_KEYS],
        "held_count": len(held),
        "review_window_days": review_days,
        "promote_approve_hits": approve_hits,
        "dry_run": dry_run,
    }
    # 旧解析兼容：auto_promote 段保留、停用、count 恒 0（旧看板若按字段读不会崩）。
    stats["auto_promote"] = {
        "count": 0,
        "keys": [],
        "note": "replaced by auto_review",
    }
    return used_now - used


# --------------------------------------------------------------------------
# 规则三：降级（压力轨提名 + 100% 强降 1 条 + 豁免）
# --------------------------------------------------------------------------

def _pressure_order(rows: List[Dict[str, Any]], hits: Dict[str, int],
                    last_hit: Dict[str, str]) -> List[Dict[str, Any]]:
    """「最不活跃先走」排序：近 90 天命中数升序 → last_hit 旧 → updated 旧。

     **命中数这个信号在常驻层是弱化的**（见模块 docstring 规则 3）：常驻条目是被
    **注入**的，不是靠检索召回的，绝大多数长期命中为 0 ⇒ 实际多数轮次由后两个键
    决定顺序。这是刻意的保守：没有真实热度差时，按「旧」总比按「新」安全。

    时间戳**升序**即「越旧越靠前」；解析不出来的记 `-inf`（当作最旧 ——
    没有时间戳的条目不该因为「排不进去」而被判成最新、永远留在常驻里）。"""
    def _ts_key(value: Any) -> float:
        dt = _parse_ts(value)
        return dt.timestamp() if dt else float("-inf")

    return sorted(
        rows,
        key=lambda r: (hits.get(str(r.get("key")), 0),
                       _ts_key(last_hit.get(str(r.get("key")))),
                       _ts_key(_row_time(r)),
                       str(r.get("key"))),
    )


def _rule_signal_demote(storage: Any, t: Dict[str, Any], *, dry_run: bool,
                        stats: Dict[str, Any]) -> None:
    """信号轨（**不看水位**）：常驻条目吃了负反馈 ⇒ 直接提名退居。

    为什么排在压力轨前面：压力轨的排序分（命中 / 时间）在本层是弱信号，常驻条目
    绝大多数命中为 0 ⇒ 实际退化成「按年龄排序」，那是**保命阀**（水位真的顶住了
    才动），不是判据。而「人说过这条没用」是**真信号**：负反馈走的是
    `record_feedback(False)`（-2）/ `correct_fragments`（-1），都是人在点。

    **本轨不受 `demote_exempt.explicit_core` 豁免**（与压力轨/强降的处置刻意
    不同）：豁免保护的是「班车替机器做主、自动降级」；本轨只**提名**一个建议，
    批不批仍然在人手里。若连提名都豁免，用户明确说过「这条误导」也会被班车装作
    没听见 —— 那条豁免就荒谬了。只有 100% 强降那条**自动动作**维持豁免。

    幂等：已带 `DEMOTE_CANDIDATE_TAG` 的跳过（一天只提一次，不刷标签）。"""
    out: Dict[str, Any] = {"count": 0, "keys": [], "already": 0, "dry_run": dry_run}
    stats["signal_nominate"] = out
    rows = [r for r in storage.list_by_tag(CORE_TAG) or [] if r.get("key")]
    if not rows:
        return
    # `list_by_tag` 的列集里**没有** feedback_score（那是「列常驻条目的浏览面」，
    # 加列要动三个后端，不值得）⇒ 批量补一次全字段读（三后端都实现了）。
    try:
        full = storage.get_fragments_batch([str(r["key"]) for r in rows]) or {}
    except Exception as e:      # noqa: BLE001 —— 读不到就一条都不提（宁可漏）
        logger.warning("keepsake: tiering 信号轨读反馈失败 %s: %s", type(e).__name__, e)
        return
    picked: List[str] = []
    for row in rows:
        if len(picked) >= t["batch_cap"]:
            break
        key = str(row["key"])
        tags = tag_list(row.get("tags"))
        if DEMOTE_CANDIDATE_TAG in tags:
            out["already"] += 1
            continue
        if feedback_of(full.get(key) or {}) >= 0:
            continue
        picked.append(key)
        if not dry_run:
            try:
                _write_tags(storage, key,
                            ",".join(_add_tag(tags, DEMOTE_CANDIDATE_TAG)),
                            "tiering.signal_nominate")
            except Exception as e:      # noqa: BLE001 —— 单条失败不中断整轮
                picked.pop()
                stats["failed"].append({"rule": "signal_nominate", "key": key,
                                        "reason": type(e).__name__})
    out["count"] = len(picked)
    out["keys"] = picked[:DETAIL_KEYS]


def _rule_demote(storage: Any, t: Dict[str, Any], *, budget_total: int, used: int,
                 dry_run: bool, stats: Dict[str, Any]) -> None:
    """信号轨（前置，不看水位）+ 压力轨：水位 ≥ warn_ratio ⇒ 按最不活跃提名退居；
    100% 时强降**恰好 1 条**（强降仍享 `explicit_core` 豁免）。"""
    _rule_signal_demote(storage, t, dry_run=dry_run, stats=stats)
    cfg = t["demote_pressure"]
    exempt_on = t["demote_exempt"]["explicit_core"]
    ratio = (used / budget_total) if budget_total > 0 else 0.0
    out: Dict[str, Any] = {"warned": False, "ratio": round(ratio, 4),
                           "nominated": {"count": 0, "keys": []},
                           "forced": {"count": 0, "keys": []},
                           "exempt_held": 0, "dry_run": dry_run}
    stats["demote"] = out
    if budget_total <= 0 or ratio < cfg["warn_ratio"]:
        return

    rows = [r for r in storage.list_by_tag(CORE_TAG) or [] if r.get("key")]
    keys = [str(r["key"]) for r in rows]
    hits, last_hit = _hits_by_key(storage, keys, PRESSURE_WINDOW_DAYS)
    ordered = _pressure_order(rows, hits, last_hit)

    queued = {str(r["key"]): r for r in ordered
              if DEMOTE_CANDIDATE_TAG in tag_list(r.get("tags"))}
    # 待退位队列的预期释放量：已经在队列里的那些（等审核），本轮不再重复提名
    relief = sum(len(str(r.get("content") or "")) for r in queued.values())
    target = used - cfg["release_ratio"] * budget_total
    nominated: List[str] = []
    for row in ordered:
        if len(nominated) >= t["batch_cap"]:
            break
        if relief >= target:
            break
        key = str(row["key"])
        if key in queued or DEMOTE_CANDIDATE_TAG in tag_list(row.get("tags")):
            continue
        if is_explicit_core(row.get("tags"), exempt=exempt_on):
            out["exempt_held"] += 1
        nominated.append(key)
        relief += len(str(row.get("content") or ""))
        if not dry_run:
            tags = _add_tag(tag_list(row.get("tags")), DEMOTE_CANDIDATE_TAG)
            try:
                _write_tags(storage, key, ",".join(tags), "tiering.demote_nominate")
            except Exception as e:      # noqa: BLE001
                nominated.pop()
                relief -= len(str(row.get("content") or ""))
                stats["failed"].append({"rule": "demote_nominate", "key": key,
                                        "reason": type(e).__name__})
    out["warned"] = True
    out["nominated"] = {"count": len(nominated), "keys": nominated[:DETAIL_KEYS],
                        "release_ratio": cfg["release_ratio"], "batch_cap": t["batch_cap"]}

    # 100% 才强降，且**只降 1 条**：从队列尾部往上找第一条不豁免的。
    # 「队列」= 本轮之前已在等的 + 本轮刚提名进去的（它们此刻同样在等人审）——
    # 队列一条都没有时不强降：那等于跳过审核直接动常驻，宁可多占一轮预算。
    queue_keys = set(queued) | set(nominated)
    if ratio >= 1.0 and cfg["force_at_full"]:
        victim = None
        for row in reversed(ordered):
            key = str(row["key"])
            if key not in queue_keys:
                continue
            if is_explicit_core(row.get("tags"), exempt=exempt_on):
                continue
            victim = row
            break
        if victim is not None and not dry_run:
            key = str(victim["key"])
            try:
                _demote(storage, key, "tiering.demote_force",
                        extra=[], drop=[DEMOTE_CANDIDATE_TAG])
                out["forced"] = {"count": 1, "keys": [key]}
            except Exception as e:      # noqa: BLE001
                stats["failed"].append({"rule": "demote_force", "key": key,
                                        "reason": type(e).__name__})


def _rule_core_stale_demote(storage: Any, t: Dict[str, Any], now: datetime, *,
                            dry_run: bool, stats: Dict[str, Any]) -> None:
    """时效降级轨（S10-r2）：常驻条目**窗口内冷到阈值以下** ⇒ 时效到期，提名退居。

    与压力轨的分工：压力轨看**水位**（预算顶住了才动，是保命阀）；本轨看**时效**
    —— 一条常驻挂了很久、窗口内没人检索过，它占着的预算本身就是损耗，不需要等
    水位报警。豁免判据只有一条：`exempt_tag`（缺省 `core:permanent`，用户明说
    「这条永久常驻」）—— 本轨**不受** `demote_exempt.explicit_core` 豁免影响，
    两套豁免口径互不覆盖（explicit_core 挡的是「班车替机器做主」，exempt_tag
    挡的是「用户点名保这条」）。

    两段式（同一张候选队列）：
    * 未提名 且 hits ≤ 阈值 ⇒ 挂 `DEMOTE_CANDIDATE_TAG` + `AUTO_HOT_PREFIX` 日戳
      （审核队列无需认新徽标，提名时长判据单点在 `nominated_on()`）；
    * 已提名满 buffer 且 hits 仍 ≤ 阈值 ⇒ `auto_execute=true` 才真降
      （`_demote`：只摘 core 标不删行，`AUTO_DEMOTED_PREFIX` 日戳留痕）；
      false 只统计待退（pending），批不批仍在人手里。
    hits > 阈值 ⇒ 不提名、不摘标（冷回来了就继续留常驻；已提名的也不摘 ——
    摘标留给人在审核页做，班车不替人翻案）。"""
    cfg = t["demote_stale"]
    out: Dict[str, Any] = {"window_days": int(cfg["window_days"]),
                           "hit_threshold": int(cfg["hit_threshold"]),
                           "buffer_days": int(cfg["nominated_buffer_days"]),
                           "auto_execute": bool(cfg["auto_execute"]),
                           "dry_run": bool(dry_run),
                           "nominated": {"count": 0, "keys": []},
                           "demoted": {"count": 0, "keys": []},
                           "pending": {"count": 0, "keys": []},
                           "exempt": 0}
    stats["demote_stale"] = out
    rows = [r for r in storage.list_by_tag(CORE_TAG) or [] if r.get("key")]
    if not rows:
        return
    rows_by_key = {str(r["key"]): r for r in rows}
    keys = [str(r["key"]) for r in rows]
    by_tag = {str(r["key"]): tag_list(r.get("tags")) for r in rows}
# 「时效」的第二个判据：**挂常驻满一个窗口**（age ≥ window_days）。
    # 新入常驻的条目天然 0 命中，只看命中数会把刚上来的热条目当冷条提名
    # （信号轨用例种 `created=NOW` 的条目就是这么被打中的）—— 时效的含义是
    # 「挂了够久还没人用」，窗口从 `_row_time`（updated_at → created）起算。
    # 时间戳解析不出来 ⇒ 宁可漏不可错：当不满窗跳过。
    window = timedelta(days=int(cfg["window_days"]))
    since = now - window
    hits, _ = _hits_by_key(storage, keys, since=since)
    threshold = int(cfg["hit_threshold"])
    exempt_tag = str(cfg["exempt_tag"] or "")
    buffer_days = int(cfg["nominated_buffer_days"])
    for key in keys:
        try:
            tags = by_tag.get(key) or []
            row = rows_by_key.get(key) or {}
            if exempt_tag and exempt_tag in tags:
                out["exempt"] += 1
                continue
# 资格判据单点 `stale_eligible`（面板 `/api/v1/core/stale` 调同一份）：
            # 挂满窗口 + 未豁免 + 窗口命中≤阈值，三条全中才进本轨。达不到的
            # 一律**原样放着**（不提名也不摘标）——「到期 ≠ 该降」由这条闸负责：
            # 缓冲期满时若窗口内又热回来，这里就先出轨了，走不到降级分支。
            hits_n = int(hits.get(key) or 0)
            if not stale_eligible(row, now=now, window=window, hits=hits_n,
                                  threshold=threshold, exempt_tag=exempt_tag):
                continue
            if not any(t.startswith(DEMOTE_NOMINATED_PREFIX + ":") for t in tags):
                # 第一段：提名（进审核队列；dry 只计数不写标）
                out["nominated"]["keys"].append(key)
                if not dry_run:
                    stamp = f"{DEMOTE_NOMINATED_PREFIX}:{now:%Y-%m-%d}"
                    _write_tags(storage, key,
                                ",".join(_add_tag(_add_tag(tags, DEMOTE_CANDIDATE_TAG),
                                                  stamp)),
                                "tiering.stale_nominate")
                continue
            nominated = stale_nominated_on({"tags": ",".join(tags)})
            if nominated is None:
                # 带候选标但没有可解析的**退层**提名日戳（人肉打标 / 老版误用晋升戳）
                # ⇒ 时长判不出来，宁可漏不可错：只当待提名观察，不动标。
                out["pending"]["keys"].append(key)
                continue
            if (now - nominated).days < buffer_days:
                out["pending"]["keys"].append(key)
                continue
            if not cfg["auto_execute"]:
                out["pending"]["keys"].append(key)
                continue
            # 第二段：真降（_demote 只摘 core 标不删行）
            out["demoted"]["keys"].append(key)
            if not dry_run:
                _demote(storage, key, "tiering.stale_demote",
                        extra=[f"{AUTO_DEMOTED_PREFIX}:{now:%Y-%m-%d}"],
                        drop=[DEMOTE_CANDIDATE_TAG])
        except Exception as e:      # noqa: BLE001 —— 单条失败不中断整轮
            stats["failed"].append({"rule": "stale_demote", "key": key,
                                    "reason": type(e).__name__})
    for slot in ("nominated", "demoted", "pending"):
        out[slot]["count"] = len(out[slot]["keys"])
        out[slot]["keys"] = out[slot]["keys"][:DETAIL_KEYS]


# --------------------------------------------------------------------------
# 规则五：换皮重复聚簇（词面判重 → embedding kNN 聚簇，簇内留最新最全）
# --------------------------------------------------------------------------

#: 簇内合并链标（**带 key**：`tier:superseded-by:<key>`，与 `EVID_PREFIX` 同款
#: 带值形态）。摘标不删行 —— 检索面 stale 判据 `_STALE_TAG_PREFIXES` 已认
#: `superseded*` 前缀族 ⇒ 打上即隐身（进库不等于可用；行保留可回溯）。
SUPERSEDED_BY_PREFIX = "tier:superseded-by"


def _dedup_pick_keeper(cluster: List[Dict[str, Any]]) -> Dict[str, Any]:
    """簇内留**最新最全**一条：updated_at/created 最新者胜；并列取正文最长。"""
    def _ts(row: Dict[str, Any]) -> str:
        return str(row.get("updated_at") or row.get("created") or "")

    def _rank(row: Dict[str, Any]) -> tuple:
        # (时间戳, 正文长度) 双键：同刻取更全的（正文长的算「最全」）。
        return (_ts(row), len(str(row.get("content") or "")))

    return max(cluster, key=_rank)


def _rule_dedup(storage: Any, t: Dict[str, Any], *, dry_run: bool,
                stats: Dict[str, Any]) -> None:
    """换皮重复根闸（班车轨）：词面判重 → embedding kNN 聚簇（阈值同 sim 闸）。

    * 词面判重沿用**既有**链头判重的同款语义（同 content hash 的复本走
      `store()` 的版本化，不在这里重做）；本轨处理的是**换皮**：正文不同、
      向量近到一条线里的近重复。
    * 聚簇：每条（有向量的）条目查一次 `search_knn` 自身的近邻（≤ 阈值），
      并查集（union-find）合并 ⇒ 近重复簇。**簇内留最新最全一条**，其余打
      `tier:superseded-by:<keeper key>` 链合并（摘标不删行；检索面 stale 判据
      据此隐身，链可回溯）。
    * `dry_run=True` ⇒ **只列簇不合并**（沿用既有 dry_run 开关模式）：stats
      里给 `clusters`（簇成员 + 谁会被留），零写。
    * 无向量面（SQLite 无 embedding）⇒ 整轨跳过并留 `skipped` 原因（不算缺陷：
      地板闸 suspect 标与写前 sim 闸的 SQLite 降级同口径）。
    * 阈值吃 `quality_gate.similarity_threshold`；`sim_gate_enabled=false` ⇒ 整轨
      关（两道语义闸共用同一开关 —— 配置只有一份口径）。
    """
    out: Dict[str, Any] = {"dry_run": bool(dry_run),
                           "clusters": {"count": 0, "groups": []},
                           "superseded": {"count": 0, "keys": []},
                           "skipped": ""}
    stats["dedup"] = out
    try:
        from .junk_filter import load_quality_gate
        cfg = load_quality_gate()
    except Exception as e:      # noqa: BLE001 —— 配置层坏了整轨跳过（不拦班车）
        out["skipped"] = f"config_unreadable:{type(e).__name__}"
        return
    if not cfg["sim_gate_enabled"]:
        out["skipped"] = "sim_gate_disabled"
        return
    threshold = float(cfg["similarity_threshold"])
    # 实合并开关：预演永远只列簇；班车 --run 也只在 quality_gate.dedup_apply
    # 打开后才打 superseded-by 链标（默认关 —— 观察期先列簇给用户看，
    # 沿用 S10 auto_execute 同一套口径：开关是唯一入口，不靠任务名区分）。
    apply = (not dry_run) and bool(cfg["dedup_apply"])
    out["dry_run"] = not apply

    # 全量扫 key → 批量读（与 consolidator 同一条扫描路；有向量的才参与聚簇）。
    rows_by_key: Dict[str, Dict[str, Any]] = {}
    cursor = ""
    while True:
        cursor, keys = storage.scan_fragment_keys(cursor=cursor, limit=200,
                                                  prefix="memory:frag:")
        if keys:
            for k, doc in (storage.get_fragments_batch(keys) or {}).items():
                if doc.get("content"):
                    rows_by_key[str(k)] = doc
        if not cursor:
            break

    # 批量近邻对优先（性能闸）：服务端自连接一次往返算整块，向量不出库。
    # 生产实测逐条 search_knn 每次两条往返 + 水合 = 0.107s × 7616 条 ≈ 14 分钟
    # （含 embedder 现算更久），远超班车 600s 总窗；批量面约半分钟级。
    # 无批量面 / 批量失败（SQLite 等）⇒ 回退老路：一条探针 kNN 判向量面，
    # 通了就逐条 search_knn（语义同旧实现）。
    pairs: Optional[List[Tuple[str, str, float]]] = None
    pairs_fn = getattr(storage, "fetch_dedup_pairs", None)
    if callable(pairs_fn) and rows_by_key:
        try:
            got_p = pairs_fn(list(rows_by_key), threshold)
            if isinstance(got_p, list):
                pairs = [(str(a), str(b), float(s)) for a, b, s in got_p]
        except NotImplementedError:
            pairs = None       # 后端无批量面（SQLite 等）⇒ 走逐条老路
        except Exception as e:      # noqa: BLE001
            # 批量面运行期失败**不许**回退逐条：生产逐条 ≈ 14 分钟会超班车
            # 600s 预算、把 promote/demote 一起掐死。只跳本轨，班车照常跑。
            out["skipped"] = f"dedup_pairs_failed:{type(e).__name__}"
            logger.warning("keepsake: dedup 批量近邻失败，本轮跳过本轨（不回退逐条）: %s", e)
            return
    if pairs is None:
        # 老探针：一条最小 kNN 查询炸了（无 embedder / 无向量原语）⇒ 整轨跳过。
        try:
            probe = storage.search_knn("keepsake 班车 dedup 向量面探针", tag_filter="") or []
            del probe
        except Exception as e:      # noqa: BLE001
            out["skipped"] = f"no_vector_backend:{type(e).__name__}"
            logger.info("keepsake: dedup 轨跳过（无向量面: %s）", type(e).__name__)
            return

    # 并查集：近邻对逐条合并（`search_knn` 是对称的，单查一遍即可成簇）。
    # 批量读的 doc **不保证带 `key` 字段**（`_row_to_fragment` 稀疏语义）⇒
    # 这里把扫描时的 key 补写进 doc（keeper / loser 的身份判据都吃它）。
    parent: Dict[str, str] = {}
    for key in rows_by_key:
        rows_by_key[key].setdefault("key", key)

    def _find(x: str) -> str:
        parent.setdefault(x, x)
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:
            parent[x], x = root, parent[x]
        return root

    def _union(a: str, b: str) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    vector_keys = [k for k in rows_by_key]
    if pairs is not None:
        # 批量面：全库近邻对一次成簇（阈值 SQL 侧已滤，这里再核一遍防脏数据）。
        for qk, nk, sim in pairs:
            if qk in rows_by_key and nk in rows_by_key and sim >= threshold:
                _union(qk, nk)
    else:
        # 逐条老路（无批量面的后端）：单条 search_knn（内容现算）。
        for key in vector_keys:
            try:
                knn = list(storage.search_knn(
                    str(rows_by_key[key].get("content") or ""), tag_filter="") or [])
            except Exception:       # noqa: BLE001 —— 单条查不动就跳过（不中断整轨）
                continue
            for frag in knn:
                nkey = frag.get("_key")
                sim = frag.get("_sim")
                if not nkey or sim is None or str(nkey) == key:
                    continue
                if nkey in rows_by_key and float(sim) >= threshold:
                    _union(key, str(nkey))

    groups: Dict[str, List[str]] = {}
    for key in vector_keys:
        groups.setdefault(_find(key), []).append(key)
    clusters = [members for members in groups.values() if len(members) > 1]
    out["clusters"]["count"] = len(clusters)

    for members in clusters:
        rows = [rows_by_key[m] for m in members]
        keeper = str(_dedup_pick_keeper(rows).get("key") or "")
        losers = [str(r.get("key")) for r in rows if str(r.get("key")) != keeper]
        out["clusters"]["groups"].append(
            {"keeper": keeper, "members": members[:DETAIL_KEYS]})
        if not apply:      # 预演 / dedup_apply 关 ⇒ 只列簇不合并
            continue
        for lk in losers:
            row = rows_by_key.get(lk) or {}
            tags = tag_list(row.get("tags"))
            link = f"{SUPERSEDED_BY_PREFIX}:{keeper}"
            if any(tg.startswith(SUPERSEDED_BY_PREFIX) for tg in tags):
                continue          # 已在别的链上：摘标不重复打（幂等）
            out["superseded"]["keys"].append(lk)
            try:
                _write_tags(storage, lk, ",".join(_add_tag(tags, link)),
                            "tiering.dedup_link")
            except Exception as e:      # noqa: BLE001 —— 单条失败不中断整轨
                out["superseded"]["keys"].pop()
                stats["failed"].append({"rule": "dedup_link", "key": lk,
                                        "reason": type(e).__name__})
    out["superseded"]["count"] = len(out["superseded"]["keys"])
    out["superseded"]["keys"] = out["superseded"]["keys"][:DETAIL_KEYS]
    out["clusters"]["groups"] = out["clusters"]["groups"][:DETAIL_KEYS]


# --------------------------------------------------------------------------
# 班车本体
# --------------------------------------------------------------------------

def budget_total_of(config: Optional[Dict[str, Any]]) -> int:
    """注入预算字符数（`retrieval.core_char_budget`）。

     口径与 provider 的 `_core_budget()` **同一个键**：调用方
    （`scripts/tiering_cron.py`）把整份 config.json **读一次**传进来，
    预算与 provider 读的是同一个文件里的同一个值 —— 口径仍只有一份，
    不在这里另存一份常量。键缺失 / 非法 ⇒ 回落 60000（与 provider 同款兜底）。"""
    raw = (config or {}).get("retrieval", {}) if isinstance(config, dict) else {}
    value = (raw or {}).get("core_char_budget") if isinstance(raw, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return 60000
    try:
        n = int(value)
    except ValueError:
        return 60000
    return n if n > 0 else 60000


def run_tiering(storage: Any, config: Optional[Dict[str, Any]] = None, *,
                dry_run: bool = False, now: Any = None) -> Dict[str, Any]:
    """跑一轮分级班车 → stats dict。**三条规则顺序执行，单条失败不中断整轮**。

    * `enabled=false` ⇒ 第一行返回 `{"skipped": "disabled"}`，**零写**；
    * `dry_run=True` ⇒ 只算不写（观察期人肉跑；`enabled=true` 但不落任何数据）；
    * `now` 注入本轮的「现在」，**所有 age / 窗口判据都吃它**（测试别去改时钟）；
    * 跑完（dry 也算）落一份状态文件给 `GET /api/v1/tiering/status` 读。
    """
    t = resolve_tiering(config)
    if not t["enabled"]:
        return {"skipped": "disabled", "enabled": False, "dry_run": dry_run,
                "reason": "tiering.enabled=false（缺省关死；观察期用 --dry 人肉跑，"
                          "看清 stats 再在设置里开总开关）"}
    now_dt = _now_dt(now)
    total = budget_total_of(config)
    core_rows = [r for r in storage.list_by_tag(CORE_TAG) or [] if r.get("key")]
    used = sum(len(str(r.get("content") or "")) for r in core_rows)

    stats: Dict[str, Any] = {
        "enabled": True,
        "dry_run": bool(dry_run),
        "now": now_dt.isoformat(),
        "budget": {"used": used, "total": total,
                   "ratio": round(used / total, 4) if total > 0 else 0.0},
        "core_count": len(core_rows),
        "failed": [],
    }
    _rule_nominate(storage, t, now_dt, dry_run=dry_run, stats=stats)
    used += _rule_auto_review(storage, t, now_dt, budget_total=total, used=used,
                              dry_run=dry_run, stats=stats)
    _rule_demote(storage, t, budget_total=total, used=used, dry_run=dry_run, stats=stats)
    _rule_core_stale_demote(storage, t, now_dt, dry_run=dry_run, stats=stats)
    _rule_dedup(storage, t, dry_run=dry_run, stats=stats)
    stats["budget"]["used_after"] = used

    stats["last_run"] = now_dt.isoformat()
    stats["state_file"] = write_state(stats)
    return stats
