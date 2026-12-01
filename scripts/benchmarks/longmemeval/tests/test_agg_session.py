# /// script
# requires-python = ">=3.12"
# ///
"""会话聚合（D 形态）离线单测（≥6 例，假 store / 真 sqlite 镜像，零网络）。

跑法（GATES G2 一部分）::

    cd /home/claude_user/keepsake-bench && PYTHONPATH=src \
        python3 -m pytest scripts/benchmarks/longmemeval/tests -q

覆盖：
1. 黄金场景 —— 答案 4 轮分属 2 会话、逐轮平铺 top-10 只装进 3 轮，
   聚合后 4 轮全进（真镜像库）。
2. 会话排序键 —— (组内最好名次, session_id 字典序)（合成 groups 直测）。
3. 整会话保序与末组截断 —— 会话内按轮次序、装不下整组按名次序装满 +
   ``evicted_partial`` 记账（假 store）。
4. 无 session 元数据退化 —— store 无 ``session_of`` ⇒ 每键一组，
   结果与平铺 top-k 同序（假 store）。
5. 会话内原始轮次序 —— 池名次乱但 turn_no 恢复时序（假 store）。
6. 确定性 —— 同输入两次调用逐字节一致（假 store）。
7. 缺省旗标回归 —— ``--agg`` 缺省 none 时 retrieval 行无 ``agg`` 字段、
   ``--agg session`` 时字段在场（真镜像库 + mini_dataset）。
8. 旗标互斥 —— ``--multihop`` 与 ``--agg session`` 同传报错。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))       # scripts/benchmarks/longmemeval/
sys.path.insert(0, str(HERE))              # tests/（mini_dataset）

import agg                                     # noqa: E402
import memory_store                            # noqa: E402
import run_bench                               # noqa: E402
from agg import SessionAggregator, agg_summary, order_sessions  # noqa: E402
from mini_dataset import MINI_QUESTIONS        # noqa: E402


def _multi_session_question():
    """黄金场景题：答案 4 轮分属 4 个会话，平铺 top-10 只装进 3 轮。

    语料结构按镜像检索面的真实形状反推（``FINAL_LIMIT=5`` 候选帽 + pad 按
    created 降序补窗）：

    * 金标 g1/g2/g3 各自独占一个 5 月单轮会话，正文含查询词面（dentist）⇒
      FTS 候选（ranked，池名次 1-3）；g4 与非金标候选 X 同住 6/1 会话 ——
      g4 正文**不含**任何查询词面（"Dr. Smith filled three cavities"）⇒
      只能以 pad 身份进池，而 X 含词面 ⇒ 候选（rank 4）且把 s9 的会话最好
      名次拉到 4（早于 filler 会话，整会话装入时 g4 搭车进窗）。
    * 两个更新日期的 filler 会话（6/15 × 6 轮、6/8 × 1 轮）把 pad 序占满
      rank 5-11 ⇒ g4 落 pool rank 12，平铺 top-10 装不下它。
    * 聚合：3 个金标单轮会话（3 槽）→ s9 整会话装入（X+g4，2 槽）→
      6/15 filler 会话 partial 截断收尾 ⇒ 4 个金标全进、evicted_partial=1。
    * filler 正文一律避开查询词面（含 "the/how/did/many/times/visit/
      dentist"），防止 FTS OR 语义造出计划外候选。
    """
    return {
        "question_id": "agg_golden_q",
        "question": "How many times did I visit the dentist?",
        "answer": "three times",
        "question_type": "multi-session",
        "question_date": "2023/07/01 (Sat) 10:00",
        "haystack_session_ids": ["sA", "sB", "sC", "s9", "s3", "s4"],
        "haystack_dates": ["2023/05/01 (Mon) 09:00", "2023/05/02 (Tue) 09:00",
                           "2023/05/03 (Wed) 09:00", "2023/06/01 (Thu) 09:00",
                           "2023/06/15 (Thu) 09:00", "2023/06/08 (Thu) 09:00"],
        "haystack_sessions": [
            # 3 个金标单轮会话（候选，池名次 1-3）
            [{"role": "user", "content": "Went for my dentist cleaning and "
              "the dentist visit went smoothly.", "has_answer": True}],
            [{"role": "user", "content": "Another dentist checkup; the dentist "
              "visit was quick and painless.", "has_answer": True}],
            [{"role": "user", "content": "Third dentist appointment of the "
              "spring, the dentist visit again.", "has_answer": True}],
            # s9：非金标候选 X（t1）+ 不含词面的金标 g4（t2）
            [{"role": "user", "content": "The dentist reminder card arrived "
              "by mail.", "has_answer": False},
             {"role": "user", "content": "Dr. Smith filled three cavities in "
              "total this year.", "has_answer": True}],
            # 6/15 filler 会话 × 6 轮（pad，rank 5-10）
            [{"role": "user", "content": c, "has_answer": False} for c in [
                "Gym session was exhausting.", "Cooked pasta for dinner.",
                "Finished reading mystery novel.", "Planted basil seeds.",
                "Fixed leaking kitchen faucet.", "Jogged around park lake."]],
            # 6/8 filler 单轮（pad，rank 11）
            [{"role": "user", "content": "Traffic was heavy on Friday.",
              "has_answer": False}],
        ],
        "answer_session_ids": ["sA", "sB", "sC", "s9"],
    }


# ---------------------------------------------------------------------------
# 假 store（零网络）：预置候选池名次 + 键→(session, turn_no) 映射
# ---------------------------------------------------------------------------


class FakeSessionStore:
    """脚本化假 store：``recall`` 恒返回构造时给定的名次序（截到 k）。

    ``keys``: 名次序的 ``[(key, score, gold)]``（index 0 = 名次 1）。
    ``sess``/``turns``: 可选键→会话/轮次映射；``with_methods=False`` 走
    ``_BareSessionStore`` 子类（方法在类上缺席，不污染共享基类）。
    """

    def __init__(self, keys, sess=None, turns=None):
        self._keys = list(keys)
        self._sess = dict(sess or {})
        self._turns = dict(turns or {})
        self.calls: list = []

    def recall(self, query, k=10):
        self.calls.append((query, k))
        return list(self._keys[:max(1, int(k))])

    def session_of(self, keys):
        return {k: self._sess[k] for k in keys if k in self._sess}

    def turn_no_of(self, keys):
        return {k: self._turns[k] for k in keys if k in self._turns}


class _BareSessionStore:
    """老 store 形状：只有 recall，session_of/turn_no_of 方法不存在（hasattr=False）。"""

    def __init__(self, keys):
        self._keys = list(keys)

    def recall(self, query, k=10):
        return list(self._keys[:max(1, int(k))])


def _key(sid, tno):
    return f"{sid}#t{tno}"


# ===========================================================================
# 1) 黄金场景（真镜像库）：平铺 top-10 装进 3 轮 → 聚合后 4 轮全进
# ===========================================================================


def test_golden_two_sessions_real_store():
    """黄金场景（真镜像库）：平铺 top-10 只装进 3 个金标轮 → 聚合后 4 个全进。"""
    q = _multi_session_question()
    store = memory_store.make_question_store()
    try:
        store.ingest_turns(list(run_bench.iter_turns(q)))
        assert len(store._gold_keys) == 4
        flat = store.recall(q["question"], 10)
        flat_gold = [k for k, _s, g in flat if g is True]
        agg_hits, trace = SessionAggregator(store, k1_pool_mul=3,
                                            k_final=10).recall(q["question"], 10)
        agg_gold = [k for k, _s, g in agg_hits if g is True]
        # 前提成立：平铺 top-10 只装进 3 个金标（g4 是 pad，rank 12 出窗）
        assert len(flat_gold) == 3
        # 聚合修正：4 个金标全进
        assert len(agg_gold) == 4
        assert set(agg_gold) == set(store._gold_keys.values())
        assert len(agg_hits) <= 10
        # 逐会话整装的痕迹：6 组、保 5 组、末组（filler 会话）截 1 轮
        s = agg_summary(trace)
        assert s == {"pool_size": 12, "n_sessions": 6, "sessions_kept": 5,
                     "evicted_partial": 1}
    finally:
        store.close()


# ===========================================================================
# 2) 会话排序键
# ===========================================================================


def test_session_order_key_best_rank_then_sid():
    """会话排序 = (组内最好名次, session_id 字典序)。"""
    groups = {
        "s10": [(5, "a", 1.0, False, 1)],
        "s2": [(9, "b", 1.0, False, 1)],
        "s1": [(9, "c", 1.0, False, 1)],   # 与 s2 并列最好名次 → sid 字典序 s1 < s2
        "\x00pseudo:x": [(2, "x", 1.0, None, None)],  # 伪会话按最好名次正常参排
    }
    assert order_sessions(groups) == ["\x00pseudo:x", "s10", "s1", "s2"]


# ===========================================================================
# 3) 整会话保序 + 末组截断（假 store）
# ===========================================================================


def test_whole_session_fill_and_partial_truncation():
    """k=4：sA 整组 2 轮装入（组内按名次序）；sB 3 轮装不下 ⇒ 按名次序装 2 轮，
    ``evicted_partial=1``、后续会话不进窗。"""
    keys = [(k, 1.0, None) for k in
            [_key("sA", 1), _key("sA", 2),                 # rank 1,2
             _key("sB", 1), _key("sB", 2), _key("sB", 3),  # rank 3,4,5
             _key("sC", 1)]]                               # rank 6
    sess = {k: k.split("#")[0] for k, _s, _g in keys}
    store = FakeSessionStore(keys, sess=sess)
    hits, trace = SessionAggregator(store, k1_pool_mul=2,
                                    k_final=4).recall("q", 4)
    assert [k for k, _s, _g in hits] == [
        _key("sA", 1), _key("sA", 2), _key("sB", 1), _key("sB", 2)]
    s = agg_summary(trace)
    assert s["sessions_kept"] == 2 and s["evicted_partial"] == 1
    assert s["n_sessions"] == 3 and s["pool_size"] == 6


# ===========================================================================
# 4) 无 session 元数据退化
# ===========================================================================


def test_no_session_metadata_degrades_to_flat():
    """store 无 session_of/turn_no_of ⇒ 每键一组、不聚合，结果 = 平铺 top-k 同序。"""
    keys = [(f"k{i}", 1.0, None) for i in range(15)]
    store = _BareSessionStore(keys)
    assert not hasattr(store, "session_of")
    hits, trace = SessionAggregator(store, k1_pool_mul=3,
                                    k_final=10).recall("q", 10)
    assert [k for k, _s, _g in hits] == [f"k{i}" for i in range(10)]
    s = agg_summary(trace)
    assert s["n_sessions"] == 15 and s["sessions_kept"] == 10
    assert s["evicted_partial"] == 0    # 每组 1 轮，永远装得下


def test_partial_session_map_falls_back_to_pseudo():
    """个别键查不到会话 ⇒ 该键单独成组，其余键正常聚合（不报错不丢键）。"""
    keys = [(k, 1.0, None) for k in
            [_key("sA", 1), _key("sA", 2), "lonely", _key("sA", 3)]]
    sess = {_key("sA", 1): "sA", _key("sA", 2): "sA", _key("sA", 3): "sA"}
    store = FakeSessionStore(keys, sess=sess)
    hits, trace = SessionAggregator(store, k1_pool_mul=1,
                                    k_final=4).recall("q", 4)
    got = [k for k, _s, _g in hits]
    assert sorted(got) == sorted([k for k, _s, _g in keys])   # 无键丢失
    assert got[0] == _key("sA", 1)      # sA（最好名次 1）排最前
    assert agg_summary(trace)["n_sessions"] == 2


# ===========================================================================
# 5) 会话内原始轮次序
# ===========================================================================


def test_within_session_turn_order_restored():
    """池名次把 sA t2 排在 t1 前（分属不同查询视角的假象），聚合按 turn_no 恢复时序。"""
    keys = [(k, 1.0, None) for k in
            [_key("sA", 2), _key("sA", 1),                 # rank 1,2（倒序）
             _key("sB", 1), _key("sB", 2)]]
    sess = {k: k.split("#")[0] for k, _s, _g in keys}
    turns = {_key("sA", 2): 2, _key("sA", 1): 1,
             _key("sB", 1): 1, _key("sB", 2): 2}
    store = FakeSessionStore(keys, sess=sess, turns=turns)
    hits, _t = SessionAggregator(store, k1_pool_mul=1,
                                 k_final=4).recall("q", 4)
    assert [k for k, _s, _g in hits] == [
        _key("sA", 1), _key("sA", 2), _key("sB", 1), _key("sB", 2)]


# ===========================================================================
# 6) 确定性
# ===========================================================================


def test_deterministic_same_input_same_output():
    """同输入两次调用逐字节一致（含 trace），无随机/线程因素。"""
    keys = [(k, 1.0, i % 3 == 0) for i, k in enumerate(
        [_key("sB", 1), _key("sA", 1), _key("sA", 2), _key("sB", 2),
         "x1", "x2", "x3", "x4", "x5", "x6", "x7", "x8"])]
    sess = {k: k.split("#")[0] if "#" in k else f"p{i}"
            for i, (k, _s, _g) in enumerate(keys)}
    store = FakeSessionStore(keys, sess=sess)
    agg = SessionAggregator(store, k1_pool_mul=3, k_final=10)
    r1, t1 = agg.recall("same query", 10)
    r2, t2 = agg.recall("same query", 10)
    assert r1 == r2 and t1 == t2


# ===========================================================================
# 7) 缺省旗标回归（真镜像库 + run_question）
# ===========================================================================


def test_default_flag_none_keeps_row_shape():
    """agg 缺省 none ⇒ retrieval 行无 ``agg`` 字段；session ⇒ 字段在场。"""
    q = next(x for x in MINI_QUESTIONS if x["question_id"] == "mini_q2")

    class _Reader:
        @staticmethod
        def answer(question, ctx):
            return "mock"

    store = memory_store.make_question_store()
    try:
        _hyp, ret_none = run_bench.run_question(q, store, _Reader(), "retrieve",
                                                10, multihop=False, agg="none")
        assert "agg" not in ret_none and "multihop" not in ret_none
    finally:
        store.close()

    store = memory_store.make_question_store()
    try:
        _hyp, ret_agg = run_bench.run_question(q, store, _Reader(), "retrieve",
                                               10, multihop=False, agg="session")
        s = ret_agg["agg"]
        assert set(s) == {"pool_size", "n_sessions", "sessions_kept",
                          "evicted_partial"}
        assert all(isinstance(v, int) for v in s.values())
        assert s["pool_size"] > 0 and s["sessions_kept"] > 0
    finally:
        store.close()


# ===========================================================================
# 8) 旗标互斥
# ===========================================================================


def test_multihop_and_agg_session_rejected(capsys):
    """``--multihop`` 与 ``--agg session`` 同传 ⇒ argparse 直接报错（口径未验证）。"""
    with pytest.raises(SystemExit):
        run_bench.main(["--dataset", "unused.json", "--out", "/tmp/unused_out",
                        "--multihop", "--agg", "session", "--limit", "1"])
    err = capsys.readouterr().err
    assert "互斥" in err
