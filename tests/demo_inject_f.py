#!/usr/bin/env python3
"""端到端行为演示（2026-12 ks_inject_f_wire）—— F 形态热注入装法。

任务书 G3 验收：本脚本正常收尾必须打印 `DEMO_INJECT_F=PASS` 且退出码 0；
任一环节不符就打印 `DEMO_INJECT_F=FAIL` 并以非 0 退出。

演示四件事（全 hermetic：假 storage 回放固定片段集，进程内、零网络、
零 LLM、不碰生产库）：

  ① 关态（缺省）与基线一致：search 不带 limit kw（假存储签名即锁）、
    输出与旧路径串对串相同 —— 「字面同路」的演示面；
  ② 开态跨会话条目齐全：4 条证据散在 2 个会话 + 若干单条，k=10 时
    关态装不下第二会话的证据、开态装齐；
  ③ 开态渲染格式不变：`<keepsake>` 段落结构一字不动，只改条目集合；
  ④ 写侧 sess 标签：有 session_id 的回合条目带 `sess:<id>`、无则不带；
    存量无标签条目在开态自动退化伪组（平铺序），无害。

环境变量：
  LME_DEMO_DIR   临时目录落点（缺省系统 tmp；不污染仓库与生产数据）。

用法：`PYTHONPATH=src python3 tests/demo_inject_f.py`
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


def _body(text: str) -> list[str]:
    """注入文本里的条目行（`[n] content`）。"""
    return [l for l in text.splitlines() if l.startswith("[")]


class FakeStorage:
    """回放固定片段集的假存储。

    🔴 `search` 没有 `limit` 形参（与真实 StorageBase 契约一致）：关态
    prefetch 若带了 limit kw，这里直接 TypeError —— 演示本身就是
    「字面同路」的机械证明。开态演示走 `_final_limit` 腿等价的替身类。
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
    """带 `limit` 形参的假存储（放大池第 1 腿：签名探测命中）。"""

    def search(self, query, tag_filter="", limit=None):   # noqa: A002 —— 桩语义
        call = {"query": query, "tag_filter": tag_filter}
        if limit is not None:
            call["limit"] = limit
        self.calls.append(call)
        return list(self._frags)


class TagRecorder:
    """记录 store() 调用的假存储（写侧演示）。"""

    def __init__(self):
        self.stored: list = []

    def store(self, text, tags="", category="", source="", fragment_type=""):
        self.stored.append({"text": text, "tags": tags})
        return True

    def fragment_exists(self, key):
        return False

    def search(self, query, tag_filter="", **kwargs):
        return []


def mk(key, tags="shared", created="", content=None):
    return {"_key": key, "tags": tags, "created": created,
            "content": content or key}


def build_provider(storage, cfg_path) -> object:
    """构造只挂 storage 的 provider（跳过 initialize，形态同既有测试）。"""
    from keepsake.adapters.hermes.provider import KeepsakeProvider

    p = object.__new__(KeepsakeProvider)
    p._config, p._storage, p._tag_filter = {}, storage, ""
    p._is_primary = True
    p._exclude_tags = ()
    p._agent_id = "demo-agent"
    p._keepsake_messaging = None
    p._skip_min_length = 2
    p._skip_patterns = set()
    p._role_cache = None
    return p


