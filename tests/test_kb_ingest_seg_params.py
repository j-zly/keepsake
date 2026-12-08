"""灌入器探列参数的持久化回归（2026-12 kb_ingest_schema_kwarg_fix）。

`scripts/kb_ingest.py::ingest()` 曾把 `schema` 键塞进目标库连接参数字典，而
`_seg_names` 的**非 DSN 分支** `driver.connect(**params)` 会把字典当 libpq
连接选项展开 ⇒ `ProgrammingError: invalid connection option "schema"` ——
口令文件/分离参数模式下的灌入器探列阶段即崩（DSN 分支只取 `dsn` 不炸，
所以当时的隔离测试没逮到）。本文件钉死的是「schema 与连接参数**分家**」
不许再合流：

  1. 假 driver 用例（monkeypatch `_driver`，不碰库，任何环境都跑）：DSN 分支与
     分离参数分支各走一遍，`connect()` 收到的 kwargs 都**不含** `schema` 键、
     探列 SQL 的 schema 值正确传递 —— 这条是本雷的红绿锚，回退塞键必红；
  2. 真库用例（PG_ONLY）：分离参数（host/port/dbname/user/password 形态，
     无 `dsn` 键）连隔离 schema 的库，新形状库返回带 `chunk_seg` 的 names、
     老形状库（无 text_seg 列）返回摘键的 names。

**不连生产库**：真库用例只连 KEEPSAKE_PG_TEST_HOST（缺省 postgres.test.example，
运行前断言 host 精确等于白名单 —— 非生产、非 88）/ keepsake_test，读不到凭据
即 skip，与 tests/api/test_kb_crud.py 同款基建。
"""

from __future__ import annotations

import inspect
import os
import re
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Tuple

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kb_ingest  # noqa: E402
from keepsake.kb.ingest import DEFAULT_NAMES  # noqa: E402

ENV_PATH = Path.home() / ".keepsake_pg_test.env"
ALLOWED_HOST = os.environ.get("KEEPSAKE_PG_TEST_HOST", "postgres.test.example")
ALLOWED_DBNAME = "keepsake_test"


def _names() -> Dict[str, str]:
    """DEFAULT_NAMES 的可变副本（带 `chunk_seg` 键 —— 探列行为的输入形状）。"""
    return dict(DEFAULT_NAMES)


# ---------------------------------------------------------------- 假 driver 用例

class _FakeCursor:
    """只记 SQL 参数、按探到/没探到回 fetchone 的假游标。"""

    def __init__(self, exists: bool) -> None:
        self.exists = exists
        self.sql: List[str] = []
        self.args: List[Any] = []

    def execute(self, sql: str, args: Any = None) -> None:
        self.sql.append(sql)
        self.args.append(args)

    def fetchone(self) -> Tuple[int]:
        return (1 if self.exists else 0,)

    def __enter__(self) -> "_FakeCursor":
        return self

    def __exit__(self, *a: Any) -> bool:
        return False


class _FakeConn:
    """with 语义 + cursor() 的假连接。"""

    def __init__(self, cur: _FakeCursor) -> None:
        self.cur = cur

    def cursor(self) -> _FakeCursor:
        return self.cur

    def __enter__(self) -> "_FakeConn":
        return self

    def __exit__(self, *a: Any) -> bool:
        return False


class _FakeDriver:
    """记录 connect 实参的假驱动模块（替 psycopg）—— `kb_ingest._driver()` 的替身。"""

    def __init__(self, exists: bool = True) -> None:
        self.calls: List[Tuple[Tuple[Any, ...], Dict[str, Any]]] = []
        self.cur = _FakeCursor(exists)

    def connect(self, *args: Any, **kwargs: Any) -> _FakeConn:
        self.calls.append((args, kwargs))
        return _FakeConn(self.cur)


# 分离参数形态：`_dst_conn_params()` 口令文件分支的产物形状（无 dsn、无 schema 键）
_SEPARATE = {"host": "db.test.example", "port": "5432", "dbname": "keepsake",
             "user": "kbapp", "password": "pw-not-a-real-secret"}
_DSN = {"dsn": "host=db.test.example dbname=keepsake"}


