#!/usr/bin/env python3
"""KB 检索评测台（只读）—— kb_eval_harness_v1

在**指定 KB 库**上跑一组 golden 题（query → 唯一相关 doc id），输出
Recall@k（默认 k=1,5,10）/ nDCG@10 / MRR@10 与逐题命中位次。

🔴 **绝对不写库**：本脚本只调**只读原语** `kb.service.search_documents`
   （其内部只有 SELECT；本脚本不建临时表、不写任何表），并且**连接本身**
   就是只读的 —— DSN 追加 `options='-c default_transaction_read_only=on'`
   ⇒ 会话级只读事务，任何写语句都被 **服务端** 拒绝。评测污染不了知识库
   这件事由**数据库**保证，不靠调用方自觉。结果快照只落 `--out` 指定路径。

用法:
    python3 scripts/kb_eval.py \
        --golden evals/golden_kb_50.json \
        --dsn 'host=127.0.0.1 port=55432 dbname=keepsake_test user=tester' \
        --schema ks_kb_xxx --k 1,5,10 --out /tmp/kb_eval.json

    # 或用 keepsake 配置（storage.postgres.dsn / storage.postgres.schema）
    python3 scripts/kb_eval.py --golden ... --config ~/.config/keepsake/config.json --out /tmp/kb_eval.json
    python3 scripts/kb_eval.py --golden ... --validate-only    # 只校验 golden 集

逐题输出: {qid, query, rank_of_first_hit, hits}；单题异常不拖垮整轮（逐题
try/except，记 `error`）。命中定义：检索结果按 doc_id 去重后，前 k 条里
出现 golden 的 `relevant` doc id。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence
from urllib.parse import quote

# 源码树优先（与 scripts/recall_eval.py 同一套做法，见该文件顶部注释）：
# 在源码树里跑 ⇒ import 的就是正在改的代码；硬编码安装路径会让评测悄悄跑旧版本。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from keepsake.api import config as kb_config                             # noqa: E402
from keepsake.kb import service as kb_service                            # noqa: E402

DEFAULT_CONFIG = os.path.expanduser("~/.config/keepsake/config.json")
#: 生产语料导出路径（golden 校验器比对 relevant 用的 id 集；可用 --corpus 覆盖）
DEFAULT_CORPUS = Path.home() / "kb_eval_corpus.json"
#: nDCG / MRR 的截断深度（recall 的 k 档独立由 --k 给）
NDCG_K = 10

# ---------------------------------------------------------------------------
# 只读装配
# ---------------------------------------------------------------------------

READONLY_OPTION = "options='-c default_transaction_read_only=on'"
#: URI 形式的 DSN 走 query 参数，值要 URL 编码（空格→%20，=→%3D）
READONLY_URI_OPTION = "-c default_transaction_read_only=on"


def force_readonly_dsn(dsn: str) -> str:
    """把 DSN 钉成**会话级只读**（照 recall_eval.py 的同一把尺子）。

    libpq `options='-c default_transaction_read_only=on'` 是会话级只读事务
    （`SET` 写在事务里会随 commit 失效，所以只能走 conninfo）—— 任何
    INSERT/UPDATE/DELETE 都被 **服务端** 拒绝。已带该 options 的 DSN 原样返回。
    """
    if "default_transaction_read_only" in dsn:
        return dsn
    # URI 形式（postgresql://…）不能直接拼空格 conninfo —— libpq 会把整串当
    # dbname，报 `database "keepsake_test options='…'" does not exist`。
    # URI 必须走 query 参数：?options=-c%20default_transaction_read_only%3Don
    if dsn.startswith(("postgresql://", "postgres://")):
        sep = "&" if "?" in dsn else "?"
        return f"{dsn}{sep}options={quote(READONLY_URI_OPTION, safe='')}"
    return f"{dsn} {READONLY_OPTION}"


def apply_readonly(dsn: str) -> List[str]:
    """把 kb.service 的取数连接钉成只读，返回说明（进 JSON 输出，方便复核）。

    kb.service 的所有取数都走模块级 `connect()` ⇒ `_dsn()` 只读
    `KEEPSAKE_PG_DSN` 环境变量 —— 本进程内把它替换成带只读 options 的连接串
    即可，只影响评测进程自身，生产不受任何影响。
    """
    os.environ[kb_config.PG_DSN_ENV] = force_readonly_dsn(dsn)
    return [f"postgres: {READONLY_OPTION}（PG 服务端拒写）"]


# ---------------------------------------------------------------------------
# 指标（纯函数，手算对表见 tests/test_kb_eval.py）
# ---------------------------------------------------------------------------

def dedup_doc_ids(items: Sequence[Dict[str, Any]]) -> List[str]:
    """检索出参 → **doc 级去重**后的 doc_id 序列（保序，取首次出现位次）。

    search_documents 是 chunk 级命中（一篇文档多个块会占多个位次），doc 级
    去重后才谈「第几名是相关文档」。doc_id 统一转字符串比对（PG bigserial
    在出参里是 text，golden 里是整数）。
    """
    out: List[str] = []
    seen = set()
    for it in items:
        did = str(it.get("doc_id") or "")
        if did and did not in seen:
            seen.add(did)
            out.append(did)
    return out


def rank_of_first_hit(ranked: Sequence[str], relevant: Sequence[str]) -> Optional[int]:
    """第一个命中位次（1 起）；没命中 = None。"""
    rel = {str(r) for r in relevant}
    for i, did in enumerate(ranked, 1):
        if did in rel:
            return i
    return None


def recall_at_k(ranked: Sequence[str], relevant: Sequence[str], k: int) -> float:
    """doc 级去重后前 k 条是否**含**至少一个相关 doc（golden 每题唯一 ⇒ 0/1）。"""
    rel = {str(r) for r in relevant}
    return 1.0 if any(did in rel for did in ranked[:max(0, int(k))]) else 0.0


def dcg(ranked: Sequence[str], relevant: Sequence[str], k: int) -> float:
    """二值相关的 DCG@k：命中位次 i 的增益 1/log2(i+1)，未命中 = 0。"""
    rel = {str(r) for r in relevant}
    return sum(1.0 / math.log2(i + 1)
               for i, did in enumerate(ranked[:max(0, int(k))], 1) if did in rel)


def ndcg_at_k(ranked: Sequence[str], relevant: Sequence[str], k: int) -> float:
    """nDCG@k（二值相关）：DCG@k / IDCG@k；分母 0（题目无相关集）⇒ 定义 0。"""
    rel = [str(r) for r in relevant]
    idcg = dcg(rel, rel, k)  # 理想排序 = 相关文档全排在最前
    if idcg <= 0.0:
        return 0.0
    return dcg(ranked, rel, k) / idcg


def mrr_at_k(ranked: Sequence[str], relevant: Sequence[str], k: int) -> float:
    """MRR@k：第一个命中位次的倒数（截断在前 k 条），没命中 = 0。"""
    rank = rank_of_first_hit(ranked[:max(0, int(k))], relevant)
    return 1.0 / rank if rank else 0.0


def relevant_of(g: Dict[str, Any]) -> List[str]:
    return [str(r) for r in (g.get("relevant") or [])]


# ---------------------------------------------------------------------------
# golden 质量口径（出题纪律的机器判据，docs/kb-eval.md「出题纪律」同源；
# 测试与 G4 自检脚本共用这一份实现，不许各写各的）
# ---------------------------------------------------------------------------

#: ASCII 小写词 + 单个汉字（词元口径：`[a-z0-9]+` 按词切，汉字逐字拆）
_TOKEN_RE = re.compile(r"[a-z0-9]+|[一-鿿]")


def _clean_title(title: str) -> str:
    """doc 标题 → 参与重合率比对的干净标题。

    去掉 `xxx · ` 仓库前缀、目录路径、`.md`/`.py`/`.json` 等扩展名、
    `教你炒股票NN：` 章节号 —— 只留标题本身。
    """
    t = re.sub(r"^[^·]*·\s*", "", title or "")
    t = t.replace("\\", "/").rsplit("/", 1)[-1]
    t = re.sub(r"\.(md|py|json|sh|js|ts|txt)$", "", t)
    t = re.sub(r"^教你炒股票\d+[：:]", "", t)
    return t


def _query_tokens(query: str) -> set:
    """query 词元集：ASCII 小写词 + 单个汉字。"""
    return set(_TOKEN_RE.findall(str(query or "").lower()))


def _title_tokens(clean_title: str) -> set:
    """干净标题的词元集：ASCII 小写词 + 单个汉字。"""
    return set(_TOKEN_RE.findall(str(clean_title or "").lower()))


def title_overlap_ratio(query: str, title: str) -> float:
    """query 与相关 doc 标题的词元重合率 = |query ∩ 标题| / |query|。

    出题纪律：必须 < 0.5（query 几乎照抄标题 ⇒ 题太易，检索零判别力）。
    """
    qt = _query_tokens(query)
    if not qt:
        return 1.0
    return len(qt & _title_tokens(_clean_title(title))) / len(qt)


def _has_hanzi(query: str) -> bool:
    return bool(re.search(r"[一-鿿]", str(query or "")))


# ---------------------------------------------------------------------------
# golden 校验器（G2）
# ---------------------------------------------------------------------------

def validate_golden(golden: Any, corpus_ids: Sequence[int]) -> List[str]:
    """golden 集自校验，返回**人话错误列表**（空 = 通过）。规则（任务书口径）：

    * 题数 = 50；
    * qid 唯一；
    * 每题 `relevant` **恰好 1 个** id，且必须 ∈ corpus 的 id 集；
    * 同一 doc 最多被 2 题引用；
    * 每题有非空 `query`。

    语料缺失时 `_load_corpus` 直接退出 —— 校验器永远拿得到 id 集，
    「relevant ∈ corpus」与「题数 50」两道硬校验没有跳过路径（r2 起是硬口径）。
    """
    errs: List[str] = []
    if not isinstance(golden, list):
        return [f"golden 顶层必须是数组，实际 {type(golden).__name__}"]
    if len(golden) != 50:
        errs.append(f"题数必须是 50，实际 {len(golden)}")
    corpus = {str(c) for c in (corpus_ids or [])}
    seen_qids: Dict[str, int] = {}
    doc_use: Dict[str, int] = {}
    for i, q in enumerate(golden):
        if not isinstance(q, dict):
            errs.append(f"第 {i} 题不是对象")
            continue
        qid = str(q.get("qid") or "")
        if not qid:
            errs.append(f"第 {i} 题缺 qid")
        elif qid in seen_qids:
            errs.append(f"qid 重复：{qid!r}（第 {seen_qids[qid]} 与第 {i} 题）")
        else:
            seen_qids[qid] = i
        rel = q.get("relevant")
        if not isinstance(rel, list) or len(rel) != 1:
            errs.append(f"{qid}: relevant 必须恰好 1 个 id，实际 {rel!r}")
        else:
            rid = str(rel[0])
            if corpus and rid not in corpus:
                errs.append(f"{qid}: relevant id {rid} 不在 corpus 的 id 集里")
            doc_use[rid] = doc_use.get(rid, 0) + 1
        if not str(q.get("query") or "").strip():
            errs.append(f"{qid}: query 为空")
    for did, n in sorted(doc_use.items()):
        if n > 2:
            errs.append(f"doc {did} 被 {n} 题引用（上限 2）")
    return errs


def validate_golden_quality(golden: Sequence[Dict[str, Any]],
                            titles: Dict[str, str]) -> List[str]:
    """golden **质量**硬校验（r2 出题纪律，机器判据与 docs 同源）：

    * 全部 query 含汉字（纯英文题不行 —— 语料主体是中文知识库）；
    * 长度 8–40 字；
    * 与相关 doc 标题（清洗后）的词元重合率 < 50%（不许拿标题原文当 query）。

    `titles` = doc_id(str) → 原始标题；缺标题的 relevant id 记一条错。
    """
    errs: List[str] = []
    for i, q in enumerate(golden):
        qid = str(q.get("qid") or f"#{i}")
        query = str(q.get("query") or "")
        if not _has_hanzi(query):
            errs.append(f"{qid}: query 不含汉字（必须中文提问）：{query!r}")
        if not (8 <= len(query) <= 40):
            errs.append(f"{qid}: query 长度 {len(query)} 超出 8–40：{query!r}")
        rel = q.get("relevant") or []
        if len(rel) == 1:
            title = titles.get(str(rel[0]))
            if title is None:
                errs.append(f"{qid}: relevant id {rel[0]} 无标题可比（语料缺该 doc）")
                continue
            ratio = title_overlap_ratio(query, title)
            if ratio >= 0.5:
                errs.append(
                    f"{qid}: query 与标题词元重合率 {ratio:.0%} ≥50%（不许用标题原文当 query）：{query!r}")
    return errs


# ---------------------------------------------------------------------------
# 一轮评测（检索器可注入：真库走 search_documents，测试注入假检索器）
# ---------------------------------------------------------------------------

def run_eval(search: Callable[[str], Sequence[Dict[str, Any]]],
             golden: Sequence[Dict[str, Any]], ks: Sequence[int]) -> Dict[str, Any]:
    """跑一遍全部题。`search(query)` = 返回 items 列表的检索器。

    单题异常不拖垮整轮：逐题 try/except，记 `error`；指标分母只算**跑通**的题
    （error 题不冒充 0 分，也不把整轮报销）。
    检索器回包里的 `mode`（seg / hybrid / hybrid+rerank …）逐题透传，并在
    出参聚合为 `mode`（首题值）+ `modes`（全量去重列表）。
    """
    depth = max(max(ks) if ks else NDCG_K, NDCG_K)
    per_q: List[Dict[str, Any]] = []
    ranked_by_qid: Dict[str, List[str]] = {}
    modes: List[str] = []
    for g in golden:
        qid = str(g.get("qid") or "")
        query = str(g.get("query") or "")
        relevant = relevant_of(g)
        try:
            raw = search(query)
            # 检索器约定：返回 items 列表；真 search_documents 返回
            # {"mode":…, "items":[…]} 整包 —— 拆 items 评指标，mode 透传留痕。
            mode = ""
            if isinstance(raw, dict):
                mode = str(raw.get("mode") or "")
                raw = raw.get("items") or []
            items = list(raw or [])[:depth]
            ranked = dedup_doc_ids(items)
            ranked_by_qid[qid] = ranked
            rank = rank_of_first_hit(ranked, relevant)
            hits = [did for did in ranked if did in set(relevant)]
            per_q.append({"qid": qid, "query": query,
                          "rank_of_first_hit": rank, "hits": hits,
                          **({"mode": mode} if mode else {})})
            if mode and mode not in modes:
                modes.append(mode)
        except Exception as e:                        # noqa: BLE001 — 单题失败不拖垮整轮
            per_q.append({"qid": qid, "query": query,
                          "rank_of_first_hit": None, "hits": [],
                          "error": f"{type(e).__name__}: {e}"})

    ok = [x for x in per_q if not x.get("error")]
    n = len(ok) or 1
    metrics: Dict[str, float] = {}
    for k in ks:
        metrics[f"recall@{k}"] = round(sum(
            recall_at_k(ranked_by_qid.get(x["qid"], []), relevant_of(g), k)
            for x, g in zip(per_q, golden) if not x.get("error")) / n, 4)
    metrics[f"ndcg@{NDCG_K}"] = round(sum(
        ndcg_at_k(ranked_by_qid.get(x["qid"], []), relevant_of(g), NDCG_K)
        for x, g in zip(per_q, golden) if not x.get("error")) / n, 4)
    metrics[f"mrr@{NDCG_K}"] = round(sum(
        mrr_at_k(ranked_by_qid.get(x["qid"], []), relevant_of(g), NDCG_K)
        for x, g in zip(per_q, golden) if not x.get("error")) / n, 4)
    out: Dict[str, Any] = {"metrics": metrics, "questions": per_q}
    if modes:
        out["mode"] = modes[0]
        out["modes"] = modes
    return out


# ---------------------------------------------------------------------------
# 装配 / 入口
# ---------------------------------------------------------------------------

def _config_pg(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """keepsake 配置 JSON 里的 KB 连接段（storage.postgres.{dsn,schema}）。"""
    return ((cfg.get("storage") or {}).get("postgres") or {}) if isinstance(cfg, dict) else {}


def setup_backend(args: argparse.Namespace) -> List[str]:
    """按 `--dsn` / `--config` / 环境装配 kb.service 的取数连接（只动本进程 env）。

    优先级：--dsn > 配置文件 storage.postgres.dsn > 环境 KEEPSAKE_PG_DSN。
    --schema 显式给了就写 KEEPSAKE_PG_SCHEMA（kb.service 的 schema 单一来源）。
    返回只读说明（进 JSON meta，方便复核）。**这里不连库** —— 真正建连发生在
    第一次 search_documents。
    """
    dsn = str(args.dsn or "").strip()
    if not dsn:
        cfg_path = args.config or os.environ.get("KEEPSAKE_CONFIG") or DEFAULT_CONFIG
        p = Path(cfg_path).expanduser()
        cfg: Dict[str, Any] = {}
        if p.exists():
            cfg = json.loads(p.read_text(encoding="utf-8"))
        pg = _config_pg(cfg)
        dsn = str(pg.get("dsn") or "").strip()
        if args.schema:
            os.environ[kb_config.PG_SCHEMA_ENV] = args.schema
        elif pg.get("schema"):
            os.environ[kb_config.PG_SCHEMA_ENV] = str(pg["schema"])
    else:
        if args.schema:
            os.environ[kb_config.PG_SCHEMA_ENV] = args.schema
    dsn = dsn or os.environ.get(kb_config.PG_DSN_ENV, "")
    if not dsn:
        raise SystemExit("ERROR: KB DSN 未配置（--dsn / --config / KEEPSAKE_PG_DSN）")
    return apply_readonly(dsn)


def _load_corpus(path: str) -> List[int]:
    """语料 id 集（校验 relevant 用的）。**文件缺失 ⇒ 报错退出（return 2）**。

    r2 之前是「缺失就跳过 relevant∈corpus 与题数 50 两道硬校验」—— 在没有
    语料导出的机器上 `--validate-only` 会给出假绿灯。golden 50 题是硬口径，
    语料不在位就是校验失败，不许静默降级。
    """
    p = Path(path).expanduser()
    if not p.exists():
        print(f"ERROR: 语料文件不存在：{path} —— 无法校验 relevant ∈ corpus，"
              f"校验失败（先导出语料或用 --corpus 指对路径）", file=sys.stderr)
        raise SystemExit(2)
    data = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("documents") or data.get("corpus") or []
    return [d.get("id") for d in data if isinstance(d, dict) and d.get("id") is not None]


def main() -> int:
    ap = argparse.ArgumentParser(description="KB 检索评测台（只读）")
    ap.add_argument("--golden", required=True,
                    help="golden JSON: [{qid, query, relevant:[doc_id]}]")
    ap.add_argument("--dsn", default="", help="PG conninfo（追加会话级只读 options 后使用）")
    ap.add_argument("--config", default="",
                    help="keepsake 配置 JSON（storage.postgres.*；与 --dsn 二选一）")
    ap.add_argument("--schema", default="", help="KB schema 名（缺省读配置/环境，再退 public）")
    ap.add_argument("--corpus", default=str(DEFAULT_CORPUS),
                    help=f"语料 JSON（校验 relevant 用；默认 {DEFAULT_CORPUS}）")
    ap.add_argument("--k", default="1,5,10", help="recall 档位，逗号分隔（默认 1,5,10）")
    ap.add_argument("--limit", type=int, default=30,
                    help="每题检索条数（chunk 级；doc 去重后覆盖 k=10 与 nDCG/MRR@10 即可）")
    ap.add_argument("--validate-only", action="store_true", help="只校验 golden 集，不连库")
    ap.add_argument("--out", default="", help="输出 JSON 路径（快照只落这里）")
    args = ap.parse_args()

    ks = [int(x) for x in str(args.k).replace("，", ",").split(",") if x.strip()]
    if not ks:
        print("ERROR: --k 解析不出档位", file=sys.stderr)
        return 2

    golden = json.loads(Path(args.golden).read_text(encoding="utf-8"))
    corpus_ids = _load_corpus(args.corpus)
    errs = validate_golden(golden, corpus_ids)
    if errs:
        print("GOLDEN 校验失败：", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        return 2
    # 出题纪律硬校验（中文 / 8–40 字 / 标题重合率 <50%）；标题从语料导出取。
    corpus_data = json.loads(Path(args.corpus).expanduser().read_text(encoding="utf-8"))
    if isinstance(corpus_data, dict):
        corpus_data = corpus_data.get("documents") or corpus_data.get("corpus") or []
    titles = {str(d["id"]): str(d.get("title") or "")
              for d in corpus_data if isinstance(d, dict) and d.get("id") is not None}
    q_errs = validate_golden_quality(golden, titles)
    if q_errs:
        print("GOLDEN 质量校验失败（出题纪律）：", file=sys.stderr)
        for e in q_errs:
            print(f"  - {e}", file=sys.stderr)
        return 2
    print(f"golden 校验通过：{len(golden)} 题 / qid 唯一 / relevant 全在 corpus 内 / "
          f"每题恰好 1 个 / 单 doc ≤2 题 / 全中文 8–40 字 / 标题重合率 <50%")

    if args.validate_only:
        print("validate-only：不连库，到此为止。")
        return 0

    ro_notes = setup_backend(args)

    # search_documents 返回 {"mode":…, "items":[…]} —— 评测器只吃 items 列表
    result = run_eval(lambda q: kb_service.search_documents(query=q, limit=int(args.limit)),
                      golden, ks)
    ok_n = sum(1 for x in result["questions"] if not x.get("error"))
    result["meta"] = {
        "golden": args.golden, "ks": ks, "ndcg_k": NDCG_K, "limit": int(args.limit),
        "questions": len(golden), "evaluated": ok_n, "errors": len(golden) - ok_n,
        "schema": os.environ.get(kb_config.PG_SCHEMA_ENV, "public"),
        "read_only": ro_notes,
    }
    # 检索路 mode（seg / hybrid / hybrid+rerank …）：run_eval 聚合的首题值 +
    # 全量去重列表，逐题也带（见 run_eval）。
    if result.get("mode"):
        result["meta"]["mode"] = result["mode"]
    if result.get("modes"):
        result["meta"]["modes"] = result["modes"]

    out = args.out or "/tmp/kb_eval.json"
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    metrics = result["metrics"]
    lines = [
        f"schema={result['meta']['schema']}  题={len(golden)}（跑通 {ok_n} / 错 {result['meta']['errors']}）"
        f"  limit={args.limit}"
        + (f"  mode={result['meta']['mode']}" if result["meta"].get("mode") else ""),
        f"只读：{'; '.join(ro_notes)}",
        "  ".join(f"{m}={v}" for m, v in metrics.items()),
        "逐题：",
    ]
    for x in result["questions"]:
        if x.get("error"):
            mark, rank = "ERR ", "-"
        elif x["rank_of_first_hit"]:
            mark, rank = "HIT ", str(x["rank_of_first_hit"])
        else:
            mark, rank = "MISS", "-"
        lines.append(f"  [{mark}] rank={rank}  {x['qid']}  {x['query']}"
                     + (f"  ERR={x['error']}" if x.get("error") else ""))
    txt = "\n".join(lines)
    Path(str(out).rsplit(".", 1)[0] + ".txt").write_text(txt + "\n", encoding="utf-8")
    print(txt)
    print(f"\nJSON: {out}")
    print(f"人读: {str(out).rsplit('.', 1)[0]}.txt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
