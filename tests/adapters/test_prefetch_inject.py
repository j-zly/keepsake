"""F 形态热注入（ks_inject_f_wire）的接线路径用例 —— 假/真 storage，零网络零 LLM。

锁死六件事（任务书交付 4 的清单）：

1. **enabled=false 时 search 调用参数与基线一致**：无 limit kw（假存储
   `search(query, tag_filter=…)` 签名，带 limit 会 TypeError——锁死）；
   且输出与旧路径同（固定片段集回放，串对串相等）；
2. enabled=true 时 pool/k_limit 生效（放大池取数、聚合截断）；
3. core 条目不参与聚合（先剔 core 再聚合）；
4. 非法 config 回落缺省（enabled 非法值 → 关死；pool/k_limit 非法 → 缺省 + warning）；
5. sess 标签写入：有 session_id 的回合条目带标签、无则不带；
6. 开态渲染格式与关态同构（`<keepsake>` 段落结构不动，只改条目集合）。

全程 hermetic：假存储（内存 dict）+ 真 SqliteStorage（tmp 文件），不连
Redis / PG / 网络 / 生产库。config 用 `KEEPSAKE_CONFIG` 指向 tmp 文件 + 缓存
invalidation（mtime 指纹热生效口径）。
"""

from __future__ import annotations

import json
import logging

import pytest

from keepsake.adapters.hermes import provider as prov_mod
from keepsake.adapters.hermes.provider import (
    KeepsakeProvider,
    load_injection_cfg,
    resolve_injection,
)


# --------------------------------------------------------------------------
# 假存储：回放固定片段集（记录 search 调用参数 —— 断言「字面同路」用）
# --------------------------------------------------------------------------

class FakeStorage:
    """最小存储替身：固定命中集 + 调用参数记录。

    🔴 `search` **没有 `limit` 形参也没有 `**kwargs`**（与真实 StorageBase
    契约一致）—— 关态路径若带了 limit kw，这里直接 TypeError 爆红
    （「字面同路」的机械锁，不是语义断言）。
    """

    def __init__(self, fragments):
        self._frags = list(fragments)
        self.calls: list = []

    def search(self, query, tag_filter=""):
        self.calls.append({"query": query, "tag_filter": tag_filter})
        return list(self._frags)

    def fragment_exists(self, key):
        return False


class FakePoolStorage(FakeStorage):
    """带 `limit` 形参的替身（放大池第 1 腿：签名探测命中 ⇒ 带 limit 取数）。"""

    def search(self, query, tag_filter="", limit=None):   # noqa: A002 —— 桩语义
        call = {"query": query, "tag_filter": tag_filter}
        if limit is not None:
            call["limit"] = limit
        self.calls.append(call)
        return list(self._frags)


def mk(key, tags="shared", created="", content=None):
    return {"_key": key, "tags": tags, "created": created,
            "content": content or key}


def make_provider(storage, tmp_path, injection=None):
    """构造只挂 storage 的 provider（跳过 initialize，形态同 test_dm_hint_plugin）。

    `injection` 非 None ⇒ 写进 tmp config.json（`KEEPSAKE_CONFIG` 指过去）并
    失效缓存 —— mtime 热生效口径下「改完下一轮生效」在测试里靠 invalidation 收敛。
    """
    cfg_path = tmp_path / "config.json"
    cfg: dict = {}
    if injection is not None:
        cfg["injection"] = injection
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    prov_mod.config_path = lambda: cfg_path          # monkeypatch 级注入（模块级）
    prov_mod.invalidate_injection_cache()
    p = object.__new__(KeepsakeProvider)
    p._config, p._storage, p._tag_filter = {}, storage, ""
    p._is_primary = True
    p._exclude_tags = ()
    p._agent_id = "agent-a"
    p._keepsake_messaging = None
    p._skip_min_length = 2
    p._skip_patterns = set()
    p._role_cache = None
    return p


@pytest.fixture(autouse=True)
def _restore_config_path():
    """每个用例后还原模块级 `config_path`（避免污染其它测试文件）。"""
    original = prov_mod.config_path
    yield
    prov_mod.config_path = original
    prov_mod.invalidate_injection_cache()


def _body_lines(text: str):
    """注入文本里的条目行（`[n] content`）。"""
    return [l for l in text.splitlines() if l.startswith("[")]


# --------------------------------------------------------------------------
# ① 关态：字面同路
# --------------------------------------------------------------------------

