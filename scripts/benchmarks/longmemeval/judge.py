# /// script
# requires-python = ">=3.12"
# ///
"""官方判分客户端 —— LongMemEval judge（OpenAI 兼容，模板逐字内置）。

判分模板 = 官方 evaluate_qa.py 的五段 prompt **逐字内置**（勿改写勿重排空白；
standard / temporal-reasoning 两段首段带句尾空格，属原文，不许 trim）。
路由规则镜像官方 evaluate_qa.py::

    abstention 题（question_id 以 _abs 结尾）→ abstention 模板
    temporal-reasoning                     → temporal 模板（宽宥 off-by-one）
    knowledge-update                       → knowledge-update 模板
    single-session-preference              → preference 模板（rubric 判据）
    其余可答题                              → standard 模板

三个槽：Question=题面 / Correct Answer|Rubric|Explanation=数据集 answer 字段 /
Model Response=reader 假设。模板占位用 ``format()`` 槽位填充（题面含 ``{}``
时 ``str.format`` 会炸 —— 所以这里**不用** ``.format``，用手工三段拼接）。

回答解析：strip+lower 后取**首个** yes/no 词；归一化层取不到再走兜底层
（词边界正则取首个独立出现的 yes/no 词，忽略大小写与首尾符号）；仍判不出
记 unparsed（单列计数，不算对也不算错）。逐题缓存
``<out>/judge_cache/<question_id>.json``，重跑跳过。

两层重试，不许一条拖垮整轮：
* 网络失败（HTTP 非 200 / 超时 / 形状坏）：单题 3 次退避重试后记错继续
  （→ scorecard 的 judge_failed 桶）。
* 解析失败（有回答但判不出 yes/no，含空正文）：自动追加重问，prompt 尾部
  追加一行 ``Answer with exactly one word: yes or no.`` 重发，最多补 2 轮；
  每轮结果进 judge_cache（缓存键 ``<qid>#a<k>``，attempt 序号进键），最终态
  覆盖式记 ``<qid>.json``。重问后仍判不出 → unparsed 桶 —— 与网络失败分桶，
  不许混。

零真实外呼的测试见 tests/test_realscore.py（stdlib http.server 假服务）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lme_data import is_abstention, load_questions

# ---------------------------------------------------------------------------
# 官方判分模板（逐字内置 —— 与任务书附录逐字节一致，测试比对锚点）
# ---------------------------------------------------------------------------

_TEMPLATE_STD_HEAD = """I will give you a question, a correct answer, and a response from a model. Please answer yes if the response contains the correct answer. Otherwise, answer no. If the response is equivalent to the correct answer or contains all the intermediate steps to get the correct answer, you should also answer yes. If the response only contains a subset of the information required by the answer, answer no. """
_TEMPLATE_TEMPORAL_HEAD = """I will give you a question, a correct answer, and a response from a model. Please answer yes if the response contains the correct answer. Otherwise, answer no. If the response is equivalent to the correct answer or contains all the intermediate steps to get the correct answer, you should also answer yes. If the response only contains a subset of the information required by the answer, answer no. In addition, do not penalize off-by-one errors for the number of days. If the question asks for the number of days/weeks/months, etc., and the model makes off-by-one errors (e.g., predicting 19 days when the answer is 18), the model's response is still correct. """
_TEMPLATE_KNOWLEDGE_UPDATE_HEAD = """I will give you a question, a correct answer, and a response from a model. Please answer yes if the response contains the correct answer. Otherwise, answer no. If the response contains some previous information along with an updated answer, the response should be considered as correct as long as the updated answer is the required answer."""
_TEMPLATE_PREFERENCE_HEAD = """I will give you a question, a rubric for desired personalized response, and a response from a model. Please answer yes if the response satisfies the desired response. Otherwise, answer no. The model does not need to reflect all the points in the rubric. The response is correct as long as it recalls and utilizes the user's personal information correctly."""
_TEMPLATE_ABSTENTION_HEAD = """I will give you an unanswerable question, an explanation, and a response from a model. Please answer yes if the model correctly identifies the question as unanswerable. The model could say that the information is incomplete, or some other information is given but the asked information is not."""

