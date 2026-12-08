# config.json `reranker` 节 —— KB 检索重排层（kb_rerank）

> 本文件是 `~/.config/keepsake/config.json` 的 `reranker` 节形状文档。
> 代码侧唯一取用口：`keepsake.core.reranker.reranker_from_config`；
> 检索侧接线：`keepsake.kb.service._kb_reranker` / `_apply_rerank`。

## 节形状

```jsonc
{
  // KB 检索重排层（可选）—— hybrid 融合后的候选送 /rerank 重排。
  // 🔴 不配置 / 节坏了 / 构造失败 ⇒ 重排层整个不存在，检索照常
  //    （fail-open 与 embedder 红线同口径：缺配置只降级，绝不打断检索）。
  "reranker": {
    "provider": "openai",                  // 协议族（缺省 openai —— OpenAI 兼容 /rerank）
    "base_url": "https://api.siliconflow.cn/v1",   // 端点根：请求 = {base_url}/rerank
    "model": "BAAI/bge-reranker-v2-m3",    // 必填；必须在 core/reranker.py 的
                                           // _MODEL_REGISTRY 登记，未登记 ⇒ rerank 恒 None
    "api_key_file": "~/.hermes/secrets/keepsake_embedder.key"   // 与 embedder 同一把 key 文件
    // "api_key": "***"                    // 内联 key 优先于 api_key_file（不推荐明文落 config）
  }
}
```

## 字段

| 字段 | 必填 | 说明 |
|---|---|---|
| `provider` | 否 | 协议族。缺省 `openai`（OpenAI 兼容 `/rerank` 端点）。未识别的值按 `openai` 处理。 |
| `base_url` | 是 | 端点**根**（不带 `/rerank` 后缀，请求路径 = `{base_url}/rerank`）。代码里零端点字面量。 |
| `model` | 是 | 重排模型名。**必须在 `_MODEL_REGISTRY` 登记**（宁缺勿错，与 embedder 的 `_MODEL_DIMENSIONS` 同款红线）：未登记 ⇒ 实例构造成功但 `rerank()` 恒返 None + 构造期 WARN。 |
| `api_key` | 二选一 | 内联密钥。**生产别用**（明文落 config.json）。 |
| `api_key_file` | 二选一 | 密钥文件路径。**与 `embedder.api_key_file` 复用同一把 key 文件**（同一家托管 API 的话别造第二份）；解析复用 `core.embedder.resolve_embedder_api_key`（内联 `api_key` 优先）。 |

## 行为

* **生效条件**（三条件全满足才重排，任一不满足 = 原 RRF 序原样）：
  1. config 有合法 `reranker` 节（`model` 已登记 + 凭据可读）；
  2. 当前检索走了 hybrid 融合路（`mode="hybrid"`；旧三态 seg/tsvector/ilike 不接重排）；
  3. `rerank()` 调用成功（网络/超时/解析失败 ⇒ None + WARN 一次）。
* **送排输入**：融合候选取**前 30 条**（`core.reranker.MAX_RERANK_DOCS`）；
  每条的送排文本 = 检索出参的 `snippet`（LEFT(text, 300) 截断文本，不再取全正文）。
  可见性 / status 守卫谓词在 SQL 阶段已生效，待审与越权块**到不了**送排输入。
* **生效后的出参**：候选按 `relevance_score` 降序；`score` 字段整体替换为
  relevance_score（保留 6 位）；`mode` 变为 `hybrid+rerank`。
* **失败时**：结果序与不带重排时逐字一致、`mode` 仍为 `hybrid`。
  rerank 失败**绝不阻断检索**——fail-open 是设计，不是缺陷。
* **warned-once**：重排客户端对失败类 WARN 每进程只发一次（检索是高频路径，
  逐次 WARN 会把日志刷成瀑布）。
* **热载**：config.json 改完即生效（检索侧每次现读，无进程级缓存）。
* **超时**：单次请求 8s（`core.reranker.RERANK_TIMEOUT_S`）。

## 相关代码

| 位置 | 职责 |
|---|---|
| `src/keepsake/core/reranker.py` | `Reranker` 抽象 + OpenAI 兼容客户端 + `reranker_from_config` 工厂 + `_MODEL_REGISTRY` / `MAX_RERANK_DOCS` / `RERANK_TIMEOUT_S` |
| `src/keepsake/kb/service.py` | `_kb_reranker`（config 取用口）/ `_apply_rerank`（融合后重排，全链 fail-open） |
| `tests/api/test_kb_rerank.py` | 持久化回归（全假 reranker，零外部调用） |
