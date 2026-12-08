"""会话限槽聚合（F 形态移植件）的离线用例 —— 零 IO、零网络、零 LLM。

锁死六件事（任务书交付 4 的清单）：

1. ``group_by_session`` 归组 / 无标签伪组退化；
2. ``session_interleave`` 单组退化与平铺逐条一致（含装不下时的池序截断）；
3. cap 公式边界（组数 1/2/3/5）；
4. 轮转第二轮补位（跨会话公平：首轮限槽、未满续取）；
5. 同输入两次调用全等（确定性）；
6. created 乱序输入，组内输出按 created 升序纠正。

另锁：``session_of_row`` 的标签判据（逗号边界，与 ``_has_tag`` 同款）、
伪组键取行 key、空输入/空 tags 兜底、原行**原样透传**（对象身份不变）。
对拍基线 = ``scripts/benchmarks/longmemeval/agg.py``（bench 域，本测试
**不 import 它** —— 包边界；语义对拍在移植时以 fuzz 脚本做过并留档）。
"""

from __future__ import annotations

from keepsake.core.agg_session import (
    SESSION_TAG_PREFIX,
    _in_session_order,
    group_by_session,
    order_sessions,
    session_interleave,
    session_of_row,
)


def mk(key: str, sid: str = "", created: str = "", content: str = "") -> dict:
    """造一行存储层形状的命中（tags 带共享标签，模拟真实行的多标签形态）。"""
    tags = f"{SESSION_TAG_PREFIX}{sid},shared" if sid else "shared"
    return {"_key": key, "tags": tags, "created": created,
            "content": content or key}


# --------------------------------------------------------------------------
# session_of_row：标签提取（逗号边界口径）
# --------------------------------------------------------------------------

def test_sess标签提取_多标签行():
    row = {"tags": "shared,sess:s-abc,kind:fact"}
    assert session_of_row(row) == "s-abc"


def test_sess标签提取_无标签回空():
    assert session_of_row({"tags": "shared,agent:x"}) == ""
    assert session_of_row({}) == ""
    assert session_of_row({"tags": None}) == ""


def test_sess标签判据_逗号边界不做子串():
    """`sess:x` 不命中 `xsess:x` / `sess:xy` —— 与 `_has_tag` 同款纪律。"""
    assert session_of_row({"tags": "xsess:x"}) == ""
    assert session_of_row({"tags": "sess:xy"}) == "xy"      # 完整标签相等
    assert session_of_row({"tags": "sess:x "}) == "x"        # 容忍尾部空格


def test_sess标签id超长截断():
    """读侧 64 字符封顶（写侧已截，这里兜底防御）。"""
    row = {"tags": f"{SESSION_TAG_PREFIX}{'a' * 80}"}
    assert session_of_row(row) == "a" * 64


# --------------------------------------------------------------------------
# group_by_session：归组 / 伪组
# --------------------------------------------------------------------------

def test_归组_同会话多行进同组():
    rows = [mk("a1", "s1"), mk("b1", "s2"), mk("a2", "s1")]
    groups = group_by_session(rows)
    assert set(groups) == {"s1", "s2"}
    assert [r["_key"] for r in groups["s1"]] == ["a1", "a2"]   # 输入相对序
    assert [r["_key"] for r in groups["s2"]] == ["b1"]


def test_伪组退化_无标签每条自成组键用行key():
    rows = [mk("p1", "", created="2026-01-01"), mk("p2", "", created="2026-01-02")]
    groups = group_by_session(rows)
    # 伪组键带哨兵前缀 + 行 key（防与真会话 id 撞名），组数 = 条数
    assert set(groups) == {"\x00pseudo:p1", "\x00pseudo:p2"}
    assert [r["_key"] for r in groups["\x00pseudo:p1"]] == ["p1"]
    assert [r["_key"] for r in groups["\x00pseudo:p2"]] == ["p2"]


def test_伪组退化_无key行用id兜底不炸():
    rows = [{"tags": "shared", "content": "x", "created": ""}]
    groups = group_by_session(rows)
    assert len(groups) == 1                                    # 不抛异常，自成一组


# --------------------------------------------------------------------------
# _in_session_order：组内 created 升序
# --------------------------------------------------------------------------

