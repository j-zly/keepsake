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

## C 形态：二轮聚合（multihop，查询时扩展）

**机制**：`multihop.MultiHopRecall` 包装任何已实现 `recall(query, k)` 的
store（A/B 两臂通用），检索从一轮变两轮 —— 第一轮 `recall(question, k1)`
的命中片段里抽线索（纯词法、零 LLM：四类日期表达式 + 相对词归一 ISO、
大写多词专名与引号内词、片段高频词对原问题的词频差集，每条线索带来源片段
序号），按线索组最多 `max_clues` 条扩展查询（原问题 + 线索拼接）逐条
`recall`，两轮全部命中按 RRF（倒数排名融合，k=60）合并、按 fragment key
去重、截断 k_final。第一轮零命中直接空返回（不做无谓第二轮，trace 记
`noop`）；片段渲染文本的 `[Conversation date: …]` 日期头在抽线索前剥掉
（harness 样板不是内容词）。全程确定性：同输入同输出，无线程/随机因素。

**为什么**：multi-session 类（B 臂总分 77.5% 里只有 60.8% 的最大出血点）
答案散在 2~5 个会话，单轮 top-10 装不下全部证据；第二问的业界先例
（SAG-Mem 查询时扩展 / Mnemon 聚合）在同类题能到 90%+ 量级。

**旗标用法**：`run_bench.py` / `lme_run_pg.py` 加 `--multihop`（缺省关，
关时行为与基线**逐字节一致**——续跑幂等不破）；`run_pipeline.sh` 同名
透传。开启时 `retrieval.jsonl` 每题行新增 `multihop` 摘要字段：
`round2_queries`（扩展查询数）/ `round2_hits`（二轮命中总数）/
`round2_share`（最终列表里二轮来源 key 占比）/ `clues`（入选线索数）/
`noop`（第一轮空转哨兵）。桥接演示（单轮 miss → multihop hit 的最小
可复现例）：

```bash
cd /home/claude_user/keepsake && PYTHONPATH=src \
  python3 scripts/benchmarks/longmemeval/tests/demo_multihop_bridge.py
# 证据落盘 /home/claude_user/lme_demo_multihop/bridge_result.json
```

**与 A/B 臂的关系**：C 形态不是第三条后端臂 —— 它是包在 A（sqlite 镜像）
或 B（PG）检索面外面的查询时包装，灌库/key 口径/输出形状全部不变；
`--backend pg --multihop` = B 臂后端 + C 形态包装，可与 `--backend pg`
（纯 B）同表对照。离线用例在 `tests/test_multihop.py`（13 例，假 store +
真镜像库，零网络）。

**已知取舍（RRF 稀释）**：二轮命中会挤占最终窗口 —— 合并池变大后，第一轮
里排名靠后的 key（含部分金标）可能被二轮来源 key 推出 top-k。真数据前 3 题
烟测实 observation：q1 gold_hits 2→1。诊断靠行内 `multihop.round2_share`：
占比越高说明二轮越强势；若全量基准显示净增益为负，先调 `max_clues` /
`k1` 再下结论。

**生产接入前置条件（写给未来读这份码的人）**：本形态目前**只在基准 harness
里**，主包 `src/` 一律未动。接入生产的门槛：先在 LongMemEval 全量（500 题）
上证明 multi-session 类净增益为正（对照 `--backend pg` 纯 B 臂、同 reader/
judge 同 limit），且 RRF 稀释在 per_type 上不伤 single-session 类；否则
宁可不开。接入点天然在 provider 层 recall 之外包一层（同款
`MultiHopRecall(store)` 包装），无需改存储层。

## D 形态：会话聚合（session aggregation，零 LLM 的池重排）

