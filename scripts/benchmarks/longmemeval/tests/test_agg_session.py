# /// script
# requires-python = ">=3.12"
# ///
"""会话聚合（D 形态）离线单测（v2 限槽轮转，假 store / 真 sqlite 镜像，零网络）。

跑法（GATES G2 一部分）::

    cd /home/claude_user/keepsake && PYTHONPATH=src \
        python3 -m pytest scripts/benchmarks/longmemeval/tests -q

覆盖：
1. 黄金场景 —— 答案 4 轮分属 2 会话、逐轮平铺 top-10 只装进 3 轮，
   聚合后 4 轮全进（真镜像库；v2 trace 口径见 docstring）。
2. 会话排序键 —— (组内最好名次, session_id 字典序)（合成 groups 直测）。
3. 首屏限槽与续取记账 —— cap 记账语义（假 store）。
4. 无 session 元数据退化 —— store 无 ``session_of`` ⇒ 每键一组，
   结果与平铺 top-k 同序（假 store）。
5. 部分键缺会话元数据 ⇒ pseudo-session 兜底（假 store）。
6. 会话内原始轮次序 —— 池名次乱但 turn_no 恢复时序（假 store）。
7. 确定性 —— 同输入两次调用逐字节一致（假 store）。
8. 缺省旗标回归 —— ``--agg`` 缺省 none 时 retrieval 行无 ``agg`` 字段、
   ``--agg session`` 时字段在场且带 v2 新字段（真镜像库 + mini_dataset）。
9. 旗标互斥 —— ``--multihop`` 与 ``--agg session`` 同传报错。
10. v2 新增：三会话均衡（任一会话 ≤ cap）、单会话逐字等价 v1、cap 显式
    覆盖、第二轮补位、trace 数值口径、kf 大于池的取尽退出。

v1→v2 测试口径变化（为何改，逐条依据）：
* v1「依序整会话填充」在 2025-12-01 全量 500 题实测**负增益崩盘**：总分 51.9
  （B 臂平铺 77.5）、multi-session 60.8→9.2、sessions_kept=1 的题占 133 道
  multi-session 里的 ~70% —— 头部会话 10+ 条把 k=10 槽位整组占满，第二个
  会话的证据整体被挤出，而 multi-session 恰恰要求跨 2~5 会话（gold 分布：
  金标证据 avg 2.32 会话/题、max 5；每会话金标 max 3 条，见
  gold_session_stats.py）。**整会话垄断槽位不再是黄金场景，跨会话公平才是**
  ——凡断言「头部会话整组进窗」的用例改写为「任一会话入选 ≤ cap 且第二
  会话至少进 1 条」。
* ``n_sessions==1`` 时 v2 cap=kf 走 v1 逐字路径 ⇒ 单会话用例断言不变，
  另显式新增逐条一致断言（回归锚）。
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
      名次拉到 4（早于 filler 会话）。
    * 两个更新日期的 filler 会话（6/15 × 6 轮、6/8 × 1 轮）把 pad 序占满
      rank 5-11 ⇒ g4 落 pool rank 12，平铺 top-10 装不下它。
    * 聚合（v2 限槽轮转，n_groups=6 ⇒ cap=max(2, ceil(10/4))=3）：
      首屏 sA/sB/sC 各 1 条、s9 整组 2 条（X+g4）、6/15 filler 会话 3 条、
      6/8 单轮会话 1 条 = 9 条；第二轮 6/15 会话续取 1 条补满 kf=10 ⇒
      4 个金标全进、6 组全保、rounds_used=2。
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


def _count_sid(hits, sid):
    """hits 里属于某会话的条数（键形状 ``sid#tN``；伪键不归任何 sid）。"""
    return sum(1 for k, _s, _g in hits
               if k.split("#")[0] == sid and "#" in k)


# ===========================================================================
# 1) 黄金场景（真镜像库）：平铺 top-10 装进 3 轮 → 聚合后 4 轮全进
# ===========================================================================