def test_关态_search调用参数与基线一致_无limit_kw(tmp_path):
    frags = [mk("a1", "sess:s1,shared"), mk("a2", "shared")]
    fs = FakeStorage(frags)
    p = make_provider(fs, tmp_path)                  # 不写 injection 节 = 缺省
    p.prefetch("部署")
    assert len(fs.calls) == 1
    call = fs.calls[0]
    # 🔴 与基线逐字一致：只有 query/tag_filter，不带 limit（带了假存储就 TypeError）
    assert call == {"query": "部署", "tag_filter": ""}, call


def test_关态_输出与旧路径同_串对串(tmp_path):
    """固定片段集回放：关态 prefetch 输出与「直接走旧渲染」串对串相等。"""
    frags = [mk("a1", "sess:s1,shared", "2026-06-01", content="部署蓝绿网关与灰度"),
             mk("b1", "shared", "2026-06-02", content="部署灰度对账避让")]
    fs = FakeStorage(frags)
    p = make_provider(fs, tmp_path)
    out = p.prefetch("部署")
    # 旧路径 = 存储原序渲染（无聚合）—— 假存储原样回放，所以关态就是原序
    assert _body_lines(out) == ["[1] 部署蓝绿网关与灰度", "[2] 部署灰度对账避让"]
    assert out.startswith("<keepsake>") and "</keepsake>" in out


def test_关态_无标签存量条目零变化(tmp_path):
    """全无标签的存量库：关态输出与开态不该有差异之外，关态本身=原样回放。"""
    frags = [mk("p1"), mk("p2"), mk("p3")]
    fs = FakeStorage(frags)
    p = make_provider(fs, tmp_path)
    out = p.prefetch("随便")
    assert _body_lines(out) == ["[1] p1", "[2] p2", "[3] p3"]


# --------------------------------------------------------------------------
# ② 开态：pool/k_limit 生效 + core 剔除 + 次序
# --------------------------------------------------------------------------

def test_开态_放大池生效_聚合截断到k_limit(tmp_path):
    """3 会话 × 4 条 + kf=10：关态（池小）只回 head；开态 k_limit=10 条且跨会话。"""
    frags = []
    for sid in ["sa", "sb", "sc"]:
        for i in range(4):
            frags.append(mk(f"{sid[1]}{i+1}", f"sess:{sid},shared",
                            f"2026-01-0{i+1}"))
    fs = FakePoolStorage(frags)
    p = make_provider(fs, tmp_path, injection={"enabled": True, "pool": 30,
                                               "k_limit": 10})
    out = p.prefetch("部署")
    keys = [l.split("] ")[1] for l in _body_lines(out)]
    assert len(keys) == 10                                    # k_limit 生效
    call = fs.calls[0]
    assert call.get("limit") == 30                            # pool 生效
    assert set(keys) >= {"a1", "a2", "b1", "b2", "c1", "c2"}   # 跨会话齐全


def test_开态_core条目不参与聚合_先剔core再截断(tmp_path):
    """core 条目在聚合**之前**被剔 —— 不占聚合槽位（若次序反了，core 会挤掉
    普通条目的槽：3 普通 + 1 core、k=2，聚合应回 2 条普通条目）。"""
    frags = [mk("n1", "sess:s1,shared", "2026-01-01", content="普通条目一"),
             mk("n2", "sess:s1,shared", "2026-01-02", content="普通条目二"),
             mk("c1", "core,shared", "2026-01-03", content="常驻条目"),
             mk("n3", "sess:s2,shared", "2026-01-04", content="普通条目三")]
    fs = FakePoolStorage(frags)
    p = make_provider(fs, tmp_path, injection={"enabled": True, "pool": 30,
                                               "k_limit": 2})
    out = p.prefetch("部署")
    keys = [l.split("] ")[1] for l in _body_lines(out)]
    assert keys == ["普通条目一", "普通条目二"]     # core 不在、也不占槽
    assert "常驻条目" not in keys


def test_开态_先剔excluded再聚合(tmp_path):
    """excluded 条目同样在聚合前剔（与 core 同一次序语义，#133 口径）。"""
    frags = [mk("n1", "sess:s1,shared", "2026-01-01", content="留"),
             mk("bad", "shared,noise_tag", "2026-01-02", content="剔")]
    fs = FakePoolStorage(frags)
    p = make_provider(fs, tmp_path, injection={"enabled": True, "pool": 10,
                                               "k_limit": 5})
    p._exclude_tags = ("noise_tag",)
    out = p.prefetch("部署")
    keys = [l.split("] ")[1] for l in _body_lines(out)]
    assert keys == ["留"]