**机制**：`agg.SessionAggregator` 包装任何已实现 `recall(query, k)` +
`session_of(keys)` 的 store（A/B 两臂通用），不做第二轮检索，而是把
**放大候选池**按「证据属于同一会话」归组重排 —— `base.recall(query,
k1_pool_mul * k_final)`（缺省 3 倍放大，池 = 30）→ 按 session_id 归组 →
会话排序键 = (组内最好名次, session_id 字典序) → 依序整会话填充（会话内按
`turn_no_of` 的原始轮次序；缺轮次元数据退回池名次序）→ 末组装不下整组时按
组内名次序装到满为止。输出形状与 `recall` 契约完全一致 `[(key, score, gold)]`
（score/gold 原样取自池内该键，不改打分口径），另返回 trace
`{pool_size, n_sessions, sessions_kept, evicted_partial}`。全程确定性：同输入
同输出，无线程/随机因素，零 LLM 零网络零新依赖。

**与 C 形态的差异**：C（multihop）是把多查询名次 RRF 揉进一个窗口，池名次
语义已变；D 的池名次按单轮 `recall` 设计 —— **两者互斥**，`--multihop` 与
`--agg session` 同传 harness 直接报错（叠加口径未在基准上验证过，不赌）。

**为什么**：multi-session 类（B 臂总分 77.5% 里只有 60.8% 的最大出血点）
答案轮散在 2~5 个会话，逐轮平铺 top-10 经常装不下全部证据。D 不扩展查询，
而是赌「同一会话的轮次倾向同进同出」—— 会话内最好名次够高，整组搭车进窗，
reader 一次看到一个完整故事（会话内时序保序）而不是碎片拼盘。

**旗标用法**：`run_bench.py` / `lme_run_pg.py` 加 `--agg session`（缺省
`none` = 现行为**逐字节一致**——续跑幂等不破）。开启时 `retrieval.jsonl`
每题行新增 `agg` 摘要字段：`pool_size`（去重后池大小）/ `n_sessions`（组数）/
`sessions_kept`（进窗会话数）/ `evicted_partial`（末组截掉的轮数）。诊断口径：
`evicted_partial` 高 ⇒ 池放大倍数或 k_final 需要调；`n_sessions` 接近
`pool_size` ⇒ 该题语料会话粒度细，聚合收益有限。

**store 侧最小配合（基准专用扩展）**：`memory_store.MemoryStore` /
`backend_pg.PGQuestionStore` 各加 `session_of(keys) -> {key: session_id}` 与
`turn_no_of(keys)`（读灌库时的内存对照表，**零 schema 变化**、不动 tags 流）。
数据集自带 `haystack_session_ids`，两臂都有真会话标签；**旧库无 session 标签
时退化为 1 的兜底** —— 键查不到会话 ⇒ 归 pseudo-session（每键一组），行为
退化为放大池截断（与平铺 top-k 同序），不聚合但不报错。这是基准 harness 的
评测专用接口，主包 `src/` 零改动；生产化需先在存储层落会话归属（不在本形态
范围内）。

**离线用例**：`tests/test_agg_session.py`（v2 起 15 例，假 store + 真镜像库，
零网络）。黄金场景（真镜像库）：答案 4 轮分属 4 个会话、平铺 top-10 只装进
3 轮 → 聚合后 4 轮全进（v2 trace：`sessions_kept=6, evicted_partial=2,
cap=3, rounds_used=2`）。

**已知取舍**：① 整会话填充会**挤占窗口**——高名次会话的 filler 轮可能把
低名次会话的金标轮推出 top-k（与 C 的 RRF 稀释同源的预算问题），真跑对照
必须看 per_type：若 single-session 类净增益为负，先调 `k1_pool_mul` 再下结论。
② 无 session 元数据的旧库退化行为 = 放大池截断，与平铺同序（池名次序不乱），
只是白读了 2 倍池。③ 会话排序键的次键是 session_id 字典序，LongMemEval 的
session id 形如 `	answer_0`/`ts_315`，字典序不携带时序语义 —— 排序主键
（最好名次）才是有效信号，次键只为全序确定性。

