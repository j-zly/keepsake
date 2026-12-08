"""灌入器接通 embedder 的定向回归（2026-12 kb_ingest_embedder_wire）。

每日 05:00 技能灌入走 `scripts/kb_ingest.py`，改前只探 `text_seg` 列、从不传
`embedder` ⇒ 新灌文档永远缺向量，语义路对它们失明。本文件钉死接线后的四态：

  ① embedding 列在 + embedder 健康 ⇒ chunks INSERT 列清单含 embedding、
     值 = embedder 返回的向量（同事务写向量）；
  ② 列在但 `kb_embedder()` 抛 ⇒ **fail-open**：INSERT 不含 embedding 列
     （与改前逐字同形）、灌入成功、有 WARN 一行；
  ③ embedding 列不在（老库）⇒ names 摘 `chunk_emb` 键、不 import embedder
     构造源、INSERT 不含 embedding 列；
  ④ 单块 embed 抛 ⇒ 该行 embedding 写 NULL、其余行有值、整批完成
     （replace_chunks 的单块 fail-open，库件既有行为）。

全部走假 driver（monkeypatch `kb_ingest._driver`，src/dst/探列三条连接都替掉），
不碰库、不碰真 embedder（`keepsake.kb.service.kb_embedder` 被 monkeypatch ——
构造源唯一性由 service 侧测试钉，这里只钉「CLI 只取不造」的接线与 fail-open）。
"""

from __future__ import annotations

import argparse
import inspect
import logging
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kb_ingest  # noqa: E402
from keepsake.kb.ingest import DEFAULT_NAMES  # noqa: E402
from keepsake.kb import service as kb_service  # noqa: E402


def _args(dry: bool = True) -> argparse.Namespace:
    return argparse.Namespace(schema="public", dry=dry)


#: 源库一行 skill_docs：两段标题正文 ⇒ 切两块（④ 需要多块）。
BODY = {"files": {"SKILL.md": "## A\nalpha 正文\n\n## B\nbeta 正文"}}
SRC_ROWS = [("node1", "skillA", "main", "sha1", BODY)]


def _chunks_inserts(cur: Any) -> List[Tuple[str, Tuple[Any, ...]]]:
    """dst 游标里 chunks INSERT 的 (sql, args) 对（按执行序）。"""
    return [(sql, args) for sql, args in zip(cur.sql, cur.args)
            if re.match(r"INSERT INTO public\.chunks\(", sql)]


def _cols(sql: str) -> List[str]:
    """INSERT 语句的列清单（`INSERT INTO t(a, b) VALUES` 括号段）。"""
    return [c.strip() for c in sql.split("(", 1)[1].split(")", 1)[0].split(",")]


def _route(sql: str) -> Tuple[str, Any]:
    """按 SQL 子串路由假结果：src 全量 / 死文档 / db 汇总 / RETURNING / 幂等探查。"""
    if "FROM skill_docs" in sql:
        return ("fetchall", SRC_ROWS)
    if "meta->>'node'" in sql:                      # find_dead_docs
        return ("fetchall", [])
    if "GROUP BY" in sql:                           # db 汇总
        return ("fetchall", [])
    if "RETURNING" in sql:                          # documents INSERT
        return ("fetchone", (1,))
    if "COUNT(*)" in sql:                           # chunks 计数（unchanged 路径）
        return ("fetchone", (0,))
    return ("fetchone", None)                       # documents 幂等探查 ⇒ added


class _RouteCursor:
    """dst 游标替身：记 sql/args，fetchone/fetchall 按 `_route` 现算。"""

    def __init__(self) -> None:
        self.sql: List[str] = []
        self.args: List[Any] = []

    def execute(self, sql: str, args: Any = None) -> None:
        self.sql.append(sql)
        self.args.append(args)

    def fetchone(self) -> Any:
        kind, val = _route(self.sql[-1])
        return val if kind == "fetchone" else None

    def fetchall(self) -> Any:
        kind, val = _route(self.sql[-1])
        return val if kind == "fetchall" else []

    def __enter__(self) -> "_RouteCursor":
        return self

    def __exit__(self, *a: Any) -> bool:
        return False


class _ProbeCursor:
    """探列游标替身：information_schema 查询按列名（args[2]）回在/不在。"""

    def __init__(self, emb_exists: bool) -> None:
        self.emb_exists = emb_exists
        self.sql: List[str] = []
        self.args: List[Any] = []

    def execute(self, sql: str, args: Any = None) -> None:
        self.sql.append(sql)
        self.args.append(args)

    def fetchone(self) -> Tuple[int]:
        col = self.args[-1][2]
        return (1,) if (col == "text_seg" or (col == "embedding" and self.emb_exists)) \
            else (0,)

    def __enter__(self) -> "_ProbeCursor":
        return self

    def __exit__(self, *a: Any) -> bool:
        return False


