#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# ///
"""检索侧指标汇总 —— 纯标准库，读 run_bench 产出的 retrieval.jsonl。

用法::

    python3 metrics.py --retrieval <输出目录>/retrieval.jsonl [--by-type]

分母口径（对外报数必带，协议偏差清单第 3 条）:

* **检索题**（非弃权）：turn 级 recall@k / hit@1 / MRR 的分母 = **该题的金标
  轮数**（``num_gold``，即 has_answer=true 的轮数）；per-question 指标再对
  **题数**求宏平均。
* **弃权题**（question_id 以 ``_abs`` 结尾）**单列一张表、不与检索题混算**：
  它们的 haystack 没有金标轮（num_gold=0），recall 分母为 0 没有意义；
  对弃权题只记录「是否召回了任何片段」（retrieved 非空）与命中分布，
  供将来接「弃权判定」评估时对照。
* ``first_hit_rank`` 从 1 计；``0`` = 该题 top-k 无金标命中（MRR 按倒数 0 计）。

指标定义（turn 级）::

  recall@k   = 该题命中的金标轮数 / 该题金标轮总数（每题算再宏平均）
  hit@1      = 第一条命中就是金标轮的题占比
  MRR        = 第一条金标命中名次倒数的均值（无命中记 0）
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional


def load_retrieval(path: str | Path) -> List[Dict[str, Any]]:
    """读 retrieval.jsonl；坏行跳过（run_bench 的续跑语义容忍缺行/坏行）。"""
    rows: List[Dict[str, Any]] = []
    with Path(path).open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def _mean(xs: List[float]) -> Optional[float]:
    return (sum(xs) / len(xs)) if xs else None


def summarize(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """按「检索题 / 弃权题」分桶汇总，检索题内再按 question_type 分组。"""
    main_rows = [r for r in rows if not r.get("is_abstention")]
    abs_rows = [r for r in rows if r.get("is_abstention")]

    groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in main_rows:
        groups[str(r.get("question_type") or "(unknown)")].append(r)

    summary: Dict[str, Any] = {"by_type": {}, "abstention": _summarize_bucket(abs_rows),
                               "n_total": len(rows)}
    for gname, grows in sorted(groups.items()):
        summary["by_type"][gname] = _summarize_bucket(grows)
    return summary


def _summarize_bucket(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """一个桶的三项指标 + 命中分布（无金标的桶 recall 恒 None）。"""
    recalls: List[float] = []
    hits1: List[float] = []
    rr: List[float] = []
    n_any_retrieved = 0
    for r in rows:
        num_gold = int(r.get("num_gold") or 0)
        gold_hits = int(r.get("gold_hits") or 0)
        rank = int(r.get("first_hit_rank") or 0)
        if r.get("retrieved"):
            n_any_retrieved += 1
        if num_gold > 0:
            recalls.append(gold_hits / num_gold)
            hits1.append(1.0 if rank == 1 else 0.0)
            rr.append(1.0 / rank if rank > 0 else 0.0)
    return {
        "n": len(rows),
        "n_any_retrieved": n_any_retrieved,
        "recall_at_k": _mean(recalls),
        "hit_at_1": _mean(hits1),
        "mrr": _mean(rr),
    }


def format_table(summary: Dict[str, Any]) -> str:
    """汇总 → 人读表格（markdown 形态，直接可贴报告）。"""
    lines: List[str] = []
    lines.append("## 检索指标（turn 级，按 question_type 分组）")
    lines.append("")
    lines.append("| question_type | n | recall@k | hit@1 | MRR |")
    lines.append("|---|---|---|---|---|")

    def _fmt(x: Optional[float]) -> str:
        return f"{x:.4f}" if isinstance(x, float) else "-"

    for gname, g in summary["by_type"].items():
        lines.append(f"| {gname} | {g['n']} | {_fmt(g['recall_at_k'])} "
                     f"| {_fmt(g['hit_at_1'])} | {_fmt(g['mrr'])} |")
    # 全行（检索题合计）：summarize_with_all 已把宏平均缓存进 ALL 桶
    all_bucket = _bucket_from_rows_cache.get("ALL")
    if all_bucket is not None and summary["by_type"]:
        g = all_bucket
        lines.append(f"| **ALL (检索题合计)** | {g['n']} | {_fmt(g['recall_at_k'])} "
                     f"| {_fmt(g['hit_at_1'])} | {_fmt(g['mrr'])} |")

    ab = summary["abstention"]
    lines.append("")
    lines.append("## 弃权题（单列，不与检索题混算）")
    lines.append("")
    if ab["n"]:
        lines.append(f"n={ab['n']}，其中检索返回了片段的 {ab['n_any_retrieved']} 题"
                     f"（弃权题无金标轮，recall 不定义；此分布供弃权判定评估对照）。")
    else:
        lines.append("本批无弃权题。")
    return "\n".join(lines)


#: format_table 用的「全检索题合计」缓存（summarize 时顺带填，避免重读文件）
_bucket_from_rows_cache: Dict[str, Dict[str, Any]] = {}


def summarize_with_all(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """summarize + 填「全检索题合计」桶（format_table 的 ALL 行数据源）。"""
    main_rows = [r for r in rows if not r.get("is_abstention")]
    summary = summarize(rows)
    _bucket_from_rows_cache.clear()
    _bucket_from_rows_cache["ALL"] = _summarize_bucket(main_rows)
    return summary


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="LongMemEval 检索指标汇总")
    ap.add_argument("--retrieval", required=True, help="run_bench 产出的 retrieval.jsonl")
    args = ap.parse_args(argv)

    rows = load_retrieval(args.retrieval)
    if not rows:
        print(f"metrics: {args.retrieval} 没有可用的行", file=sys.stderr)
        return 1
    summary = summarize_with_all(rows)
    print(f"# 来源: {args.retrieval}（共 {summary['n_total']} 行）")
    print()
    print(format_table(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
