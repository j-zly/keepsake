#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# ///
"""一键演示：会话摘要中间层（G 形态，GATES G3 依赖本文件名）。

stub LLM 端到端 3 题（零网络零依赖 —— ``ask`` 注入 callable）：灌入原始轮次 →
生成/读缓存摘要并注入（``SUMM:<sid>`` 键 + ``sess:``/``kind:summary`` 标签）→
检索（平铺 + F 装法各一路）→ 断言：每题 summ 计数字段在场、SUMM 键出现在
检索池或结果中、重跑缓存全额命中零请求。退出码 0 打印 DEMO_SUMM=PASS。

现场落 /home/claude_user/lme_demo_summ/（检索对照 JSON + 摘要缓存目录）。
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))       # scripts/benchmarks/longmemeval/
sys.path.insert(0, str(HERE / "tests"))    # tests/（mini_dataset）

import agg                                     # noqa: E402
import lme_data                                # noqa: E402
import run_bench                               # noqa: E402  # noqa 顺序保证 sys.path 先行
from memory_store import make_question_store   # noqa: E402
from mini_dataset import MINI_QUESTIONS        # noqa: E402
from summarize import (SessionSummarizer, inject_summaries,  # noqa: E402
                       summarize_question, summ_key)

DEMO_DIR = Path(os.environ.get("LME_DEMO_SUMM_DIR",
                               "/home/claude_user/lme_demo_summ"))


def _turns_by_sid(question: dict) -> dict:
    out: dict = {}
    for t in lme_data.iter_turns(question):
        out.setdefault(t.session_id, []).append(t)
    return out


def main() -> int:
    DEMO_DIR.mkdir(parents=True, exist_ok=True)
    cache_dir = DEMO_DIR / "summ_cache"

    # ---- stub LLM（零网络）：prompt 内容 → 确定性摘要文本 -----------------
    # 真会话的标志词面（mini 语料小，直接按词面回文；机制演示非质量结论）
    def _stub_ask(prompt: str) -> str:
        low = prompt.lower()
        if "banana" in low:
            return ("User said their favorite fruit is banana; assistant noted "
                    "bananas are rich in potassium.")
        if "pipeline" in low:
            return ("User is working on the data pipeline project this quarter; "
                    "user finished the data pipeline in March.")
        if "dashboard" in low:
            return "User started a new project about dashboards."
        if "hiking" in low or "nikon" in low:
            return "User enjoys hiking and photography; owns a Nikon Z6 camera."
        if "window seats" in low:
            return "User prefers window seats on flights."
        return "Stub session summary."

    summarizer = SessionSummarizer("http://127.0.0.1:1/v1", "stub-demo-model",
                                   cache_dir=cache_dir)
    summarizer.ask = _stub_ask                  # 注入点：零真网络

    # ---- 端到端：灌入 → 摘要 → 注入 → 检索 -------------------------------
    def run_all() -> list:
        rows = []
        for q in MINI_QUESTIONS:
            qid = str(q["question_id"])
            store = make_question_store(
                scoring_now=datetime(2024, 1, 1, tzinfo=timezone.utc))
            try:
                turns = list(lme_data.iter_turns(q))
                store.ingest_turns(turns)
                sids = list(q["haystack_session_ids"])
                summaries, counts = summarize_question(
                    qid, sids, _turns_by_sid(q), summarizer)
                inject_summaries(store, qid, summaries)
                flat_hits = store.recall(q["question"], 10)
                agg_hits, agg_trace = agg.SessionAggregator(
                    store, k1_pool_mul=3, k_final=10).recall(q["question"], 10)
                rows.append({
                    "question_id": qid,
                    "summ": counts,
                    "summ_keys": [summ_key(sid) for sid, _t in summaries],
                    "flat_retrieved": [k for k, _s, _g in flat_hits],
                    "agg_retrieved": [k for k, _s, _g in agg_hits],
                    "agg_trace": agg_trace,
                })
            finally:
                store.close()
        return rows

    rows = run_all()

    # ---- 断言（不成立 = 演示失败 = 退出码非 0） ---------------------------
    by_id = {r["question_id"]: r for r in rows}
    # ① 每题 summ 计数字段在场且数值自洽（stub 恒成功；demo 重入时缓存已热
    #    ⇒ cached_hits 可达 sessions_total —— 断言自洽性而非首次值）
    for q in MINI_QUESTIONS:
        qid = str(q["question_id"])
        r = by_id[qid]
        s = r["summ"]
        assert s["sessions_total"] == len(q["haystack_session_ids"]), (qid, s)
        assert s["sessions_done"] + s["failed"] == s["sessions_total"], (qid, s)
        assert s["failed"] == 0 and 0 <= s["cached_hits"] <= s["sessions_done"]
    # ② SUMM 键出现在检索池或结果中（平铺或聚合至少一路吃到）
    assert any(summ_key("s2") in (r["flat_retrieved"] + r["agg_retrieved"])
               for r in rows), "SUMM 键没有出现在任何检索窗口"
    # ③ 摘要条目归进本会话的组：灌摘要后的组数与不灌时同值（不另立门户）
    for q in MINI_QUESTIONS:
        r = by_id[str(q["question_id"])]
        base = _agg_sessions_without_summaries(q)
        assert r["agg_trace"]["n_sessions"] == base, \
            f"{q['question_id']}: 摘要条目另立门户（{r['agg_trace']['n_sessions']}" \
            f" != 基线 {base}）"
    # ④ 缓存断点续跑：第二次全量重跑，cached_hits 全额、零新增请求
    #    （首轮可能已命中热缓存 ⇒ 对比第二轮相对第一轮的请求增量）
    n_req_before = len(summarizer.requests)
    rows2 = run_all()
    assert len(summarizer.requests) == n_req_before, "缓存命中却发了新请求"
    for r1, r2 in zip(rows, rows2):
        assert r2["summ"]["cached_hits"] == r2["summ"]["sessions_total"]
        assert r1["flat_retrieved"] == r2["flat_retrieved"]   # 同摘要 ⇒ 同检索

    DEMO_DIR.joinpath("summ_demo_result.json").write_text(json.dumps({
        "rows": rows,
        "cache_dir": str(cache_dir),
        "note": "stub LLM（ask 注入），零网络；机制演示非质量结论",
    }, ensure_ascii=False, indent=1), encoding="utf-8")

    print("=" * 64)
    print("G 形态演示：会话摘要中间层（灌入 → 摘要 → 注入 → 检索）")
    for r in rows:
        summ_in = [k for k in r["flat_retrieved"] + r["agg_retrieved"]
                   if k.startswith("SUMM:")]
        print(f"  {r['question_id']}: 会话 {r['summ']['sessions_total']}"
              f" / 摘要 {r['summ']['sessions_done']}"
              f" / SUMM 键进窗 {summ_in or '—'}"
              f"  agg(n_sessions={r['agg_trace']['n_sessions']})")
    print(f"  缓存: {cache_dir}（重跑 cached_hits 全额、零新增请求 ✓）")
    print(f"证据落盘: {DEMO_DIR / 'summ_demo_result.json'}")
    print("demo_summarize: PASS")
    print("DEMO_SUMM=PASS")
    return 0


def _agg_sessions_without_summaries(question: dict) -> int:
    """对照组：不灌摘要时该题的 SessionAggregator 组数（归组不另立门户的锚）。"""
    store = make_question_store(
        scoring_now=datetime(2024, 1, 1, tzinfo=timezone.utc))
    try:
        store.ingest_turns(list(lme_data.iter_turns(question)))
        _h, trace = agg.SessionAggregator(store, k1_pool_mul=3,
                                          k_final=10).recall(
            question["question"], 10)
        return trace["n_sessions"]
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
