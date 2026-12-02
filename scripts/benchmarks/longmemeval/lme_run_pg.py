#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# ///
"""LongMemEval PG 臂入口 —— 复刻 run_bench.py 主流程，检索后端换成生产 PG。

🔴 **不改 run_bench.py 本体**（任务书红线：挂新臂走新文件）：本文件把
run_bench 的「逐题 → 灌库 → 检索 → 拼上下文 → reader → 收集假设」主流程
原样复刻，只把 ``memory_store.make_question_store`` 换成
``backend_pg.make_question_store``（每题独立临时库，跑完即 DROP）。

上下文拼装 / 输出形状 / 续跑语义与 run_bench **逐字同口径**（hypotheses.jsonl
官方 evaluate_qa.py 兼容 + retrieval.jsonl 逐轮检索指标），两臂数据可同表对照。

旗标：与 run_bench 相同的一套（--dataset/--limit/--reader/--out/--mode/--k）+
PG 臂专属三旗标（--embed-base-url/--embed-model/--embed-key-file，传了 =
BM25+KNN 混合路，不传 = BM25 单路）+ ``--multihop``（C 形态二轮词法聚合，
缺省关 = 单轮与基线逐字节一致；开启时 retrieval 行新增 ``multihop`` 摘要
字段，sqlite/PG 两臂字段同形）+ ``--agg session``（D 形态会话分组聚合，
缺省 none = 逐轮平铺与基线逐字节一致；开启时 retrieval 行新增 ``agg`` 摘要
字段，两臂同形；与 ``--multihop`` 互斥）+ ``--gate coverage``（E 形态证据
充分性闸门，缺省 none = 固定 k 条与基线逐字节一致；开启时 retrieval 行新增
``gate`` 摘要字段，两臂同形；与 ``--agg`` / ``--multihop`` 互斥）。
DSN 从环境变量 ``KEEPSAKE_PG_DSN`` 读。
"""

from __future__ import annotations

import argparse
import json
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lme_data import (is_abstention, iter_turns,
                      load_questions, parse_question_date)
# reader 两档复用 run_bench 的实现（MockReader / OpenAIReader / make_reader）
from run_bench import build_context, load_done_ids, make_reader
from backend_pg import make_question_store
from multihop import MultiHopRecall, trace_summary
from agg import SessionAggregator, agg_summary
from evidence_gate import EntityQuery, gate_summary
from summarize import (SessionSummarizer, inject_summaries,  # noqa: F401 —
                       summarize_question, summ_key)          # G 形态加料器

# ---------------------------------------------------------------------------
# 上下文拼装复用 run_bench.build_context（同一份实现，两臂同形上下文）
# ---------------------------------------------------------------------------


