# LongMemEval 基准 harness（离线自洽）

把 keepsake 的存储与检索接成 LongMemEval（ICLR 2025）的被测系统：逐题灌入
haystack → keepsake 语义检索 → 拼 k 条片段上下文 → reader 产假设。产出
**官方判分脚本兼容**的 `hypotheses.jsonl` 与逐轮检索指标 `retrieval.jsonl`。

**本 harness 全程离线**：不调任何 LLM API、不访问外部服务、不连生产库
（进程内 SQLite，文件落临时目录）；`--reader mock` 是确定性读题器，真实
答题与官方 `evaluate_qa.py` 判分由主脑收口阶段执行。

## 目录

| 文件 | 职责 |
|---|---|
| `lme_data.py` | 数据集装载：整题列表 + 轮级展开（金标签 `has_answer`、日期头） |
| `memory_store.py` | keepsake 适配器：进程内 SQLite 后端（BM25/重排/过滤镜像）+ 可注入嵌入器 |
| `run_bench.py` | CLI 主入口（`--dataset/--limit/--reader/--out/--mode/--k`） |
| `metrics.py` | 检索指标：recall@k / hit@1 / MRR，按 question_type 分组，弃权题单列 |
| `tests/` | 离线 pytest（≥8 例，全 mock 零网络；`PYTHONPATH=src python3 -m pytest scripts/benchmarks/longmemeval/tests -q`） |

## 数据下载

数据集**不进仓**，落仓外路径（约 15MB）：

```bash
mkdir -p /home/claude_user/lme_data
curl -L -o /home/claude_user/lme_data/longmemeval_oracle.json \
  https://hf-mirror.com/datasets/xiaowu0162/longmemeval-cleaned/resolve/main/longmemeval_oracle.json
```

（`longmemeval_s.json` 同地址替换文件名；harness 两种变体共用同一装载器。）

## 怎么跑

```bash
cd /home/claude_user/keepsake

# 1) 管线自证（mock reader，确定性，不联网）
PYTHONPATH=src python3 scripts/benchmarks/longmemeval/run_bench.py \
  --dataset /home/claude_user/lme_data/longmemeval_oracle.json \
  --limit 3 --reader mock --out /home/claude_user/lme_out --mode retrieve --k 10

# 2) 检索指标
python3 scripts/benchmarks/longmemeval/metrics.py \
  --retrieval /home/claude_user/lme_out/retrieval.jsonl

# 3) 对照组：closed-book（不给检索上下文，量「检索增益」时用）
PYTHONPATH=src python3 scripts/benchmarks/longmemeval/run_bench.py \
  --dataset ... --reader mock --out /home/claude_user/lme_out_cb --mode closed-book --k 10
```

续跑：中断后重跑同一 `--out`，已在 `hypotheses.jsonl` 里的 question_id 自动
跳过（不重复灌库、不重复写行）；单题失败记 stderr 继续跑。

真答题（收口阶段，不在本 harness 范围内执行）：

```bash
PYTHONPATH=src python3 scripts/benchmarks/longmemeval/run_bench.py \
  --dataset ... --reader openai \
  --reader-base-url https://<openai兼容网关>/v1 \
  --reader-model <model> --reader-key-file <600权限密钥文件> \
  --out /home/claude_user/lme_out_llm --mode retrieve --k 10
# 假设文件交给官方 evaluate_qa.py（xiaowu0162/LongMemEval 仓库）判分
```

## 协议偏差清单（对外报数必带）

1. **Reader 模型**：mock 档不是答题器 —— 只做管线自证（返回第一条命中片段
   前 200 字符；closed-book 返回空串）。带 `_llm` 后缀的真数据结果必须声明
   reader 的模型名、base_url（OpenAI 兼容 chat/completions、temperature=0）、
   以及是否给了检索上下文（`mode=retrieve` vs `closed-book`）。

2. **检索粒度是 turn（轮），不是 session**：每轮对话（`role` + `content`）
   独立成一条记忆条目，key = `memory:frag:<sha256(question|session|turn|content)>`。
   金标签 = 官方 `has_answer=true` 的轮。检索返回 fragment_key 列表，
   对照表在 `memory_store.MemoryStore.gold_index()`，键为
   `(session_id, session_turn_no)`（session 内 1 基轮次，跨题稳定的人类口径；
   `Turn.turn_index` 是跨 session 连续 0 基序号，只用于轮级展开顺序）。