def test_组内created乱序输入纠正为升序():
    members = [mk("a2", "s1", "2026-01-02"), mk("a1", "s1", "2026-01-01"),
               mk("a3", "s1", "2026-01-03")]
    assert [r["_key"] for r in _in_session_order(members)] == ["a1", "a2", "a3"]


def test_组内created缺失行排最后():
    members = [mk("a2", "s1", ""), mk("a1", "s1", "2026-01-01")]
    assert [r["_key"] for r in _in_session_order(members)] == ["a1", "a2"]


# --------------------------------------------------------------------------
# order_sessions：会话排序键（组内最好名次, sid 字典序）
# --------------------------------------------------------------------------

def test_会话序_组内最好名次优先():
    rows = [mk("b1", "s2"), mk("a1", "s1"), mk("a2", "s1")]   # s2 首条池名次更靠前
    groups = group_by_session(rows)
    assert order_sessions(groups) == ["s2", "s1"]


def test_会话序_首条池名次优先于sid字典序():
    """sz 首条池名次(1) < sa 首条池名次(2) ⇒ sz 在前 —— 组内最好名次优先，
    sid 字典序只是全序兜底（不同行的池名次必不同，兜底在真实输入下不触发）。"""
    rows = [mk("b1", "sz"), mk("a1", "sa"), mk("a2", "sa")]
    groups = group_by_session(rows)
    assert order_sessions(groups) == ["sz", "sa"]


# --------------------------------------------------------------------------
# session_interleave：主流程
# --------------------------------------------------------------------------

def test_空输入回空():
    assert session_interleave([], k_final=10, pool=30) == []


def test_单组装得下_整组created序_与平铺逐条一致():
    """n_groups==1 装得下 ⇒ 会话内时序全装 —— 与「平铺后按时序」逐条一致。"""
    rows = [mk("x2", "sx", "2026-03-02"), mk("x1", "sx", "2026-03-01"),
            mk("x3", "sx", "2026-03-03")]
    out = session_interleave(rows, k_final=10, pool=30)
    assert [r["_key"] for r in out] == ["x1", "x2", "x3"]


def test_单组装不下_按池名次序截断():
    """n_groups==1 装不下 ⇒ 池名次序截到 kf（bench v1 末组截断语义）。"""
    rows = [mk("hot1", "sx", "2026-03-09"), mk("hot2", "sx", "2026-03-08"),
            mk("old3", "sx", "2026-03-01")]
    out = session_interleave(rows, k_final=2, pool=30)
    assert [r["_key"] for r in out] == ["hot1", "hot2"]        # 保相关性序


def test_全伪组_退化为池序平铺截断():
    """存量无标签（全伪组，组数=条数）⇒ 与平铺 top-k 同序同量，无害。"""
    rows = [mk("p1"), mk("p2"), mk("p3")]
    out = session_interleave(rows, k_final=2, pool=30)
    assert [r["_key"] for r in out] == ["p1", "p2"]


def test_cap公式边界_组数2_3_5():
    """cap = max(2, ceil(kf / min(n_groups, 4)))，逐组数核对首轮首屏。

    探测法：每组造 6 条（取不尽），kf 设为「cap × n_groups + 1」——
    若首轮每组取了 cap 条则首轮共 cap×n 条 < kf ⇒ 必有第二轮补位；由输出里
    首个会话**连续出现的条数**（第二轮补位排在轮尾）即可反推 cap。
    """
    kf = 13
    def first_run_len(out, sid_char):
        seq = [r["_key"][0] for r in out]
        n = 0
        for g in seq:
            if g == sid_char:
                n += 1
            else:
                break
        return n

    for n_groups, expect_cap in [(2, 7), (3, 5), (5, 4)]:   # ceil(13/2), ceil(13/3), ceil(13/4)
        rows = []
        for gi in range(n_groups):
            for ri in range(8):        # 每组 8 条 > cap，保证取不尽
                rows.append(mk(f"{'abcdef'[gi]}{ri}", f"s{gi}",
                               f"2026-01-{ri+1:02d}"))
        out = session_interleave(rows, k_final=kf, pool=100)
        run = first_run_len(out, "a")
        assert run == expect_cap, (n_groups, run, expect_cap)


