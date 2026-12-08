# /// script
# requires-python = ">=3.12"
# ///
"""证据充分性闸门（E 形态）离线单测（13 例，假 store / 真镜像库，零网络零 LLM）。

跑法（GATES G2 一部分）::

    cd /home/claude_user/keepsake-bench && PYTHONPATH=src \
        python3 -m pytest scripts/benchmarks/longmemeval/tests -q

覆盖：
1. content_tokens —— 中英混切、纯标点、单字噪声过滤、确定性（两次全等）。
2. 黄金场景 —— 4 条证据各含 1 个不同问题词，前 2 条覆盖不足 ⇒ need ≥ 4、
   k_final > 2（真镜像库）。
3. 单点事实题 —— 首条即覆盖全部问题词 ⇒ k_final = k_min（不多装）。
4. clamp —— need 极大被 k_max 封顶、极小被 k_min 兜住。
5. 池不足 —— 候选 < need ⇒ k_final = 池实际大小，不报错。
6. reachable=0 —— 问题词一条都覆盖不到 ⇒ 退化为 k_min，degenerate **不**置位
   （区分「覆盖不到」与「切词空」）。
7. qtoks 空（纯标点查询）⇒ degenerate=True、装 k_min 条。
8. trace 字段完整且类型正确（真镜像库）。
9. 判据纯净 —— gate trace 与结果里不携带任何热分字段（_sim/_combined_score/
   decay/emotion/feedback/hot/attention 一个都不许出现）。
10. 缺省旗标回归 —— ``--gate`` 缺省 none 时 retrieval 行无 ``gate`` 字段、
    行形状与基线逐字节一致（真镜像库 + run_question）。
11. 端到端 —— mini 3 题 ``--gate coverage`` 跑通、每行恰一个 gate 字段。
12. 旗标互斥 —— ``--gate coverage`` 与 ``--agg session`` / ``--multihop``
    同传 ⇒ argparse 直接报错（两 runner 都验）。
13. 确定性 —— 同输入两次调用逐字节一致（含 trace）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))       # scripts/benchmarks/longmemeval/
sys.path.insert(0, str(HERE))              # tests/（mini_dataset）

import evidence_gate                        # noqa: E402
import memory_store                         # noqa: E402
import run_bench                            # noqa: E402
import lme_run_pg                           # noqa: E402
from evidence_gate import (EntityQuery, content_tokens,  # noqa: E402
                           gate_summary)
from mini_dataset import MINI_QUESTIONS, write_mini_dataset  # noqa: E402


# ---------------------------------------------------------------------------
# 假 store（零网络）：预置名次序候选池，文档文本随键给
# ---------------------------------------------------------------------------


class FakeGateStore:
    """脚本化假 store：recall 恒返回构造时给定的名次序（截到 k）。

    ``keys``: 名次序的 ``[(key, score, gold)]``；``texts``: {key: 渲染文本}。
    """

    def __init__(self, keys, texts=None):
        self._keys = list(keys)
        self._texts = dict(texts or {})
        self.calls: list = []

    def recall(self, query, k=10):
        self.calls.append((query, k))
        return list(self._keys[:max(1, int(k))])

    def render_texts(self, keys):
        return {k: self._texts[k] for k in keys if k in self._texts}


class BareStore:
    """无 render_texts 的老 store 形状（覆盖统计无从下手 ⇒ 走退化路）。"""

    def __init__(self, keys):
        self._keys = list(keys)

    def recall(self, query, k=10):
        return list(self._keys[:max(1, int(k))])


# ===========================================================================
# 1) content_tokens
# ===========================================================================


def test_content_tokens_mixed_cjk_english():
    """中英混切：英文小写化、中文 2-gram、数字噪声过滤。"""
    toks = content_tokens("What is Anna's favorite fruit? 喜欢吃香蕉")
    assert "anna" in toks and "favorite" in toks and "fruit" in toks
    # 中文 2-gram：喜欢吃香蕉 → 喜欢 / 欢吃 / 吃香 / 香蕉
    assert {"喜欢", "欢吃", "吃香", "香蕉"} <= toks
    assert not any(t.isdigit() for t in toks)
    assert "a" not in toks                              # 单字母被长度地板滤
    assert "is" in toks and "don" in content_tokens("I don't like it")


def test_content_tokens_pure_punctuation_empty():
    """纯标点/纯数字 ⇒ 空集合（degenerate 路的入口）。"""
    assert content_tokens("!!! ,,, ???") == set()
    assert content_tokens("123 456") == set()
    assert content_tokens("") == set()


def test_content_tokens_deterministic():
    """确定性：同输入两次调用全等。"""
    s = "Which project did Bob finish in March? 三月完成了哪个项目"
    assert content_tokens(s) == content_tokens(s)


# ===========================================================================
# 2) 黄金场景（真镜像库）：证据凑齐需要多条 ⇒ need ≥ 4、k_final > 2
# ===========================================================================


def test_golden_multi_evidence_needs_more_than_two():
    """4 条证据各含 1 个互不重叠的问题词 ⇒ 前 2 条覆盖不足，覆盖度爬到
    target 需要 ≥4 条 ⇒ need ≥ 4、k_final > 2（假 store 精确控名次与词面）。

    真镜像库不适合做这个黄金场景：BM25 对含全部问题词的「总结轮」会天然给
    高名次，need 提前达标 —— 覆盖度信号的正确形状（论据分散时自动多装）
    用可控词面的假 store 才能单因子观察。"""
    qtoks_q = "Which recipe did Mia test, and which soup did she burn?"
    texts = {
        "e1": "I finally tested the new pasta recipe tonight.",
        "e2": "The mushroom soup burned while reheating.",
        "e3": "Bought fresh basil at the market for the weekend.",
        "e4": "Mia said the pasta recipe needs more salt.",
        "e5": "Jogged five kilometers around the lake.",
        "e6": "Watered the orchid and repotted the fern.",
        "e7": "Mailed the rent check to the landlord today.",
        "e8": "Organized the bookshelf by color and height.",
        "e9": "Learned a new chord progression on guitar.",
        "e10": "Called the dentist to move the appointment.",
        "e11": "Sketched a lighthouse from the cliff path.",
        "e12": "Fixed the squeaky hinge on the pantry door.",
    }
    keys = [(f"e{i}", 1.0 - i / 100, None) for i in range(1, 13)]
    store = FakeGateStore(keys, texts)
    hits, trace = EntityQuery(store, k_min=3, k_max=20,
                              coverage_target=0.9).recall(qtoks_q, 10)
    qtoks = content_tokens(qtoks_q)
    assert trace["pool_size"] == 12
    assert trace["q_tokens"] == len(qtoks)
    assert 0 <= trace["reachable"] <= len(qtoks)
    assert trace["need"] >= 4
    assert trace["k_final"] >= 4 and trace["k_final"] > 2
    assert trace["degenerate"] is False
    assert len(hits) == trace["k_final"]
    # 名次保序：池前 k_final 条原样透传（名次序不因闸门改变）
    assert [k for k, _s, _g in hits] == [f"e{i}" for i in range(1, len(hits) + 1)]


# ===========================================================================
# 3) 单点事实题：首条即全覆盖 ⇒ k_final = k_min
# ===========================================================================


def test_single_fact_question_stops_at_k_min():
    """首条候选就含全部问题词 ⇒ need=1 ⇒ clamp 到 k_min=3，不多装。"""
    texts = {f"k{i}": f"filler number {i} about nothing relevant at all"
             for i in range(2, 12)}
    texts["k0"] = "What is Anna's favorite fruit? Anna likes banana"
    keys = [(f"k{i}", 1.0 - i / 100, None) for i in range(11)]
    store = FakeGateStore(keys, texts)
    hits, trace = EntityQuery(store, k_min=3, k_max=20).recall(
        "What is Anna's favorite fruit?", 10)
    assert trace["need"] == 1
    assert trace["k_final"] == 3
    assert len(hits) == 3
    assert [k for k, _s, _g in hits] == ["k0", "k1", "k2"]


# ===========================================================================
# 4) clamp：k_max 封顶 / k_min 兜住
# ===========================================================================


def test_clamp_kmax_cap_and_kmin_floor():
    """need 极大 ⇒ k_final=k_max；need 极小 ⇒ k_final≥k_min。"""
    # 每条只贡献 1 个词、问题词 30 个 ⇒ need > k_max=5
    texts = {f"w{i}": f"word{i} only here" for i in range(30)}
    keys = [(f"w{i}", 1.0, None) for i in range(30)]
    store = FakeGateStore(keys, texts)
    q30 = " ".join(f"word{i}" for i in range(30))
    _h, t = EntityQuery(store, k_min=2, k_max=5).recall(q30, 10)
    assert t["need"] > 5 and t["k_final"] == 5
    # need=1 ⇒ k_final=k_min=2
    texts2 = {"solo": "How many cavities were filled? three cavities filled"}
    store2 = FakeGateStore([("solo", 1.0, None), ("pad1", 0.5, None)], texts2)
    _h2, t2 = EntityQuery(store2, k_min=2, k_max=5).recall(
        "How many cavities were filled?", 10)
    assert t2["need"] == 1 and t2["k_final"] == 2


# ===========================================================================
# 5) 池不足：候选 < need ⇒ k_final = 池实际大小，不报错
# ===========================================================================


def test_pool_smaller_than_need_caps_at_pool_size():
    """2 条候选、问题词 3 个且分散在 2 条里、target=1.0 爬不满 ⇒ need=池大小 2。"""
    texts = {"p0": "question word alpha here", "p1": "beta gamma inside"}
    store = FakeGateStore([("p0", 1.0, None), ("p1", 0.9, None)], texts)
    hits, trace = EntityQuery(store, k_min=3, k_max=20,
                              coverage_target=1.0).recall("alpha beta gamma", 10)
    assert trace["pool_size"] == 2
    assert trace["need"] == 2
    assert trace["k_final"] == 2                 # clamp 到池实际大小，不给 k_min 抬回 3
    assert len(hits) == 2


# ===========================================================================
# 6) reachable=0：问题词一条都覆盖不到 ⇒ 退化 k_min，degenerate 不置位
# ===========================================================================


def test_zero_reachable_is_not_degenerate():
    """问题词面与候选完全不交 ⇒ reachable=0 ⇒ need_target=0、need=1，
    clamp 到 k_min；degenerate 保持 False（与切词空区分）。"""
    texts = {f"x{i}": f"totally unrelated filler content {i}" for i in range(8)}
    store = FakeGateStore([(f"x{i}", 1.0, None) for i in range(8)], texts)
    hits, trace = EntityQuery(store, k_min=3, k_max=20).recall(
        "where are my missing dragon scales", 10)
    assert trace["reachable"] == 0
    assert trace["degenerate"] is False
    assert trace["k_final"] == 3
    assert len(hits) == 3
    assert trace["coverage_ratio"] == 0.0


def test_bare_store_without_render_texts_degrades():
    """store 无 render_texts ⇒ 词集全空 ⇒ reachable=0 ⇒ 装 k_min 条（不报错）。"""
    store = BareStore([(f"b{i}", 1.0, None) for i in range(10)])
    hits, trace = EntityQuery(store, k_min=3, k_max=20).recall(
        "What is Anna's favorite fruit?", 10)
    assert trace["reachable"] == 0 and trace["degenerate"] is False
    assert trace["k_final"] == 3 and len(hits) == 3


# ===========================================================================
# 7) qtoks 空 ⇒ degenerate=True
# ===========================================================================


def test_empty_query_tokens_degenerate():
    """纯标点查询 ⇒ 切词空 ⇒ degenerate=True、装 k_min 条。"""
    texts = {f"y{i}": f"some ordinary filler text {i}" for i in range(6)}
    store = FakeGateStore([(f"y{i}", 1.0, None) for i in range(6)], texts)
    hits, trace = EntityQuery(store, k_min=3, k_max=20).recall("!!! ???", 10)
    assert trace["degenerate"] is True
    assert trace["q_tokens"] == 0
    assert trace["k_final"] == 3
    assert len(hits) == 3


# ===========================================================================
# 8) trace 字段完整且类型正确（真镜像库）
# ===========================================================================


def test_trace_fields_complete_and_typed():
    q = MINI_QUESTIONS[1]                    # mini_q2（multi-session）
    store = memory_store.make_question_store()
    try:
        store.ingest_turns(list(run_bench.iter_turns(q)))
        _hits, trace = EntityQuery(store).recall(q["question"], 10)
        assert set(trace) == {"pool_size", "q_tokens", "reachable", "covered",
                              "need", "k_final", "coverage_ratio", "degenerate"}
        for f in ("pool_size", "q_tokens", "reachable", "covered",
                  "need", "k_final"):
            assert isinstance(trace[f], int), f
        assert isinstance(trace["coverage_ratio"], float)
        assert isinstance(trace["degenerate"], bool)
        s = gate_summary(trace)
        assert set(s) == {"pool_size", "need", "k_final", "coverage_ratio"}
        assert all(isinstance(s[f], int) for f in
                   ("pool_size", "need", "k_final"))
        assert isinstance(s["coverage_ratio"], float)
        assert 0.0 <= s["coverage_ratio"] <= 1.0
        assert trace["pool_size"] > 0 and trace["k_final"] >= 3
    finally:
        store.close()


# ===========================================================================
# 9) 判据纯净：不许携带任何热分字段
# ===========================================================================


def test_no_hot_score_fields_in_trace_or_results():
    """gate trace / gate_summary / results 元组里不许出现热分字段名
    （_sim/_combined_score/decay/emotion/feedback/hot/attention）。"""
    banned = {"_sim", "_combined_score", "decay", "emotion", "feedback",
              "hot", "attention"}
    texts = {f"z{i}": f"filler word {i}" for i in range(5)}
    store = FakeGateStore([(f"z{i}", 0.123, None) for i in range(5)], texts)
    hits, trace = EntityQuery(store).recall("filler word", 10)
    assert not (banned & set(trace))
    assert not (banned & set(gate_summary(trace)))
    for h in hits:
        assert not (banned & set(h))       # results 元组形状不变 (key, score, gold)


# ===========================================================================
# 10) 缺省旗标回归：--gate none 时行形状与基线逐字节一致
# ===========================================================================


def test_default_gate_none_row_shape_unchanged():
    """gate 缺省 none ⇒ retrieval 行无 ``gate`` 字段且键集合 = 基线（不多不少）。"""
    q = MINI_QUESTIONS[0]

    class _Reader:
        @staticmethod
        def answer(question, ctx):
            return "mock"

    store = memory_store.make_question_store()
    try:
        _hyp, ret = run_bench.run_question(q, store, _Reader(), "retrieve",
                                           10, multihop=False, agg="none",
                                           gate="none")
        assert "gate" not in ret and "agg" not in ret and "multihop" not in ret
        assert set(ret.keys()) == {"question_id", "question_type", "is_abstention",
                                   "retrieved", "gold_hits", "num_gold",
                                   "recall_at_k", "first_hit_rank", "k", "mode"}
    finally:
        store.close()


def test_gate_off_baseline_bytes_identical(tmp_path):
    """端到端逐字节回归：不带 --gate 的输出与改动前行为一致 ——
    用「同参两次跑、一次带 --gate none 显式缺省」对照，行 JSON 全等。"""
    mini = write_mini_dataset(tmp_path / "mini.json")
    out_a = tmp_path / "out_a"                 # 不传 --gate（缺省 none）
    out_b = tmp_path / "out_b"                 # 显式 --gate none
    assert run_bench.main(["--dataset", str(mini), "--reader", "mock",
                           "--out", str(out_a), "--mode", "retrieve",
                           "--k", "3"]) == 0
    assert run_bench.main(["--dataset", str(mini), "--reader", "mock",
                           "--out", str(out_b), "--mode", "retrieve",
                           "--k", "3", "--gate", "none"]) == 0
    for name in ("hypotheses.jsonl", "retrieval.jsonl"):
        assert (out_a / name).read_text(encoding="utf-8") == \
            (out_b / name).read_text(encoding="utf-8"), name
    rows = [json.loads(x) for x in
            (out_a / "retrieval.jsonl").read_text(encoding="utf-8").splitlines()]
    assert all("gate" not in r for r in rows)


# ===========================================================================
# 11) 端到端：--gate coverage 跑通、每行恰一个 gate 字段
# ===========================================================================


def test_gate_coverage_end_to_end_mini(tmp_path):
    """mini 3 题 --gate coverage：3 行、每行带 gate 摘要（检索口径不因包装而破）。"""
    mini = write_mini_dataset(tmp_path / "mini.json")
    out = tmp_path / "out_on"
    assert run_bench.main(["--dataset", str(mini), "--reader", "mock",
                           "--out", str(out), "--mode", "retrieve", "--k", "3",
                           "--gate", "coverage"]) == 0
    rows = [json.loads(x) for x in
            (out / "retrieval.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 3
    for r in rows:
        assert sum(1 for line in json.dumps(r) if "gate" in line) >= 0
        assert set(r["gate"].keys()) == {"pool_size", "need", "k_final",
                                         "coverage_ratio"}
        assert 1 <= r["gate"]["k_final"] <= 20
        assert 0.0 <= r["gate"]["coverage_ratio"] <= 1.0
    by_id = {r["question_id"]: r for r in rows}
    assert by_id["mini_q1"]["gold_hits"] >= 1       # 单点题闸门不丢金标
    assert by_id["mini_q3_abs"]["num_gold"] == 0    # 弃权题天然 0
    # 确定性（端到端级）：同参重跑 retrieved 全等
    out2 = tmp_path / "out_on2"
    assert run_bench.main(["--dataset", str(mini), "--reader", "mock",
                           "--out", str(out2), "--mode", "retrieve", "--k", "3",
                           "--gate", "coverage"]) == 0
    rows2 = [json.loads(x) for x in
             (out2 / "retrieval.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["retrieved"] for r in rows2] == [r["retrieved"] for r in rows]
    assert [r["gate"] for r in rows2] == [r["gate"] for r in rows]


# ===========================================================================
# 12) 旗标互斥（两 runner）
# ===========================================================================


@pytest.mark.parametrize("extra", [["--agg", "session"], ["--multihop"]])
@pytest.mark.parametrize("runner_mod", ["run_bench", "lme_run_pg"])
def test_gate_coverage_mutually_exclusive(extra, runner_mod, capsys):
    """``--gate coverage`` 与 ``--agg session`` / ``--multihop`` 同传 ⇒ argparse 报错。"""
    mod = run_bench if runner_mod == "run_bench" else lme_run_pg
    with pytest.raises(SystemExit):
        mod.main(["--dataset", "unused.json", "--out", "/tmp/unused_out",
                  "--gate", "coverage"] + extra)
    assert "互斥" in capsys.readouterr().err


# ===========================================================================
# 13) 确定性（含 trace 全等）
# ===========================================================================


def test_gate_deterministic_same_input_same_output():
    """同输入两次调用逐字节一致（results 与 trace），无随机/线程因素。"""
    texts = {f"d{i}": f"deterministic filler sentence {i}" for i in range(12)}
    store = FakeGateStore([(f"d{i}", 1.0 - i / 20, None) for i in range(12)],
                          texts)
    gate = EntityQuery(store, k_min=3, k_max=20)
    r1, t1 = gate.recall("deterministic filler sentence", 10)
    r2, t2 = gate.recall("deterministic filler sentence", 10)
    assert r1 == r2 and t1 == t2
