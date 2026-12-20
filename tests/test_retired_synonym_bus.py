"""同义词班车退役（2026-12-20，退役单 ks_synonym_retire）的拒收行为护栏。

背景：同义词班车实测零判别力（中文查询词元扩展净增 0、英文被共现垃圾词带偏），
生产侧已先行退役（cron 摘除 / ks_synonym 表清空 / 灌入脚本改只重建 jieba 词典）。
本文件钉死仓面退役的三道闸：

  1. **写面拒收**：三个后端（base / PG / SQLite）的 ``discover_synonyms`` 桩
     调用即抛 RuntimeError，消息点名「已退役」—— 不静默、不假装扫了 0 条；
  2. **注册面防复活**：``reconcile_register`` 遇到 func 指向
     ``keepsake.buses.synonyms`` ⇒ 拒登记并点名（模块本体已删，不许加回来）；
  3. **种子清单无 ks-synonyms**：内置班车表不再有这条车。

查询侧扩展（``_load_synonym_map`` / ``_expand_terms``）与
``generate_jieba_dict`` 不受影响（各有原用例钉着，本文件不重复）。
"""

from __future__ import annotations

import importlib

import pytest

from keepsake.core import bus
from keepsake.core.base import StorageBase
from keepsake.core.pg import PgStorage
from keepsake.core.sqlite import SqliteStorage

_RETIRED_MSG = "已退役"


# ---------------------------------------------------------------- 写面拒收

@pytest.mark.parametrize("cls", [StorageBase, PgStorage, SqliteStorage])
def test_discover_synonyms桩调用即抛已退役(cls):
    """写面拒收：三个同名桩调用即 RuntimeError，消息含「已退役」。

    桩不碰 self（不连库、不扫表）—— 退役后的调用必须**当场**得到点名，
    而不是一条「扫了 0 条」的假成功。
    """
    with pytest.raises(RuntimeError) as ei:
        cls.discover_synonyms(None)          # noqa: SLF001 — 桩不使用 self
    assert _RETIRED_MSG in str(ei.value), str(ei.value)
    assert "discover_synonyms" in str(ei.value), str(ei.value)


@pytest.mark.parametrize("cls", [PgStorage, SqliteStorage])
def test_discover_synonyms桩签名与接口一致(cls):
    """桩签名必须仍是 ``(rebuild=False)`` —— 接口契约（REQUIRED_METHODS 的
    签名对齐探针）不许因退役而漂。"""
    import inspect

    impl = inspect.signature(cls.discover_synonyms)
    declared = inspect.signature(StorageBase.discover_synonyms)
    assert list(impl.parameters)[1:] == list(declared.parameters)[1:]


# ---------------------------------------------------------------- 注册面防复活

def test_reconcile_register拒收synonyms班车的func():
    """func 字符串含 ``keepsake.buses.synonyms`` ⇒ 拒登记并点名「已退役」。

    模块本体（keepsake.buses.synonyms）已删 —— 不做这道闸，func 字符串会被
    当成「解析失败」回 400，值班的人看不出「这是退役车，别再试了」。
    """
    sch = object()               # 拒收发生在落地之前，调度器不会被碰到
    with pytest.raises(bus.JobSpecError) as ei:
        bus.reconcile_register(sch, {
            "id": "ks-synonyms",
            "name": "同义词总线",
            "schedule": "0 */8 * * *",
            "func": "keepsake.buses.synonyms:run",
            "timeout": 3600,
        })
    assert _RETIRED_MSG in str(ei.value), str(ei.value)
    assert "synonyms" in str(ei.value), str(ei.value)

    # 变体（模块内任意可调用名）同样拒收 —— 闸钉在 func 字符串的模块前缀上。
    for func in ("keepsake.buses.synonyms:run", "keepsake.buses.synonyms:whatever"):
        with pytest.raises(bus.JobSpecError) as ei:
            bus.reconcile_register(sch, {
                "id": "ks-synonyms", "schedule": "0 */8 * * *",
                "func": func, "timeout": 3600,
            })
        assert _RETIRED_MSG in str(ei.value), func


# ---------------------------------------------------------------- 种子清单

def test_种子清单无ks_synonyms():
    """内置班车表不再有 ks-synonyms 这条车，func 也不再指向 synonyms 模块。"""
    ids = {j["id"] for j in bus.BUS_JOBS}
    assert "ks-synonyms" not in ids, sorted(ids)
    for j in bus.BUS_JOBS:
        assert "keepsake.buses.synonyms" not in j.get("func", ""), j


def test_synonyms班车模块本体已删():
    """keepsake.buses.synonyms 必须 import 不动 —— 防止「删了壳留着芯」的半退役。"""
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("keepsake.buses.synonyms")
    import keepsake.buses as buses_pkg

    assert "synonyms" not in getattr(buses_pkg, "__all__", ())
