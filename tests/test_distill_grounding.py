"""cron/memory_distill.py —— 提炼 grounding 质量闸门单元测试。

任务书 ks_distill_grounding 覆盖:
  1. validate_grounding 纯函数: 全合格 / quote 非子串拒 / content 照抄 quote 拒 /
     quote 超200拒 / source_id 不在 map 拒 / quote 空拒 / 垃圾输入永不抛
  2. get_recent_messages 编号形状 (#id [role] 正文) — sqlite 临时文件 fixture
  3. distill 两段重试: 第一次非法 JSON 第二次合格 → 恰两次调用且结果非空;
     两次都非法 → 空数组且两次调用; 第二段请求带纠错提醒且 budget=8192
  4. store_to_keepsake 裁决分流: add 走 store, repeat 打 SKIP, change/conflict 打 HOLD
  5. build_chat_request budget 覆盖回归: 不传仍 4096, 传 8192 则 8192

红线遵守: 全 mock / 临时文件, 零真库零网络。
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from unittest.mock import MagicMock

import pytest

# 把 cron/ 加到 path —— memory_distill.py 是脚本而非包
_CRON_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cron"
)
if _CRON_DIR not in sys.path:
    sys.path.insert(0, _CRON_DIR)

import memory_distill  # noqa: E402


# ===========================================================================
# Fixtures
# ===========================================================================

FAKE_CHANNEL = {
    "base_url": "http://127.0.0.1:9/v1",
    "model": "fake-model-1",
    "api_key": "FAKE_KEY_DO_NOT_LEAK_42",
    "source": "test",
    "key_file": "",
    "valid": True,
}

# 带编号出处的对话（新形状: 井号+消息id+空格+[role] 正文）
GROUNDED_CONV = (
    "#1 [user] 用户明确偏好使用 Vim 编辑器写代码，从 Emacs 迁移过来了。\n"
    "#2 [assistant] 收到，已记住你偏好 Vim。\n"
)

SOURCE_MAP = {
    1: "用户明确偏好使用 Vim 编辑器写代码，从 Emacs 迁移过来了。",
    2: "收到，已记住你偏好 Vim。",
    3: "部署记录：服务器内核参数逐项核对无误，" + "逐台核验内存与磁盘水位正常，" * 15 + "收尾。",
}

GOOD_REPLY = json.dumps([{
    "content": "该用户写代码时偏好 Vim 编辑器，已从 Emacs 迁移。",
    "category": "preference",
    "tags": "vim,editor",
    "source_id": 1,
    "quote": "用户明确偏好使用 Vim 编辑器写代码",
    "relation": "add",
    "target_id": "",
}], ensure_ascii=False)

GOOD_REPLY_JSON_ITEM = {
    "content": "该用户写代码时偏好 Vim 编辑器，已从 Emacs 迁移。",
    "category": "preference",
    "tags": "vim,editor",
    "source_id": 1,
    "quote": "用户明确偏好使用 Vim 编辑器写代码",
    "relation": "add",
    "target_id": "",
}


def _patch_urlopen_seq(monkeypatch, replies):
    """urlopen 按序返回 replies 中的 content 字符串，记录每次调用的请求 body。"""
    calls = []

    def fake_urlopen(req, **kw):
        idx = len(calls)
        calls.append(json.loads(req.data))
        resp = MagicMock()
        resp.read = lambda: json.dumps(
            {"choices": [{"finish_reason": "stop",
                          "message": {"content": replies[min(idx, len(replies) - 1)]}}]}
        ).encode()
        return resp

    monkeypatch.setattr(memory_distill.urllib.request, "urlopen", fake_urlopen)
    return calls


def _item(**kw):
    """构造一条合格条目作为用例基座。"""
    base = {
        "content": "该用户写代码时偏好 Vim 编辑器",
        "category": "preference",
        "tags": "vim",
        "source_id": 1,
        "quote": "用户明确偏好使用 Vim 编辑器写代码",
        "relation": "add",
        "target_id": "",
    }
    base.update(kw)
    return base


@pytest.fixture
def fake_channel():
    return dict(FAKE_CHANNEL)


@pytest.fixture
def sqlite_db(tmp_path, monkeypatch):
    """临时 sqlite state.db，供 get_recent_messages 编号形状断言。"""
    db = tmp_path / "state.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, source TEXT)")
    conn.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id INTEGER, "
        "role TEXT, content TEXT, timestamp REAL)"
    )
    now = time.time()
    conn.execute("INSERT INTO sessions VALUES (1, 'cli')")
    rows = [
        (100, 1, "user", "用户明确偏好使用 Vim 编辑器写代码，从 Emacs 迁移过来了。", now - 120),
        (101, 1, "assistant", "收到，已经记住你的编辑器偏好，后续配置建议都会按 Vim 给。", now - 60),
    ]
    conn.executemany("INSERT INTO messages VALUES (?,?,?,?,?)", rows)
    conn.commit()
    conn.close()
    monkeypatch.setattr(memory_distill, "DB", str(db))
    return db


# ===========================================================================
# 1. validate_grounding 纯函数
# ===========================================================================


class TestValidateGrounding:
    def test_all_pass(self):
        """全合格: 两条出处不同的条目全部通过，无剔除原因。"""
        items = [
            _item(),
            _item(content="助手已确认记住该用户的 Vim 偏好。",
                  source_id=2, quote="已记住你偏好 Vim", relation="add"),
        ]
        passed, reasons = memory_distill.validate_grounding(items, SOURCE_MAP)
        assert len(passed) == 2
        assert reasons == []
        assert passed[0]["source_id"] == 1
        assert passed[1]["source_id"] == 2

    def test_reject_quote_not_substring(self):
        """quote 不是源文子串 → 剔除，原因含「子串」。"""
        passed, reasons = memory_distill.validate_grounding(
            [_item(quote="用户偏好使用 Emacs 编辑器写代码")], SOURCE_MAP)
        assert passed == []
        assert len(reasons) == 1
        assert "子串" in reasons[0]

    def test_reject_content_copies_quote(self):
        """content 照抄 quote（含只加句号的标点改写）→ 剔除。"""
        items = [
            _item(content="用户明确偏好使用 Vim 编辑器写代码"),        # 一字不差
            _item(content="用户明确偏好使用 Vim 编辑器写代码。"),      # 只改标点
        ]
        passed, reasons = memory_distill.validate_grounding(items, SOURCE_MAP)
        assert passed == []
        assert len(reasons) == 2
        assert all("照抄" in r for r in reasons)

    def test_reject_quote_over_200(self):
        """quote 是合法子串但超 200 字 → 剔除，原因含长度信息。"""
        long_seg = "逐台核验内存与磁盘水位正常，" * 15  # 210 字，是 #3 的子串
        assert len(long_seg) > 200
        assert long_seg in SOURCE_MAP[3]
        passed, reasons = memory_distill.validate_grounding(
            [_item(source_id=3, quote=long_seg,
                   content="部署巡检时逐台核验了内存与磁盘水位。")], SOURCE_MAP)
        assert passed == []
        assert "200" in reasons[0]

    def test_reject_source_id_not_in_map(self):
        """source_id 不在 source_map → 剔除。"""
        passed, reasons = memory_distill.validate_grounding(
            [_item(source_id=99)], SOURCE_MAP)
        assert passed == []
        assert "99" in reasons[0]

    def test_reject_empty_quote(self):
        """quote 空串/纯空白 → 剔除。"""
        passed, reasons = memory_distill.validate_grounding(
            [_item(quote="")], SOURCE_MAP)
        assert passed == []
        assert "为空" in reasons[0]

    def test_never_raises_on_junk(self):
        """永不抛: None / 非对象 / 缺字段等垃圾输入逐条剔除而非炸穿。"""
        junk = [None, "纯字符串", {}, _item(source_id=None), _item(quote=None)]
        passed, reasons = memory_distill.validate_grounding(junk, SOURCE_MAP)
        assert passed == []
        assert len(reasons) == len(junk)


# ===========================================================================
# 2. get_recent_messages 编号形状
# ===========================================================================


def test_get_recent_messages_numbered_shape(sqlite_db):
    """行首形状 = 井号+消息id+空格+[role]+空格+正文；返回签名 (conv, max_id) 不变。"""
    conv, max_id = memory_distill.get_recent_messages(2, 0)
    lines = conv.split("\n")
    assert len(lines) == 2
    assert lines[0].startswith("#100 [user] ")
    assert lines[0].endswith("从 Emacs 迁移过来了。")
    assert lines[1].startswith("#101 [assistant] ")
    assert max_id == 101
    # 编号即 source_id：从对话文本能反解出 编号→全文 的映射
    smap = memory_distill._parse_source_map(conv)
    assert 100 in smap and 101 in smap
    assert smap[100].startswith("用户明确偏好使用 Vim")


# ===========================================================================
# 3. distill 两段重试
# ===========================================================================


def test_retry_first_invalid_then_valid(monkeypatch, fake_channel):
    """第一次非法 JSON → 第二次带纠错提醒且 budget=8192 → 恰两次调用且结果非空。"""
    calls = _patch_urlopen_seq(monkeypatch, ["抱歉，这不是 JSON 数组。", GOOD_REPLY])
    items = memory_distill.distill(GROUNDED_CONV, 4000, fake_channel)
    assert len(calls) == 2
    assert len(items) == 1
    assert "Vim" in items[0]["content"]
    assert items[0]["relation"] == "add"
    # 第一段: reminder 为空, budget 4096；第二段: 纠错提醒 + budget 8192
    assert calls[0]["max_tokens"] == 4096
    assert calls[1]["max_tokens"] == 8192
    assert "纠错提醒" in calls[1]["messages"][0]["content"]
    assert "纠错提醒" not in calls[0]["messages"][0]["content"]


def test_retry_both_invalid(monkeypatch, fake_channel):
    """两次都非法 → 返回空数组，且确实重试过（两次调用）。"""
    calls = _patch_urlopen_seq(
        monkeypatch, ["第一轮没有数组", "第二轮还是没有数组"])
    items = memory_distill.distill(GROUNDED_CONV, 4000, fake_channel)
    assert items == []
    assert len(calls) == 2
    assert calls[1]["max_tokens"] == 8192


def test_content_non_string_silently_skipped(monkeypatch, fake_channel):
    """content 为列表对象（LLM 把要点输出成数组）→ 该条静默跳过、
    其余合格条存活、函数不抛（过滤循环不在 try 内，非 str 必须显式判型）。"""
    bad = json.dumps([
        GOOD_REPLY_JSON_ITEM,
        {"content": ["要点一：偏好 Vim", "要点二：迁移自 Emacs"],
         "category": "preference", "tags": "vim", "source_id": 1,
         "quote": "用户明确偏好使用 Vim 编辑器写代码",
         "relation": "add", "target_id": ""},
        {"content": 12345, "category": "fact", "tags": "junk",
         "source_id": 1, "quote": "用户明确偏好使用 Vim 编辑器写代码",
         "relation": "add", "target_id": ""},
    ], ensure_ascii=False)
    calls = _patch_urlopen_seq(monkeypatch, [bad])
    # 旧实现此处抛 AttributeError 穿出 distill()；现契约要求永不抛
    items = memory_distill.distill(GROUNDED_CONV, 4000, fake_channel)
    assert len(calls) == 1  # 有幸存者 → 不触发重试
    assert len(items) == 1
    assert "Vim" in items[0]["content"]
    assert items[0]["source_id"] == 1


def test_partial_survivors_no_retry(monkeypatch, fake_channel):
    """部分通过（剔掉个别仍有剩）→ 不重试，返回幸存者并打印剔除统计行。"""
    bad = json.dumps([
        GOOD_REPLY_JSON_ITEM,
        {"content": "该用户昨晚提到一个临时任务进度。",
         "category": "project", "tags": "tmp", "source_id": 99,
         "quote": "不存在的引用", "relation": "add", "target_id": ""},
    ], ensure_ascii=False)
    calls = _patch_urlopen_seq(monkeypatch, [bad])
    items = memory_distill.distill(GROUNDED_CONV, 4000, fake_channel)
    assert len(calls) == 1  # 幸存者非空 → 不重试
    assert len(items) == 1
    assert "Vim" in items[0]["content"]


# ===========================================================================
# 4. store_to_keepsake 裁决分流
# ===========================================================================


def test_verdict_routing_add_repeat_change_conflict(monkeypatch, capsys):
    """add 走 store 一次；repeat 打 SKIP；change/conflict 各打一行 HOLD；汇总带计数。"""
    import keepsake.storage as ks_storage

    stor = MagicMock()
    stor.store.return_value = True
    monkeypatch.setattr(ks_storage, "storage_from_config", lambda *a, **kw: stor)

    items = [
        {"content": "该用户偏好 Vim 编辑器写代码", "category": "preference",
         "tags": "vim", "relation": "add", "target_id": ""},
        {"content": "该用户日常就是用 Vim 写代码", "category": "preference",
         "tags": "vim", "relation": "repeat", "target_id": "9"},
        {"content": "该用户的编辑器偏好已更新为 VSCode", "category": "preference",
         "tags": "vscode", "relation": "change", "target_id": "9"},
        {"content": "该用户声称从不使用任何编辑器", "category": "preference",
         "tags": "editor", "relation": "conflict", "target_id": "9"},
    ]
    saved = memory_distill.store_to_keepsake(items, dry_run=False)
    assert saved == 1  # 只有 add 写库
    assert stor.store.call_count == 1
    _, kwargs = stor.store.call_args
    assert kwargs["text"] == "该用户偏好 Vim 编辑器写代码"

    out = capsys.readouterr().out
    assert out.count("[SKIP]") == 1
    assert out.count("[HOLD]") == 2  # change 与 conflict 各一行
    assert "repeat" in out
    assert "target_id=9" in out      # target_id 透传打印
    assert "挂起 2" in out and "跳过 1" in out  # 汇总行计数

    # 缺省/非法 relation 走 add 路径
    stor2 = MagicMock()
    stor2.store.return_value = True
    monkeypatch.setattr(ks_storage, "storage_from_config", lambda *a, **kw: stor2)
    saved2 = memory_distill.store_to_keepsake(
        [{"content": "该用户的时区是 UTC+8", "category": "fact", "tags": "tz"}],
        dry_run=False)
    assert saved2 == 1
    assert stor2.store.call_count == 1


# ===========================================================================
# 5. build_chat_request budget 回归
# ===========================================================================


def test_build_chat_request_default_budget_4096(fake_channel):
    """budget 不传 → max_tokens 仍 4096（既有行为回归）。"""
    _, body, _ = memory_distill.build_chat_request(fake_channel, "hi")
    assert json.loads(body)["max_tokens"] == 4096


def test_build_chat_request_budget_override(fake_channel):
    """budget=8192 → max_tokens 覆盖为 8192（重试段放宽预算）。"""
    _, body, _ = memory_distill.build_chat_request(fake_channel, "hi", budget=8192)
    assert json.loads(body)["max_tokens"] == 8192
    # 标准字段不受影响
    payload = json.loads(body)
    assert payload["temperature"] == 0.2
    assert payload["model"] == fake_channel["model"]
