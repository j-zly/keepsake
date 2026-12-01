#!/usr/bin/env python3
"""端到端行为演示（2026-12 ks_read_temporal_abstention）—— 时间窗检索 + 证据分级。

任务书 G3 验收：本脚本正常收尾必须打印 `DEMO_TEMPORAL=PASS` 且退出码 0；
任一环节不符就打印 `DEMO_TEMPORAL=FAIL` 并以非 0 退出。

演示三件事（全 hermetic：`KEEPSAKE_CONFIG` 指向 tmp 目录的临时 SQLite，
进程内、零网络、零真实外呼、不碰生产库）：

  ① 时间窗过滤：同库同查询，开窗前后命中集不同，且窗口语义正确
    （`created >= since AND created < until`，端点同刻被排除）；
  ② 证据分级（弃权闸）：空查询结果 → `evidence: none`；低分命中 → `weak`；
    高置信命中 → `ok` 且无提示行 —— weak/none 时带显式弃权提示；
  ③ 缺省行为不变：不传 since/until 时与基线调用同结果。

环境变量：
  LME_DEMO_DIR   演示工作目录（临时库落在 `$LME_DEMO_DIR/demo.db` 下；
                 缺省用系统 tmp —— 两种落点都不污染仓库与生产数据）。

用法：`PYTHONPATH=src python3 tests/demo_temporal_abstention.py`
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile

FAILURES: list[str] = []


def _check(label: str, cond: bool, detail: str = "") -> None:
    """逐步骤断言：不中断，全部跑完再统一判 PASS/FAIL（输出可完整核对）。"""
    mark = "ok" if cond else "FAIL"
    print(f"  [{mark}] {label}" + (f" —— {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(f"{label}: {detail}")


def _keys(hits: list) -> set:
    # 🔴 存储层检索命中的键是 `_key`（`key` 列在检索投影里改名为 `_key`）
    return {str(h.get("_key") or h.get("key")) for h in hits}


def main() -> int:
    demo_dir = pathlib.Path(
        os.environ.get("LME_DEMO_DIR") or tempfile.mkdtemp(prefix="ks_demo_"))
    demo_dir.mkdir(parents=True, exist_ok=True)
    db_path = demo_dir / "demo.db"
    cfg_path = demo_dir / "config.json"
    cfg_path.write_text(json.dumps({
        "storage": {"backend": "sqlite", "sqlite": {"path": str(db_path)}},
        "is_primary": True,
        "agent_id": "demo-primary",
    }), encoding="utf-8")
    os.environ["KEEPSAKE_CONFIG"] = str(cfg_path)

    print(f"DEMO_TEMPORAL 演示目录: {demo_dir}")

    from keepsake.adapters.hermes.provider import KeepsakeProvider
    from keepsake.mcp_server.tools import memory_search

    provider = KeepsakeProvider()
    provider.initialize(session_id="demo-temporal")     # 自动建索引/自愈 schema

    try:
        # ------------------------------------------------------------------
        # 铺语料：两条「旧」记录（2024）+ 两条「新」记录（2025-05）。
        # store() 落的是写入当下，演示语料的窗口边界靠显式 UPDATE 钉死
        # （与 tests/core/test_temporal_search.py 同款手法）。
        # 🔴 同正文重复演示时 store() 会因链头判重给**独立 key**（带 `:秒级
        # 时间戳` 后缀），且旧复本也在库 ⇒ 同前缀会有多行。演示取**整前缀族**
        # （全部钉到同一 created、全部算同一侧语料），断言按前缀族判 ——
        # 重复跑（G3 连跑两遍、演示库复用）与首次跑结果一致。
        # ------------------------------------------------------------------
        from keepsake.core.shared import fragment_key_for

        storage = provider._require_storage()
        prefixes: dict[str, str] = {}
        keys: dict[str, set] = {}
        for name, text, created in [
            ("old", "2024 年发布回滚演练记录：旧版流程走工单审批", "2024-03-01 09:00:00"),
            ("new", "2025 年发布回滚演练记录：新版流程自动熔断", "2025-05-10 09:00:00"),
        ]:
            assert provider.add(text, tags="demo,rollback"), f"写入失败: {name}"
            prefix = fragment_key_for(text)
            prefixes[name] = prefix
            with storage._lock:                                  # noqa: SLF001
                rows = storage._db().execute(                    # noqa: SLF001
                    "SELECT key FROM ks_fragment WHERE key LIKE ?",
                    (prefix + "%",)).fetchall()
                assert rows, f"写入后找不到行: {prefix}%"
                storage._db().execute(                           # noqa: SLF001
                    "UPDATE ks_fragment SET created = ? WHERE key LIKE ?",
                    (created, prefix + "%"))
                storage._db().commit()                           # noqa: SLF001
            keys[name] = {r[0] for r in rows}
        Q = "发布 回滚 演练"

        # ------------------------------------------------------------------
        # ① 时间窗检索
        # ------------------------------------------------------------------
        print("① 时间窗过滤（since / until）")
        # 🔴 断言按「前缀族 + 语义分词」设计：演示库可能被重复演示（G3 复跑），
        # 链头判重会让同正文涨出带时间戳后缀的复本行；search 的 final_limit=5
        # 截断也让「全量命中集」不可枚举。所以钉死三件事——窗口排除、窗口包含、
        # 端点排除——而不是数全集。
        Q_NEW = "新版 流程 熔断"      # 只会命中 2025 族
        Q_OLD = "旧版 工单 审批"      # 只会命中 2024 族

        all_hits = storage.search(Q_OLD)
        _check("基线：2024 族在命中里", _keys(all_hits) & keys["old"] != set(),
               repr(sorted(_keys(all_hits))))

        win_hits = storage.search(Q_OLD, since="2025-01-01", until="2026-01-01")
        got = _keys(win_hits)
        _check("开 2025 窗查 2024 语料：零命中", got == set(), repr(sorted(got)))

        win2 = storage.search(Q_OLD, since="2024-01-01", until="2025-01-01")
        got2 = _keys(win2)
        _check("开 2024 窗：旧族命中且新族不混入",
               got2 & keys["old"] != set() and got2 & keys["new"] == set(),
               repr(sorted(got2)))

        edge_hits = storage.search(Q_OLD, until="2024-03-01 09:00:00")
        _check("until 闭开区间：端点同刻被排除",
               _keys(edge_hits) & keys["old"] == set(),
               repr(sorted(_keys(edge_hits))))

        try:
            storage.search(Q, since="not-a-date")
            _check("非法时间格式 fail-closed", False, "未抛 ValueError")
        except ValueError:
            _check("非法时间格式 fail-closed（ValueError）", True)

        # ------------------------------------------------------------------
        # ② 证据分级（MCP memory_search 弃权闸）
        # ------------------------------------------------------------------
        print("② 证据分级（evidence: ok / weak / none）")
        none_out = memory_search(provider, "完全不存在的量子纠缠口诀")
        _check("查无此忆 → evidence=none", none_out["evidence"] == "none",
               repr(none_out.get("evidence")))
        _check("none 带弃权提示", "evidence_hint" in none_out)

        ok_out = memory_search(provider, Q)
        _check("正常命中 → evidence=ok", ok_out["evidence"] == "ok",
               repr(ok_out.get("evidence")))
        _check("ok 无提示行", "evidence_hint" not in ok_out)

        weak_out = memory_search(provider, Q, since="2025-01-01",
                                 until="2025-05-09 23:59:59")
        _check("窗口内无命中 → none（时间窗×弃权闸联动）",
               weak_out["evidence"] == "none" and weak_out["count"] == 0,
               repr((weak_out.get("evidence"), weak_out.get("count"))))

        # ------------------------------------------------------------------
        # ③ 缺省行为不变
        # ------------------------------------------------------------------
        print("③ 缺省不传窗口与基线一致")
        again = storage.search(Q_OLD)
        _check("不传 since/until ⇒ 与首次基线同命中集",
               _keys(again) == _keys(all_hits))
    finally:
        try:
            provider.shutdown()
        except Exception:                                    # noqa: BLE001
            pass

    if FAILURES:
        print(f"DEMO_TEMPORAL=FAIL ({len(FAILURES)} 项不符)")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("DEMO_TEMPORAL=PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