3. **弃权题**（`question_id` 以 `_abs` 结尾）：照常灌库、照常检索、照常记
   `retrieval.jsonl`（`is_abstention: true`，天然 `num_gold=0`）；假设文件里
   **照常产出 hypothesis**（本 harness 不做弃权判定 —— 判定属 reader/收口层）。
   metrics 侧弃权题单列表、不进 recall/hit@1/MRR 分母（无金标轮，分母为 0
   无意义）；只记「检索是否返回了片段」的分布，供将来接弃权判定评估对照。

3b. **库生命周期 = 一道题**：每题用 `make_question_store()` 开独立临时库、
   跑完即 close。检索测量是 per-question 的——num_gold / recall@k 分母 /
   BM25 的 df 统计都以本题 haystack 为全集；共享库跨题灌入会让上一题的轮次
   进本题候选窗、污染分母与语料统计。续跑幂等由 ingest 层
   `(session_id, session_turn_no)` 判重保证（重跑同题零新写入）。

3c. **top-k 恒满**：BM25 命中不足 k 条时，用「剩余有效条目按 created 降序
   （新→旧，空 created 最后）」补足到 k（镜像过滤口径：链头/活记忆/长度地板
   与主检索路完全一致）。语义 = 检索器对每题总给出 k 条上下文，弃权判定评估
   需要这个完整画像；补足条目的 score=0.0（不参与 MRR/hit@1 的金标语义，
   命中与否只看金标签）。

4. **镜像降级**（执行环境 python3.12 无 jieba/httpx/snowballstemmer，红线
   禁止装依赖；主包 import 链一进来就拉 httpx ⇒ 无法 `import keepsake`）：
   `memory_store.py` 是 keepsake SQLite 后端的**逐字镜像**（每条口径注释标
   `镜像:` 与源文件），降级点有三处：
   - 分词：无 jieba ⇒ ASCII 词按主包 `ASCII_WORD_RE`/`_ASCII_LEXEME_RE` 口径
     摘出，非 ASCII 段用 unicode61 的 `\w+` 切（LongMemEval 语料为英文，
     非 ASCII 段≈0；中文语料评测前必须换回真 jieba 路径）；
   - 词干化：无 snowballstemmer ⇒ 英文词干化退化为**小写化**（索引/查询两侧
     走同一函数，对称性保留；"running"/"run" 不合并的召回损失记此口径）；
   - 向量：`StubEmbedder`（sha256 确定性向量）只满足存储层写路径，**不参与
     检索排序**（BM25 是唯一打分路，与生产「无向量路时 BM25 单路」同构）。
   时间衰减的「现在」钉在每题 `question_date`（检索语义 =「若该题在原题
   日期被问出」，且跨轮跨天可复现，镜像 `frozen_scoring_now` 的评测器用法）。

5. **嵌入器注入**：`MemoryStore(embedder=...)` 接同名接口
   （`get_embedding(text) -> Optional[list[float]]` + `dimension` 属性）。
   生产嵌入器 = `src/keepsake/core/embedder.py::OpenAIEmbedder`（OpenAI 兼容
   `/v1/embeddings`，维度登记表 `_MODEL_DIMENSIONS`）；接了真嵌入器也不改
   排序（BM25 单路），只改变 `embed_bin` 落库内容 —— 对外报数时声明
   「检索打分 = BM25（RediSearch 公式，k1=1.2/b=0.75）+ 时间衰减（半衰期
   60 天）+ v2 min_score=0.05 地板，无向量路、无同义词扩展」。

6. **其他镜像口径**：候选窗口 200（`bm25_limit`）、返回条数 5（`final_limit`，
   与生产一致；`--k` 在其上截取）、零命中救援档 = 正文子串 LIKE（常数分 1.0，
   镜像 `_like_fallback_rows`）、无同义词表/热词/注意力快照 ⇒ 对应权重恒 1.0
   （与生产空表行为逐字等价）、归属恒 `agent:bench` + 检索恒 primary（可见性
   全量）。会话日期渲染 `[Conversation date: ...]` 逐字保留原题表达。

## 输出形状

`hypotheses.jsonl`（官方 `evaluate_qa.py` 兼容）：

```json
{"question_id": "gpt4_2655b836", "hypothesis": "..."}
```

`retrieval.jsonl`（逐轮检索指标）：

```json
{"question_id": "...", "question_type": "temporal-reasoning",
 "is_abstention": false, "retrieved": ["memory:frag:..."],
 "gold_hits": 2, "num_gold": 2, "recall_at_k": 1.0,
 "first_hit_rank": 3, "k": 10, "mode": "retrieve"}
```