class _Conn:
    """with 语义 + cursor() 的假连接（psycopg2 形状：`with conn` 回自身）。"""

    def __init__(self, cur: Any) -> None:
        self.cur = cur

    def cursor(self) -> Any:
        return self.cur

    def rollback(self) -> None:
        pass

    def commit(self) -> None:
        pass

    def __enter__(self) -> "_Conn":
        return self

    def __exit__(self, *a: Any) -> bool:
        return False


class _Driver:
    """按调用序回 [src, dst, probe] 三条连接的假驱动（`kb_ingest._driver` 替身）。"""

    def __init__(self, emb_exists: bool) -> None:
        self.calls: List[Tuple[Tuple[Any, ...], Dict[str, Any]]] = []
        self.src_cur = _RouteCursor()
        self.dst_cur = _RouteCursor()
        self.probe_cur = _ProbeCursor(emb_exists)

    def connect(self, *args: Any, **kwargs: Any) -> _Conn:
        self.calls.append((args, kwargs))
        cur = [self.src_cur, self.dst_cur, self.probe_cur][len(self.calls) - 1]
        return _Conn(cur)


class _Emb:
    """假 embedder：按调用序回预置值/抛预置异常（`kb_embedder()` 的返回替身）。"""

    def __init__(self, script: List[Any]) -> None:
        self.script = list(script)
        self.calls: List[str] = []

    def get_embedding(self, text: str) -> Optional[List[float]]:
        self.calls.append(text)
        step = self.script.pop(0) if self.script else [1.0, 2.0]
        if isinstance(step, Exception):
            raise step
        return step


def _patch_kb_embedder(monkeypatch, value: Any) -> List[int]:
    """monkeypatch `kb_service.kb_embedder`（CLI 延迟 import 的构造源），回调用计数。"""
    count = [0]

    def _fake():
        count[0] += 1
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(kb_service, "kb_embedder", _fake)
    return count


def _run_ingest(monkeypatch, *, emb_exists: bool,
                kb_embedder_value: Any = None) -> Tuple[Dict[str, Any], _Driver, List[int]]:
    """把 env/驱动/构造源全部替掉后跑 `ingest()`，回 (stats, driver, kb_embedder 调用数)。"""
    driver = _Driver(emb_exists)
    monkeypatch.setattr(kb_ingest, "_driver", lambda: driver)
    monkeypatch.setenv("KB_SRC_DSN", "host=src.test dbname=src")
    monkeypatch.setenv("KB_PG_DSN", "host=dst.test dbname=keepsake")
    count = _patch_kb_embedder(monkeypatch, kb_embedder_value)
    stats = kb_ingest.ingest(_args())
    return stats, driver, count


# ---------------------------------------------------------------- 四态（G1）

def test_态1_列在embedder健康_INSERT含embedding且值同embedder返回(monkeypatch):
    """G1-态1：embedding 列在 + embedder 健康 ⇒ chunks INSERT 列清单含 embedding、
    值 = fake embedder 返回的向量字面量（同事务写向量）。"""
    stats, driver, count = _run_ingest(
        monkeypatch, emb_exists=True, kb_embedder_value=_Emb([[1.0, 2.0], [3.0, 4.0]]))
    assert count == [1]                              # 构造源恰好取用一次
    ins = _chunks_inserts(driver.dst_cur)
    assert len(ins) == 2                             # 两块都带向量
    for sql, args in ins:
        cols = _cols(sql)
        assert cols == ["document_id", "ord", "text", "source_path",
                        "text_seg", "embedding"]
        assert cols[-1] == "embedding"
    assert ins[0][1][-1] == "[1.0,2.0]"              # _vector_literal 口径
    assert ins[1][1][-1] == "[3.0,4.0]"
    assert stats["added"] == 1 and stats["files"] == 1


def test_态2_构造源抛_failopen_不含embedding列_灌入成功_有WARN(monkeypatch, caplog):
    """G1-态2：列在但 `kb_embedder()` 抛 ⇒ WARN 一行 + embedder=None 继续，
    chunks INSERT **不含** embedding 列（与改前逐字同形：v3 四列 + text_seg）。"""
    with caplog.at_level(logging.WARNING):
        stats, driver, count = _run_ingest(
            monkeypatch, emb_exists=True, kb_embedder_value=RuntimeError("无 key 文件"))
    ins = _chunks_inserts(driver.dst_cur)
    assert len(ins) == 2
    for sql, _args in ins:
        assert "embedding" not in _cols(sql)         # 与改前同形（5 列，含 text_seg）
    assert stats["added"] == 1 and stats["files"] == 1   # 灌入成功
    assert any("embedder" in r.message for r in caplog.records)   # WARN 一行


