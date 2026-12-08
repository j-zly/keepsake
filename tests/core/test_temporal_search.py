"""时间窗检索（2026-12 ks_read_temporal）—— 存储层 since/until 的契约测试。

覆盖（任务书 G2 指定验收点）：
  1. `since` 单独生效（`created >= since`）
  2. `until` 单独生效（`created < until`，闭开区间不含端点）
  3. 组合生效（窗口交集）
  4. 非法格式**显式抛 ValueError**（fail-closed，绝不静默当无约束）
  5. 缺省不传（空串/None）与基线结果**逐字节一致**（同库同 query，repr 对比）
  6. 时间窗与可见性过滤（agent_id/is_primary/visible_agents）**叠加取交集**

全部 hermetic：tmp_path 临时 SQLite 库，进程内、零网络、零真实外呼。
🔴 逐字节对比走 `sqlite3` 直接改 `created` 列：store() 落的是「写入当下」，
   无法构造出干净的窗口边界 —— 显式 UPDATE 成固定宽度 ISO 串（与列内
   既有形态同款）才可精确断言；key 由 `fragment_key_for` 按同口径算出
   （store() 的 key 就是正文内容哈希）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from keepsake.core.base import normalize_time_bound
from keepsake.core.shared import fragment_key_for
from keepsake.core.sqlite import SqliteStorage

Q = "回滚 流程 演练"


@pytest.fixture()
def store(tmp_path: Path) -> SqliteStorage:
    # 🔴 is_primary=True：默认 False 时可见性闸会把**无归属**的探针条目整批遮住
    #（非 primary 只看得见自己归属 / shared / 无归属 core），与时间窗无关。
    # 可见性叠加那条单独建非 primary 存储来测。
    s = SqliteStorage(path=str(tmp_path / "temporal.db"), is_primary=True)
    assert s.ensure_index() is True
    yield s
    s.close()


def _pin(store: SqliteStorage, text: str, created: str, tags: str = "") -> str:
    """写入正文（归属标签显式落库）并把它的 created 钉到固定宽度 ISO 串，返回 key。"""
    assert store.store(text=text, tags=tags, category="probe", source="probe") is True
    key = fragment_key_for(text)
    with store._lock:                                  # noqa: SLF001
        store._db().execute(                           # noqa: SLF001
            "UPDATE ks_fragment SET created = ? WHERE key = ?", (created, key))
        store._db().commit()                           # noqa: SLF001
    return key


def _keys(hits: list) -> set:
    return {str(h.get("key") or h.get("_key")) for h in hits}


# ---------------------------------------------------------------------------
# 1~3：since / until / 组合
# ---------------------------------------------------------------------------

def test_since单独生效(store: SqliteStorage):
    k_old = _pin(store, f"{Q} 旧纪元", "2025-01-01 09:00:00")
    k_new = _pin(store, f"{Q} 新纪元", "2025-06-01 09:00:00")

    hits = store.search(Q, since="2025-03-01")
    got = _keys(hits)
    assert k_new in got, [h.get("content") for h in hits]
    assert k_old not in got, [h.get("content") for h in hits]


def test_until单独生效_闭开区间不含端点(store: SqliteStorage):
    k_a = _pin(store, f"{Q} 窗口前", "2025-01-01 09:00:00")
    k_b = _pin(store, f"{Q} 端点同刻", "2025-03-01 09:00:00")   # == until 端点 ⇒ 排除
    k_c = _pin(store, f"{Q} 窗口后", "2025-06-01 09:00:00")

    got = _keys(store.search(Q, until="2025-03-01 09:00:00"))
    assert k_a in got, [h.get("content") for h in store.search(Q)]
    assert k_b not in got, "until 是闭开区间，端点同刻必须被排除"
    assert k_c not in got, [h.get("content") for h in store.search(Q)]


def test_since_until组合生效(store: SqliteStorage):
    k1 = _pin(store, f"{Q} 太早", "2025-01-01 09:00:00")
    k2 = _pin(store, f"{Q} 窗口内", "2025-03-15 12:00:00")
    k3 = _pin(store, f"{Q} 太晚", "2025-09-01 09:00:00")

    got = _keys(store.search(Q, since="2025-03-01", until="2025-06-01"))
    assert got == {k2}, [h.get("content") for h in store.search(Q)]
    assert k1 not in got and k3 not in got


# ---------------------------------------------------------------------------
# 4：非法格式显式抛 ValueError（fail-closed）
# ---------------------------------------------------------------------------

def test_非法格式抛ValueError(store: SqliteStorage):
    store.store(text=f"{Q} 在场条目", tags="", category="probe", source="probe")
    for bad in ("2025/03/01", "not-a-date", "2025-3-1", "2025-03-1",
                "2025-02-30", "2025-03-01 9:00", "昨天"):
        with pytest.raises(ValueError):
            store.search(Q, since=bad)
        with pytest.raises(ValueError):
            store.search(Q, until=bad)


def test_非法格式在sql构造前就抛_零召回零半途(store: SqliteStorage):
    """fail-closed 的形态：校验先于任何 SQL（非法输入碰不到库），且不留副作用。"""
    k = _pin(store, f"{Q} 正常条目", "2025-04-01 09:00:00")
    with pytest.raises(ValueError):
        store.search(Q, since="2025/03/01")
    assert k in _keys(store.search(Q)), "抛错不该影响后续正常检索"


# ---------------------------------------------------------------------------
# 5：缺省不传与基线逐字节一致
# ---------------------------------------------------------------------------

def test_缺省不传与基线结果逐字节一致(store: SqliteStorage):
    """同库同 query：不传（基线）与显式空串/None 三种调法的返回 repr 全等。

    🔴 评分时钟**先钉死再跑**：重排带时间衰减（`scoring_now()`），不冻结的话
    两次查询相差的微秒会落进 `_combined_score` —— 那是基线本来就有的抖动
    （见 tests/test_frozen_clock.py），不是本单引入的；冻结后才是纯对比。
    """
    from keepsake.storage_shared import frozen_scoring_now

    for i in range(4):
        assert store.store(text=f"{Q} 第{i}条 演练记录", tags="",
                           category="probe", source="probe") is True
    with frozen_scoring_now():
        baseline = store.search(Q)                          # 基线：根本不传新参
        via_empty = store.search(Q, since="", until="")     # 显式空串
        via_none = store.search(Q, since=None, until=None)  # None 同样视为无约束
    assert repr(via_empty) == repr(baseline), "显式空串必须与基线逐字节一致"
    assert repr(via_none) == repr(baseline), "None 必须与基线逐字节一致"
    assert len(baseline) == 4, baseline


def test_缺省sql与基线sql逐字节一致(store: SqliteStorage):
    """🔴 不传时不许把空条件拼进 WHERE：同库直接对比 `_search_filter_sql` 产物。

    params 里 `valid_until > ?` 的「当下」两次调用相差毫秒级属正常（那是基线
    本来就有的行为）；只比 SQL 文本与「时间窗新增段」的有无。
    """
    base_sql, base_params = store._search_filter_sql("", "", None, None)            # noqa: SLF001
    empty_sql, empty_params = store._search_filter_sql("", "", None, None, "", "")  # noqa: SLF001
    assert base_sql == empty_sql, (base_sql, empty_sql)
    assert len(base_params) == len(empty_params), (base_params, empty_params)
    assert "created >=" not in base_sql and "created <" not in base_sql

    # 开窗后：条款与参数都恰好多一段（且只有那一段）
    win_sql, win_params = store._search_filter_sql("", "", None, None,
                                                   since="2025-03-01")
    assert win_sql.endswith("AND created >= ?")
    assert len(win_params) == len(base_params) + 1


# ---------------------------------------------------------------------------
# 6：时间窗 × 可见性过滤叠加（交集）
# ---------------------------------------------------------------------------

def test_时间窗与可见性过滤叠加取交集(tmp_path: Path):
    """非 primary 调用方：窗口内但**不归属/不共享**⇒ 不返回；归属但**窗外**⇒ 不返回。

    🔴 归属标签**显式落库**（`tags="agent:worker-a"`）：`store()` 只在
    `owner_agent_id` / 进程默认身份非空时才盖归属章，探针存储 `agent_id=""`
    ⇒ 不盖 —— 归属必须自己写进 tags 才能驱动可见性闸。
    """
    s = SqliteStorage(path=str(tmp_path / "vis.db"), is_primary=False, agent_id="")
    assert s.ensure_index() is True
    try:
        k_own_new = _pin(s, f"{Q} 我的窗口内", "2025-05-01 09:00:00",
                         tags="agent:worker-a")
        k_other_new = _pin(s, f"{Q} 别人的窗口内", "2025-05-02 09:00:00",
                           tags="agent:worker-b")
        k_own_old = _pin(s, f"{Q} 我的窗口外", "2024-01-01 09:00:00",
                         tags="agent:worker-a")

        got = _keys(s.search(Q, agent_id="worker-a", is_primary=False,
                             visible_agents=["worker-b"],
                             since="2025-01-01", until="2026-01-01"))
        # 窗口 ∩ 可见性（自己 + 共享的 worker-b）
        assert got == {k_own_new, k_other_new}, [h.get("content") for h in s.search(Q)]

        # 收窄窗口到只含别人的那条 ⇒ 交集只剩它
        got = _keys(s.search(Q, agent_id="worker-a", is_primary=False,
                             visible_agents=["worker-b"],
                             since="2025-05-01 12:00:00", until="2026-01-01"))
        assert got == {k_other_new}, [h.get("content") for h in s.search(Q)]

        # 不共享对方 ⇒ 即便在窗口内也看不见。窗口放宽到 2024 起：k_own_old
        # 也入窗（它属于 worker-a），证明「不共享时对方条目被可见性闸剔除」
        # 与窗口无关；若窗口仍是 2025 起，k_own_old(2024) 本就该被窗外排除。
        got = _keys(s.search(Q, agent_id="worker-a", is_primary=False,
                             since="2024-01-01", until="2026-01-01"))
        assert got == {k_own_new, k_own_old}, [h.get("content") for h in s.search(Q)]
    finally:
        s.close()


def test_primary时间窗不看归属只看窗口(store: SqliteStorage):
    """primary 调用方：窗口是唯一维度（可见性闸不开），窗口内全量命中。"""
    k1 = _pin(store, f"{Q} 二月的", "2025-02-01 09:00:00")
    k2 = _pin(store, f"{Q} 八月的", "2025-08-01 09:00:00")

    got = _keys(store.search(Q, is_primary=True, since="2025-03-01"))
    assert got == {k2}, [h.get("content") for h in store.search(Q)]
    assert k1 not in got


# ---------------------------------------------------------------------------
# 边界：normalize_time_bound 的归一语义（跨后端共用，钉死在这里）
# ---------------------------------------------------------------------------

def test_normalize_time_bound归一与非法():
    assert normalize_time_bound("2025-03-01") == "2025-03-01 00:00:00"
    assert normalize_time_bound("2025-03-01 09:30:00") == "2025-03-01 09:30:00"
    assert normalize_time_bound("") == ""
    assert normalize_time_bound(None) == ""
    assert normalize_time_bound("  2025-03-01  ") == "2025-03-01 00:00:00"
    # 形态非法（非补零 / 斜杠 / 杂串）
    for bad in ("2025/03/01", "2025-3-1", "2025-03-1", "20250301", "昨天"):
        with pytest.raises(ValueError):
            normalize_time_bound(bad)
    # 形态对但历法非法
    with pytest.raises(ValueError):
        normalize_time_bound("2025-02-30")
    with pytest.raises(ValueError):
        normalize_time_bound("2025-03-01 25:00:00")


def test_两后端过滤sql同形(tmp_path: Path):
    """🔴 PG 与 SQLite 的 `_search_filter_sql` 对同一输入产出**同形**片段
    （占位符风格不同：%s vs ?），窗口条款必须两边都在、相对次序一致。"""
    s = SqliteStorage(path=str(tmp_path / "shape.db"), is_primary=True)
    assert s.ensure_index() is True
    try:
        sql_s, p_s = s._search_filter_sql("", "", None, None, since="2025-03-01")   # noqa: SLF001
        assert "created >= ?" in sql_s and "created < ?" not in sql_s
        assert p_s[-1] == "2025-03-01 00:00:00"
    finally:
        s.close()
    # PG 侧不连库：`__new__` 跳过构造器（dsn 等连接态不建），只走本方法
    from keepsake.core.pg import PgStorage

    pg = PgStorage.__new__(PgStorage)
    pg._agent_id = ""                                 # noqa: SLF001
    pg._is_primary = True                             # noqa: SLF001
    pg._max_content_len = s._max_content_len          # noqa: SLF001
    pg._contract_v2_missing_cache = frozenset()       # noqa: SLF001（跳过缺列探测）
    sql_p, p_p = pg._search_filter_sql("", "", None, None, since="2025-03-01")   # noqa: SLF001
    assert "created >= %s" in sql_p and "created < %s" not in sql_p
    assert p_p[-1] == "2025-03-01 00:00:00"
    # 两侧条款序列同形（把占位符归一后逐条比对；pos_fn 方言 instr/strpos 同样归一
    # —— distill_quality_gate_wire 起 suspect 排除谓词两侧都走
    # `tag_not_match_sql`，只有取位置的函数名按方言不同，与 tag_match_sql 同款）
    norm = lambda sql: [seg.strip().replace("instr", "pos_fn").replace("strpos", "pos_fn")
                        for seg in sql.split(" AND ")]                              # noqa: E731
    assert norm(sql_s) == norm(sql_p.replace("%s", "?")), (sql_s, sql_p)
