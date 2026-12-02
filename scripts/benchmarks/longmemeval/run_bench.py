#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# ///
"""LongMemEval 基准 harness 主入口（离线自洽；真实答题由主脑收口阶段执行）。

用法（GATES 依赖这些旗标名，不许改拼写）::

    python3 run_bench.py --dataset <json路径> --limit N --reader mock \
        --out <输出目录> --mode retrieve|closed-book --k 10

流程：逐题 → 灌入该题 haystack → recall(query, top-k) → 按 k 条片段拼上下文
（每条带日期头）→ 交给 reader → 收集假设。

输出（--out 目录下两文件）:
  hypotheses.jsonl  每行 {"question_id", "hypothesis"} —— 官方 evaluate_qa.py 兼容形状
  retrieval.jsonl   每行含 question_id / question_type / retrieved / gold_hits /
                    recall_at_k / first_hit_rank / num_gold / is_abstention
                    （弃权题照跑照记，num_gold=0 是它的天然形态）
                    带 --multihop 时每行另有 multihop 摘要字段（round2_queries /
                    round2_hits / round2_share / clues / noop）——缺省关时无此字段，
                    行形状与基线逐字节一致。
                    带 --agg session 时每行另有 agg 摘要字段（pool_size /
                    n_sessions / sessions_kept / evicted_partial）——缺省 none
                    时无此字段，行形状与基线逐字节一致。
                    带 --gate coverage 时每行另有 gate 摘要字段（pool_size /
                    need / k_final / coverage_ratio）——缺省 none 时无此字段，
                    行形状与基线逐字节一致。--gate 与 --agg / --multihop
                    三者互斥（叠加口径未在基准上验证过）。

续跑：已出现在输出文件里的 question_id 直接跳过（--limit 计数仍含跳过题）；
单题任何异常记到 stderr 并继续，不许一条拖垮整轮。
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
from memory_store import MemoryStore, make_question_store
from multihop import MultiHopRecall, trace_summary
from agg import SessionAggregator, agg_summary
from evidence_gate import EntityQuery, gate_summary
from summarize import (SessionSummarizer, inject_summaries,  # noqa: F401 —
                       summarize_question, summ_key)          # G 形态加料器

# ---------------------------------------------------------------------------
# Reader 两档
# ---------------------------------------------------------------------------


class MockReader:
    """确定性读题器：把第一条命中片段的原文前 200 字符原样当答案返回。

    供管线自证（灌库→检索→拼上下文→产假设全链路走通且可离线复现）；
    **不是**真答题器 —— closed-book 模式下返回固定哨兵串，供对照
    「检索增益」用。
    """

    name = "mock"
    needs_context = True

    def answer(self, question: str, contexts: List[str]) -> str:
        if not contexts:
            return ""
        return contexts[0][:200]


class OpenAIReader:
    """OpenAI 兼容 chat/completions 读题器（预留档，本单不实测真服务）。

    旗标：--reader-base-url / --reader-model / --reader-key-file。
    离线假服务测试见 tests/test_openai_reader.py（stdlib http.server）。
    """

    name = "openai"
    needs_context = True

    def __init__(self, base_url: str, model: str, key_file: str,
                 timeout_s: float = 60.0):
        if not base_url or not model:
            raise ValueError("reader=openai 需要 --reader-base-url 与 --reader-model")
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._timeout_s = float(timeout_s)
        # 密钥只从文件读（与 keepsake 凭据纪律同款：明文不进命令行/配置）
        key = ""
        if key_file:
            kf = Path(key_file).expanduser()
            if not kf.is_file():
                raise ValueError(f"--reader-key-file 不存在: {kf}")
            key = kf.read_text(encoding="utf-8").strip()
        self._api_key = key

    # --- 请求/解析拆成两个纯函数，供离线假服务测试直接断言形状 ---

    def build_request(self, question: str, contexts: List[str]) -> Tuple[str, bytes, Dict[str, str]]:
        """(url, body, headers) —— chat/completions 请求形状单点。"""
        ctx_block = "\n\n".join(contexts) if contexts else "(no context)"
        body = json.dumps({
            "model": self._model,
            "messages": [
                {"role": "system",
                 "content": "Answer the question using the conversation "
                            "history below. Reply with the answer only."},
                {"role": "user",
                 "content": f"{ctx_block}\n\nQuestion: {question}"},
            ],
            "temperature": 0,
        }).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return f"{self._base_url}/chat/completions", body, headers

    def parse_response(self, status: int, payload: bytes) -> str:
        """HTTP 状态码 + 响应体 → 假设文本。非 200 / 形状坏 ⇒ RuntimeError。"""
        if status != 200:
            raise RuntimeError(f"reader HTTP {status}")
        data = json.loads(payload.decode("utf-8"))
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as e:
            raise RuntimeError(f"reader 响应形状坏（choices[0].message.content 缺失）: {e}")
        return str(content).strip()

    def answer(self, question: str, contexts: List[str]) -> str:
        # stdlib urllib（本 harness 零第三方依赖）；url 只许指向
        # --reader-base-url 显式给的服务。
        url, body, headers = self.build_request(question, contexts)
        req: Any = _url_request(url, data=body, headers=headers, method="POST")
        try:
            with _url_open(req, timeout=self._timeout_s) as resp:
                return self.parse_response(resp.status, resp.read())
        except RuntimeError:
            raise
        except Exception as e:      # noqa: BLE001 — 网络/超时统一转可读错误
            raise RuntimeError(f"reader 调用失败: {type(e).__name__}: {e}") from e


# urllib 间接层（tests 用 monkeypatch 打点，避免真网络）
def _url_request(url: str, data: bytes, headers: Dict[str, str], method: str) -> Any:
    from urllib.request import Request
    return Request(url, data=data, headers=headers, method=method)


def _url_open(req: Any, timeout: float) -> Any:
    from urllib.request import urlopen
    return urlopen(req, timeout=timeout)


def make_reader(args: argparse.Namespace) -> Any:
    if args.reader == "mock":
        return MockReader()
    if args.reader == "openai":
        return OpenAIReader(args.reader_base_url, args.reader_model,
                            args.reader_key_file)
    raise ValueError(f"未知 reader: {args.reader}（可选 mock|openai）")


# ---------------------------------------------------------------------------
# 上下文拼装
# ---------------------------------------------------------------------------


def build_context(hit_keys: List[str], fragments_by_key: Dict[str, str],
                  k: int) -> List[str]:
    """按命中序拼 k 条片段上下文，每条带日期头（用 recall 顺序，金标与否不打标）。"""
    ctx: List[str] = []
    for key in hit_keys[:k]:
        text = fragments_by_key.get(key)
        if text:
            ctx.append(text)
    return ctx


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def load_done_ids(out_dir: Path) -> set:
    """读已产出假设的 question_id 集合（续跑跳过判据）。"""
    done: set = set()
    hyp = out_dir / "hypotheses.jsonl"
    if not hyp.is_file():
        return done
    with hyp.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                qid = json.loads(line).get("question_id")
                if qid:
                    done.add(str(qid))
            except json.JSONDecodeError:
                continue      # 坏行不挡续跑（metrics 侧容忍缺行）
    return done


def append_jsonl(path: Path, obj: Dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def run_question(question: Dict[str, Any], store: MemoryStore,
                 reader: Any, mode: str, k: int,
                 multihop: bool = False,
                 agg: str = "none",
                 gate: str = "none",
                 summarizer: Optional[Any] = None
                 ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """单题：灌库 → [摘要加料] → 检索 → 拼上下文 → reader → (假设行, 检索行)。

    🔴 store 必须是**本题专属**的空库（``make_question_store`` 工厂，用完 close）
    —— LongMemEval 的检索测量是 per-question 的，num_gold / recall@k 分母 /
    BM25 的 df 统计都以本题 haystack 为全集，跨题共享库会互相污染。

    ``multihop=True`` 时 recall 走 :class:`multihop.MultiHopRecall` 二轮词法
    聚合（store 被 wrap，灌库/close 面不变）；retrieval 行多带一个 ``multihop``
    摘要字段。缺省 False ⇒ 走原单轮路，行为与基线逐字节一致。

    ``agg="session"`` 时 recall 走 :class:`agg.SessionAggregator` 会话分组聚合
    （D 形态，store 被 wrap，灌库/close 面不变）；retrieval 行多带一个 ``agg``
    摘要字段。缺省 "none" ⇒ 与基线逐字节一致。

    ``gate="coverage"`` 时 recall 走 :class:`evidence_gate.EntityQuery` 证据
    充分性闸门（E 形态，store 被 wrap，灌库/close 面不变）；retrieval 行多带
    一个 ``gate`` 摘要字段。缺省 "none" ⇒ 与基线逐字节一致。
    三者互斥：叠加口径未在基准上验证过，harness 入口直接报错。

    ``summarizer`` 非 None 时（G 形态加料）：灌入原始轮次**之后**、检索
    **之前**，逐会话生成/读缓存摘要并作为额外条目注入（``SUMM:<sid>`` 键 +
    ``sess:`` 标签 ⇒ F/agg/gate 的归组逻辑自然吃到）；retrieval 行多带一个
    ``summ`` 计数字段 ``{sessions_total, sessions_done, failed, cached_hits}``
    （数字卫生全 int）。None ⇒ 完全跳过摘要路径，行为与基线逐字节一致
    （``--summarize`` 缺省关的回归锁）。摘要与 ``--agg/--gate/--multihop``
    不互斥 —— 它是加料不是换装法，任何形态都能叠加。
    """
    qid = str(question["question_id"])
    turns = list(iter_turns(question))
    store.ingest_turns(turns)

    summ_field: Optional[Dict[str, Any]] = None
    if summarizer is not None:
        # G 形态加料：按会话分组 → 逐会话摘要（缓存优先）→ 注入为额外条目。
        # 失败的会话宁缺毋滥跳过（不进 summaries，不挡题）。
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
    # 金标分母 = 本题 haystack 里 has_answer=true 的轮数（弃权题天然 0 ⇒
    # recall_at_k=None），与 store 的灌库面严格同源（同走 iter_turns 口径）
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
    ap = argparse.ArgumentParser(description="LongMemEval 离线基准 harness")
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
    ap.add_argument("--multihop", dest="multihop", action="store_true",
                    default=False,
                    help="C 形态：二轮词法聚合检索（第一轮命中抽线索改写查询再打"
                         "一轮，RRF 合并；缺省关 = 单轮，行为与基线逐字节一致）")
    ap.add_argument("--agg", dest="agg", choices=["none", "session"], default="none",
                    help="D 形态：会话分组聚合（候选池放大按会话归组填充；"
                         "缺省 none = 逐轮平铺，行为与基线逐字节一致；"
                         "与 --multihop 互斥）")
    ap.add_argument("--gate", dest="gate", choices=["none", "coverage"], default="none",
                    help="E 形态：证据充分性闸门（覆盖率信号决定每题装几条，"
                         "下限 k_min=3、上限 k_max=20；缺省 none = 固定 k 条，"
                         "行为与基线逐字节一致；与 --agg / --multihop 互斥）")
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
    # G 形态加料器：--summarize 开 ⇒ 三旗标齐才造（--summary-base-url /
    # --summary-model 必填，缺 ⇒ argparse 报错不静默降级）；缺省关 = None，
    # 摘要路径完全跳过。缓存目录缺省 <out>/summ_cache/。
    summarizer: Optional[SessionSummarizer] = None
    if args.summarize:
        if not (args.summary_base_url and args.summary_model):
            ap.error("--summarize 需要 --summary-base-url 与 --summary-model")
        cache_dir = (Path(args.summary_cache_dir) if args.summary_cache_dir
                     else out_dir / "summ_cache")
        summarizer = SessionSummarizer(
            args.summary_base_url, args.summary_model,
            key_file=args.summary_key_file, timeout_s=args.summary_timeout,
            max_retries=2, cache_dir=cache_dir)
    n_run = n_skip = n_fail = 0
    for q in questions:
        qid = str(q["question_id"])
        if qid in done:
            n_skip += 1
            continue
        # 评分时钟钉在每题 question_date：检索语义 =
        # 「若该题在原题日期被问出」；且跨轮跨天可复现
        qdate = parse_question_date(q.get("question_date", ""))
        store = make_question_store(
            scoring_now=qdate or datetime(2024, 1, 1, tzinfo=timezone.utc))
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
        finally:
            store.close()           # 每题独立临时库，用完即清（零落盘残留）
        append_jsonl(hyp_path, hyp_row)
        append_jsonl(ret_path, ret_row)
        n_run += 1

    print(f"run_bench: dataset={args.dataset} reader={reader.name} mode={args.mode} "
          f"k={args.k} multihop={'on' if args.multihop else 'off'} "
          f"agg={args.agg} gate={args.gate} "
          f"summ={'on(' + args.summary_model + ')' if summarizer else 'off'} "
          f"| 跑通 {n_run} / 跳过(续跑) {n_skip} / 失败 {n_fail} "
          f"/ 总题 {len(questions)}")
    print(f"run_bench: 输出 {hyp_path} + {ret_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