def test_开态_渲染格式与关态同构(tmp_path):
    """F 只改喂给 formatter 的条目集合 —— 渲染结构一字不动。"""
    frags = [mk("a1", "sess:s1,shared", "2026-01-01", content="甲"),
             mk("b1", "sess:s2,shared", "2026-01-02", content="乙")]
    p = make_provider(FakePoolStorage(frags), tmp_path,
                      injection={"enabled": True, "pool": 10, "k_limit": 5})
    on = p.prefetch("部署")
    assert on.startswith("<keepsake>")
    assert "# 相关记忆" in on
    assert on.rstrip().endswith("</keepsake>")
    for l in _body_lines(on):
        assert l.startswith("[") and "]" in l


# --------------------------------------------------------------------------
# ③ config 防御：非法值回落缺省
# --------------------------------------------------------------------------

def test_非法enabled回落关(caplog, tmp_path):
    p = make_provider(FakeStorage([mk("a1")]), tmp_path,
                      injection={"enabled": "sure"})
    with caplog.at_level(logging.WARNING, logger="keepsake"):
        cfg = load_injection_cfg()
    assert cfg["enabled"] is False                            # 回落关（回落成 true 才是事故）


def test_非法pool_klimit回落缺省并warning(caplog, tmp_path):
    p = make_provider(FakeStorage([mk("a1")]), tmp_path,
                      injection={"enabled": True, "pool": "abc", "k_limit": 999})
    with caplog.at_level(logging.WARNING, logger="keepsake"):
        cfg = load_injection_cfg()
    assert cfg["pool"] == 30                                  # 非法 → 缺省
    assert cfg["k_limit"] == 20                               # 越界 → 缺省（screening 同款）
    warnings = [r for r in caplog.records if "injection" in r.getMessage()]
    assert warnings, "非法值必须 warning"


def test_klimit上限钳50():
    """k_limit=50 在值域内原样通过；越上界/越下界回落缺省（与 screening 同款防御）。

    🔴 `resolve_injection` 吃**整份 config**（内部取 `injection` 节）——
    与 `resolve_screening` 同形状。"""
    whole = lambda node: {"injection": node}                  # noqa: E731
    cfg = resolve_injection(whole({"enabled": True, "pool": 30, "k_limit": 50}))
    assert cfg["k_limit"] == 50
    cfg2 = resolve_injection(whole({"enabled": True, "pool": 0, "k_limit": 0}))
    assert cfg2["pool"] == 30 and cfg2["k_limit"] == 20       # 越界回落缺省
    cfg3 = resolve_injection(whole({"enabled": True, "pool": 30, "k_limit": 51}))
    assert cfg3["k_limit"] == 20                              # >50 越界回落


def test_缺节与坏json回落关死(tmp_path):
    p = make_provider(FakeStorage([mk("a1")]), tmp_path, injection=None)
    assert load_injection_cfg()["enabled"] is False
    # 坏 JSON：文件存在但解析失败 ⇒ 缺省（关）
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text("{not-json", encoding="utf-8")
    prov_mod.invalidate_injection_cache()
    assert load_injection_cfg()["enabled"] is False


def test_mtime热生效_改完下一轮生效(tmp_path):
    import os
    import time
    fs = FakeStorage([mk("a1", "sess:s1,shared", "2026-01-01", content="甲"),
                      mk("b1", "sess:s2,shared", "2026-01-02", content="乙")])
    p = make_provider(fs, tmp_path, injection=None)
    assert load_injection_cfg()["enabled"] is False
    cfg_path = tmp_path / "config.json"
    cfg = json.loads(cfg_path.read_text())
    cfg["injection"] = {"enabled": True, "pool": 10, "k_limit": 5}
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    os.utime(cfg_path, (time.time() + 2, time.time() + 2))    # mtime 指纹必变
    prov_mod.invalidate_injection_cache()
    out = p.prefetch("部署")
    # 热生效后轮转：cap=2（2 组 kf=5）→ a1、b1、a?…跨会话都在
    keys = [l.split("] ")[1] for l in _body_lines(out)]
    assert set(keys) == {"甲", "乙"}


# --------------------------------------------------------------------------
# ④ 写侧 sess 标签
# --------------------------------------------------------------------------

class TagRecorder:
    """记录 store() 调用的假存储（写侧用例）。"""

    def __init__(self):
        self.stored: list = []

    def store(self, text, tags="", category="", source="", fragment_type=""):
        self.stored.append({"text": text, "tags": tags})
        return True

    def fragment_exists(self, key):
        return False

    def search(self, query, tag_filter="", **kwargs):
        return []


def make_write_provider(storage):
    p = object.__new__(KeepsakeProvider)
    p._config, p._storage, p._tag_filter = {}, storage, ""
    p._is_primary = True
    p._exclude_tags = ()
    p._agent_id = "agent-a"
    p._keepsake_messaging = None
    p._skip_min_length = 2
    p._skip_patterns = set()
    p._role_cache = None
    p._gate_cfg = {"enabled": True, "max_len": 2000}
    p._pipeline = None
    return p


