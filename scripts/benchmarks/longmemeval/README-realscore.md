# 双臂协议与真实跑分（README-realscore）

本节是 scorecard 里 `protocol_deviation` 字段指向的正文。前六章
（README.md「协议偏差清单」1–6）继续有效；这里只写**真分形态**新增的部分：
judge 判分、PG 第二检索臂、双臂对照协议、以及主脑收口的跑法。

## 双臂定义

| 臂 | 入口 | 检索后端 | 打分路 | embedder 声明 |
|---|---|---|---|---|
| sqlite（第一臂） | `run_bench.py` | 进程内 SQLite（README.md 第 4/6 节的逐字镜像） | BM25 唯一打分路 | 固定 `none(bm25-only)` |
| pg（第二臂） | `lme_run_pg.py` | 生产 PG（`keepsake.core.pg.PgStorage`，每题独立临时库） | 有嵌入器 = BM25+KNN RRF 融合；无 = BM25 单路 | 实际模型名（如 `baai/bge-m3`） |

两臂共用：数据装载（`lme_data.py`）、上下文拼装（`run_bench.build_context`）、
条目 key 口径（`memory:frag:<sha256(question|session|turn|content)>` 前 12 位）、
输出形状（`hypotheses.jsonl` + `retrieval.jsonl`）。因此两臂的
hypotheses/retrieval 可以同表对照，差异只来自检索后端本身。

judge 与 score 对两臂通用：`judge.py`（官方模板逐字内置）→
`score.py`（scorecard 汇总 + 数字卫生）。

编排入口 `run_pipeline.sh`：`--backend sqlite|pg` 选臂，其余旗标透传。

## 真实跑分流程（主脑收口）

```bash
bash run_pipeline.sh --dataset D --out O --backend sqlite|pg --limit N \
  --reader-mode stub|openai --reader-base-url U --reader-model M --reader-key-file F \
  --judge-mode stub|openai --judge-base-url U --judge-model M --judge-key-file F \
  --embed-base-url U --embed-model M --embed-key-file F --concurrency C
```

三层各自幂等续跑：`hypotheses.jsonl` 已有 question_id 跳过（run_bench /
lme_run_pg 内置）；`judge_cache/<question_id>.json` 已有跳过（judge.py）；
scorecard 每次全量重算（秒级）。长跑纪律：judge 单请求超时 90s、有限重试
3 次，单题失败记错继续，一条不拖垮整轮。

## 主脑跑法示例（旗标形状，不含真 key）

节点侧三件套（占位符，真值在主脑 secrets）：

```bash
# 91 测试 PG 的 DSN 文件（key=value 或 URL 形态均可；backend_pg 只替换库名）
PG_ENV=/home/claude_user/.keepsake_pg_test.env          # 内含 KEEPSAKE_PG_DSN=...
# siliconflow 嵌入器（bge-m3 已登记 1024 维，见 src/keepsake/core/embedder.py _MODEL_DIMENSIONS）
EMBED_KEY_FILE=/home/claude_user/.secrets/siliconflow.key   # chmod 600，内容仅 key
# 156 聚合口（OpenAI 兼容 chat/completions），reader 与 judge 共用
GW_BASE_URL=https://<156聚合口>/v1
READER_MODEL=<reader模型名>
JUDGE_MODEL=<judge模型名>
GW_KEY_FILE=/home/claude_user/.secrets/aggregator.key       # chmod 600
```

sqlite 臂（真 reader + 真 judge）：

```bash
cd /home/claude_user/keepsake
bash scripts/benchmarks/longmemeval/run_pipeline.sh \
  --dataset /home/claude_user/lme_data/longmemeval_oracle.json \
  --out /home/claude_user/lme_real_sqlite --backend sqlite --limit 500 \
  --reader-mode openai --reader-base-url "$GW_BASE_URL" --reader-model "$READER_MODEL" \
  --reader-key-file "$GW_KEY_FILE" \
  --judge-mode openai --judge-base-url "$GW_BASE_URL" --judge-model "$JUDGE_MODEL" \
  --judge-key-file "$GW_KEY_FILE" \
  --concurrency 4
```

pg 臂（真 reader + 真 judge + 真嵌入器 = BM25+KNN 混合路；DSN 走环境变量）：