def test_轮转第二轮补位_跨会话公平():
    """2 会话 × 4 条 + 2 伪组、kf=10：组数 4 ⇒ cap=ceil(10/4)=3。轮1
    sa3+sb3+m1+m2=8 < 10 ⇒ 轮2 按会话序续取（sa a4、sb b4）⇒ 跨会话条目
    齐全、「装满或取尽」。"""
    rows = []
    for sid, keys in [("sa", ["a1", "a2", "a3", "a4"]),
                      ("sb", ["b1", "b2", "b3", "b4"])]:
        for i, k in enumerate(keys):
            rows.append(mk(k, sid, f"2026-01-0{i+1}"))
    rows.append(mk("m1", "", "2026-02-01"))                    # 伪组垫尾
    rows.append(mk("m2", "", "2026-02-02"))
    out = session_interleave(rows, k_final=10, pool=30)
    keys = [r["_key"] for r in out]
    assert keys == ["a1", "a2", "a3", "b1", "b2", "b3", "m1", "m2",
                    "a4", "b4"], keys
    assert set(keys) >= {"a1", "a2", "a3", "a4", "b1", "b2", "b3", "b4"}


def test_轮转取尽即停_不硬凑槽位():
    """2 会话 × 3 条、kf=10：cap=5，轮1 sa3+sb3=6 ⇒ 轮2 全部取尽 ⇒ 防死循环
    退出 —— 共 6 条，不硬凑第 10 条（「装满**或取尽**」）。"""
    rows = []
    for sid, keys in [("sa", ["a1", "a2", "a3"]),
                      ("sb", ["b1", "b2", "b3"])]:
        for i, k in enumerate(keys):
            rows.append(mk(k, sid, f"2026-01-0{i+1}"))
    out = session_interleave(rows, k_final=10, pool=30)
    assert [r["_key"] for r in out] == ["a1", "a2", "a3", "b1", "b2", "b3"]


def test_轮转限槽_头部会话不许垄断():
    """4 组 × 4 条、kf=10：cap=ceil(10/4)=3 ⇒ 轮1 sa3+sb3+sc3+sd1=10 已满
    —— 头部会话（sa）只装 3 条，不许把 10 槽整组占满（D v1 崩盘病灶）。"""
    rows = []
    for sid in ["sa", "sb", "sc", "sd"]:
        for i in range(4):
            rows.append(mk(f"{sid[1]}{i+1}", sid, f"2026-01-0{i+1}"))
    out = session_interleave(rows, k_final=10, pool=100)
    keys = [r["_key"] for r in out]
    assert keys == ["a1", "a2", "a3", "b1", "b2", "b3", "c1", "c2", "c3",
                    "d1"], keys
    assert "a4" not in keys        # 头部会话第 4 条被限槽挤出


def test_kf不足_按槽位硬截():
    """kf 小于池：装满 kf 即停（不取尽全池）。"""
    rows = []
    for sid in ["sa", "sb"]:
        for i in range(5):
            rows.append(mk(f"{sid[1]}{i+1}", sid, f"2026-01-0{i+1}"))
    out = session_interleave(rows, k_final=4, pool=30)
    assert [r["_key"] for r in out] == ["a1", "a2", "b1", "b2"]  # cap=2


def test_同输入两次全等_确定性():
    rows = []
    for sid in ["s1", "s2", "s3"]:
        for i in range(3):
            rows.append(mk(f"{sid[1]}{i+1}", sid, f"2026-02-0{i+1}"))
    rows.append(mk("m1", "", "2026-03-01"))
    a = session_interleave(list(rows), k_final=8, pool=30)
    b = session_interleave(list(rows), k_final=8, pool=30)
    assert a == b


def test_原行原样透传_不改对象():
    """输出行必须是输入行**同一个对象**（原样透传，不改打分口径/不删字段）。"""
    rows = [mk("a1", "s1", "2026-01-01"), mk("b1", "s2", "2026-01-02")]
    out = session_interleave(rows, k_final=5, pool=30)
    assert out[0] is rows[0] and out[1] is rows[1]
