# /// script
# requires-python = ">=3.12"
# ///
"""realscore 增量离线单测（零真实外呼：stdlib http.server 假服务 + monkeypatch）。

覆盖（任务书第 5 节）::

    1. judge 五模板路由与逐字一致性（模板常量与任务书附录字符串比对）
    2. yes/no 解析归一化（大写/前后缀/带句号/unparsed）
    3. 缓存幂等（跑两次第二次的调用计数不增）
    4. embedder/pg 惰性导入（无 psycopg 环境 import backend_pg 不炸）
    5. pg 臂入口：假服务 + monkeypatch 存储类，迷你 3 题端到端出 scorecard
    6. score.py：弃权题不混均值、空分母 no_observations、unparsed 单列计数

跑法（GATES G3）::

    cd /home/claude_user/keepsake && PYTHONPATH=src \
        python3 -m pytest scripts/benchmarks/longmemeval/tests -q
"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))       # scripts/benchmarks/longmemeval/
sys.path.insert(0, str(HERE))              # tests/（mini_dataset）

import backend_pg                            # noqa: E402
import judge                                 # noqa: E402
import lme_run_pg                            # noqa: E402
import score                                 # noqa: E402
from mini_dataset import MINI_QUESTIONS, write_mini_dataset  # noqa: E402

# ===========================================================================
# 任务书附录逐字模板（比对锚点 —— 与 /tmp/task_*.md 附录逐字节一致）
# ===========================================================================

_APPENDIX_STANDARD = (
    "I will give you a question, a correct answer, and a response from a model. "
    "Please answer yes if the response contains the correct answer. Otherwise, "
    "answer no. If the response is equivalent to the correct answer or contains "
    "all the intermediate steps to get the correct answer, you should also answer "
    "yes. If the response only contains a subset of the information required by "
    "the answer, answer no. \n\nQuestion: {}\n\nCorrect Answer: {}\n\n"
    "Model Response: {}\n\nIs the model response correct? Answer yes or no only."
)
_APPENDIX_TEMPORAL = (
    "I will give you a question, a correct answer, and a response from a model. "
    "Please answer yes if the response contains the correct answer. Otherwise, "
    "answer no. If the response is equivalent to the correct answer or contains "
    "all the intermediate steps to get the correct answer, you should also answer "
    "yes. If the response only contains a subset of the information required by "
    "the answer, answer no. In addition, do not penalize off-by-one errors for the "
    "number of days. If the question asks for the number of days/weeks/months, "
    "etc., and the model makes off-by-one errors (e.g., predicting 19 days when "
    "the answer is 18), the model's response is still correct. \n\nQuestion: {}\n\n"
    "Correct Answer: {}\n\nModel Response: {}\n\nIs the model response correct? "
    "Answer yes or no only."
)
_APPENDIX_KNOWLEDGE_UPDATE = (
    "I will give you a question, a correct answer, and a response from a model. "
    "Please answer yes if the response contains the correct answer. Otherwise, "
    "answer no. If the response contains some previous information along with an "
    "updated answer, the response should be considered as correct as long as the "
    "updated answer is the required answer.\n\nQuestion: {}\n\nCorrect Answer: {}\n\n"
    "Model Response: {}\n\nIs the model response correct? Answer yes or no only."
)
_APPENDIX_PREFERENCE = (
    "I will give you a question, a rubric for desired personalized response, and a "
    "response from a model. Please answer yes if the response satisfies the desired "
    "response. Otherwise, answer no. The model does not need to reflect all the "
    "points in the rubric. The response is correct as long as it recalls and "
    "utilizes the user's personal information correctly.\n\nQuestion: {}\n\n"
    "Rubric: {}\n\nModel Response: {}\n\nIs the model response correct? "
    "Answer yes or no only."
)
_APPENDIX_ABSTENTION = (
    "I will give you an unanswerable question, an explanation, and a response from "
    "a model. Please answer yes if the model correctly identifies the question as "
    "unanswerable. The model could say that the information is incomplete, or some "
    "other information is given but the asked information is not.\n\nQuestion: {}\n\n"
    "Explanation: {}\n\nModel Response: {}\n\nDoes the model correctly identify the "
    "question as unanswerable? Answer yes or no only."
)


# ===========================================================================
# 1) judge：五模板路由 + 逐字一致性
# ===========================================================================


def test_judge_template_routing_and_verbatim():
    """路由（_abs 恒 abstention；temporal/ku/preference 各归位；其余 standard）
    + 五段模板与任务书附录逐字节一致（含 standard/temporal 的句尾空格）。"""
    expect = {
        "standard": _APPENDIX_STANDARD,
        "temporal-reasoning": _APPENDIX_TEMPORAL,
        "knowledge-update": _APPENDIX_KNOWLEDGE_UPDATE,
        "single-session-preference": _APPENDIX_PREFERENCE,
        "abstention": _APPENDIX_ABSTENTION,
    }
    for key, text in expect.items():
        assert judge.TEMPLATES[key] == text, f"模板 {key} 与附录不一致"
        assert text.count("{}") == 3

    assert judge.route_template({"question_id": "x_abs", "question_type":
                                "temporal-reasoning"}) == "abstention"
    assert judge.route_template({"question_id": "q1",
                                 "question_type": "temporal-reasoning"}) == "temporal-reasoning"
    assert judge.route_template({"question_id": "q2",
                                 "question_type": "knowledge-update"}) == "knowledge-update"
    assert judge.route_template({"question_id": "q3",
                                 "question_type": "single-session-preference"}) == \
        "single-session-preference"
    assert judge.route_template({"question_id": "q4",
                                 "question_type": "multi-session"}) == "standard"
    assert judge.route_template({"question_id": "q5",
                                 "question_type": ""}) == "standard"

    # 槽位填充：abstention 槽名 Explanation、preference 槽名 Rubric，
    # 其余 Correct Answer；题面含花括号不炸（不走 str.format）
    q_abs = {"question_id": "a_abs", "question": "Q {x}?", "answer": "expl",
             "question_type": "multi-session"}
    p = judge.build_prompt(q_abs, "resp")
    assert "Explanation: expl" in p
    assert p.endswith("Does the model correctly identify the question as "
                      "unanswerable? Answer yes or no only.")
    q_pref = {"question_id": "p1", "question": "P?", "answer": "rubric-text",
              "question_type": "single-session-preference"}
    assert "Rubric: rubric-text" in judge.build_prompt(q_pref, "r")
    q_std = {"question_id": "s1", "question": "S?", "answer": "ans",
             "question_type": "multi-session"}
    assert "Correct Answer: ans" in judge.build_prompt(q_std, "r")


# ===========================================================================
# 2) yes/no 解析归一化
# ===========================================================================


def test_parse_verdict_normalization():
    """大写/前后缀/带句号 → 归一；判不出 = None（unparsed）。"""
    assert judge.parse_verdict("Yes") == "yes"
    assert judge.parse_verdict("  YES.  ") == "yes"
    assert judge.parse_verdict("no.") == "no"
    assert judge.parse_verdict("No, because...") == "no"
    assert judge.parse_verdict("The answer is yes.") == "yes"
    assert judge.parse_verdict("answer: NO") == "no"
    assert judge.parse_verdict("yes/no") == "yes"        # 紧贴前缀形态
    assert judge.parse_verdict("I say NO!") == "no"
    assert judge.parse_verdict("") is None               # unparsed
    assert judge.parse_verdict("maybe") is None          # unparsed
    assert judge.parse_verdict("nope") is None           # 前缀词不算（词边界）
    assert judge.parse_verdict("notes") is None
    assert judge.parse_verdict("cannot determine") is None


# ===========================================================================
# 假服务（判分 + reader 共用基座；按内容回响应）
# ===========================================================================


class _JudgeHandler(BaseHTTPRequestHandler):
    """离线假 judge：按 body 里的 prompt 尾部关键字回 yes/no；计数供幂等断言。"""

    calls: int = 0
    status: int = 200
    content: str = "yes"

    def do_POST(self):  # noqa: N595 — http.server 接口
        _JudgeHandler.calls += 1
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0)))
                          or b"{}")
        if _JudgeHandler.status != 200:
            payload = b'{"error": "boom"}'
            self.send_response(_JudgeHandler.status)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        # 回显请求形状断言素材：temperature/max_tokens 检查
        assert body["temperature"] == 0 and body["max_tokens"] == 8
        resp = {"choices": [{"message": {"content": _JudgeHandler.content}}]}
        payload = json.dumps(resp).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # 静默访问日志
        pass


@pytest.fixture()
def fake_judge_server():
    _JudgeHandler.calls = 0
    _JudgeHandler.status = 200
    _JudgeHandler.content = "yes"
    server = HTTPServer(("127.0.0.1", 0), _JudgeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    server.shutdown()
    thread.join(timeout=5)


@pytest.fixture(autouse=True)
def _fast_retry(monkeypatch):
    """重试退避降到 0（测试不需要等 1s/2s/4s）。"""
    monkeypatch.setattr(judge, "JUDGE_RETRY_BACKOFF_S", 0.0)


# ===========================================================================
# 3) judge：请求形状 + 缓存幂等（第二次调用计数不增）
# ===========================================================================


def test_judge_client_request_shape_and_cache_idempotent(fake_judge_server, tmp_path):
    """chat/completions 请求形状（max_tokens=8/温度 0/鉴权头）+ 缓存幂等：
    整轮跑两次，第二次 judge 调用计数不增。"""
    key_file = tmp_path / "judge.key"
    key_file.write_text("sk-judge-test", encoding="utf-8")
    client = judge.OpenAIJudgeClient(fake_judge_server, "judge-model",
                                     str(key_file), timeout_s=10)
    url, body, headers = client.build_request("PROMPT")
    assert url.endswith("/chat/completions")
    req = json.loads(body)
    assert req["model"] == "judge-model" and req["temperature"] == 0
    assert req["max_tokens"] == 8
    assert headers["Authorization"] == "Bearer sk-judge-test"

    questions = [dict(MINI_QUESTIONS[0])]
    hyp = {str(MINI_QUESTIONS[0]["question_id"]): "some hypothesis"}
    out = tmp_path / "out"
    stats1 = judge.judge_all(questions, hyp, out, client, "judge-model", concurrency=2)
    assert stats1["n_run"] == 1 and stats1["n_failed"] == 0
    calls_after_first = _JudgeHandler.calls

    # 整轮重跑：全部命中缓存，调用计数不增
    stats2 = judge.judge_all(questions, hyp, out, client, "judge-model", concurrency=2)
    assert stats2["n_cached"] == 1 and stats2["n_run"] == 0
    assert _JudgeHandler.calls == calls_after_first

    # 缓存文件形状 + verdict 落盘
    rec = json.loads((out / "judge_cache" / "mini_q1.json").read_text(encoding="utf-8"))
    assert rec["question_id"] == "mini_q1" and rec["verdict"] == "yes"
    assert rec["model"] == "judge-model"


def test_judge_retry_then_fail_isolation(fake_judge_server, tmp_path):
    """单题失败重试 3 次后记错继续（错误计数进 judge_failed，不拖垮整轮）。"""
    client = judge.OpenAIJudgeClient(fake_judge_server, "jm", timeout_s=10)
    _JudgeHandler.status = 500                       # 整批都 500
    questions = [dict(MINI_QUESTIONS[0]), dict(MINI_QUESTIONS[1])]
    hyp = {str(q["question_id"]): "h" for q in questions}
    out = tmp_path / "out"
    stats = judge.judge_all(questions, hyp, out, client, "jm", concurrency=2)
    assert stats["n_failed"] == 2                    # 都记错，不抛
    calls = _JudgeHandler.calls
    assert calls == 6                                # 每题 3 次重试（有限重试）
    cache = score.load_judge_cache(out / "judge_cache")
    assert all(r["verdict"] is None and r["error"] for r in cache.values())


# ===========================================================================
# 4) backend_pg：惰性导入（无 psycopg 环境 import 不炸）
# ===========================================================================


def test_backend_pg_lazy_import_no_psycopg():
    """本环境没装 psycopg ⇒ import backend_pg 成功；构造时 PgDepsMissing（可辨识）。"""
    try:
        import psycopg  # noqa: F401
        pytest.skip("本环境装了 psycopg，惰性导入分支测不到缺依赖路径")
    except ModuleNotFoundError:
        pass
    import backend_pg as bp                          # 局部再 import（不炸）
    assert hasattr(bp, "PGQuestionStore") and hasattr(bp, "make_question_store")
    with pytest.raises(bp.PgDepsMissing, match="psycopg"):
        bp.PGQuestionStore(dsn="postgresql://u:p@127.0.0.1:5432/keepsake")
    # DSN 工具纯函数：库名抠取 / 替换（URL 形态与 key=value 形态）
    assert bp._dsn_dbname("postgresql://u:p@h:5432/keepsake?sslmode=require") == "keepsake"
    assert bp._dsn_with_dbname("postgresql://u:p@h:5432/keepsake", "lme_bench_ab12cd34") \
        == "postgresql://u:p@h:5432/lme_bench_ab12cd34"
    assert bp._dsn_with_dbname("host=h user=u dbname=orig", "x") == "host=h user=u dbname=x"


# ===========================================================================
# 5) pg 臂入口：monkeypatch 存储类 + 假 reader，迷你 3 题端到端出 scorecard
# ===========================================================================


class _FakePGStorage:
    """假 PgStorage：内存版 upsert/search，形状与主包同位（monkeypatch 进工厂）。"""

    instances: list = []

    def __init__(self, dsn="", embedder=None, agent_id="", is_primary=False):
        self._by_key = {}
        _FakePGStorage.instances.append(self)
        self.closed = False

    def ensure_index(self):
        return True

    def upsert_fragment(self, fields):
        self._by_key[fields["key"]] = fields
        return True

    def search(self, query):
        """朴素子串检索：命中 content 词的条目按插入序返回（金标必进前列）。"""
        terms = [w for w in query.lower().split() if len(w) > 3]
        ranked = []
        for i, (key, f) in enumerate(self._by_key.items()):
            content = (f.get("content") or "").lower()
            score = float(sum(1 for t in terms if t in content))
            if score > 0:
                ranked.append((score, -i, {"_key": key, "_combined_score": score,
                                           "content": f.get("content", "")}))
        ranked.sort(reverse=True)
        return [r[2] for r in ranked]

    def scan_fragment_keys(self, cursor="", limit=500):
        keys = sorted(self._by_key)
        return "", keys

    def get_fragments_batch(self, keys):
        return {k: self._by_key.get(k, {}) for k in keys}

    def close(self):
        self.closed = True


class _FakePGLifecycle:
    """假库生命周期：记录 create/drop 调用（不真连 PG）。"""

    created: list = []
    dropped: list = []

    def admin(self, dbname):
        return _FakeAdminConn(dbname)


class _FakeAdminConn:
    def __init__(self, dbname):
        self.dbname = dbname

    def cursor(self):
        return self

    def execute(self, sql, params=()):
        # 从 SQL 里抠出目标库标识（模拟 psycopg 对 DDL 的作用对象）
        import re
        m = re.search(r'"([^"]+)"', sql)
        target = m.group(1) if m else ""
        if "CREATE DATABASE" in sql:
            _FakePGLifecycle.created.append(target)
        elif "DROP DATABASE" in sql:
            _FakePGLifecycle.dropped.append(target)
        return None

    def fetchone(self):
        return None

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _patch_pg_stack(monkeypatch):
    """把 backend_pg 的依赖导入点全部顶掉（零 psycopg 零网络）。"""
    monkeypatch.setattr(backend_pg, "_import_pg_stack",
                        lambda: {"psycopg": object(), "PgStorage": _FakePGStorage})
    monkeypatch.setattr(backend_pg, "_import_frozen_clock",
                        lambda: _null_ctx)
    monkeypatch.setattr(backend_pg.PGQuestionStore, "_admin_connect",
                        lambda self, dbname: _FakeAdminConn(dbname))
    monkeypatch.setenv(backend_pg.PG_DSN_ENV,
                       "postgresql://bench:pw@127.0.0.1:5432/keepsake")


def _null_ctx(ts=None):
    import contextlib
    return contextlib.nullcontext()


def test_pg_arm_end_to_end_mini_scorecard(monkeypatch, tmp_path):
    """pg 臂端到端（假存储 + stub reader + stub judge）：迷你 3 题出 scorecard，
    每题独立临时库、跑完即销毁。"""
    _patch_pg_stack(monkeypatch)
    mini_file = write_mini_dataset(tmp_path / "mini.json")
    out = tmp_path / "out_pg"

    rc = lme_run_pg.main(["--dataset", str(mini_file), "--reader", "mock",
                          "--out", str(out), "--mode", "retrieve", "--k", "3"])
    assert rc == 0
    assert len(_FakePGStorage.instances) == 3        # 每题一个存储实例
    assert all(i.closed for i in _FakePGStorage.instances)
    # 每题独立临时库，跑完即销毁：3 个库全部 DROP
    assert len(_FakePGLifecycle.created) == 3
    assert sorted(_FakePGLifecycle.dropped) == sorted(_FakePGLifecycle.created)

    hyp_lines = (out / "hypotheses.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(hyp_lines) == 3
    rows = [json.loads(x) for x in hyp_lines]
    assert [r["question_id"] for r in rows] == ["mini_q1", "mini_q2", "mini_q3_abs"]

    # stub judge + scorecard
    judge.judge_all([dict(q) for q in MINI_QUESTIONS], {r["question_id"]: r["hypothesis"]
                     for r in rows}, out, judge.StubJudgeClient(), "stub")
    sc = score.build_scorecard(
        [dict(q) for q in MINI_QUESTIONS],
        {r["question_id"]: r["hypothesis"] for r in rows},
        score.load_judge_cache(out / "judge_cache"),
        {"reader_model": "stub(mock)", "judge_model": "stub",
         "embedder": "none(bm25-only)", "backend": "pg", "k": 3, "mode": "retrieve"})
    assert sc["backend"] == "pg" and sc["n_valid"] == 3
    assert sc["abstention"]["n"] == 1                # 弃权题单列
    assert sc["per_type"]["single-session-user"]["n"] == 1
    assert sc["per_type"]["multi-session"]["n"] == 1
    assert sc["protocol_deviation"].startswith("README-realscore.md")


def test_pg_store_close_drops_temp_db(monkeypatch, capsys):
    """close() 走 DROP 销毁本题临时库；销毁失败留库并 stderr 报库名。"""
    _patch_pg_stack(monkeypatch)
    _FakePGLifecycle.created.clear()                 # 清共享计数（模块级类属性）
    _FakePGLifecycle.dropped.clear()
    store = backend_pg.PGQuestionStore(dsn="postgresql://u:p@h:5432/keepsake")
    assert store.db_name.startswith("lme_bench_")
    store.close()                                    # 正常路径：DROP 成功
    assert _FakePGLifecycle.dropped == [store.db_name]

    # 销毁失败路径：模拟 _drop_db 失败 ⇒ 留库 + stderr 报库名，不抛
    _FakePGLifecycle.dropped.clear()
    store2 = backend_pg.PGQuestionStore(dsn="postgresql://u:p@h:5432/keepsake")
    monkeypatch.setattr(backend_pg.PGQuestionStore, "_admin_connect",
                        lambda self, dbname: _FakeAdminConn(dbname))
    monkeypatch.setattr(backend_pg.PGQuestionStore, "_drop_db",
                        lambda self: False)          # 直接模拟销毁失败
    store2.close()
    err = capsys.readouterr().err
    assert store2.db_name in err and "未销毁" in err


# ===========================================================================
# 6) score：弃权题不混均值 / 空分母 no_observations / unparsed 单列
# ===========================================================================


def _mini_judge(qids_verdicts):
    return {qid: {"question_id": qid, "verdict": v, "raw": str(v), "model": "jm",
                  "error": ""}
            for qid, v in qids_verdicts.items()}


def test_score_abstention_not_in_mean():
    """弃权题单列：accuracy 与分母独立，绝不混进 per_type。"""
    qs = [dict(q) for q in MINI_QUESTIONS]
    hyp = {str(q["question_id"]): "h" for q in qs}
    jc = _mini_judge({"mini_q1": "yes", "mini_q2": "no", "mini_q3_abs": "yes"})
    sc = score.build_scorecard(qs, hyp, jc, {"reader_model": "r", "judge_model": "j",
                                             "embedder": "none(bm25-only)",
                                             "backend": "sqlite", "k": 3})
    assert sc["abstention"] == {"accuracy": 1.0, "n": 1, "n_yes": 1}
    # 弃权题不进检索题分母：n_valid=3 但 per_type 两桶 n 合计 = 2
    n_per_type = sum(b["n"] for b in sc["per_type"].values())
    assert n_per_type == 2
    assert sc["per_type"]["single-session-user"] == {"accuracy": 1.0, "n": 1, "n_yes": 1}
    assert sc["per_type"]["multi-session"] == {"accuracy": 0.0, "n": 1, "n_yes": 0}


def test_score_no_observations_on_empty_denominator():
    """空分母必须报 no_observations（不许防零假数：0 分 ≠ 没测过）。"""
    qs = [dict(MINI_QUESTIONS[0])]                   # 只有 single-session-user
    hyp = {"mini_q1": "h"}
    jc = _mini_judge({"mini_q1": "yes"})
    sc = score.build_scorecard(qs, hyp, jc, {"reader_model": "r", "judge_model": "j",
                                             "embedder": "", "backend": "sqlite", "k": 3})
    assert sc["accuracy"] == 1.0
    for t in ("multi-session", "temporal-reasoning", "knowledge-update",
              "single-session-assistant", "single-session-preference"):
        assert sc["per_type"][t]["accuracy"] == "no_observations"
        assert sc["per_type"][t]["n"] == 0
    # 全空（没有任何有效题）⇒ 总 accuracy 也是 no_observations
    sc2 = score.build_scorecard(qs, {}, {}, {"reader_model": "r", "judge_model": "j",
                                             "embedder": "", "backend": "sqlite", "k": 3})
    assert sc2["accuracy"] == "no_observations"
    assert sc2["abstention"]["accuracy"] == "no_observations"
    # 表格可渲染（no_observations 原样出现在表里）
    table = score.format_table(sc2)
    assert "no_observations" in table


def test_score_unparsed_and_failed_single_counted():
    """unparsed 与 judge 失败单列（excluded），不算对也不算错、不进分母。"""
    qs = [dict(q) for q in MINI_QUESTIONS]
    hyp = {str(q["question_id"]): "h" for q in qs}
    jc = {
        "mini_q1": {"question_id": "mini_q1", "verdict": None, "raw": "maybe",
                    "model": "jm", "error": ""},
        "mini_q2": {"question_id": "mini_q2", "verdict": None, "raw": "",
                    "model": "jm", "error": "RuntimeError: HTTP 500"},
        "mini_q3_abs": {"question_id": "mini_q3_abs", "verdict": "yes", "raw": "yes",
                        "model": "jm", "error": ""},
    }
    sc = score.build_scorecard(qs, hyp, jc, {"reader_model": "r", "judge_model": "j",
                                             "embedder": "", "backend": "sqlite", "k": 3})
    assert sc["excluded"]["unparsed"]["n"] == 1
    assert sc["excluded"]["unparsed"]["question_ids"] == ["mini_q1"]
    assert sc["excluded"]["judge_failed"]["n"] == 1
    assert sc["excluded"]["judge_failed"]["question_ids"] == ["mini_q2"]
    # unparsed/failed 不进分母：有效题 = 弃权题 1 条
    assert sc["n_valid"] == 1 and sc["abstention"]["n"] == 1
    assert sc["accuracy"] == 1.0
    assert sc["per_type"]["single-session-user"]["accuracy"] == "no_observations"


def test_score_main_writes_scorecard_json(tmp_path, capsys):
    """CLI 形状：scorecard.json 落盘 + 必带字段齐 + judge_cache 空时拒绝出分。"""
    mini_file = write_mini_dataset(tmp_path / "mini.json")
    out = tmp_path / "out"
    out.mkdir()
    (out / "hypotheses.jsonl").write_text(
        "\n".join(json.dumps({"question_id": str(q["question_id"]),
                              "hypothesis": "h-" + str(q["question_id"])},
                             ensure_ascii=False)
                  for q in MINI_QUESTIONS) + "\n", encoding="utf-8")
    judge.judge_all([dict(q) for q in MINI_QUESTIONS],
                    {str(q["question_id"]): "h-" + str(q["question_id"])
                     for q in MINI_QUESTIONS},
                    out, judge.StubJudgeClient(), "stub")
    rc = score.main(["--dataset", str(mini_file), "--out", str(out),
                     "--backend", "sqlite", "--k", "3",
                     "--reader-model", "stub(mock)", "--judge-model", "stub"])
    assert rc == 0
    sc = json.loads((out / "scorecard.json").read_text(encoding="utf-8"))
    assert all(k in sc for k in ["reader_model", "judge_model", "backend",
                                 "per_type", "abstention", "accuracy", "excluded"])
    assert sc["embedder"] == "none(bm25-only)"       # sqlite 臂固定声明
    assert sc["protocol_deviation"].startswith("README-realscore.md")
    # judge_cache 缺位 ⇒ 拒绝出分（RC=1），不出空表假分
    out2 = tmp_path / "out2"
    out2.mkdir()
    assert score.main(["--dataset", str(mini_file), "--out", str(out2)]) == 1


# ===========================================================================
# 7) unparsed 兜底解析 / 重问链 / 补判模式 / 空返回与网络失败分桶
# ===========================================================================


def test_parse_verdict_fallback_layer():
    """兜底层：词边界正则捞回超长废话/加符号包裹的判决词；中文不算。"""
    assert judge.parse_verdict("The answer is: YES.") == "yes"   # 加标点前缀
    assert judge.parse_verdict("**yes**") == "yes"               # 符号包裹
    assert judge.parse_verdict(" After careful analysis ... the verdict is No. ") == "no"
    assert judge.parse_verdict("(No)") == "no"
    assert judge.parse_verdict("否，不正确") is None              # 中文 yes/no 不算
    assert judge.parse_verdict("对") is None
    assert judge.parse_verdict("无法判断") is None
    # 词边界仍拦普通词：nope/notes/not 依旧 unparsed
    assert judge.parse_verdict("nope") is None
    assert judge.parse_verdict("nothing to see") is None
    # 首个独立词优先（长废话里 yes 在前 → yes）
    assert judge.parse_verdict("yes, because the model said no facts") == "yes"


class _SeqHandler(BaseHTTPRequestHandler):
    """按「请求序号」回预设答案的假 judge（重问链专用）；status/content 可编程。"""

    calls: int = 0
    status: int = 200
    contents: list = []          # 每次调用弹出下一个；弹完恒用最后一个
    prompts: list = []           # 每次请求的 user prompt 原文（供断言重问后缀）

    def do_POST(self):  # noqa: N595 — http.server 接口
        _SeqHandler.calls += 1
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0)))
                          or b"{}")
        _SeqHandler.prompts.append(str(body.get("messages", [{}])[0].get("content", "")))
        if _SeqHandler.status != 200:
            self.send_response(_SeqHandler.status)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")
            return
        assert body["temperature"] == 0 and body["max_tokens"] == 8
        idx = min(_SeqHandler.calls - 1, len(_SeqHandler.contents) - 1)
        content = _SeqHandler.contents[idx] if _SeqHandler.contents else ""
        if content == "__EMPTY_CHOICES__":      # choices 有 message 无 content
            resp = {"choices": [{"message": {}}]}
        else:
            resp = {"choices": [{"message": {"content": content}}]}
        payload = json.dumps(resp).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # 静默访问日志
        pass


@pytest.fixture()
def seq_judge_server():
    _SeqHandler.calls = 0
    _SeqHandler.status = 200
    _SeqHandler.contents = []
    _SeqHandler.prompts = []
    server = HTTPServer(("127.0.0.1", 0), _SeqHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    server.shutdown()
    thread.join(timeout=5)


def test_judge_reask_chain_rescues_unparsed(seq_judge_server, tmp_path):
    """重问链：第 1 次乱答 → unparsed 自动重问，第 2 次答 yes → 最终记 yes；
    attempt 计数=2（主缓存记录带 attempt=1），attempt 键中间轮留痕。"""
    _SeqHandler.contents = ["I am not sure how to respond to this.", "yes"]
    client = judge.OpenAIJudgeClient(seq_judge_server, "jm", timeout_s=10)
    questions = [dict(MINI_QUESTIONS[0])]
    hyp = {"mini_q1": "h"}
    out = tmp_path / "out"
    stats = judge.judge_all(questions, hyp, out, client, "jm", concurrency=1)
    assert stats["n_run"] == 1 and stats["n_failed"] == 0
    assert stats["n_reasked"] == 1
    assert _SeqHandler.calls == 2                    # 乱答 1 次 + 重问 1 次
    cache = score.load_judge_cache(out / "judge_cache")
    assert cache["mini_q1"]["verdict"] == "yes"      # 最终态覆盖主键
    assert cache["mini_q1"].get("attempt") == 1      # attempt 计数 = 2 - 1
    assert (out / "judge_cache" / "mini_q1.json").is_file()
    # 重问轮的 prompt 确实带了追加行，首问不带（逐字核请求体）
    assert "Answer with exactly one word" not in _SeqHandler.prompts[0]
    assert _SeqHandler.prompts[1].endswith("Answer with exactly one word: yes or no.")
    assert _SeqHandler.prompts[1].startswith(_SeqHandler.prompts[0])


def test_judge_empty_vs_network_fail_buckets(seq_judge_server, tmp_path):
    """空返回（choices 无正文）与网络失败（连接拒绝）分桶：unparsed /
    judge_failed 各计 1，不互串。"""
    _SeqHandler.contents = ["__EMPTY_CHOICES__", "maybe"]   # q1 空正文、q2 乱答
    client = judge.OpenAIJudgeClient(seq_judge_server, "jm", timeout_s=10)
    questions = [dict(MINI_QUESTIONS[0]), dict(MINI_QUESTIONS[1])]
    hyp = {str(q["question_id"]): "h" for q in questions}
    out = tmp_path / "out"
    stats = judge.judge_all(questions, hyp, out, client, "jm", concurrency=1)
    cache = score.load_judge_cache(out / "judge_cache")
    qs = [dict(q) for q in questions]
    sc = score.build_scorecard(qs, hyp, cache,
                               {"reader_model": "r", "judge_model": "jm",
                                "embedder": "", "backend": "sqlite", "k": 3})
    # 空正文 → 重问仍空/乱答 ⇒ unparsed（无 error），不是 judge_failed
    assert sc["excluded"]["unparsed"]["n"] == 2
    assert sorted(sc["excluded"]["unparsed"]["question_ids"]) == \
        ["mini_q1", "mini_q2"]
    assert sc["excluded"]["judge_failed"]["n"] == 0

    # 网络失败桶：连不上的端口 ⇒ 全走 judge_failed，不进 unparsed
    bad_client = judge.OpenAIJudgeClient("http://127.0.0.1:1/v1", "jm",
                                         timeout_s=2)
    out2 = tmp_path / "out2"
    stats2 = judge.judge_all(questions, hyp, out2, bad_client, "jm",
                             concurrency=1)
    assert stats2["n_failed"] == 2
    cache2 = score.load_judge_cache(out2 / "judge_cache")
    sc2 = score.build_scorecard(qs, hyp, cache2,
                                {"reader_model": "r", "judge_model": "jm",
                                 "embedder": "", "backend": "sqlite", "k": 3})
    assert sc2["excluded"]["judge_failed"]["n"] == 2
    assert sc2["excluded"]["unparsed"]["n"] == 0


def test_retry_unparsed_mode_merges_and_rescues(seq_judge_server, tmp_path):
    """补判模式：预置 3 题 unparsed 的迷你 scorecard + 缓存 hypotheses，
    --retry-unparsed 后假服务全返 yes → unparsed=0、分母变大、
    protocol_deviation 含补判行。"""
    mini_file = write_mini_dataset(tmp_path / "mini.json")
    out = tmp_path / "out"
    out.mkdir()
    (out / "hypotheses.jsonl").write_text(
        "\n".join(json.dumps({"question_id": str(q["question_id"]),
                              "hypothesis": "h-" + str(q["question_id"])})
                  for q in MINI_QUESTIONS) + "\n", encoding="utf-8")
    # 第一轮：假服务全回乱答 → 3 题全 unparsed（各自重问链跑满）
    _SeqHandler.contents = ["zzz gibberish"] * 6
    client = judge.OpenAIJudgeClient(seq_judge_server, "jm", timeout_s=10)
    judge.judge_all([dict(q) for q in MINI_QUESTIONS],
                    {str(q["question_id"]): "h-" + str(q["question_id"])
                     for q in MINI_QUESTIONS},
                    out, client, "jm", concurrency=1)
    rc = score.main(["--dataset", str(mini_file), "--out", str(out),
                     "--backend", "sqlite", "--k", "3",
                     "--reader-model", "r", "--judge-model", "jm"])
    assert rc == 0
    sc1 = json.loads((out / "scorecard.json").read_text(encoding="utf-8"))
    assert sc1["excluded"]["unparsed"]["n"] == 3
    assert sc1["n_valid"] == 0
    assert sc1["accuracy"] == "no_observations"

    # 补判：假服务全回 yes → 3 题全捞回
    _SeqHandler.contents = ["yes"] * 9
    rc2 = judge.main(["--dataset", str(mini_file),
                      "--hypotheses", str(out / "hypotheses.jsonl"),
                      "--out", str(out), "--mode", "openai",
                      "--judge-base-url", seq_judge_server,
                      "--judge-model", "jm",
                      "--retry-unparsed", str(out / "scorecard.json")])
    assert rc2 == 0
    # 补判模式自带重算（复用 score.build_scorecard 同口径）：unparsed 清零、
    # 分母 0 → 3、protocol_deviation 含补判行 —— scorecard.json 即终态
    sc2 = json.loads((out / "scorecard.json").read_text(encoding="utf-8"))
    assert sc2["excluded"]["unparsed"]["n"] == 0
    assert sc2["n_valid"] == 3 and sc2["n_yes"] == 3
    assert sc2["accuracy"] == 1.0
    assert "unparsed 补判" in sc2["protocol_deviation"]
    assert "原 3 题，捞回 3 题，剩 0 题" in sc2["protocol_deviation"]

    # score.py 重算同样消费合并后的 cache：unparsed=0、分母 3 不回退
    # （基线 score.py 会把补判行归位成引用串 —— 补判行由补判模式负责维护）
    rc3 = score.main(["--dataset", str(mini_file), "--out", str(out),
                      "--backend", "sqlite", "--k", "3",
                      "--reader-model", "r", "--judge-model", "jm"])
    assert rc3 == 0
    sc3 = json.loads((out / "scorecard.json").read_text(encoding="utf-8"))
    assert sc3["excluded"]["unparsed"]["n"] == 0
    assert sc3["n_valid"] == 3 and sc3["accuracy"] == 1.0