```bash
cd /home/claude_user/keepsake
set -a; source "$PG_ENV"; set +a        # 注入 KEEPSAKE_PG_DSN
bash scripts/benchmarks/longmemeval/run_pipeline.sh \
  --dataset /home/claude_user/lme_data/longmemeval_oracle.json \
  --out /home/claude_user/lme_real_pg --backend pg --limit 500 \
  --reader-mode openai --reader-base-url "$GW_BASE_URL" --reader-model "$READER_MODEL" \
  --reader-key-file "$GW_KEY_FILE" \
  --judge-mode openai --judge-base-url "$GW_BASE_URL" --judge-model "$JUDGE_MODEL" \
  --judge-key-file "$GW_KEY_FILE" \
  --embed-base-url https://api.siliconflow.cn/v1 --embed-model baai/bge-m3 \
  --embed-key-file "$EMBED_KEY_FILE" \
  --concurrency 4
```

PG 臂纪律（`backend_pg.py` 内置，主脑侧只需知道）：

* DSN 从环境变量 `KEEPSAKE_PG_DSN` 读（`--dsn` 可显式覆盖）；每题用
  `<prefix>_<uuid8>`（缺省前缀 `lme_bench`）独立临时库，从 DSN 库名替换得到
  连接串，跑完即 `DROP DATABASE ... WITH (FORCE)`（PG 13+，走 psycopg 既有
  API）。销毁失败**留库**并在 stderr 报库名 —— 主脑看到
  `⚠️ 临时库未销毁` 时需人工清理该库。
* 测试库纪律与 `tests/test_storage_pg.py` 同款：只连指定测试 PG 实例，
  绝不指向生产。临时库名前缀 `lme_bench` 保证与业务库不撞名。
* 执行节点（本节点）没装 psycopg/httpx：`import backend_pg` 不炸，构造时
  报 `PgDepsMissing`（可辨识运行时错误）。**PG 臂的真连只在主脑节点执行**。

对照组建议：同一 reader/judge 配置跑一轮 `--mode closed-book`（不给检索
上下文），用于量检索增益。

## scorecard 数字卫生（对外报数必带）

* **总 accuracy**：分子 = judge 判 yes 的题数；分母 = 有效题数（dataset ∩
  hypotheses ∩ 有 judge 结果且 verdict 可解析的题）。
* **弃权题单列**（`abstention` 字段）：`_abs` 题 30 题不计入检索题均值，
  单独 accuracy + 分母。
* **per_type**：六类题型各自 accuracy + 分母；空分母报
  `no_observations`（字符串哨兵），禁止 0 分冒充「没测过」。
* **excluded**：unparsed（judge 回答判不出 yes/no）与 judge_failed
  （3 次重试后仍失败）单列计数与 question_ids 清单，不算对也不算错、
  不进分母；另有 `no_hypothesis` / `no_judge_result` 两级缺口计数。
* 报数时必须同时带：`reader_model`、`judge_model`、`embedder`、`backend`、
  `k`、`mode` 与本偏差节引用（scorecard 的 `protocol_deviation` 字段）。

## unparsed 补判模式（judge.py --retry-unparsed）

判卷模型偶发返回无法解析成 yes/no 的内容（超长废话、加标点前缀、空正文），
这些题记入 `excluded.unparsed`，不算对也不算错。两层捞回机制：

* **解析兜底**：归一化层取不到时，词边界正则取回答中首个独立出现的
  yes/no 词（忽略大小写与首尾符号）——超长废话夹带的判决词直接捞回，
  `nope`/`notes` 这类普通词不算。中文回答（「否」「对」）不算 yes/no。
* **重问链**：解析仍失败时自动追加重问，prompt 尾部追加一行
  `Answer with exactly one word: yes or no.` 重发，最多补 2 轮；每轮
  结果进 `judge_cache`（attempt 轮记 `<qid>#a<k>.json`，最终态覆盖式记
  `<qid>.json`）。重问后仍判不出 → unparsed。网络失败（HTTP 非 200 /
  超时 / 响应形状坏）仍走原有 3 次退避重试，进 judge_failed 桶 ——
  空返回（choices 有 message 无正文）归 unparsed，两桶不许混。

补判模式（全链路已判完后追捞）：