**生产接入前置条件（同 C 形态门槛）**：本形态目前**只在基准 harness 里**，
主包 `src/` 一律未动。接入门槛：LongMemEval 全量（500 题）上 multi-session
类净增益为正（对照 `--backend pg` 纯 B 臂、同 reader/judge 同 limit），且
窗口挤占在 per_type 上不伤 single-session 类；否则宁可不开。接入点与 C 同款
——provider 层 recall 之外包一层（`SessionAggregator(store)`），另需存储层
落 `session_of` 映射（生产库目前没有会话归属列）。

### D 形态 v2：限槽轮转填充（2026-12-01）

**v1 全量实测负结果（主脑 2026-12-01 四臂对照，oracle 500 题）**：

| 臂 | 总分 | multi-session | preference | temporal |
|---|---|---|---|---|
| B 平铺基线 | 77.5 | 60.8 | 89.7 | 69.3 |
| D v1（整会话填充） | **51.9** | **9.2** | 77.8 | 24.6 |

一句话根因（轨迹数据定位，非猜测）：v1 依序整会话填充不限量，放大池 30 里
头部会话常占 10+ 条，把 k=10 槽位**整组占满** —— sessions_kept=1 的题占
133 道 multi-session 里的 ~70%，第二个会话的证据整体被挤出，而
multi-session 恰恰要求跨 2~5 会话；preference 89.7→77.8、temporal
69.3→24.6 同病灶。

**v2 机制**：单会话限槽 + 轮转多轮。`SessionAggregator` 新增
`per_session_cap`（0=动态；>0=显式覆盖），cap 公式
`max(2, ceil(kf / min(n_sessions, 4)))`；填充从「依序整会话」改为「首屏每
会话至多 cap 条，未装满 kf 则按 order_sessions 序轮转续取（每会话每轮至多
cap 条），直到装满或取尽」。会话排序（③）与会话内时序（⑤）未动；
`n_sessions==1` 时走 v1 逐字路径（单会话零回归）。trace/`agg` 摘要新增
`cap`（实际生效值）与 `rounds_used`（有产出的轮次数）。

**cap 公式的数据依据**（`gold_session_stats.py` 对 oracle 133 道
multi-session 的统计，2026-12-01 实测）：

* 金标证据涉及会话数：min 0 / avg 2.32 / max 5，分布
  {0:8, 1:4, 2:81, 3:21, 4:15, 5:4} —— 60.9%（81/133）散在 2 会话。
* 每会话金标条数：min 1 / avg 1.06 / max 3（{1:292, 2:16, 3:1}）；
  每题金标总条数 max 6 ≤ kf=10。
* ⇒ kf=10 时动态 cap 落在 {3,4,5,10}（2 会话题 cap=5、3 会话题 cap=4），
  「金标会话数 × cap ≥ 金标条数」在全部 133 题成立（coverable_ratio=1.0）。
  注：8 题 oracle 未标任何金标轮（官方数据即如此），按 0 值样本计入不剔除。

**结论口径**：v2 增益与否由主脑全量复跑裁决（同一四臂对照、同 reader/
judge），本仓代码**不构成「已修复」结论** —— 只是把「头部会话垄断槽位」
这一实测病灶从机制上封掉，离线用例（`tests/test_agg_session.py` 15 例）
钉住跨会话公平语义。
## E 形态：证据充分性闸门（evidence-sufficiency gate，每题装几条由覆盖度决定）

**热分不能当条数判据（本轮定案口径）**：六因综合分
（sim × decay × emotion × feedback × hot × attention）是「记忆热分」，六个
因子里除 sim 外全与当下输入无关；sim 本身是候选集内 min-max 相对归一 ——
本批最高分恒 = 1.0，跨查询不可比。这套分数只能回答「同等相关时谁排前」，
不能回答「本题该装几条」：拿它当预算判据，等于用一个跨查询不可比、且被
候选集大小反向左右的量去决定装填条数。k20 全量实测 multi-session 60.8→70.7
证明「该多给」，但固定 20 对简单题是纯浪费（每轮多灌 10 条噪音 + token）。