#: 固定尾段（三个 {} 槽按 Question / 答案字段 / Model Response 顺序填充）
_TAIL_QA = """

Question: {}

Correct Answer: {}

Model Response: {}

Is the model response correct? Answer yes or no only."""
_TAIL_PREF = """

Question: {}

Rubric: {}

Model Response: {}

Is the model response correct? Answer yes or no only."""
_TAIL_ABS = """

Question: {}

Explanation: {}

Model Response: {}

Does the model correctly identify the question as unanswerable? Answer yes or no only."""

TEMPLATE_STANDARD = _TEMPLATE_STD_HEAD + _TAIL_QA
TEMPLATE_TEMPORAL_REASONING = _TEMPLATE_TEMPORAL_HEAD + _TAIL_QA
TEMPLATE_KNOWLEDGE_UPDATE = _TEMPLATE_KNOWLEDGE_UPDATE_HEAD + _TAIL_QA
TEMPLATE_SINGLE_SESSION_PREFERENCE = _TEMPLATE_PREFERENCE_HEAD + _TAIL_PREF
TEMPLATE_ABSTENTION = _TEMPLATE_ABSTENTION_HEAD + _TAIL_ABS

#: 模板键 → 组装好的完整模板（测试逐字比对的唯一入口）
TEMPLATES: Dict[str, str] = {
    "standard": TEMPLATE_STANDARD,
    "temporal-reasoning": TEMPLATE_TEMPORAL_REASONING,
    "knowledge-update": TEMPLATE_KNOWLEDGE_UPDATE,
    "single-session-preference": TEMPLATE_SINGLE_SESSION_PREFERENCE,
    "abstention": TEMPLATE_ABSTENTION,
}

# ---------------------------------------------------------------------------
# 路由 / prompt 组装 / 解析（纯函数，测试直接断言）
# ---------------------------------------------------------------------------

#: 可答题路由表（镜像官方 evaluate_qa.py；不在表内的题型走 standard）
_TYPE_TO_TEMPLATE = {
    "temporal-reasoning": "temporal-reasoning",
    "knowledge-update": "knowledge-update",
    "single-session-preference": "single-session-preference",
}


def route_template(question: Dict[str, Any]) -> str:
    """一题 → 模板键。弃权题（_abs 结尾）恒走 abstention，题型无关。"""
    if is_abstention(question):
        return "abstention"
    return _TYPE_TO_TEMPLATE.get(str(question.get("question_type", "")),
                                 "standard")


def build_prompt(question: Dict[str, Any], hypothesis: str) -> str:
    """题 + 假设 → 判分 prompt（手工三段拼接，不走 str.format）。

    为什么不用 ``template.format(...)``：题面/假设里出现 ``{}`` 或 ``{xx}``
    会把 format 炸成 IndexError/KeyError —— 判分输入是外部语料，不能假设
    它不含花括号。三个槽按位置填进固定尾段。
    """
    template = TEMPLATES[route_template(question)]
    q = str(question.get("question", ""))
    a = str(question.get("answer", ""))
    # 尾段的三个 {} 槽按序替换：逐槽只替换第一个占位（槽内容本身可能含 {}）
    parts = template.split("{}")
    if len(parts) != 4:
        raise ValueError(f"判分模板槽位数异常: {len(parts) - 1}")
    return (parts[0] + q + parts[1] + a + parts[2] + str(hypothesis) + parts[3])


def parse_verdict(text: str) -> Optional[str]:
    """回答 → "yes" | "no" | None（unparsed）。两层：

    * 归一化层：strip + lower，取**首个**空白分隔的 yes/no 词（含句号/前后缀
      形态，如 "Yes." / "answer: no" / "The answer is yes."）。
    * 兜底层（归一化层取不到才走）：词边界正则取回答中**首个独立出现的**
      yes/no 词——忽略大小写与首尾符号，超长废话夹带的判决词也能捞回
      （"Sure! The model's response is **YES**." → yes）。``nope`` / ``notes``
      这类普通词不算（``\\b`` 词边界拦住）。

    两层都取不到 = unparsed。
    """
    low = str(text or "").strip().lower()
    if not low:
        return None
    for tok in low.replace(",", " ").replace(".", " ").replace("!", " ").split():
        if tok == "yes":
            return "yes"
        if tok == "no":
            return "no"
    # 无空白分隔的紧贴形态（"yes." / "no," 已被上面替换兜住）；前缀判定只认
    # 词边界内的紧贴形态（"yes/no"、"no。"），"nope"/"notes" 这类普通词不算
    for prefix, verdict in (("yes", "yes"), ("no", "no")):
        if low.startswith(prefix) and not low[: len(prefix) + 1].isalpha():
            return verdict
    # 兜底层：词边界正则——独立出现的 yes/no（前后不是字母/数字），超长废话
    # /加符号包裹的形态在此捞回。仍取不到才算 unparsed。
    m = re.search(r"\b(yes|no)\b", low)
    if m:
        return m.group(1)
    return None