def test_分离参数分支_connect收不到schema键(monkeypatch):
    """🔴 红绿锚（本雷主锚）：非 DSN 分支 `connect(**params)` 收到的 kwargs 里
    不许有 `schema` 键 —— 塞了就被当 libpq 连接选项展开，探列即崩。

    顺带钉死 kwargs 键集**恰好**是连接五件套：任何非连接选项的键混进
    `dsn_params` 都会在这里当场红。"""
    driver = _FakeDriver(exists=True)
    monkeypatch.setattr(kb_ingest, "_driver", lambda: driver)
    names = kb_ingest._seg_names(_SEPARATE, _names(), schema="ks_isolated")
    assert names == _names()                      # 探到 text_seg ⇒ 原样（含 chunk_seg）
    ((args, kwargs),) = driver.calls
    assert args == ()
    assert "schema" not in kwargs
    assert set(kwargs) == set(_SEPARATE), f"connect 收到了非连接参数的键: {set(kwargs)}"
    assert driver.cur.args[0] == ["ks_isolated", "chunks", "text_seg"]


def test_DSN分支_dsn原样传_kwargs不含schema键(monkeypatch):
    """DSN 分支：dsn 走位置参数、kwargs 只有 connect_timeout（与改前同款），
    探列 schema 用独立入参的值。探不到列 ⇒ 摘 `chunk_seg` 键（老库口径）。"""
    driver = _FakeDriver(exists=False)
    monkeypatch.setattr(kb_ingest, "_driver", lambda: driver)
    names = kb_ingest._seg_names(_DSN, _names(), schema="ks_isolated")
    assert "chunk_seg" not in names
    ((args, kwargs),) = driver.calls
    assert args == (_DSN["dsn"],)
    assert kwargs == {"connect_timeout": 30}
    assert "schema" not in kwargs
    assert driver.cur.args[0] == ["ks_isolated", "chunks", "text_seg"]


@pytest.mark.parametrize("schema, expect", [("", "public"), ("ks_iso", "ks_iso")])
def test_探列schema_缺省public_显式值直传(monkeypatch, schema, expect):
    """探列 schema 的兜底语义与改前一致：空串 ⇒ public，显式值原样进 SQL 参数。"""
    driver = _FakeDriver(exists=True)
    monkeypatch.setattr(kb_ingest, "_driver", lambda: driver)
    kb_ingest._seg_names(dict(_SEPARATE), _names(), schema=schema)
    assert driver.cur.args[0][0] == expect


def test_分离参数带options时_schema空串退search_path(monkeypatch):
    """连接 options 里给了 search_path 且未显式指定 schema ⇒ 探列用它
    （`_conn_schema` 的既有口径，一字未动）。"""
    driver = _FakeDriver(exists=True)
    monkeypatch.setattr(kb_ingest, "_driver", lambda: driver)
    params = {**_SEPARATE, "options": "-c search_path=ks_opt"}
    kb_ingest._seg_names(params, _names(), schema="")
    assert driver.cur.args[0][0] == "ks_opt"


def test_ingest_不再往连接参数字典塞schema键():
    """🔴 端到端锚的上半截：`ingest()` 源码不许再把 schema 塞进连接参数字典
    （下半截由上面的假 driver 行为锚钉住：塞了也传不进 connect）。
    `KB_PG_SCHEMA` 的读取必须还在 —— 探列 schema 的语义不变。"""
    src = inspect.getsource(kb_ingest.ingest)
    assert '["schema"]' not in src
    assert "KB_PG_SCHEMA" in src


def test_dst_conn_params_产物不含schema键(monkeypatch, tmp_path):
    """连接参数字典是 `connect(**)` 的展开面：除 dsn 分支外只许有连接五件套。"""
    monkeypatch.delenv("KB_PG_DSN", raising=False)
    monkeypatch.setenv("KB_PG_HOST", "db.test.example")
    monkeypatch.setenv("KB_PG_PASS_FILE", str(tmp_path / "absent.pass"))
    assert set(kb_ingest._dst_conn_params()) == {"host", "port", "dbname", "user"}


# ---------------------------------------------------------------- 真库用例（PG_ONLY）

def _read_dsn() -> str:
    if not ENV_PATH.exists():
        return ""
    m = re.search(r"KEEPSAKE_PG_DSN=(.*)", ENV_PATH.read_text(encoding="utf-8"))
    return m.group(1).strip().strip("\"'") if m else ""


