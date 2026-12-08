# /// script
# requires-python = ">=3.12"
# ///
"""LongMemEval harness 离线单测（≥8 例，全 mock 零网络，纯标准库 + pytest）。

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

import lme_data                              # noqa: E402
import memory_store                          # noqa: E402
import metrics                               # noqa: E402
import run_bench                             # noqa: E402
from mini_dataset import MINI_QUESTIONS, write_mini_dataset  # noqa: E402


@pytest.fixture()
def mini_file(tmp_path: Path) -> Path:
    return write_mini_dataset(tmp_path / "mini_oracle.json")


@pytest.fixture()
def store() -> memory_store.MemoryStore:
    s = memory_store.MemoryStore()          # 缺省=临时目录库，close 时清场
    yield s
    s.close()


# ===========================================================================
# 1) 装载：oracle JSON 形状解析
# ===========================================================================


def test_load_questions_validates_shape(mini_file: Path):
    """形状校验：合法迷你集解析出 3 题；缺字段/坏顶层报 ValueError。"""
    qs = lme_data.load_questions(mini_file)
    assert len(qs) == 3
    assert {q["question_id"] for q in qs} == {"mini_q1", "mini_q2", "mini_q3_abs"}

    bad = mini_file.with_name("bad.json")
    bad.write_text(json.dumps([{"question_id": "x"}]), encoding="utf-8")
    with pytest.raises(ValueError, match="缺字段"):
        lme_data.load_questions(bad)

    bad2 = mini_file.with_name("bad2.json")
    bad2.write_text('{"not": "a list"}', encoding="utf-8")
    with pytest.raises(ValueError, match="数组"):
        lme_data.load_questions(bad2)


def test_iter_turns_gold_and_dates():
    """轮级展开：金标只在 has_answer=true 的轮；日期原串保留 + ISO 可解析。"""
    q = MINI_QUESTIONS[0]
    turns = list(lme_data.iter_turns(q))
    assert len(turns) == 4
    assert [t.gold for t in turns] == [False, False, True, False]
    assert turns[2].session_date == "2023/05/20 (Sat) 09:15"     # 原串逐字保留
    assert turns[2].session_date_iso == "2023-05-20T09:15+00:00"
    assert turns[0].turn_index == 0 and turns[3].turn_index == 3  # 跨 session 连续
    assert "[Conversation date: 2023/05/20 (Sat) 09:15]" in turns[2].with_header()

    gold = lme_data.gold_turn_keys(q)
    assert gold == {("s2", 1)}
    # 弃权题：零金标轮
    assert lme_data.gold_turn_keys(MINI_QUESTIONS[2]) == set()
    assert lme_data.is_abstention(MINI_QUESTIONS[2])
    assert not lme_data.is_abstention(MINI_QUESTIONS[0])


def test_parse_session_date_variants():
    """日期解析：带时间/不带时间/坏串三档。"""
    assert lme_data.parse_session_date("2023/04/10 (Mon) 17:50") == "2023-04-10T17:50+00:00"
    assert lme_data.parse_session_date("2023/04/10 (Mon)") == "2023-04-10+00:00"
    assert lme_data.parse_session_date("") == ""
    assert lme_data.parse_session_date("no date here") == ""
    assert lme_data.parse_question_date("2023/04/10 (Mon) 17:50") is not None
    assert lme_data.parse_question_date("garbage") is None


# ===========================================================================
# 2) 适配器：灌入→召回金标命中 / stub 确定性 / 临时库副作用隔离
# ===========================================================================


def test_ingest_recall_gold_hit(store: memory_store.MemoryStore):
    """灌入 → 检索：金标轮命中且排前；recall 返回三元组可对照 gold。"""
    q = MINI_QUESTIONS[0]
    n = store.ingest_turns(lme_data.iter_turns(q))
    assert n == 4
    hits = store.recall("What is Anna's favorite fruit?", 3)
    assert len(hits) == 3
    assert all(isinstance(k, str) and isinstance(s, float) and g in (True, False, None)
               for k, s, g in hits)
    assert hits[0][2] is True, "top-1 必须是金标轮（香蕉句）"
    assert store.gold_index() == {("s2", 1): hits[0][0]}


def test_stub_embedder_deterministic():
    """stub 嵌入：同文本恒同向量、异文本异向量、维度恒定；写库走 blob 不炸。"""
    e1, e2 = memory_store.StubEmbedder(), memory_store.StubEmbedder()
    v1 = e1.get_embedding("hello world")
    v2 = e2.get_embedding("hello world")
    v3 = e2.get_embedding("different text")
    assert v1 == v2 and v1 != v3
    assert len(v1) == e1.dimension == 256
    assert e1.get_embedding("") is None
    # 注入点：自定义 embedder 被真正使用（blob 落库成功）
    s = memory_store.MemoryStore(db_path=":memory:", embedder=e1)
    q = MINI_QUESTIONS[0]
    assert s.ingest_turns(lme_data.iter_turns(q)) == 4
    s.close()


def test_temp_db_isolation_and_cleanup(tmp_path: Path):
    """临时库副作用隔离：缺省库落临时目录且 close 即清；显式路径互不可见。"""
    s1 = memory_store.MemoryStore()
    db_file = Path(s1._db_path)
    assert db_file.exists()                      # 库文件在临时目录里
    assert str(tmp_path) not in str(db_file)     # 不往 pytest 的 tmp_path 里写
    s1.ingest_turns(lme_data.iter_turns(MINI_QUESTIONS[0]))
    s1.close()
    assert not db_file.exists(), "close() 必须清掉临时目录（无落盘残留）"
    assert not Path(s1._tmp_dir).exists()

    # 显式路径的两个实例互不可见（A 灌的 B 搜不到）
    dba, dbb = tmp_path / "a.db", tmp_path / "b.db"
    sa = memory_store.MemoryStore(db_path=str(dba))
    sa.ingest_turns(lme_data.iter_turns(MINI_QUESTIONS[0]))
    sb = memory_store.MemoryStore(db_path=str(dbb))
    assert sb.recall("favorite fruit", 5) == []
    sa.close(); sb.close()


# ===========================================================================
# 3) reader openai 档：内置 http 假服务测请求形状与解析
# ===========================================================================


class _FakeHandler(BaseHTTPRequestHandler):
    """离线假 chat/completions：回显收到的模型名 + 断言 Authorization 形状。"""

    last_request: dict = {}
    received_auth: str = ""

    def do_POST(self):  # noqa: N595 — http.server 接口
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        _FakeHandler.last_request = {"path": self.path, "body": body}
        _FakeHandler.received_auth = self.headers.get("Authorization", "")
        resp = {"choices": [{"message": {"content": f"echo:{body['model']}"}}]}
        payload = json.dumps(resp).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # 静默访问日志
        pass


@pytest.fixture()
def fake_openai_server():
    server = HTTPServer(("127.0.0.1", 0), _FakeHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}/v1"
    server.shutdown()
    thread.join(timeout=5)


def test_openai_reader_request_shape_and_parse(fake_openai_server: str, tmp_path: Path):
    """openai 档：请求形状（端点/模型/温度/鉴权头）与响应解析全走通——零真网络。"""
    key_file = tmp_path / "reader.key"
    key_file.write_text("sk-test-123", encoding="utf-8")
    reader = run_bench.OpenAIReader(fake_openai_server, "test-model", str(key_file))

    # 请求形状纯函数断言（不联网）
    url, body, headers = reader.build_request("What?", ["ctx-a", "ctx-b"])
    assert url.endswith("/chat/completions")
    req = json.loads(body)
    assert req["model"] == "test-model" and req["temperature"] == 0
    assert req["messages"][-1]["content"] == "ctx-a\n\nctx-b\n\nQuestion: What?"
    assert headers["Authorization"] == "Bearer sk-test-123"

    # 假服务全链路
    ans = reader.answer("What?", ["ctx-a"])
    assert ans == "echo:test-model"
    assert _FakeHandler.last_request["path"] == "/v1/chat/completions"

    # 解析纯函数：非 200 / 坏形状显式报错
    with pytest.raises(RuntimeError, match="HTTP 500"):
        reader.parse_response(500, b"{}")
    with pytest.raises(RuntimeError, match="形状坏"):
        reader.parse_response(200, b'{"choices": []}')


# ===========================================================================
# 4) 端到端：迷你 3 题 mock 跑通 + 行数 + 字段形状 + 续跑幂等
# ===========================================================================


def test_end_to_end_mini_3_questions(tmp_path: Path, mini_file: Path):
    """迷你 3 题 mock 全跑通：两文件各 3 行、形状对、弃权题照记。"""
    out = tmp_path / "out"
    rc = run_bench.main(["--dataset", str(mini_file), "--reader", "mock",
                         "--out", str(out), "--mode", "retrieve", "--k", "3"])
    assert rc == 0
    hyp_lines = (out / "hypotheses.jsonl").read_text(encoding="utf-8").splitlines()
    ret_lines = (out / "retrieval.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(hyp_lines) == 3
    assert len(ret_lines) == 3

    rows = [json.loads(x) for x in hyp_lines]
    assert [r["question_id"] for r in rows] == ["mini_q1", "mini_q2", "mini_q3_abs"]
    for r in rows:
        assert set(r.keys()) == {"question_id", "hypothesis"}
        assert isinstance(r["hypothesis"], str)
    # mock = 第一条命中片段前 200 字（带日期头）
    assert rows[0]["hypothesis"].startswith("[Conversation date: ")

    rets = [json.loads(x) for x in ret_lines]
    by_id = {r["question_id"]: r for r in rets}
    assert by_id["mini_q1"]["gold_hits"] >= 1 and by_id["mini_q1"]["num_gold"] == 1
    assert by_id["mini_q2"]["num_gold"] == 1
    assert by_id["mini_q3_abs"]["is_abstention"] is True
    assert by_id["mini_q3_abs"]["num_gold"] == 0          # 弃权题零金标
    assert by_id["mini_q3_abs"]["recall_at_k"] is None     # 分母 0 ⇒ None


def test_resume_idempotent_no_reingest(tmp_path: Path, mini_file: Path,
                                       store: memory_store.MemoryStore):
    """续跑幂等：二次运行零新行、不重复灌库（ingest 层同轮跳过）。"""
    out = tmp_path / "out"
    argv = ["--dataset", str(mini_file), "--reader", "mock",
            "--out", str(out), "--mode", "retrieve", "--k", "3"]
    assert run_bench.main(argv) == 0
    hyp1 = (out / "hypotheses.jsonl").read_text(encoding="utf-8")
    ret1 = (out / "retrieval.jsonl").read_text(encoding="utf-8")

    assert run_bench.main(argv) == 0
    assert (out / "hypotheses.jsonl").read_text(encoding="utf-8") == hyp1
    assert (out / "retrieval.jsonl").read_text(encoding="utf-8") == ret1

    # ingest 层幂等：同轮重灌零新写入（run_bench 续跑「不重复灌入」的地基）
    q = MINI_QUESTIONS[0]
    assert store.ingest_turns(lme_data.iter_turns(q)) == 4
    assert store.ingest_turns(lme_data.iter_turns(q)) == 0
    assert store.turn_count() == 4


def test_closed_book_mode_and_failure_isolation(tmp_path: Path):
    """closed-book 假设=空串；坏题不拖垮整轮（其余题照常产出）。"""
    ds = tmp_path / "ds.json"
    broken = dict(MINI_QUESTIONS[0])
    broken["question_id"] = "mini_bad"
    broken["haystack_session_ids"] = ["s1", "s2"]
    broken["haystack_dates"] = ["2023/04/10 (Mon) 17:50"]     # 长度不等 ⇒ 展开时炸
    ds.write_text(json.dumps([broken, MINI_QUESTIONS[1]]), encoding="utf-8")

    out_cb = tmp_path / "out_cb"
    assert run_bench.main(["--dataset", str(ds), "--reader", "mock",
                           "--out", str(out_cb), "--mode", "closed-book",
                           "--k", "2"]) == 0
    rows = [json.loads(x) for x in
            (out_cb / "hypotheses.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1                       # 坏题被记错跳过
    assert rows[0]["question_id"] == "mini_q2"
    assert rows[0]["hypothesis"] == ""          # closed-book：无上下文 ⇒ 空假设


# ===========================================================================
# 5) metrics：分母口径与弃权题单列
# ===========================================================================


def test_metrics_denominators_and_abstention(tmp_path: Path, mini_file: Path):
    """metrics：检索题分母=金标轮数；弃权题单列不进分母；MRR/hit@1 口径。"""
    out = tmp_path / "out"
    run_bench.main(["--dataset", str(mini_file), "--reader", "mock",
                    "--out", str(out), "--mode", "retrieve", "--k", "3"])
    rows = metrics.load_retrieval(out / "retrieval.jsonl")
    summary = metrics.summarize_with_all(rows)

    assert "multi-session" in summary["by_type"]
    assert "single-session-user" in summary["by_type"]
    ab = summary["abstention"]
    assert ab["n"] == 1 and ab["n_any_retrieved"] in (0, 1)
    assert ab["recall_at_k"] is None             # 弃权题桶永远无 recall

    # 手工核一道：mini_q1 金标 1 轮，若 top-1 命中 ⇒ recall 1.0 / hit@1 1.0 / rr 1.0
    g = summary["by_type"]["single-session-user"]
    if g["hit_at_1"] == 1.0:
        assert g["recall_at_k"] == 1.0 and g["mrr"] == 1.0
    # 表格可渲染且弃权段落出现
    table = metrics.format_table(summary)
    assert "弃权题" in table and "| question_type |" in table

    # 空文件 → 退出码 1（显式失败，不静默当 0 分）
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    assert metrics.main(["--retrieval", str(empty)]) == 1