def run_question(question: Dict[str, Any], store: Any,
                 reader: Any, mode: str, k: int,
                 multihop: bool = False,
                 agg: str = "none",
                 gate: str = "none",
                 summarizer: Optional[Any] = None
                 ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """单题：灌库 → [摘要加料] → 检索 → 拼上下文 → reader → (假设行, 检索行)。

    与 run_bench.run_question 逐字同口径（金标分母 = 本题 has_answer=true 的
    轮数；弃权题照跑照记；recall_at_k 分母 0 ⇒ None）。store 必须是本题专属
    空库（make_question_store 工厂，用完 close）。

    ``multihop=True`` 时 recall 走 MultiHopRecall 二轮词法聚合（与 sqlite 臂
    同一套包装，wrap 只包检索面、灌库/close 不变）；retrieval 行多带
    ``multihop`` 摘要字段。缺省 False ⇒ 原单轮路，与基线逐字节一致。

    ``agg="session"`` 时 recall 走 SessionAggregator 会话分组聚合（D 形态，
    与 sqlite 臂同一套包装）；retrieval 行多带 ``agg`` 摘要字段。缺省
    "none" ⇒ 与基线逐字节一致。

    ``gate="coverage"`` 时 recall 走 EntityQuery 证据充分性闸门（E 形态，
    与 sqlite 臂同一套包装）；retrieval 行多带 ``gate`` 摘要字段。缺省
    "none" ⇒ 与基线逐字节一致。三者互斥（叠加口径未验证）。

    ``summarizer`` 非 None 时（G 形态加料，与 sqlite 臂同口径）：灌库后、
    检索前逐会话生成/读缓存摘要并注入（``SUMM:<sid>`` 键 + ``sess:`` 标签）；
    retrieval 行多带 ``summ`` 计数字段。None ⇒ 与基线逐字节一致。摘要与
    ``--agg/--gate/--multihop`` 不互斥（加料，不是换装法）。
    """
    qid = str(question["question_id"])
    turns = list(iter_turns(question))
    store.ingest_turns(turns)

    summ_field: Optional[Dict[str, Any]] = None
    if summarizer is not None:
        sids = list(question.get("haystack_session_ids") or [])
        turns_by_sid: Dict[str, list] = {}
        for t in turns:
            turns_by_sid.setdefault(t.session_id, []).append(t)
        summaries, counts = summarize_question(qid, sids, turns_by_sid,
                                               summarizer)
        inject_summaries(store, qid, summaries)
        summ_field = counts

    mh_field: Optional[Dict[str, Any]] = None
    agg_field: Optional[Dict[str, Any]] = None
    gate_field: Optional[Dict[str, Any]] = None
    if multihop:
        hop = MultiHopRecall(store)
        hits, mh_trace = hop.recall(question["question"], k)
        mh_field = trace_summary(mh_trace)
    elif agg == "session":
        aggregator = SessionAggregator(store)
        hits, agg_trace = aggregator.recall(question["question"], k)
        agg_field = agg_summary(agg_trace)
    elif gate == "coverage":
        gated = EntityQuery(store)
        hits, gate_trace = gated.recall(question["question"], k)
        gate_field = gate_summary(gate_trace)
    else:
        hits = store.recall(question["question"], k)
    hit_keys = [h[0] for h in hits]
    ctx = build_context(hit_keys, store.render_texts(hit_keys), k)

    if mode == "closed-book":
        ctx = []                      # 对照组：不给检索上下文
    hypothesis = reader.answer(question["question"], ctx)

    gold_hits = sum(1 for _, _, g in hits if g is True)
    first_hit_rank = 0                 # 0 = 无命中（0 起 rank 的哨兵见 metrics.py）
    for i, (_, _, g) in enumerate(hits, start=1):
        if g is True:
            first_hit_rank = i
            break
    num_gold = sum(1 for t in turns if t.gold)

    hyp_row = {"question_id": qid, "hypothesis": hypothesis}
    ret_row = {
        "question_id": qid,
        "question_type": str(question.get("question_type", "")),
        "is_abstention": is_abstention(question),
        "retrieved": hit_keys,
        "gold_hits": gold_hits,
        "num_gold": num_gold,
        "recall_at_k": (gold_hits / num_gold) if num_gold else None,
        "first_hit_rank": first_hit_rank,
        "k": k,
        "mode": mode,
    }
    if mh_field is not None:
        ret_row["multihop"] = mh_field
    if agg_field is not None:
        ret_row["agg"] = agg_field
    if gate_field is not None:
        ret_row["gate"] = gate_field
    if summ_field is not None:
        ret_row["summ"] = summ_field
    return hyp_row, ret_row


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="LongMemEval PG 臂（生产后端对照）")
    ap.add_argument("--dataset", required=True, help="LongMemEval oracle/s JSON 路径")
    ap.add_argument("--limit", type=int, default=0,
                    help="只跑前 N 题（0 = 全部）")
    ap.add_argument("--reader", choices=["mock", "openai"], default="mock")
    ap.add_argument("--out", required=True, help="输出目录（两 jsonl 落这里）")
    ap.add_argument("--mode", choices=["retrieve", "closed-book"], default="retrieve")
    ap.add_argument("--k", type=int, default=10, help="检索片段数")
    ap.add_argument("--reader-base-url", dest="reader_base_url", default="",
                    help="openai 档：chat/completions 基址")
    ap.add_argument("--reader-model", dest="reader_model", default="",
                    help="openai 档：模型名")
    ap.add_argument("--reader-key-file", dest="reader_key_file", default="",
                    help="openai 档：密钥文件（明文不进命令行）")
    ap.add_argument("--embed-base-url", dest="embed_base_url", default="",
                    help="PG 臂嵌入器：OpenAI 兼容 /embeddings 基址（缺省 = BM25 单路）")
    ap.add_argument("--embed-model", dest="embed_model", default="",
                    help="PG 臂嵌入器：模型名（须在主包 _MODEL_DIMENSIONS 登记，如 baai/bge-m3）")
    ap.add_argument("--embed-key-file", dest="embed_key_file", default="",
                    help="PG 臂嵌入器：密钥文件（明文不进命令行）")
    ap.add_argument("--dsn", dest="dsn", default="",
                    help="显式 DSN（缺省读环境变量 KEEPSAKE_PG_DSN）")
    ap.add_argument("--multihop", dest="multihop", action="store_true",
                    default=False,
                    help="C 形态：二轮词法聚合检索（缺省关 = 单轮，与基线逐字节"
                         "一致；开启时 retrieval 行新增 multihop 摘要字段）")
    ap.add_argument("--agg", dest="agg", choices=["none", "session"], default="none",
                    help="D 形态：会话分组聚合（缺省 none = 逐轮平铺，与基线"
                         "逐字节一致；开启时 retrieval 行新增 agg 摘要字段；"
                         "与 --multihop 互斥）")
    ap.add_argument("--gate", dest="gate", choices=["none", "coverage"], default="none",
                    help="E 形态：证据充分性闸门（覆盖率信号决定每题装几条，"
                         "下限 k_min=3、上限 k_max=20；缺省 none = 固定 k 条，"
                         "与基线逐字节一致；开启时 retrieval 行新增 gate 摘要"
                         "字段；与 --agg / --multihop 互斥）")
    ap.add_argument("--summarize", dest="summarize", action="store_true",
                    default=False,
                    help="G 形态加料：每会话预生成一条 LLM 摘要作为额外记忆条目"
                         "注入（键 SUMM:<sid>、tags 带 sess:<sid>+kind:summary），"
                         "F/agg/gate 装法下按会话归组以「一条顶十条」密度进窗；"
                         "缺省关 = 行为与基线逐字节一致；与 --agg/--gate/"
                         "--multihop 不互斥（加料，不是换装法）")
    ap.add_argument("--summary-base-url", dest="summary_base_url", default="",
                    help="G 形态：OpenAI 兼容 chat/completions 基址（摘要生成用）")
    ap.add_argument("--summary-model", dest="summary_model", default="",
                    help="G 形态：摘要模型名（进磁盘缓存键 —— 换模型即重生成）")
    ap.add_argument("--summary-key-file", dest="summary_key_file", default="",
                    help="G 形态：密钥文件（明文不进命令行）")
    ap.add_argument("--summary-timeout", dest="summary_timeout", type=float,
                    default=60.0, help="G 形态：单摘要请求超时秒数")
    ap.add_argument("--summary-cache-dir", dest="summary_cache_dir", default="",
                    help="G 形态：摘要磁盘缓存目录（缺省 <out>/summ_cache/；"
                         "命中不发请求 —— 断点续跑的关键）")
    args = ap.parse_args(argv)
    if args.multihop and args.agg == "session":
        ap.error("--multihop 与 --agg session 互斥（D 形态池名次按单轮 recall "
                 "设计，叠加形态未在基准上验证）")
    if args.gate == "coverage" and (args.multihop or args.agg == "session"):
        ap.error("--gate coverage 与 --agg session / --multihop 互斥（E 形态"
                 "覆盖判据按单轮池名次设计，叠加形态未在基准上验证）")

    questions = load_questions(args.dataset)
    if args.limit and args.limit > 0:
        questions = questions[: args.limit]

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    hyp_path = out_dir / "hypotheses.jsonl"
    ret_path = out_dir / "retrieval.jsonl"
    done = load_done_ids(out_dir)

    reader = make_reader(args)
    # G 形态加料器：--summarize 开 ⇒ 三旗标齐才造；缺省关 = None（摘要路径
    # 完全跳过）。缓存目录缺省 <out>/summ_cache/。
    summarizer: Optional[Any] = None
    if args.summarize:
        if not (args.summary_base_url and args.summary_model):
            ap.error("--summarize 需要 --summary-base-url 与 --summary-model")
        cache_dir = (Path(args.summary_cache_dir) if args.summary_cache_dir
                     else out_dir / "summ_cache")
        summarizer = SessionSummarizer(
            args.summary_base_url, args.summary_model,
            key_file=args.summary_key_file, timeout_s=args.summary_timeout,
            max_retries=2, cache_dir=cache_dir)
    # 嵌入器：三旗标齐 --embed-base-url/--embed-model 才造（key-file 可空 =>
    # 主包按「无凭据」降级为纯 BM25 路）；缺省 = 纯 BM25 路
    embedder = None
    if args.embed_base_url and args.embed_model:
        from backend_pg import make_embedder
        embedder = make_embedder(args.embed_base_url, args.embed_model,
                                 args.embed_key_file)

    n_run = n_skip = n_fail = 0
    for q in questions:
        qid = str(q["question_id"])
        if qid in done:
            n_skip += 1
            continue
        # 评分时钟钉在每题 question_date（与 sqlite 臂同语义：检索 =
        # 「若该题在原题日期被问出」；跨轮跨天可复现）
        qdate = parse_question_date(q.get("question_date", ""))
        store = make_question_store(
            scoring_now=qdate or datetime(2024, 1, 1, tzinfo=timezone.utc),
            embedder=embedder, dsn=args.dsn)
        try:
            hyp_row, ret_row = run_question(q, store, reader, args.mode, args.k,
                                            multihop=args.multihop, agg=args.agg,
                                            gate=args.gate,
                                            summarizer=summarizer)
        except Exception as e:      # noqa: BLE001 — 单题失败记错继续
            n_fail += 1
            print(f"[fail] {qid}: {type(e).__name__}: {e}", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            continue
        try:
            store.close()           # 每题独立临时库，用完即销毁（失败留库并报名）
        except Exception as e:      # noqa: BLE001 — 销毁失败不挡后续题
            print(f"[cleanup] {qid}: 临时库销毁异常 {type(e).__name__}: {e}",
                  file=sys.stderr)
        with hyp_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(hyp_row, ensure_ascii=False) + "\n")
        with ret_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(ret_row, ensure_ascii=False) + "\n")
        n_run += 1

    print(f"lme_run_pg: dataset={args.dataset} reader={reader.name} mode={args.mode} "
          f"k={args.k} embed={'on(' + args.embed_model + ')' if embedder else 'off(bm25-only)'} "
          f"multihop={'on' if args.multihop else 'off'} "
          f"agg={args.agg} gate={args.gate} "
          f"summ={'on(' + args.summary_model + ')' if summarizer else 'off'} "
          f"| 跑通 {n_run} / 跳过(续跑) {n_skip} / 失败 {n_fail} / 总题 {len(questions)}")
    print(f"lme_run_pg: 输出 {hyp_path} + {ret_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