def main() -> int:
    demo_dir = pathlib.Path(
        os.environ.get("LME_DEMO_DIR") or tempfile.mkdtemp(prefix="ks_injectf_"))
    demo_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = demo_dir / "config.json"

    from keepsake.adapters.hermes import provider as prov_mod

    print(f"DEMO_INJECT_F 演示目录: {demo_dir}")

    # ------------------------------------------------------------------
    # 语料：4 条证据散在 2 个会话（s1/s2 各 2 条）+ 6 条无标签单条
    # （伪组）。会话条目按 created 升序（组内时序）。
    # ------------------------------------------------------------------
    frags = [
        mk("e1", "sess:s1,shared", "2026-06-01T09:00:00.000000+00:00",
           content="部署评审定在周五，蓝绿双网关"),
        mk("e2", "sess:s1,shared", "2026-06-02T09:00:00.000000+00:00",
           content="部署回滚预案先冻结数据库版本"),
        mk("e3", "sess:s2,shared", "2026-06-03T09:00:00.000000+00:00",
           content="部署窗口避开月末对账高峰"),
        mk("e4", "sess:s2,shared", "2026-06-04T09:00:00.000000+00:00",
           content="部署灰度比例从百分之五起步"),
    ]
    for i in range(6):
        frags.append(mk(f"m{i}", "shared", f"2026-06-05T1{i}:00:00.000000+00:00",
                        content=f"部署闲谈填充{i} 无关叙述行"))

    print("① 关态（缺省）与基线一致")
    cfg_path.write_text("{}", encoding="utf-8")
    prov_mod.config_path = lambda: cfg_path
    prov_mod.invalidate_injection_cache()
    fs = FakeStorage(frags)
    p = build_provider(fs, cfg_path)

    out_off = p.prefetch("部署")
    _check("关态 search 无 limit kw（字面同路的机械锁）",
           fs.calls[-1] == {"query": "部署", "tag_filter": ""},
           repr(fs.calls[-1]))
    _check("关态输出与旧路径串对串一致",
           _body(out_off) == [f"[{i+1}] {f['content']}" for i, f in enumerate(frags)],
           repr(_body(out_off)[:3]))

    print("② 开态跨会话条目齐全")
    cfg = {"injection": {"enabled": True, "pool": 30, "k_limit": 10}}
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    prov_mod.invalidate_injection_cache()          # mtime 热生效 + 同尺寸改值兜底
    fs2 = FakePoolStorage(frags)
    p2 = build_provider(fs2, cfg_path)
    out_on = p2.prefetch("部署")
    keys_on = [l.split("] ")[1] for l in _body(out_on)]
    _check("开态放大池生效（search 带 limit=30）",
           fs2.calls[-1].get("limit") == 30, repr(fs2.calls[-1]))
    _check("开态截到 k_limit=10 条", len(keys_on) == 10, repr(len(keys_on)))
    evidence = {"部署评审定在周五，蓝绿双网关", "部署回滚预案先冻结数据库版本",
                "部署窗口避开月末对账高峰", "部署灰度比例从百分之五起步"}
    _check("4 条证据全部入窗（跨会话齐全）",
           evidence <= set(keys_on), repr(sorted(evidence - set(keys_on))))

    print("③ 开态渲染格式不变")
    _check("开态保留 <keepsake> 段落结构",
           out_on.startswith("<keepsake>") and out_on.rstrip().endswith("</keepsake>"))
    _check("条目行格式与关态同构",
           all(l.startswith("[") and "] " in l for l in _body(out_on)))
    _check("关态同样保留段落结构（基线）",
           out_off.startswith("<keepsake>") and out_off.rstrip().endswith("</keepsake>"))

    print("④ 写侧 sess 标签 + 存量退化")
    rec = TagRecorder()
    p3 = build_provider(rec, cfg_path)
    p3._pipeline = None
    p3._gate_cfg = {"enabled": True, "max_len": 2000}
    p3.sync_turn("部署评审会议定在周五下午三点", "好", session_id="conv-77")
    p3.sync_turn("无会话的孤立记忆条目内容", "好")
    _check("有 session_id 的回合条目带 sess: 标签",
           rec.stored and "sess:conv-77" in rec.stored[0]["tags"].split(","),
           repr(rec.stored[0]["tags"] if rec.stored else "(未落库)"))
    _check("无 session_id 的回合条目不带标签（基线逐字）",
           len(rec.stored) > 1 and rec.stored[1]["tags"] == "conversation",
           repr(rec.stored[1]["tags"] if len(rec.stored) > 1 else "(未落库)"))
    # 存量无标签条目在开态自动退化伪组：6 条单条照常入窗
    # （4 证据 + 6 单条 = 10 = k_limit 恰好装满，伪组按池名次序排会话组后）
    singles = [k for k in keys_on if k.startswith("部署闲谈填充")]
    _check("存量无标签条目开态照常入窗（伪组退化无害）",
           len(singles) == 6, repr(singles))

    # 收尾：还原模块级 config_path
    prov_mod.invalidate_injection_cache()

    if FAILURES:
        print(f"DEMO_INJECT_F=FAIL ({len(FAILURES)} 项不符)")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("DEMO_INJECT_F=PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