def test_golden_two_sessions_real_store():
    """黄金场景（真镜像库）：平铺 top-10 只装进 3 个金标轮 → 聚合后 4 个全进。

    trace 断言按 v2 口径改写（v1 是 sessions_kept=5 / evicted_partial=1）。
    改写依据（2025-12-01 全量 500 题崩盘 + gold_session_stats.py）：
    * v1 整会话填充让 6/15 filler 会话整组 3 条入窗、6/8 单轮会话被末组截断
      挤出 —— filler 会话排在金标会话之后时整组挤占窗口，正是 multi-session
      60.8→9.2 崩盘的病灶（头部会话垄断槽位）。
    * v2 限槽轮转（cap=3）：尾部 6/8 单轮会话首屏也进 1 条（跨会话公平），
      6/15 会话第二轮续取 1 条补满 kf —— 6 组全保（sessions_kept=6），
      唯一被限槽截记的是 6/15 会话（6 条取 4，evicted_partial=2）。
    """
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
        # v2 trace：6 组全保（尾部单轮会话首屏进窗）；cap=3、两轮用满
        s = agg_summary(trace)
        assert s == {"pool_size": 12, "n_sessions": 6, "sessions_kept": 6,
                     "evicted_partial": 2, "cap": 3, "rounds_used": 2}
    finally:
        store.close()


# ===========================================================================
# 2) 会话排序键
# ===========================================================================


def test_session_order_key_best_rank_then_sid():
    """会话排序 = (组内最好名次, session_id 字典序)（v2 未动，回归锚）。"""
    groups = {
        "s10": [(5, "a", 1.0, False, 1)],
        "s2": [(9, "b", 1.0, False, 1)],
        "s1": [(9, "c", 1.0, False, 1)],   # 与 s2 并列最好名次 → sid 字典序 s1 < s2
        "\x00pseudo:x": [(2, "x", 1.0, None, None)],  # 伪会话按最好名次正常参排
    }
    assert order_sessions(groups) == ["\x00pseudo:x", "s10", "s1", "s2"]


# ===========================================================================
# 3) 首屏限槽与续取记账（假 store）
# ===========================================================================


def test_first_screen_cap_and_continuation_accounting():
    """k=4：sA 2 条 ≤ cap 首屏全进（取尽）；sB 3 条首屏只进 cap=2 条，
    ``evicted_partial=1``；kf 已满 ⇒ sC 不进窗（与 v1 结果同形：此场景 sA
    整组恰好等于 cap，v2 退化出 v1 同序 —— 单会话保序语义未变的回归锚）。"""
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
    assert s["cap"] == 2 and s["rounds_used"] == 1   # 首屏装满，无第二轮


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
    assert s["evicted_partial"] == 0    # 每组 1 条，首屏各取 1 条后 kf 即满
    assert s["cap"] == 3 and s["rounds_used"] == 1


def test_partial_session_map_falls_back_to_pseudo():
    """个别键查不到会话 ⇒ 该键单独成组，其余键正常聚合（不报错不丢键）。

    v2 口径：sA 3 条 cap=2 首屏只进 2 条，lonely 组首屏进 1 条，第二轮 sA
    续取末条 —— 断言只锚「无键丢失 + 头组居先 + 组数」这三条与填充策略无关
    的不变量（键集合与组数在 v1/v2 下同值），序列本身 v1→v2 有意改变
    （依据：整会话垄断是崩盘病灶，跨会话公平是 v2 语义）。
    """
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
    """agg 缺省 none ⇒ retrieval 行无 ``agg`` 字段；session ⇒ 字段在场（含 v2 新字段）。"""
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
                          "evicted_partial", "cap", "rounds_used"}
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


# ===========================================================================
# 9) v2 新增：三会话均衡 —— 任一会话入选条数 ≤ cap
# ===========================================================================


