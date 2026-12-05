"""Reranker 客户端 —— KB 语义路（kb_embedding_hybrid）之后接的重排层。

形状对齐 `core/embedder.py` 的纪律（同一套防再踩坑的规矩）：

  * **模型登记制**：未知模型不静默兜底（历史事故见 embedder.py 的
    `_MODEL_DIMENSIONS` 注释块 —— reranker 的失败模式更温和：模型未登记
    ⇒ 构造出来的实例 `_registered=False` ⇒ `rerank()` 恒返 None ⇒
    检索侧原 RRF 序不动）。重排只是锦上添花，**绝不因它打断检索**。
  * **fail-open**：`create_reranker` 缺节/构造失败 ⇒ None；`rerank` 超时/
    网络/解析异常 ⇒ None + WARN（一次）。调用方拿到 None 就当没有这层。
  * **凭据口径单源**：`api_key` 内联 > `api_key_file` 文件 —— 复用
    embedder 的 `resolve_embedder_api_key`（控制台「AI 配置」页迁 key 时
    两边自动一致，不造第二份读取口径）。

协议：OpenAI 兼容 `/rerank` 端点（如 Jina / Cohere 兼容层 / SiliconFlow），
`POST {base_url}/rerank`，请求体 `{"model", "query", "documents"}`，响应
`{"results": [{"index": i, "relevance_score": s}, ...]}`。端点/模型/key
**全部走 config `reranker` 节**，代码里零字面量。
"""

from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from typing import Any, Optional, Sequence

from .embedder import resolve_embedder_api_key
from .http import get_client, retrying

# 日志名**钉在模块名上**（与 embedder.py 同款纪律：logger 名是对外可观测行为）。
logger = logging.getLogger("keepsake.reranker")

# ---------------------------------------------------------------------------
# 模型登记表 —— 与 embedder 的 _MODEL_DIMENSIONS 同款口径：
# 未登记模型 ⇒ _registered=False ⇒ rerank 恒返 None（宁缺勿错，绝不猜）。
# ---------------------------------------------------------------------------

#: 常量与 embedder 同款纪律：单次请求超时（秒）。任务口径 8s。
RERANK_TIMEOUT_S = 8.0

#: 检索侧送排的候选上限与单次请求 documents 上限（kb/service.py 引用同一份，
#: 不各写一份数字）。
MAX_RERANK_DOCS = 30

_MODEL_REGISTRY: set[str] = {
    # BGE 重排系列（BAAI，北京智源）—— bge-reranker-v2-m3 是托管 API 最常用的
    # 多语重排模型（来源: https://huggingface.co/BAAI/bge-reranker-v2-m3）
    "bge-reranker-v2-m3",
    # 硅基流动等托管 API 使用带命名空间前缀的模型 ID，与裸名同模型。
    "baai/bge-reranker-v2-m3",
}


def model_registered(model: str) -> bool:
    """模型是否已登记（= reranker 是否可用）。未登记绝不静默兜底。"""
    return model.strip().lower() in _MODEL_REGISTRY


# ---------------------------------------------------------------------------
# 抽象基类
# ---------------------------------------------------------------------------


class Reranker(ABC):
    """重排器抽象 —— 与 `Embedder` 同款形状（抽象基类 + 工厂）。"""

    @abstractmethod
    def rerank(self, query: str, docs: Sequence[str],
               top_n: Optional[int] = None) -> Optional[list[tuple[int, float]]]:
        """查询 + 候选文本 ⇒ `[(候选下标, 相关性分), ...]` 按 分数降序。

        * 下标 = `docs` 里的原始位置（调用方按它把分贴回候选）；
        * 任何失败（网络/超时/解析/未登记/空输入）⇒ None —— **绝不抛**，
          调用方按「没有重排层」处理，检索主路一字不动。
        """
        ...

    @property
    @abstractmethod
    def _registered(self) -> bool:
        """模型是否已登记（= 本实例是否可用）。与 Embedder._registered 同义。"""
        ...


# ---------------------------------------------------------------------------
# OpenAI 兼容 /rerank
# ---------------------------------------------------------------------------