def test_态3_列不在_摘键不写_不碰构造源(monkeypatch):
    """G1-态3：embedding 列不在（老库）⇒ 摘 `chunk_emb` 键、不 import 构造源
    （kb_embedder 调用数 0）、INSERT 与改前同形。"""
    stats, driver, count = _run_ingest(
        monkeypatch, emb_exists=False, kb_embedder_value=_Emb([]))
    assert count == [0]                              # 没碰 embedder 构造源
    ins = _chunks_inserts(driver.dst_cur)
    assert len(ins) == 2
    for sql, _args in ins:
        assert "embedding" not in _cols(sql)
        assert "text_seg" in _cols(sql)              # text_seg 照探照写
    assert stats["added"] == 1


def test_态4_单块embed抛_该行NULL其余有值整批完成(monkeypatch, caplog):
    """G1-态4：单块 embed 抛 ⇒ 该行 embedding 写 NULL（`%s::vector` 收 None）、
    其余行有值、整批完成 —— replace_chunks 既有单块 fail-open（库件行为）。"""
    with caplog.at_level(logging.WARNING):
        stats, driver, count = _run_ingest(
            monkeypatch, emb_exists=True,
            kb_embedder_value=_Emb([[1.0, 2.0], RuntimeError("超时"), [3.0, 4.0]]))
    ins = _chunks_inserts(driver.dst_cur)
    assert len(ins) == 2                             # fake 源只切两块 ⇒ 第三步用不上
    vals = [args[-1] for _sql, args in ins]
    assert vals == ["[1.0,2.0]", None]               # 好块有值、坏块 NULL
    assert stats["added"] == 1                       # 整批完成
    assert any("chunk embedding 失败" in r.message for r in caplog.records)


# ---------------------------------------------------------------- 探列直测（单点、一次连接探两根）

def test_探列_一次连接探两根_键随列在否(monkeypatch):
    """`_seg_names` 直测：**一次连接**探两根列（driver.calls 恰 1 条）；
    两列都在 ⇒ names 全保留；embedding 不在 ⇒ 只摘 chunk_emb、chunk_seg 留。"""
    class _ProbeDriver:
        """只有探列一条连接的假驱动：记录每次探列的列名（args[2]）。"""

        def __init__(self, emb_exists: bool) -> None:
            self.calls: List[Any] = []
            self.probed: List[str] = []
            self.emb_exists = emb_exists

        def connect(self, *args: Any, **kwargs: Any) -> Any:
            self.calls.append(args)
            outer = self

            class _Cur:
                def execute(self, sql: str, a: Any = None) -> None:
                    outer.probed.append(a[2])

                def fetchone(self) -> Tuple[int]:
                    return (1,) if (outer.probed[-1] == "text_seg" or outer.emb_exists) \
                        else (0,)

                def __enter__(self) -> "_Cur":
                    return self

                def __exit__(self, *a: Any) -> bool:
                    return False

            class _C:
                def __enter__(self) -> "_C":
                    return self

                def __exit__(self, *a: Any) -> bool:
                    return False

                def cursor(self) -> "_Cur":
                    return _Cur()

            return _C()

    driver = _ProbeDriver(emb_exists=True)
    monkeypatch.setattr(kb_ingest, "_driver", lambda: driver)
    names = kb_ingest._seg_names({"dsn": "host=dst.test"}, dict(DEFAULT_NAMES),
                                 schema="ks_iso")
    assert len(driver.calls) == 1                    # 探测单点：一次连接
    assert driver.probed == ["text_seg", "embedding"]  # 两根都探了
    assert set(names) == set(DEFAULT_NAMES)
    driver2 = _ProbeDriver(emb_exists=False)
    monkeypatch.setattr(kb_ingest, "_driver", lambda: driver2)
    names2 = kb_ingest._seg_names({"dsn": "host=dst.test"}, dict(DEFAULT_NAMES),
                                  schema="ks_iso")
    assert "chunk_emb" not in names2 and "chunk_seg" in names2


def test_接线只取构造源_不新造(monkeypatch):
    """🔴 红绿锚：`ingest()` 里 embedder 必须来自 `kb_service.kb_embedder`
    （唯一构造源）—— 源码不许出现第二份构造（new/build 字样），且实参挂在
    `upsert_document(embedder=...)` 上。摘掉该实参 ⇒ 用例①真红（G2）。"""
    src = inspect.getsource(kb_ingest.ingest)
    assert "from keepsake.kb.service import kb_embedder" in src
    assert "embedder=embedder" in src                # 实参已接线