def test_three_sessions_balanced_no_monopoly():
    """3 会话 × 4 条、kf=8 ⇒ cap=3：任一会话首屏 ≤ 3 条，第三个会话进窗。

    改写依据：v1 此形状是 s1×4+s2×4 整会话垄断、s3 颗粒无收（崩盘轨迹里
    sessions_kept=1 占 ~70% 的合成缩影）；v2 跨会话公平是本用例断言的核心
    （cap 公式见 gold_session_stats.py：60.9% 的 multi-session 题金标散在
    2 会话、每会话金标 max 3 条，kf=10 时 cap∈[4,5] 即可全覆盖）。
    """
    sids = ["s1", "s2", "s3"]
    keys = [(k, 1.0, None) for k in
            [_key(s, i) for s in sids for i in (1, 2, 3, 4)]]
    sess = {k: k.split("#")[0] for k, _s, _g in keys}
    store = FakeSessionStore(keys, sess=sess)
    hits, trace = SessionAggregator(store, k1_pool_mul=3,
                                    k_final=8).recall("q", 8)
    got = [k for k, _s, _g in hits]
    assert len(got) == 8
    cap = agg_summary(trace)["cap"]
    assert cap == 3                                  # max(2, ceil(8/3))
    for sid in sids:                                 # 任一会话首屏 ≤ cap
        assert _count_sid(hits, sid) <= cap
    # 头部会话不再垄断：s3 首屏必进窗（v1 下它是 0）
    assert _count_sid(hits, sid="s3") == 2           # 8 = 3 + 3 + 2
    assert got[:3] == [_key("s1", 1), _key("s1", 2), _key("s1", 3)]
    assert got[3:6] == [_key("s2", 1), _key("s2", 2), _key("s2", 3)]
    assert got[6:] == [_key("s3", 1), _key("s3", 2)]


# ===========================================================================
# 10) v2 新增：n_sessions==1 ⇒ 逐字等价 v1
# ===========================================================================


def test_single_session_equals_v1_exactly():
    """单会话：v2 输出与 v1 算法逐条一致（同序同分同 gold），含截断与保序两形态。

    依据：任务红线「n_sessions==1 ⇒ cap=kf，逐字等价 v1 整会话填充——单会话
    题行为零回归这条必须有断言」。v1 语义 = 装得下按会话内序全装、装不下按
    **池名次序**截到 k（末组截断）——两形态都钉死。
    """
    # 形态 A：12 条 > k=10 ⇒ v1 按池名次截 top10
    keys = [(k, float(i), i % 2 == 0) for i, k in
            enumerate([_key("sA", i) for i in range(1, 13)], start=1)]
    sess = {k: "sA" for k, _s, _g in keys}
    agg = SessionAggregator(FakeSessionStore(keys, sess=sess),
                            k1_pool_mul=3, k_final=10)
    hits, trace = agg.recall("q", 10)
    assert [k for k, _s, _g in hits] == [_key("sA", i) for i in range(1, 11)]
    assert [(s, g) for _k, s, g in hits] == [(float(i), i % 2 == 0)
                                             for i in range(1, 11)]
    s = agg_summary(trace)
    assert s["cap"] == 10 and s["n_sessions"] == 1
    assert s["sessions_kept"] == 1 and s["evicted_partial"] == 2

    # 形态 B：池名次乱 + 无轮次元数据 ⇒ v1 截断按池名次序（非会话内序）
    keys_b = [(k, 1.0, None) for k in
              [_key("sA", 2), _key("sA", 1), _key("sA", 3)]]
    sess_b = {k: "sA" for k, _s, _g in keys_b}
    hits_b, _t = SessionAggregator(FakeSessionStore(keys_b, sess=sess_b),
                                   k1_pool_mul=1, k_final=2).recall("q", 2)
    assert [k for k, _s, _g in hits_b] == [_key("sA", 2), _key("sA", 1)]


