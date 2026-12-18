"""MCP 工具线程化包装（`_threaded`）的定向测试。

背景：mcp SDK 1.30 对同步处理器是 `return fn(**arguments)` 内联执行 ——
工具里的同步网络往返把事件循环卡成串行排队（并发 30 时延迟线性堆积）。
修法是在注册面把同步处理器包成「工作线程执行」（`anyio.to_thread.run_sync`），
工具本体逻辑一字不动。

三件事：

1. **并发证据（红相自证）**：观测用同步函数记录「在飞峰值」——
   不包装直接在事件循环里跑是串行（峰值 == 1），`_threaded` 包装后经
   task group 并发 8 个应跑到工作线程（峰值 >= 6）；
2. **schema 不回归**：func_metadata 靠类型提示与 `inspect.signature` 解析
   生成参数 schema —— 包装前后对真实 `memory_search` 解析出的参数名集合
   与必填集合必须逐字相等；
3. **池常量**：配套把 PG 连接池上限提到 24（8 → 24），支撑并发线程借连接。

全程 hermetic：不连任何网络 / PG / 生产库，只用内存桩。
"""

from __future__ import annotations

import time
from typing import Any, Dict

import anyio

from mcp.server.fastmcp.utilities.func_metadata import func_metadata

from keepsake.core import pg
from keepsake.mcp_server.tools import _threaded, memory_search


# --------------------------------------------------------------------------
# 1. 并发证据（含红相：不包就是串行）
# --------------------------------------------------------------------------

class _Flight:
    """在飞计数器：入口 +1、出口 -1、记录峰值。"""

    def __init__(self) -> None:
        self.in_flight = 0
        self.peak = 0

    def enter(self) -> None:
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)

    def exit(self) -> None:
        self.in_flight -= 1


def _observed(flight: _Flight) -> Any:
    """观测用同步工具处理器：卡 0.2 秒（模拟一次同步网络往返）。"""
    def observe() -> Dict[str, Any]:
        flight.enter()
        try:
            time.sleep(0.2)
            return {"ok": True}
        finally:
            flight.exit()

    return observe


def _run_concurrently(fn: Any, n: int) -> None:
    """经 anyio task group 并发跑 n 个协程函数 `fn`。"""
    async def main() -> None:
        async with anyio.create_task_group() as tg:
            for _ in range(n):
                tg.start_soon(fn)

    anyio.run(main)


def test_threaded_wrapped_runs_concurrently() -> None:
    # 包装侧：8 个 0.2s 的同步阻塞若并发跑在线程池上，峰值应远超 1
    flight = _Flight()
    wrapped = _threaded(_observed(flight))
    _run_concurrently(wrapped, 8)
    assert flight.peak >= 6, f"wrapped peak={flight.peak}（疑似仍在事件循环内联串行）"

    # 红相自证（同用例）：未包装原函数在事件循环里只能内联串行 —— 峰值 == 1
    plain = _Flight()
    observed = _observed(plain)

    async def call_inline() -> None:
        observed()

    async def main() -> None:
        async with anyio.create_task_group() as tg:
            for _ in range(8):
                tg.start_soon(call_inline)

    anyio.run(main)
    assert plain.peak == 1, f"unwrapped peak={plain.peak}（同步函数居然并发了？）"


# --------------------------------------------------------------------------
# 2. schema 不回归（func_metadata 解析结果逐字相等）
# --------------------------------------------------------------------------

def _schema_of(fn: Any) -> Any:
    schema = func_metadata(fn).arg_model.model_json_schema()
    return set(schema.get("properties", {})), set(schema.get("required", []))


def test_threaded_preserves_tool_schema() -> None:
    before = _schema_of(memory_search)
    after = _schema_of(_threaded(memory_search))
    prop_names, required = after
    assert prop_names == before[0], "包装后参数名集合变了（schema 面回归）"
    assert required == before[1], "包装后必填集合变了（schema 面回归）"
    # 且解析出的是真实 memory_search 的参数面（非空、含 query）
    assert "query" in prop_names
    assert "query" in required


# --------------------------------------------------------------------------
# 3. 池常量
# --------------------------------------------------------------------------

def test_pool_max_size_raised_to_24() -> None:
    assert pg.POOL_MAX_SIZE == 24
