# /// script
# requires-python = ">=3.12"
# ///
"""会话摘要中间层（G 形态）—— LongMemEval 第六形态的**加料器**，不是检索器。

痛点（六臂终表 B=77.5 / F=85.1 之后的最后一块）：F 修的是「装不下」（容量），
但装进窗口的依然是逐轮碎砖 —— 每轮一段原文，证据分散、没有整墙视角。G 不换
检索器：每题的**每个会话**预生成一条 LLM 摘要，作为**额外记忆条目**混入库
（键 ``SUMM:<sid>``、tags 带 ``sess:<sid>`` + ``kind:summary``），F 装法
（``agg.SessionAggregator``）下它按 ``sess`` 标签 / ``session_of`` 映射天然
归进自己会话的组，以「一条顶十条」的密度参与限槽填充 —— 碎砖墙上多了一块
整墙的预览板。检索侧（recall / agg / gate / reader / judge）零改动。

**宁缺毋滥（失败语义，红线级）**：摘要调用失败（网络 / HTTP 非 200 / 响应
形状坏 / 空正文）⇒ 返回 ``None`` 并在 trace 记 ``failed``，**绝不重试超过
max_retries、绝不用模板话填假摘要** —— 坏摘要比没有更毒：一条错误或幻觉的
「整墙预览」会以高密度挤占检索窗口，污染 reader 视野且难以从分数上归因。
失败不落缓存（可能只是网络抖动；缓存失败等于永久放弃本次断点续跑的重试机会）。

**磁盘缓存（断点续跑的关键）**：缓存键 ``sha256(question_id|sid|model)`` 前
16 hex（异三元组必异键、同三元组必同键；原文不进文件名 —— qid 带 ``_abs``
后缀与任意词面、sid 形如 ``answer_0``，哈希键免转义免撞名）。缓存目录
``<out>/summ_cache/``；命中不发请求（500 题 × 平均会话数 ≈ 4000 次轻量调用，
一次跑完不挂是奢望，缓存是命）。缓存文件带 ``model`` 字段，读到不匹配
（换模型复用同 out 目录）按 miss 处理 —— 双保险，防手滑吃错臂缓存。

**零新依赖**：HTTP 走 stdlib urllib（judge.OpenAIJudgeClient 同款参数风格：
OpenAI 兼容 chat/completions、base_url/model/key-file 三旗标、密钥只从文件
读、明文不进命令行 —— **不新建第二套客户端形态**）。测试零真网络：注入
callable（替换 ``ask``）或 stdlib http.server 假服务。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

#: 摘要条目键前缀（键侧保险；标签侧 sess:<sid> 是 agg 归组正路）
SUMM_KEY_PREFIX = "SUMM:"

#: 摘要条目的种类标签（按 kind 单独识别摘要条目用；进 tags）
SUMM_KIND_TAG = "kind:summary"

#: 摘要条目在会话内的「轮次号」（0 = 排在会话内全部真轮次之前 —— 预览板
#: 置顶；真轮次 session_turn_no 从 1 起，见 lme_data.iter_turns）
SUMM_TURN_NO = 0

#: prompt 的轮次封顶（超长会话只喂最近 max_turns 轮 —— 摘要预算可控）
DEFAULT_MAX_TURNS = 40

#: prompt 模板：60~150 字、只述事实与决定、不评论；语言跟随会话原文
_PROMPT_HEAD = (
    "Summarize the following conversation segment. Requirements:\n"
    "- 60 to 150 words in the same language as the conversation (a Chinese "
    "conversation gets a Chinese summary).\n"
    "- State only facts and decisions that appear in the conversation; no "
    "comments, no speculation, no additions.\n"
    "- Preserve names, dates, numbers and outcomes exactly as stated.\n"
    "- Output the summary text only."
)

# ---------------------------------------------------------------------------
# prompt 组装（纯函数，测试直接断言）
# ---------------------------------------------------------------------------


def _turn_line(t: Any) -> str:
    """一轮 → prompt 行（``role: 正文``；正文内换行折成空格保 prompt 行结构）。"""
    content = str(getattr(t, "content", "") or "").replace("\n", " ").strip()
    return f"{getattr(t, 'role', '')}: {content}"


def build_prompt(session_turns: Sequence[Any],
                 max_turns: int = DEFAULT_MAX_TURNS) -> str:
    """一个会话的轮次 → 摘要 prompt（时序保序，超长截断确定）。

    截断策略（确定性，无随机/时钟因素）：轮数 > ``max_turns`` 时**掐头留尾**
    —— 只保留最近 ``max_turns`` 轮，并在头部放一行 ``(omitted N earlier
    turns)`` 哨兵，让摘要模型知道前文有省略、不把省略当不存在。理由：
    LongMemEval 的证据与提问多落在会话尾部（近因效应），头部寒暄的摘要价值
    最低；掐头保尾让 40 轮封顶内的信息密度最大化。轮数 ≤ max_turns 时全量
    逐字、无哨兵。同输入恒同输出。
    """
    turns = list(session_turns)
    omitted = 0
    if len(turns) > max_turns:
        omitted = len(turns) - max_turns
        turns = turns[-max_turns:]
    lines: List[str] = []
    if omitted:
        lines.append(f"(omitted {omitted} earlier turns)")
    lines.extend(_turn_line(t) for t in turns)
    return _PROMPT_HEAD + "\n\nConversation:\n" + "\n".join(lines)


def summ_key(sid: str) -> str:
    """会话 id → 摘要条目键（``SUMM:<sid>``）。"""
    return f"{SUMM_KEY_PREFIX}{sid}"


def parse_response(status: int, payload: bytes) -> str:
    """HTTP 状态码 + 响应体 → 摘要文本。非 200 / choices 形状坏 / 坏 JSON ⇒
    RuntimeError（→ 重试链，失败语义收敛一族）；choices 有 message 但正文
    缺失/None ⇒ 返回 ``""``（调用方按失败处理，与 judge 的「空返回 ≠ 网络
    失败」分桶口径同款）。"""
    if status != 200:
        raise RuntimeError(f"summarize HTTP {status}")
    try:
        data = json.loads(payload.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise RuntimeError(f"summarize 响应不是合法 JSON: {e}") from e
    try:
        choices = data["choices"]
        message = choices[0]["message"]
    except (KeyError, IndexError, TypeError) as e:
        raise RuntimeError(f"summarize 响应形状坏（choices[0].message 缺失）: {e}")
    content = message.get("content") if isinstance(message, dict) else None
    if content is None:
        return ""
    return str(content).strip()


# ---------------------------------------------------------------------------
# 磁盘缓存（断点续跑；命中不发请求）
# ---------------------------------------------------------------------------


def cache_key(question_id: str, sid: str, model: str) -> str:
    """缓存文件名：``summ_<sha256(qid|sid|model) 前 16 hex>.json``。

    异三元组必异键、同三元组必同键（确定性哈希）；原文不进文件名。
    """
    h = hashlib.sha256(
        f"{question_id}|{sid}|{model}".encode("utf-8")).hexdigest()[:16]
    return f"summ_{h}.json"


def load_cache(cache_dir: Path, question_id: str, sid: str,
               model: str) -> Optional[str]:
    """读缓存；命中返回摘要文本，miss 返回 None（不报错）。

    文件缺失 / 坏 JSON / ``model`` 字段不匹配（换模型复用同 out 目录的防手滑）
    ⇒ miss。"""
    path = cache_dir / cache_key(question_id, sid, model)
    if not path.is_file():
        return None
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if str(rec.get("model", "")) != model:
        return None
    text = rec.get("summary")
    return str(text) if text else None


def write_cache(cache_dir: Path, question_id: str, sid: str, model: str,
                summary: str) -> None:
    """落缓存（原子写：tmp + rename，中断不产半文件）。只缓存**成功**摘要。"""
    cache_dir.mkdir(parents=True, exist_ok=True)
    rec = {"question_id": question_id, "session_id": sid, "model": model,
           "summary": summary}
    name = cache_key(question_id, sid, model)
    tmp = cache_dir / f".{name}.tmp"
    tmp.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    tmp.replace(cache_dir / name)


# ---------------------------------------------------------------------------
# LLM 客户端（judge.OpenAIJudgeClient 同款参数风格；不新建第二套客户端形态）
# ---------------------------------------------------------------------------


class SessionSummarizer:
    """会话摘要生成器（OpenAI 兼容 chat/completions，单发 + 有限重试 + 磁盘缓存）。

    参数:
        base_url:    OpenAI 兼容基址（如 ``https://<156聚合口>/v1``）。
        model:       摘要模型名（**进缓存键** —— 换模型即重生成）。
        key_file:    密钥文件路径（明文不进命令行/日志/代码；可空 = 无鉴权）。
        timeout_s:   单请求超时秒数。
        max_retries: 重试上限（**钉死口径：总共最多发出 max_retries 次请求**，
                     首发即重试预算的一部分；缺省 2 = 最多 2 发，第 3 次不发）。
        cache_dir:   磁盘缓存目录（None = 不缓存；runner 传 ``<out>/summ_cache``）。

    ``summarize(question_id, sid, turns)`` 返回 ``(text|None, trace)``：
    text 为 None = 本会话摘要失败（宁缺毋滥，不产假文本）；trace 字段：
    ``sessions_total``（恒 1，调用方聚合用）/ ``status``（"ok"|"failed"|
    "cached"）/ ``cached``（1 = 磁盘缓存命中未发请求）/ ``requests``（本次
    实发 HTTP 次数）/ 失败时另有 ``error``。

    ``ask(prompt) -> str`` 是 LLM 调用注入面：测试替换成 callable 即零网络；
    抛异常 = 失败。缺省实现走 urllib 打 chat/completions（temperature=0）。
    """

    def __init__(self, base_url: str, model: str, key_file: str = "",
                 timeout_s: float = 60.0, max_retries: int = 2,
                 cache_dir: Optional[Path] = None):
        if not base_url or not model:
            raise ValueError("summarize 需要 base_url 与 model")
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._timeout_s = float(timeout_s)
        self._max_retries = max(1, int(max_retries))
        self._cache_dir = Path(cache_dir) if cache_dir else None
        key = ""
        if key_file:
            kf = Path(key_file).expanduser()
            if not kf.is_file():
                raise ValueError(f"summarize key-file 不存在: {kf}")
            key = kf.read_text(encoding="utf-8").strip()
        self._api_key = key
        #: 请求打点（测试断言「第 3 次不再发」用；生产无读方）
        self.requests: List[str] = []

    # -- 请求形状（与 judge.OpenAIJudgeClient 同款：url/body/headers 三件）--

    def build_request(self, prompt: str) -> Tuple[str, bytes, Dict[str, str]]:
        """(url, body, headers) —— chat/completions 请求形状单点。"""
        body = json.dumps({
            "model": self._model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
            "max_tokens": 512,
        }).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return f"{self._base_url}/chat/completions", body, headers

    def _http_ask(self, prompt: str) -> str:
        """urllib 实发（``ask`` 的缺省实现；测试 monkeypatch ``ask`` 零网络）。"""
        from urllib.request import Request, urlopen
        url, body, headers = self.build_request(prompt)
        req = Request(url, data=body, headers=headers, method="POST")
        try:
            with urlopen(req, timeout=self._timeout_s) as resp:
                return parse_response(resp.status, resp.read())
        except RuntimeError:
            raise
        except Exception as e:      # noqa: BLE001 — 网络/超时统一转可读错误
            raise RuntimeError(f"summarize 调用失败: {type(e).__name__}: {e}") from e

    def ask(self, prompt: str) -> str:
        """LLM 调用点（注入面）。"""
        return self._http_ask(prompt)

    # -- 主入口（缓存优先；失败 None，不产假文本）----------------------------

    def summarize(self, question_id: str, sid: str,
                  turns: Sequence[Any]) -> Tuple[Optional[str], Dict[str, Any]]:
        """一个会话 → 摘要。失败（网络/形状/空正文）⇒ ``(None, trace)`` 且
        trace 记 ``failed``；重试上限钉死 ``max_retries`` 次，第 ``n+1`` 次
        绝不发出。失败不落缓存。"""
        trace: Dict[str, Any] = {"sessions_total": 1, "status": "ok",
                                 "cached": 0, "requests": 0}
        if self._cache_dir is not None:
            hit = load_cache(self._cache_dir, question_id, sid, self._model)
            if hit is not None:
                trace["status"] = "cached"
                trace["cached"] = 1
                return hit, trace

        prompt = build_prompt(turns)
        err = ""
        for attempt in range(self._max_retries):
            trace["requests"] = attempt + 1
            self.requests.append(prompt)
            try:
                text = self.ask(prompt).strip()
            except Exception as e:  # noqa: BLE001 — 网络/解析失败统一记 failed
                err = f"{type(e).__name__}: {e}"
                continue
            if not text:
                err = "empty summary"
                continue
            if self._cache_dir is not None:
                write_cache(self._cache_dir, question_id, sid, self._model, text)
            return text, trace
        trace["status"] = "failed"
        trace["error"] = err
        return None, trace


# ---------------------------------------------------------------------------
# 批量入口（一题全部会话）+ 入库
# ---------------------------------------------------------------------------


def summarize_question(question_id: str, sids: Sequence[str],
                       turns_by_sid: Dict[str, Sequence[Any]],
                       summarizer: SessionSummarizer
                       ) -> Tuple[List[Tuple[str, str]], Dict[str, int]]:
    """一题全部会话 → ``[(sid, summary), ...]``（成功才进列表）+ 计数行。

    失败的会话**不进列表**（宁缺毋滥），stderr 记一行定位（不抛、不挡题）；
    顺序 = ``sids`` 给定序（确定性）。计数行形状 = retrieval 行 ``summ``
    字段：``{sessions_total, sessions_done, failed, cached_hits}``（数字卫生
    全 int；cached_hits = 命中磁盘缓存未发请求的会话数）。
    """
    summaries: List[Tuple[str, str]] = []
    total = done = failed = cached = 0
    for sid in sids:
        total += 1
        text, trace = summarizer.summarize(question_id, sid,
                                           turns_by_sid.get(sid, []))
        if text is None:
            failed += 1
            print(f"[summ] {question_id}/{sid}: 摘要失败"
                  f"({trace.get('error', '')})，宁缺毋滥跳过",
                  file=sys.stderr)
            continue
        done += 1
        cached += int(trace.get("cached") or 0)
        summaries.append((sid, text))
    counts = {"sessions_total": total, "sessions_done": done,
              "failed": failed, "cached_hits": cached}
    return summaries, counts


def inject_summaries(store: Any, question_id: str,
                     summaries: Sequence[Tuple[str, str]]) -> int:
    """摘要条目写入库：键 ``SUMM:<sid>``，tags 含 ``sess:<sid>`` +
    ``kind:summary``（键前缀与标签**双保险**）。

    检索侧任何按 sess 归组的逻辑（``agg.SessionAggregator`` 走 store 的
    ``session_of`` 映射、生产聚合走 ``sess:`` 标签）自动把摘要条目归进本
    会话；按 ``kind:summary`` 也能单独识别。写入走 store 的
    ``ingest_summary(question_id, sid, text)``（两臂 store 均有；摘要与轮次
    同一条目管线，零 schema 变化）。返回写入条数。
    """
    written = 0
    for sid, text in summaries:
        if store.ingest_summary(question_id, sid, text):
            written += 1
    return written