# ===========================================================================
# 11) v2 新增：cap 显式覆盖生效
# ===========================================================================


def test_explicit_cap_override_takes_effect():
    """per_session_cap=1 显式覆盖动态公式（10/3 ⇒ cap=4）：首屏每会话只进 1 条。

    依据：任务交付 2 要求 cap 支持「>0=显式覆盖」；覆盖路径必须与动态公式
    可分辨（同场景动态 cap=4 会首屏进 4 条，覆盖为 1 后序列逐条不同）。
    """
    keys = [(k, 1.0, None) for k in
            [_key("sBig", i) for i in range(1, 11)] +
            [_key("sB", 1), _key("sC", 1)]]
    sess = {k: k.split("#")[0] for k, _s, _g in keys}
    store = FakeSessionStore(keys, sess=sess)
    hits, trace = SessionAggregator(store, k1_pool_mul=2, k_final=10,
                                    per_session_cap=1).recall("q", 10)
    got = [k for k, _s, _g in hits]
    assert agg_summary(trace)["cap"] == 1
    # 首屏：sBig 1 + sB 1 + sC 1；之后每轮 sB/sC 已取尽，只有 sBig 各续 1 条
    # ⇒ 第 8 轮补满 kf=10（sBig 共 8 条）
    assert got[:3] == [_key("sBig", 1), _key("sB", 1), _key("sC", 1)]
    assert got[3:] == [_key("sBig", i) for i in range(2, 9)]
    assert _count_sid(hits, "sB") == 1 and _count_sid(hits, "sC") == 1
    assert agg_summary(trace)["rounds_used"] == 8


# ===========================================================================
# 12) v2 新增：第二轮补位
# ===========================================================================


def test_second_round_backfills_head_sessions():
    """首屏装不满 kf ⇒ 第二轮续取补位，而不是留给头部会话独占续槽。

    依据：崩盘轨迹的反面即是本用例 —— v1 第二会话的证据被整体挤出
    （multi-session 60.8→9.2）；v2 轮转补位后 s1 取尽的空槽由 s2 续取填满，
    rounds_used=2 是「轮转多轮」真实发生的直接证据。
    """
    keys = [(k, 1.0, None) for k in
            [_key("s1", 1), _key("s1", 2)] +
            [_key("s2", i) for i in range(1, 7)]]     # s1×2 + s2×6，池 8
    sess = {k: k.split("#")[0] for k, _s, _g in keys}
    store = FakeSessionStore(keys, sess=sess)
    hits, trace = SessionAggregator(store, k1_pool_mul=2,
                                    k_final=6).recall("q", 6)
    got = [k for k, _s, _g in hits]
    s = agg_summary(trace)
    assert s["cap"] == 3                              # max(2, ceil(6/2))
    # 第一轮：s1×2（取尽）+ s2×3（cap）；第二轮：s2 续取 1 条补满 kf=6
    assert got == [_key("s1", 1), _key("s1", 2),
                   _key("s2", 1), _key("s2", 2), _key("s2", 3), _key("s2", 4)]
    assert _count_sid(hits, "s1") == 2 and _count_sid(hits, "s2") == 4
    assert s["rounds_used"] == 2 and s["sessions_kept"] == 2


# ===========================================================================
# 13) v2 新增：trace 的 cap/rounds_used 数值口径
# ===========================================================================


