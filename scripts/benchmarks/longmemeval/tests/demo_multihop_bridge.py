#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# ///
"""一键演示：multihop 桥接增益（GATES G3 依赖本文件名）。

搭真镜像假库（答案轮与问句零共词、单轮 top-10 捞不到）→ 分别跑单轮与
multihop → 打印对照 → 断言「单轮 miss / multihop hit」成立，退出码 0。
现场落 /home/claude_user/lme_demo_multihop/（检索对照 JSON + 演示库快照说明）。

零网络、零 LLM、零依赖 —— 纯 memory_store 真镜像 + multihop 包装。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))       # scripts/benchmarks/longmemeval/
sys.path.insert(0, str(HERE))

import lme_data                              # noqa: E402
import memory_store                          # noqa: E402
from multihop import MultiHopRecall          # noqa: E402

DEMO_DIR = Path(os.environ.get("LME_DEMO_DIR", "/home/claude_user/lme_demo_multihop"))

DEMO_Q = {
    "question_id": "demo_bridge_q1",
    "question": "What did my neighbor bring to the gathering?",
    "answer": "quiche",
    "question_type": "multi-session",
    "question_date": "2023/08/01 (Tue) 10:00",
    # 桥接构造（与 tests/test_multihop.py 的 _BRIDGE_Q 同款语义）：
    # 答案轮与问句零共词、落在最旧 session；pad 窗口按 created 降序先填
    # 最新 session ⇒ 单轮 top-10 真 miss。桥 = 会话 B 可命中的人名「Maya Reyes」。
    "haystack_session_ids": ["sA", "sB", "sC"],
    "haystack_dates": ["2023/05/01 (Mon) 09:00", "2023/06/10 (Sat) 12:00",
                       "2023/07/20 (Thu) 08:00"],
    "haystack_sessions": [
        [
            {"role": "user",
             "content": "Maya Reyes contributed her signature quiche for everyone.",
             "has_answer": True},
            {"role": "assistant", "content": "Tasty choice.", "has_answer": False},
        ],
        [
            {"role": "user",
             "content": "At the gathering, Maya Reyes spoke about her famous bake.",
             "has_answer": False},
            {"role": "assistant", "content": "Noted.", "has_answer": False},
        ],
        [
            *[{"role": "user",
               "content": f"Chore list item number {i} was handled before lunch.",
               "has_answer": False} for i in range(1, 6)],
            *[{"role": "assistant",
               "content": f"We also reviewed weekly totals sheet {i} after lunch.",
               "has_answer": False} for i in range(1, 6)],
        ],
    ],
    "answer_session_ids": ["sA"],
}


def main() -> int:
    DEMO_DIR.mkdir(parents=True, exist_ok=True)
    store = memory_store.MemoryStore(db_path=":memory:")
    turns = list(lme_data.iter_turns(DEMO_Q))
    store.ingest_turns(turns)
    gold_key = store.gold_index()[("sA", 1)]
    question = DEMO_Q["question"]

    # ---- 单轮（A 臂形态） ------------------------------------------------
    single = store.recall(question, 10)
    single_keys = [k for k, _s, _g in single]
    single_miss = gold_key not in single_keys

    # ---- multihop（C 形态） ----------------------------------------------
    results, trace = MultiHopRecall(store, k1=5, k_final=10,
                                    max_clues=3).recall(question, 10)
    mh_keys = [k for k, _s, _g in results]
    mh_hit = gold_key in mh_keys
    gold_rank = mh_keys.index(gold_key) + 1 if mh_hit else 0

    # ---- 对照打印 ---------------------------------------------------------
    print("=" * 64)
    print(f"问题: {question}")
    print(f"金标轮: session=sA turn=1  key={gold_key}")
    print(f"答案句: Maya Reyes contributed her signature quiche ...")
    print("-" * 64)
    print(f"单轮 top-10:  金标{'✗ miss' if single_miss else '✓ hit'}"
          f"（命中窗口 {len(single_keys)} 条，{'不含' if single_miss else '含'}答案轮）")
    print(f"multihop:     金标{'✓ hit' if mh_hit else '✗ miss'}"
          f"（第 {gold_rank} 位）  二轮查询 {len(trace['round2_queries'])} 条")
    for i, q2 in enumerate(trace["round2_queries"], start=1):
        print(f"  round2[{i}]: {q2}")
    print(f"  线索: {[c['text'] for c in trace['clues']]}")
    print(f"  二轮捞回 key 占比: "
          f"{trace_summary_share(trace):.0%}" if mh_keys else "  (空)")
    print("=" * 64)

    # ---- 断言（不成立 = 演示失败 = 退出码非 0） ---------------------------
    assert single_miss, "前提破坏：单轮应当 miss（假库构造失效，须修演示库）"
    assert mh_hit, "桥接失败：multihop 必须捞到金标轮"
    assert trace["key_rounds"][gold_key] == [2], "金标轮必须来自第二轮"
    assert any("Maya Reyes" in q for q in trace["round2_queries"])

    DEMO_DIR.joinpath("bridge_result.json").write_text(json.dumps({
        "question": question,
        "gold_key": gold_key,
        "single_turn": {"retrieved": single_keys, "gold_hit": not single_miss},
        "multihop": {"retrieved": mh_keys, "gold_hit": mh_hit,
                     "gold_rank": gold_rank,
                     "round2_queries": trace["round2_queries"],
                     "clues": trace["clues"],
                     "key_rounds": trace["key_rounds"]},
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"证据落盘: {DEMO_DIR / 'bridge_result.json'}")
    print("demo_multihop_bridge: PASS（单轮 miss → multihop hit，桥接成立）")
    store.close()
    return 0


def trace_summary_share(trace: dict) -> float:
    """最终列表里 round2 来源 key 占比（打印用）。"""
    kr = trace.get("key_rounds") or {}
    if not kr:
        return 0.0
    return sum(1 for rounds in kr.values() if 2 in rounds) / len(kr)


if __name__ == "__main__":
    sys.exit(main())