class OpenAIReranker(Reranker):
    """兼容 OpenAI `/rerank` 协议的客户端。

    复用 `core.http` 的连接池与重试（429/连接类异常退避重试 —— 与 embedder
    同一份栈）；**warned-once**：进程内只警告第一次失败（检索是高频路径，
    每次都 WARN 会把日志刷成瀑布 —— 与 kb.ingest 的 warned-once 同款纪律）。

    🔴 **零端点/模型字面量**（本单硬规）：base_url / model 只从 config
    `reranker` 节进来，代码不兜底默认值 —— 没配 = 没有重排层（取用口
    返 None），绝不悄悄连某个缺省端点。
    """

    def __init__(self, api_key: str = "", base_url: str = "",
                 model: str = ""):
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._model = model
        # 可用性判定（_ok 供 _registered property 读 —— ABC 抽象属性必须类级
        # 实现，实例属性压不住 abstractmethod，embedder 同款 property 形状）。
        # 模型为空 = 没配模型（取用口已挡，这里是直构兜底）⇒ 不进登记表也
        # 不 WARN（缺席是常态不是故障）；非空但未登记才 WARN（配置写错了）。
        self._ok = model_registered(model) if model.strip() else False
        if model.strip() and not self._ok:
            logger.warning(
                "reranker: model %r not registered, rerank disabled "
                "(add to src/keepsake/core/reranker.py:_MODEL_REGISTRY to enable)",
                model,
            )
        self._warned = False

    @property
    def _registered(self) -> bool:
        """模型是否已登记（= 本实例可用）。与 Embedder._registered 同义。"""
        return self._ok

    def _warn_once(self, msg: str, *args: Any) -> None:
        if not self._warned:
            self._warned = True
            logger.warning(msg, *args)

    def rerank(self, query: str, docs: Sequence[str],
               top_n: Optional[int] = None) -> Optional[list[tuple[int, float]]]:
        # 未登记模型 / 空输入：不可用路径，恒 None（debug 留痕，不当故障刷 WARN）
        if not self._ok:
            logger.debug("reranker: rerank skipped (model %r unregistered)",
                         self._model)
            return None
        if not query or not docs:
            return None
        if not self._api_key:
            self._warn_once("reranker: no API key configured")
            return None
        docs_list = [str(d) for d in docs]
        payload = json.dumps({
            "model": self._model,
            "query": query,
            "documents": docs_list,
        }).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        client = get_client(self._base_url, RERANK_TIMEOUT_S)

        def _post():
            resp = client.post(f"{self._base_url}/rerank", content=payload,
                               headers=headers)
            resp.raise_for_status()
            return resp

        try:
            resp = retrying()(_post)
            results = json.loads(resp.content)["results"]
            pairs = [(int(r["index"]), float(r["relevance_score"]))
                     for r in results]
            # 结果只许引用真实存在的下标（服务端异常回包不静默透传成错排）
            if any(i < 0 or i >= len(docs_list) for i, _ in pairs):
                self._warn_once("reranker: result index out of range")
                return None
            pairs.sort(key=lambda p: -p[1])
            if top_n is not None and top_n >= 0:
                pairs = pairs[:top_n]
            return pairs
        except Exception as e:                          # noqa: BLE001 —— fail-open
            self._warn_once("reranker: request failed (rerank disabled this "
                            "round, retrieval unaffected): %s", e)
            return None


# ---------------------------------------------------------------------------
# 工厂
# ---------------------------------------------------------------------------

_RERANKER_PROVIDERS: dict[str, type[Reranker]] = {
    "openai": OpenAIReranker,
}


def create_reranker(provider: str = "", api_key: str = "", base_url: str = "",
                    model: str = "") -> Reranker:
    """按 config `reranker` 节造重排器（与 `create_embedder` 同款形状）。

    provider 只认显式来源（config.json 的 `reranker.provider`，缺省
    `openai` 协议 —— 协议缺省，不是影子开关）；无环境变量兜底。
    🔴 base_url / model **不兜底缺省端点/模型**（零字面量硬规）：没配就是
    没配，实例构造出来也是 `_registered=False`（rerank 恒 None）。
    """
    provider = (provider or "openai").strip().lower()
    cls = _RERANKER_PROVIDERS.get(provider, OpenAIReranker)
    return cls(api_key=api_key, base_url=base_url, model=model)


def reranker_from_config(cfg: Optional[dict]) -> Optional[Reranker]:
    """config 根对象 ⇒ reranker 或 None（**kb/service.py 的取用口**）。

    与 factory._build_embedder 同款口径：缺节 / model 缺失 / 构造失败
    ⇒ None ⇒ 只影响重排不影响检索。**不读盘**：cfg 由调用方传入
    （load_config 的既有单源），本函数只做节形状判定与构造。

    🆕 与 embedder 的差别：构造成功但模型未登记时**不返 None**——返回
    `_registered=False` 的实例（rerank 恒 None），与 embedder 的
    「未知维度 → 实例在但 get_embedding 恒 None」同一形状，让
    「配置写错」与「没有这层」在日志里可区分。
    """
    if not isinstance(cfg, dict):
        return None
    node = cfg.get("reranker")
    if not isinstance(node, dict):
        return None
    if not str(node.get("model") or "").strip():
        return None
    try:
        return create_reranker(
            provider=node.get("provider", "openai"),
            # 凭据：内联 api_key 优先，其次 api_key_file —— **复用 embedder
            # 同款解析**（key 文件与 embedder 共用一把，不造第二份口径）。
            api_key=resolve_embedder_api_key(node),
            base_url=str(node.get("base_url") or "").strip(),
            model=str(node.get("model") or "").strip(),
        )
    except Exception as e:                              # noqa: BLE001 —— 构造失败只影响重排
        logger.warning("reranker: 构造失败（检索重排层停用）: %s", e)
        return None