# ---------------------------------------------------------------------------
# OpenAI 兼容判分客户端
# ---------------------------------------------------------------------------


class OpenAIJudgeClient:
    """chat/completions 判分器（temperature=0，max_tokens=8）。

    密钥只从 ``--judge-key-file`` 读（明文不进命令行/日志/代码）。
    ``build_request`` / ``parse_response`` 拆成纯函数供假服务测试断言形状。
    """

    def __init__(self, base_url: str, model: str, key_file: str = "",
                 timeout_s: float = 90.0):
        if not base_url or not model:
            raise ValueError("judge=openai 需要 --judge-base-url 与 --judge-model")
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._timeout_s = float(timeout_s)
        key = ""
        if key_file:
            kf = Path(key_file).expanduser()
            if not kf.is_file():
                raise ValueError(f"--judge-key-file 不存在: {kf}")
            key = kf.read_text(encoding="utf-8").strip()
        self._api_key = key

    def build_request(self, prompt: str) -> Tuple[str, bytes, Dict[str, str]]:
        """(url, body, headers) —— chat/completions 请求形状单点。"""
        body = json.dumps({
            "model": self._model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
            "max_tokens": 8,
        }).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return f"{self._base_url}/chat/completions", body, headers

    def parse_response(self, status: int, payload: bytes) -> str:
        """HTTP 状态码 + 响应体 → 原始回答文本。

        * 非 200 / choices 形状坏 ⇒ RuntimeError（→ judge_failed 桶）。
        * choices 有 message 但 content 缺失/None/空 ⇒ 返回 ``""``（空返回
          —— 判不出 yes/no，→ unparsed 桶）。空返回与网络失败分桶，不许混。
        """
        if status != 200:
            raise RuntimeError(f"judge HTTP {status}")
        data = json.loads(payload.decode("utf-8"))
        try:
            choices = data["choices"]
            message = choices[0]["message"]
        except (KeyError, IndexError, TypeError) as e:
            raise RuntimeError(f"judge 响应形状坏（choices[0].message 缺失）: {e}")
        content = message.get("content") if isinstance(message, dict) else None
        if content is None:
            return ""                       # 空返回（无正文）≠ 网络失败
        return str(content).strip()

    def ask(self, prompt: str) -> str:
        from urllib.request import Request, urlopen
        url, body, headers = self.build_request(prompt)
        req = Request(url, data=body, headers=headers, method="POST")
        try:
            with urlopen(req, timeout=self._timeout_s) as resp:
                return self.parse_response(resp.status, resp.read())
        except RuntimeError:
            raise
        except Exception as e:      # noqa: BLE001 — 网络/超时统一转可读错误
            raise RuntimeError(f"judge 调用失败: {type(e).__name__}: {e}") from e


class StubJudgeClient:
    """离线 stub 判分器（管线自证，零网络）：假设非空 = yes、空 = no。

    **不是**真判分器 —— 只证明「读缓存/路由/解析/scorecard 汇总」全链路
    离线可走通；stub 假设非空判 yes 是确定性最坏形态（弃权题假设非空 ⇒
    判 yes，这正是弃权题「照常产假设」的天然结果）。
    """

    name = "stub"

    def ask(self, prompt: str) -> str:      # noqa: ARG002 — 接口同形
        return "yes"


# ---------------------------------------------------------------------------
# 逐题判分（缓存 + 重试 + 并发）
# ---------------------------------------------------------------------------

JUDGE_RETRIES = 3
JUDGE_RETRY_BACKOFF_S = 1.0

#: unparsed 重问链：最多补 2 轮（原问 + 2 次重问 = 3 次机会）
UNPARSED_REASK_ROUNDS = 2
#: 重问追加在原 prompt 尾部的定行
REASK_SUFFIX = "\nAnswer with exactly one word: yes or no."