def test_trace_cap_and_rounds_values():
    """cap/rounds_used 逐场景对账（含 agg_summary 数字卫生：全 int）。"""
    def _store(per_sid, n_turns):
        keys, sess = [], {}
        for sid, n in per_sid.items():
            for i in range(1, n + 1):
                k = _key(sid, i)
                keys.append((k, 1.0, None))
                sess[k] = sid
        return FakeSessionStore(keys, sess=sess)

    # 场景 1（大会话+两小会话，kf=10）：动态 cap=4；第一轮 4+1+1=6 < 10
    # ⇒ 第二轮 sBig 续取 4 补满 ⇒ rounds_used=2；sBig 10 条取 8 ⇒ partial=2
    store = _store({"sBig": 10, "sB": 1, "sC": 1}, 12)
    hits, trace = SessionAggregator(store, k1_pool_mul=2,
                                    k_final=10).recall("q", 10)
    s = agg_summary(trace)
    assert s == {"pool_size": 12, "n_sessions": 3, "sessions_kept": 3,
                 "evicted_partial": 2, "cap": 4, "rounds_used": 2}
    assert all(isinstance(v, int) for v in s.values())
    assert len(hits) == 10

    # 场景 2（5 会话 × 3 条，kf=15 大于缺省 kf）：cap=4 但各组仅 3 条
    # ⇒ 首轮 room=min(4, 剩余3)=3 即全部取尽、kf 亦满 ⇒ rounds_used=1
    store2 = _store({f"s{i}": 3 for i in range(1, 6)}, 15)
    hits2, trace2 = SessionAggregator(store2, k1_pool_mul=1,
                                      k_final=15).recall("q", 15)
    s2 = agg_summary(trace2)
    assert s2["cap"] == 4 and s2["rounds_used"] == 1
    assert s2["evicted_partial"] == 0 and len(hits2) == 15

    # 场景 3（kf > 池总量）：全部取尽即停，空转轮不计入 rounds_used
    store3 = _store({"s1": 2, "s2": 3}, 5)
    hits3, trace3 = SessionAggregator(store3, k1_pool_mul=1,
                                      k_final=10).recall("q", 10)
    s3 = agg_summary(trace3)
    assert len(hits3) == 5 and s3["rounds_used"] == 1
    assert s3["sessions_kept"] == 2 and s3["evicted_partial"] == 0

    # 场景 4（空池）：无组可填 ⇒ cap=0、零轮，不报错
    hits4, trace4 = SessionAggregator(_store({}, 0),
                                      k1_pool_mul=1, k_final=5).recall("q", 5)
    assert hits4 == []
    assert agg_summary(trace4) == {"pool_size": 0, "n_sessions": 0,
                                   "sessions_kept": 0, "evicted_partial": 0,
                                   "cap": 0, "rounds_used": 0}


# ===========================================================================
# 14) v2 新增：会话数超过 4 时 cap 触底
# ===========================================================================


def test_cap_floors_at_two_with_many_sessions():
    """组数大到 ceil(kf/n) 触底 ⇒ cap 保底 2（公式下限），窗口不再被头组多吃。

    依据：gold_session_stats.py —— 金标会话数 max 5、cap 公式 min(n,4) 分母
    封顶就是为这类题设计的；本用例钉「触底 2 不减到 1」的公式下限行为
    （kf=7、6 组：ceil(7/4)=2 恰触底）。
    """
    sids = [f"s{i}" for i in range(1, 7)]             # 6 会话 × 2 条，池 12
    keys = [(k, 1.0, None) for k in
            [_key(s, i) for s in sids for i in (1, 2)]]
    sess = {k: k.split("#")[0] for k, _s, _g in keys}
    hits, trace = SessionAggregator(FakeSessionStore(keys, sess=sess),
                                    k1_pool_mul=2, k_final=7).recall("q", 7)
    s = agg_summary(trace)
    assert s["cap"] == 2                              # max(2, ceil(7/4)) 下限生效
    assert s["n_sessions"] == 6
    counts = {sid: _count_sid(hits, sid) for sid in sids}
    assert all(c <= 2 for c in counts.values())       # 每会话 ≤ cap（首屏即满窗）
    assert len(hits) == 7                             # s1/s2/s3 各 2 + s4 1 条补满
    assert sum(1 for c in counts.values() if c == 2) == 3   # 头 3 组满额
    assert sum(1 for c in counts.values() if c == 1) == 1   # 第 4 组进 1 条补满
    assert s["rounds_used"] == 1                      # 首屏即装满
