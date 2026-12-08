"""`POST /api/v1/core/{key}/pin` 钉住/取消钉住的语义护栏（core_pin_column_s10c）。

时效降级轨（tiering `demote_stale`，exempt_tag 缺省 `core:permanent`）的豁免
此前只能主脑经 REST 手打标签；本端点把「钉住 / 取消钉住」做成控制台常驻层页
可点的一等治理动作。这里钉死：

  1. 只动链头行 `tags` 的 `core:permanent` 一个标 —— content / rev / created
     逐字不变（钉前后各读一次对比）；
  2. 幂等：已钉再钉 / 未钉再摘都 ok，tags 不重复追加；
  3. 缺 `confirm` ⇒ 400（写面同一道 `_need_flag` 闸）；
  4. 不存在的 key ⇒ 404 人话错（先存在性后判标，bba0564 口径）。

夹具与 tests/api/test_api_ops.py 同款：真 SqliteStorage（临时文件，别碰真库）
+ 审计/备份目录全指 tmp_path。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from keepsake.api.app import create_app
from keepsake.api.deps import get_storage

TOKEN = "core-pin-test-token-not-a-real-secret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
PIN_PATH = "/api/v1/core/{key}/pin"

SEED = [
    {"key": "memory:frag:pin_me", "content": "常驻记忆：部署流程要点",
     "tags": "core,ops", "created": "2026-01-01T00:00:00+00:00"},
    {"key": "memory:frag:pinned", "content": "常驻记忆：已经钉死的",
     "tags": "core,shared,core:permanent", "created": "2026-01-01T00:00:00+00:00"},
]


@pytest.fixture()
def storage(tmp_path):
    from keepsake.core.sqlite import SqliteStorage

    s = SqliteStorage(path=str(tmp_path / "pin.db"), embedder=None, embed_dim=8)
    assert s.ensure_index() is not False
    assert s.write_fragments_batch([dict(r) for r in SEED]) == len(SEED)
    return s


@pytest.fixture()
def client(monkeypatch, storage, tmp_path):
    monkeypatch.setenv("CONSOLE_AUDIT_DIR", str(tmp_path / "console_audit"))
    monkeypatch.setenv("CONSOLE_BACKUP_DIR", str(tmp_path / "console_ops"))
    monkeypatch.setenv("CONSOLE_TOKEN", TOKEN)
    app = create_app()
    app.dependency_overrides[get_storage] = lambda: storage
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _row(storage, key):
    return storage.get_fragment(key)


def test_钉上(client, storage):
    r = client.post(PIN_PATH.format(key="memory:frag:pin_me"),
                    json={"pin": True, "confirm": True}, headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["key"] == "memory:frag:pin_me"
    tags = body["tags"]
    assert "core:permanent" in [t.strip() for t in tags.split(",")]
    assert tags == "core,ops,core:permanent", "豁免标追加在尾部，既有标签原序保留"
    assert "core:permanent" in [t.strip()
                                for t in _row(storage, "memory:frag:pin_me")["tags"].split(",")]


def test_摘掉(client, storage):
    r = client.post(PIN_PATH.format(key="memory:frag:pinned"),
                    json={"pin": False, "confirm": True}, headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["tags"] == "core,shared", "只摘 core:permanent，其余标签原样"
    assert "core:permanent" not in [t.strip()
                                    for t in _row(storage, "memory:frag:pinned")["tags"].split(",")]


def test_幂等双钉不重复(client, storage):
    k = "memory:frag:pinned"
    r1 = client.post(PIN_PATH.format(key=k), json={"pin": True, "confirm": True}, headers=AUTH)
    assert r1.status_code == 200
    assert r1.json()["tags"] == "core,shared,core:permanent", "已钉再钉 = ok 且不重复追加"
    assert _row(storage, k)["tags"] == "core,shared,core:permanent"


def test_双摘不炸(client, storage):
    k = "memory:frag:pin_me"
    r1 = client.post(PIN_PATH.format(key=k), json={"pin": False, "confirm": True}, headers=AUTH)
    r2 = client.post(PIN_PATH.format(key=k), json={"pin": False, "confirm": True}, headers=AUTH)
    assert r1.status_code == 200 and r2.status_code == 200, "未钉再摘 = ok，不 409 不炸"
    assert r2.json()["tags"] == "core,ops"
    assert _row(storage, k)["tags"] == "core,ops"


def test_缺confirm被拒(client, storage):
    r = client.post(PIN_PATH.format(key="memory:frag:pin_me"),
                    json={"pin": True}, headers=AUTH)
    assert r.status_code == 400
    assert r.json()["detail"]["error"] == "confirm_required"
    assert _row(storage, "memory:frag:pin_me")["tags"] == "core,ops", "拒绝 ⇒ 库里一字未动"


def test_不存在的key人话错(client, storage):
    r = client.post(PIN_PATH.format(key="memory:frag:ghost"),
                    json={"pin": True, "confirm": True}, headers=AUTH)
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert detail["error"] == "not_found"
    assert "记忆条目不存在" in detail["message"], "先存在性后判标（bba0564 口径），不给 ghost key 误报归属"


def test_content与rev逐字不变(client, storage):
    """钉住是治理动作里的最轻量级：只许动 tags，正文与版本号一格都不许碰。"""
    k = "memory:frag:pin_me"
    before = _row(storage, k)
    r = client.post(PIN_PATH.format(key=k), json={"pin": True, "confirm": True}, headers=AUTH)
    assert r.status_code == 200
    after = _row(storage, k)
    assert after["content"] == before["content"], "content 逐字不变"
    assert str(after.get("rev")) == str(before.get("rev")), "rev 不变（版本号只归 CAS）"
    assert after["created"] == before["created"], "created 不变"
    assert after["tags"] == "core,ops,core:permanent"
