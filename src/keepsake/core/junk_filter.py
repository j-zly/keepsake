"""写闸质量地板（机械判据，禁 LLM）+ `quality_gate` 配置解析。

三道闸的本体：
  * ``junk_verdict`` —— 机械质量地板（char_stacking / seg_repeat / babble），
    纯可算、零 LLM、零 IO。误杀可接受，漏放不可。
  * ``load_quality_gate`` —— config.json 顶层 `quality_gate` 节的 mtime 热读
    （形态照 ``core.screening.load_cfg``：指纹 (mtime_ns, size)，同尺寸改值靠
    ``invalidate_quality_gate_cache`` 兜底）。
  * ``validate_quality_gate`` —— 控制台 PUT 的严格校验（非法即 ValueError）。

判据与阈值都吃 `quality_gate` 节；两道语义闸（写前相似度、班车 dedup）共用
``similarity_threshold``。floor_enabled 只管 junk 地板，sim_gate_enabled 管
两道语义闸。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, Optional, Tuple

# 日志名钉在本模块上：caplog / 外部 log 配置按名过滤。
logger = logging.getLogger("keepsake.junk_filter")

__all__ = [
    "junk_verdict",
    "resolve_quality_gate",
    "validate_quality_gate",
    "load_quality_gate",
    "invalidate_quality_gate_cache",
    "QUALITY_GATE_DEFAULTS",
]

# ---------------------------------------------------------------------------
# 机械质量地板（纯函数）
# ---------------------------------------------------------------------------

#: char_stacking 的两条门槛：多样性下限与参与判定的最小长度
#:（短文本字符集天然小，不足 200 字不判，避免误杀短句）。
STACKING_RATIO = 0.35
STACKING_MIN_LEN = 200

#: seg_repeat：段数下限与 unique 占比上限。
SEG_MIN_COUNT = 4
SEG_UNIQUE_RATIO = 0.5

#: babble 触发词（原文小写比对，中文词原样）。命中词数 ≥ 2 才参与判定。
BABBLE_TERMS = ("accept", "fragment", "请继续", "全部修复")

#: babble 的中文实义字符占比上限。
BABBLE_CJK_RATIO = 0.3

#: seg_repeat 的切段符（与任务书逐字同源：。；;！!? 与换行）。
_SEG_SPLIT_RE = re.compile(r"[。；;！!?\n]")

_CJK_RE = re.compile(r"[一-鿿]")


def junk_verdict(text: Any) -> Tuple[bool, str]:
    """机械质量地板：``(is_junk, reason)``。三判据任一命中即 junk。

    * ``char_stacking``：len(set(text))/len(text) < 0.35 且 len > 200
      （同一批字符反复堆叠 = 结构坏句）；
    * ``seg_repeat``：按 。；;！!?\n 切段（去空、段长 > 4），
      段数 >= 4 且 unique/total < 0.5（同段换皮复读）；
    * ``babble``：触发词命中 >= 2 且中文实义字符占比 < 0.3
      （对话残渣直接进库的形态）。

    None / 非字符串 / 空串一律 ``False``（不判 junk —— 地板只拦确凿的坏，
    不拦读不懂的输入形态；调用方对空正文本就不该落库）。
    """
    s = text if isinstance(text, str) else ""
    if not s:
        return False, ""

    # 1) char_stacking：先看长度门槛，再算字符多样性（短文本天然低多样，不判）
    if len(s) > STACKING_MIN_LEN:
        total = len(s)
        if len(set(s)) / total < STACKING_RATIO:
            return True, "char_stacking"

    # 2) seg_repeat：切段、去空、只留 > 4 字的实义段
    segs = [p.strip() for p in _SEG_SPLIT_RE.split(s)]
    segs = [p for p in segs if len(p) > 4]
    if len(segs) >= SEG_MIN_COUNT:
        if len(set(segs)) / len(segs) < SEG_UNIQUE_RATIO:
            return True, "seg_repeat"

    # 3) babble：触发词命中数 + 中文实义占比
    low = s.lower()
    hits = sum(1 for t in BABBLE_TERMS if t in low)
    if hits >= 2:
        cjk = len(_CJK_RE.findall(s))
        if cjk / len(s) < BABBLE_CJK_RATIO:
            return True, "babble"

    return False, ""


# ---------------------------------------------------------------------------
# quality_gate 配置：容错解析 / 严格校验 / mtime 热读
# ---------------------------------------------------------------------------

#: 缺省值 —— config 里没这一节时三键全按此跑（地板与语义闸都开着）。
QUALITY_GATE_DEFAULTS: Dict[str, Any] = {
    "floor_enabled": True,
    "sim_gate_enabled": True,
    "similarity_threshold": 0.92,
    # 班车 dedup 的「实合并」开关（默认关 = 只列簇不合并，观察期口径）：
    # dry_run=True 的预演永远只列簇；班车 --run 也只有本开关打开才真正打
    # superseded-by 链标（摘标不删行，可回退）。
    "dedup_apply": False,
}

#: similarity_threshold 的合法值域（余弦相似度，0~1）。
THRESHOLD_MIN = 0.0
THRESHOLD_MAX = 1.0

#: mtime 热读缓存 `{配置路径: (指纹, 解析结果)}` —— 指纹口径与 screening 同款。
_QG_CACHE: Dict[str, Tuple[Optional[Tuple[int, int]], Dict[str, Any]]] = {}


def _config_path() -> str:
    """KEEPSAKE_CONFIG 环境变量优先，其次默认 ~/.config/keepsake/config.json。"""
    import os
    return os.environ.get("KEEPSAKE_CONFIG") or "~/.config/keepsake/config.json"


def _stat_fingerprint(path: str) -> Optional[Tuple[int, int]]:
    """(mtime_ns, size)；文件不存在/不可读 → None（视同无效）。"""
    import os
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)), st.st_size)


def _parse_qbool(value: Any, default: bool) -> bool:
    """布尔解析：只认真布尔与 true/1/yes/on 形态字符串；非法回落缺省。

    局部小实现（不 import core.tiering 的同名私有）—— tiering 反向依赖本模块
    的配置读，import 它就成环。两把尺子语义逐字一致。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    return default


