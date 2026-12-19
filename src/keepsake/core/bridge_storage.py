"""keepsake.core.bridge_storage — .NET 版 Keepsake 的存储桥后端（backend="bridge"）。

设计（2026-12-19 定案）：
  * provider 的进程内触点收敛为 PgStorage 的 14 个原语（见 factory._VALID_BACKENDS
    bridge 分支与 adapters/hermes/provider.py 触点清单）；本模块用**零第三方依赖**
    （urllib，网关工具链没装 requests）把它们 1:1 透传到 .NET Web 宿主的
    `POST /internal/storage/{method}`（回环 + X-Internal-Token 双闸，s5 交付）。
  * 会话回合入库例外：走 MCP 工具面 `turn_ingest`（8213，Bearer ksk_），
    提炼交给 .NET distill_sweep 班车——python 本地提炼管线在 bridge 模式整体退役。

fail-open 分级（对齐 provider 读路径铁律）：
  读原语（search/get_fragment/fragment_exists/list_by_tag/get_hot_topics/
  idem_lookup/health_check/ensure_index）失败 ⇒ 返回空值并记 warning，
  **绝不让注入链炸掉网关对话**；
  写原语（store/cas_update/cas_remove/delete_fragments_batch/idem_record/
  record_feedback/turn）失败 ⇒ 抛 BridgeError，由调用方既有错误面上报。

回滚：config.json 的 storage.backend 改回 "postgres" 即整体退回进程内库。
"""

from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.request
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("keepsake.bridge")

_READ_FAIL_DEFAULTS: Dict[str, Any] = {
    "search": [], "get_fragment": None, "fragment_exists": None,
    "list_by_tag": [], "get_hot_topics": [], "idem_lookup": None,
    "health_check": False, "ensure_index": False,
}


class BridgeError(RuntimeError):
    """写路径或桥层硬失败（调用方按各自错误面处理）。"""


