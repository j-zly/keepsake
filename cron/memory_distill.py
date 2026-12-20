#!/usr/bin/env python3
"""自动记忆提炼 — 扫最近会话 → keepsake LLM 通道提炼 → 写入 Keepsake

通道来源：keepsake.consolidator.resolve_llm_channel_cached（读 config.json 的 llm 节，
mtime 缓存热生效）。通道未配置 (valid=False) → 本轮跳过，不调 LLM、不推 watermark，
exit 0（cron 不报红）。

用法: python3 memory_distill.py [--hours 2] [--max-chars 4000] [--dry-run]
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import time
import urllib.request
from urllib.parse import urlparse

from keepsake.consolidator import resolve_llm_channel_cached
from keepsake.core.shared import sanitize_reserved_tags

DB = "/root/.hermes/state.db"
WATERMARK_FILE = "/tmp/memory_distill_watermark"
CONF_FILE = os.path.expanduser("~/scripts/memory_distill.conf")


def load_conf():
    """读开关配置: {"enabled": true, "hours": 2, "max_chars": 4000}"""
    try:
        with open(CONF_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


DISTILL_PROMPT = """你是记忆提炼助手。从下面的对话中提炼「值得长期记住」的信息，输出 JSON 数组。
只提炼：用户偏好/习惯、稳定的项目事实、环境配置、技术决策、踩坑教训、用户身份信息。
忽略：寒暄、临时任务进度、纯工具输出、重复内容。
另跳过：凭据、密钥路径、一次性指令回执、回忆转述的旧内容。
一律不记（运维瞬时态，明天就失效）：/tmp 路径与临时文件名、帧号/事件ID/账本水位、任务书与重投进度、巡检/监控/验收的过程叙述、部署中间状态、「待确认/待清理/待收编」类悬置事项。
判据：这条信息一个月后还成立吗？不成立 ⇒ 不记。
对话中每条消息以「#编号 [role] 正文」标出，编号即 source_id。每条输出一个 JSON 对象，字段:
{"content": "改写后的第三人称独立事实(中文)", "category": "preference|fact|lesson|project|identity", "tags": "逗号分隔关键词", "source_id": 出处消息编号(数字), "quote": "从该编号消息原文逐字截取的连续片段(不超过200字)", "relation": "add|repeat|change|conflict 四选一(相对既有记忆：新增/重复/更新/冲突)", "target_id": "被对照既有记忆条目的编号，不知道填空字符串"}
要求:
- content 必须是第三人称独立陈述，禁止照抄 quote 原文或只改标点
- 可独立更新的声明拆成多条分别输出
- 最多 3 条，宁缺毋滥；没有值得长期记住的就输出空数组 []
- 只输出 JSON 数组，不要任何解释

