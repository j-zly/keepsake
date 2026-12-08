"""与后端无关的检索共用逻辑 —— PostgreSQL / SQLite 两个后端**共用同一份实现**。

**这是批 2 的架构重点**：检索后处理（RRF 融合 / v2 过滤 / 综合重排 / 批量载入）
与「排序权重公式」都是纯函数逻辑，只跟候选 dict 的形状有关，与后端怎么把候选取出来
无关。两个后端各自抄一份 = 两边迟早漂移，且上层 `_rrf_fuse` / `_rerank_with_decay`
按同样的键取值，一漂移就**静默错排**（不报错，只是排出来的东西不对）。

因此这里以**普通模块函数**（不是 mixin / 不是基类）存在，两个后端在类体里直接
绑定同一个函数对象：

    class PgStorage(StorageBase):
        _rrf_fuse = rrf_fuse            # ← 不是 def，是别名
    class PgStorage(StorageBase):
        _rrf_fuse = rrf_fuse            # ← 同一个对象

好处：`PgStorage._rrf_fuse is SqliteStorage._rrf_fuse` 恒为 True（测试直接断言对象
身份），且 AST 里全仓只有一处 `def`（不能出现「同名两份实现」）。

每个函数以 `storage`（self）为第一参，因为它们要读 `self._final_limit` /
`self._decay_half_days` 等实例权重。真正跟后端有关的部分收敛成两个**必须由每个后端
提供的小钩子**（都很薄，各 5~10 行）：

  * `storage._fetch_superseded_by(keys) -> {key: superseded_by}`   读封边标记
  * `storage._fetch_fragments(keys) -> {key: fragment_dict}`       批量读碎片

其余全部共用。`storage.py` / `storage_pg.py` 都 `import keepsake.storage_shared`，
两者之间**不互相 import**（storage_pg 只在文档里说明它对齐 storage 的语义）。

历史上这些函数是 `RedisStorage` 的私有方法（2026-09 引入），本模块只是把它们搬到"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

# 日志名**钉在搬家前的模块名上**：logger 名是对外可观测行为（外部 log 配置、
# caplog 过滤都按名找），搬目录不改名，否则等于悄悄改行为。
logger = logging.getLogger("keepsake.storage_shared")

# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
#
# 为什么从「硬上限 600」改成「可配置地板」：
#    600 当年是「有效记忆通常 <600 字」的防噪音经验值，但生产实测有 **103 条
#    600–2408 字符的正经结构化长条目**因此**整条隐身** —— 条目 `get` 取得到、
#    当产品边界 ⇒ 改成**可配置地板**，缺省 5000（生产现量全部放进来），
#    真超长（>地板）仍按噪音滤掉。
#
#    长度惩罚**不另加权重**：交给 BM25 自身的文档长度归一（b=0.75），
#    打分链路（BM25 / RRF / rerank）零触碰。
#
#    两后端**同一把尺**：PG 的 WHERE 谓词、SQLite 的 WHERE 谓词、（历史）Redis 的
#    Python 侧 `continue` —— 判据只有一句「超了就是噪音」，但**必须单点**：
#    三处各写一遍必然漂移（改了一边忘了另一边 ⇒ 两库召回面不一致）。
#
#    配置键：`config.json` 的 `retrieval.max_content_len`（顶层 `max_content_len`
#    也认，`retrieval` 节优先）。非法值 / 缺失 ⇒ 回落缺省并告警。

#: 检索面长度地板缺省值（生产现量最长 2408 字符 ⇒ 5000 全部放进来）。
DEFAULT_MAX_CONTENT_LEN = 5000

#: 长度告警去重表（同一进程内同一原因只告警一次 —— 配置每会话解析一次，
#: 不去重就是每会话刷一条同样的 WARNING）。
_LENFLOOR_WARNED: set = set()


def is_noise_length(content_len: int, max_len: int) -> bool:
    """正文长度是否超过检索面地板（超过 ⇒ 视为噪音，**不进检索面**）。

    **唯一判据**：两后端的 SQL 谓词与（历史）Redis 的 `continue` 都吃它。
    """
    return int(content_len) > int(max_len)


def content_len_clause(max_len: int) -> str:
    """检索面长度谓词的 **SQL 片段**（PG 与 SQLite 方言同形：`length(content)`）。

    两个后端各写一遍 f-string 必然漂移（改一边忘另一边 ⇒ 两库召回面不一致）。
    """
    return f"content <> '' AND length(content) <= {int(max_len)}"


def _warn_lenfloor_missing() -> None:
    """「配置里没有这个键」的告警（每进程一次）。"""
    if "missing" in _LENFLOOR_WARNED:
        return
    _LENFLOOR_WARNED.add("missing")
    logger.warning(
        "keepsake: retrieval.max_content_len 未配置，检索面长度地板回落 %d",
        DEFAULT_MAX_CONTENT_LEN,
    )


def _warn_lenfloor_invalid(raw: Any) -> None:
    """「配置里这个键是非法值」的告警（每进程每值一次）。"""
    key = f"invalid:{raw!r}"
    if key in _LENFLOOR_WARNED:
        return
    _LENFLOOR_WARNED.add(key)
    logger.warning(
        "keepsake: retrieval.max_content_len=%r 非法，检索面长度地板回落 %d",
        raw, DEFAULT_MAX_CONTENT_LEN,
    )


def resolve_max_content_len(raw: Any, *, default: Optional[int] = None) -> int:
    """把配置值 / 构造参数解析成检索面长度地板。

    非法值（bool / 非整数 / 非「整数形态的字符串」/ ≤0）⇒ 回落缺省并**告警**
    （对齐 provider 侧 `retrieval.core_char_budget` 的「非法值回落+告警」纪律）。
    `None`（未配置）⇒ 回落 `default`（缺省即 `DEFAULT_MAX_CONTENT_LEN`）。
    """
    floor = DEFAULT_MAX_CONTENT_LEN if default is None else int(default)
    if raw is None:
        return floor
    # bool 是 int 的子类 ⇒ 必须先拒（`int(True)` == 1 会被当成「地板 1 字符」）
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        _warn_lenfloor_invalid(raw)
        return floor
    try:
        n = int(str(raw).strip())
    except ValueError:
        _warn_lenfloor_invalid(raw)
        return floor
    if n <= 0:
        _warn_lenfloor_invalid(raw)
        return floor
    return n


def max_content_len_from_config(cfg: Optional[Dict[str, Any]]) -> int:
    """从 config.json 读检索面长度地板 —— **唯一配置源**。

    取 `retrieval.max_content_len`（优先）或顶层 `max_content_len`；
    缺失 ⇒ 回落缺省并告警一次；非法 ⇒ 回落缺省并告警（见 `resolve_max_content_len`）。
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    retrieval = cfg.get("retrieval")
    raw = retrieval.get("max_content_len") if isinstance(retrieval, dict) else None
    if raw is None:
        raw = cfg.get("max_content_len")
    if raw is None:
        _warn_lenfloor_missing()
        return DEFAULT_MAX_CONTENT_LEN
    return resolve_max_content_len(raw)

# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
#
# 为什么要有这一节：改前**文档侧与查询侧走的是两套分词**，是「有索引却查不到」
#   的第一号成因（生产实测：`search_bm25("StrategyCompare")` 返 0 条，而同一条碎片
#   `content_tsv @@ plainto_tsquery('simple','回测')` = true）。
#
#   文档侧：`_tsv_tokens` / `_tok_string` = `jieba.lcut` 后交给 PG `to_tsvector('simple')`
#           或 SQLite `unicode61` —— 两边都会**再按 `\w+` 切一刀**（连字符/括号都被切掉）。
#   查询侧：`segment_query` 对**纯英文查询直接 `query.split()`、根本不过 jieba**，
#           且原样保留了 `2026-09-22`、`（` 这类带符号的整块 → 索引里压根没有这个 lexeme
#           ⇒ 该词恒 0 命中，而整条查询因为还有别的词命中而「看起来正常」。
#
# 本节把口径钉成**一份实现**：文档侧与查询侧都调 `tsv_lexemes` / `query_lexemes`，
# 查询词在建 tsquery / FTS MATCH 之前先归一成与索引**逐字同形**的词元。
# 三条约束：
#   1. 零新依赖 —— 只用已在依赖里的 jieba + 标准库 `re`；
#   2. 词典必须一致 —— 两侧都依赖 `splitter` 导入时加载的 jieba 自定义词典；
#      词典文件缺失时**显式 logger.warning**，绝不静默退回另一套分词（见 `tsv_lexemes`）；
#   3. 只增不减 —— 查询词归一**只把一个词拆成若干子词**（超集），
#      召回面只会变大，不会把原来能命中的词删掉。

#: 与 PG `to_tsvector('simple')` / SQLite `unicode61` 的词元口径逐字对齐：`\w+`。
LEXEME_RE = re.compile(r"\w+", re.UNICODE)

#: jieba 自定义领域词典路径（与 `splitter._DOMAIN_DICT` 同一份，见该模块注释）
_DOMAIN_DICT = Path.home() / ".config" / "keepsake" / "jieba_dict.txt"
_dict_warned = False


def warn_if_domain_dict_missing() -> bool:
    """jieba 自定义领域词典不存在 ⇒ **只告警一次**的 WARNING，返回是否缺失。

     为什么必须显式告警：文档侧与查询侧都靠这份词典把「回测」这类领域词切成
    一个整词。词典缺失时两侧**仍然用 jieba 默认词典**（不是另一套实现，但切法会漂），
    而漂了的直接后果是「入库时切成 A、查询时切成 B」⇒ 静默 0 召回。
    这类问题不报错、不打日志就完全不可见，所以这里明确说出来。"""
    global _dict_warned
    if _DOMAIN_DICT.exists():
        return False
    if not _dict_warned:
        _dict_warned = True
        logger.warning(
            "keepsake: jieba 领域词典缺失（%s）—— 退回 jieba 默认词典。"
            "分词口径仍与索引侧同源（同一份 tsv_lexemes），但领域词切法可能与入库时不同，"
            "易表现为「有索引却查不到」。生成词典：PgStorage/SqliteStorage.generate_jieba_dict()",
            _DOMAIN_DICT,
        )
    return True


def tsv_lexemes(text: str, stem: bool = True) -> List[str]:
    r"""正文/查询 → tsvector 词元（**分词口径的唯一实现**，入库与查询共用）。

    口径 = `domain.splitter.segment_lexemes`：**ASCII 词先摘出（不过 jieba）**，
    其余段才进 jieba 切；再按 `\w+` 取词元（PG `to_tsvector('simple')` 与
    SQLite `unicode61` 本来就这么切，提前切只是为了让 Python 侧的
    doclen/tf/df 计数与索引侧的词元逐字对齐）。

    用户词典里一有英文条目/碎片，整句英文就被切成 "vis" / "it" / "ed" 这类碎块
    ⇒ 索引侧存碎片、查询侧发整词 ⇒ 恒 0 命中（且不报错、不告警）。
    分词管道挪到 `domain/splitter.py` 单点实现（那里是 domain 层，不许反向
    import core ⇒ 词元正则另列一份，`LEXEME_RE` 与它逐字同形）。

     `stem=True`（默认）：**英文词元追加 Porter2 词干化**（`splitter.stem_english`）
    —— 这是「索引侧」那一半，与查询侧 `query_lexemes` 调**同一个函数**
    （对称铁律，见 domain/splitter.py 的注释）。
    `stem=False` 用于**标签流**（标签是精确逗号边界判据，词干化会破坏它）。"""
    warn_if_domain_dict_missing()
    from ..domain.splitter import segment_lexemes       # noqa: PLC0415 — 避免加载期环
    return segment_lexemes(text or "", stem=stem)