#: 迁移**之后**的 chunks 形状（与 tests/api/test_kb_seg_recall.py::DDL_SEG 同款 +
#: 2026-12 S3 上线的 `embedding` 列 —— 只留 `_seg_names` 探列涉及的 chunks 表，
#: 它只读 information_schema）。S7 后 `_seg_names` 同时探 text_seg/embedding 两根。
DDL_SEG = (
    'CREATE SCHEMA "{s}"',
    'CREATE TABLE "{s}".chunks ('
    ' id bigserial PRIMARY KEY, document_id bigint NOT NULL, ord int NOT NULL,'
    ' text text NOT NULL, source_path text NOT NULL,'
    " tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', text)) STORED,"
    ' text_seg text,'
    " tsv_seg tsvector GENERATED ALWAYS AS"
    " (to_tsvector('simple', coalesce(text_seg, ''))) STORED,"
    ' embedding vector(1024))',
)

#: 迁移**之前**的老形状：无 text_seg / embedding 列 ⇒ 探列落空、names 摘两键。
DDL_LEGACY = (
    'CREATE SCHEMA "{s}"',
    'CREATE TABLE "{s}".chunks ('
    ' id bigserial PRIMARY KEY, document_id bigint NOT NULL, ord int NOT NULL,'
    ' text text NOT NULL, source_path text NOT NULL,'
    " tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', text)) STORED)",
)


@pytest.fixture(params=[(DDL_SEG, True), (DDL_LEGACY, False)],
                ids=["新形状", "老形状"])
def kb_env(request, monkeypatch, tmp_path) -> Iterator[SimpleNamespace]:
    """测试库 DSN **拆成分离参数**灌进 KB_PG_* env（口令走 tmp 口令文件）——
    正好压住 `_dst_conn_params()` 的口令文件分支 + `_seg_names` 非 DSN 分支。"""
    psycopg = pytest.importorskip("psycopg", reason="未装 psycopg")
    dsn = _read_dsn()
    info: Dict[str, str] = dict(psycopg.conninfo.conninfo_to_dict(dsn)) if dsn else {}
    host, dbname = info.get("host") or "", info.get("dbname") or ""
    # 🔴 运行前断言：host 必须精确等于白名单（非生产、非 88 节点），库是测试库
    if not dsn or host != ALLOWED_HOST or dbname != ALLOWED_DBNAME:
        pytest.skip(f"无测试库凭据或指向非 {ALLOWED_HOST}/{ALLOWED_DBNAME}，跳过 PG 真库")
    assert host != "88" and not host.isdigit()
    ddl, has_seg = request.param
    schema = f"ks_kb_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(dsn, autocommit=True, connect_timeout=30) as conn, \
            conn.cursor() as cur:
        for stmt in ddl:
            cur.execute(stmt.format(s=schema))
    pw_file = tmp_path / "kb_pgapp.pass"
    pw_file.write_text(info.get("password") or "", encoding="utf-8")
    monkeypatch.setenv("KB_PG_HOST", host)
    monkeypatch.setenv("KB_PG_PORT", str(info.get("port") or "5432"))
    monkeypatch.setenv("KB_PG_DBNAME", dbname)
    monkeypatch.setenv("KB_PG_USER", info.get("user") or "")
    monkeypatch.setenv("KB_PG_PASS_FILE", str(pw_file))
    monkeypatch.setenv("KB_PG_SCHEMA", schema)
    monkeypatch.delenv("KB_PG_DSN", raising=False)     # 分离参数分支的前提
    try:
        yield SimpleNamespace(dsn=dsn, schema=schema, has_seg=has_seg, psycopg=psycopg)
    finally:
        with psycopg.connect(dsn, autocommit=True, connect_timeout=30) as conn, \
                conn.cursor() as cur:
            cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_真库_分离参数探列_键随表形状(kb_env):
    """🔴 端到端（真库）：口令文件/分离参数形态走完 `_dst_conn_params →
    _seg_names` 全链不炸（本雷在真实驱动下的症状就是这里崩），
    names 的 `chunk_seg` 键跟表形状走：新形状带、老形状摘。"""
    params = kb_ingest._dst_conn_params()
    assert "dsn" not in params and "schema" not in params
    # 与 ingest() 的调用形态一致：探列 schema 从 KB_PG_SCHEMA 环境变量取
    names = kb_ingest._seg_names(params, _names(),
                                 schema=os.environ.get("KB_PG_SCHEMA", ""))
    if kb_env.has_seg:
        assert names["chunk_seg"] == "text_seg"
        assert names["chunk_emb"] == "embedding"      # S7：两根同探同保留
        assert set(names) == set(DEFAULT_NAMES)
    else:
        assert "chunk_seg" not in names
        assert "chunk_emb" not in names               # 老库两键都摘
        assert set(names) == set(DEFAULT_NAMES) - {"chunk_seg", "chunk_emb"}
