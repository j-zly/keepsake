"""凭据身份源（2026-12-21）：注入臂身份只认 ks_credential 反查，profile 片段支持 per-profile 差异配置。

背景 bug：self-media profile（同机 Hermes 多路复用）的每轮自动注入读了主脑全局
config.json 的自报 `agent_id: main-brain / is_primary: true`，等于绕过凭据体系、
把主脑（primary=全库可见）的记忆喂给了子代理。修复=加 credential_file/credential_env
字段：sha256(凭据) 反查 ks_credential 得权威身份，覆盖自报；反查不中拒启动不静默回落。
"""
import json
from pathlib import Path

import pytest

from keepsake.adapters.hermes import provider as P


# ---------- _profile_fragment_paths ----------

def test_片段_独立进程无hermes安全空转(monkeypatch, tmp_path):
    def _boom():
        raise ImportError("no hermes here")
    import sys
    fake = type("m", (), {"get_hermes_home": staticmethod(_boom)})
    monkeypatch.setitem(sys.modules, "hermes_constants", fake)
    assert P._profile_fragment_paths() == []


def test_片段_发现profile目录下的config_keepsake_json(monkeypatch, tmp_path):
    frag = tmp_path / "config-keepsake.json"
    import sys
    fake = type("m", (), {"get_hermes_home": staticmethod(lambda: tmp_path)})
    monkeypatch.setitem(sys.modules, "hermes_constants", fake)
    assert P._profile_fragment_paths() == []          # 未落盘 → 不发明路径
    frag.write_text('{"credential_file": "x"}', encoding="utf-8")
    assert P._profile_fragment_paths() == [frag]      # 落盘 → 命中


# ---------- _resolve_credential_identity ----------

class _FakeCur:
    def __init__(self, row):
        self._row = row
    def execute(self, sql, params=None):
        self.sql, self.params = sql, params
        return self
    def fetchone(self):
        return self._row
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


class _FakeConn:
    def __init__(self, row):
        self.row = row
        self.closed = False
    def cursor(self):
        return _FakeCur(self.row)
    def close(self):
        self.closed = True


def _fake_psycopg(monkeypatch, row):
    made = {}
    def connect(**kw):
        made.update(kw)
        return _FakeConn(row)
    fake_mod = type("psycopg", (), {"connect": staticmethod(connect)})
    import sys
    monkeypatch.setitem(sys.modules, "psycopg", fake_mod)
    return made


PG = {"host": "h", "port": 5432, "user": "u", "password": "***", "dbname": "db"}


def test_反查_hit_且role转primary布尔(monkeypatch):
    made = _fake_psycopg(monkeypatch, ("zly-hermes", "sub"))
    assert P._resolve_credential_identity("ksk_abc", PG) == ("zly-hermes", False)
    assert made["host"] == "h" and made["dbname"] == "db"
    _fake_psycopg(monkeypatch, ("main-brain", "primary"))
    assert P._resolve_credential_identity("ksk_x", PG) == ("main-brain", True)


def test_反查_只认active行_吊销即raise(monkeypatch):
    _fake_psycopg(monkeypatch, None)  # SQL 已带 status='active' 条件，查不到=吊销/错钥
    with pytest.raises(ValueError, match="credential 无效"):
        P._resolve_credential_identity("ksk_dead", PG)


def test_反查_pg段不全_拒绝瞎连():
    with pytest.raises(ValueError, match="postgres 段不全"):
        P._resolve_credential_identity("ksk_x", {"user": "u"})


# ---------- _apply_credential_identity ----------

def test_应用_凭据覆盖自报字段(monkeypatch):
    monkeypatch.setenv("KEEPSAKE_CREDENTIAL", "ksk_real")
    monkeypatch.setattr(P, "_resolve_credential_identity", lambda c, pg: ("self-media", False))
    cfg = {"agent_id": "main-brain", "is_primary": True, "storage": {"postgres": PG}}
    P._apply_credential_identity(cfg, "main-brain")
    assert (cfg["agent_id"], cfg["is_primary"]) == ("self-media", False)


def test_应用_无凭据保持旧模式(monkeypatch):
    monkeypatch.delenv("KEEPSAKE_CREDENTIAL", raising=False)
    monkeypatch.delenv("KEEPSAKE_AGENT_ID", raising=False)
    cfg = {"agent_id": "main-brain", "is_primary": True}
    P._apply_credential_identity(cfg, "main-brain")   # 只告警不炸
    assert cfg["agent_id"] == "main-brain" and cfg["is_primary"] is True


def test_应用_credential_file读取与缺失报错(monkeypatch, tmp_path):
    f = tmp_path / "cred.pass"
    f.write_text("  ksk_from_file \n", encoding="utf-8")
    monkeypatch.delenv("KEEPSAKE_CREDENTIAL", raising=False)
    seen = []
    monkeypatch.setattr(P, "_resolve_credential_identity",
                        lambda c, pg: seen.append(c) or ("probe", True))
    cfg = {"agent_id": "", "credential_file": str(f), "storage": {"postgres": PG}}
    P._apply_credential_identity(cfg, "")
    assert seen == ["ksk_from_file"] and cfg["agent_id"] == "probe" and cfg["is_primary"] is True
    bad = {"credential_file": str(tmp_path / "nope.pass"), "storage": {}}
    with pytest.raises(ValueError, match="credential_file 读不到"):
        P._apply_credential_identity(bad, "")