def query_lexemes(terms: List[str]) -> List[str]:
    """查询词列表 → 与索引**逐字同形**的词元列表（保序去重）。

    改前查询词原样进 tsquery / FTS MATCH，`2026-09-22`、`回测（` 这类带符号的整块
    在索引里不存在对应 lexeme ⇒ 恒 0 命中。这里按 `LEXEME_RE` 拆成子词（超集），
    再丢掉纯符号词元（拆完可能只剩标点）与纯数字里长度 ≤ 2 的碎渣（`09`/`22` 这类
    日期残片，留着只会把候选池灌满噪声）。**只增不减**：原来能命中的词一个都没丢。

    （`splitter.stem_english`，与索引侧同一个函数）⇒ 查 "runs" 能命中索引里的
    "run"（索引侧 "running" 也存成 "run"）。
     **为什么原形那一枚还留着**（不是二选一）：存量行的 `content_tsv` 还没重算
    （重建脚本未跑）时，索引里是**未词干化**的旧词形；只发词干 ⇒ 那批数据在重建
    前**一条都搜不到**（单边词干化 = 召回全废）。原形留着 ⇒ 新旧两种索引都能命中，
    召回面只增不减（同本节「只增不减」的老纪律）。"""
    from ..domain.splitter import stem_english           # noqa: PLC0415 — 避免加载期环

    out: List[str] = []
    seen = set()
    for t in terms or []:
        for lex in LEXEME_RE.findall(str(t)):
            low = lex.lower()
            if not low or low in seen:
                continue
            # 拆完只剩标点的、以及 ≤2 位纯数字（日期残片）：索引侧词元存在但
            # 毫无区分度，命中它等于把候选池灌满噪声。
            if not any(ch.isalnum() for ch in lex):
                continue
            if low.isdigit() and len(low) <= 2:
                continue
            seen.add(low)
            out.append(lex)
            # 词干那一枚（英文才有效；中文/数字原样返回 ⇒ 不会重复入列）
            st = stem_english(lex)
            sl = st.lower()
            if sl and sl != low and sl not in seen:
                seen.add(sl)
                out.append(st)
    return out


# ---------------------------------------------------------------------------
# 排序权重常量（原本写在 storage.py 模块顶部，两个后端共用同一份定义）
# ---------------------------------------------------------------------------

#: **零命中救援档**（子串匹配，见 PG 的 `_trgm_fallback_rows` / SQLite 的
#: `_like_fallback_rows`）的**常数分**。
#:
#:  为什么是常数：子串命中没有 tf / doclen / df 口径 ⇒ BM25 公式用不了；
#:    而「检索融合评分（RRF / BM25 公式）不动」是硬约束 ⇒ 不在这里新造一套
#:    打分公式，只给一个固定值，让这些行能过 v2 的相似度地板（0.05）。
#:  它**只在主路零命中时**出现 ⇒ 不与任何 BM25 分同场比较。
TRGM_FALLBACK_SCORE = 1.0

DECAY_HALF_DAYS = 60                     # 时间衰减半衰期（天）
FEEDBACK_POSITIVE_BOOST = 1.3           # 正反馈 ×1.3
FEEDBACK_NEGATIVE_PENALTY = 0.5         # 负反馈 ×0.5
HOT_TOPIC_BOOST = 1.2                   # 命中热门话题 ×1.2
HOT_TOPIC_DECAY_HALF_DAYS = 30          # 热门话题时间衰减半衰期（天）

# 检索产出的 fragment 里固定会出现的字段（后端共用的结果形状）。
# 上层 `_rrf_fuse` / `_apply_v2_filters` 按同样的键取值，增删字段必须同步改这里。
FRAGMENT_FIELDS = (
    "content", "tags", "category", "source", "created",
    "sentiment_score", "sentiment_label", "feedback_score",
    "invalid_at", "valid_until", "entities", "fragment_type",
)

# **检索结果**的字段集（两后端必须逐字同形）。
# `apply_v2_filters` 的「第五道」要按 fragment 自身的 valid_until 当场判
# 「过期 ⇒ 降级 + 剔除」；不读它就无法判断。`_load_fragments_by_keys` 之前
# 只为「新版继承旧版名次」临时加载，**不动这条字段集合**。
SEARCH_FIELDS = (
    "content", "tags", "category", "source", "created",
    "sentiment_score", "sentiment_label", "feedback_score",
    "invalid_at", "valid_until", "entities", "fragment_type", "applicability",
)

# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
#
# 改的是什么：原来「顶掉」只有单向的 `superseded_by`，检索侧只能靠它**逐条剔除**，
# 既排不出链身也回溯不了「谁顶了谁」。这里补齐双向 + 链头 + 作废原因 + 适用条件。
#
# 四根列两后端同款（PG / SQLite 都是真列）：
#   is_latest         链头标记。'1'/1 = 链头（当前有效），'0' = 链身（已被顶掉）。
#                     **老行 NULL 视为链头**（迁移前写的行没人知道它是链头还是链身，
#                     猜成「链身」会把存量记忆整批从检索里抹掉 ⇒ 宁多不少）。
#   supersedes        反向链：JSON 数组，存「本条顶掉了哪些旧 key」。
#   supersede_reason  作废原因（调用方给的，没有就是空串）。
#   applicability     适用条件，自由文本多行 "key: value"（环境无关的记忆留空）。
CONTRACT_V2_COLUMNS = ("is_latest", "supersedes", "supersede_reason", "applicability")

#: 检索侧「只要链头」的 SQL 判据（PG / SQLite 共用一份拼法，逐字对齐）。
#: `COALESCE(..., '1')` 就是「老行 NULL 视为链头」这条纪律的落点。
#:  **只加在检索侧**（`_search_filter_sql`）：常驻层（`list_by_tag` 的 core 列表）
#:    **故意不加** —— 历史 core 条目照常可见，链身与否是「进不进检索」的事，
#:    不是「还算不算一条记忆」的事。加在这里会让老 core 列表凭空少条目。
CHAIN_HEAD_SQL = "COALESCE(is_latest, '1') <> '0'"

#: 老库未迁移这四列时的修复 SQL —— **只报给人看，代码不擅自 ALTER 生产表**。
#: （脚本落在 `docs/sql/20261018_contract_v2.sql`）。
CONTRACT_V2_MIGRATION_HINT = (
    "ALTER TABLE ks_fragment ADD COLUMN IF NOT EXISTS is_latest text NOT NULL DEFAULT '1'; "
    "ALTER TABLE ks_fragment ADD COLUMN IF NOT EXISTS supersedes text NOT NULL DEFAULT ''; "
    "ALTER TABLE ks_fragment ADD COLUMN IF NOT EXISTS supersede_reason text NOT NULL DEFAULT ''; "
    "ALTER TABLE ks_fragment ADD COLUMN IF NOT EXISTS applicability text NOT NULL DEFAULT '';"
)

#: DELETE 路径的 sentinel（`superseded_by='__void__'`）：旧记忆被作废但**不写新事实**。
#: 原来这个字面量在 pipeline.py 与三个存储后端各写一遍 —— 四个地方必须永远相等，
#: 现在它是本模块的唯一定义处（`pipeline.VOID_KEY` 转调这里，旧导入路径不变）。
VOID_KEY = "__void__"


def append_supersedes(existing: Any, old_key: str) -> str:
    """反向链「追加」：把 `old_key` 并进已有的 `supersedes` 值，返回新的 JSON 数组串。

    为什么是追加而不是覆盖：`supersedes` 一条记忆可能顶掉**多条**旧条
    （pipeline 的 `_do_update` 先调 `set_supersedes` 再调 `supersede_fragment`，
    两步写同一根列）—— 覆盖式会把前一步写进去的 key 抹掉，链就断了。

    为什么容忍非 JSON 的历史值：契约 v2 之前 `supersedes` 存的是**裸 key 串**
    （不是数组）。老库里就是那个形态，解不开就当「单元素列表」读进来，
    写回时补成数组 —— 读-改-写一次就自愈，不为一行老数据跑迁移。
    """
    keys = parse_supersedes(existing)
    if old_key and old_key not in keys:
        keys.append(old_key)
    return json.dumps(keys, ensure_ascii=False)


def parse_supersedes(existing: Any) -> List[str]:
    """`supersedes` 值 → key 列表（**只读不改**；写回用 `append_supersedes`）。

    容忍两种历史形态（与 `append_supersedes` 同一把尺子）：
      * 契约 v2 之后 = JSON 数组 `["key1","key2"]`；
      * 契约 v2 之前 = **裸 key 串**（解不开就当「单元素列表」读）。

     单点化的理由：控制台要画「演化链」就得读回这根列，解析规则必须与写侧
    逐字同源 —— 两处各写一份，链在控制台上就会**断一截**（写的明明是数组，
    读出来当裸串，于是只认得第一个 key）。"""
    raw = (existing or "").strip() if isinstance(existing, str) else ""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return [raw]                           # 老形态：裸 key 串
    if isinstance(parsed, list):
        return [str(k) for k in parsed]
    return [str(parsed)]


def is_chain_head(value: Any) -> bool:
    """`is_latest` 是否表示**链头**（当前有效、应被召回/被去重基准）。

    字段缺失（老数据没有链概念）/ 空串 / `'1'` 一律算**链头** ⇒ 只有明确
    写成 `'0'` 才算链身。理由与 `CHAIN_HEAD_SQL` 的 `COALESCE` 同一个：
    判错方向要是「老数据当成链身」，那一次迁移就把存量记忆整批从检索里抹掉。
    bytes（decode_responses=False）一并认。

    `COALESCE(is_latest, '1') <> '0'` 现在都收口到这里 + `CHAIN_HEAD_SQL`，
    「链头 vs 链身」这条判据整个仓库只允许这两个出口说。"""
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    return str(value or "1").strip() != "0"


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
#
# **为什么是乐观并发（CAS），不是悲观锁**：共享记忆被多个代理同时读写，
#   悲观持有锁会引出「孤儿锁 / TTL / 续期 / 崩溃释放」一整套子系统，而代理
#   随时可能被杀掉 ⇒ 锁会跟着进坟墓。乐观并发只多存一列：读的时候把 rev
#   带出来，写的时候声明 expected_rev，对不上就**拒绝并回最新内容**，
#   让代理自己重新读、合并后再提交。
#   思路来源：HTTP 的 ETag / If-Match、CouchDB 的 _rev。
#
#: rev 列名（两后端同名：PG / SQLite 都是真列）。
REV_COLUMN = "rev"

#: 存量行的 rev：ALTER 补列时统一落 '1' ⇒ 迁移后行为与迁移前逐字一致。
DEFAULT_REV = "1"


def rev_of(row: Any) -> str:
    """取一条碎片的 rev（缺列 / 空值 ⇒ '1'）。

     **缺列环境容错**：老库未迁移时读路径根本 SELECT 不到 rev（列清单被
    剔掉了）⇒ 这里兜成 '1'。调用方拿到的是「和迁移前一样」的版本号，
    不会因为缺列而把所有写都拒掉（那等于全库只读，比不做还糟）。"""
    if isinstance(row, dict):
        value = row.get(REV_COLUMN)
    else:
        value = row
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    text = str(value or "").strip()
    return text or DEFAULT_REV


def next_rev(rev: Any) -> str:
    """下一个版本号 = 当前版本号 + 1（非数字 ⇒ 回落 '2'，不抛）。

    为什么宽容：rev 是 text 列（不是 int），历史值可能是任何东西；解析不出来
    就当它是第 1 版。**冲突判定靠的是「相等」不是「大小」**，所以版本号解析
    失败不会造成静默覆盖 —— 顶多让两个并发写都判成冲突（安全方向）。
    """
    text = str(rev or "").strip()
    try:
        return str(int(text) + 1)
    except (TypeError, ValueError):
        return "2"


#: 意图惰性过期后打上的「已过期事实」标签（Hy-Memory 移植语义）。
#: 检索读到「带 valid_until 且已过期」的条目时降级落此标签；下次当普通事实召回。
EXPIRED_FACT_TAG = "expired_fact"