def test_sess标签_有session_id的回合条目带标签():
    rec = TagRecorder()
    p = make_write_provider(rec)
    p._pipeline = None                                        # 强制 v1 直存
    p.sync_turn("部署评审会议定在周五下午三点", "好", session_id="conv-77")
    assert len(rec.stored) == 1
    tags = rec.stored[0]["tags"]
    assert "sess:conv-77" in tags.split(",")
    assert tags.startswith("conversation")


def test_sess标签_无session_id不带标签():
    rec = TagRecorder()
    p = make_write_provider(rec)
    p._pipeline = None
    p.sync_turn("无会话的孤立记忆条目内容", "好")
    assert rec.stored[0]["tags"] == "conversation"            # 与基线逐字一致


def test_sess标签_id超长截断64():
    rec = TagRecorder()
    p = make_write_provider(rec)
    p._pipeline = None
    p.sync_turn("部署评审会议定在周五下午三点", "好", session_id="x" * 100)
    tag = [t for t in rec.stored[0]["tags"].split(",") if t.startswith("sess:")][0]
    assert tag == "sess:" + "x" * 64


def test_sess标签_reject轮不落库():
    """写闸 reject 的轮不落库（基线行为，session_id 不该改变它）。"""
    rec = TagRecorder()
    p = make_write_provider(rec)
    p._pipeline = None
    p.sync_turn("好", "好", session_id="conv-1")              # 过短 → reject
    assert rec.stored == []


def test_sess标签_pipeline兜底路径带标签():
    """v2 pipeline 兜底（窗口级）沿用入队轮的 session_id。"""
    rec = TagRecorder()
    p = make_write_provider(rec)

    class FakePipe:
        _llm_fn = staticmethod(lambda *a, **k: None)

        def enqueue(self, *a):
            raise RuntimeError("boom")

    p._pipeline = FakePipe()
    p.sync_turn("部署窗口定在周五下午三点整", "好", session_id="conv-42")
    assert rec.stored, "兜底必须落库（绝不静默丢消息）"
    assert "sess:conv-42" in rec.stored[0]["tags"].split(",")


# --------------------------------------------------------------------------
# ⑤ 真库三腿探针：真 SqliteStorage 无 limit 形参 → _final_limit 腿
# --------------------------------------------------------------------------

def test_真库_放大池走_final_limit腿(tmp_path):
    from keepsake.storage_sqlite import SqliteStorage
    storage = SqliteStorage(path=str(tmp_path / "inject.db"), is_primary=True,
                            final_limit=5)
    assert storage.ensure_index() is True
    import hashlib
    for i in range(12):
        text = f"部署灰度演练第{i}轮 蓝绿网关"
        storage.store(text=text, tags=f"sess:s{i % 2},shared", category="probe",
                      source="probe")
        prefix = f"memory:frag:{hashlib.sha256(text.encode()).hexdigest()[:12]}"
        with storage._lock:                                   # noqa: SLF001
            storage._db().execute(                            # noqa: SLF001
                "UPDATE ks_fragment SET created=? WHERE key LIKE ?",
                (f"2026-06-{i+1:02d}T09:00:00.000000+00:00", prefix + "%"))
            storage._db().commit()                            # noqa: SLF001
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"injection": {"enabled": True, "pool": 30,
                                                  "k_limit": 10}}), encoding="utf-8")
    prov_mod.config_path = lambda: cfg_path
    prov_mod.invalidate_injection_cache()
    p = object.__new__(KeepsakeProvider)
    p._config, p._storage, p._tag_filter = {}, storage, ""
    p._is_primary = True
    p._exclude_tags = ()
    p._agent_id = "agent-a"
    p._keepsake_messaging = None
    p._skip_min_length = 2
    p._skip_patterns = set()
    p._role_cache = None
    try:
        assert storage._final_limit == 5                      # 真库缺省 5
        out = p.prefetch("部署灰度")
        keys = [l.split("] ")[1] for l in _body_lines(out)]
        assert len(keys) == 10                                # k_limit 生效
        assert storage._final_limit == 5                      # 取完还原
        # 两个会话的条目都在（关态 final_limit=5 时第二会话常被挤出）
        assert any("sess:s0" in l for l in out.splitlines() if "标签" in l)
        assert any("sess:s1" in l for l in out.splitlines() if "标签" in l)
    finally:
        prov_mod.config_path = lambda: getattr(prov_mod, "_original_config_path")()
        prov_mod.invalidate_injection_cache()
        storage.close()