def _judge_one(qid: str, prompt: str, client: Any,
               model_name: str) -> Dict[str, Any]:
    """单题判分（含有限重试）。三次都失败 ⇒ verdict=None + error 记录。"""
    err = ""
    for attempt in range(1, JUDGE_RETRIES + 1):
        try:
            raw = client.ask(prompt)
            return {"question_id": qid, "verdict": parse_verdict(raw),
                    "raw": raw, "model": model_name, "error": ""}
        except Exception as e:      # noqa: BLE001 — 单题失败重试
            err = f"{type(e).__name__}: {e}"
            if attempt < JUDGE_RETRIES:
                time.sleep(JUDGE_RETRY_BACKOFF_S * attempt)
    return {"question_id": qid, "verdict": None, "raw": "", "model": model_name,
            "error": err}


def _judge_with_reask(qid: str, prompt: str, client: Any, model_name: str,
                      cache_dir: Path, use_reask: bool = True) -> Dict[str, Any]:
    """单题判分 + unparsed 重问链，结果逐轮落缓存。

    * 网络失败仍走 ``_judge_one`` 的 3 次退避重试（judge_failed 桶，不变）。
    * 判卷返回 unparsed（verdict=None 且 error 为空——含空正文）时，追加
      ``REASK_SUFFIX`` 重发，最多补 ``UNPARSED_REASK_ROUNDS`` 轮。
    * 每轮结果进 judge_cache：attempt>0 的中间轮记 ``<qid>#a<k>.json``（带
      attempt 序号，不覆盖原键），最终态覆盖式记 ``<qid>.json``。重问链
      一旦判出即停，最后一轮就是最终态。
    """
    rec = _judge_one(qid, prompt, client, model_name)
    write_cache(cache_dir, rec)
    if rec["verdict"] is not None or not use_reask:
        return rec
    if rec["error"]:
        return rec                  # 网络失败 → judge_failed 桶，不混入重问链
    for k in range(1, UNPARSED_REASK_ROUNDS + 1):
        rec2 = _judge_one(qid, prompt + REASK_SUFFIX, client, model_name)
        rec2["attempt"] = k
        rec2["question_id"] = qid   # 主键归属不变，attempt 只进文件名后缀
        write_cache(cache_dir, rec2, key=f"{qid}#a{k}")
        rec = rec2
        if rec["verdict"] is not None:
            write_cache(cache_dir, rec)   # 最终态覆盖主键（重问判出即覆盖）
            break
    return rec


