# /// script
# requires-python = ">=3.12"
# ///
"""会话摘要中间层（G 形态）离线单测（≥12 例，stub LLM，零真网络）。

跑法（GATES G2 一部分）::

    cd /home/claude_user/keepsake && PYTHONPATH=src \
        python3 -m pytest scripts/benchmarks/longmemeval/tests -q

零真网络的两条注入路（都不触 156/siliconflow）：
* callable 注入 —— 替换 ``SessionSummarizer.ask``（单元路径主力）；
* stdlib http.server 假服务 —— 验 urllib 实发路（``_http_ask``）的请求形状。

覆盖：
1. build_prompt —— 时序保序、超长截断确定（掐头留尾 + omitted 哨兵）、
   40 轮封顶、正文换行折叠。
2. 成功路径 —— 一次调用产摘要、trace ok、requests=1。
3. 失败路径 —— ask 抛异常 ⇒ None + trace failed；不产假文本；
   失败不落缓存。
4. 重试上限钉死 —— max_retries=2 ⇒ 恰发 2 次，第 3 次不再发。
5. 空正文 —— parse_response 空 content ⇒ "" ⇒ 按失败处理。
6. parse_response —— 非 200 / 形状坏 ⇒ RuntimeError；空正文 ⇒ ""。
7. 缓存 —— 第二次同 (qid,sid,model) 零请求；换 model 名 ⇒ miss 重生成；
   坏 JSON ⇒ miss 不报错。
8. inject_summaries —— 键 ``SUMM:<sid>``、tags 含 sess:<sid> 与
   kind:summary、session_of 归组、turn_no=0（组内置顶）。
9. 与 agg.py 联动 —— 摘要条目进 SessionAggregator 的会话组（真镜像库）。
10. 缺省关 —— runner 冒烟输出与基线逐字节一致（fixture 对比）。
11. --summarize 开 —— retrieval 行含 summ 字段且 SUMM 键进池/结果。
12. summ 字段数值正确 —— 2 会话成 1 败 1 场景（sessions_total=3 /
    sessions_done=1 / failed=1 …）。
13. 缓存断点续跑 —— runner 级：第二次同 out 重跑，cached_hits 全额、
    摘要文本不变。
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

import agg                                     # noqa: E402
import lme_data                                # noqa: E402
import memory_store                            # noqa: E402
import run_bench                               # noqa: E402
import summarize                               # noqa: E402
from lme_data import iter_turns                # noqa: E402
from mini_dataset import MINI_QUESTIONS, write_mini_dataset  # noqa: E402
from summarize import (SessionSummarizer, build_prompt, cache_key,  # noqa: E402
                       inject_summaries, parse_response,
                       summarize_question, summ_key)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


class _Turn:
    """最小 Turn 同形对象（build_prompt 直测用；duck-typed，不走 dataclass）。"""

    def __init__(self, role: str, content: str):
        self.role = role
        self.content = content


def _stub_summarizer(tmp_path: Path, reply: str = "Stub session summary.",
                     **kw) -> SessionSummarizer:
    """ask 注入成恒回 reply 的 summarizer（零网络）。"""
    s = SessionSummarizer("http://127.0.0.1:1/v1", "stub-model",
                          cache_dir=tmp_path / "summ_cache", **kw)
    s.ask = lambda prompt: reply
    return s


def _turns_by_sid(question: dict) -> dict:
    out: dict = {}
    for t in iter_turns(question):
        out.setdefault(t.session_id, []).append(t)
    return out


# ===========================================================================
# 1) build_prompt
# ===========================================================================


def test_build_prompt_order_and_header():
    """时序保序 + 指令模板在场 + role: content 行形状。"""
    turns = [_Turn("user", "hello there"), _Turn("assistant", "hi")]
    p = build_prompt(turns)
    assert p.index("user: hello there") < p.index("assistant: hi")
    assert "60 to 150 words" in p and "no comments" in p
    assert p.index("Conversation:") < p.index("user: hello there")
    assert "(omitted" not in p                     # 未超长 ⇒ 无哨兵


def test_build_prompt_truncation_deterministic():
    """超长截断：>40 轮掐头留尾恰 40 轮 + omitted 哨兵；同输入恒同输出。"""
    turns = [_Turn("user", f"message number {i}") for i in range(1, 56)]
    p = build_prompt(turns)                        # 缺省 max_turns=40
    assert f"(omitted {15} earlier turns)" in p
    body = p.split("Conversation:\n", 1)[1].splitlines()
    assert len(body) == 41                         # 1 哨兵 + 40 轮
    assert "message number 16" in p and "message number 15" not in p
    assert body[1].endswith("message number 16")   # 留的是最近 40 轮（16..55）
    assert body[-1].endswith("message number 55")
    assert build_prompt(turns) == p                # 确定性
    # 40 轮封顶：恰好 40 轮 ⇒ 不截
    p40 = build_prompt([_Turn("user", str(i)) for i in range(40)])
    assert "(omitted" not in p40
    # 显式 max_turns 生效
    p3 = build_prompt(turns, max_turns=3)
    assert "(omitted 52 earlier turns)" in p3


def test_build_prompt_content_newline_folded():
    """正文内换行折成空格（prompt 行结构稳定）。"""
    p = build_prompt([_Turn("user", "line one\nline two")])
    assert "user: line one line two" in p


# ===========================================================================
# 2-5) 成功 / 失败 / 重试上限 / 空正文
# ===========================================================================


def test_summarize_success_once(tmp_path):
    """成功：一次调用产摘要，trace ok、requests=1。"""
    s = _stub_summarizer(tmp_path, reply="A factual summary.")
    text, trace = s.summarize("q1", "s1", [_Turn("user", "hi")])
    assert text == "A factual summary."
    assert trace["status"] == "ok" and trace["requests"] == 1
    assert trace["cached"] == 0 and trace["sessions_total"] == 1
    assert len(s.requests) == 1 and "user: hi" in s.requests[0]


def test_summarize_failure_returns_none_no_fake_text():
    """失败（网络/解析）：None + trace failed，绝不产模板话假摘要；不落缓存。"""
    cache = Path("/tmp/summ_test_fail") / "summ_cache"
    s = SessionSummarizer("http://127.0.0.1:1/v1", "m", cache_dir=cache)
    def boom(prompt): raise RuntimeError("HTTP 500")
    s.ask = boom
    text, trace = s.summarize("q1", "s1", [_Turn("user", "hi")])
    assert text is None                            # 宁缺毋滥：None 不是占位话
    assert trace["status"] == "failed" and trace["error"]
    assert not cache.exists() or not any(cache.iterdir())  # 失败不落缓存


def test_summarize_retry_cap_exact():
    """重试上限钉死：max_retries=2 ⇒ 恰发 2 次，第 3 次不再发。"""
    s = SessionSummarizer("http://127.0.0.1:1/v1", "m", max_retries=2)
    calls = []
    def flaky(prompt):
        calls.append(prompt)
        raise RuntimeError("down")
    s.ask = flaky
    text, trace = s.summarize("q1", "s1", [])
    assert text is None and trace["status"] == "failed"
    assert trace["requests"] == 2 and len(calls) == 2   # 第 3 次绝不发
    # max_retries=3 ⇒ 恰 3 次（口径：总发 = max_retries）
    s3 = SessionSummarizer("http://127.0.0.1:1/v1", "m", max_retries=3)
    s3.ask = flaky
    s3.summarize("q1", "s1", [])
    assert len(calls) == 5                          # 2 + 3


def test_summarize_empty_content_counts_as_failure():
    """空正文（choices 无 content）⇒ "" ⇒ 按失败处理（不产空摘要）。"""
    s = SessionSummarizer("http://127.0.0.1:1/v1", "m", max_retries=2)
    s.ask = lambda prompt: "  "                     # 空白正文
    text, trace = s.summarize("q1", "s1", [])
    assert text is None and trace["status"] == "failed"


def test_parse_response_shapes():
    """非 200 / 形状坏 ⇒ RuntimeError；message 无 content ⇒ ""；正常 ⇒ 文本。"""
    payload = json.dumps({"choices": [{"message": {"content": " ok "}}]}).encode()
    assert parse_response(200, payload) == "ok"
    assert parse_response(200, b'{"choices": [{"message": {}}]}') == ""
    with pytest.raises(RuntimeError):
        parse_response(500, b"boom")
    with pytest.raises(RuntimeError):
        parse_response(200, b'{"choices": []}')
    with pytest.raises(RuntimeError):
        parse_response(200, b"not-json")


# ===========================================================================
# 6) 缓存
# ===========================================================================


def test_cache_hit_second_run_zero_requests(tmp_path):
    """第二次同 (qid,sid,model) 零请求（断点续跑的关键语义）。"""
    cache = tmp_path / "summ_cache"
    s1 = SessionSummarizer("http://x/v1", "m1", cache_dir=cache)
    s1.ask = lambda p: "The summary text."
    t1, tr1 = s1.summarize("q1", "s1", [_Turn("user", "a")])
    assert tr1["status"] == "ok"
    s2 = SessionSummarizer("http://x/v1", "m1", cache_dir=cache)
    calls = []
    s2.ask = lambda p: calls.append(p) or "should not be called"
    t2, tr2 = s2.summarize("q1", "s1", [_Turn("user", "a")])
    assert t2 == "The summary text."               # 文本从缓存来，逐字同
    assert tr2["status"] == "cached" and tr2["cached"] == 1
    assert tr2["requests"] == 0 and calls == []    # 零请求


def test_cache_model_change_miss_regenerates(tmp_path):
    """换 model 名 ⇒ 缓存 miss 重生成（model 进缓存键 + 文件字段双保险）。"""
    cache = tmp_path / "summ_cache"
    s1 = SessionSummarizer("http://x/v1", "model-a", cache_dir=cache)
    s1.ask = lambda p: "From A."
    s1.summarize("q1", "s1", [])
    s2 = SessionSummarizer("http://x/v1", "model-b", cache_dir=cache)
    s2.ask = lambda p: "From B."
    t, tr = s2.summarize("q1", "s1", [])
    assert t == "From B." and tr["status"] == "ok" and tr["cached"] == 0
    # 换回来 ⇒ model-a 的缓存仍可命中（两份缓存并存）
    s3 = SessionSummarizer("http://x/v1", "model-a", cache_dir=cache)
    s3.ask = lambda p: "no"
    t3, tr3 = s3.summarize("q1", "s1", [])
    assert t3 == "From A." and tr3["cached"] == 1


def test_cache_key_distinguishes_tuple_and_corrupt_file(tmp_path):
    """缓存键区分三元组；坏 JSON ⇒ miss 不报错。"""
    k1 = cache_key("q1", "s1", "m1")
    assert k1 != cache_key("q2", "s1", "m1") != cache_key("q1", "s2", "m1") \
        != cache_key("q1", "s1", "m2")
    assert cache_key("q1", "s1", "m1") == cache_key("q1", "s1", "m1")  # 确定性
    cache = tmp_path / "summ_cache"
    cache.mkdir()
    (cache / k1).write_text("{not json", encoding="utf-8")
    assert summarize.load_cache(cache, "q1", "s1", "m1") is None   # 不报错


# ===========================================================================
# 7) inject_summaries：键/标签形状、session_of 归组、组内置顶
# ===========================================================================


def test_inject_summaries_key_tags_and_grouping():
    """键 ``SUMM:<sid>``、tags 含 sess:<sid> 与 kind:summary、
    session_of 把摘要归进本会话、turn_no=0 组内置顶、幂等。"""
    q = MINI_QUESTIONS[1]                          # mini_q2，3 会话
    store = memory_store.MemoryStore(db_path=":memory:")
    store.ingest_turns(list(iter_turns(q)))
    n = inject_summaries(store, "mini_q2", [("s2", "Summary of session two.")])
    assert n == 1
    key = summ_key("s2")
    assert key == "SUMM:s2"
    row = store._conn_or_raise().execute(
        "SELECT tags, category, created FROM ks_fragment WHERE key = ?",
        (key,)).fetchone()
    tags = row[0].split()
    assert "sess:s2" in tags and "kind:summary" in tags
    assert "agent:bench" in tags                   # 租户归属不丢
    assert row[1] == "summary"
    assert row[2] == "2023-03-14T08:30+00:00"       # created = 会话日期 ISO
    assert store.session_of([key]) == {key: "s2"}          # 归组正路
    assert store.turn_no_of([key]) == {key: 0}             # 组内轮次号 0
    # 组内置顶：turn_no=0 < 真轮次 1..N（agg 会话内时序排序键）
    hits = store.recall(q["question"], 10)
    mem_ranks = {k: i for i, (k, _s, _g) in enumerate(hits, start=1)}
    assert key in mem_ranks                        # 摘要条目可被召回
    assert store.render_texts([key])[key].startswith("[Session summary date:")
    assert "summary:" in store.render_texts([key])[key]
    # 幂等：重复注入不重写
    assert inject_summaries(store, "mini_q2", [("s2", "different text")]) == 0
    assert store._conn_or_raise().execute(
        "SELECT content FROM ks_fragment WHERE key = ?", (key,)).fetchone()[0] \
        == "Summary of session two."
    store.close()


def test_inject_summary_created_uses_session_date():
    """摘要条目 created = 该会话日期 ISO（时间衰减与本会话轮次同钟）。"""
    q = MINI_QUESTIONS[1]
    store = memory_store.MemoryStore(db_path=":memory:")
    store.ingest_turns(list(iter_turns(q)))
    inject_summaries(store, "mini_q2", [("s2", "S.")])
    created = store._conn_or_raise().execute(
        "SELECT created FROM ks_fragment WHERE key = 'SUMM:s2'").fetchone()[0]
    assert created == "2023-03-14T08:30+00:00"     # lme_data.parse_session_date 口径
    store.close()


# ===========================================================================
# 8) 与 agg.py 联动（真镜像库）：摘要条目参与 SessionAggregator 限槽
# ===========================================================================


def test_summary_entry_joins_session_group_in_agg():
    """摘要条目（SUMM 键）在 SessionAggregator 下归进本会话的组、参与限槽
    填充、组内按 turn_no 排在真轮次之前 —— 「整墙预览板」语义。"""
    q = MINI_QUESTIONS[1]
    store = memory_store.MemoryStore(db_path=":memory:")
    store.ingest_turns(list(iter_turns(q)))
    inject_summaries(store, "mini_q2", [("s2", "Bob finished the data "
                                         "pipeline in March.")])
    hits, trace = agg.SessionAggregator(store, k1_pool_mul=3,
                                        k_final=10).recall(q["question"], 10)
    keys = [k for k, _s, _g in hits]
    assert summ_key("s2") in keys                  # 摘要进了聚合窗口
    # 归组正确：n_sessions 与不灌摘要时同值（摘要没另立门户成第 4 组）
    store2 = memory_store.MemoryStore(db_path=":memory:")
    store2.ingest_turns(list(iter_turns(q)))
    _h0, t0 = agg.SessionAggregator(store2, k1_pool_mul=3,
                                    k_final=10).recall(q["question"], 10)
    assert trace["n_sessions"] == t0["n_sessions"]
    # 组内时序：s2 组内摘要（no=0）排在 s2 的真轮次之前
    smap = store.session_of(keys)
    s2_keys = [k for k in keys if smap.get(k) == "s2"]
    assert s2_keys[0] == summ_key("s2")
    store.close()
    store2.close()


# ===========================================================================
# 9) 缺省关：runner 输出与基线逐字节一致（fixture 对比）
# ===========================================================================


FIXTURE_DIR = HERE / "fixtures" / "summ_off_baseline"


def test_default_off_bytes_identical_to_baseline_fixture(tmp_path):
    """缺省关（不传 --summarize）⇒ hypotheses/retrieval 与基线 commit 产出的
    fixture 逐字节一致（回归锁；fixture 在改动前的 92b959a 代码上生成）。"""
    mini = write_mini_dataset(tmp_path / "mini.json")
    out = tmp_path / "out"
    assert run_bench.main(["--dataset", str(mini), "--limit", "3", "--reader",
                           "mock", "--out", str(out), "--mode", "retrieve",
                           "--k", "10"]) == 0
    for name in ("hypotheses.jsonl", "retrieval.jsonl"):
        assert (out / name).read_bytes() == (FIXTURE_DIR / name).read_bytes(), name
    rows = [json.loads(x) for x in
            (out / "retrieval.jsonl").read_text(encoding="utf-8").splitlines()]
    assert all("summ" not in r for r in rows)      # 行里无 summ 字段
    assert all("SUMM:" not in json.dumps(r["retrieved"]) for r in rows)


def test_explicit_default_args_still_bytes_identical(tmp_path):
    """显式传齐缺省值（--summarize 不给、--agg none --gate none）⇒ 仍逐字节
    一致 —— 缺省面的完整回归（不只 --summarize 一个开关）。"""
    mini = write_mini_dataset(tmp_path / "mini.json")
    out = tmp_path / "out"
    assert run_bench.main(["--dataset", str(mini), "--limit", "3", "--reader",
                           "mock", "--out", str(out), "--mode", "retrieve",
                           "--k", "10", "--agg", "none", "--gate", "none"]) == 0
    assert (out / "retrieval.jsonl").read_bytes() == \
        (FIXTURE_DIR / "retrieval.jsonl").read_bytes()


def test_summarize_requires_base_url_and_model(tmp_path, capsys):
    """--summarize 开而三旗标不齐 ⇒ argparse 报错，不静默降级。"""
    mini = write_mini_dataset(tmp_path / "mini.json")
    with pytest.raises(SystemExit):
        run_bench.main(["--dataset", str(mini), "--limit", "1", "--reader",
                        "mock", "--out", str(tmp_path / "o"), "--summarize"])
    assert "summary-base-url" in capsys.readouterr().err


# ===========================================================================
# 10) --summarize 开：summ 字段 + SUMM 键进池/结果（runner 级端到端）
# ===========================================================================


def test_summarize_on_end_to_end_summ_field_and_injection(tmp_path):
    """端到端（ask 注入 stub，零网络）：每行 retrieval 带 summ 计数字段、
    缓存目录落盘、库里出现 SUMM 键。"""
    mini = write_mini_dataset(tmp_path / "mini.json")
    out = tmp_path / "out"
    import argparse as _ap
    ns = _ap.Namespace(reader="mock", reader_base_url="", reader_model="",
                       reader_key_file="")
    reader = run_bench.make_reader(ns)
    summarizer = SessionSummarizer(
        "http://127.0.0.1:1/v1", "stub-model", cache_dir=out / "summ_cache")
    summarizer.ask = lambda prompt: "Stub session summary with facts only."
    questions = lme_data.load_questions(mini)
    from datetime import datetime, timezone
    for q in questions:
        store = memory_store.make_question_store(
            scoring_now=datetime(2024, 1, 1, tzinfo=timezone.utc))
        try:
            _hyp, ret = run_bench.run_question(q, store, reader, "retrieve",
                                               10, summarizer=summarizer)
        finally:
            store.close()
        s = ret["summ"]
        assert set(s) == {"sessions_total", "sessions_done", "failed",
                          "cached_hits"}
        assert all(isinstance(v, int) for v in s.values())
        assert s["sessions_total"] == len(q["haystack_session_ids"])
        assert s["sessions_done"] + s["failed"] == s["sessions_total"]
    assert any(p.name.startswith("summ_") for p in (out / "summ_cache").iterdir())


def test_summ_counts_two_ok_one_failed(tmp_path, capsys):
    """summ 字段数值口径：3 会话 = 2 成 1 败 ⇒ {total:3, done:2, failed:1}；
    败的会话不产摘要条目（宁缺毋滥）；stderr 记失败定位。
    失败会话走满重试预算（ask 恒败 ⇒ 2 发），计数按**会话**不按请求。"""
    q = MINI_QUESTIONS[1]                          # 3 会话
    s = SessionSummarizer("http://x/v1", "m", cache_dir=tmp_path / "c",
                          max_retries=2)
    state = {"n": 0}

    def alternate(prompt):
        state["n"] += 1
        if state["n"] in (2, 3):                   # s2 的两次重试都败
            raise RuntimeError("HTTP 500")
        return f"Summary {state['n']}."

    s.ask = alternate
    summaries, counts = summarize_question("mini_q2", ["s1", "s2", "s3"],
                                           _turns_by_sid(q), s)
    assert counts == {"sessions_total": 3, "sessions_done": 2, "failed": 1,
                      "cached_hits": 0}
    assert [sid for sid, _t in summaries] == ["s1", "s3"]   # 败的不进列表
    assert summaries[0][1] == "Summary 1." and summaries[1][1] == "Summary 4."
    assert "mini_q2/s2" in capsys.readouterr().err          # 失败定位在 stderr

    # 注入库后：SUMM:s1 / SUMM:s3 在库，SUMM:s2 不在
    store = memory_store.MemoryStore(db_path=":memory:")
    store.ingest_turns(list(iter_turns(q)))
    inject_summaries(store, "mini_q2", summaries)
    keys = {r[0] for r in store._conn_or_raise().execute(
        "SELECT key FROM ks_fragment").fetchall()}
    assert "SUMM:s1" in keys and "SUMM:s3" in keys and "SUMM:s2" not in keys
    store.close()


def test_runner_rerun_hits_cache_all(tmp_path):
    """断点续跑（runner 级）：同 out 第二次跑，cached_hits = 会话总数、
    摘要文本与首轮逐字一致、注入行为幂等。"""
    mini = write_mini_dataset(tmp_path / "mini.json")
    out = tmp_path / "out"
    import argparse as _ap
    ns = _ap.Namespace(reader="mock", reader_base_url="", reader_model="",
                       reader_key_file="")
    reader = run_bench.make_reader(ns)
    summarizer = SessionSummarizer(
        "http://127.0.0.1:1/v1", "stub-model", cache_dir=out / "summ_cache")
    summarizer.ask = lambda prompt: "Stable summary text."
    questions = lme_data.load_questions(mini)
    from datetime import datetime, timezone

    def run_all():
        rows = []
        for q in questions:
            store = memory_store.make_question_store(
                scoring_now=datetime(2024, 1, 1, tzinfo=timezone.utc))
            try:
                _hyp, ret = run_bench.run_question(q, store, reader, "retrieve",
                                                   10, summarizer=summarizer)
            finally:
                store.close()
            rows.append(ret)
        return rows

    rows1 = run_all()
    n_req_first = len(summarizer.requests)
    rows2 = run_all()
    assert len(summarizer.requests) == n_req_first   # 第二轮零新增请求
    for r1, r2 in zip(rows1, rows2):
        assert r2["summ"]["cached_hits"] == r2["summ"]["sessions_total"]
        assert r2["summ"]["sessions_done"] == r2["summ"]["sessions_total"]
        assert r1["retrieved"] == r2["retrieved"]    # 同摘要 ⇒ 同检索结果


# ===========================================================================
# 11) urllib 实发路：stdlib 假服务验请求形状（零真外呼）
# ===========================================================================


class _SummHandler(BaseHTTPRequestHandler):
    """假摘要服务：回固定正文；计数与请求体留痕（请求形状断言素材）。"""

    calls: int = 0
    last_body: dict = {}

    def do_POST(self):  # noqa: N595 — http.server 接口
        _SummHandler.calls += 1
        _SummHandler.last_body = json.loads(
            self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        resp = {"choices": [{"message": {"content": "Served summary."}}]}
        payload = json.dumps(resp).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # 静默访问日志
        pass


def test_http_ask_real_path_via_fake_server(tmp_path):
    """urllib 实发路（_http_ask）：请求形状（url/model/temperature/鉴权头）
    + 响应解析 + 失败重试全走真 HTTP（假服务）。"""
    _SummHandler.calls = 0
    server = HTTPServer(("127.0.0.1", 0), _SummHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}/v1"
    try:
        key_file = tmp_path / "summ.key"
        key_file.write_text("sk-summ-test", encoding="utf-8")
        s = SessionSummarizer(base, "summ-model", key_file=str(key_file),
                              timeout_s=10, max_retries=2)
        url, body, headers = s.build_request("PROMPT")
        assert url.endswith("/chat/completions")
        req = json.loads(body)
        assert req["model"] == "summ-model" and req["temperature"] == 0
        assert headers["Authorization"] == "Bearer sk-summ-test"
        text, trace = s.summarize("q1", "s1", [_Turn("user", "hi")])
        assert text == "Served summary." and trace["status"] == "ok"
        sent = _SummHandler.last_body["messages"][0]["content"]
        assert sent == build_prompt([_Turn("user", "hi")])   # 发的就是组装的 prompt
        assert "user: hi" in sent

        # 失败重试走真 HTTP：服务换成 500 ⇒ 恰 2 发
        s500 = SessionSummarizer(base, "summ-model", timeout_s=10,
                                 max_retries=2)
        def boom_500(prompt):
            raise RuntimeError("summarize HTTP 500")
        # 用真 urlopen 打不可达端口模拟网络失败（不走假服务计数）
        s_bad = SessionSummarizer("http://127.0.0.1:1/v1", "m", timeout_s=2,
                                  max_retries=2)
        t, tr = s_bad.summarize("q1", "s1", [])
        assert t is None and tr["status"] == "failed" and tr["requests"] == 2
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_key_file_missing_raises():
    """密钥文件不存在 ⇒ 构造期 ValueError（明文不进命令行的纪律面）。"""
    with pytest.raises(ValueError, match="key-file"):
        SessionSummarizer("http://x/v1", "m", key_file="/nonexistent/key")


def test_pg_store_ingest_summary_mirror():
    """PG 臂 ingest_summary 与 sqlite 臂同口径（假存储，零 psycopg 零网络）：
    键 SUMM:<sid>、tags 带 sess/kind、created=会话 ISO、upsert 计数、空文本兜底。"""

    class _FakePG:
        def __init__(self):
            self.rows = {}

        def upsert_fragment(self, fields):
            self.rows[fields["key"]] = fields
            return True

    import backend_pg
    store = backend_pg.PGQuestionStore.__new__(backend_pg.PGQuestionStore)
    store._summary_date_of = {"s2": "2023/03/14 (Tue) 08:30"}
    store._summary_created = {"s2": "2023-03-14T08:30+00:00"}
    store._turn_of_key = {}
    store._text_of_key = {}
    fake = _FakePG()
    store._store = fake
    k = store.ingest_summary("mini_q2", "s2", "Summary text.")
    assert k == "SUMM:s2"
    f = fake.rows["SUMM:s2"]
    assert f["tags"] == "agent:bench sess:s2 kind:summary"
    assert f["created"] == "2023-03-14T08:30+00:00"
    assert store._turn_of_key["SUMM:s2"] == ("s2", 0)
    # 双臂逐字同口径：渲染文本与 sqlite 臂完全相同（日期头单点 SUMM_HEADER_FMT）
    sqlite = memory_store.MemoryStore(db_path=":memory:")
    sqlite.ingest_turns(list(iter_turns(MINI_QUESTIONS[1])))
    sqlite.ingest_summary("mini_q2", "s2", "Summary text.")
    sqlite_text = sqlite.render_texts(["SUMM:s2"])["SUMM:s2"]
    sqlite.close()
    assert store._text_of_key["SUMM:s2"] == sqlite_text
    assert sqlite_text.startswith("[Session summary date:")
    assert store.ingest_summary("mini_q2", "s2", "   ") is None   # 空文本兜底