**覆盖率信号（查询无关归一化的绝对充分性量）**：`evidence_gate.EntityQuery`
包装任何 `recall(query, k)` store（A/B 两臂通用）——
`base.recall(query, pool_mul * k_max)`（缺省 60 条池）→ `content_tokens(query)`
确定性切词（英文按非字母数字切、小写化；中文 2-gram；滤 <2 与纯数字）→
`reachable` = 问题实词中至少出现在一条候选里的子集（覆盖不到的词不赖窗口
太小）→ 按池内名次逐条累加文档词集，**首次**达到
`coverage_target × |reachable|`（缺省 0.9）的条数 = `need` →
`k_final = clamp(need, k_min, k_max)`（缺省 [3, 20]，再按池实际大小收口），
结果 = 池前 k_final 条，score/gold 原样透传**不改打分口径**。

**为何跨查询可比**：它只依赖 query↔doc 词面关系，不做任何候选集内归一
（min-max / RRF / softmax 全没有）——同题换池大小、换库，覆盖度曲线形状
不变。multi-session 题论据散在多条候选 → 覆盖度爬满需要更多条 → 自动多装；
单点事实题首 1~2 条凑齐 → 自动少装。multi-session 题的答案轮常改写词面
（覆盖度按词面统计可能低估需要条数），这正是 `k_min` 兜底与 `k_max` 封顶
两级护栏存在的原因，也是 trace 里 `coverage_ratio` 逐题落盘的用途。

**旗标用法**：`run_bench.py` / `lme_run_pg.py` 加 `--gate coverage`（缺省
`none` = 固定 k 条，行为与基线**逐字节一致**——续跑幂等不破）。开启时
`retrieval.jsonl` 每题行新增 `gate` 摘要字段：`pool_size`（去重后池大小）/
`need`（覆盖度首次达标名次）/ `k_final`（clamp 后实际装填数）/
`coverage_ratio`（最终窗口的实际覆盖比例）。诊断口径：`need` 普遍顶到
`k_max` ⇒ 上限该抬；`k_final == k_min` 且 `coverage_ratio == 1.0` 的题占多数
⇒ 固定 k 在这些题上确实浪费。**与 B/C/D 互斥**：`--gate coverage` 与
`--agg session` / `--multihop` 同传 harness 直接报错（E 的覆盖判据按单轮池
名次设计，叠加口径未验证，不赌）。

**边界行为**：查询切词空（纯标点）⇒ `degenerate=True`、装 k_min 条；
问题词面在池内一条都覆盖不到（`reachable=0`）⇒ **不是** degenerate，装
k_min 条（两种退化语义在 trace 里可区分）；store 无 `render_texts` ⇒ 覆盖
统计无从下手，同 reachable=0 路退化，不报错。

**离线用例**：`tests/test_evidence_gate.py`（20 例，假 store + 真镜像库 +
端到端 mini 数据集，零网络零 LLM）。缺省旗标回归用基线 commit 原文件对照：
真数据前 5 题 + mini 3 题输出逐字节一致。

**结论归属（写给未来读这份码的人）**：`--gate coverage` 能否取代固定
k=20、target/k_min/k_max 缺省值是否合适，**由主脑全量复跑（500 题，对照
固定 k=10 与 k=20、同 reader/judge 同 limit、看 per_type）裁决** —— 本仓
代码与 README 只提供机制与诊断字段，不构成结论。

## G 形态：会话摘要中间层（session summary injection，每会话一条整墙预览）