对话:
{conversation}"""


def get_recent_messages(hours, last_id=0):
    """从 state.db 读增量消息（watermark 之后）"""
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    ts = time.time() - hours * 3600
    rows = conn.execute(
        """SELECT m.id, m.role, m.content, m.timestamp FROM messages m
           JOIN sessions s ON m.session_id = s.id
           WHERE m.role IN ('user','assistant') AND m.content IS NOT NULL
           AND m.id > ? AND m.timestamp > ?
           AND s.source IN ('feishu','cli','qqbot')
           ORDER BY m.id DESC LIMIT 300""", (last_id, ts)).fetchall()
    conn.close()
    max_id = rows[0][0] if rows else last_id
    # 按时间正序
    rows.reverse()
    # 截断超长内容
    out = []
    for mid, role, content, ts in rows:
        c = content.strip()
        if not c or len(c) < 20:
            continue
        if len(c) > 3000:
            c = c[:3000]
        # 井号编号：LLM 提炼时引用作 source_id，供 validate_grounding 对证出处
        out.append(f"#{mid} [{role}] {c}")
    return "\n".join(out), max_id


def build_chat_request(channel, prompt, extra_body=None, budget=None):
    """构造 OpenAI 兼容 chat completions 请求 (url, body, headers)。纯函数，方便测试。

    channel: resolve_llm_channel_cached() 的返回 dict（必含 base_url/model/api_key）。
    prompt: user-role 单轮内容。
    extra_body: 可选 dict，合并进请求 body（厂商特异字段如 thinking 由此注入）。
                None/空 → 不合并，body 只含 OpenAI 标准字段。通道保持通用，厂商特异
                参数走配置（由调用方从 channel.get("request_extra") 取）。
    budget: 可选 int，覆盖 max_tokens（纠错重试段放宽预算用）；None → 默认 4096。
    返回: (url, body_bytes, headers_dict)。
    """
    url = channel["base_url"].rstrip("/") + "/chat/completions"
    body_dict = {
        "model": channel["model"],
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
        # 4096 足够装下 8 条记忆 + JSON 数组包装，留出思考段冗余
        "max_tokens": budget if budget is not None else 4096,
    }
    if extra_body:
        # extra 覆盖默认（如有冲突；None/空 dict 跳过）
        body_dict.update(extra_body)
    body = json.dumps(body_dict).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {channel['api_key']}",
        "Content-Type": "application/json",
    }
    return url, body, headers


# 纠错重试提醒：第一轮 JSON 提取失败或整批被闸门剔空时追加
RETRY_REMINDER = (
    "纠错提醒：上一轮输出未通过出处校验。"
    "请只输出合法 JSON 数组；quote 必须逐字来自你所引 source_id 编号消息的原文连续片段（不超过200字）；"
    "content 必须重写为第三人称独立事实陈述，不得照抄 quote 或只改标点。"
)

# 供「content 照抄 quote」判读用：剥掉末尾的中英文句读
_TRAILING_PUNCT = "。，、；：！？,.!?;:…—\"”』」）)】]"

# 对话行首编号形状：#123 [user] 正文
_MSG_HEAD = re.compile(r"(?m)^#(\d+) \[[a-z]+\] ")


def _strip_trailing_punct(s):
    """剥掉字符串末尾的中英文句读（循环剥，容忍省略号/引号叠加）。"""
    while s and s[-1] in _TRAILING_PUNCT:
        s = s[:-1]
    return s


def _parse_source_map(conversation):
    """从编号对话文本还原 编号→消息全文 的映射（供 grounding 对证）。

    ponytail: 靠行首 `#id [role] ` 形状切分；消息正文内部若恰好出现同形状
    行首会被误切（现实中几乎不可能），升级路径是 get_recent_messages 直接
    返回结构化 (id, text) 列表。
    """
    source_map = {}
    hits = list(_MSG_HEAD.finditer(conversation))
    for i, m in enumerate(hits):
        start = m.end()
        end = hits[i + 1].start() if i + 1 < len(hits) else len(conversation)
        source_map[int(m.group(1))] = conversation[start:end].strip()
    return source_map


def _grounding_fault(it, source_map):
    """单条 grounding 校验；返回剔除原因字符串，合格返回 None。"""
    if not isinstance(it, dict):
        return "条目不是 JSON 对象"
    raw_sid = it.get("source_id")
    try:
        sid = int(str(raw_sid).strip())
    except (TypeError, ValueError):
        return f"source_id 无法解析: {raw_sid!r}"
    src = source_map.get(sid)
    if src is None:
        return f"source_id #{sid} 不在出处表"
    quote = (it.get("quote") or "").strip()
    if not quote:
        return f"#{sid} quote 为空"
    if len(quote) > 200:
        return f"#{sid} quote 超 200 字 (len={len(quote)})"
    if quote not in src:
        return f"#{sid} quote 不是源文子串"
    content = _strip_trailing_punct((it.get("content") or "").strip())
    if content == _strip_trailing_punct(quote):
        return f"#{sid} content 照抄 quote"
    return None


def validate_grounding(items, source_map):
    """出处闸门（模块级纯函数）：逐条校验提炼条目的 grounding。

    判据（任一不满足 ⇒ 该条剔除）：
    - source_id 必须能在 source_map（编号→该条消息全文）找到
    - quote 非空、长度 ≤200、且是 source_map[source_id] 的逐字子串
    - content 去首尾空白并剥掉末尾中英文句读后，不得与 quote 同口径相等（防照抄）
    返回 (通过的列表, 剔除原因字符串列表)，永不抛。
    """
    passed, reasons = [], []
    for idx, it in enumerate(items):
        try:
            reason = _grounding_fault(it, source_map)
        except Exception as e:
            reason = f"第{idx}条 校验异常({e})"
        if reason:
            reasons.append(reason)
        else:
            passed.append(it)
    return passed, reasons


def distill(conversation, max_chars, channel):
    """走 keepsake 通道调 LLM 提炼记忆。失败返回 []，永不抛穿 cron。"""
    if len(conversation) > max_chars:
        conversation = conversation[-max_chars:]
    source_map = _parse_source_map(conversation)

    def _attempt(reminder, budget):
        """单次「请求+解析+闸门」。返回 (items, retryable)。

        retryable=True 仅表示值得带纠错提醒重试一次：JSON 提取失败，
        或解析出条目但被闸门整批剔空。网络层失败不重试（通道问题，重试同样挂）。
        """
        prompt = DISTILL_PROMPT.replace("{conversation}", conversation)
        if reminder:
            prompt = prompt + "\n\n" + reminder
        # 厂商特异字段走配置 llm.request_extra 注入；缺省/未配置 → {} 不合并
        extra_body = channel.get("request_extra") or {}
        url, body, headers = build_chat_request(
            channel, prompt, extra_body, budget=budget)
        host = urlparse(url).netloc  # 仅 host 用于日志，绝不带 key/路径
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        finish_reason = "?"  # 用于截断日志，区分 stop/length/...
        try:
            resp = urllib.request.urlopen(req, timeout=300)
            data = json.loads(resp.read())
            finish_reason = (
                (data.get("choices") or [{}])[0].get("finish_reason") or "?"
            )
            text = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
        except Exception as e:
            print(f"llm 调用失败 ({host}): {e}")
            return [], False
        # 提取 JSON 数组（容错：可能有多余文字/code fence）
        start, end = text.find("["), text.rfind("]")
        if start == -1 or end == -1:
            # 截断防御：不推 watermark 但记录 finish_reason 便于排查预算/截断
            print(
                f"distill: JSON extract failed (len={len(text)} finish={finish_reason})"
            )
            return [], True
        try:
            parsed = json.loads(text[start:end + 1])
        except Exception:
            # json.loads 抛（如截断导致非闭合数组）同样记录 finish_reason
            print(
                f"distill: JSON extract failed (len={len(text)} finish={finish_reason})"
            )
            return [], True
        # 过滤: 太短/无实质内容
        candidates = []
        for i in parsed:
            if not isinstance(i, dict):
                continue
            raw_content = i.get("content")
            if not isinstance(raw_content, str):
                # LLM 把要点输出成数组等非 str 形态：静默跳过该条，
                # 不算剔除（不进 reject 统计）、绝不抛穿 distill()
                continue
            c = raw_content.strip()
            if len(c) < 10:
                continue
            i["content"] = c
            candidates.append(i)
        # grounding 闸门仅在对话带编号出处时启用；旧格式无编号无从对证，
        # 硬启会把整批剔空（判定口径：闸门只拒「引了但引错」，不拒「无源可引」）
        if source_map:
            passed, rejects = validate_grounding(candidates, source_map)
        else:
            passed, rejects = candidates, []
        if rejects:
            print(
                f"[distill] grounding 剔除 {len(rejects)}/{len(candidates)} 条: "
                + "; ".join(rejects)
            )
        if candidates and not passed:
            return [], True  # 整批剔空 → 带提醒重试
        return passed, False

    items, retryable = _attempt("", 4096)
    if retryable:
        # 第二段：放宽预算到 8192，追加纠错提醒，只重试这一次
        items, retryable = _attempt(RETRY_REMINDER, 8192)
        if retryable:
            return []
    return items


def read_watermark():
    try:
        with open(WATERMARK_FILE) as f:
            return int(f.read().strip())
    except Exception:
        return 0


def write_watermark(mid):
    try:
        with open(WATERMARK_FILE, "w") as f:
            f.write(str(mid))
    except Exception:
        pass


def _sanitize_llm_tags(raw: str) -> str:
    """剥掉 LLM 自造的保留/治理标签（2026-10-14 拍板）。

    实测事故：提炼 LLM 聊「候选审核」话题时给记忆自打 `core_candidate`，
    假申请混进控制台审核队列。`core`/`shared`/`agent:*` 同属治理保留字——
    自动提炼无权声明常驻、共享或代理归属，出现即剥除并记日志。

    🔴 判据**单点**在 `keepsake.core.shared.sanitize_reserved_tags`：控制台的
    新增/导入端点（`api/routers/ops.py`）判的是同一份保留字，只是对 `core`
    从「剥除」升级为「400 拒收」（那是人在点，静默吃掉他打的标签等于丢意图）。
    两处各写一份 set = 迟早漂一份，而漂的那份就是假申请的入口。
    """
    clean, touched = sanitize_reserved_tags(raw)
    for tag, _reason in touched:
        print(f"[distill] 剥除 LLM 自造保留标签: {tag!r}")
    return clean


def store_to_keepsake(items, dry_run):
    """写入 Keepsake（统一走 storage_from_config）

    relation 前置裁决（对照既有记忆的四态，2026-12-20 接质量闸门）：
    - repeat → 不写库，打 SKIP 行（既有记忆已覆盖）
    - change/conflict → 不写库，打 HOLD 行挂起人审（含 content 与 relation）
    - add / 缺省 / 非法值 → 走现有 store 路径
    target_id 本单只透传打印，不接候选队列（后续单）。
    """
    sys.path.insert(0, "/opt/fragmented-memory/src")
    # 2026-09-15：统一走 storage_from_config() —— 原实现漏传 embedder，
    # 导致每小时提炼写入的记忆没有 embed_bin（KNN 永远搜不到它）。
    from keepsake.storage import storage_from_config
    stor = storage_from_config()
    saved = held = skipped = 0
    for it in items:
        rel = str(it.get("relation") or "").strip().lower()
        target_id = it.get("target_id") or ""
        if rel == "repeat":
            skipped += 1
            print(f"[SKIP] repeat 不写库: {it.get('content', '')} "
                  f"(target_id={target_id})")
            continue
        if rel in ("change", "conflict"):
            held += 1
            print(f"[HOLD] {rel} 挂起人审: {it.get('content', '')} "
                  f"(relation={rel}, target_id={target_id})")
            continue
        cat = it.get("category", "fact")
        tags = f"auto-distill,{cat}"
        llm_tags = _sanitize_llm_tags(it.get("tags", ""))
        if llm_tags:
            tags += "," + llm_tags
        if dry_run:
            print(f"[DRY] [{cat}] {it['content']} (relation={rel or 'add'}, "
                  f"target_id={target_id})")
            continue
        ok = stor.store(text=it["content"], tags=tags, category=cat,
                        source="auto-distill", fragment_type=cat)
        if ok:
            saved += 1
    # 汇总行：写入之外追加挂起与跳过计数
    print(f"[distill] 分流汇总: 写入 {saved} / 挂起 {held} / 跳过 {skipped}")
    return saved


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=int, default=2)
    ap.add_argument("--max-chars", type=int, default=4000)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    # 开关配置: enabled=false 时直接退出（crontab 保持挂着，改配置即可开关）
    conf = load_conf()
    if conf.get("enabled") is False:
        print("memory_distill 已禁用 (memory_distill.conf enabled=false)")
        return
    hours = args.hours or conf.get("hours", 2)
    max_chars = args.max_chars or conf.get("max_chars", 4000)

    # 通道解析：未配置 → 本轮跳过，不调 LLM、不推 watermark（cron 报绿）
    channel = resolve_llm_channel_cached()
    if not channel.get("valid"):
        print("llm channel unconfigured — skip (watermark held)")
        return

    last_id = read_watermark()
    conv, max_id = get_recent_messages(hours, last_id)
    if not conv:
        print(f"无新对话可提炼 (watermark={last_id})")
        return
    print(f"对话长度: {len(conv)} 字符 (watermark {last_id} → {max_id})")

    items = distill(conv, max_chars, channel)
    print(f"提炼出 {len(items)} 条记忆")
    if not items:
        return
    saved = store_to_keepsake(items, args.dry_run)
    print(f"已写入 {saved} 条 (dry_run={args.dry_run})")
    if not args.dry_run and max_id > last_id:
        write_watermark(max_id)
        print(f"watermark 更新为 {max_id}")


if __name__ == "__main__":
    main()
