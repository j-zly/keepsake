#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# ///
"""scorecard 汇总与数字卫生 —— 读 hypotheses + judge 缓存 + 标准答案出分。

数字卫生口径（对外报数必带）：

* **总 accuracy**：分子 = judge 判 yes 的题数；分母 = 有效题数
  （dataset ∩ hypotheses ∩ 有 judge 结果的题）。unparsed 与 judge 失败
  **不算对也不算错**，单列在 ``excluded``。
* **弃权题单列**：``_abs`` 题（30 题）不计入检索题均值，单独 accuracy+分母。
* **per_type**：六类题型（官方划分）各自 accuracy+分母；**空分母必须报
  ``no_observations``，禁止防零假数**（0 分和「没测过」是两回事）。
* ``protocol_deviation`` 指向 README-realscore.md 的偏差节。

用法::

    python3 score.py --dataset D --out O --backend sqlite --reader-model M \
        --judge-model M [--embedder none(bm25-only)] [--k 10]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lme_data import is_abstention, load_questions

#: 协议偏差声明所在节（scorecard 里指路；内容本体在 README-realscore.md）
PROTOCOL_DEVIATION_REF = "README-realscore.md#双臂协议与真实跑分-偏差清单"

#: 六类题型（官方划分；未知值原样透传成独立桶，不报错）
KNOWN_QUESTION_TYPES = (
    "single-session-user", "single-session-assistant", "single-session-preference",
    "multi-session", "temporal-reasoning", "knowledge-update",
)


def load_hypotheses(path: str | Path) -> Dict[str, str]:
    """hypotheses.jsonl → {question_id: hypothesis}（坏行跳过）。"""
    out: Dict[str, str] = {}
    with Path(path).open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            qid = row.get("question_id")
            if qid:
                out[str(qid)] = str(row.get("hypothesis", ""))
    return out


def load_judge_cache(cache_dir: str | Path) -> Dict[str, Dict[str, Any]]:
    """judge_cache/*.json → {question_id: 记录}（坏文件跳过）。"""
    out: Dict[str, Any] = {}
    d = Path(cache_dir)
    if not d.is_dir():
        return out
    for f in sorted(d.glob("*.json")):
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        qid = rec.get("question_id")
        if qid:
            out[str(qid)] = rec
    return out


def _bucket_acc(verdicts: List[Optional[str]]) -> Dict[str, Any]:
    """一个桶的 accuracy。空分母 ⇒ {"accuracy": "no_observations", "n": 0}。

    🔴 禁止防零假数：分母 0 时 ``accuracy`` 就是字符串哨兵
    ``no_observations``（不是 0.0 也不是 None），下游渲染零特判。
    """
    n = len(verdicts)
    if n == 0:
        return {"accuracy": "no_observations", "n": 0, "n_yes": 0}
    n_yes = sum(1 for v in verdicts if v == "yes")
    return {"accuracy": n_yes / n, "n": n, "n_yes": n_yes}


def build_scorecard(questions: List[Dict[str, Any]],
                    hypotheses: Dict[str, str],
                    judge: Dict[str, Dict[str, Any]],
                    meta: Dict[str, Any]) -> Dict[str, Any]:
    """dataset + hypotheses + judge 缓存 → scorecard dict。

    分母口径：dataset 题目里**有假设且有 judge 结果**的才进分母
    （reader 失败被 run_bench 跳过的题 / judge 缓存缺位的题都不算有效题，
    各自计数进 ``excluded``——数字卫生：哪一环丢了多少题要说清）。
    """
    per_type: Dict[str, Dict[str, List[Optional[str]]]] = defaultdict(list)
    abs_verdicts: List[Optional[str]] = []
    n_yes_total = 0
    valid_ids: List[str] = []
    n_no_hypo = n_no_judge = 0
    unparsed: List[str] = []
    judge_failed: List[str] = []

    for q in questions:
        qid = str(q["question_id"])
        if qid not in hypotheses:
            n_no_hypo += 1
            continue
        rec = judge.get(qid)
        if rec is None:
            n_no_judge += 1
            continue
        verdict = rec.get("verdict")
        if verdict is None:
            if rec.get("error"):
                judge_failed.append(qid)
            else:
                unparsed.append(qid)
        else:
            valid_ids.append(qid)
            n_yes_total += 1 if verdict == "yes" else 0
            if is_abstention(q):
                abs_verdicts.append(verdict)
            else:
                per_type[str(q.get("question_type", "") or "(unknown)")].append(verdict)

    per_type_out: Dict[str, Any] = {}
    for t in KNOWN_QUESTION_TYPES:
        per_type_out[t] = _bucket_acc(per_type.get(t, []))
    for t in sorted(set(per_type) - set(KNOWN_QUESTION_TYPES)):
        per_type_out[t] = _bucket_acc(per_type[t])   # 未知题型原样透传单列

    n_valid = len(valid_ids)
    accuracy = (n_yes_total / n_valid) if n_valid else "no_observations"
    scorecard: Dict[str, Any] = {
        "reader_model": meta.get("reader_model", ""),
        "judge_model": meta.get("judge_model", ""),
        "embedder": meta.get("embedder", ""),
        "backend": meta.get("backend", ""),
        "k": meta.get("k", 0),
        "mode": meta.get("mode", "retrieve"),
        "n_questions": len(questions),
        "n_valid": n_valid,
        "n_yes": n_yes_total,
        "accuracy": accuracy,
        "per_type": per_type_out,
        "abstention": _bucket_acc(abs_verdicts),
        "excluded": {
            "unparsed": {"n": len(unparsed), "question_ids": unparsed},
            "judge_failed": {"n": len(judge_failed), "question_ids": judge_failed},
            "no_hypothesis": {"n": n_no_hypo},
            "no_judge_result": {"n": n_no_judge},
            "total_excluded": len(questions) - n_valid,
        },
        "protocol_deviation": PROTOCOL_DEVIATION_REF,
    }
    return scorecard


def format_table(sc: Dict[str, Any]) -> str:
    """scorecard → 人读打印表（markdown 形态）。"""
    lines: List[str] = []
    lines.append(f"# scorecard: backend={sc['backend']} k={sc['k']} "
                 f"reader={sc['reader_model']} judge={sc['judge_model']} "
                 f"embedder={sc['embedder']}")
    lines.append("")
    acc = sc["accuracy"]
    acc_str = f"{acc:.4f}" if isinstance(acc, float) else str(acc)
    lines.append(f"总 accuracy（judge yes / 有效题）: **{acc_str}** "
                 f"（{sc['n_yes']}/{sc['n_valid']}，总题 {sc['n_questions']}）")
    lines.append("")
    lines.append("| question_type | n | accuracy |")
    lines.append("|---|---|---|")
    for t, b in sc["per_type"].items():
        a = b["accuracy"]
        a_str = f"{a:.4f}" if isinstance(a, float) else str(a)
        lines.append(f"| {t} | {b['n']} | {a_str} |")
    ab = sc["abstention"]
    a = ab["accuracy"]
    a_str = f"{a:.4f}" if isinstance(a, float) else str(a)
    lines.append(f"| **abstention（单列，不入均值）** | {ab['n']} | {a_str} |")
    ex = sc["excluded"]
    lines.append("")
    lines.append(f"excluded: unparsed={ex['unparsed']['n']}, "
                 f"judge_failed={ex['judge_failed']['n']}, "
                 f"no_hypothesis={ex['no_hypothesis']['n']}, "
                 f"no_judge_result={ex['no_judge_result']['n']}, "
                 f"合计 {ex['total_excluded']}")
    lines.append(f"protocol_deviation: {sc['protocol_deviation']}")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="LongMemEval scorecard 汇总")
    ap.add_argument("--dataset", required=True, help="LongMemEval JSON 路径")
    ap.add_argument("--out", required=True,
                    help="工作目录（读 hypotheses.jsonl 与 judge_cache/，写 scorecard.json）")
    ap.add_argument("--hypotheses", default="",
                    help="hypotheses.jsonl 路径（缺省 <out>/hypotheses.jsonl）")
    ap.add_argument("--backend", choices=["sqlite", "pg"], default="sqlite")
    ap.add_argument("--reader-model", dest="reader_model", default="")
    ap.add_argument("--judge-model", dest="judge_model", default="")
    ap.add_argument("--embedder", default="",
                    help="嵌入器声明：sqlite 臂固定 none(bm25-only)，pg 臂写实际模型名")
    ap.add_argument("--k", type=int, default=10)
    ap.add_argument("--mode", default="retrieve", help="retrieve|closed-book")
    args = ap.parse_args(argv)

    out_dir = Path(args.out)
    hyp_path = Path(args.hypotheses) if args.hypotheses else out_dir / "hypotheses.jsonl"
    questions = load_questions(args.dataset)
    judge = load_judge_cache(out_dir / "judge_cache")
    if not judge:
        print("score: judge_cache 为空 —— 先跑 judge.py 再出分（拒绝出空表假分）",
              file=sys.stderr)
        return 1
    hyp = load_hypotheses(hyp_path)

    embedder = args.embedder or ("none(bm25-only)" if args.backend == "sqlite" else "")
    sc = build_scorecard(questions, hyp, judge, {
        "reader_model": args.reader_model or "unknown",
        "judge_model": args.judge_model or "unknown",
        "embedder": embedder,
        "backend": args.backend,
        "k": args.k,
        "mode": args.mode,
    })
    sc_path = out_dir / "scorecard.json"
    sc_path.write_text(json.dumps(sc, ensure_ascii=False, indent=1) + "\n",
                       encoding="utf-8")
    print(format_table(sc))
    print(f"\nscore: scorecard → {sc_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