```bash
cd /home/claude_user/keepsake
python3 scripts/benchmarks/longmemeval/judge.py \
  --dataset /home/claude_user/lme_data/longmemeval_oracle.json \
  --hypotheses /home/claude_user/lme_real_sqlite/hypotheses.jsonl \
  --out /home/claude_user/lme_real_sqlite \
  --mode openai --judge-base-url "$GW_BASE_URL" --judge-model "$JUDGE_MODEL" \
  --judge-key-file "$GW_KEY_FILE" \
  --retry-unparsed /home/claude_user/lme_real_sqlite/scorecard.json
python3 scripts/benchmarks/longmemeval/score.py \
  --dataset /home/claude_user/lme_data/longmemeval_oracle.json \
  --out /home/claude_user/lme_real_sqlite --backend sqlite --k 10 \
  --reader-model "$READER_MODEL" --judge-model "$JUDGE_MODEL"
```

* 只对 scorecard `excluded.unparsed.question_ids` 清单里的题重走
  「hypotheses（缓存只读复用）→ judge」链——**不重跑检索、不重跑 reader**。
  新判结果合并回该 out 目录的 judge_cache，随后 score.py 重算即消费。
* **补判后分数口径变化**：捞回的题从 `excluded.unparsed` 回到分母——
  `excluded.unparsed.n` 减少（清单同步缩短）、`n_valid` 变大、总 accuracy
  与对应 `per_type`/`abstention` 桶的 accuracy 分母随之变大（分子按新
  verdict 计 yes）。即补判会**移动分数**，报数必须带补判口径：
  `protocol_deviation` 自动追加一行「unparsed 补判：原 N 题，捞回 M 题，
  剩 K 题」（补判模式写回 scorecard）。⚠️ 该行只由补判模式维护：之后若再跑
  `score.py --out`，score.py 会把 `protocol_deviation` 归位成 README 引用串
  （分数本身不回退，cache 已合并）——要留证就把补判行手写回 scorecard 或
  重跑补判模式。捞回的题与首轮判卷走同一
  模型同一模板，协议无差；只是「解析失败」这一噪声源被二次采样收敛。

## 偏差清单（PG 臂与生产协议的差异，报真分必带）

* **PG-1 中性信号字段**：基准数据上不存在情感/反馈/实体/热词等信号，
  `ingest_turns` 把这些字段落中性值（`''` / `'0'`）。生产排序公式对中性值
  恒权重 1.0 —— 即**时间衰减/情感/反馈权重在基准库里恒等**，不是被关闭，
  而是没有输入。PG 臂分数与 sqlite 臂的差异只来自检索后端（BM25 vs
  BM25+KNN 融合），不来自权重公式。
* **PG-2 筛选臂旁路**：生产 provider 层的筛选（screening）臂被绕过 ——
  `recall()` 直接走 `PgStorage.search()` 统一入口。基准库没有 screening
  语义的输入（无 provider 配置、无会话级筛选状态），旁路是唯一忠实的做法；
  代价是生产里 screening 带来的过滤增益在本基准中不出现。
* **PG-3 租户归属恒等**：所有条目归属 `agent:bench` 单租户、检索恒
  `is_primary=True`（可见性全量）。生产里多代理隔离/共享库可见性折叠在
  本基准中不出现。
* **PG-4 嵌入器降级链**：`--embed-*` 三旗标不齐 = BM25 单路（与生产
  「无向量路时 BM25 单路」同构）；给了 = BM25+KNN RRF 融合。嵌入模型维度
  须在主包 `_MODEL_DIMENSIONS` 登记表内（如 `baai/bge-m3` = 1024 维），
  未登记 ⇒ 主包按「不可用」降级回纯 BM25 路（get_embedding 恒 None），
  scorecard 的 `embedder` 字段仍写命令行给的模型名 —— 对照登记表确认
  实际生效路。
* **PG-5 时间衰减时钟**：评分「现在」钉在每题 `question_date`（检索语义 =
  「若该题在原题日期被问出」），与 sqlite 臂同口径；生产里「现在 = 调用
  时刻」的漂移语义在本基准中不存在。
* **J-1 stub 档不是判分器**：`--judge-mode stub` 恒判 yes（假设非空），
  只做管线自证；带真分的 scorecard 必须 `judge-model` 为真实模型名。
  `--reader-mode stub`（mock reader）同理 —— 它返回第一条命中片段前 200
  字符，不是答题器（README.md 偏差清单第 1 条）。