**机制**：`summarize.py` 不换检索器 —— 每题的**每个会话**预生成一条 LLM
摘要，作为**额外记忆条目**混入库：键 ``SUMM:<sid>``、tags 含 ``sess:<sid>``
与 ``kind:summary``（键前缀与标签**双保险**）。检索侧任何按 sess 归组的
逻辑自动把它归进本会话的组 —— 基准臂走 ``SessionAggregator`` 的
``session_of`` 映射、生产 F 装法走 ``sess:`` 标签，两路同值；会话内时序按
``turn_no=0`` 排在真轮次之前（预览板置顶）。F 装法下它以「一条顶十条」的
密度参与限槽填充 —— 装进窗口的不再全是碎砖，多了一块整墙的预览板。

**与 F 的关系（容量 vs 密度）**：F（限槽聚合 + 放大池，85.1）修的是
「装不下」—— 窗口槽位跨会话公平分配；G 修的是「装进去的都是碎砖」——
每个槽位里的信息密度。两者正交可叠加：``--summarize --agg session --k 20``
即 G 臂推荐组合（摘要与 ``--agg/--gate/--multihop`` **不互斥**，它是加料
不是换装法；与 ``--mode score/judge`` 阶段无关）。

**旗标用法**：`run_bench.py` / `lme_run_pg.py` 加 `--summarize`（开关）+
`--summary-base-url/--summary-model/--summary-key-file`（OpenAI 兼容
chat/completions，judge.py 同款参数风格，密钥只从文件读）+
`--summary-timeout`（缺省 60s）+ `--summary-cache-dir`（缺省
``<out>/summ_cache/``）。**缺省关 ⇒ 行为与基线逐字节一致**（retrieval 行无
``summ`` 字段、库里无 SUMM 键；fixture 回归锁在
`tests/test_summarize.py`）。开启时 `retrieval.jsonl` 每题行新增 ``summ``
计数字段：`{sessions_total, sessions_done, failed, cached_hits}`（数字卫生
全 int；failed 高 ⇒ 摘要模型/网络不稳，宁缺毋滥语义生效中）。

**失败语义（宁缺毋滥，红线级）**：单会话摘要调用失败（网络 / HTTP 非 200 /
响应形状坏 / 坏 JSON / 空正文）⇒ 该会话**不产摘要条目**，trace 记
``failed``，stderr 记定位，不挡题 —— **绝不重试超过 max_retries（钉死 2
发）、绝不用模板话填假摘要**。坏摘要比没有更毒：一条错误或幻觉的「整墙
预览」会以高密度挤占检索窗口，污染 reader 视野且难以从分数上归因。失败
不落缓存（可能只是网络抖动；缓存失败等于永久放弃重试机会）。

**磁盘缓存（断点续跑的关键）**：缓存键 = sha256(question_id|sid|model) 前
16 hex（原文不进文件名），文件带 ``model`` 字段双保险（换模型复用同 out
目录按 miss 重生成）。命中不发请求 —— 500 题 × 平均会话数（oracle 实测
~1.9 会话/题，最重题几十个会话）≈ **~950 次轻量调用**（预算公式：题数 ×
平均会话数 × ~1；任务书按重尾分布估 4000 次 —— 以缓存目录文件数为准），
一次跑完不挂是奢望，中断后重跑靠缓存秒回已完成的会话。

**离线用例与演示**：`tests/test_summarize.py`（23 例，stub LLM —— ask 注入
callable + stdlib 假服务两条路，零真网络）。demo：
`demo_summarize.py`（3 题端到端，RC=0 打印 `DEMO_SUMM=PASS`）。

**生产前置（须 G 臂全量坐实才谈接线）**：本形态目前**只在基准 harness
里**，主包 `src/` 一律未动。接线门槛：LongMemEval 全量（500 题）G 臂
（推荐 `--summarize --agg session --k 20`，对照 F 纯装法同 reader/judge 同
limit）**总分净增益 ≥ 4 点噪声地板**，且 per_type 上不伤 single-session
类；否则宁可不开 —— 摘要中间层的收益假设是「密度」，若真数据上不成立，
多出来的调用与摘要延迟就是纯成本。
