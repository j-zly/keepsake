"""`GET /api/v1/core/stale` 只读面板的语义护栏（S10 后端订正 · 2026-12-07）。

**为什么单开一个文件**：这个端点是从「常驻层条目全量 + 命中数」算出来的只读视图，
它跟班车 `_rule_core_stale_demote` 必须同一套口径。2026-12-07 生产实锤：端点用
`nominated_on()`（读**晋升**日戳 `tier:auto-hot:`）当退层提名日，而真常驻条目几乎
都带一条几个月前的晋升戳 ⇒ 面板把 22 条正常常驻显示成「已到期可降」，可班车根本
不会提名它们。同一份数据两套显示，用户看到的第一眼就是假的。

这里钉死：
  1. 只有**退层**日戳 `tier:demote-nominated:` 才算提名；晋升戳不算；
  2. `eligible` 与班车资格判据（挂满窗口 + 未豁免 + 命中≤阈值）逐条同源；
  3. 端点只读（不开 write_guard、不写库）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from keepsake.api.app import create_app
from keepsake.api.deps import get_storage
from keepsake.core.tiering import (
    AUTO_HOT_PREFIX,
    CORE_PERMANENT_TAG,
    DEMOTE_CANDIDATE_TAG,
    DEMOTE_NOMINATED_PREFIX,
)

TOKEN = "stale-panel-test-token-not-a-real-secret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NOW = datetime(2026, 12, 7, 6, 0, tzinfo=timezone.utc)


def _ago(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat()


def _day(offset: int) -> str:
    """**真实今天**+offset 天的 `YYYY-MM-DD`。🔴 故意不用 NOW（夹具基准是钉死的
    12-07）——端点 days_left 用真实 `now` 算，提名日戳必须同源，否则测试隔天必漂
    （2026-12-08 实锤：fixture 写死 2026-12-05 ⇒ 11≠12）。"""
    return (datetime.now(timezone.utc) + timedelta(days=offset)).date().isoformat()


class FakeStorage:
    """只实现 stale 端点用到的那两个原语（`list_by_tag` / `hits_stats`）。"""

    def __init__(self) -> None:
        self.rows = [
            # 真常驻常态：几个月前晋升过，之后一直没人搜
            {"key": "memory:frag:old_live", "tags": f"core,{AUTO_HOT_PREFIX}:2026-10-17",
             "created": _ago(400), "content": "x"},
            # 退层轨刚提名 2 天（缓冲 14）——日戳按今天动态算，防跨日漂移
            {"key": "memory:frag:fresh_nom",
             "tags": f"core,{DEMOTE_CANDIDATE_TAG},{DEMOTE_NOMINATED_PREFIX}:{_day(-2)}",
             "created": _ago(400), "content": "x"},
            # 退层轨提名满 20 天（已到期）
            {"key": "memory:frag:due",
             "tags": f"core,{DEMOTE_CANDIDATE_TAG},{DEMOTE_NOMINATED_PREFIX}:{_day(-20)}",
             "created": _ago(400), "content": "x"},
            # 用户点名永久常驻
            {"key": "memory:frag:perm", "tags": f"core,{CORE_PERMANENT_TAG}",
             "created": _ago(400), "content": "x"},
            # 刚入常驻（未满窗口，天然 0 命中）
            {"key": "memory:frag:newcomer", "tags": "core", "created": _ago(3), "content": "x"},
        ]
        self.hits = {"memory:frag:due": 0, "memory:frag:fresh_nom": 0,
                     "memory:frag:old_live": 0, "memory:frag:perm": 0,
                     "memory:frag:newcomer": 0}

    def list_by_tag(self, tag):
        return [r for r in self.rows if tag in str(r.get("tags") or "").split(",")]

    def hits_stats(self, keys=None, window_days=0, since=None, limit=0):
        return [{"key": k, "hits": self.hits.get(k, 0), "last_hit": ""}
                for k in (keys or []) if k in self.hits]


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("CONSOLE_TOKEN", TOKEN)
    monkeypatch.setenv("KEEPSAKE_TIERING_STATE", str(tmp_path / "tiering.json"))
    app = create_app()
    app.dependency_overrides[get_storage] = lambda: FakeStorage()
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _items(client) -> dict:
    body = client.get("/api/v1/core/stale", headers=AUTH).json()
    return {it["key"]: it for it in body["items"]}


def test_promote_stamp_is_not_a_stale_nomination(client):
    """晋升戳不算退层提名 —— 生产假信号的正主（22 条正常常驻被判「已到期可降」）。"""
    it = _items(client)["memory:frag:old_live"]
    assert it["state"] == "none", f"晋升戳被读成退层提名了：{it}"
    assert it["nominated_at"] == ""
    assert it["days_left"] is None


def test_demote_nominated_prefix_drives_state(client):
    items = _items(client)
    assert items["memory:frag:fresh_nom"]["state"] == "nominated"
    assert items["memory:frag:fresh_nom"]["days_left"] == 12      # 14 - 2
    assert items["memory:frag:due"]["state"] == "demoted"
    assert items["memory:frag:due"]["days_left"] == 0


def test_eligible_matches_bus_rules(client):
    """eligible 与班车资格同源：挂满窗口 + 未豁免 + 命中≤阈值。"""
    items = _items(client)
    assert items["memory:frag:old_live"]["eligible"] is True, "挂了 400 天且 0 命中 ⇒ 冷"
    assert items["memory:frag:perm"]["eligible"] is False, "core:permanent 豁免"
    assert items["memory:frag:newcomer"]["eligible"] is False, "未挂满 90 天窗口"
    assert items["memory:frag:due"]["eligible"] is True
    assert items["memory:frag:fresh_nom"]["eligible"] is True


def test_threshold_comes_from_config(client):
    """窗口/阈值/缓冲都从 config 读，不回写死值。"""
    body = client.get("/api/v1/core/stale", headers=AUTH).json()
    assert body["window_days"] == 90
    assert body["hit_threshold"] == 1
    assert body["nominated_buffer_days"] == 14
    assert body["auto_execute"] is False


def test_requires_session(client):
    assert client.get("/api/v1/core/stale").status_code == 401


def test_read_only_endpoint_does_not_accept_post(client):
    """只读：POST 必须 405（与写端点白名单口径分离）。"""
    assert client.post("/api/v1/core/stale", headers=AUTH).status_code == 405