# /// script
# requires-python = ">=3.12"
# ///
"""multi-session 题的 gold 证据会话分布统计（交付 1：cap 公式的数据依据）。

只读数据集 JSON，零网络零 LLM 零新依赖。回答一个问题：**D 形态 v2 的
per-session cap 该定多大** —— 把 133 道 multi-session 题的「金标证据涉及
几个会话 / 每会话几条金标」分布算出来，cap 公式 ``max(2, ceil(kf/min(n,4)))``
的取值是否装得下全部金标，用数字说话（先算再定，不拍脑袋）。

用法::

    python3 scripts/benchmarks/longmemeval/gold_session_stats.py \
        --dataset /home/claude_user/lme_data/longmemeval_oracle.json

输出：JSON 落 stdout（统计口径见各字段名；hist 的键是数值的字符串形式）。

口径注记：
* 金标轮 = 官方 ``has_answer=true`` 的轮（oracle 变体；复用 lme_data 的
  展开逻辑，保证与灌库/评测同一口径）。
* oracle 里 8 道 multi-session 题 haystack **没有任何** ``has_answer`` 轮
  （官方数据即如此），单独计入 ``n_without_gold_evidence``，分布统计里
  保留为 0 值样本不剔除（剔除就是美化数据）。
* ``cap`` 按「金标会话数」近似组数计算 —— 真跑时组数来自放大池归组
  （n_sessions ≥ 金标会话数，池只会更碎），故这里算出的 cap 是**上界近似**；
  ``n_gold_sessions * cap >= n_gold_turns`` 的覆盖判定同理偏保守。
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent))   # 同目录 lme_data
from lme_data import iter_turns, load_questions            # noqa: E402


def _dist(values: List[int]) -> Dict[str, Any]:
    """整数样本 → {min, avg, max, hist}（hist 键为字符串，JSON 约束）。"""
    return {
        "min": min(values),
        "avg": round(sum(values) / len(values), 2),
        "max": max(values),
        "hist": {str(k): v for k, v in sorted(Counter(values).items())},
    }


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dataset", required=True, help="LongMemEval oracle/s JSON")
    ap.add_argument("--k-final", type=int, default=10,
                    help="cap 覆盖判定用的最终条数（缺省 10 = harness 缺省）")
    args = ap.parse_args(argv)

    questions = load_questions(args.dataset)
    ms = [q for q in questions if q.get("question_type") == "multi-session"]
    kf = max(1, int(args.k_final))

    n_gold_sessions: List[int] = []       # 每题：金标证据涉及的会话数
    n_gold_turns: List[int] = []          # 每题：金标轮总数
    per_session_counts: List[int] = []    # 展开样本：每个含金标会话的金标条数
    caps: List[int] = []                  # 每题：动态 cap（按金标会话数近似组数）
    covered_flags: List[bool] = []        # 每题：n_sess * cap 是否 ≥ 金标总条数

    for q in ms:
        per_sid: Counter = Counter()
        for t in iter_turns(q):
            if t.gold:
                per_sid[t.session_id] += 1
        ns = len(per_sid)
        nt = sum(per_sid.values())
        n_gold_sessions.append(ns)
        n_gold_turns.append(nt)
        per_session_counts.extend(per_sid.values())
        # 与 agg.py v2 同款公式（n_sessions 用金标会话数近似，见模块 docstring）
        cap = kf if ns <= 1 else max(2, math.ceil(kf / min(ns, 4)))
        caps.append(cap)
        covered_flags.append(ns * cap >= nt)

    out: Dict[str, Any] = {
        "dataset": {
            "path": str(args.dataset),
            "n_questions": len(questions),
            "n_multi_session": len(ms),
        },
        "multi_session": {
            "n": len(ms),
            "n_with_gold_evidence": sum(1 for v in n_gold_sessions if v > 0),
            "n_without_gold_evidence": sum(1 for v in n_gold_sessions if v == 0),
            "gold_sessions_per_question": _dist(n_gold_sessions),
            "gold_turns_per_question": _dist(n_gold_turns),
            "gold_turns_per_session": _dist(per_session_counts),
            f"dynamic_cap_k{kf}": {
                "formula": f"max(2, ceil({kf} / min(n_sessions, 4)))"
                           "（n_sessions 以金标会话数近似，上界口径）",
                "hist": {str(k): v
                         for k, v in sorted(Counter(caps).items())},
                "gold_evidence_coverable_ratio": round(
                    sum(covered_flags) / len(covered_flags), 4)
                if covered_flags else 0.0,
            },
        },
    }
    json.dump(out, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
