# KB 检索评测台（kb_eval_harness）

50 题 golden set + recall@k / nDCG@10 / MRR@10，量 `kb.service.search_documents`
的检索质量。**全程只读**：只调 `search_documents`（仅 SELECT），写语句由
数据库服务端拒绝，评测污染不了知识库这件事由 PG 保证，不靠调用方自觉。

## 怎么跑

```bash
# ① 只校验 golden 集（不连库）。语料（默认 ~/kb_eval_corpus.json，--corpus 可指路径）
#    缺失 ⇒ 直接 exit 2（r2 修假绿灯）。
python3 scripts/kb_eval.py --golden evals/golden_kb_50.json --validate-only
# ② 真跑：--config 走 keepsake 配置，或 --dsn 直给（隔离 schema 再加 --schema）
python3 scripts/kb_eval.py --golden evals/golden_kb_50.json \
    --config ~/.config/keepsake/config.json --k 1,5,10 --out /tmp/kb_eval.json
```

输出：`--out` 的 JSON 快照（meta / metrics / 逐题 `{qid, query,
rank_of_first_hit, hits, mode}`）+ 同名 `.txt` 人读版。快照只落 `--out`
指定路径（仓库外），脚本不写任何表、不建临时表。

## meta.mode —— 检索路留痕

`search_documents` 回包的 `mode`（`seg` 分词路 / `hybrid` 词法+向量 /
`hybrid+rerank` 再加重排）逐题透传，聚合进 `meta.mode`（首题值）与
`meta.modes`（全量去重列表）。无 embedding 列的隔离 schema 恒 `seg`。
只读证明：DSN 追加 `options='-c default_transaction_read_only=on'`
（libpq 会话级只读，写语句由**服务端**拒绝；照 `scripts/recall_eval.py`
同一把尺子），追加逻辑在 `kb_eval.py::force_readonly_dsn`，
进 JSON `meta.read_only` 留痕。两种 DSN 形状都支持：conninfo
（`host=… dbname=…` 追加空格键值）与 URI（`postgresql://…` 追加
`?options=-c%20default_transaction_read_only%3Don` —— URI 拼空格会被 libpq
当 dbname，必须走 query 参数）。

## 指标口径

检索是 chunk 级命中，指标一律在 **doc 级去重**后的序列上算（保序、首次出现
位次；doc_id 转字符串比对）：`recall@k` = 前 k 条含相关 doc ⇒ 1（每题唯一
相关，故 0/1）取平均；`ndcg@10` = 二值 DCG/IDCG（增益 `1/log2(位次+1)`）；
`mrr@10` = 首个命中位次的倒数。单题异常记 `error` 不拖垮整轮，分母只算跑通
的题。`--limit`（默认 30）= 每题检索条数；`--validate-only` 不连库。

## 出题纪律（r2）

**词元口径**（校验器 / 测试 / 自检脚本共用一份实现，`kb_eval.py::title_overlap_ratio`）：
ASCII 小写 `[a-z0-9]+` 按词切 + 每个汉字单字；重合率 = `|query ∩ 标题| / |query|`。

1. **中文提问**：query 必须含汉字，长度 8–40 字（可夹英文专有名词）；
2. **不许拿标题原文当 query**：与相关 doc 标题（去 `xxx · ` 前缀、目录路径、
   扩展名、`教你炒股票NN：` 章节号）的词元重合率 **< 50%**，validate 当场打回；
3. **从 body 语义改写**：写人在真实场景会怎么问的一句话，不照抄 body 连续 ≥12 字；
4. **难度分布**：真跑 recall@1 ∈ [0.50, 0.95] —— 全 1.0 = 题太易零判别力，
   < 0.50 = 题脱离 body 用词。seg 路要求全部查询词元落同一块（text_seg 对齐
   + AND 复核），query 用词必须是相关 doc 某一块里真实出现的词元；纯英文
   doc 无中文词元，对应题结构性 0 命中（检索能力边界，不是题错）。

## seed 集维护规则

golden 在 `evals/golden_kb_50.json`，schema：
`[{"qid":"q01","query":"…","relevant":[<corpus 的 id 整数>]}]`。新增文档后
**替换旧题**而不是无脑加（恒 50 题、跨轮可比）：1. 新题的 `relevant` 必须指向**语料里真实存在的 doc id**（`--validate-only`
   会对照 `/home/claude_user/kb_eval_corpus.json` 校验，语料缺失即失败）；
2. **query 用正文里真实出现的词**（自然改写 ≠ 同义词替换）：seg 路是
   「OR 召回 + 单 chunk 全词 AND 复核」，查询词元须与**同一块**的 `text_seg`
   词元对得上 —— 同义词/概括词会整题静默 0 命中。出题后先真跑一遍确认
   不是全 0，再归因（检索差还是题措辞差）；
3. 每题 `relevant` **恰好 1 个** id；同一 doc 最多 2 题；qid 唯一。

## 单测

```bash
pytest tests/test_kb_eval.py -q   # 指标手算对表 + 校验器 + 假检索器注入 + r2 三块
```