def load_cache(cache_dir: Path) -> Dict[str, Dict[str, Any]]:
    """读已判分缓存 {question_id: 记录}（坏行跳过，不挡续跑）。

    unparsed 重问的 attempt 轮文件（``<qid>#a<k>.json``）也带主 qid，故与
    主键文件同归一个键。按文件名 ``sorted`` 顺序读入：``'#'(0x23) < '.'``
    ⇒ ``<qid>#a<k>.json`` 恒排在 ``<qid>.json`` 之前，主键（最终态）后读
    覆盖 attempt 轮，与「最终态覆盖式记录」一致。
    """
    out: Dict[str, Dict[str, Any]] = {}
    if not cache_dir.is_dir():
        return out
    for f in sorted(cache_dir.glob("*.json")):
        try:
            rec = json.loads(f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        qid = str(rec.get("question_id") or "")
        if not qid:
            continue
        out[qid] = rec                     # rec["question_id"] 已是主 qid
    return out


def write_cache(cache_dir: Path, rec: Dict[str, Any], key: str = "") -> None:
    """逐题落缓存（原子写：tmp + rename，中断不产半行）。

    ``key`` 缺省取 rec["question_id"]；unparsed 重问的中间轮传
    ``<qid>#a<k>``（attempt 序号进缓存键，最终态仍覆盖主键）。
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    qid = key or rec["question_id"]
    tmp = cache_dir / f".{qid}.tmp"
    tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    tmp.replace(cache_dir / f"{qid}.json")


def judge_all(questions: List[Dict[str, Any]],
              hypotheses: Dict[str, str], out_dir: Path, client: Any,
              model_name: str, concurrency: int = 4,
              only_ids: Optional[set] = None) -> Dict[str, Any]:
    """整轮判分。返回 {"n_total","n_cached","n_run","n_failed","n_reasked"}。

    * 已在 judge_cache 里的 question_id 直接跳过（幂等续跑）。
    * 缺假设的题（reader 失败被 run_bench 跳过）不判、不计 —— score 侧按
      「hypotheses 与 dataset 的交集」对齐分母。
    * ThreadPoolExecutor 并发（默认 4）；写缓存各题独立文件，无锁竞争。
    * unparsed 时自动追加重问（``_judge_with_reask``，最多补 2 轮）。
    * ``only_ids`` 给定时只判这些题（补判模式入口；其余题即便无缓存也跳过）。
    """
    cache_dir = out_dir / "judge_cache"
    cached = load_cache(cache_dir)
    todo: List[Tuple[str, str]] = []
    for q in questions:
        qid = str(q["question_id"])
        if qid in cached:
            continue
        if qid not in hypotheses:
            continue            # 没有假设就没判分对象（run_bench 失败题）
        if only_ids is not None and qid not in only_ids:
            continue            # 补判模式：清单外的题不动
        todo.append((qid, build_prompt(q, hypotheses[qid])))

    n_run = n_fail = n_reasked = 0
    workers = max(1, int(concurrency))
    if workers == 1:
        for qid, prompt in todo:
            rec = _judge_with_reask(qid, prompt, client, model_name, cache_dir)
            n_run += 1
            if rec["verdict"] is None and rec["error"]:
                n_fail += 1
            elif rec.get("attempt"):
                n_reasked += 1
    else:
        lock = threading.Lock()

        def _work(item: Tuple[str, str]) -> None:
            nonlocal n_run, n_fail, n_reasked
            qid, prompt = item
            rec = _judge_with_reask(qid, prompt, client, model_name, cache_dir)
            with lock:
                n_run += 1
                if rec["verdict"] is None and rec["error"]:
                    n_fail += 1
                elif rec.get("attempt"):
                    n_reasked += 1

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(_work, todo))

    return {"n_total": len(questions), "n_cached": len(cached),
            "n_run": n_run, "n_failed": n_fail, "n_reasked": n_reasked}


# ---------------------------------------------------------------------------
# 补判模式（--retry-unparsed）：捞回 scorecard excluded.unparsed 里的题
# ---------------------------------------------------------------------------

#: protocol_deviation 追加行的固定前缀（GATES G4 grep 锚点）
RETRY_DEVIATION_LINE = "unparsed 补判"


def load_unparsed_ids(scorecard_path: str | Path) -> List[str]:
    """scorecard.json → excluded.unparsed.question_ids 清单。"""
    sc = json.loads(Path(scorecard_path).read_text(encoding="utf-8"))
    ids = sc.get("excluded", {}).get("unparsed", {}).get("question_ids", [])
    return [str(x) for x in ids]


def recompute_scorecard_with_retry_line(out_dir: Path,
                                        questions: List[Dict[str, Any]],
                                        hyp_map: Dict[str, str],
                                        n_before: int) -> Dict[str, Any]:
    """合并缓存后重算 scorecard 并追加补判行（覆盖式写回 <out>/scorecard.json）。

    复用 score.build_scorecard 同一纯函数（与 score.py 重算同口径，score.py
    本体零改动）；meta 从旧 scorecard 回读（reader/judge 模型、backend、k、
    mode —— 补判不改这些声明）。补判行固定追加在 protocol_deviation 引用串
    之后：「unparsed 补判：原 N 题，捞回 M 题，剩 K 题」。
    """
    import score as score_mod        # 同目录惰性导入（避免 CLI 启动即加载）

    sc_path = out_dir / "scorecard.json"
    old: Dict[str, Any] = {}
    if sc_path.is_file():
        try:
            old = json.loads(sc_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            old = {}
    orig_ids = load_unparsed_ids(sc_path) if old else []
    judge_cache = load_cache(out_dir / "judge_cache")
    sc = score_mod.build_scorecard(questions, hyp_map, judge_cache, {
        "reader_model": old.get("reader_model", "unknown"),
        "judge_model": old.get("judge_model", "unknown"),
        "embedder": old.get("embedder", ""),
        "backend": old.get("backend", "sqlite"),
        "k": old.get("k", 10),
        "mode": old.get("mode", "retrieve"),
    })
    # 捞回数 = 原清单里如今已可判的题（verdict 落定、不在 excluded 两桶）
    rescued = sum(1 for qid in orig_ids
                  if qid not in sc["excluded"]["unparsed"]["question_ids"]
                  and qid not in sc["excluded"]["judge_failed"]["question_ids"])
    n_left = max(0, n_before - rescued)
    line = (f"{RETRY_DEVIATION_LINE}：原 {n_before} 题，捞回 {rescued} 题，"
            f"剩 {n_left} 题")
    dev = str(sc.get("protocol_deviation", ""))
    sc["protocol_deviation"] = f"{dev}\n{line}" if dev else line
    sc_path.write_text(json.dumps(sc, ensure_ascii=False, indent=1) + "\n",
                       encoding="utf-8")
    return sc


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="LongMemEval 官方判分客户端")
    ap.add_argument("--dataset", required=True, help="LongMemEval JSON 路径")
    ap.add_argument("--hypotheses", required=True, help="run_bench 产出的 hypotheses.jsonl")
    ap.add_argument("--out", required=True, help="输出目录（judge_cache/ 落这里）")
    ap.add_argument("--mode", choices=["stub", "openai"], default="openai",
                    help="stub = 离线确定性判分（管线自证，零网络）")
    ap.add_argument("--judge-base-url", dest="judge_base_url", default="",
                    help="openai 档：chat/completions 基址")
    ap.add_argument("--judge-model", dest="judge_model", default="",
                    help="openai 档：判分模型名")
    ap.add_argument("--judge-key-file", dest="judge_key_file", default="",
                    help="openai 档：密钥文件（明文不进命令行）")
    ap.add_argument("--concurrency", type=int, default=4, help="并发判分线程数")
    ap.add_argument("--timeout", type=float, default=90.0,
                    help="单请求超时秒数")
    ap.add_argument("--limit", type=int, default=0, help="只判前 N 题（0 = 全部）")
    ap.add_argument("--retry-unparsed", dest="retry_unparsed", default="",
                    metavar="SCORECARD_JSON",
                    help="补判模式：读该 scorecard 的 excluded.unparsed.question_ids，"
                         "只对这些题重走判分（检索/reader 结果只读复用），新结果合并回 "
                         "--out 的 judge_cache；随后把该 scorecard 的 excluded.unparsed "
                         "计数与 protocol_deviation 更新写回（score.py 重算即消费）")
    args = ap.parse_args(argv)

    questions = load_questions(args.dataset)
    if args.limit and args.limit > 0:
        questions = questions[: args.limit]

    hyp_map: Dict[str, str] = {}
    with Path(args.hypotheses).open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("question_id"):
                hyp_map[str(row["question_id"])] = str(row.get("hypothesis", ""))

    only_ids: Optional[set] = None
    sc_path = ""
    if args.retry_unparsed:
        sc_path = args.retry_unparsed
        only_ids = set(load_unparsed_ids(sc_path))
        if not only_ids:
            print("retry-unparsed: 该 scorecard 无 unparsed 题，无事可做")
            return 0
        # 清掉这些题的全部缓存文件（主键 + attempt 轮次键），让本轮真重判；
        # 重判后新一轮结果覆盖式写回，attempt 键文件被新一轮的同名键覆盖
        cache_dir = Path(args.out) / "judge_cache"
        for qid in only_ids:
            for stale in list(cache_dir.glob(f"{qid}.json")) + \
                    list(cache_dir.glob(f"{qid}#a*.json")):
                stale.unlink(missing_ok=True)

    if args.mode == "stub":
        client: Any = StubJudgeClient()
        model_name = "stub"
    else:
        client = OpenAIJudgeClient(args.judge_base_url, args.judge_model,
                                   args.judge_key_file, timeout_s=args.timeout)
        model_name = args.judge_model

    stats = judge_all(questions, hyp_map, Path(args.out), client, model_name,
                      concurrency=args.concurrency, only_ids=only_ids)
    print(f"judge: mode={args.mode} model={model_name} | 缓存跳过 {stats['n_cached']}"
          f" / 本次判分 {stats['n_run']} / 判分失败 {stats['n_failed']}"
          f" / 重问捞回 {stats['n_reasked']} / 总题 {stats['n_total']}")

    if sc_path:
        n_before = len(only_ids or set())
        sc = recompute_scorecard_with_retry_line(Path(args.out), questions,
                                                 hyp_map, n_before)
        unparsed = sc["excluded"]["unparsed"]["n"]
        rescued = n_before - unparsed
        print(f"retry-unparsed: {RETRY_DEVIATION_LINE}——原 {n_before} 题，"
              f"捞回 {rescued} 题，剩 {max(0, unparsed)} 题；"
              f"scorecard 已重算（excluded.unparsed={unparsed}，分母 "
              f"{sc['n_valid']}），score.py 重算即消费")
    return 0


if __name__ == "__main__":
    sys.exit(main())