def _parse_iso_dt(value: Any) -> Optional[datetime]:
    """把 ISO 时间串解析为带 tz 的 datetime；解析失败返回 None（fail-open）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    # fromisoformat 在 3.11 之前不认 'Z' 后缀；老行可能落成这种形态
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def is_intent_expired(fragment: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    """`fragment["valid_until"]` 是否已过期（now >= valid_until）。

    没设 valid_until / 解析失败 ⇒ 视为未过期（普通事实，**不该**走降级路径）。
    """
    if not fragment:
        return False
    vu = fragment.get("valid_until") or ""
    if not vu:
        return False
    vu_dt = _parse_iso_dt(vu)
    if vu_dt is None:
        return False
    return vu_dt <= (now or datetime.now(timezone.utc))


def downgrade_expired_intent(
    storage: Any,
    fragment: Dict[str, Any],
    now: Optional[datetime] = None,
) -> bool:
    """惰性降级过期意图：valid_until 清空 + 打 `expired_fact` 标签（fail-open）。

    读路径顺手做（Hy-Memory `_retrieval/intention.py` 移植语义）：
      * 「带 valid_until 且已过期」⇒ 本次召回里**当场**降级（不依赖定时任务）
      * valid_until 清空 ⇒ 下次当普通事实召回
      * tags 加 `expired_fact` ⇒ 保留语义提示（不挡其他 consumer）

    返回 True = 成功降级；False = 失败（不抛异常，绝不冒到检索路径）。
    """
    if not fragment or not fragment.get("_key"):
        return False
    if not is_intent_expired(fragment, now=now):
        return False
    key = fragment["_key"]

    # 读现有 tags，避免覆盖（tags 是逗号串，见 storage_shared.tag_match_sql 的说明）。
    # 读失败时**也**写入 expired_fact（兜底单标签）—— valid_until 是核心动作，
    # tags 是语义提示，fail-open 不该把后者整个丢掉。
    new_tags: Optional[str] = None
    try:
        existing = storage.get_fragment(key)
        if existing is not None:
            tags_str = (existing.get("tags") or "") if isinstance(existing.get("tags"), str) else ""
            tag_list = [t.strip() for t in tags_str.split(",") if t.strip()]
            if EXPIRED_FACT_TAG not in tag_list:
                tag_list.append(EXPIRED_FACT_TAG)
            new_tags = ",".join(tag_list)
    except Exception as e:      # noqa: BLE001
        logger.debug("storage_shared: 读 tags 失败（fail-open，单标签兜底）: %s: %s",
                     type(e).__name__, e)
        new_tags = EXPIRED_FACT_TAG

    fields: Dict[str, Any] = {"valid_until": ""}
    if new_tags is not None:
        fields["tags"] = new_tags
    try:
        ok = storage.update_fragment_fields(key, fields)
    except Exception as e:      # noqa: BLE001
        logger.debug("storage_shared: 惰性降级写回失败（fail-open，检索不受影响）: "
                     "%s: %s", type(e).__name__, e)
        return False
    if not ok:
        # 列缺 / key 不存在等情况：debug 留痕，但绝不让检索冒错
        logger.debug("storage_shared: 惰性降级写回无更新（key=%s）", key)
    return True

# 「新版继承旧版名次」按 key 载入的 fragment 缓存（进程级 60s TTL）
# 这些条目是稳定内容、量小，缓存避免重复往返。
_FRAG_CACHE: Dict[str, Any] = {"ts": 0.0, "data": {}}
_FRAG_CACHE_TTL = 60.0


# ---------------------------------------------------------------------------
# 评分时钟（可冻结）—— 只管算分，不管写库
# ---------------------------------------------------------------------------
_SCORING_NOW: Optional[datetime] = None


def scoring_now() -> datetime:
    """评分路径统一读这里的时间。**默认 = 真实墙钟，与引入本函数之前逐字一致。**

    的热词衰减都以「查询那一刻」求值 ⇒ 同一行两次查询分数就不同；两条 `bm25`/`sim`
    逐位相同、只差 1e-7 级衰减项的行，**1.5 秒内会互相穿过**（诊断实录：round0
    A 领先 5.2e-8、round1 B 反超 1.3e-8）⇒ 评测「同题连跑 3 轮 key 序列逐字相同」
    偶发失败。评测器用 `frozen_scoring_now()` 把时钟钉死即可复现；生产不冻结。

     写路径（`store()` 落 `created`、timeline/时间戳落库）**不许**读本函数 ——
    冻住写时间会污染数据。只有「按当前时间算权重」的读路径才走这里。"""
    return _SCORING_NOW if _SCORING_NOW is not None else datetime.now(timezone.utc)


def scoring_now_ts() -> float:
    """`scoring_now()` 的 unix 秒 —— 供 `hot_topic_weighted_hits(now_ts=...)` 这类要秒的调用。"""
    return scoring_now().timestamp()


@contextmanager
def frozen_scoring_now(ts: Optional[datetime] = None):
    """把评分时钟钉在 `ts`（缺省 = 进入时刻），退出即恢复真实墙钟（线程内生效）。

    用法（评测器 / 确定性测试）::

        with frozen_scoring_now():
            ...   # 块内每次重排、热词衰减都按同一时刻算 ⇒ 连跑几轮结果逐字相同
    """
    global _SCORING_NOW
    prev = _SCORING_NOW
    # 不给 ts ⇒ 钉在「进入这一刻的评分时钟」上：外层已冻就沿用外层的值（嵌套冻结
    # 不该悄悄跳回真实墙钟），否则就是取真实墙钟。
    _SCORING_NOW = ts if ts is not None else scoring_now()
    try:
        yield _SCORING_NOW
    finally:
        _SCORING_NOW = prev


# ---------------------------------------------------------------------------
# 纯计算：tag 过滤的 SQL 片段（PG / SQLite 共用同一份）
# ---------------------------------------------------------------------------

#: `tags` 列的**真实落库形态**是**逗号串**（`a,b` / `x,agent:worker`；PG 与 SQLite
#: 实测 `SELECT DISTINCT tags` 见 /tmp/ks_tag_pre.txt），Redis 侧索引也是
#: `tags TAG SEPARATOR ,`（RediSearch 按逗号切 token 后精确匹配）。
#: 所以 SQL 侧的命中判据必须是「**逗号**边界上的完整标签相等」。
#:
#:  历史上这里写的是「**竖线**包裹 + 子串」（`instr('|'||tags||'|', '|tag|')`），
#:    竖线在库里根本不存在 ⇒ 只要该行有第二个标签就永远匹配不上（`tag_filter`
#:    非空时召回恒 0，`agent:` 隔离同病）。现在改成逗号边界，语义对齐 Redis。
#: 用 `instr`/`replace` 而不是 `LIKE`：tag 里的 `%` `_` 不当通配符；
#: `replace(x, a, b)` 两边都有；**取位置的函数名两边不同**：PG 只有 4 参版的
#: `instr(string, substring, start, occurrence)`（PG11+），两参形式不存在
#: （实测 PG 18.6 报 `function instr(text, unknown) does not exist`）⇒ PG 侧必须用
#: `strpos`，SQLite 侧才是两参的 `instr`。
#:
#:            就是 `c, d` 这种形态）。连续多个空格（`a,  b`）不归一，若真出现
#:            再把这两层 replace 套两遍即可 —— 现在不套，避免每行多两次字符串扫描。
_TAG_COL_NORM = "replace(replace(',' || {col} || ',', ' ,', ','), ', ', ',')"


def tag_match_sql(col: str, tags: List[str], placeholder: str,
                  pos_fn: str = "instr") -> Tuple[str, List[str]]:
    """「tags 里含其中任一标签」的 SQL 片段 + 参数（多标签是**并集/OR**）。

    `tags` 必须已按 `_clean_tag` 清理（分隔符/引号/空格都剔掉了，否则会自己造边界）。
    `placeholder` 是驱动占位符：PG 是 `%s`，SQLite 是 `?`；
    `pos_fn` 是取子串位置的函数名：PG 传 `strpos`（PG 没有两参 `instr`），
    SQLite 传 `instr`；两者都返回首个匹配位置，0 = 不匹配。
    """
    if not tags:
        return "", []
    hay = _TAG_COL_NORM.format(col=col)
    sql = "(" + " OR ".join([f"{pos_fn}({hay}, {placeholder}) > 0"] * len(tags)) + ")"
    return sql, [f",{t}," for t in tags]


def tag_not_match_sql(col: str, tags: List[str], placeholder: str,
                      pos_fn: str = "instr") -> Tuple[str, List[str]]:
    """「tags 里**不含**其中任一标签」的 SQL 片段 + 参数（多标签是**交集/AND NOT**）。

    `tag_match_sql` 的否定镜像：hay 的归一、占位符与 `pos_fn` 约定逐字同源
    （两处各写一份必然漂移 —— 漂了的表现是「一边排了一边没排」⇒ 两库召回面
    不一致）。判空 tags ⇒ 空串（调用方一段条件都不拼，与 tag_match_sql 同款）。
    用途：质量地板闸的「suspect 件默认不进检索面」谓词（`_search_filter_sql`）。
    """
    if not tags:
        return "", []
    hay = _TAG_COL_NORM.format(col=col)
    sql = "(" + " AND ".join([f"{pos_fn}({hay}, {placeholder}) = 0"] * len(tags)) + ")"
    return sql, [f",{t}," for t in tags]


# `_tag_not_match_sql` 的旧短名（两后端 import 用它；同一对象，不是第二份实现）
_tag_not_match_sql = tag_not_match_sql


def tags_match_exact(tags: Any, wanted: Iterable[str]) -> bool:
    """「tags 里含其中任一标签」的**行级**判据（`tag_match_sql` 的 Python 镜像）。

    口径逐条对齐 SQL 侧：逗号边界上的**完整标签**相等（`agent:a` 不会命中
    `agent:ab`）；逗号两侧各一个空格的容错也照抄（`_TAG_COL_NORM` 那两轮 replace）。

    用途：Redis 后端的**子串兜底档** —— RediSearch 的查询式表达不了这一层，
    只能在候选取回后用 Python 判（与 `_visible_rows` 同一路的做法）。
    """
    hay = "," + str(tags or "").replace(", ", ",").replace(" ,", ",") + ","
    for w in wanted or ():
        t = str(w).strip()
        if t and ("," + t + ",") in hay:
            return True
    return False


# ---------------------------------------------------------------------------
# 治理保留标签（单一判据：提炼 cron 与控制台写端点共用本节）
# ---------------------------------------------------------------------------
#
# 为什么必须单点（实测事故 + 复发路径）：
#   `core` / `core_candidate` / `shared` / `agent:*` 是**治理保留字** —— 谁
#   能声明它们，等于谁就能决定「这条记忆是否进常驻、是否进候选审核队列、
#   是否归属某个代理」。自动提炼的 LLM 无权声明（它聊到「候选审核」就会
#   自打 `core_candidate`，假申请混进控制台审核队列），控制台的**新增/导入**
#   端点同样无权直打 `core`（进常驻必须走既有条目的 promote 或候选审核）。
#   两处各写一份 set = 迟早漂一份，而漂的那份就是「假申请」的入口。

#: 常驻层标签（core）—— 检索可见性判据用（`RESERVED_TAG_EXACT` 里的同一个词）。
CORE_TAG = "core"

#: 共享层标签（shared）—— 共享层本来就是给人看的，检索侧一直放行。
SHARED_TAG = "shared"

#: 精确相等的保留标签（逗号边界上的完整标签，不做子串误伤：
#: `core_x` / `ycore` / `kind:fact` 都不是保留字）。
RESERVED_TAG_EXACT = frozenset({CORE_TAG, "core_candidate", SHARED_TAG})

#: 前缀即保留的标签族（代理归属由存储层按 `_agent_id` 注入，不是调用方能填的）。
RESERVED_TAG_PREFIX = "agent:"

#:  治理前缀族（sanitize 判定用）：`agent:` 归属 + `tier:` 班车时间线戳 +
#: `core:` 豁免命名空间。S10 造 `core:permanent`/`tier:demote-nominated` 时漏
#: 注意：归属注入/解析（agent_tag、_reattribute）仍单认 `RESERVED_TAG_PREFIX`，
#: 本元组只用于「是不是保留字」的剥离判据。
RESERVED_TAG_PREFIXES = ("agent:", "tier:", "core:")

#: **无归属**条目的归属桶（`daily_counts_by_agent` 契约里的 `"-"`）。
#:  老库里没打 `agent:` 标签的条目归这一桶（前端显示「未标注」）——
#:    不假装它是某个代理写的，也不把它摊到别人头上。
UNATTRIBUTED_AGENT = "-"

#: 的薄版）—— 提炼管线对自己产出的**自评**，声明它们不改变任何人的权限。
#:
#:  为什么它们不是上面那个 `RESERVED_TAG_EXACT` 的同类：治理保留字（`core` /
#:    `core_candidate`）是「谁能声明它，决定一条记忆进不进常驻/审核队列」，谁
#:    声明都危险，所以一律剥；而 `low_confidence` / `context_dependent` 只描述
#:    「这条自己拿不准 / 只在特定语境下成立」—— 它不参与召回、排序、注入判据
#:    （检索渲染层原样透出），因此**受控放行**而不是剥除。
#:
#: 单点定义的理由同上：谁都能声明这两个标签本身就是无害的，但「哪两个是受控的」
#: 若有两份口径，迟早漂出一份「又多放行了一个自造标签」的清单。
META_COGNITIVE_TAGS = ("low_confidence", "context_dependent")


def sanitize_distill_tags(raw: Any) -> str:
    """提炼相（自动写入）标签净化：只放行 `META_COGNITIVE_TAGS`，其余自造标签照剥。

    与 `sanitize_reserved_tags` 的分工：那条判「是不是**治理**保留字」，剥掉 +
    记录；本条判「是不是**受控**元认知标签」，只留白名单里的那几个。两条同时需要
    时（控制台写入）调用方自己串起来 —— 提炼相当前只产生本条的输出。

    剥掉的自造标签**不报错也不记 touched**：自动提炼无权声明任何东西，剥掉继续
    写即可（与提炼侧调 `sanitize_reserved_tags(forbid=())` 同款取舍）。

    `Low_Confidence` 与 `low_confidence` 是两个不同的标签，放行前者的判据只会有
    一处（这里），归一了就等于承认两种写法等价、而全库未必是那么写的。"""
    allowed = set(META_COGNITIVE_TAGS)
    kept: List[str] = []
    for t in (x.strip() for x in str(raw or "").split(",")):
        if t and t in allowed and t not in kept:
            kept.append(t)
    return ",".join(kept)


def sanitize_reserved_tags(raw: Any, forbid: Tuple[str, ...] = ()) -> Tuple[str, List[Tuple[str, str]]]:
    """剥除治理保留标签。返回 `(清洗后的逗号串, [(被处理标签, 原因)])`。

    原因取 `"stripped"`（静默剥除）或 `"forbidden"`（调用方不许写、只剥不够用）。

    `forbid` 里的标签走 `forbidden` 分支：调用方（控制台新增/导入）拿到它就该
    报 400 而不是悄悄丢掉用户的标签 —— 「我打的常驻标签被系统吃掉了」是
    静默丢数据。自动提炼（`cron/memory_distill.py`）传空 `forbid`：它无权声明，
    剥掉继续写。

    （重复标签要不要合并）由存储层的 tags 列自己兜，多做一层就多一处口径。"""
    banned = set(forbid)
    kept: List[str] = []
    touched: List[Tuple[str, str]] = []
    for t in (x.strip() for x in str(raw or "").split(",")):
        if not t:
            continue
        if t in RESERVED_TAG_EXACT or t.startswith(RESERVED_TAG_PREFIXES):
            reason = "forbidden" if t in banned else "stripped"
            touched.append((t, reason))
            continue
        kept.append(t)
    return ",".join(kept), touched


def agent_tag(agent_id: str) -> str:
    """代理归属标签（`agent:<id>`）—— 归属的**唯一落库形态**。

     碎片的归属**没有独立列**：`ks_fragment` 里没有 `agent_id` 列，归属就是
    `tags` 里的这一个词（`store()` 按 `_agent_id` 注入，见各后端实现）。
    所以「改 agent_id」在存储层的全部含义 = **把这个词换掉**。"""
    return f"{RESERVED_TAG_PREFIX}{agent_id or ''}"


def replace_agent_tag(tags: str, old_id: str, new_id: str) -> str:
    """`tags` 里的 `agent:<old>` 精确换成 `agent:<new>`；没命中就原样返回。

     为什么必须按**标签边界**换、不能 `str.replace`：标签之间用逗号分隔，
    而 `agent:win` 是 `agent:win-desktop` 的前缀 ⇒ 子串替换会把**另一个代理**
    的归属也改掉（两个代理的记忆互相污染，事后从库里看不出来）。
    判据与 `tag_match_sql` 一致：**逗号边界上的完整标签相等**。

    不做「把所有 agent: 前缀的标签都重写一遍」—— 那是另一个动作
    （把一条记忆改归别人），语义不同，不能混在「改 id」里。"""
    old_tag = agent_tag(old_id)
    new_tag = agent_tag(new_id)
    if not old_id or not new_id or old_tag == new_tag:
        return tags or ""
    parts = [t.strip() for t in (tags or "").split(",")]
    if old_tag not in parts:
        return tags or ""
    parts[parts.index(old_tag)] = new_tag
    return ",".join(parts)


def stamp_owner_tag(tags: str, owner_agent_id: str) -> str:
    """按归属代理 id 盖 `agent:<id>` 标签（**旧的 `agent:` 全替换**）。

     归属**只认这一处注入**：调用方自报的 `agent:xxx` 一律剥掉 ——
    **不许自报归属**。远端代理的归属由**凭据反查**得出
    （MCP `memory_add` → `provider.add(caller_agent_id=…)` →
    存储层 `store(owner_agent_id=…)`）；本机直写/提炼管线路径不传这个参数
    ⇒ 落进程默认身份（`self._agent_id`）。

    `owner_agent_id` 为空 ⇒ **原样返回**（不盖任何归属标签）。"""
    owner = str(owner_agent_id or "").strip()
    if not owner:
        return tags or ""
    parts = [t.strip() for t in str(tags or "").split(",") if t.strip()]
    kept = [t for t in parts if not t.startswith(RESERVED_TAG_PREFIX)]
    kept.append(agent_tag(owner))
    return ",".join(kept)


# ---------------------------------------------------------------------------
# 检索可见性（非 primary）—— 三后端共用一份口径
# ---------------------------------------------------------------------------
#
#    `govern/visibility.py::visible_core_fragments` **同口径**）：
#
#     非 primary 看得见一行 ⇔
#         ① 行带 `agent:<X>` 标签，且 X ∈ {自己} ∪ {share_memory=1 的代理}
#         ② 行带 `shared` 标签（共享层字面量：共享层本来就是给人看的）
#         ③ 行带 `core` 标签**且没有归属**（老库里还没有 `agent:` 标签的常驻条目）
#
#     core（常驻层）**不再无条件放行** —— 旧口径「凡带 `core` 标签的条目人人可搜」
#     绕过了归属过滤：非 primary 能搜到**别人的**常驻记忆（实测：非 primary 搜一条
#     命中 10 条，其中 9 条是 `core,...,agent:main-brain`）。现在 core 与普通条目
#     用**同一把尺子**：按归属判（对称规则：谁都不许白拿别人的）。
#
#     ③ 那一档是「现状不变」硬回归线：core_list 侧也放行**无归属**的老数据
#     （老库写它的时候存储还没注入归属标签），两边必须一致 —— 检索侧与 core_list
#     侧对同一条老条目给同一个答案，否则「常驻层看得见、检索看不见」这种
#     半拉子状态最难查。
#
# **为什么落在这里**：判据散在三个后端各写一份，第三份迟早漏掉前两份的收紧
#    （PG/SQLite 走 SQL 片段、Redis 的 RediSearch 查询语言表达不了 ③ 那一档 ⇒
#    只能取回后在 Python 侧过同一把尺子）。这里是**唯一**那份口径。

def visibility_filter_sql(col: str, visible_agent_tags: List[str], placeholder: str,
                          pos_fn: str = "instr") -> Tuple[str, List[Any]]:
    """非 primary 的**可见性** WHERE 片段（PG / SQLite 共用同一份口径）。

    `visible_agent_tags`：可见的归属标签（`agent:<id>`，**已按 `_clean_tag` 清理**）。
    `placeholder`：驱动占位符（PG `%s` / SQLite `?`）；`pos_fn`：取子串位置的
    函数名（PG `strpos` / SQLite `instr`）—— 与 `tag_match_sql` 同一套约定。

    口径见本节上面的注释：① 可见归属 ② `shared` ③ **无归属的** `core`。
    """
    hay = _TAG_COL_NORM.format(col=col)
    params: List[Any] = []
    parts: List[str] = []

    # ① 可见归属 + ② 共享层字面量（tag_match_sql 产出的是「任一命中」的并集）
    direct_sql, direct_args = tag_match_sql(
        col, list(visible_agent_tags) + [SHARED_TAG], placeholder, pos_fn=pos_fn)
    parts.append(direct_sql)
    params.extend(direct_args)

    # ③ core 且**没有归属**：归一化后的标签串里没有 `,agent:` ⇒ 这一行没有归属
    #    （存储层保证一行至多一个归属标签 —— `_agent_tags` 会先剔掉所有旧的
    #    `agent:` 再补一个，`replace_agent_tag` 只换一个）
    core_sql, core_args = tag_match_sql(col, [CORE_TAG], placeholder, pos_fn=pos_fn)
    owner_sql = f"{pos_fn}({hay}, {placeholder}) = 0"
    parts.append(f"({core_sql} AND {owner_sql})")
    params.extend(core_args)
    params.append(f",{RESERVED_TAG_PREFIX}")

    return "(" + " OR ".join(parts) + ")", params


def _split_tags(tags: Any) -> Tuple[set, set]:
    """`tags` 逗号串 → `(标签集合, 归属代理 id 集合)`。

    归属标签按 `agent:` 前缀取（与 `govern/visibility.py::fragment_owner` 同意图：
    逗号边界上的完整标签；分隔容错同款）。
    """
    tag_set: set = set()
    owners: set = set()
    for part in str(tags or "").replace("|", ",").split(","):
        part = part.strip()
        if not part:
            continue
        tag_set.add(part)
        if part.startswith(RESERVED_TAG_PREFIX):
            owners.add(part[len(RESERVED_TAG_PREFIX):].strip())
    return tag_set, owners


def row_visible_to_non_primary(tags: Any, visible_owners: Iterable[str]) -> bool:
    """非 primary 看得见这一行吗？（`visibility_filter_sql` 那条 SQL 片段的
    **行级镜像** —— 判据逐条一致：① 可见归属 ② `shared` ③ 无归属的 `core`）。

    `visible_owners`：看得见的归属代理 id 集合（= {自己} ∪ {共享集}）。
    """
    tag_set, owners = _split_tags(tags)
    if SHARED_TAG in tag_set:                       # ② 共享层
        return True
    if owners & {a for a in visible_owners if a}:    # ① 可见归属
        return True
    return (not owners) and CORE_TAG in tag_set      # ③ 无归属的 core


def row_visible_after_core_narrow(tags: Any, visible_owners: Iterable[str]) -> bool:
    """**core 那一档**的归属收窄（历史：Redis 侧专用 —— 判据就是
    `row_visible_to_non_primary`，不多不少）。

     为什么只收 core 那一档：RediSearch 的查询语言只能做「标签并集」，
    表达不了 ③ ——「有 `core` **且**没有 `agent:`」不是并集，是**差集**（索引又
    没有 `WITHSUFFIXTRIE` ⇒ `agent:*` 前缀匹配用不了）⇒ core 的归属收窄只能
    在候选取回后做。**其余两档（可见归属 / `shared`）由查询式里的标签并集负责**
    ⇒ 非 core 的行这里一律放行（它们能进候选集，本来就过了查询式的收窄）。

    两条合起来与 PG/SQLite 的 SQL 片段等价：
      * core + 别人的归属 + 非共享 ⇒ 丢（SQL：core 分支不成立，且不属可见归属）
      * core + 自己的/共享集的归属 ⇒ 留
      * core + **无归属**（老数据）⇒ 留
      * core + 共享层 ⇒ 留（SQL 的 `shared` 分支）
      * 不带 core ⇒ 留（查询式已按归属/shared 收过）"""
    tag_set, _ = _split_tags(tags)
    if CORE_TAG not in tag_set:
        return True
    return row_visible_to_non_primary(tags, visible_owners)


def fragment_key_for(text: str) -> str:
    """记忆条目 key —— 三后端 `store()` 的**同一套算法**（sha256 前 12 位）。

    调用方（控制台导入的去重判据）必须走这里，而不是自己再拼一遍 sha256：
    两处各拼一次，某一侧改了截断长度，去重就会静默失效（每条都被当成新条目
    重复入库）。`PgStorage._fragment_key_for` 直接转调本函数。
    """
    return f"memory:frag:{hashlib.sha256((text or '').encode()).hexdigest()[:12]}"


# ---------------------------------------------------------------------------
# 纯计算：注意力 / 热词加权（两个后端共用同一份公式）
# ---------------------------------------------------------------------------

def attention_boost_from_topics(
    rows: List[tuple],
    content: str,
    boost_max: float = 1.5,
) -> float:
    """注意力命中加权（1.0 ~ boost_max）——**纯计算，不碰任何后端**。

    参数:
        rows:    [(topic, score), ...]，已按 score 降序且未过期
        content: 碎片内容
    公式（与 2026-09 起线上一直跑的那份逐字相同）：
        命中话题的 score 之和 / 全部话题 score 之和 = ratio（封顶 1.0）
        → 1.0 + (boost_max - 1.0) * ratio
    两个后端（PgStorage / SqliteStorage）的 match_attention 都调它。
    """
    if not rows or not content:
        return 1.0
    content_lower = content.lower()
    total_score = 0.0
    max_score = 0.0
    for topic, score in rows:
        sc = float(score)
        if len(topic) >= 2 and topic in content_lower:
            total_score += sc
        max_score += sc
    if max_score <= 0:
        return 1.0
    ratio = min(total_score / max_score, 1.0)
    return 1.0 + (float(boost_max) - 1.0) * ratio


def hot_topic_weighted_hits(
    topics: List[str],
    last_seen: Dict[str, float],
    text: str,
    now_ts: float,
    decay_half_days: float = HOT_TOPIC_DECAY_HALF_DAYS,
) -> float:
    """热词时间衰减加权命中数 —— **纯计算，不碰任何后端**。

    参数:
        topics:    热门话题词（已按热度降序、未过期）
        last_seen: {话题: 最后提及时间戳}；缺项按 0.5 折半
    公式：命中且有 last_seen → 2^(-天数/半衰期)；命中但无 last_seen → 0.5
    PgStorage / SqliteStorage 的 match_hot_topics 都调它。
    """
    if not topics or not text:
        return 0.0
    decay_half = float(decay_half_days)
    text_lower = text.lower()
    weighted_hits = 0.0
    for topic in topics:
        if len(topic) < 2 or topic not in text_lower:
            continue
        seen_ts = last_seen.get(topic)
        if seen_ts and seen_ts > 0:
            days_ago = max(0, (now_ts - seen_ts) / 86400.0)
            weighted_hits += 2.0 ** (-days_ago / decay_half)
        else:
            weighted_hits += 0.5  # 无时间戳的折半
    return weighted_hits


# ---------------------------------------------------------------------------
# 共用：按 key 批量载入碎片（供「新版继承旧版名次」注入新版候选）
# ---------------------------------------------------------------------------

def load_fragments_by_keys(storage: Any, keys: List[str]) -> Dict[str, Dict[str, Any]]:
    """按 key 一次性载入多条 fragment（字段与 search_bm25 产出一致）。

     必须由后端的 `_fetch_fragments(keys)` 批量取 —— 逐条读就是 N+1 往返
    （Redis 侧实测 0.17s/次，一次查询能白加 1 秒延迟）。

    本函数只做「缓存 + 字段筛选 + _key 标注」，怎么取由后端决定。"""
    out: Dict[str, Dict[str, Any]] = {}
    if not keys:
        return out
    now = time.time()
    if now - _FRAG_CACHE["ts"] > _FRAG_CACHE_TTL:
        _FRAG_CACHE["data"].clear()
        _FRAG_CACHE["ts"] = now
    miss = [k for k in keys if k not in _FRAG_CACHE["data"]]
    if not miss:
        return {k: _FRAG_CACHE["data"][k] for k in keys if k in _FRAG_CACHE["data"]}
    try:
        fetched = storage._fetch_fragments(miss) or {}   # noqa: SLF001 — 后端钩子
    except Exception as e:
        logger.debug("storage_shared: batch load fragments failed: %s", e)
        return {k: _FRAG_CACHE["data"][k] for k in keys if k in _FRAG_CACHE["data"]}
    for k, frag in fetched.items():
        if not frag.get("content"):
            continue
        frag["_key"] = k
        out[k] = frag
        _FRAG_CACHE["data"][k] = frag
    for k in keys:
        if k not in out and k in _FRAG_CACHE["data"]:
            out[k] = _FRAG_CACHE["data"][k]
    return out


# ---------------------------------------------------------------------------
# 共用：RRF 融合
# ---------------------------------------------------------------------------

def rrf_fuse(
    storage: Any,
    bm25_results: List[Dict[str, Any]],
    knn_results: List[Dict[str, Any]],
    k: int = 60,
) -> List[Dict[str, Any]]:
    """Reciprocal Rank Fusion：两路检索按排名位置融合，返回 `storage._final_limit` 条。

    原理：score(content) = 1/(k+BM25排名) + 1/(k+KNN排名)，k 取 60（业界常用）。
    - 两路都命中 → 分数叠加 → 排最前（交叉验证）
    - 单路命中 → 得该路排名分
    - 按 content 去重合并（同一记忆条目只保留一份，字段取先出现者）
    """
    scores: dict = {}
    items: dict = {}
    for rank, frag in enumerate(bm25_results, 1):
        c = frag.get("content")
        if not c:
            continue
        scores[c] = scores.get(c, 0.0) + 1.0 / (k + rank)
        items[c] = frag
    for rank, frag in enumerate(knn_results, 1):
        c = frag.get("content")
        if not c:
            continue
        scores[c] = scores.get(c, 0.0) + 1.0 / (k + rank)
        if c not in items:
            items[c] = frag

    fused = sorted(items.values(), key=lambda f: -scores[f.get("content")])
    for frag in fused:
        frag["_combined_score"] = scores.get(frag.get("content"), 0.0)
    return fused[: storage._final_limit]   # noqa: SLF001 — 实例权重，两个后端都有


# ---------------------------------------------------------------------------
# 共用：确定性 tiebreaker（同分按 key 升序）
# ---------------------------------------------------------------------------

def tiebreak_by_key(
    fragments: List[Dict[str, Any]],
    score_key: str = "_combined_score",
) -> List[Dict[str, Any]]:
    """**并列 tiebreaker**：同分时按 `key` 字典序（升序）定序。

    浮点连乘（sim × decay × emotion × feedback × hot × attention），**同分极其常见**
    （BM25 归一化后大量候选挤在同一个值上）。`list.sort` 稳定 ⇒ 同分行沿用输入次序，
    而输入次序来自候选 SQL 的返回序 / HNSW 的近似返回序，跨次运行不保证一致 ⇒
    「同一查询连查多次 key 序列不同」的抖动就是这么来的。

    规则：**只改同分项之间的相对次序**，不改任何一行的分数、不改条数、不改分档。
    无 `_key` 的行按 `or ""` 兜底 ⇒ 同分时排在有 key 的行**之前**（检索结果恒带
    `_key`，这条只兜异常形状；PG 侧原 docstring 写的是「排在最后」，与代码不符，
    这里按代码的实际行为写，别再让文档骗人）。"""
    if len(fragments) < 2:
        return fragments
    return sorted(fragments,
                  key=lambda f: (-float(f.get(score_key, 0.0) or 0.0),
                                 f.get("_key") or ""))


# ---------------------------------------------------------------------------
# 共用：v2 后置过滤 + 新版继承旧版名次
# ---------------------------------------------------------------------------

#: stale 标签族（人工墓碑化/作废声明的统一词表；前缀匹配 superseded-by-* 形态）。
_STALE_TAG_PREFIXES = ("superseded", "stale-key", "stale-copy", "deprecated")

#: 疑似件标签（质量地板命中 ⇒ 照常落库但检索默认隐身）。
#: **判据单点在这里**：打标侧（buses.distill / core.pipeline 的写面）与剔除侧
#: （apply_v2_filters 的 suspect 闸）都引用本常量，字面量分头写一遍迟早漂一份，
#: 漂了的表现是「标打了闸不认」⇒ suspect 件照常召回。它已受
#: `RESERVED_TAG_PREFIXES` 的 `tier:` 前缀拦截（提炼产物打不出它，只有写闸
#: 服务端能打）—— 本常量只是把「哪个 tier: 标是质量闸的」钉成一份口径。
QUALITY_SUSPECT_TAG = "tier:quality-suspect"


def has_quality_suspect_tag(tags: Any) -> bool:
    """tags 里是否带 `tier:quality-suspect`（**逗号边界的完整标签相等**）。

    判据口径与 `tag_match_sql` / `_has_tag` 一致：`tier:quality-suspect-x`
    这类长尾**不误命中**。非串 / 空 ⇒ False（不误杀无标签行）。"""
    if not isinstance(tags, str) or not tags:
        return False
    for tok in tags.split(","):
        if tok.strip() == QUALITY_SUSPECT_TAG:
            return True
    return False


def is_stale_flagged(tags: Any) -> bool:
    """tags 串里是否声明了作废（stale 标签族 ⇒ True）。

    * `tags` 是逗号分隔串（存储层原生形态）；非串/空 ⇒ False（不误杀无标签行）。
    * 逐 token 精确边界匹配：`superseded-by-memory:frag:xxx` 这类**带值形态**按
      前缀命中（打标签者写明被谁取代 ⇒ 更强作废语义）；
      `not-deprecated` 这种**不误命中**（token 边界保护，同 tag_match_sql 纪律）。
    *  判据单点：检索面（apply_v2_filters）与常驻注入面（provider._core_fragments）
      共用本函数，禁止任何一侧自造第二份词表。"""
    if not isinstance(tags, str) or not tags:
        return False
    for tok in tags.split(","):
        tok = tok.strip()
        if any(tok == p or tok.startswith(p + "-") for p in _STALE_TAG_PREFIXES):
            return True
    return False


def apply_v2_filters(storage: Any, fragments: List[Dict[str, Any]], *,
                     include_suspect: Optional[bool] = None) -> List[Dict[str, Any]]:
    """v2 后置过滤：剔除 consumed + superseded + suspect；可选 min_score 地板。

    `include_suspect`：质量疑似件的显式放行开关。**None（缺省）= 看
    `storage.include_suspect` 属性**（缺 False —— 检索面默认剔除）；显式传
    True/False 时以实参为准（调用方意志优先，与 `screen` 参数同一套纪律）。
    两个后端的 `search(include_suspect=…)` 都把实参透传到这里：SQL 谓词闸与
    本闸必须**同时**放行才真的可见 —— 只开 SQL 闸会被本闸再剔一遍，两道各开
    一半等于没开。

    设计点：
      1. fragment_type == "consumed" 由 search_bm25 直接 skip；这里再兜一次（防止
         pipeline 后续路径绕过 search_bm25）
      2. superseded_by 非空 → 封边的旧事实，剔除（封边 ≠ 物理删）
      3. min_score 地板：sim 阈值 = storage._v2_min_score（默认 0.05）。

    读 superseded_by 走后端钩子 `storage._fetch_superseded_by(keys)`；载入新版候选
    走共用 `load_fragments_by_keys`。本函数不含任何后端专属语句。
    """
    if not fragments:
        return fragments

    # 第一道：fragment_type（已有）
    after_type: List[Dict[str, Any]] = []
    for f in fragments:
        if f.get("fragment_type") == "consumed":
            continue
        after_type.append(f)

    # 第二道：批量查 superseded_by（pipeline 写入但 schema 未建索引）
    keys = [f.get("_key") for f in after_type if f.get("_key")]
    superseded_map: Dict[str, str] = {}
    if keys:
        try:
            superseded_map = storage._fetch_superseded_by(keys) or {}   # noqa: SLF001
        except Exception as e:
            logger.debug("storage_shared: v2 superseded_by batch read failed: %s", e)

    # 第三道：新版继承旧版名次
    # 背景：旧版被 superseded 剔除时，其"同一知识的新摘要"（superseded_by 指向的条目）
    # 往往检索名次更靠后甚至没被召回 ⇒ 相关内容凭空消失。
    # 做法：把旧版的名次分转移给新版；新版不在候选里就按 key 载入后注入同等分数。
    if superseded_map:
        by_key = {f.get("_key"): f for f in after_type if f.get("_key")}
        # 只在「旧版本来就在前列（前 5）」时才补新版：低位的旧版被取代不值得再花一次往返
        _scored = sorted((float(f.get("_combined_score", 0.0) or 0.0)
                          for f in after_type), reverse=True)
        _cut = _scored[min(4, len(_scored) - 1)] if _scored else 0.0
        # 一遍：收集可继承的名次（不触发任何后端调用）
        pending = []
        for old_key, new_key in superseded_map.items():
            if not new_key or new_key == "__void__":   # DELETE 路径：无后继
                continue
            old_frag = by_key.get(old_key)
            if not old_frag:
                continue
            sc = float(old_frag.get("_combined_score", 0.0) or 0.0)
            if sc <= 0 or sc < _cut:
                continue
            pending.append((old_key, new_key, sc, old_frag.get("_sim")))
        # 两遍：候选里没有的新版一次性批量载入（避免 N+1）
        to_load = [n for _, n, _, _ in pending if n not in by_key]
        if to_load and len(set(to_load)) != len(to_load):
            to_load = list(dict.fromkeys(to_load))
        loaded = load_fragments_by_keys(storage, to_load) if to_load else {}
        inherited = 0
        for old_key, new_key, sc, old_sim in pending:
            tgt = by_key.get(new_key)
            if tgt is None:
                tgt = loaded.get(new_key)
                if tgt is None:
                    continue
                tgt["_combined_score"] = sc
                if old_sim is not None:
                    tgt["_sim"] = old_sim   # 同一知识：沿用旧版语义分，别被地板误杀
                after_type.append(tgt)
                by_key[new_key] = tgt
            else:
                tgt["_combined_score"] = float(tgt.get("_combined_score", 0.0) or 0.0) + sc
            tgt["_inherited_from"] = old_key
            inherited += 1
        if inherited:
            logger.info("storage: %d 个被取代的旧版把名次转移给新版", inherited)
            if all("_combined_score" in f for f in after_type):
                after_type.sort(key=lambda f: -float(f.get("_combined_score", 0.0) or 0.0))

    after_super: List[Dict[str, Any]] = []
    for f in after_type:
        k = f.get("_key")
        if k and k in superseded_map:
            continue
        after_super.append(f)

    # 第四道：min_score 地板
    floor = getattr(storage, "_v2_min_score", 0.05)   # noqa: SLF001
    if floor and floor > 0:
        kept: List[Dict[str, Any]] = []
        for f in after_super:
            sim = float(f.get("_sim", 0.0) or 0.0)
            if sim < floor:
                continue
            kept.append(f)
        after_super = kept

    # 读路径顺手做：带 valid_until 且已过期的条目当场降级 + 从本次结果剔除。
    # 不增定时任务、不改 valid_until 现存语义（过去 valid_until 仍由检索过滤先挡掉）。
    # fail-open：降级失败（get_fragment / update_fragment_fields 抛错）只 debug，
    # 检索结果本身一个字段都不许变。
    after_expire: List[Dict[str, Any]] = []
    for f in after_super:
        if is_intent_expired(f):
            try:
                downgrade_expired_intent(storage, f)
            except Exception as e:      # noqa: BLE001
                logger.debug("storage_shared: 惰性降级抛错（fail-open）: %s: %s",
                             type(e).__name__, e)
            continue   # 从本次结果剔除；下次当普通事实召回
        after_expire.append(f)
    after_super = after_expire

    # 背景实测（#178 后续，zly-hermes seq433 出证据）：演化链旧副本行被人工墓碑化打上
    # superseded / superseded-by-* / stale-key / stale-copy / deprecated 标签后，检索面
    # 照样召回且可拿高分居首（:1793603013 实测 0.176）⇒「命中旧行以权威条为准」只是
    # 纪律不是机制。打标签=声明作废，本闸无条件执行该声明。
# 数据面：PG/SQLite 薄候选行**不带真 tags**（corrected 是合成值 `"corrected"`，
    #    会把同行真 stale 声明遮住），所以**一律**走 `_fetch_tags(keys)` 批量取真值兜底
    #    （与 `_fetch_superseded_by` 同款钩子模式，禁 N+1；候选 ≤200 行一条 SQL）。
    #    行内 tags 只作第二保险（Redis 等自带 tags 的后端钩子缺失时仍能排）。
    #    钩子不存在/抛错 ⇒ 只按行内 tags 判（fail-open 不误杀：拿不到真声明时，
    #    合成值 "corrected" 不含 stale 词、不会误排正常行）。
    # 判据单点 is_stale_flagged —— 常驻注入面（provider._core_fragments）共用同一份。
    all_keys = [f.get("_key") for f in after_super if f.get("_key")]
    tags_map: Dict[str, str] = {}
    fetcher = getattr(storage, "_fetch_tags", None)
    if all_keys and callable(fetcher):
        try:
            got = fetcher(all_keys)
            if isinstance(got, dict):
                tags_map = got
        except Exception as e:      # noqa: BLE001 —— 兜底读失败=本轮按行内判（不误杀）
            logger.debug("storage_shared: _fetch_tags 批量读失败（stale 闸退行内判据）: %s", e)
    final: List[Dict[str, Any]] = []
    for f in after_super:
        k = f.get("_key")
        real_tags = tags_map.get(k) if k else None
        if is_stale_flagged(real_tags if real_tags is not None else f.get("tags")):
            continue
        if k and is_stale_flagged(f.get("tags")):   # 行内第二保险（自带 tags 的后端）
            continue
        final.append(f)
    n_excluded = len(after_super) - len(final)
    if n_excluded:
        logger.info("storage: stale 标签闸剔除 %d 条作废副本（ks_stale_gate）", n_excluded)

    # 质量地板闸：疑似件（char_stacking / seg_repeat / babble 命中）**进了库但
    # 默认不进检索面**（进库 ≠ 可用；不删行 —— 不可静默删除铁律）。
    # 判据单点 has_quality_suspect_tag（写面打标与这里同一份常量）；stale 闸
    # 同款「_fetch_tags 取真值兜底 + 行内第二保险」的两层读法，钩子缺失 /
    # 抛错 ⇒ 只按行内 tags 判（fail-open 不误杀）。显式放行走
    # `include_suspect=True`（挂在 storage 上，默认 False；维护面 / 审核页要
    # 看 suspect 件时由调用方打开）。
    fetcher_suspect = getattr(storage, "_fetch_tags", None)
    suspect_tags_map: Dict[str, str] = {}
    if all_keys and callable(fetcher_suspect):
        try:
            got_s = fetcher_suspect(all_keys)
            if isinstance(got_s, dict):
                suspect_tags_map = got_s
        except Exception as e:      # noqa: BLE001 —— 兜底读失败=本轮按行内判
            logger.debug("storage_shared: _fetch_tags 批量读失败（suspect 闸退行内判据）: %s", e)
    include_suspect = (bool(getattr(storage, "include_suspect", False))
                       if include_suspect is None else bool(include_suspect))
    if not include_suspect:
        gated: List[Dict[str, Any]] = []
        for f in final:
            k = f.get("_key")
            real = suspect_tags_map.get(k) if k else None
            tags_for_gate = real if real is not None else f.get("tags")
            if has_quality_suspect_tag(tags_for_gate):
                continue
            if k and has_quality_suspect_tag(f.get("tags")):   # 行内第二保险
                continue
            gated.append(f)
        n_suspect = len(final) - len(gated)
        if n_suspect:
            logger.info("storage: 质量地板闸剔除 %d 条疑似件（tier:quality-suspect）",
                        n_suspect)
        final = gated

    return final


# ---------------------------------------------------------------------------
# 共用：综合得分重排序（BM25 / KNN 两路都用）
# ---------------------------------------------------------------------------

def rerank_with_decay(
    storage: Any,
    fragments: List[Dict[str, Any]],
    score_key: str = "_bm25_score",
    is_knn: bool = False,
) -> List[Dict[str, Any]]:
    """综合得分重排序。

    BM25 模式: combined = BM25归一化得分 × 时间衰减 × 情绪权重 × 反馈权重 × 热门权重 × 注意力权重
    KNN 模式:   combined = (1 - 余弦距离/2) × 时间衰减 × 情绪权重 × 反馈权重 × 热门权重 × 注意力权重

     KNN 的 `score_key` 语义 = **余弦距离**（越小越近），与 Redis
    `DISTANCE_METRIC COSINE` 返回的 doc.score 一致；PG 侧用 `<=>` 算余弦距离，
    量纲对齐后才可共用本函数。BM25 的原始分先做 min-max 归一化，
    故 PG 侧 `ts_rank_cd` 的具体刻度不影响最终排序（只影响 _sim 的相对比例）。"""
    if not fragments:
        return fragments

    # 评分时钟：默认真实墙钟；评测器用 frozen_scoring_now() 钉死后这里是常量 ⇒ 跨轮可复现
    now = scoring_now()

    # ---- Step 1: 计算语义相似度 sim ----
    for frag in fragments:
        raw = float(frag.get(score_key, 0.0))
        if is_knn:
            # KNN: score 是余弦距离（0~2），越小越近
            frag["_sim"] = 1.0 - max(0.0, min(1.0, raw / 2.0))
        else:
            frag["_sim"] = raw  # 暂存原始 BM25 分数，后面归一化

    # ---- Step 2: BM25 模式用 min-max 动态归一化 ----
    if not is_knn and fragments:
        scores_raw = [float(f.get(score_key, 0.0)) for f in fragments]
        max_raw = max(scores_raw) if scores_raw else 1.0
        if max_raw < 0.001:
            max_raw = 1.0
        for frag in fragments:
            raw_val = float(frag.get(score_key, 0.0))
            frag["_sim"] = raw_val / max_raw

    # ---- Step 3: 六维权重综合 ----
    for frag in fragments:
        sim = float(frag.get("_sim", 0.0))

        # 0: 已纠正碎片直接压到最低，永远不出现在 Top-K
        tags = frag.get("tags", "")
        if "corrected" in (tags if isinstance(tags, str) else ""):
            frag["_combined_score"] = -1.0
            continue

        # 3a: 时间衰减
        created_str = frag.get("created", "")
        if not created_str:
            decay = 0.01
        else:
            try:
                created = datetime.fromisoformat(created_str)
                age_days = (now - created).total_seconds() / 86400.0
                if age_days < 0:
                    age_days = 0
            except (ValueError, TypeError):
                decay = 0.01
                age_days = 0
            else:
                decay = 2.0 ** (-age_days / storage._decay_half_days)   # noqa: SLF001

        # 3b: 情绪权重（基于烈度，不再分正负）
        try:
            intensity = float(frag.get("sentiment_score", 0))
        except (ValueError, TypeError):
            intensity = 0.0
        # intensity 0.0~2.0 → 权重 1.0~1.0+2.0*factor
        emotion_factor = getattr(storage, "_emotion_intensity_factor", 0.4)  # noqa: SLF001
        emotion_w = 1.0 + min(intensity, 2.0) * emotion_factor

        # 3c: 反馈权重
        try:
            fb = float(frag.get("feedback_score", 0))
        except (ValueError, TypeError):
            fb = 0.0
        if fb > 0:
            feedback_w = 1.0 + (storage._feedback_positive_boost - 1.0) * min(fb / 3.0, 1.0)  # noqa: SLF001
        elif fb < 0:
            feedback_w = 1.0 - (1.0 - storage._feedback_negative_penalty) * min(abs(fb) / 3.0, 1.0)  # noqa: SLF001
        else:
            feedback_w = 1.0

        # 3d: 热门话题加权
# 读**实例**上的配置（与情绪/反馈/注意力同一口径），模块常量仅作兜底。
        # 这里原本直接读 HOT_TOPIC_BOOST ⇒ `hot_topic_boost` 配置项从头到尾是死的：
        # 传什么都不影响重排。现 getattr 兜底，老对象/桩对象行为不变（默认仍是 1.2）。
        hot_boost = getattr(storage, "_hot_topic_boost", HOT_TOPIC_BOOST)
        hot_w = 1.0
        content = frag.get("content", "")
        if content and hasattr(storage, "match_hot_topics"):
            try:
                hits = storage.match_hot_topics(content, limit=10)
                if hits >= 3:
                    hot_w = hot_boost
                elif hits >= 1:
                    hot_w = 1.0 + (hot_boost - 1.0) * (hits / 3.0)
            except Exception as e:
# 静默降级不可接受：排序五因子整段死掉也必须吭声（判据本身不动）
                logger.warning("keepsake: 加权查询失败(%s)，本条按权重1.0降级", e)

        # 3e: 注意力加权
        attn_w = 1.0
        if content and hasattr(storage, "match_attention"):
            try:
                attn_w = storage.match_attention(content)
            except Exception as e:
# 同上：注意力加权查询失败必须吭声（权重回落 1.0）
                logger.warning("keepsake: 加权查询失败(%s)，本条按权重1.0降级", e)

        frag["_combined_score"] = sim * decay * emotion_w * feedback_w * hot_w * attn_w
        frag["_weights"] = {
            "sim": round(sim, 4),
            "decay": round(decay, 4),
            "emotion": round(emotion_w, 4),
            "feedback": round(feedback_w, 4),
            "hot_topic": round(hot_w, 4),
            "attention": round(attn_w, 4),
        }

    fragments.sort(key=lambda x: x.get("_combined_score", 0), reverse=True)
    return fragments


# ---------------------------------------------------------------------------
# 语料维护的纯计算：同义词发现 + jieba 用户词典（SQLite / PostgreSQL 共用）
# ---------------------------------------------------------------------------
#
# **为什么这一段也共用**（与上面的检索后处理同一个理由）：`discover_synonyms`
#    的判定链（降噪筛 → 词频门槛 → Jaccard/共现 → 每词条截断 → 与手工项合并）
#    逐条都在两个后端的 `discover_synonyms` 里各写一遍的话，两边迟早漂移 ——
#    而同义词表是**检索查询式扩展**的输入（`_expand_terms`），漂移的表现是
#    「同一条查询在两个后端召回到不同结果」且**不报错**，对照评测直接失真。
#
# 后端相关的只剩「怎么把正文取出来」与「怎么把结果写回去」两件，各 ~10 行，
# 留在各自的存储类里；这里的函数**不碰任何后端、不碰 self**。
#
# Redis 侧**没有**并进来：它的截断排序（只按 Jaccard 分、不定字典序 tiebreak）
# 与合并循环（一趟 + `if word in merged: continue`，结果依赖 set 迭代序 ⇒
# 同一语料两次运行结果不同）是**已知的历史行为**，改成与另两侧一致属于

#: 同义词发现的降噪黑名单（与历史 `RedisStorage.discover_synonyms` 的局部常量逐条同源：
#: 2 字母高频虚词 + jieba 切英文常见碎块）。
DENOISE_STOPWORDS = frozenset({
    "eg", "us", "ok", "no", "of", "to", "in", "an", "be", "by",
    "it", "is", "as", "at", "or", "so", "if", "do", "on", "up",
    "he", "we", "me", "my", "am", "go",
    "em", "be", "dd", "ce", "ng", "st", "th", "nt", "ab", "cd",
    "ef", "gh", "ij", "kl", "mn", "op", "qr", "uv", "wx", "yz",
})

#: 每词条同义表上限（防 hub 式泛连）—— 同 Redis 侧 `_MAX_SYNS_PER_WORD`
MAX_SYNONYMS_PER_WORD = 8

#: 连通分量，按**词数**计）。
#:
#: 为什么每词条上限（`MAX_SYNONYMS_PER_WORD`）不够：它只管**单个词**的同义表长度，
#: 管不住「A-B、B-C、C-D…」**链式串起来**的组 —— 生产 `ks_synonym` 实测 3688 组里
#: 1045 组 >50 词，最大一组 840 词（组头 task/ssh/agent/the）。检索侧按组展开后
#: BM25 查询式被撑成几百词，搜索精度在生产实际塌方。
#:
#: 取值出处：与 `MAX_SYNONYMS_PER_WORD` 同量级（8）—— 8 个词以内仍算「一组近义词」，
#: 再大就是泛连（hub）而不是同义。**总线合并与检索展开都从这一个常量取值**，
#: 别处再抄一份就会漂（两处口径不一致 = 上限形同虚设）。
MAX_SYN_GROUP = 8

#: 同一个巨型组每被查一次就 WARNING 一次 ⇒ 日志被刷爆；按组去重，每个组只报一次
#: （首次仍留痕，不静默跳过）。
_GIANT_GROUP_WARNED: set = set()

#:
#: 现门槛字段 `synonym_min_co_occurrence` 在「只靠 Jaccard」那条成对路径上**形同虚设**
#: —— 改前那条路径**不要求任何绝对共现数**（低频词之间共现一次就算同义）⇒ 链式泛连
#: 出巨型组（生产最大 840 词/组）。
#:
#: **5 次**是「共现关系成立」的下限（比字段默认 3 更严一档、比每词条上限 8 更紧）。
#: 字段本身无效/形同虚设（<=1 ⇒ 共现一次即算同义）时用它顶替。
MIN_COOCCURRENCES = 5


def is_pure_ascii_short(w: str) -> bool:
    """纯 ASCII 词长度 < 3 → 视为 jieba 切碎渣（同 Redis `discover_synonyms` 口径）。"""
    try:
        return w.isascii() and len(w) < 3
    except Exception:  # noqa: BLE001 — 判据本身不该让维护入口崩
        return False


def has_chinese(w: str) -> bool:
    """是否含 CJK 基本区汉字（中文对长度门槛用）。"""
    return any(0x4E00 <= ord(c) <= 0x9FFF for c in w)


def synonym_words(content: str) -> List[str]:
    """正文 → 同义词发现的候选词（jieba 切词 + 降噪筛）。

    判据与 Redis 侧逐条同源：`len>=2`、不在 `splitter._STOP_WORDS`、
    不在 `DENOISE_STOPWORDS`、非纯数字、非纯 ASCII 短词（<3 字）。
    """
    import jieba                                        # noqa: PLC0415 — 首调建词典
    from ..domain.splitter import _STOP_WORDS                   # noqa: PLC0415

    return [w for w in jieba.lcut(content)
            if len(w) >= 2
            and w not in _STOP_WORDS
            and w not in DENOISE_STOPWORDS
            and not w.isdigit()
            and not is_pure_ascii_short(w)]


def jieba_dict_words(content: str) -> List[str]:
    """正文 → jieba 用户词典的候选词（比 `synonym_words` 宽一档）。

    两条口径**故意不同**（与 Redis/SQLite 侧逐条一致）：同义词表要的是
    「能扩召回的词」，用户词典要的是「jieba 切不开的词」⇒ 这里**不**套
    `DENOISE_STOPWORDS` 与 ASCII 短词判据，只保留长度/停用词/纯数字三条。

    **纯 ASCII 候选不进词典**（判据在选词那一步，`jieba_dict_keep`）——
    英文词此后永不经过 jieba，词典里留英文条目/碎片
    只会把整句英文按碎片切开（"visited" → "vis" + "it" + "ed"）。
    本函数仍照旧**收**这些候选（候选集 ≠ 选词结果），由选词那一步统一剔。"""
    import jieba                                        # noqa: PLC0415
    from ..domain.splitter import _STOP_WORDS                   # noqa: PLC0415

    return [w for w in jieba.lcut(content)
            if len(w) >= 2 and w not in _STOP_WORDS and not w.isdigit()]


def accumulate_word_freq(words: List[str], word_freq: Dict[str, int]) -> None:
    """一条正文的词频累计（原地写回）。`set` 去重 ⇒ 同一碎片内不重复计数。"""
    for w in set(words):
        word_freq[w] = word_freq.get(w, 0) + 1


def accumulate_co_occurrence(words: List[str], co_occur: Dict[Tuple[str, str], int]) -> None:
    """一条正文的共现累计（原地写回）。

    `sorted(set(words))` 去重 ⇒ 同一碎片内重复出现的词只算一次（不去重会让共现
    数被词频放大、Jaccard 虚高）；排序是为了让 `(a, b)` 这个 pair 键与词序无关 ——
    否则同一对词会以两种次序入表，Jaccard 查不到。
    """
    uniq = sorted(set(words))
    for i in range(len(uniq)):
        for j in range(i + 1, len(uniq)):
            pair = (uniq[i], uniq[j])
            co_occur[pair] = co_occur.get(pair, 0) + 1


def discover_synonym_pairs(
    word_freq: Dict[str, int],
    co_occur: Dict[Tuple[str, str], int],
    min_word_freq: int,
    jaccard_threshold: float,
    min_co_occurrence: int,
) -> Tuple[Dict[str, set], int]:
    """候选词两两配对 → `{词: {同义词}}`（每词条截断到 8）+ 配对数。

    **两者同时满足**：

        Jaccard >= `jaccard_threshold`  **且**  共现次数 >= 共现下限

    为什么：改前是「或」，Jaccard 那条路径**不要求任何绝对共现数** ⇒ 门槛
    形同虚设（低频词共现一次即成同义）⇒ 链式泛连出巨型组（生产最大 840 词/组，
    组头 task/ssh/agent/the）。共现下限**沿用现成门槛字段** `min_co_occurrence`
    （运维配多少用多少）；字段本身无效/形同虚设（<=1）时用兜底常量
    `MIN_COOCCURRENCES` 顶替（取值出处见该常量注释）。
    中文对额外要求至少一方是 ≥2 字汉字。"""
    # 语料再大一个数量级时该换 MinHash/SIMHash，改动点只在这一个循环里。
    cooc_floor = int(min_co_occurrence) if int(min_co_occurrence) >= 2 else MIN_COOCCURRENCES
    candidates = {w for w, f in word_freq.items() if f >= min_word_freq}
    new_map: Dict[str, set] = {}
    pair_score: Dict[Tuple[str, str], float] = {}
    discovered_groups = 0
    for word_a in sorted(candidates):
        for word_b in sorted(candidates):
            if word_a >= word_b:
                continue
            if (has_chinese(word_a) or has_chinese(word_b)) and not any(
                    has_chinese(w) and len(w) >= 2 for w in (word_a, word_b)):
                continue                        # 中文单字对：靠 _STOP_WORDS 之外再兜一层
            c = co_occur.get((word_a, word_b), 0)
            union = word_freq[word_a] + word_freq[word_b] - c
            jaccard = (c / union) if union > 0 else 0.0
            if jaccard >= jaccard_threshold and c >= cooc_floor:
                new_map.setdefault(word_a, set()).add(word_b)
                new_map.setdefault(word_b, set()).add(word_a)
                discovered_groups += 1
                pair_score[(word_a, word_b)] = max(
                    pair_score.get((word_a, word_b), 0.0), jaccard)

    # 每词条上限 8：按 Jaccard 降序截断（hub 式泛连被剪掉）。
# 平手时**再按词字典序**定序：只按分数排的话，同分项的先后取决于
    #    `set` 的迭代序（PYTHONHASHSEED 随机化）⇒ 同一份语料重跑得到不同的表，
    #    「机械对照」根本无法成立。
    capped: Dict[str, set] = {}
    for word, syns in new_map.items():
        if len(syns) <= MAX_SYNONYMS_PER_WORD:
            capped[word] = syns
            continue
        capped[word] = set(sorted(
            syns,
            key=lambda s: (-pair_score.get((word, s) if word < s else (s, word), 0.0), s),
        )[:MAX_SYNONYMS_PER_WORD])
    return capped, discovered_groups


def stem_synonym_map(syn_map: Dict[str, set]) -> Dict[str, set]:
    """同义词表 → **英文词条按词干**的形态（中文词条原样）。

    词干建索引（`tsv_lexemes` / `query_lexemes`），同义词表若还存原形，
    扩出来的词进查询式后被词干化 → 与索引里的词干对不上 ⇒ 「同义词联动」这条
    召回面静默失效（查 "discover" 命中不了索引里的 "generat"）。
     **为什么要在这里（合并边界）而不是写入边界**：合并后再词干化会把
    "generate" 与 "generates" 折成同一个 key ⇒ 两次 INSERT 撞同一行 ⇒
    **后写的覆盖先写的，同义词被洗掉**。在合并前词干化 ⇒ 全表只有一条轨道。
    词干化后出现的「自己指自己」（"generat" → {"generat"}）在这里剔掉。"""
    from ..domain.splitter import stem_english           # noqa: PLC0415 — 避免加载期环

    out: Dict[str, set] = {}
    for term, syns in (syn_map or {}).items():
        t = stem_english(str(term))
        bucket = out.setdefault(t, set())
        for s in syns or ():
            ss = stem_english(str(s))
            if ss and ss != t:
                bucket.add(ss)
    return out


def merge_synonym_maps_guarded(
    existing: Dict[str, set],
    discovered: Dict[str, set],
    max_group: int = MAX_SYN_GROUP,
) -> Tuple[Dict[str, set], int]:
    """已有（手工/历史）项 + 自动发现项 → 最终 `{词: {同义词}}` + **被跳过的合并次数**。

    已有项优先、**不被自动发现覆盖**（手工添加的词条不该被一次 rebuild 洗掉）。
     **两趟 + 排序遍历**：若一趟遍历且 `if word in merged: continue`，某词若先
    作为别人的反向映射被建出来，它自己的同义表就被这一句跳过 ⇒ 结果取决于
    「谁先被遍历」，而遍历序来自 `set` 迭代序（PYTHONHASHSEED 随机化）⇒
    同一份语料两次运行结果不同，逐 term 对照无从谈起。先按 term 排序、先铺已有
    项、再统一补反向 ⇒ 结果与遍历序完全无关。
    同义词表因此只有一条轨道（词干），不会「原形一行、词干一行」双轨并存。

    合并前用并查集（union-find）维护「同义组」（= 同义词图上的连通分量）的规模；
    **任一目标组规模将超上限**（`max_group`，缺省 `MAX_SYN_GROUP`=8，可覆写）时
    **整次合并跳过**（不截断、不部分合并），并计入返回值 `skipped`（跑批日志里
    也会打出这个计数）。
    改前没有这一层：链式泛连能一路并成 840 词/组（生产实测），检索侧一展开就把
    BM25 查询式撑成几百词。"""
    existing = stem_synonym_map(existing)
    discovered = stem_synonym_map(discovered)

    parent: Dict[str, str] = {}
    size: Dict[str, int] = {}

    def _find(x: str) -> str:
        """并查集查根（路径压缩）。"""
        parent.setdefault(x, x)
        size.setdefault(x, 1)
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:
            parent[x], x = root, parent[x]
        return root

    def _union(a: str, b: str, limit: Optional[int]) -> bool:
        """并两组；`limit` 非空且合并后规模超限 ⇒ **不并**（返回 False）。"""
        ra, rb = _find(a), _find(b)
        if ra == rb:
            return True
        if limit is not None and size[ra] + size[rb] > limit:
            return False
        if size[ra] < size[rb]:
            ra, rb = rb, ra
        parent[rb] = ra
        size[ra] += size[rb]
        return True

    merged: Dict[str, set] = {}
    skipped = 0

    # ① 已有项：原样保留（不受上限约束），并把反向映射也铺进 merged ——
    #    库里读出来的表本来就是双向的（`_load_synonym_map` 两侧互指）。
    for word in sorted(existing):
        for syn in sorted(existing[word]):
            if syn == word:
                continue
            _union(word, syn, None)
            merged.setdefault(word, set()).add(syn)
            merged.setdefault(syn, set()).add(word)

    # ② 自动发现项：并入前探测目标组规模，超上限 ⇒ 整次合并跳过（计入 skipped）。
    for word in sorted(discovered):
        if word in existing:
            continue                      # 已有项优先：不被自动发现覆盖（同改前口径）
        for syn in sorted(discovered[word]):
            if syn == word:
                continue
            if not _union(word, syn, max_group):
                skipped += 1
                logger.debug("storage_shared: 同义合并跳过（目标组规模将超上限 %d）：%r ↔ %r",
                             max_group, word, syn)
                continue
            merged.setdefault(word, set()).add(syn)
            merged.setdefault(syn, set()).add(word)

    if skipped:
        logger.warning("storage_shared: 同义合并：因同义组规模上限(>%d)跳过 %d 次合并",
                       max_group, skipped)
    else:
        logger.debug("storage_shared: 同义合并：无因组规模上限被跳过的合并（上限 %d）", max_group)
    return merged, skipped


def merge_synonym_maps(
    existing: Dict[str, set],
    discovered: Dict[str, set],
    max_group: int = MAX_SYN_GROUP,
) -> Dict[str, set]:
    """总线（`storage.discover_synonyms`）的调用口 —— 合并后的同义词表。

    实现体在 `merge_synonym_maps_guarded`（同一份逻辑，另多返回一个「因组规模
    上限被跳过」的计数，供直测断言）；这里只把表交出去，两个后端（PG / SQLite）
    的调用点不用改。
    """
    merged, _skipped = merge_synonym_maps_guarded(
        existing, discovered, max_group=max_group)
    return merged


def synonym_rows(merged: Dict[str, set]) -> List[Tuple[str, str]]:
    """`{词: {同义词}}` → `[(term, JSON 串)]`（**不带引号**，参数化写入用）。

    同义词表逐行小（几十~几百），一个事务写完；JSON 串排序输出 ⇒ 同语料重跑
    得到**逐字节相同**的表（Redis 侧从 set 直出、顺序不定，两边对不齐的正是这里）。
    """
    import json                                           # noqa: PLC0415

    return [(w, json.dumps(sorted(s), ensure_ascii=False)) for w, s in merged.items()]


def jieba_dict_keep(word: str) -> bool:
    """词条该不该进 jieba 用户词典（**纯 ASCII 一律不进**）。

    「ASCII 词先摘出、其余段才进 jieba」（`domain/splitter.py` 的
    `segment_lexemes`）⇒ 词典里再留英文条目/碎片**只会制造切词碎片**：
    jieba 拿 "it" / "ie" / "ed" 这类碎片去切**整句英文**
    （"visited" → "vis" + "it" + "ed"）⇒ 索引侧存碎片、查询侧发整词 ⇒ 恒 0 命中。

    中英混排（"Redis缓存"）**留**（`isascii()` 为假）—— 那种词 jieba 切不开，
    正是词典该管的事。

    判据单点在这里（PG / SQLite 两个 `generate_jieba_dict` 都调它），
    别处再抄一份就会漂。"""
    return not str(word).isascii()


def jieba_dict_entries(
    word_freq: Dict[str, int],
    synonym_terms: List[str],
    min_freq: int = 2,
) -> List[Tuple[str, int]]:
    """词典词条 `[(词, 词频)]`，按 `(-词频, 词)` 排序（确定性 ⇒ 重跑逐字节相同）。

    同义词表里的 term 至少算 3 次：手工加的词不该因为语料里没出现过就被筛掉。
    排序键固定成字典序（Redis 侧只按 `-词频` + dict 插入序，同频词的行序跨后端
    对不齐）—— 见 `generate_jieba_dict` 的 docstring。

    **纯 ASCII 词条一律不进分词词典**（判据见 `jieba_dict_keep`）。
    旧口径只挡了「被词干化过的英文词条」，结果两字碎片
    （"it" / "ie" / "ed"）照进词典 ⇒ jieba 按碎片切整句英文 ⇒ 索引侧碎、
    查询侧整、恒 0 命中。现在是「英文永不进 jieba」，碎片从源头断掉。
    中文 / 中英混排维持旧口径：照常提频到 3。"""
    freq = dict(word_freq)
    for term in synonym_terms:
        t = str(term)
        if not jieba_dict_keep(t):
            continue          # 纯 ASCII：此后永不经过 jieba ⇒ 不进词典
        freq[t] = max(freq.get(t, 0), 3)
    return sorted(((w, f) for w, f in freq.items()
                   if f >= min_freq and jieba_dict_keep(w)),
                  key=lambda x: (-x[1], x[0]))


def maintenance_client(storage: Any) -> Any:
    """合并（consolidator）与遗忘（forgetter）现在**只通过 StorageBase 的维护原语**
    （`scan_fragment_keys` / `get_fragments_batch` / `write_fragments_batch` /
    `update_fragment_fields` / `delete_fragments_batch`）访问存储，两个后端语义等价，
    本函数**已无任何调用方**。保留它只为不打断可能存在的外部 import；
    新代码请勿再用（它返回 None 就等于「PG 上整条维护链路不可用」的老形态）。"""
    getter = getattr(storage, "_get_client", None)
    if getter is None:
        return None
    try:
        return getter()
    except Exception:
        return None


# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# 为什么放这里：这两个函数是**后端无关**的查询词处理（同义词展开 + 拆子词清洗），
# 此前寄居在 redis.py 里、由 pg/sqlite `from .redis import` 反向借用 —— Redis 后端
# 删除后借用链断掉，搬进共用层是唯一去处（口径逐字未变，测试不许被搬家行为改变）。

def _sanitize_terms(terms: List[str], limit: int = 40) -> List[str]:
    """清理查询词，专治「扩展把查询式拼坏」这一类静默空召回。

    为什么需要（2026-09-14 定位）：同义词/共现/LLM 扩展会把「通过 验证」这类带空格的
    短语、`--` / `&&` 这类纯符号、`ge` / `br` 这类 jieba 英文碎渣一并拼进全文检索
    查询式 → 引擎报 Syntax error → 查询被拒 → BM25 返回空列表（异常还被
    logger.debug 吞掉）。症状=整类查询召回为 0 而看不出原因。

    规则：按空白拆开（短语拆成词）→ 丢纯符号 → 丢小写英文短碎渣 → 去重 → 限数。
    另外（2026-09-15）：含路径/连接符的词（`/home/claude_user/x`、`agent-worker`）也要按
    `/-_.` 再拆成子词——索引里的内容是按这些符号切开的，整串当一个 token 查必然 0 命中
    （实测 `'/home/claude_user/trade-platform/'` 查询返回 0 条，而 `claude_user` 能命中）。
    """
    out: List[str] = []
    seen = set()
    for t in terms or []:
        for piece in str(t).split():
            piece = piece.strip()
            if not piece:
                continue
            # 含路径/连接符：拆成子词（原串不可能与索引 token 对齐）
            candidates = [p for p in re.split(r"[/\-_.]+", piece) if p] \
                if re.search(r"[/\-_.]", piece) else [piece]
            for piece in candidates:
                if not piece or piece in seen:
                    continue
                # 至少含一个字母/数字/汉字，否则是纯符号（--、&&、###）
                if not any(ch.isalnum() or "\u4e00" <= ch <= "\u9fff" for ch in piece):
                    continue
                # 小写英文且 <=2 字符 = jieba 切英文的碎渣（ge/br/an/rm/io…），
                # 大写短词（IP/PVE）和纯数字（88）保留
                if len(piece) <= 2 and piece.isascii() and piece.islower():
                    continue
                seen.add(piece)
                out.append(piece)
                if len(out) >= limit:
                    return out
    return out


def _expand_terms(terms: List[str], synonym_map: Dict[str, set]) -> List[str]:
    """用同义词表展开搜索词列表。

    （`stem_synonym_map`），所以查表**原形与词干各试一次** ——
    老表（原形键）与新表（词干键）都能命中，不会出现「扩不出来 ⇒ 这条召回面
    静默失效」。扩出来的词已是词干，查询侧再词干化一次是幂等的（不变）。

    同义词数 > `MAX_SYN_GROUP` 的组**整体跳过、不扩展**（不是截断）。
    为什么：生产 `ks_synonym` 有 1045 组 >50 词、最大一组 840 词（组头
    task/ssh/agent/the），展开后 BM25 查询式被撑成几百词 ⇒ 精度塌方。
    上限取**同一个常量源**（`MAX_SYN_GROUP`，与总线合并侧同源），两处口径漂了
    上限就形同虚设。"""
    if not synonym_map:
        return terms
    from ..domain.splitter import stem_english   # noqa: PLC0415 — 避免加载期环
    expanded = list(terms)
    for t in terms:
        tl = t.lower()
        for key in (tl, stem_english(tl)):
            if key not in synonym_map:
                continue
            syns = synonym_map[key] or ()
            if len(syns) > MAX_SYN_GROUP:
                # 巨型组：整体跳过（截断成 8 个 = 换个姿势继续炸检索）
                if key not in _GIANT_GROUP_WARNED:
                    _GIANT_GROUP_WARNED.add(key)
                    logger.warning(
                        "storage_shared: 同义组 %r 规模 %d > 上限 %d，整组跳过扩展"
                        "（生产脏数据，清理前兜底）", key, len(syns), MAX_SYN_GROUP)
                continue
            for syn in syns:
                if syn not in expanded:
                    expanded.append(syn)
    return expanded