class StorageBridge:
    """PgStorage 的 duck-type 替身；线程安全（urllib 每请求独立，token 常量）。"""

    def __init__(
        self,
        base_url: str,
        token: str,
        mcp_url: str = "",
        bearer: str = "",
        timeout: float = 8.0,
    ) -> None:
        if not base_url or not token:
            raise ValueError("bridge: base_url/token 缺失（bridge.enabled 但配置不全）")
        self._base = base_url.rstrip("/")
        self._token = token
        self._mcp_url = mcp_url.rstrip("/")
        self._bearer = bearer
        self._timeout = timeout
        # MCP 会话复用（initialize 一次；掉线自动重建）
        self._mcp_sid: Optional[str] = None
        self._mcp_lock = threading.Lock()
        self._req_id = 0

    # ------------------------------------------------------------------ REST
    def _post(self, method: str, args: Dict[str, Any]) -> Any:
        url = f"{self._base}/internal/storage/{method}"
        body = json.dumps(args, ensure_ascii=False, default=str).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json",
            "X-Internal-Token": self._token,
        })
        with urllib.request.urlopen(req, timeout=self._timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if not payload.get("ok"):
            raise BridgeError(f"{method}: {payload.get('error', '未知错误')}")
        return payload.get("data")

    def _read(self, method: str, args: Dict[str, Any]) -> Any:
        try:
            return self._post(method, args)
        except (urllib.error.URLError, OSError, TimeoutError, ValueError,
                BridgeError) as e:
            logger.warning("keepsake bridge 读失败 %s: %s（fail-open 空值）",
                           method, e)
            return _READ_FAIL_DEFAULTS.get(method)

    def _write(self, method: str, args: Dict[str, Any]) -> Any:
        try:
            return self._post(method, args)
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as e:
            raise BridgeError(f"keepsake bridge {method} 失败: {e}") from e

    # ------------------------------------------------------- 14 原语（PgStorage 签名）
    def search(self, query: str, tag_filter: str = "", agent_id: str = "",
               is_primary: Optional[bool] = None,
               visible_agents: Optional[Iterable[str]] = None,
               since: str = "", until: str = "",
               include_suspect: bool = False) -> List[Dict[str, Any]]:
        out = self._read("search", {
            "query": query, "tag_filter": tag_filter, "agent_id": agent_id,
            "is_primary": is_primary,
            "visible_agents": list(visible_agents) if visible_agents else None,
            "since": since, "until": until, "include_suspect": include_suspect,
        })
        return out or []

    def store(self, text: str, tags: str = "", category: str = "",
              source: str = "", fragment_type: str = "",
              sentiment_score: Optional[float] = None,
              sentiment_label: Optional[str] = None,
              applicability: str = "", owner_agent_id: str = "") -> Optional[str]:
        return self._write("store", {
            "text": text, "tags": tags, "category": category, "source": source,
            "fragment_type": fragment_type,
            "sentiment_score": sentiment_score,
            "sentiment_label": sentiment_label,
            "applicability": applicability, "owner_agent_id": owner_agent_id,
        })

    def get_fragment(self, key: str) -> Optional[Dict[str, Any]]:
        return self._read("get_fragment", {"key": key})

    def fragment_exists(self, key: str) -> Optional[bool]:
        return self._read("fragment_exists", {"key": key})

    def list_by_tag(self, tag: str) -> List[Dict[str, Any]]:
        out = self._read("list_by_tag", {"tag": tag})
        return out or []

    def delete_fragments_batch(self, keys: List[str]) -> int:
        return self._write("delete_fragments_batch", {"keys": list(keys)})

    def record_feedback(self, fragment_key: str, is_positive: bool) -> bool:
        return bool(self._write("record_feedback",
                                {"fragment_key": fragment_key,
                                 "is_positive": is_positive}))

    def idem_lookup(self, owner: str, idem_key: str) -> Optional[Dict[str, str]]:
        return self._read("idem_lookup", {"owner": owner, "idem_key": idem_key})

    def idem_record(self, owner: str, idem_key: str, frag_key: str) -> bool:
        return bool(self._write("idem_record",
                                {"owner": owner, "idem_key": idem_key,
                                 "frag_key": frag_key}))

    def cas_update(self, key: str, fields: Dict[str, Any],
                   expected_rev: str = "") -> Tuple[str, Optional[Dict[str, Any]]]:
        out = self._write("cas_update", {"key": key, "fields": fields,
                                         "expected_rev": expected_rev}) or {}
        return out.get("status", "error"), out.get("fragment")

    def cas_remove(self, key: str, expected_rev: str = "") -> Tuple[str, Optional[Dict[str, Any]]]:
        out = self._write("cas_remove", {"key": key, "expected_rev": expected_rev}) or {}
        return out.get("status", "error"), out.get("fragment")

    def get_hot_topics(self, limit: int = 10, period: str = "all") -> List[Dict[str, Any]]:
        out = self._read("get_hot_topics", {"limit": limit, "period": period})
        return out or []

    def health_check(self) -> bool:
        return bool(self._read("health_check", {}))

    def ensure_index(self) -> bool:
        # PG 侧本就是 no-op；桥层只要活着就算 True
        try:
            self._post("ensure_index", {})
            return True
        except Exception as e:  # noqa: BLE001 —— 首启探测失败只 warning（同 PG 语义）
            logger.warning("keepsake bridge ensure_index 探测失败: %s", e)
            return False

    def close(self) -> None:
        self._mcp_sid = None

    # -------------------------------------------------- turn_ingest（MCP 工具面）
    def _mcp_rpc(self, payload: Dict[str, Any], sid: Optional[str] = None) -> Tuple[str, Optional[str]]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._bearer:
            headers["Authorization"] = f"Bearer {self._bearer}"
        if sid:
            headers["mcp-session-id"] = sid
        req = urllib.request.Request(self._mcp_url,
                                     data=json.dumps(payload).encode("utf-8"),
                                     headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self._timeout) as resp:
            new_sid = resp.headers.get("mcp-session-id") or sid
            return resp.read().decode("utf-8"), new_sid

    def _mcp_ensure(self) -> Optional[str]:
        # .NET 宿主为无会话兼容模式：initialize 可能不回 mcp-session-id 头，
        # 此时以 sid=None 继续调用即可（实弹验证 tools/call 无头可用）。
        # "__none__" 哨兵 = 已确认无会话模式，后续跳过 initialize 省一次往返。
        if self._mcp_sid is not None:
            return None if self._mcp_sid == "__none__" else self._mcp_sid or None
        with self._mcp_lock:
            if self._mcp_sid is not None:
                return None if self._mcp_sid == "__none__" else self._mcp_sid or None
            self._req_id += 1
            _, sid = self._mcp_rpc({
                "jsonrpc":"2.0", "id": self._req_id, "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                           "clientInfo": {"name": "keepsake-provider-bridge",
                                          "version": "1"}},
            })
            self._mcp_rpc({"jsonrpc": "2.0",
                           "method": "notifications/initialized"}, sid)
            self._mcp_sid = sid or "__none__"
            return sid

    def turn_ingest(self, session_id: str, role: str, content: str) -> bool:
        """一轮对话投 .NET 队列（提炼由 distill_sweep 班车承接）。
        fail-open：入队失败只 warning——回合落库绝不能阻断网关。"""
        if not self._mcp_url or not self._bearer:
            logger.warning("keepsake bridge: mcp_url/bearer 未配置，turn 不落队")
            return False
        try:
            sid = self._mcp_ensure()
            self._req_id += 1
            body, _ = self._mcp_rpc({
                "jsonrpc": "2.0", "id": self._req_id, "method": "tools/call",
                "params": {"name": "turn_ingest", "arguments": {
                    "session_id": session_id, "role": role, "content": content}},
            }, sid)
            return '"queued"' in body or "queued" in body
        except Exception as e:  # noqa: BLE001
            logger.warning("keepsake bridge turn_ingest 失败（fail-open）: %s", e)
            self._mcp_sid = None  # 下轮重建会话
            return False

    # 兼容 provider 里可能摸的属性（PgStorage 有 dsn）
    @property
    def dsn(self) -> str:  # pragma: no cover
        return f"bridge://{self._base}"


def build_bridge(cfg: Dict[str, Any]) -> StorageBridge:
    """从 config.json 顶层 bridge 节构造。缺失/未启用 ⇒ ValueError。"""
    b = cfg.get("bridge") or {}
    if not b.get("enabled"):
        raise ValueError("bridge: 未启用（config.bridge.enabled != true）")

    def _val_or_file(inline: str, file_path: str) -> str:
        if inline:
            return inline.strip()
        if file_path:
            import os
            with open(os.path.expanduser(file_path), "r", encoding="utf-8") as f:
                return f.readline().strip()
        return ""

    token = _val_or_file(b.get("token", ""), b.get("token_file", ""))
    bearer = _val_or_file(b.get("bearer", ""), b.get("bearer_file", ""))
    return StorageBridge(
        base_url=b.get("base_url", "http://127.0.0.1:8211"),
        token=token,
        mcp_url=b.get("mcp_url", ""),
        bearer=bearer,
        timeout=float(b.get("timeout", 8.0)),
    )
