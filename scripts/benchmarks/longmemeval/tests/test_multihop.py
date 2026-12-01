# /// script
# requires-python = ">=3.12"
# ///
"""multihop（C 形态二轮词法聚合）离线单测（≥8 例，假 store / 真 sqlite 镜像，零网络）。

跑法（GATES G2 一部分）::

    cd /home/claude_user/keepsake && PYTHONPATH=src \
        python3 -m pytest scripts/benchmarks/longmemeval/tests -q
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))       # scripts/benchmarks/longmemeval/
sys.path.insert(0, str(HERE))              # tests/（mini_dataset）

import lme_data                              # noqa: E402
import memory_store                          # noqa: E402
import multihop                              # noqa: E402
import run_bench                             # noqa: E402
from mini_dataset import write_mini_dataset  # noqa: E402
from multihop import (Clue, MultiHopRecall, extract_clues,  # noqa: E402
                      select_clues, compose_query, trace_summary)


# ---------------------------------------------------------------------------
# 假 store（零网络；recall 行为完全脚本化，call 计数供 no-op 断言）
# ---------------------------------------------------------------------------


class FakeStore:
    """脚本化假 store：按「查询含哪个钩子词」返回预置命中。

    routes 按**插入序**检查、首个命中的钩子生效 —— 具体钩子词（二轮线索）
    必须先于宽泛钩子词（原问题词面）登记，否则二轮查询（原问题+线索拼接）
    会误触宽泛路由。
    """

    def __init__(self, routes: dict, texts: dict):
        self._routes = routes
        self._texts = texts
        self.calls: list = []

    def recall(self, query: str, k: int = 10):
        self.calls.append(query)
        for hook, hits in self._routes.items():
            if hook in query:
                return list(hits)
        return []

    def render_texts(self, keys):
        return {key: self._texts[key] for key in keys if key in self._texts}


class CountingStore:
    """只计数的假 store：恒零命中（no-op 断言专用）。"""

    def __init__(self):
        self.n_calls = 0

    def recall(self, query: str, k: int = 10):
        self.n_calls += 1
        return []


# ===========================================================================
# 1) 桥接核心场景：真镜像库 —— 直接问句单轮 miss，经 B 会话人名线索二轮 hit
# ===========================================================================


_BRIDGE_Q = {
    "question_id": "bridge_q1",
    "question": "What did my neighbor bring to the gathering?",
    "answer": "quiche",
    "question_type": "multi-session",
    "question_date": "2023/08/01 (Tue) 10:00",
    # 金标轮与问句**零共词**（what/did/neighbor/bring/the/gathering 都不出现在
    # 答案句里），且落在最旧 session ⇒ 单轮 top-10 里它只可能靠 pad 兜底，而
    # pad 按 created 降序先填最新 session ⇒ 答案轮被挤出窗口（真 miss）。
    # 桥 = 会话 B 里可命中的人名「Maya Reyes」（双词专名 ⇒ proper 线索，
    # kind 优先级高于高频词，稳进 max_clues）。
    "haystack_session_ids": ["sA", "sB", "sC"],
    "haystack_dates": ["2023/05/01 (Mon) 09:00", "2023/06/10 (Sat) 12:00",
                       "2023/07/20 (Thu) 08:00"],
    "haystack_sessions": [
        [   # 会话 A（最旧）：答案轮 + 确认轮
            {"role": "user",
             "content": "Maya Reyes contributed her signature quiche for everyone.",
             "has_answer": True},
            {"role": "assistant", "content": "Tasty choice.", "has_answer": False},
        ],
        [   # 会话 B：不含答案词，但含人名线索（问句的 gathering 词面可命中）
            {"role": "user",
             "content": "At the gathering, Maya Reyes spoke about her famous bake.",
             "has_answer": False},
            {"role": "assistant", "content": "Noted.", "has_answer": False},
        ],
        [   # 会话 C（最新）：10 轮无关闲聊 —— 单轮 pad 窗口被它们占满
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


@pytest.fixture()
def bridge_store():
    s = memory_store.MemoryStore(db_path=":memory:")
    s.ingest_turns(lme_data.iter_turns(_BRIDGE_Q))
    yield s
    s.close()


def test_bridge_single_turn_miss_multihop_hit(bridge_store):
    """桥接核心：单轮 recall 捞不到答案轮（miss）；multihop 经人名线索二轮捞到（hit）。"""
    gold_key = bridge_store.gold_index()[("sA", 1)]
    single = bridge_store.recall(_BRIDGE_Q["question"], 10)
    single_keys = {k for k, _s, _g in single}
    assert gold_key not in single_keys, "前提成立性：单轮必须 miss（假库坏了就修假库）"

    results, trace = MultiHopRecall(bridge_store, k1=5, k_final=10,
                                    max_clues=3).recall(_BRIDGE_Q["question"], 10)
    hit_keys = {k for k, _s, _g in results}
    assert gold_key in hit_keys, "二轮聚合必须捞到答案轮"
    assert trace["key_rounds"][gold_key] == [2], "答案轮必须恰好来自第二轮"
    assert any("Maya Reyes" in q for q in trace["round2_queries"]), \
        "扩展查询里必须带人名线索"


# ===========================================================================
# 2) 线索抽取：日期两类表达 + 差集 + max_clues
# ===========================================================================


def test_extract_clues_date_variants():
    """`2023-07-12` 与 `July 12, 2023` 两类日期都被抽出并归一成同一条查询。"""
    clues = extract_clues("when?", ["met on 2023-07-12 at the cafe"])
    iso = [c for c in clues if c.kind == "date"]
    assert any(c.norm == "2023-07-12" for c in iso)

    clues2 = extract_clues("when?", ["met on July 12, 2023 at the cafe"])
    iso2 = [c for c in clues2 if c.kind == "date"]
    assert any(c.norm == "2023-07-12" for c in iso2)

    # 成查询：两类表达扩展出的查询都带规范 ISO 词面
    q_iso = compose_query("when?", select_clues(clues, 3)[0])
    q_en = compose_query("when?", select_clues(clues2, 3)[0])
    assert "2023-07-12" in q_iso and "2023-07-12" in q_en


def test_clue_dedup_and_question_overlap():
    """差集：已在原问题里的词不重复进扩展查询；max_clues 截断生效。"""
    clues = extract_clues("banana", ["banana banana apple cherry durma fig"])
    sel = select_clues(clues, 5)
    assert not any(c.norm == "banana" for c in sel), "原问题已有词不得再当线索"
    assert len(sel) <= 5
    assert len(select_clues(clues, 1)) == 1
    assert len(select_clues(clues, 0)) == 0


def test_clue_merge_and_provenance():
    """跨片段合并：同 norm 线索 count 累加、src 取最小片段序号（取证锚点）。"""
    clues = extract_clues("q?", ["Dr. Alice Smith called", "met Alice Smith again"])
    alice = [c for c in clues if c.norm == "alice smith"]
    assert len(alice) >= 2                     # 两片段各出一条原始线索
    merged = select_clues(clues, 10)
    m = [c for c in merged if c.norm == "alice smith"]
    assert len(m) == 1 and m[0].count == 2 and m[0].src == 1


# ===========================================================================
# 3) RRF 合并与去重（假 store）
# ===========================================================================


def test_rrf_double_hit_ranks_above_single(tmp_path):
    """同 key 两轮都命中 → 排名高于任一单轮命中；去重按 key 生效（不重复出现）。"""
    store = FakeStore(
        routes={
            # 具体钩子（二轮线索）在前：二轮查询 "pine question alpha" 命中 alpha
            "alpha": [("K_DOUBLE", 0.6, None), ("K_R2", 0.5, None)],
            # 宽泛钩子（原问题词面）：一轮 + 二轮查询都含 "pine question"
            # ⇒ K_DOUBLE 恰好两轮都命中（这正是被测语义）
            "pine question": [("K_DOUBLE", 0.9, None), ("K_ONE", 0.8, None),
                              ("K_TWO", 0.7, None)],
        },
        # 命中文本除 alpha 外全是纯数字 ⇒ 唯一线索 alpha ⇒ 二轮恰一条查询，
        # RRF 各项可手算（见断言）
        texts={"K_DOUBLE": "alpha 700 701", "K_ONE": "800 801 802",
               "K_TWO": "900 901", "K_R2": "1000 1001 1002"})
    results, trace = MultiHopRecall(store, k1=3, k_final=10,
                                    max_clues=2).recall("pine question", 10)
    keys = [k for k, _s, _g in results]
    assert len(keys) == len(set(keys)), "RRF 合并后同 key 只许出现一次"
    assert keys[0] == "K_DOUBLE", "两轮都命中的 key 必须排第一"
    assert trace["key_rounds"]["K_DOUBLE"] == [1, 2]
    assert trace["key_rounds"]["K_ONE"] == [1]
    assert trace["key_rounds"]["K_R2"] == [2]
    assert trace["round2_queries"] == ["pine question alpha"]
    # 手算对照：K_DOUBLE = 1/61+1/61 > K_ONE = 1/62（同分与 K_R2 按 key 字典序）
    by_key = {k: s for k, s, _g in results}
    assert by_key["K_DOUBLE"] == pytest.approx(2 / 61)
    assert by_key["K_ONE"] == pytest.approx(1 / 62)
    assert keys.index("K_ONE") < keys.index("K_R2")
    # 4 个 key 里来自 round2 的占 2 个
    assert abs(trace_summary(trace)["round2_share"] - 0.5) < 1e-6


def test_rrf_matches_reference_formula():
    """融合分 = Σ 1/(60+rank)：手工算一遍对照实现输出。"""
    store = FakeStore(
        routes={"needle": [("A", 0.9, None), ("B", 0.8, None)]},
        texts={"A": "", "B": ""})               # 无线索词 ⇒ 无二轮查询
    results, _trace = MultiHopRecall(store, k1=2, k_final=5).recall("needle", 5)
    by_key = {k: s for k, s, _g in results}
    assert by_key["A"] == pytest.approx(1.0 / (60 + 1))
    assert by_key["B"] == pytest.approx(1.0 / (60 + 2))


# ===========================================================================
# 4) no-op / 确定性 / 降级
# ===========================================================================


def test_noop_first_round_empty_zero_round2_calls():
    """第一轮零命中 ⇒ 直接空返回、第二轮零调用（假 store 计数断言）。"""
    cs = CountingStore()
    results, trace = MultiHopRecall(cs, k1=5, k_final=5).recall("anything", 5)
    assert results == []
    assert trace["noop"] is True
    assert trace["round2_queries"] == []
    assert cs.n_calls == 1, "只许第一轮那一次 recall"


def test_deterministic_same_input_same_output():
    """确定性：同输入两次调用，结果序列与 trace 全等（无线程/随机因素）。"""
    def make():
        return FakeStore(
            routes={"needle": [("K1", 0.9, True), ("K2", 0.8, False)],
                    "beta": [("K3", 0.7, None)]},
            texts={"K1": "beta trail", "K2": "noise", "K3": "more noise"})
    r1, t1 = MultiHopRecall(make(), k1=5, k_final=5).recall("needle?", 5)
    r2, t2 = MultiHopRecall(make(), k1=5, k_final=5).recall("needle?", 5)
    assert r1 == r2 and t1 == t2


def test_store_without_render_texts_degrades_to_passthrough():
    """无 render_texts 的 store：无线索 ⇒ 不做第二轮，单轮结果原样透传。"""
    class Bare:
        def recall(self, query, k=10):
            return [("k1", 0.5, None), ("k2", 0.4, None)][:k]
    results, trace = MultiHopRecall(Bare(), k1=5, k_final=2).recall("q?", 2)
    assert [k for k, _s, _g in results] == ["k1", "k2"]
    assert trace["round2_queries"] == [] and trace["noop"] is False


# ===========================================================================
# 5) 旗标回归与端到端（真入口）
# ===========================================================================


def _ret_rows(out: Path):
    return [json.loads(x) for x in
            (out / "retrieval.jsonl").read_text(encoding="utf-8").splitlines()]


def test_flag_off_retrieval_rows_have_no_multihop_field(tmp_path):
    """旗标回归：不带 --multihop 时 retrieval 行不含 multihop 字段（旧格式逐字节）。"""
    mini = write_mini_dataset(tmp_path / "mini.json")
    out = tmp_path / "out_off"
    assert run_bench.main(["--dataset", str(mini), "--reader", "mock",
                           "--out", str(out), "--mode", "retrieve", "--k", "3"]) == 0
    rows = _ret_rows(out)
    assert len(rows) == 3
    assert all("multihop" not in r for r in rows), "缺省关时行形状必须与基线一致"
    assert all(set(r.keys()) == {"question_id", "question_type", "is_abstention",
                                 "retrieved", "gold_hits", "num_gold",
                                 "recall_at_k", "first_hit_rank", "k", "mode"}
               for r in rows)


def test_flag_on_end_to_end_mini_3_questions(tmp_path):
    """端到端：迷你 3 题 + --multihop + mock reader 跑通；3 行、每行带 multihop 摘要。"""
    mini = write_mini_dataset(tmp_path / "mini.json")
    out = tmp_path / "out_on"
    assert run_bench.main(["--dataset", str(mini), "--reader", "mock",
                           "--out", str(out), "--mode", "retrieve", "--k", "3",
                           "--multihop"]) == 0
    hyp_lines = (out / "hypotheses.jsonl").read_text(encoding="utf-8").splitlines()
    rows = _ret_rows(out)
    assert len(hyp_lines) == 3 and len(rows) == 3
    assert [r["question_id"] for r in rows] == ["mini_q1", "mini_q2", "mini_q3_abs"]
    for r in rows:
        assert set(r["multihop"].keys()) == {"round2_queries", "round2_hits",
                                             "round2_share", "clues", "noop"}
        assert isinstance(r["multihop"]["round2_queries"], int)
        assert 0.0 <= r["multihop"]["round2_share"] <= 1.0
    # 检索口径不因包装而破：金标命中计数仍在、弃权题仍天然 0 金标
    by_id = {r["question_id"]: r for r in rows}
    assert by_id["mini_q1"]["gold_hits"] >= 1 and by_id["mini_q1"]["num_gold"] == 1
    assert by_id["mini_q3_abs"]["num_gold"] == 0
    # 确定性（端到端级）：同参重跑，retrieved 序列全等
    out2 = tmp_path / "out_on2"
    assert run_bench.main(["--dataset", str(mini), "--reader", "mock",
                           "--out", str(out2), "--mode", "retrieve", "--k", "3",
                           "--multihop"]) == 0
    assert [r["retrieved"] for r in _ret_rows(out2)] == \
        [r["retrieved"] for r in rows]


def test_pipeline_shell_default_off_has_no_multihop(tmp_path):
    """壳层回归（judge 2026-12-01 抓到的那一类）：run_pipeline.sh 缺省不许透传 --multihop。

    单测只覆盖 run_bench.main 的旗标，壳层用 `${MULTIHOP:+--multihop}` 判「非空」
    而非「==1」，MULTIHOP=0 也会展开 ⇒ 缺省路径悄悄开二轮、与 `multihop=off` 日志自相矛盾。
    这里真跑一遍 pipeline（stub reader + stub judge），断言缺省输出行里没有 multihop 字段。
    """
    import subprocess
    mini = write_mini_dataset(tmp_path / "mini.json")
    out = tmp_path / "out_pipe_off"
    pipe = HERE.parent / "run_pipeline.sh"
    proc = subprocess.run(
        ["bash", str(pipe), "--dataset", str(mini), "--out", str(out),
         "--backend", "sqlite", "--limit", "3", "--k", "3",
         "--reader-mode", "stub", "--judge-mode", "stub"],
        capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "multihop=off" in proc.stdout
    rows = _ret_rows(out)
    assert len(rows) == 3
    assert all("multihop" not in r for r in rows), \
        "壳层缺省跑出了 multihop 字段 ⇒ ${MULTIHOP:+...} 类非空展开又回来了"


def test_select_clues_drops_clue_already_in_question():
    """差集过滤真生效：专名已在问句里 ⇒ 该线索丢弃（不只是 freq 词被滤）。

    旧实现 `select_clues` 里 `q_tokens = set()` 是死代码 —— 差集恒不触发，
    date/proper 类与问句重叠的线索照样进扩展查询（等于拿原问题再打一遍）。
    """
    q = "What did Maya Reyes bring to the gathering?"
    clues = extract_clues(q, ["Maya Reyes brought a famous quiche recipe."])
    sel = select_clues(clues, 10, question=q)
    assert not any(c.norm == "maya reyes" for c in sel), \
        "问句里已有的专名不得再当扩展线索"
    # 不给 question（旧签名）时行为保留：不滤
    assert any(c.norm == "maya reyes" for c in select_clues(clues, 10))