def _warn_bad(name: str, value: Any) -> None:
    logger.warning("keepsake: quality_gate.%s=%r 非法，回落缺省", name, value)


def _parse_threshold(value: Any, default: float) -> float:
    """阈值解析：bool 拒收；数字/数字串收；越界（含负数）回落缺省。"""
    if value is None:
        return default
    if isinstance(value, bool):
        _warn_bad("similarity_threshold", value)
        return default
    try:
        n = float(str(value).strip())
    except (TypeError, ValueError):
        _warn_bad("similarity_threshold", value)
        return default
    if not (THRESHOLD_MIN <= n <= THRESHOLD_MAX):
        _warn_bad("similarity_threshold", value)
        return default
    return n


def resolve_quality_gate(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """从整份 config dict 解析 `quality_gate` 节（缺失/非法回落缺省 + warning）。"""
    raw: Dict[str, Any] = {}
    if isinstance(config, dict):
        node = config.get("quality_gate")
        if isinstance(node, dict):
            raw = node
    return {
        "floor_enabled": _parse_qbool(raw.get("floor_enabled"),
                                      QUALITY_GATE_DEFAULTS["floor_enabled"]),
        "sim_gate_enabled": _parse_qbool(raw.get("sim_gate_enabled"),
                                         QUALITY_GATE_DEFAULTS["sim_gate_enabled"]),
        "similarity_threshold": _parse_threshold(
            raw.get("similarity_threshold"),
            QUALITY_GATE_DEFAULTS["similarity_threshold"]),
        "dedup_apply": _parse_qbool(raw.get("dedup_apply"),
                                    QUALITY_GATE_DEFAULTS["dedup_apply"]),
    }


def validate_quality_gate(payload: Any) -> Dict[str, Any]:
    """控制台 PUT 的严格校验：非法/未知键即 ValueError（400，不落盘）。

    与 ``resolve_quality_gate`` 是两层、不是两套判据：手改 config 回落缺省
    照跑；控制台提交的半截值绝不许写进下一轮真在用的配置。
    """
    if not isinstance(payload, dict):
        raise ValueError("quality_gate 必须是 JSON 对象")
    unknown = set(payload) - set(QUALITY_GATE_DEFAULTS)
    if unknown:
        raise ValueError(f"未知键：{sorted(unknown)}"
                         f"（允许：{sorted(QUALITY_GATE_DEFAULTS)}）")
    out = resolve_quality_gate({"quality_gate": payload})
    given = payload
    if "floor_enabled" in given and given["floor_enabled"] != out["floor_enabled"]:
        raise ValueError(f"floor_enabled={given['floor_enabled']!r} 非法")
    if "sim_gate_enabled" in given and given["sim_gate_enabled"] != out["sim_gate_enabled"]:
        raise ValueError(f"sim_gate_enabled={given['sim_gate_enabled']!r} 非法")
    if "dedup_apply" in given and given["dedup_apply"] != out["dedup_apply"]:
        raise ValueError(f"dedup_apply={given['dedup_apply']!r} 非法")
    if "similarity_threshold" in given:
        raw = given["similarity_threshold"]
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)) \
                or float(str(raw).strip()) != out["similarity_threshold"]:
            raise ValueError(f"similarity_threshold={raw!r} 非法或越界")
    return out


def load_quality_gate() -> Dict[str, Any]:
    """读 config.json 的 `quality_gate` 节（mtime 指纹热生效）。

    缓存命中不重读；同尺寸改值指纹可能不变，写配置的一侧应调
    ``invalidate_quality_gate_cache``。文件不存在 / 坏 JSON ⇒ 按缺省走，不抛穿。
    """
    path = _config_path()
    key = str(path)
    fp = _stat_fingerprint(path)
    hit = _QG_CACHE.get(key)
    if hit is not None and hit[0] == fp:
        return hit[1]
    raw: Dict[str, Any] = {}
    if fp is not None:
        try:
            with open(path) as f:
                raw = json.load(f) or {}
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("keepsake: config 读取失败（%s: %s），quality_gate 按缺省走",
                           path, e)
            raw = {}
    cfg = resolve_quality_gate(raw if isinstance(raw, dict) else {})
    _QG_CACHE[key] = (fp, cfg)
    return cfg


def invalidate_quality_gate_cache() -> None:
    """丢弃 `quality_gate` 配置缓存（改完 config.json 的一侧必须调）。"""
    _QG_CACHE.clear()
