"""
PostgreSQL 存储后端 — keepsake 第二个存储实现（批 2：读写 + 检索全量）。

🔴 **本批能力边界（务必先读）**
  已实现：ensure_index / store / get_fragment / get_fragments_batch /
    correct_fragments / supersede_fragment / record_feedback / get_hot_topics /
    match_hot_topics / match_attention / entity_timeline / close / health_check /
    **search / search_bm25 / search_knn**
    —— 批 3 —— **discover_synonyms / generate_jieba_dict**（语料维护，与
    SQLite 侧逐条等价；判定链在 `storage_shared` 共用，不在本文件）
  **未实现且显式抛错**：无（PG 侧不再有 NotImplementedError 的方法）。

## 检索怎么做的（零 PG 中文扩展）

🔴 **硬要求：不装 pg_jieba / zhparser 等任何中文分词扩展。** 中文分词全部在
Python 侧用仓库既有的 jieba 做（`splitter.segment_query` → 同义词扩展 →
`_sanitize_terms`，后者含上游 58bf19c/d00b7eb 修过的「路径/连字符词要拆子词」
处理，不绕过），然后：

  写入：`setweight(to_tsvector('simple', <jieba 分词结果>),'A')
         || setweight(to_tsvector('simple', <entities+tags>),'B')`
         存进 `ks_fragment.content_tsv`，建 GIN 索引
         （A=content 对齐 RediSearch `content TEXT WEIGHT 1`；B=entities+tags
           对齐 RediSearch 侧 `@entities`/`@tags` 的 OR 召回面）
  查询：`to_tsquery('simple', 'a' | 'b' | ...)`，**召回**走 GIN 索引，
         **打分**在 Python 侧算真 BM25（k1=1.2 / b=0.75，对齐 RediSearch 默认）
         —— 候选集与改造前逐字相同（ts_rank_cd 只当召回窗口的粗排），
         见 `search_bm25` 的 docstring
  KNN ：`ks_fragment.embedding vector(N)` + HNSW(cosine) 索引，
         `embedding <=> $q` 返回**余弦距离**（0~2，越小越近），
         与 Redis `DISTANCE_METRIC COSINE` 的 doc.score 量纲一致 ⇒ 共用重排函数

  `'simple'` 配置 = 只小写化、不做词干还原 —— 与 jieba 已经切好的词一一对应，
  不会把「迁移」和「转移」合并，也不会二次切词。

## 向量维度/度量对齐（逐字照抄 Redis 索引定义）

`RedisStorage._build_create_index_cmd` 写的是
`embed_bin VECTOR FLAT 6 TYPE FLOAT32 DIM {dim} DISTANCE_METRIC COSINE`。
对应到 PG：`vector(dim)` + `hnsw (embedding vector_cosine_ops)`，dim 取同一个
`self._embed_dim`。索引算法 FLAT↔HNSW 不同（PG 侧要求 HNSW），但**存储类型
（float32）、维度、余弦距离**三项逐字对齐 —— 这三项决定召回语义，索引算法
只决定速度。

与 Redis 侧的字段语义对齐（key 命名/字段名/数值语义都刻意保持一致）：
  * 碎片 key：`memory:frag:<sha256(text)[:12]>`；版本化旧版加 `:<epoch>` 后缀
  * 碎片字段：content / tags / category / source / created / sentiment_score /
    sentiment_label / feedback_score / entities / fragment_type / valid_until /
    is_archived / superseded_by / superseded_at / corrected_at / invalid_at
  * 检索结果字段与 Redis 侧**逐字同形**（见 storage_shared.FRAGMENT_FIELDS +
    `_key` / `_bm25_score` / `_knn_score` / `_sim` / `_combined_score` / `_weights`）
  * 实体时间线 → `ks_entity_timeline`（对齐 `keepsake:entity_timeline:<实体>` ZSET）
  * 实体共现   → `ks_entity_cooc`（对齐 `keepsake:entity_cooc` ZSET）
  * 同义词     → `ks_synonym`（对齐 `keepsake:synonyms` hash）

两个刻意的设计选择：
  1) **连不上直接抛错，不静默降级**。Redis 侧连不上返回 False/None 是历史契约；
     PG 侧故意不照抄 —— 静默降级只会被上层读成「搜不到」。
  2) **不装 psycopg 也能 import 本模块**（连接时才 import），否则不用 PG 的
     人会因为一个 optional 依赖把整个 keepsake 拖挂。

ponytail: 检索后处理（RRF / v2 过滤 / 综合重排 / 批量载入）与注意力、热词的
加权公式**不在本文件**，全在 `storage_shared.py`，Redis 与 PG 绑定的是同一批
函数对象；本文件只写「怎么把候选取出来」的 SQL。


> **2026-11 校准**：Redis 后端已整体移除（2.0.0）。本文件里大量「与 Redis 侧对齐 /
> 同源 / 逐字一致」的行文是**设计出处记录**（列名、blob 布局、判据口径的历史来源），
> 指向 1.1.x 的实现，不是现行后端清单 —— 现行后端只有 PG / SQLite，共用实现看
> `core/shared.py` 与 `core/factory.py`。

"""

from __future__ import annotations

import functools
import hashlib
import logging
import math
import random
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from ..domain.emotion import analyze_emotion
from ..domain.splitter import extract_entities, extract_keywords, segment_query
# 代理注册表 `ks_agent` 的 DDL 唯一定义处（本模块只 import，不重复实现语义）
from ..govern.registry import (KS_AGENT_DDL, CRED_INDEX_DDL, CRED_INDEX_NAME,
                               KS_CREDENTIAL_DDL, TABLE_CREDENTIAL,
                               TABLE as TABLE_KS_AGENT)
from ..govern.registry import is_broken_connection_error
# 归属判据（`agent:<id>` 标签）—— 与检索/core 可见性同一把尺子（govern 只依赖
# 标准库，不反向 import core ⇒ 不成环）。
from ..govern.visibility import fragment_owner
from .base import (
    TOMBSTONE_TABLE,
    StorageBase,
    entities_for_content,
    fire_hits,
    idem_cutoff_iso,
    idem_now_iso,
    normalize_time_bound,
    tombstone_now_iso,
)
from .shared import (          # 与 Redis 共用的检索后处理（同一批函数对象）
    FRAGMENT_FIELDS,
    SEARCH_FIELDS,
    CHAIN_HEAD_SQL,
    agent_tag,
    replace_agent_tag,
    CONTRACT_V2_COLUMNS,
    CONTRACT_V2_MIGRATION_HINT,
    VOID_KEY,
    append_supersedes,
    DEFAULT_REV,
    REV_COLUMN,
    next_rev,
    rev_of,
    DECAY_HALF_DAYS,
    FEEDBACK_NEGATIVE_PENALTY,
    FEEDBACK_POSITIVE_BOOST,
    HOT_TOPIC_BOOST,
    HOT_TOPIC_DECAY_HALF_DAYS,
    _parse_iso_dt,
    apply_v2_filters,
    attention_boost_from_topics,
    hot_topic_weighted_hits,
    is_chain_head,
    load_fragments_by_keys,
    rrf_fuse,
    rerank_with_decay,
    scoring_now_ts,
    stamp_owner_tag,
    stem_synonym_map,
    TRGM_FALLBACK_SCORE,
    tag_match_sql,
    visibility_filter_sql,
    UNATTRIBUTED_AGENT,
    # 语料维护的纯计算（与 SQLite 侧同一批函数对象，见 storage_shared 的说明）
    accumulate_co_occurrence,
    accumulate_word_freq,
    discover_synonym_pairs,
    fragment_key_for,
    jieba_dict_entries,
    jieba_dict_words,
    merge_synonym_maps,
    synonym_rows,
    synonym_words,
    # 分词口径单源 + 确定性 tiebreaker（2026-10 ks_recall_v1，见 storage_shared 的说明）
    query_lexemes,
    tiebreak_by_key,
    tsv_lexemes,
    # 检索面长度地板（2026-10 ks_lenfloor，见 storage_shared 的说明）
    DEFAULT_MAX_CONTENT_LEN,
    content_len_clause,
    resolve_max_content_len,
)
# 查询式构造复用 Redis 侧的同一套（同义词扩展 + 路径/连字符拆子词的 sanitize）。
# 复用而不是重抄：上游 58bf19c/d00b7eb 修过这套的坑，两边各写一份必漂移。
# storage.py 只在函数体内延迟 import storage_pg，模块级不反向依赖 ⇒ 无循环。
from .shared import _expand_terms, _sanitize_terms

# 日志名**钉在搬家前的模块名上**：logger 名是对外可观测行为（外部 log 配置、
# caplog 过滤都按名找），搬目录不改名，否则等于悄悄改行为。
logger = logging.getLogger("keepsake.storage_pg")

# 检索参数默认值 —— 与 storage.py 的 DEFAULT_* 逐字对齐
DEFAULT_CANDIDATE_COUNT = 10   # KNN 候选数
# 🔴 2026-10 ks_recall_v1：20 → 200。**候选池过小是本单第一号失手原因**
# （生产实测 3,740 条碎片、`search_bm25("StrategyCompare")` 返 0 条，而同一条碎片
#   `content_tsv @@ plainto_tsquery('simple','回测')` = true ⇒ 在索引里，
#   只是排在候选窗口第 20 名之外）。
# 旧配置键 `bm25_limit` 原样保留且优先，改配置即可回到小池做对照。
DEFAULT_BM25_LIMIT = 200
DEFAULT_FINAL_LIMIT = 5        # 最终返回条数
# 🔴 2026-10 ks_lenfloor：模块级 `MAX_CONTENT_LEN = 600` **退役** ⇒ 改「类级默认」
#    （`PgStorage.MAX_CONTENT_LEN`，缺省 5000，见 storage_shared 的长度地板一节）。
#    600 旧值曾把 103 条生产正经条目（600–2408 字符）整条隐身 —— 条目 get 可取、
#    search 零召回。地板**可配置**（retrieval.max_content_len，缺省 5000）；
#    谓词吃实例值 `self._max_content_len`。
TS_RANK_NORM = 32              # ts_rank_cd 归一化位：rank/(1+rank)（只用于召回窗口粗排）

# ---- BM25 参数（与 RediSearch 默认逐字一致）----
# 🔴 为什么不用 ts_rank_cd 当最终相关性分：ts_rank_cd 是**覆盖密度**，
#    输出离散且**大量并列** —— 归一化后 `_sim` 这一维失去分辨率，
#    几百条候选挤在同一分上，名次就被时间衰减/情绪/热词/注意力这些
#    非相关性维度决定了。实测同一查询下 top-50 候选里最大同分簇 50/50（全并列）。
BM25_K1 = 1.2                  # 词频饱和参数（RediSearch 默认 1.2）
BM25_B = 0.75                  # 文档长度归一化（RediSearch 默认 0.75）

# ---- 检索热路径的进程级 TTL 快照（PG 侧，2026-10 ks_pg_perf）----
#
# 🔴 为什么需要（实测取证见 /tmp/ks_pgperf_rootcause.txt）：
#   PG 后端一次 search() 里，**每条候选**的重排都会各发 1 次
#   `match_hot_topics` + 1 次 `match_attention`（storage_shared.rerank_with_decay
#   是共用代码，两个后端同一份函数对象，不在这里动）；加上 BM25 的语料统计聚合
#   （N/avgdl/df 全表 unnest）与每次检索重查同义词表 ⇒ 一次检索几十上百条 SQL。
#   这些查询**每次返回的行完全一样**（只随时间过期），所以缓存「行」而不是结果值。
#
# 与 Redis 侧 `_FRAG_CACHE` 的 TTL 快照同源做法；默认 60s，
# 构造参数 `snapshot_ttl_s` 可调，**设成 0 即彻底关掉快照**（回到每次实查）。
DEFAULT_SNAPSHOT_TTL_S = 60.0

#: 进程级快照 `{目标库指纹: {(group, key): (单调时刻, 值)}}`。
#: 按库指纹分桶 —— 同进程里连多个库不会串味。
#: 单进程单线程检索热路径，**不加锁**（写入都在各自的 GIL 原子步内，
#: 丢一次快照只是下条语句多查一次库，不会读到半个对象）。
_SNAPSHOTS: Dict[str, Dict[tuple, tuple]] = {}

#: KNN 走 HNSW 时内层**多取几倍**再过活记忆过滤。
#: 改写前是「先过滤后排序取 top-N」，过滤掉多少条就少返回多少条；
#: 改写后（HNSW 只能先给有序候选、过滤在索引扫描之后）必须多取一些，
#: 否则「最近的 N 条里有一半是已失效碎片」会把结果集打空。
#: ponytail: 固定倍数、不做自适应回填。失效/超长碎片占比 >25% 时召回会掉，
#: 升级路径：按外层存活数不足再补一轮索引查询（代价是一次额外往返）。
KNN_OVERFETCH = 4

# 🔴 本文件**不**复制一份 HOT_TOPIC_* Redis key 名（那是 Redis 侧的物理布局）。
# PG 的话题榜在 ks_hot_topic 表里，scope 列区分三榜，语义在 _TOPIC_SCOPES 里。
_ENTITY_COOC_TTL = 2592000  # 30 天，对齐 Redis 侧 ENTITY_COOC_TTL


_TOPIC_SCOPE_ALL = "all"
_TOPIC_SCOPE_DAILY = "daily"
_TOPIC_SCOPE_WEEKLY = "weekly"
# 三榜（对齐 Redis 侧 keepsake:hot_topics{,:daily,:weekly} 三个 ZSET；
# PG 用 ks_hot_topic.scope 列区分，不复制 Redis 的物理 key 名）
_TOPIC_SCOPES = (_TOPIC_SCOPE_ALL, _TOPIC_SCOPE_DAILY, _TOPIC_SCOPE_WEEKLY)
# Redis 侧按 key 设整集 TTL；PG 侧逐行 expire_ts 等价
_TOPIC_TTL = {
    _TOPIC_SCOPE_ALL: 86400 * 7,
    _TOPIC_SCOPE_DAILY: 86400 * 2,
    _TOPIC_SCOPE_WEEKLY: 86400 * 14,
}
# 注意力三榜的 scope 取值与话题榜同名同义（PG 侧不按 Redis key 区分）。
# 三档 TTL 与 `attention._ATTENTION_TTL` 逐字对齐（7/2/14 天）。
_ATTENTION_SCOPES = _TOPIC_SCOPES
_ATTENTION_TTL = {
    _TOPIC_SCOPE_ALL: 86400 * 7,
    _TOPIC_SCOPE_DAILY: 86400 * 2,
    _TOPIC_SCOPE_WEEKLY: 86400 * 14,
}

#: 从 `tags` 文本里取**归属代理 id** 的正则（归属记在 `agent:<id>` 标签里 ——
#: `ks_fragment` 没有独立的 agent 列，判据与 `govern/visibility.py::fragment_owner`
#: 同一把尺子：逗号/竖线边界上的**完整** `agent:` 标签，只取第一个命中）。
_AGENT_TAG_RE = r"(?:^|,|\|)\s*agent:([^,|]*)"

# 碎片表列（与 Redis hash 字段一一对应；embed_bin 本批只留位不写）
FRAGMENT_COLUMNS = (
    "key", "content", "tags", "category", "source", "created",
    "sentiment_score", "sentiment_label", "feedback_score",
    "entities", "fragment_type", "valid_until", "is_archived",
    "superseded_by", "superseded_at", "corrected_at", "invalid_at",
    # 契约 v2 的四根（2026-10 keepsake_contract_v2，见 storage_shared 的说明）。
    # 与 maintenance 三列一样：ensure_index 会「先查后补」自动补上，但读/写路径
    # 仍按 `_contract_v2_missing` 做缺列降级（老库未迁移时不至于整条路报 500）。
    "is_latest", "supersedes", "supersede_reason", "applicability",
    # rev（2026-10 ks_memory_rev_cas）：乐观并发版本号。**只是数据字段**，
    # 不进任何检索排序/打分公式 —— 它只回答「我读到的还是不是最新版」。
    # 缺列时读路径会剔掉这根（`_read_columns`）并兜成 '1'，见 storage_shared。
    REV_COLUMN,
)

# --------------------------------------------------------------------------
# 连接池参数（2026-10 ks_pg_pool）
#
# 🔴 为什么是这些数：
#   * `min_size=1` —— 平时只养一条（省 PG 的连接槽），不够时池子自己长；
#   * `max_size=8` —— 现有并发度上界：检索那两路并行（主线程 + 2 worker）
#     再加控制台/API 的并发请求，8 条够用；真要更高就调这里（**池会排队**，
#     借不到就抛 PoolTimeout ⇒ 走 fail-closed，文案说清楚「服务端暂时读不到」）。
#   * `max_idle=60` —— 空闲超过 60s 就回收（不占着 PG 的连接槽）；
#   * `max_lifetime=3600` —— 连接最长活 1 小时，到期换新（防长连累积的半死状态）。
# --------------------------------------------------------------------------
POOL_MIN_SIZE = 1
POOL_MAX_SIZE = 8
POOL_MAX_IDLE_S = 60.0
POOL_MAX_LIFETIME_S = 3600.0
#: 借连接的等待上限（秒）—— 超过就抛 PoolTimeout（fail-closed，不静默降级）
POOL_CHECKOUT_TIMEOUT_S = 30.0

# --------------------------------------------------------------------------
# 进程级**共享**连接池注册表（2026-10 pg_pool_singleton）
#
# 🔴 为什么必须有（主脑 2026-10-23 实测取证）：
#   Hermes 网关**每起一个会话就实例化一次 KeepsakeProvider** → 各自
#   `storage_from_config` 建一个 PgStorage → 各带一个自己的 ConnectionPool
#   （min1/max8）。会话销毁时 `provider.shutdown()` 未必被宿主调用 ⇒ 池与连接
#   就滞留。实测：网关进程（uptime 6.5h）对 180:5432 挂了 95 条连接，其中
#   73 条纯 idle>1h；180 的 max_connections=100 被打满 ⇒ kb 读写全阻。
#   服务端闲时回收只是止血，根治只有一个办法：**同一 DSN 全进程只有一个池**，
#   谁用都借它（借/还由池管，连接数恒定 ≤ max_size）。
#
# 🔴 键 = conninfo 字符串（**不另做归一解析**：DSN 形式与 host/port 形式本来就
#   是两种写法，硬要归一反而会引入「归一错了 ⇒ 连错库」的新风险）。
#   值 = 池对象。
#
# 🔴 **注册表里永不移除**：移了 ⇒ 下一个实例又会建一个新池 ⇒ 又是一批连接
#   （正是本单要根治的那个泄漏）。连接的回收交给**池自身**的
#   `max_idle=60s` / `max_lifetime=3600s` 机制。
#   也**不加引用计数**：谁在用池由「借/还」决定，池空了自然被回收；
#   引用计数只会把「谁最后走」这种说不清的事变成 bug 的温床。
# --------------------------------------------------------------------------
_SHARED_POOLS: Dict[str, Any] = {}

#: 注册表的**独立**锁（与实例内的 `_conn_lock` 分开：注册表是**跨实例**的全局态，
#: 而 `_conn_lock` 是实例私有的、还兼着检索线程池的惰性建）。
_SHARED_POOLS_LOCK = threading.Lock()

#: 每个 conninfo 的池是「**谁建的**」（`_build_pool` 的底层函数对象）。
#: 建池实现换了（子类覆盖 / 测试注入）就说明池的口径变了，旧池不该再被别的
#: 实现复用 —— 换新池。生产路径上这个函数恒定 ⇒ 判据退化成「同 DSN 即同池」。
_SHARED_POOL_SRC: Dict[str, Any] = {}


def _close_pool(pool: Any) -> None:
    """关掉一个池 —— **关不掉也不许挡住别的清理**（只记警告）。"""
    try:
        pool.close()
    except Exception as e:      # noqa: BLE001
        logger.warning("storage_pg: 关连接池失败: %s: %s", type(e).__name__, e)


def _pool_closed(pool: Any) -> bool:
    """池是不是已经关了（判据用 `closed` 属性；没有这个属性的假池一律当没关）。"""
    return bool(getattr(pool, "closed", False))

# 🔴 **DDL 一律拆成 (对象名, 语句) 两元组**：`ensure_index()` 拿对象名去
# information_schema / pg_indexes 核对，**只补真缺的那些**。
# 为什么不能把整段 DDL 无脑重发（这正是线上死锁的根因，见 ensure_index 的 docstring）：
# `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` **列已存在也要拿 ACCESS EXCLUSIVE**，
# 与并发 DML 互等成环；`CREATE INDEX IF NOT EXISTS` 也要拿 SHARE 锁挡写。
# 详见 `SCHEMA_ADVISORY_LOCK_KEY` 一节。
_DDL_TABLES = (
    ("ks_fragment", """
    CREATE TABLE IF NOT EXISTS ks_fragment (
        key             text PRIMARY KEY,
        content         text NOT NULL DEFAULT '',
        tags            text NOT NULL DEFAULT '',
        category        text NOT NULL DEFAULT '',
        source          text NOT NULL DEFAULT '',
        created         text NOT NULL DEFAULT '',
        sentiment_score text NOT NULL DEFAULT '',
        sentiment_label text NOT NULL DEFAULT '',
        feedback_score  text NOT NULL DEFAULT '0',
        entities        text NOT NULL DEFAULT '',
        fragment_type   text NOT NULL DEFAULT '',
        valid_until     text NOT NULL DEFAULT '',
        is_archived     text NOT NULL DEFAULT '',
        superseded_by   text NOT NULL DEFAULT '',
        superseded_at   text NOT NULL DEFAULT '',
        corrected_at    text NOT NULL DEFAULT '',
        invalid_at      text NOT NULL DEFAULT '',
        embed_bin       bytea,
        -- 202-10 ks_pmn：合并（consolidator）维护的字段。
        --   level       多级提炼层级（原始=1，首次合并=2…）；只有 consolidator 写
        --   consumed_by 被哪条 consolidated 碎片吞掉（`memory:frag:<hash>`）
        --   consumed_at 合并发生时刻（ISO8601）
        -- 三列都由 ALTER 路径补（见 _MAINTENANCE_COLUMN_DDL），
        -- DEFAULT '' 兼容存量行：consolidator 的 int(f.get("level","1")) 本就容错。
        level           text NOT NULL DEFAULT '',
        consumed_by     text NOT NULL DEFAULT '',
        consumed_at     text NOT NULL DEFAULT '',
        -- 2026-10 keepsake_contract_v2：演化链 + 适用条件（语义见
        -- storage_shared.CONTRACT_V2_COLUMNS）。is_latest 默认 '1' = 链头，
        -- 存量行 ALTER 补列时统一落 '1' ⇒ 迁移后检索面一字不变。
        is_latest       text NOT NULL DEFAULT '1',
        supersedes      text NOT NULL DEFAULT '',
        supersede_reason text NOT NULL DEFAULT '',
        applicability   text NOT NULL DEFAULT '',
        -- 2026-10 ks_memory_rev_cas：乐观并发版本号（HTTP ETag / If-Match 的
        -- 那套思路）。默认 '1' ⇒ 存量行 ALTER 补列后版本号与迁移前一致。
        rev             text NOT NULL DEFAULT '1'
    )
    """),
    # 对齐 keepsake:entity_timeline:<实体> ZSET（member=碎片 key，score=时间戳）
    ("ks_entity_timeline", """
    CREATE TABLE IF NOT EXISTS ks_entity_timeline (
        entity    text NOT NULL,
        frag_key  text NOT NULL,
        ts        double precision NOT NULL,
        PRIMARY KEY (entity, frag_key)
    )
    """),
    # 对齐 keepsake:entity_cooc ZSET（member="a||b"，score=共现次数）
    ("ks_entity_cooc", """
    CREATE TABLE IF NOT EXISTS ks_entity_cooc (
        pair      text PRIMARY KEY,
        score     double precision NOT NULL DEFAULT 0,
        expire_ts double precision NOT NULL
    )
    """),
    # 对齐 keepsake:hot_topics{,:daily,:weekly} 三个 ZSET（scope 列区分）
    ("ks_hot_topic", """
    CREATE TABLE IF NOT EXISTS ks_hot_topic (
        scope     text NOT NULL,
        topic     text NOT NULL,
        score     double precision NOT NULL DEFAULT 0,
        expire_ts double precision NOT NULL,
        PRIMARY KEY (scope, topic)
    )
    """),
    # 对齐 keepsake:hot_topics:last_seen hash
    ("ks_hot_topic_seen", """
    CREATE TABLE IF NOT EXISTS ks_hot_topic_seen (
        topic     text PRIMARY KEY,
        last_seen double precision NOT NULL
    )
    """),
    # 对齐 keepsake:attention{,:daily,:weekly} 三个 ZSET
    ("ks_attention", """
    CREATE TABLE IF NOT EXISTS ks_attention (
        scope     text NOT NULL,
        topic     text NOT NULL,
        score     double precision NOT NULL DEFAULT 0,
        expire_ts double precision NOT NULL,
        PRIMARY KEY (scope, topic)
    )
    """),
    # 对齐 keepsake:synonyms hash（term → JSON 数组）
    ("ks_synonym", """
    CREATE TABLE IF NOT EXISTS ks_synonym (
        term     text PRIMARY KEY,
        synonyms jsonb NOT NULL DEFAULT '[]'::jsonb
    )
    """),
    # 2026-10 ks_hit_tracking：检索命中事件（**纯追加**，与 ks_fragment 无外键 ——
    # 碎片被删/归档后事件行仍要留着，否则「曾经热过」这个信号会随归档消失）。
    # ts 用 timestamptz（不是本库惯用的 text ISO）：窗口统计要按时间范围聚合/比较，
    # timestamptz 由 PG 自己算时区，不会因为某天机器时区变了就把窗口切歪。
    ("ks_hit_event", """
    CREATE TABLE IF NOT EXISTS ks_hit_event (
        key text        NOT NULL,
        ts  timestamptz NOT NULL DEFAULT now()
    )
    """),
    # 2026-10 ks_idem：写请求幂等键登记（治「超时后重试落第二条同题条目」）。
    # owner = 归属代理（本次实际打标的 agent:<id>）⇒ A 代理的键命中不了 B 的条目。
    # created 用 text（固定宽度 ISO-8601 UTC，见 core/base.idem_now_iso）——
    # TTL 判定按字典序 == 时序，比 timestamptz 少一层时区转换的坑。
    ("ks_idem_event", """
    CREATE TABLE IF NOT EXISTS ks_idem_event (
        owner    text NOT NULL,
        idem_key text NOT NULL,
        frag_key text NOT NULL,
        created  text NOT NULL,
        PRIMARY KEY (owner, idem_key)
    )
    """),
    # 2026-11 ks_tombstone：删除墓碑（删过可查证 + 复活 rev 接续）。
    # key 就是碎片的 key（内容哈希）⇒ 复活同正文时命中它，rev 从它接续。
    # agent_id = 被删那条的归属（写墓碑时用 govern.visibility.fragment_owner 解析）。
    ("ks_tombstone", """
    CREATE TABLE IF NOT EXISTS ks_tombstone (
        key        text PRIMARY KEY,
        agent_id   text NOT NULL DEFAULT '',
        rev        text NOT NULL DEFAULT '1',
        deleted_at text NOT NULL DEFAULT ''
    )
    """),
    # 2026-10 ks_agent_registry：代理注册表（身份 / 角色 / 凭据 / 上下文开关）。
    # DDL **不在这里另抄一份** —— 唯一定义处是 `govern/registry.py::KS_AGENT_DDL`
    # （它只依赖标准库，反向 import 不会成环）；两个后端建表语句复制一份必然漂，
    # 而漂的后果是「注册表在一侧永远不存在、治理在换后端时静默失效」。
    (TABLE_KS_AGENT, KS_AGENT_DDL),
    # 2026-11 ks_multi_credential：一个代理可持多把凭据（逐把作废 / 逐把看用量）。
    # DDL 同样**不在这里另抄** —— 唯一定义处 `govern/registry.py::KS_CREDENTIAL_DDL`。
    (TABLE_CREDENTIAL, KS_CREDENTIAL_DDL),
)

_DDL_INDEXES = (
    # 多凭据（11-14）：一把凭据一个哈希，全局唯一 —— 撞号就是复制粘贴事故，
    # 让库直接拒（语句来自 registry，别处不抄第二份）。
    (CRED_INDEX_NAME, CRED_INDEX_DDL),
    ("idx_ks_entity_timeline_ts",
     "CREATE INDEX IF NOT EXISTS idx_ks_entity_timeline_ts "
     "ON ks_entity_timeline (entity, ts DESC)"),
    # 窗口统计的主查询形态就是「按 key 取窗口内事件数」，(key, ts) 一条索引覆盖。
    # ponytail: prune_hit_events 按 ts 删是顺序扫 —— 90 天窗口 + 每 key 300 秒
    # 去抖，行量本来就不大；真嫌慢再加一条 (ts) 索引（代价是每次打点多写一条索引）。
    ("idx_ks_hit_event_key_ts",
     "CREATE INDEX IF NOT EXISTS idx_ks_hit_event_key_ts "
     "ON ks_hit_event (key, ts)"),
    # TTL 清理（idem_purge）按 created 删 ⇒ 一条 (created) 索引够了。
    ("idx_ks_idem_event_created",
     "CREATE INDEX IF NOT EXISTS idx_ks_idem_event_created "
     "ON ks_idem_event (created)"),
)

# 🔴 content_tsv / embedding 两列**不能**写进上面这段 DDL：
#   embedding 的维度是运行期才知道的（`vector(dim)`），写死就是「换个 embedder
#   模型维度就建错表」。所以走 ensure_index() 里的「检查→ALTER→建索引」。
SEARCH_COLUMNS = ("content_tsv", "embedding")

# 202-10 ks_pmn：合并（consolidator）需要的 3 列。**不进 FRAGMENT_COLUMNS** ——
# FRAGMENT_COLUMNS 是检索结果的字段形状，Redis 侧 `_fetch_fragments` 按
# FRAGMENT_FIELDS 裁剪、不含这三列；加进去会让 PG 侧检索结果多出字段 ⇒ 形状漂移。
# 维护路径（合并/遗忘）单独按 MAINTENANCE_COLUMNS 读。
MAINTENANCE_COLUMNS = ("level", "consumed_by", "consumed_at")


# ---------------------------------------------------------------------------
# content_tsv 的**唯一拼法与分词口径**（写路径三处共用，见 tsv_expr_params）
# ---------------------------------------------------------------------------
#
# 🔴 为什么必须单点：`upsert_fragment` / `store` / `update_fragment_content`
#   都往 `content_tsv` 写。若新原语另写一份 `to_tsvector` 拼法（哪怕只差
#   `'simple'` 配置或 A/B 权重位），后果是**正文改了、索引没跟着改** ——
#   检索不报错、不空召回，只是**召回错内容**，这是最难被发现的一类失败。
#   分词也走同一份 `tsv_lexemes`（= `_tsv_tokens` 的实现），不做二次实现。
TSV_SETWEIGHT_SQL = ("setweight(to_tsvector('simple', %s), 'A') "
                     "|| setweight(to_tsvector('simple', %s), 'B')")


def tsv_expr_params(content: str, entities: str = "", tags: str = "") -> List[str]:
    """`TSV_SETWEIGHT_SQL` 的两个绑定参数：正文词元（A）+ 实体/标签词元（B）。

    三处写路径都调它 —— 拼接口径（`TSV_SETWEIGHT_SQL`）与分词口径
    （`tsv_lexemes`）**同源**。要改权重位或换分词器，只改这一处。

    🔴 2026-10 ks_en_stem：**标签流不进词干化**（`stem=False`）。
    标签是「精确逗号边界」判据（`storage_shared.tag_match_sql` / 写闸 / 可见性
    都按它判），而词干化会把 "shared" 砍成 "share" ⇒ 索引里的标签词与标签列
    对不上 ⇒ 写闸与可见性失效。实体是内容词（"Redis"），与正文同路词干化。
    """
    return [" ".join(tsv_lexemes(content)),
            " ".join(tsv_lexemes(entities or "") + tsv_lexemes(tags or "", stem=False))]


def _maintenance_column_ddl() -> tuple:
    """合并所需的 3 列的 ALTER —— (列名, 语句)。

    与 `_search_column_ddl` 同理走「先查后补」：列已在就不发 ALTER
    （无条件发 ADD COLUMN 会拿 ACCESS EXCLUSIVE 挡写，见 ensure_index docstring）。

    🔴 **为什么这三条必须带 `IF NOT EXISTS`，而 content_tsv/embedding 那两条不带**：
    这 3 列**同时**写进了 `_DDL_TABLES` 的 `CREATE TABLE ks_fragment`（新库一次建全），
    所以**全新库**上 `_plan_schema_ddl` 会排出「CREATE TABLE（含 level…）」+
    「ADD COLUMN level」（先查后补查不到）两条同事务语句 ⇒ 后者
    `DuplicateColumn: column "level" already exists` ⇒ 整个迁移段回滚、
    ensure_index 重试 3 次后**返回 False**、provider 初始化中止。
    实测（隔离 schema、embed_dim=4）复现：`FRESH ensure_index -> False`。
    `IF NOT EXISTS` 让第二条退化成 no-op，两条路径（CREATE / ALTER）都幂等。
    content_tsv/embedding 不在 CREATE TABLE 里（维度运行期才知道），无此撞车，不加。
    """
    return tuple(
        (c, f"ALTER TABLE ks_fragment ADD COLUMN IF NOT EXISTS {c} text NOT NULL DEFAULT ''")
        for c in MAINTENANCE_COLUMNS
    )


def _contract_v2_column_ddl() -> tuple:
    """契约 v2 四列的 ALTER —— (列名, 语句)。

    与 `_maintenance_column_ddl` 同一个套路：走「先查后补」（列已在就不发 ALTER），
    且**必须带 `IF NOT EXISTS`** —— 这四列同样写进了 `_DDL_TABLES` 的
    `CREATE TABLE ks_fragment`，全新库上会排出「CREATE（含四列）」+「ADD COLUMN」
    两条同事务语句，不带 `IF NOT EXISTS` 第二条就撞 DuplicateColumn ⇒ 迁移段回滚。

    🔴 **这里只补列，不建索引**：`is_latest` 的判据写在 `_search_filter_sql` 里，
    与 `invalid_at`/`valid_until` 一样是「过滤而不是点查」，没有索引可用；
    给它建 GIN 索引是本项目最典型的那种「造没人用的数据」—— 所以迁移脚本里
    也刻意不加索引（见 docs/sql/20261018_contract_v2.sql 的说明）。
    """
    return tuple(
        (c, f"ALTER TABLE ks_fragment ADD COLUMN IF NOT EXISTS {c} "
            f"{_CONTRACT_V2_COLUMN_DDL[c]}")
        for c in CONTRACT_V2_COLUMNS
    )


#: rev 列的列声明（2026-10 ks_memory_rev_cas）。默认 '1' ⇒ 存量行 ALTER 补列后
#: 版本号与迁移前一致（=「没改过」），迁移对调用方是**零感知**的。
REV_COLUMN_DDL = "text NOT NULL DEFAULT '1'"

#: rev 列的迁移提示（缺列时报人话 + 迁移 SQL，绝不静默降级成「无条件覆盖」）。
REV_MIGRATION_HINT = (
    "ALTER TABLE ks_fragment ADD COLUMN IF NOT EXISTS rev text NOT NULL DEFAULT '1';"
)


def _rev_column_ddl() -> tuple:
    """rev 列的 ALTER —— (列名, 语句)。

    与 `_maintenance_column_ddl` / `_contract_v2_column_ddl` 同一个套路：
    走「先查后补」（列已在就不发 ALTER），且**必须带 `IF NOT EXISTS`** ——
    全新库上 `_DDL_TABLES` 的 CREATE TABLE 已含 rev，再补一条不带 IF NOT EXISTS
    的 ALTER 会撞 DuplicateColumn ⇒ 整个迁移段回滚。

    🔴 **这里只补列，不建索引**：rev 的判据是「按主键点查后比对」，
    主键索引已经覆盖 ⇒ 专门给 rev 建索引是本项目最典型的「造没人用的数据」。
    """
    return (
        (REV_COLUMN,
         f"ALTER TABLE ks_fragment ADD COLUMN IF NOT EXISTS {REV_COLUMN} {REV_COLUMN_DDL}"),
    )


#: 四根列的列声明（`is_latest` 默认 '1'，其余空串）。建表与补列共用同一份，
#: 复制两遍必然漂 —— 漂的后果是「空库存表建成默认空串」而「新库补列默认 '1'」。
_CONTRACT_V2_COLUMN_DDL = {
    "is_latest": "text NOT NULL DEFAULT '1'",
    "supersedes": "text NOT NULL DEFAULT ''",
    "supersede_reason": "text NOT NULL DEFAULT ''",
    "applicability": "text NOT NULL DEFAULT ''",
}


def _search_column_ddl(dim: int) -> tuple:
    """批 2 检索列的 ALTER —— (列名, 语句)。

    对齐 `RedisStorage._build_create_index_cmd` 的
    `VECTOR FLAT 6 TYPE FLOAT32 DIM {dim} DISTANCE_METRIC COSINE`：
      * float32 存储  → `vector(dim)`（pgvector 的元素类型就是 float4）
      * 余弦距离      → `vector_cosine_ops`（`<=>` 运算符）
      * 索引算法      → HNSW（Redis 侧 FLAT 是精确检索；PG 侧 pgvector 0.8.1
                       要求 HNSW 才能建向量索引，且召回语义由距离度量决定，
                       与索引算法无关）

    两列同批**只补缺的那列** —— 列已在就不发 ALTER（见 `ensure_index` docstring：
    无条件发 `ADD COLUMN IF NOT EXISTS` 会拿 ACCESS EXCLUSIVE，与并发 DML 互等成环）。
    """
    if dim < 1:
        raise ValueError(f"embed_dim must be a positive integer, got {dim}")
    return (
        ("content_tsv",
         "ALTER TABLE ks_fragment ADD COLUMN content_tsv tsvector"),
        ("embedding",
         f"ALTER TABLE ks_fragment ADD COLUMN embedding vector({int(dim)})"),
    )


def _search_index_ddl() -> tuple:
    """批 2 两个检索索引 —— (索引名, 语句)。"""
    return (
        ("idx_ks_fragment_content_tsv",
         "CREATE INDEX IF NOT EXISTS idx_ks_fragment_content_tsv "
         "ON ks_fragment USING GIN (content_tsv)"),
        ("idx_ks_fragment_embedding_hnsw",
         "CREATE INDEX IF NOT EXISTS idx_ks_fragment_embedding_hnsw "
         "ON ks_fragment USING hnsw (embedding vector_cosine_ops)"),
    )


# ---------------------------------------------------------------------------
# 零命中救援档：pg_trgm 子串匹配（2026-10 ks_en_stem）
# ---------------------------------------------------------------------------
#
# 🔴 为什么要有这一档：字面路（tsquery）对**连体标识符**无能为力 ——
#   `StrategyCompare01(2026` 这种串切不成词元 ⇒ 整块进不了 tsquery ⇒ 恒 0 命中
#   （生产实测的已知病灶）。子串匹配绕开分词，直接在正文上找。
#
# 🔴 **只在 BM25 零命中时走**（调用点在 `_bm25_thin`）：有命中就**不多查**。
#
# 🔴 **可见性不许破口**：兜底档带的是**与主路同一套**的过滤条件
#   （`storage_shared.visibility_filter_sql` / `tag_match_sql`）⇒ 非 primary
#   依然搜不到未共享代理的正文。

#: `content` 列上的 GIN trigram 索引（子串匹配的加速件，**非必需**：
#: 没有它兜底档退化成顺序扫，慢一点而已）。
TRGM_INDEX_NAME = "idx_ks_fragment_content_trgm"
TRGM_INDEX_SQL = ("CREATE INDEX IF NOT EXISTS idx_ks_fragment_content_trgm "
                  "ON ks_fragment USING GIN (content gin_trgm_ops)")


# =============================================================================
# BM25 打分（纯计算，零新扩展）
# =============================================================================

def _parse_tfs(raw: Any) -> Dict[str, float]:
    """把 SQL `array_agg(lexeme || ':' || tf)` 解成 `{lexeme: tf}`。

    lexeme 里理论上不会出现 `:`（`to_tsvector('simple', ...)` 的词元不含冒号），
    所以用 `rpartition` 从**右边**切，词元本身含分隔符也不会切错。
    驱动/适配器把 text[] 退回字符串时（`{a:1,b:2}`）也照样能解。
    """
    out: Dict[str, float] = {}
    if not raw:
        return out
    if isinstance(raw, str):
        items: List[str] = [s for s in raw.strip("{}").split(",") if s]
    else:
        items = [str(s) for s in raw]
    for item in items:
        lexeme, sep, tf = item.rpartition(":")
        if not sep or not lexeme:
            continue
        try:
            out[lexeme] = float(tf)
        except (TypeError, ValueError):
            continue
    return out


def bm25_score(
    tfs: Dict[str, float],
    doclen: float,
    n_docs: float,
    avgdl: float,
    dfs: Dict[str, float],
    k1: float = BM25_K1,
    b: float = BM25_B,
) -> float:
    """单篇文档的 BM25 分 —— RediSearch 的公式，零新扩展。

        idf(t) = ln(1 + (N - df(t) + 0.5) / (df(t) + 0.5))
        score  = Σ_t idf(t) * tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl/avgdl))

    参数:
        tfs:    {查询词: 该文档内的词频}（来自 content_tsv 的 positions 数组长度）
        doclen: 该文档的词元总数（**同一口径**：content_tsv 里 positions 的总长度，
                就是入库时 jieba 分词后的词数，不另算、不重切）
        n_docs: 语料文档数 N；avgdl: 平均长度
        dfs:    {查询词: 语料里的文档频率}

    `idf` 用 RediSearch 的 `ln(1 + ...)` 变体（不是 Lucene 的 `ln((N-df+0.5)/(df+0.5))`）：
    短查询里常见的高 df 词在 Lucene 变体下 idf 会变成负数、把**长文档**顶上来。
    """
    if not tfs or n_docs <= 0 or avgdl <= 0:
        return 0.0
    denom_base = k1 * (1.0 - b + b * (float(doclen) / avgdl))
    total = 0.0
    for term, tf in tfs.items():
        tf = float(tf)
        if tf <= 0:
            continue
        df = float(dfs.get(term, 0.0))
        if df <= 0:
            continue
        idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
        total += idf * (tf * (k1 + 1.0)) / (tf + denom_base)
    return total


# =============================================================================
# 迁移段（ensure_index）的并发安全参数
# =============================================================================

# 🔴 固定 advisory lock key —— 全库迁移段共用一把，**永不要改**。
#   改了等于并发迁移不再互斥，直接退回「两边同时发 DDL」的死锁现场。
#   字面量取 'KSPGSCHM' 的 8 字节 big-endian 编码（0x4B5350475343484D）。
SCHEMA_ADVISORY_LOCK_KEY = 0x4B5350475343484D

# DDL 前 `SET LOCAL lock_timeout`：拿不到锁最多等这么久就报错，
# **绝不无限等**（否则 ensure_index 静默挂住 = 上游初始化卡死）。
# 3~5s 足够覆盖「几百毫秒的 DDL」；再长只是让故障更难发现。
SCHEMA_LOCK_TIMEOUT_MS = 5000

# 有限次重试（带指数退避）。超限**明确返回 False + ERROR 日志**，不静默成功。
SCHEMA_RETRY_ATTEMPTS = 3
SCHEMA_RETRY_BACKOFF_S = 0.2

#: 进程级记忆 `{(目标库指纹, embed_dim): True}`。
#: 同进程第二个 PgStorage 实例再调 ensure_index() 直接命中 ⇒ **一条 SQL 都不发**。
#: 这是「provider + 提炼 cron 同机各建一个存储」这条最省事的路径。
_SCHEMA_READY: Dict[tuple, bool] = {}

# 核对用目录查询（只读，AccessShareLock，不挡写）
_LIST_TABLES_SQL = (
    "SELECT table_name FROM information_schema.tables "
    "WHERE table_schema = current_schema()"
)
_LIST_INDEXES_SQL = (
    "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()"
)
_LIST_FRAGMENT_COLUMNS_SQL = (
    "SELECT column_name FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND table_name = 'ks_fragment'"
)


# =============================================================================
# 第二道防线：有界死锁重试（**单点实现**，全部写路径挂同一个装饰器）
# =============================================================================

# 🔴 为什么写路径需要重试，而第一道防线（排序）还不够：
#   排序把「本模块自己发起的多行写」的死锁根除（见 `_insert_many` 的 docstring），
#   但 PG 的死锁还可能来自**别的事务**（别的进程、别的库、乃至人工在 psql 里手写
#   同样的 upsert）。所以守不住时必须有第二道防线，而不是「应该不会发生」。
#
#   为什么必须**重跑整个事务**、不能续跑半截：
#   psycopg 抛出 DeadlockDetected 时，事务**已经被服务端 abort**（整个回滚），
#   而 `_tx()` 的 `conn.transaction()` 退出时还会去 COMMIT/ROLLBACK 一个已死的事务。
#   半截续跑既没有状态可续，也只会再撞一次同样的锁环 —— 唯一正确的动作是
#   **从头把整个写操作重做一遍**（它对幂等 upsert 天然安全：回滚后库状态与开跑前一致）。
#
#   上限与退避取值：3 次（首次 + 2 次重跑）、退避 0.2 → 0.4s（带抖动）。
#   死锁是概率现象，3 次全撞上的概率已经极低；再往上加只会把「库真的有问题」
#   拖成「调用方一直转圈」。抖动是为了两个事务不在同一毫秒重新冲进同一个锁环。
#   🔴 绝不无限重试；超限**原样抛出**（不吞、不静默成功）—— 吞掉一次死锁等于
#   让调用方以为这批记忆写进去了。
DEADLOCK_RETRY_ATTEMPTS = 3
DEADLOCK_RETRY_BACKOFF_S = 0.2

#: SQLSTATE：40P01 = deadlock_detected，40001 = serialization_failure
#: （后者是同一族「事务被并发冲突打断」，同样只能整体重跑）
_CONFLICT_SQLSTATES = frozenset({"40P01", "40001"})

#: 🔴 单条语句**允许携带的绑定参数数上限**（`_insert_many` 的分块依据）。
#:
#: PG 扩展查询协议里参数个数是 Int16，协议上限 65535；psycopg3 在**发出之前**
#: 校验，超了就抛 `number of parameters must be between 0 and 65535` ——
#: 客户端就炸，一个字都没进库。
#:
#: 取 64000 而不是贴着 65535：留一点余量，免得某个驱动/封装层在参数之外再加占位。
#: 这个数只影响「一条语句带多少行」，不影响正确性 —— 分块后行序仍然全局有序，
#: 幂等语义也由 ON CONFLICT 保证（见 `_insert_many` 的 docstring）。
SAFE_PARAM_CAP = 64000


def _is_retryable_conflict(exc: BaseException) -> bool:
    """异常是否属于「重跑整个事务能救」的并发冲突。

    判据按可靠性排序：SQLSTATE（psycopg 的标准属性，不依赖 import）→ 类型名。
    刻意**不**在模块顶层 import psycopg：没装 PG 依赖的人不该被这个模块拖挂
    （见模块注释第 2 条设计选择），所以类型判据退化成类名字符串。
    """
    if getattr(exc, "sqlstate", None) in _CONFLICT_SQLSTATES:
        return True
    return type(exc).__name__ in ("DeadlockDetected", "SerializationFailure")


def with_deadlock_retry(fn: Callable) -> Callable:
    """给「整个写事务」挂上界重试（第二道防线，全模块单点）。

    🔴 **只能挂在以 `_tx()` 为边界的方法上**：重跑的是整个方法体，因此重跑的是
    整个事务。若挂在只包半截的方法上（比如一个只发一条 SQL 的 helper），
    「重跑整个事务」就名不副实了 —— 那才是我们要防的续跑半截。
    """

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        backoff = DEADLOCK_RETRY_BACKOFF_S
        for attempt in range(1, DEADLOCK_RETRY_ATTEMPTS + 1):
            try:
                return fn(self, *args, **kwargs)
            except Exception as e:              # noqa: BLE001 — 只对下面那两类重试
                if not _is_retryable_conflict(e):
                    raise
                if attempt >= DEADLOCK_RETRY_ATTEMPTS:
                    # 超限：明确失败（记录后再抛），绝不静默成功、绝不无限重试
                    logger.error(
                        "storage_pg: %s.%s 重跑整个事务 %d 次仍遇并发冲突，"
                        "明确失败（未写入）: %s: %s",
                        type(self).__name__, fn.__name__,
                        DEADLOCK_RETRY_ATTEMPTS, type(e).__name__, e,
                    )
                    raise
                sleep_s = backoff * (0.5 + random.random())   # 抖动，防同步重撞
                logger.warning(
                    "storage_pg: %s.%s 第 %d/%d 次遇 %s（事务已整体回滚），"
                    "%.2fs 后**重跑整个事务**: %s",
                    type(self).__name__, fn.__name__,
                    attempt, DEADLOCK_RETRY_ATTEMPTS, type(e).__name__, sleep_s, e,
                )
                time.sleep(sleep_s)
                backoff *= 2

    return wrapper


class _SchemaDimMismatch(ValueError):
    """线上 embedding 列维度与 embed_dim 不符 —— 配置错误，重试没有意义。

    继承 ValueError：保持既有「显式抛错」的对外语义，同时让 ensure_index 的
    重试循环**不**去重试它。
    """


class _ContractColumnMissing(RuntimeError):
    """契约 v2 的列在库里不存在，且本次调用**必须**写它。

    与 `_SchemaDimMismatch` 分开：那个是配置错（重试无用），这个是**库没迁移**
    （迁移完就好了），但同样不许静默 —— 写路径一律带迁移 SQL 抛出来，
    让上层/运维看见人话，而不是「字段被静默丢掉，写进去的适用条件人间蒸发」。
    """


def _fetch_col(cur: Any, sql: str) -> set:
    """单列目录查询 → 集合（迁移段专用，只读）。"""
    cur.execute(sql)
    return {row[0] for row in cur.fetchall() if row and row[0]}


def _as_text(v: Any) -> str:
    """bytes/None/任意 → str（迁移时 Redis hash 的值是 bytes）。"""
    if v is None:
        return ""
    return v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)


class _BytesFieldError(TypeError):
    """文本字段还是 bytes 就被当正文用 —— 早失败，且说清怎么改。

    🔴 为什么值得单独一个类型：这类错误的真实触发路径是「调用方用
    `decode_responses=False` 连 Redis，把 hash 值原样喂进来」。症状原本是
    `json.dumps` 抛 `Object of type bytes is not JSON serializable` —— 那条栈
    指向 embedder，离病因（没解码）十万八千里，排查成本极高。这里在**入口**
    就拦住，并直接告诉调用方字段名与解码办法。
    继承 TypeError：与它取代的那个 json 报错同类，调用方原有的
    `except TypeError` 仍能兜住。
    """


def _text_field(v: Any, field: str) -> str:
    """文本字段取值 —— 仍是 bytes 就抛**可操作**的错，而不是留到 json.dumps 炸。

    解码责任在**调用方**（迁移脚本的字段分类表，见
    `scripts/migrate_redis_to_pg.py::TEXT_FIELDS`）：本函数不做兜底解码，
    因为「静默按 UTF-8 replace 解码」会把真·二进制字段（向量 blob）毁成乱码，
    那比报错更糟。
    """
    if isinstance(v, (bytes, bytearray)):
        raise _BytesFieldError(
            f"storage_pg: 字段 {field!r} 是 {type(v).__name__}（未解码），不能当正文用。"
            f"请在进 upsert_fragment() 之前按 UTF-8 解码，例如 "
            f"_text_field/v.decode('utf-8')；只有向量 blob 字段（embed_bin）"
            f"应保持 bytes 原样传递。"
        )
    return _as_text(v)


def _blob_to_vector(blob: bytes, field: str = "embed_bin") -> List[float]:
    """Redis 的 float32 向量 blob（`struct.pack(f'{n}f', *vec)`）→ float 列表。

    🔴 为什么是「搬运」而不是重算：对照评测要求 Redis 侧与 PG 侧**同源向量**。
    重算会引入与后端无关的差异（模型版本漂移、批量归一化差异），让评测结论
    失真。所以 Redis 里已有的向量一律原样搬，只有确实没有向量时才调 embedder。

    小端 float32：与 `storage.RedisStorage._text_to_blob` 写入时的
    `struct.pack(f'{n}f', ...)` 在 x86/ARM 上同为小端，且与 RediSearch
    `TYPE FLOAT32` 的线格式一致。
    """
    if not isinstance(blob, (bytes, bytearray)):
        raise TypeError(
            f"storage_pg: {field!r} 应为 float32 二进制 blob，实际是 "
            f"{type(blob).__name__}。无法搬运 —— 请检查上游写库是否用了 struct.pack。"
        )
    n = len(blob) // 4
    if len(blob) % 4:
        raise _SchemaDimMismatch(
            f"storage_pg: {field!r} 长度 {len(blob)} 不是 4 的倍数，不是合法的 "
            f"float32 向量 blob。拒绝搬运（重算会掩盖数据损坏）。"
        )
    return list(struct.unpack(f"<{n}f", bytes(blob)))


# 🔴 **PG 侧已无 NotImplementedError 方法**（2026-10 ks_pg_syn 交付
#    discover_synonyms / generate_jieba_dict）。本模块不再保留兜底文案常量：
#    留着 = 「以后新增的方法忘了实现」时看起来像还能用，实际已无引用方。
#    真要新增未实现的方法，请直接写清「缺什么、为什么、怎么绕过」，不要复用旧文案。



class _PrecomputedWeights:
    """给共用的 `rerank_with_decay` 用的权重代理。

    薄候选的 `content` 是 md5 摘要，不是正文，所以热词/注意力命中数没法在
    Python 侧重算（那是 `storage_shared` 里的纯计算）—— 改成在候选 SQL 里
    一次算完，这里只按摘要查表回给共用公式。
    其余属性（衰减半衰期 / 情绪 / 反馈 / 热门权重配置）全部透传给真实实例，
    共用公式一行没改。查不到摘要时回落到真实查询（防御性，正常路径不会走到）。
    """

    __slots__ = ("_base", "_pre")

    def __init__(self, base: Any, pre: Dict[str, tuple]):
        self._base = base
        self._pre = pre

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)

    def match_hot_topics(self, text: str, limit: int = 10) -> float:
        hit = self._pre.get(text)
        return float(hit[0]) if hit else self._base.match_hot_topics(text, limit=limit)

    def match_attention(self, content: str, top_n: int = 10) -> float:
        hit = self._pre.get(content)
        return float(hit[1]) if hit else self._base.match_attention(content, top_n=top_n)


class PgStorage(StorageBase):
    """PostgreSQL 存储后端（批 2：读写 + 检索全量）。

    与 RedisStorage 共用 `keepsake.storage.StorageBase` 接口；
    碎片 key、字段名、检索结果形状都按 Redis 侧对齐（见模块注释）。
    检索后处理绑定的是 `storage_shared` 的同一批函数对象（不是副本）。
    """

    #: 本后端**支持** rev CAS（真实现：行级锁 + 同事务比对，见 `cas_update`）。
    supports_rev_cas = True

    #: 本后端**支持**幂等键（真实现：`ks_idem_event` 登记表，见 `idem_lookup`）。
    supports_idempotency = True

    #: 本后端**留删除墓碑**（2026-11 ks_tombstone）：删一条 ⇒ 同事务写一行
    #: `ks_tombstone`（key / 归属 / 删除时的 rev / 删除时刻）。
    supports_tombstone = True

    #: 检索面长度地板的**类级默认**（2026-10 ks_lenfloor）—— 缺省 5000。
    #: 实例值见 `self._max_content_len`（构造参数 `max_content_len` 覆盖它）。
    #: 判据单点在 `storage_shared.is_noise_length` / `storage_shared.content_len_clause`。
    MAX_CONTENT_LEN = DEFAULT_MAX_CONTENT_LEN
    #: 类级兜底：`__new__` 造裸实例（不跑 `__init__`）时也能取到地板值。
    _max_content_len = MAX_CONTENT_LEN

    # ---- 共用实现绑定（与 RedisStorage 绑的是**同一个函数对象**）----
    _rrf_fuse = rrf_fuse
    _apply_v2_filters = apply_v2_filters
    _rerank_with_decay = rerank_with_decay
    _load_fragments_by_keys = load_fragments_by_keys

    def _rerank_with_pre(self, fragments, score_key="_bm25_score", is_knn=False,
                         pre_weights=None):
        """共用的 rerank_with_decay + 薄候选入口。

        `pre_weights` 是候选 SQL 侧算好的 `{md5(content): (hot_w, attn_w)}`
        —— 正文没取回来，热词/注意力加权就只能在 SQL 里先算完（公式与共用的
        `hot_topic_weighted_hits` / `attention_boost_from_topics` 逐条对齐，
        包括「没命中就算命中集为空」「total<=0 时不加权」这些边角）。
        公式本身仍在 storage_shared 那一份里跑，PG 侧只换「命中数从哪来」。
        没有 `pre_weights`（完整候选）时行为与改造前逐字相同。

        🔴 收尾多一步 `_tiebreak`：共用的 `rerank_with_decay` 末尾只按
        `_combined_score` 降序排，Python 的 `list.sort` 稳定 ⇒ **同分行之间
        保留输入次序**，而输入次序来自候选 SQL 的 `ORDER BY … , key`/HNSW 返回序，
        跨次运行不保证一致 → 同分行的相对名次会飘。这里按 key 兜死（见 `_tiebreak`）。
        """
        if not fragments or not pre_weights:
            out = rerank_with_decay(self, fragments, score_key=score_key, is_knn=is_knn)
        else:
            out = rerank_with_decay(_PrecomputedWeights(self, pre_weights), fragments,
                                    score_key=score_key, is_knn=is_knn)
        return self._tiebreak(out)

    @staticmethod
    def _tiebreak(fragments: List[Dict[str, Any]],
                  score_key: str = "_combined_score") -> List[Dict[str, Any]]:
        """**并列 tiebreaker**：同分时按 `key` 字典序（升序）定序。

        🔴 为什么需要：共用实现里的排序都只用一个分字段，而 PG 的分是
        `float` 连乘（sim × decay × emotion × feedback × hot × attention），
        **同分极其常见**（尤其 BM25 归一化后大量候选挤在同一个值上）。
        `list.sort` 稳定 ⇒ 同分行沿用输入次序，而输入次序由候选 SQL 的
        `ORDER BY score DESC, key` 与 HNSW 的返回序决定 —— HNSW 是近似检索，
        同一查询两次运行返回的候选集/次序可以不同，于是同分行的名次逐次不同，
        「同一题连查多次结果不一致」的抖动就是这么来的。

        规则：**只改同分项之间的相对次序**，不改任何一行的分数、不改名次分档、
        不改条数（`final_limit` 仍按原样截断）。Redis 侧零改动 ——
        本函数只在 PgStorage 内调用。

        无 `_key` 的行按 `or ""` 兜底（同分时排在有 key 的行之前，检索结果恒带 `_key`；
        这行说明的是**代码的实际行为**，与共用实现 `tiebreak_by_key` 同款）。

        2026-10 ks_recall_v1：函数体改为直接复用 `storage_shared.tiebreak_by_key`
        （三个后端同一份实现），语义与改前逐字相同。
        """
        return tiebreak_by_key(fragments, score_key=score_key)

    def __init__(
        self,
        dsn: str = "",
        host: str = "127.0.0.1",
        port: int = 5432,
        dbname: str = "keepsake",
        user: str = "",
        password: str = "",
        sslmode: str = "",
        connect_timeout: int = 10,
        embedder: Optional[Any] = None,
        agent_id: str = "",
        is_primary: bool = False,
        embed_dim: int = 1536,
        candidate_count: int = DEFAULT_CANDIDATE_COUNT,
        final_limit: int = DEFAULT_FINAL_LIMIT,
        bm25_limit: int = DEFAULT_BM25_LIMIT,
        # 2026-10 ks_lenfloor：检索面长度地板（超长条目视为噪音、不进检索面）。
        # 缺省走**类级默认** `MAX_CONTENT_LEN`（5000）；配置来源见
        # `storage_shared.max_content_len_from_config`（retrieval.max_content_len）。
        max_content_len: Optional[int] = None,
        decay_half_days: int = DECAY_HALF_DAYS,
        attention_boost_max: float = 1.5,
        attention_base_increment: float = 2.0,
        attention_emotion_factor: float = 1.5,
        hot_topic_decay_half_days: int = HOT_TOPIC_DECAY_HALF_DAYS,
        hot_topic_boost: float = HOT_TOPIC_BOOST,
        emotion_intensity_factor: float = 0.4,
        feedback_positive_boost: float = FEEDBACK_POSITIVE_BOOST,
        feedback_negative_penalty: float = FEEDBACK_NEGATIVE_PENALTY,
        v2_min_score: float = 0.05,
        snapshot_ttl_s: float = DEFAULT_SNAPSHOT_TTL_S,
        # ---- 同义词发现阈值（键名/默认值与 RedisStorage / SqliteStorage 逐字同源）----
        synonym_min_word_freq: int = 10,
        synonym_jaccard_threshold: float = 0.5,
        synonym_min_co_occurrence: int = 3,
        synonym_scan_batch: int = 500,
    ):
        self._dsn = dsn
        self._host = host
        self._port = int(port)
        self._dbname = dbname
        self._user = user
        self._password = password
        self._sslmode = sslmode
        self._connect_timeout = int(connect_timeout)
        # ---- embedding 写开关（与 Redis 侧同一套判据，见 _has_embedder）----
        self._embed_enabled = True
        self._embedder = embedder
        if embedder is not None:
            # 用 _registered 判定（不要用 `dimension == 0` —— 0 是哨兵但语义上是
            # 「未登记」，靠 _registered 显式判断最稳）
            if not getattr(embedder, "_registered", True):
                logger.error(
                    "storage_pg: embedder %r is unregistered (dimension=0 sentinel). "
                    "EMBEDDING DISABLED — vector writes will be skipped. Add the "
                    "model to src/keepsake/embedder.py:_MODEL_DIMENSIONS.",
                    getattr(embedder, "_model", "<unknown>"),
                )
                self._embed_enabled = False
            else:
                embed_dim = embedder.dimension
        if not self._embedder and (embed_dim is None or embed_dim < 1):
            embed_dim = 1536
        self._embed_dim = int(embed_dim)
        # ---- 检索参数（与 RedisStorage 同名同义，默认值逐字对齐）----
        self._candidate_count = int(candidate_count)
        self._final_limit = int(final_limit)
        self._bm25_limit = int(bm25_limit)
        # 检索面长度地板（2026-10 ks_lenfloor）—— 谓词吃**实例值**，不写死 600。
        self._max_content_len = resolve_max_content_len(
            max_content_len, default=self.MAX_CONTENT_LEN)
        self._decay_half_days = int(decay_half_days)
        self._emotion_intensity_factor = float(emotion_intensity_factor)
        self._feedback_positive_boost = float(feedback_positive_boost)
        self._feedback_negative_penalty = float(feedback_negative_penalty)
        self._hot_topic_boost = float(hot_topic_boost)
        self._v2_min_score = float(v2_min_score)
        # 检索热路径快照 TTL（0 = 关掉，每次实查；负数同 0）
        self._snapshot_ttl_s = max(0.0, float(snapshot_ttl_s))
        # ---- 同义词发现阈值（不写死魔数；与 Redis/SQLite 侧同源读配置）----
        self._synonym_min_word_freq = int(synonym_min_word_freq)
        self._synonym_jaccard_threshold = float(synonym_jaccard_threshold)
        self._synonym_min_co_occurrence = int(synonym_min_co_occurrence)
        self._synonym_scan_batch = max(1, int(synonym_scan_batch))
        self._agent_id = agent_id
        self._is_primary = bool(is_primary)
        self._attention_boost_max = float(attention_boost_max)
        self._attention_base_increment = float(attention_base_increment)
        self._attention_emotion_factor = float(attention_emotion_factor)
        self._hot_topic_decay_half_days = int(hot_topic_decay_half_days)
        # ---- 连接池（2026-10 ks_pg_pool）：**进程级共享**，惰性建 ----
        # 同一个 conninfo 全进程只有一个池（见 `_SHARED_POOLS`）：
        # 网关每会话一个 provider ⇒ 每会话一个 PgStorage ⇒ 不共享就会
        # 每会话泄漏一批连接（实测把 PG 的 max_connections 打满）。
        self._conn_pool: Optional[Any] = None
        #: 建这个池时用的 conninfo（变了就重建，见 `_get_pool`）
        self._pool_conninfo: str = ""
        #: 实例私有的锁（检索线程池的惰性建用它）；**连接池**的共享登记用
        #: 模块级的 `_SHARED_POOLS_LOCK`（跨实例）。
        self._conn_lock = threading.Lock()
        #: 新建连接时的初始化回调（可注入）。测试用它把「精确 KNN 计划」钉到
        #: **每一条**池连接上（池化之后会话级设置不再只属于某一条连接）。
        self._pool_configure: Optional[Callable[[Any], None]] = None
        # ---- 并行检索的线程池（与连接池不是一回事）----
        self._pool: Optional[ThreadPoolExecutor] = None

    def _has_embedder(self) -> bool:
        """能否写/查向量（判据与 RedisStorage._has_embedder 一致）。"""
        return (
            self._embed_enabled
            and self._embedder is not None
            and hasattr(self._embedder, "get_embedding")
        )

    # ------------------------------------------------------------------
    # 连接管理（连接池）
    #
    # 🔴 2026-10-20 换官方件的根因（实锤）：**单条持久连接**在家网抖动半断后
    #    **不自愈** —— 闸门查询抛异常，被 fail-closed 吞成「main-brain 未批准」，
    #    现场时间窗翻转、与客户端无关（用户据此误判两小时）。
    #    现在用 psycopg3 自带的 `psycopg_pool`：
    #      * `check=ConnectionPool.check_connection` —— 借出前健康探测，
    #        坏连接当场丢弃重建（**不自造自愈**）；
    #      * `max_idle` / `max_lifetime` —— 空闲回收与过期换新；
    #      * 每条操作**借一条、用完还回** ⇒ 并发线程天然各持一条连接
    #        （旧代码要另写一套「每线程一条连接」，现在池子替我们做了）。
    # ------------------------------------------------------------------

    def _conninfo(self) -> str:
        if self._dsn:
            return self._dsn
        parts = [
            f"host={self._host}",
            f"port={self._port}",
            f"dbname={self._dbname}",
        ]
        if self._user:
            parts.append(f"user={self._user}")
        if self._password:
            parts.append(f"password={self._password}")
        if self._sslmode:
            parts.append(f"sslmode={self._sslmode}")
        return " ".join(parts)

    def _build_pool(self) -> Any:
        """建连接池（`psycopg_pool` 官方件）。

        🔴 `psycopg_pool` 是 **optional 依赖**（`psycopg[binary,pool]`），
        延迟到真要用 PG 时才 import —— 没装 PG 依赖的人不该被这个模块拖挂。

        🔴 **建池前先探一次**（保住「坏 DSN 立刻报错」的老口径）：池子会**在后台
        重试**连库，客户端要等到 checkout 超时才拿到 `PoolTimeout` —— 那会让
        「DSN 写错了」变成「每次调用白等 30 秒」。先探一次：连不上就直接抛
        psycopg 的**连接类**异常（与改池之前 `psycopg.connect` 的口径逐字一致）。

        🔴 **登记进共享注册表的是 `_get_pool`，不是这里** —— 谁「决定用哪个池」
        的人负责登记；这里只管「造一个池出来」。`_rebuild_pool` 也因此能在
        注册表锁内做「取旧换新」。
        """
        import psycopg  # noqa: PLC0415 — optional 依赖
        from psycopg_pool import ConnectionPool  # noqa: PLC0415 — optional 依赖

        try:
            probe = psycopg.connect(self._conninfo(), connect_timeout=self._connect_timeout)
        except Exception as e:
            # 只出 host，不出 conninfo（可能含口令）
            logger.error("storage_pg: connect to %s:%s failed: %s", self._host, self._port, e)
            raise
        probe.close()

        pool = ConnectionPool(
            self._conninfo(),
            min_size=POOL_MIN_SIZE,
            max_size=POOL_MAX_SIZE,
            max_idle=POOL_MAX_IDLE_S,
            max_lifetime=POOL_MAX_LIFETIME_S,
            check=ConnectionPool.check_connection,
            kwargs={"connect_timeout": self._connect_timeout},
            configure=self._pool_configure,
            open=False,
        )
        pool.open()
        logger.info("storage_pg: 连接池已建（min=%d max=%d）→ %s:%s/%s",
                    POOL_MIN_SIZE, POOL_MAX_SIZE, self._host, self._port, self._dbname)
        return pool

    def _pool_source(self) -> Any:
        """建池实现的身份 —— `_build_pool` 的**底层函数**（不是 bound method：
        每次访问 bound method 都是新对象，比不了）。

        注册表条目记着它：实现换了 ⇒ 池的口径（连接参数/构造方式）可能变了
        ⇒ 旧池不该再被别的实现复用。生产路径上这个函数恒定 ⇒ 判据退化成
        「同 DSN 即同池」。
        """
        fn = getattr(self._build_pool, "__func__", None)
        return fn if fn is not None else self._build_pool

    def _get_pool(self) -> Any:
        """取（必要时建）**进程级共享**连接池。

        🔴 **同一 conninfo 全进程只有一个池**（见 `_SHARED_POOLS` 的说明）：
        网关每会话一个 provider ⇒ 每会话一个 PgStorage ⇒ 不共享就是每会话一个池，
        会话不销毁就泄漏（实测把 180 的 max_connections 打满）。

        🔴 **conninfo 变了就重建**（评测器给 DSN 追加
        `default_transaction_read_only=on` 那一套就靠这个生效）——
        池子是按旧 conninfo 建的，不重建就等于「改了配置没生效」。
        """
        key = self._conninfo()
        local = self._conn_pool
        # 本实例手上已有的池：conninfo 没变且池还活着 ⇒ 直接用（省一次注册表查找）
        if local is not None and self._pool_conninfo == key and not _pool_closed(local):
            return local
        old_local, old_conninfo = local, self._pool_conninfo
        src = self._pool_source()
        stale: Any = None
        with _SHARED_POOLS_LOCK:
            pool = _SHARED_POOLS.get(key)
            if pool is not None and _SHARED_POOL_SRC.get(key) is not src:
                # 建池实现换了 ⇒ 旧池口径不同 ⇒ 换掉（旧的照旧关闭，锁外做）
                stale, pool = pool, None
                _SHARED_POOLS.pop(key, None)
                _SHARED_POOL_SRC.pop(key, None)
        extra: Any = None
        if pool is None:
            # 🔴 **建池不占注册表锁**：建池要先探一次库（可能几秒），占着锁会把
            #   别的 DSN 的取池一起拖住（网关里就是「一个慢 DSN 拖垮全部」）。
            built = self._build_pool()
            with _SHARED_POOLS_LOCK:
                current = _SHARED_POOLS.get(key)
                if current is None or _SHARED_POOL_SRC.get(key) is not src:
                    _SHARED_POOLS[key] = built
                    _SHARED_POOL_SRC[key] = src
                    pool = built
                else:
                    # 并发首次取池：期间别人已经建好并登记了 ⇒ **以注册表为准**，
                    # 自己多建的那份当场关掉（先登记的赢 ⇒ 所有人收敛到同一个池）。
                    pool, extra = current, built
        self._conn_pool = pool
        self._pool_conninfo = key
        if stale is not None:
            _close_pool(stale)
        if extra is not None:
            _close_pool(extra)
        # 本实例换 DSN 时留下的旧池：**共享池不动**（别的实例还在用），
        # 只有「没登记在注册表里的私有池」才关掉。
        if old_local is not None and old_local is not pool:
            with _SHARED_POOLS_LOCK:
                shared = _SHARED_POOLS.get(old_conninfo)
            if shared is not old_local:
                _close_pool(old_local)
        return pool

    def _rebuild_pool(self) -> Any:
        """**池重建语义**：关掉旧池，另起一个。

        什么时候用：借连接时抛**连接类**异常（OperationalError / PoolClosed…）
        ⇒ 池里的连接整体坏了，重建比在坏池里空等更快。
        `PoolTimeout`（池被借空）**不重建** —— 那是并发太高，重建只会多开连接。

        🔴 共享语义：**注册表同 key 换成新池，旧池照旧关闭**
        （取旧换新在注册表锁内完成 ⇒ 并发重建不会各建各的）。
        别的实例**已经**换过池（注册表里的池已经不是本实例手上这个坏的）⇒
        **直接用那个现成的**，不再建第二个 —— 否则实例之间会互相把对方的池换掉，
        来回重建 ⇒ 连接数翻倍（比不共享还糟）。
        """
        key = self._conninfo()
        src = self._pool_source()
        with _SHARED_POOLS_LOCK:
            registered = _SHARED_POOLS.get(key)
            broken = self._conn_pool
        extra: Any = None
        if registered is not None and registered is not broken:
            new = registered                          # 别的实例已经换过了 ⇒ 用现成的
        else:
            built = self._build_pool()               # 🔴 锁外建池（探库慢，别占锁）
            with _SHARED_POOLS_LOCK:
                current = _SHARED_POOLS.get(key)
                if current is not None and current is not broken:
                    new, extra = current, built      # 期间别人换好了 ⇒ 用现成的
                else:
                    new = built
                    _SHARED_POOLS[key] = new
                    _SHARED_POOL_SRC[key] = src
        self._conn_pool = new
        self._pool_conninfo = key
        if extra is not None:
            _close_pool(extra)
        if broken is not None and broken is not new:
            _close_pool(broken)
        return new

    def _checkout(self) -> Tuple[Any, Any]:
        """借一条连接 ⇒ `(pool, conn)`。

        🔴 **借不到（连接类异常）⇒ 重建池再借一次**（池重建语义）。
        """
        for attempt in (1, 2):
            pool = self._get_pool()
            try:
                return pool, pool.getconn(timeout=POOL_CHECKOUT_TIMEOUT_S)
            except Exception as e:
                if attempt == 1 and is_broken_connection_error(e):
                    logger.warning(
                        "storage_pg: 连接池 checkout 失败（%s: %s）—— 重建池后重试",
                        type(e).__name__, e)
                    self._rebuild_pool()
                    continue
                raise
        raise RuntimeError("storage_pg: 连接池 checkout 不可达（不该到这）")

    def _release(self, pool: Any, conn: Any) -> None:
        """把连接还回**它来的那个池**（池自己判断留不留：坏连接会被丢弃重建）。"""
        try:
            pool.putconn(conn)
        except Exception as e:      # noqa: BLE001 —— 池已关等情况：直接关掉这条
            logger.warning("storage_pg: 归还连接失败: %s: %s", type(e).__name__, e)
            try:
                conn.close()
            except Exception:
                pass

    @contextmanager
    def _borrow(self) -> Iterator[Any]:
        """借一条连接（用完还回池子）。

        🔴 **worker 线程不再另开连接** —— 池子天然保证：同一条连接不会同时被
        两个线程拿着（旧代码要另写一套「每线程一条连接」，现在池子替我们做了）。
        """
        pool, conn = self._checkout()
        try:
            yield conn
        finally:
            self._release(pool, conn)

    def _search_pool(self) -> ThreadPoolExecutor:
        """后台活（BM25/KNN 并行两路 + 检索命中打点）共用的线程池，惰性建、复用。

        🔴 **打点为什么不自己起线程**（2026-10 ks_hit_tracking）：起线程会让每次
        检索多占一条池连接（借了要还、还了要等池回收）—— 聊几轮就攒出一堆
        借还往返。自建线程池的 worker 数固定，连接数上界恒定，
        且 `close()` 里已经 shutdown 了这条路径。
        """
        pool = self._pool
        if pool is None:
            with self._conn_lock:
                if self._pool is None:
                    self._pool = ThreadPoolExecutor(
                        max_workers=2, thread_name_prefix="ks-pg-search")
                pool = self._pool
        return pool

    @contextmanager
    def _ro(self) -> Iterator[Any]:
        """只读游标（从连接池借一条连接）。读完显式 commit 关掉 psycopg 的隐式事务。

        为什么要关：psycopg 默认非 autocommit，任何 SELECT 都会开一个隐式事务并
        一直挂着（既留脏状态，也让后续 `_tx()` 只拿到 SAVEPOINT 而不提交）。

        🔴 借还走**池子**：worker 线程与主线程各借各的（池天然保证同一条连接
        不会被两个线程同时拿着），旧代码那套「每线程一条连接」不再需要。
        """
        with self._borrow() as conn:
            with conn.cursor() as cur:
                yield cur
            conn.commit()

    @contextmanager
    def _tx(self) -> Iterator[Any]:
        """事务 + 游标（连接从池里借）。异常时原样上抛（不吞、不降级）。

        🔴 退出时**必须显式 commit**（2026-10 ks_pg_b2 实测修掉的静默丢写）：
        `_ro()` 会在连接上开一个隐式事务。此后 psycopg 的 `conn.transaction()`
        只会建 SAVEPOINT，退出时释放保存点、外层隐式事务**仍未提交**，
        而连接还回池子时会被回滚 ⇒ 「先查后写」时写入全部丢失。
        本函数是本模块唯一的写入口，所以在这里兜死。

        🔴 **后台线程里的写也走这里，但换成本线程借的那条连接**
        （2026-10 ks_hit_tracking 撞出来的真故障）：psycopg 的 Connection 非线程
        安全，主连接正被调用线程的事务占着时，打点线程再拿它开事务 ⇒
        `ProgrammingError: Explicit commit() forbidden within a Transaction
        context`，**并把调用线程那条连接搞成 [BAD]**（主线程下一次读直接炸）。
        池化之后这条纪律由池子兜住：每个线程借到的都是**自己那条**连接。
        """
        with self._borrow() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    yield cur
            conn.commit()

    def health_check(self) -> bool:
        """后端中立存活探针：SELECT 1。"""
        try:
            with self._ro() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
            return True
        except Exception as e:
            logger.warning("storage_pg: health_check failed: %s", e)
            return False

    def ensure_index(self) -> bool:
        """幂等建表 + 建检索列/索引。**成功 True / 失败 False**（接口约定）。

        ## 🔴 为什么**不能**每次都发 DDL（线上死锁的根因，PG 服务端日志实锤）

        旧写法是「把整段 DDL 无脑重发一遍，靠 `IF NOT EXISTS` 兜底」。错在：

        * `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` —— **列已存在也要拿
          ACCESS EXCLUSIVE**（要先查目录、要落元数据），于是它与并发 DML 互等：
          ```
          Process A waits for RowExclusiveLock on ks_entity_timeline; blocked by B
          Process B waits for AccessExclusiveLock on ks_fragment;   blocked by A
          A: INSERT INTO ks_entity_timeline (...) ON CONFLICT ... DO UPDATE
          B: ALTER TABLE ks_fragment ADD COLUMN IF NOT EXISTS content_tsv tsvector
          ```
          ⇒ 死锁。更糟的是 ACCESS EXCLUSIVE **挡住整张 ks_fragment 的读写**。
        * `CREATE INDEX IF NOT EXISTS` 索引已在时也要 SHARE 锁，同样挡写。
        * provider / 提炼 cron / 迁移脚本各自构造存储 → 各自调 ensure_index()
          ⇒ 这不是测试问题，是线上天天踩的雷。

        所以本实现做了三层：

        1. **先查后补**：`information_schema` / `pg_indexes` 核对，
           **缺什么才发什么**；齐备时**一条 DDL 都不发**（只发只读目录查询）。
        2. **进程内一次性**：`_SCHEMA_READY[(目标库, dim)]` 命中就直接返回，
           **一条 SQL 都不发**。
        3. **并发串行化 + 超时 + 有限重试**（真要发 DDL 时才走这条）：
           * **谁拿锁**：`pg_advisory_lock(SCHEMA_ADVISORY_LOCK_KEY)`，固定 key，
             全库迁移段共用一把，会话级锁。
           * **加锁顺序**：**先** `SET LOCAL lock_timeout`（5s），
             **再**取 advisory lock，**后**核对目录 → 发 DDL → 释放。
             lock_timeout 先设 ⇒ 连 advisory lock 本身等太久也会超时，
             不会无声挂死。
           * **超时**：`SET LOCAL lock_timeout = 5000`（事务结束自动还原，
             不污染同连接后面的普通读写）。
           * **重试上限**：`SCHEMA_RETRY_ATTEMPTS = 3`，退避 0.2/0.4s。
             超限 → `logger.error` + **返回 False**（明确失败，不静默成功）。

        ## 为什么 CREATE INDEX 不用 CONCURRENTLY

        `CONCURRENTLY` **不能在事务块里执行**，而本迁移段刻意跑在显式事务里
        （失败整体回滚，不会留下「建了一半」的表/列）。要迁就它就得把迁移段拆成
        事务外的多条语句 + 自己实现失败补偿，反而更容易半成品。加上它要扫两遍表、
        失败会残留 INVALID 索引，而这里的建索引只在**首次引导**（之后被第 1 层
        「只补缺的」彻底挡掉）才发生 —— 挡写窗口可接受。故保留普通 CREATE INDEX，
        但**用 lock_timeout 兜住**，让它最多阻塞 5s 而不是无限挡写。

        ## 维度漂移保护

        线上 `embedding` 列的维度必须等于 `self._embed_dim`，不等就**显式抛错**
        （`_SchemaDimMismatch`）而不是继续 —— 否则会像 2026-09 ks_embed_dim 记录的
        那样，把错维度向量灌进库里、KNN 静默搜不到（Redis 侧那次是 WARN+禁写）。
        """
        memo_key = (self._target_key(), self._embed_dim)
        if _SCHEMA_READY.get(memo_key):
            # 进程内第二次：一律不发 SQL（这是「同机多个入口」最常见的那条路）
            logger.debug(
                "storage_pg: schema already ensured in this process (dim=%d), skipping",
                self._embed_dim,
            )
            return True

        backoff = SCHEMA_RETRY_BACKOFF_S
        for attempt in range(1, SCHEMA_RETRY_ATTEMPTS + 1):
            try:
                self._migrate_schema()
            except _SchemaDimMismatch:
                raise                      # 配置错误，重试无意义
            except Exception as e:
                logger.warning(
                    "storage_pg: ensure_index 第 %d/%d 次失败（%s: %s），%.2fs 后重试",
                    attempt, SCHEMA_RETRY_ATTEMPTS, type(e).__name__, e, backoff,
                )
                if attempt >= SCHEMA_RETRY_ATTEMPTS:
                    logger.error(
                        "storage_pg: ensure_index 重试 %d 次仍失败，明确返回 False"
                        "（不静默成功）：%s: %s",
                        SCHEMA_RETRY_ATTEMPTS, type(e).__name__, e,
                    )
                    return False
                time.sleep(backoff)
                backoff *= 2
                continue
            _SCHEMA_READY[memo_key] = True
            # 🔴 2026-10 ks_en_stem：pg_trgm 兜底档的扩展 + 索引 —— **best-effort**，
            #    失败只降级「没有 trgm 索引」（兜底档退化成顺序扫），**绝不影响启动**
            #    （主迁移段失败 ⇒ ensure_index 返回 False ⇒ provider 起不来）。
            self._ensure_trgm_support()
            logger.info(
                "storage_pg: schema ready on %s:%s/%s (tsv+GIN, embedding vector(%d) + HNSW cosine)",
                self._host, self._port, self._dbname, self._embed_dim,
            )
            return True
        return False      # 理论不可达（循环内已 return），留作兜底

    def _target_key(self) -> str:
        """进程级记忆的库指纹。

        DSN 可能含口令 ⇒ 只留 sha256 前 16 位，**不进任何日志/异常消息**。
        """
        if self._dsn:
            return "dsn:" + hashlib.sha256(self._dsn.encode("utf-8")).hexdigest()[:16]
        return f"{self._host}:{self._port}/{self._dbname}"

    def _ensure_trgm_support(self) -> bool:
        """**best-effort**：pg_trgm 扩展 + `content` 列的 GIN trigram 索引。

        🔴 **为什么单独拎出来、不进主迁移段**：主迁移段失败 ⇒ `ensure_index`
        重试 3 次后返回 False ⇒ **provider 起不来**（线上事故级）。而
        `CREATE EXTENSION pg_trgm` 需要建扩展的权限（PG 13+ 是 trusted 扩展，
        仍要库级 CREATE 权限）—— 没权限就让它在这里失败，**只降级速度**
        （兜底档退化成顺序扫），不降级功能、不挡启动。

        🔴 **幂等且「齐备时一条 DDL 都不发」**（主迁移段的同一纪律，见
        `tests/test_storage_lock.py::test_ensure_index_issues_no_ddl_when_schema_present`）：
        先查扩展与索引，**缺什么才发什么** ⇒ 老库自动补建，稳态零 DDL。

        🔴 **挡写窗口用 lock_timeout 兜住**（同主迁移段的口径）：建索引最多
        等 5s，超时即失败 ⇒ 绝不无限期挡住并发 DML。
        """
        try:
            with self._tx() as cur:
                cur.execute(f"SET LOCAL lock_timeout = {int(SCHEMA_LOCK_TIMEOUT_MS)}")
                cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'")
                has_ext = cur.fetchone() is not None
                cur.execute("SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() "
                            "AND indexname = %s", (TRGM_INDEX_NAME,))
                has_idx = cur.fetchone() is not None
                if not has_ext:
                    cur.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
                if not has_idx:
                    cur.execute(TRGM_INDEX_SQL)
            logger.info("storage_pg: pg_trgm 兜底档就绪（%s）", TRGM_INDEX_NAME)
            return True
        except Exception as e:      # noqa: BLE001 — 兜底档不可用不影响主路
            logger.warning(
                "storage_pg: pg_trgm 兜底档不可用（%s: %s）—— 子串兜底退化为顺序扫，"
                "主检索不受影响", type(e).__name__, e,
            )
            return False

    def _migrate_schema(self) -> None:
        """跑一遍迁移段（advisory lock 包裹）。失败向上抛，由 ensure_index 重试。

        这里**不做**重试/降级 —— 保证「一次尝试 = 一个明确的成败」，
        重试策略集中在 `ensure_index` 一处，便于后来者读懂上限。
        """
        with self._tx() as cur:
            # 顺序要紧：lock_timeout 必须**先于**任何可能等锁的语句设置，
            # 否则 advisory lock 可能无声挂住。SET LOCAL 随事务结束自动还原，
            # 不会污染这条连接后续的普通读写。
            # （SET 是 utility 语句、不接受占位参数 ⇒ 值直接内联；它是模块内 int 常量。）
            cur.execute(f"SET LOCAL lock_timeout = {int(SCHEMA_LOCK_TIMEOUT_MS)}")
            # 会话级锁：与本事务无关，别的进程/线程的迁移段在此排队。
            cur.execute("SELECT pg_advisory_lock(%s)", (SCHEMA_ADVISORY_LOCK_KEY,))
            try:
                for stmt in self._plan_schema_ddl(cur):
                    cur.execute(stmt)
                self._check_embedding_dim(cur)
            finally:
                # 失败时事务已 abort，这句解锁大概率也失败 —— 连接随即被
                # `_tx` 丢弃，断连会自动释放会话级锁，不会泄锁。
                try:
                    cur.execute("SELECT pg_advisory_unlock(%s)",
                                (SCHEMA_ADVISORY_LOCK_KEY,))
                except Exception as e:      # noqa: BLE001 — 解锁失败不得掩盖原异常
                    logger.warning("storage_pg: pg_advisory_unlock failed: %s: %s",
                                   type(e).__name__, e)

    def _plan_schema_ddl(self, cur: Any) -> List[str]:
        """**先查后补**：返回确实缺的 DDL 语句，齐备时返回空列表。

        查询与 DDL 在同一个事务 + 同一把 advisory lock 下 ⇒ check-then-act
        不会与另一个迁移段交错。缺什么补什么 ⇒ 列/索引已存在时**不发任何 DDL**。
        """
        have_tables = _fetch_col(cur, _LIST_TABLES_SQL)
        have_indexes = _fetch_col(cur, _LIST_INDEXES_SQL)
        have_columns = _fetch_col(cur, _LIST_FRAGMENT_COLUMNS_SQL)

        plan: List[str] = []
        for name, sql in _DDL_TABLES:
            if name not in have_tables:
                plan.append(sql)
        for name, sql in _DDL_INDEXES:
            if name not in have_indexes:
                plan.append(sql)
        for name, sql in _search_column_ddl(self._embed_dim):
            if name not in have_columns:
                plan.append(sql)
        for name, sql in _maintenance_column_ddl():
            if name not in have_columns:
                plan.append(sql)
        for name, sql in _contract_v2_column_ddl():
            if name not in have_columns:
                plan.append(sql)
        for name, sql in _rev_column_ddl():
            if name not in have_columns:
                plan.append(sql)
        for name, sql in _search_index_ddl():
            if name not in have_indexes:
                plan.append(sql)
        if plan:
            logger.info("storage_pg: schema incomplete, applying %d DDL statement(s): %s",
                        len(plan), [s.split("\n")[0][:60] for s in plan])
        return plan

    def _check_embedding_dim(self, cur: Any) -> None:
        """维度漂移保护：线上 embedding 列维度必须等于 embed_dim，不等就抛错。"""
        cur.execute(
            """
            SELECT format_type(a.atttypid, a.atttypmod)
            FROM pg_attribute a
            WHERE a.attrelid = 'ks_fragment'::regclass
              AND a.attname = 'embedding' AND NOT a.attisdropped
            """
        )
        row = cur.fetchone()
        if row and row[0] and row[0] != f"vector({self._embed_dim})":
            raise _SchemaDimMismatch(
                f"storage_pg: ks_fragment.embedding is {row[0]} but embed_dim="
                f"{self._embed_dim}. Refusing to mix vector dimensions — drop "
                f"the column and re-run ensure_index after fixing the embedder."
            )

    def close(self) -> None:
        """关**本实例私有的**东西（检索线程池 + 私有连接池），可重复调用。

        🔴 **共享池不随实例 close 而关闭**（2026-10 pg_pool_singleton）：
        同一个池被同进程的其它 PgStorage 实例共用着，关掉它 = 把别人的连接
        也断了（网关每会话一个实例 ⇒ 关一次就误伤一次）。
        连接的回收交给**池自身**（`max_idle=60s` / `max_lifetime=3600s`），
        注册表里那个条目**永不移除**（移了下一个实例又会建一个新池 ⇒ 又是一批
        连接 —— 正是本单要根治的那个泄漏）。
        """
        pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=True)
        with self._conn_lock:
            conn_pool, self._conn_pool = self._conn_pool, None
            conninfo = self._pool_conninfo
        if conn_pool is None:
            return
        with _SHARED_POOLS_LOCK:
            shared = _SHARED_POOLS.get(conninfo)
        if shared is conn_pool:
            return          # 共享池：别的实例还在用 ⇒ 不关（只放掉本实例的引用）
        _close_pool(conn_pool)

    # ------------------------------------------------------------------
    # 语料维护类仍未实现（显式抛错，绝不静默返回零统计）
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # 检索：BM25（tsvector）/ KNN（pgvector HNSW）/ 混合（RRF，共用重排）
    # ------------------------------------------------------------------

    @staticmethod
    def _clean_tag(tag: str) -> str:
        r"""tag 值清理：去结构字符（| , { } " ' 与空白）—— 与 Redis `_tag_safe` 同意图。

        PG 侧用 `storage_shared.tag_match_sql` 做 TAG 语义匹配（逗号边界 +
        完整标签相等），所以 tag 值里不能出现分隔符 `,`；`|` 也一并剔掉，
        与 SQLite 侧、Redis 侧 `_tag_safe` 同一套字符集。
        """
        for ch in ("\\", "{", "}", "|", ",", '"', "'", " "):
            tag = tag.replace(ch, "")
        return tag.strip()

    # ---- 进程级 TTL 快照（检索热路径，与 Redis 侧热词榜快照同源）----

    def _snap_get(self, group: str, key: tuple) -> Any:
        """取快照；未命中 / 过期 / TTL<=0 一律返回 None（后者 = 彻底关掉快照）。"""
        if self._snapshot_ttl_s <= 0:
            return None
        entry = _SNAPSHOTS.get(self._target_key(), {}).get((group, key))
        if entry is None:
            return None
        ts, value = entry
        return value if (time.monotonic() - ts) <= self._snapshot_ttl_s else None

    def _snap_put(self, group: str, key: tuple, value: Any) -> None:
        if self._snapshot_ttl_s <= 0:
            return
        _SNAPSHOTS.setdefault(self._target_key(), {})[(group, key)] = (time.monotonic(), value)

    def _snap_drop(self, *groups: str) -> None:
        """让快照立即失效 —— **写路径必须调**，否则新写入要等一个 TTL 才可见。"""
        snap = _SNAPSHOTS.get(self._target_key())
        if not snap:
            return
        for g in groups:
            for k in [k for k in snap if k[0] == g]:
                snap.pop(k, None)

    #: 写 ks_fragment / 加权信号表的**唯一出口**清单 —— 每个写入口都调一次
    #: `_snap_drop(*_SNAPSHOT_GROUPS)`，漏一个入口 = 新写入最长陈旧一个 TTL。
    _SNAPSHOT_GROUPS = ("n_avgdl", "dfs", "hot", "attn", "syn")

    def _load_synonym_map(self) -> Dict[str, set]:
        """同义词表（对齐 Redis 的 keepsake:synonyms hash）。

        批 2 的 BM25 查询式构造复用 Redis 侧的 `_expand_terms`，词表必须同源，
        否则「同义词扩展」这条召回面两边不一致，对照评测直接失真。

        🔴 走快照：这张表几乎不变，但每次检索都要查 = 每次检索多一次往返。
        """
        out: Dict[str, set] = {}
        cached = self._snap_get("syn", ())
        if cached is not None:
            return cached
        try:
            with self._ro() as cur:
                cur.execute("SELECT term, synonyms FROM ks_synonym")
                rows = cur.fetchall()
        except Exception as e:
            logger.warning("storage_pg: load synonyms error: %s", e)
            return out
        for term, syns in rows:
            key = (term or "").lower().strip()
            if not key:
                continue
            bucket = out.setdefault(key, set())
            for s in (syns or []):
                sl = str(s).lower().strip()
                if sl and sl != key:
                    bucket.add(sl)
                    out.setdefault(sl, set()).add(key)
        # 🔴 2026-10 ks_en_stem：读出来的同义词表统一按**词干**归一（老库里是
        # 原形、新写进去的是词干 —— 归一后只有一条轨道，查询侧扩展出来的词
        # 才与索引里的词干对得上；词干化幂等，词干再归一仍是同一个词干）。
        out = stem_synonym_map(out)
        self._snap_put("syn", (), out)
        return out

    # ------------------------------------------------------------------
    # 契约 v2 四列的缺列降级（纪律抄 `api/routers/kb.py` 的 content_type 先例）
    # ------------------------------------------------------------------
    #
    # 🔴 为什么 PG 侧要有这层：`ensure_index` 会自动补列，但它有两个真实窗口 ——
    #    ① 本进程还没跑过 ensure_index（provider 构造路径不调它）；
    #    ② ensure_index 连着三次重试都失败（返回 False，不抛错）。
    #    这两种窗口下 SELECT 一个不存在的列 = `UndefinedColumn` 直接把**整条读路径**
    #    打成 500 —— 而实际缺的只是「四个可选字段」中的一个。
    #    纪律：**读路径缺列就少 SELECT 那一列（出参不带这个键，不假装每条都有），
    #    写路径必须写它时抛 `_ContractColumnMissing` 带迁移 SQL 给人看。**
    #    这与 kb 的 documents.content_type/tags/status 一字同款，只是探列的落点不同：
    #    kb 在 router 层（那张表没人自动迁移），ks_fragment 在存储层（这里能自动迁移）。

    def _contract_v2_missing(self) -> frozenset:
        """库里**缺**的契约 v2 列（首次调用探测一次，之后进程内记忆）。

        与 PG 的其它「先查后补」一样带进程内记忆：健康路径上就是空集，
        一次 information_schema 查询的事。ensure_index 补完列后**不**失效记忆
        —— 宁可让本进程继续按「缺列」降级到下次重启，也不每条读都去问一次目录
        （那等于把 information_schema 查成热路径）。
        """
        missing = getattr(self, "_contract_v2_missing_cache", None)
        if missing is None:
            try:
                with self._ro() as cur:
                    have = _fetch_col(cur, _LIST_FRAGMENT_COLUMNS_SQL)
            except Exception as e:      # noqa: BLE001
                # 探不到目录 = 探测本身失败，不当成「列都在」（那会让读路径整条炸）；
                # 也不当成「列都不在」（那会让检索面凭空少一批存量记忆）——
                # 判成「四列都缺」是唯一保守的选择：读路径只是少四个可选字段。
                logger.warning("storage_pg: 探测 ks_fragment 列失败，按「契约 v2 四列全缺」"
                               "降级（读路径少 SELECT 四列）: %s: %s", type(e).__name__, e)
                have = set()
            missing = frozenset(c for c in CONTRACT_V2_COLUMNS if c not in have)
            self._contract_v2_missing_cache = missing
            # rev 列（乐观并发版本号）单独记一份：它**不是**契约 v2 的列，
            # 缺了不能拿契约 v2 的迁移 SQL 去报（那条 SQL 里没有 rev）。
            self._rev_missing_cache = REV_COLUMN not in have
            if missing:
                logger.warning(
                    "storage_pg: ks_fragment 缺契约 v2 列 %s —— 读路径已降级（出参不带这"
                    "几个键），写路径会带迁移 SQL 报 500。补列脚本：docs/sql/"
                    "20261018_contract_v2.sql（也可以直接跑 ensure_index，它会自动补）",
                    sorted(missing),
                )
        return missing

    def _rev_missing(self) -> bool:
        """库里缺 rev 列？（与 `_contract_v2_missing` **同一次探测**、同一份进程内记忆）

        缺 rev ⇒ 读路径不能 SELECT 它（出参不带这根键，调用方按 '1' 兜），
        写路径（CAS）则必须报错（`_require_rev`）—— 无版本的并发控制等于没有。
        """
        self._contract_v2_missing()      # 触发探测（缓存命中即返回）
        return bool(getattr(self, "_rev_missing_cache", True))

    def _require_rev(self) -> None:
        """CAS 写路径的缺列闸：rev 列不在 ⇒ 抛人话错（含迁移 SQL），不静默覆盖。"""
        if not self._rev_missing():
            return
        raise _ContractColumnMissing(
            f"storage_pg: ks_fragment 缺列 {REV_COLUMN}，无法做乐观并发（CAS）改写。"
            f"请执行迁移（或重启让 ensure_index 自动补列）：{REV_MIGRATION_HINT}"
        )

    def _read_columns(self, columns: Tuple[str, ...]) -> Tuple[str, ...]:
        """读路径的列清单：**剔掉库里真缺的**契约 v2 列 + rev 列。

        只剔契约 v2 四列与 rev —— 其它列缺了就是 schema 坏了，那是 ensure_index
        的活，不该在这里被静默吞掉（否则「忘了补 level」会变成合并功能静默失效）。

        rev 缺列时出参**不带这个键**，调用方按 `storage_shared.rev_of` 兜成 '1'
        （=「和迁移前一样」），而不是让整条读路径报 500。
        """
        missing = set(self._contract_v2_missing())
        if self._rev_missing():
            missing.add(REV_COLUMN)
        if not missing:
            return columns
        return tuple(c for c in columns if c not in missing)

    def _require_contract_v2(self, *columns: str) -> None:
        """写路径的缺列闸：必须写的列缺了 ⇒ 抛人话错（含迁移 SQL），不静默丢字段。"""
        missing = self._contract_v2_missing() & set(columns)
        if not missing:
            return
        raise _ContractColumnMissing(
            f"storage_pg: ks_fragment 缺列 {sorted(missing)}，无法写入该字段。"
            f"请执行迁移（或重启让 ensure_index 自动补列）：{CONTRACT_V2_MIGRATION_HINT}"
        )

    def _search_filter_sql(
        self,
        tag_filter: str,
        agent_id: str,
        is_primary: Optional[bool],
        visible_agents: Optional[Iterable[str]] = None,
        since: str = "",
        until: str = "",
    ) -> tuple:
        """检索 WHERE 片段（标签 + agent 隔离），语义逐条对齐 Redis 侧。

        Redis：`@tags:{...}` + `@tags:{agent:X} || @tags:{shared}`
               （索引是 `tags TAG SEPARATOR ,`，按逗号切 token 后**精确匹配**）
        PG   ：`strpos(','||tags||',', ',tag,') > 0`（`storage_shared.tag_match_sql`
               生成的同一份逗号边界判据：只在完整标签边界上匹配，`agent:a` 不会
               命中 `agent:ab`；用 strpos 而不是 LIKE 是为了让 tag 里的 `%` `_`
               不被当通配符）。

        🔴 修的是**竖线包裹**这个既有缺陷：库里 `tags` 是逗号串（`a,b`），
        `strpos('|'||tags||'|', '|tag|')` 对多标签行永远匹配不上 ⇒
        `tag_filter` 非空时召回恒 0、非主脑的 agent 隔离恒 0（实测见
        /tmp/ks_tag_pre.txt）。多标签此前还被拼成**一个** `strpos(…, p1 || p2)`
        的相邻子串（要求库里出现 `|a,b|` 这种连续形态），一并改成 OR 并集。

        `since` / `until`（2026-12 ks_read_temporal）：可选时间窗，
        `created >= since AND created < until`（闭开区间）。🔴 边界值经
        `normalize_time_bound` 校验归一（非法格式抛 ValueError，fail-closed）；
        **空串一段一个条件都不拼**（参数列表同步不加）⇒ 缺省生成的 WHERE
        与基线逐字节一致。参数化占位符（`%s`），绝不字符串拼接用户输入。
        与可见性过滤是 AND 交集。🔴 调用方（`_bm25_thin` / `_knn_thin` 及语料
        统计、trgm 兜底档）都以 `*params` 配 `where_sql` ⇒ 本片段追加参数后
        全部调用点自动自洽；PG 侧语料快照键含 `(where_sql, params)` ⇒
        不同窗口的统计互不串缓存。

        🔴 2026-10 ks_search_core_filter：非 primary 的**可见性**片段不再由本文件
        自己拼 —— 口径单点挪到 `storage_shared.visibility_filter_sql`（core 与
        普通条目同一把尺子：按归属判；无归属的老 core 条目仍可见）。
        """
        clauses: List[str] = []
        params: List[Any] = []

        effective_agent_id = agent_id if agent_id else self._agent_id
        effective_is_primary = is_primary if is_primary is not None else self._is_primary

        # 非主脑：只能搜**自己可见**的那些碎片（口径见 `storage_shared.visibility_filter_sql`）
        # 🔴 2026-10 ks_search_core_filter：core（常驻层）**不再无条件放行** ——
        #    旧口径「凡带 core 标签的条目人人可搜」绕过了归属过滤（非 primary 能搜到
        #    别人的常驻记忆）。现在 core 与普通条目同一把尺子：按归属判；
        #    **没有归属的老条目**仍可见（与 core_list 侧同口径，守住「现状不变」）。
        if not effective_is_primary:
            agent_tags = ([self._clean_tag(f"agent:{effective_agent_id}")]
                          if effective_agent_id else [])
            # 共享集（2026-10 ks_share_memory）：这些代理的记忆对本次调用方可见
            agent_tags += [self._clean_tag(f"agent:{a}") for a in (visible_agents or []) if a]
            sql, args = visibility_filter_sql("tags", agent_tags, "%s", pos_fn="strpos")
            clauses.append(sql)
            params.extend(args)

        if tag_filter:
            tags = [
                clean for clean in
                (self._clean_tag(t) for t in tag_filter.split(","))
                if clean
            ]
            sql, args = tag_match_sql("tags", tags, "%s", pos_fn="strpos")
            if sql:
                clauses.append(sql)
                params.extend(args)

        # 两版检索共同的「不是活记忆」过滤（对齐 Redis search_* 里的 continue）
        clauses.append("invalid_at = ''")
        # 2026-10 ks_retrieval_v3：valid_until 的「过去时间戳」仍是归档/版本化语义
        # （store / archive_fragment 把当前时刻写进去），照旧滤掉；**未来时间戳**
        # 是「意图过期」标记，要让候选里出现才能在 apply_v2_filters 里惰性降级。
        # 兼容思路：把条件放宽成「空串 OR 未来」 ⇒ 老行 / 版本化归档行为不变，
        # 新写的 intent 条目才进入读路径。
        params.append(datetime.now(timezone.utc).isoformat())
        clauses.append("(valid_until = '' OR valid_until > %s)")
        # 契约 v2：只要**链头**（已被顶掉的链身不进检索面）。
        # 与上面两条同款口径 —— 都是「这条还算不算当前有效记忆」的判据。
        # 🔴 老库未迁移这列时**不加**（缺列探测同款纪律）：加了就是 UndefinedColumn
        #    把整条检索打成 500，而实际只是「没有链概念的老数据照常可检索」。
        if not (self._contract_v2_missing() & {"is_latest"}):
            clauses.append(CHAIN_HEAD_SQL)
        # 2026-10 ks_lenfloor：长度地板**可配置**（retrieval.max_content_len，缺省 5000）；
        # 超长条目视为噪音跳过。600 旧值曾把 103 条生产正经条目整条隐身（2026-10 ks_lenfloor 案）。
        # 谓词片段与 Redis 侧判据同源（storage_shared.content_len_clause）。
        clauses.append(content_len_clause(self._max_content_len))
        # 2026-12 ks_read_temporal：时间窗（可选）。`created` 是 text 列存固定宽度
        # ISO-8601 UTC ⇒ 字典序比较即时序（与上面 valid_until 的字符串比较同款）。
        # 🔴 空串不拼条件、不加参数 ⇒ 缺省 WHERE 与基线逐字节一致。
        since_n, until_n = (normalize_time_bound(since), normalize_time_bound(until))
        if since_n:
            clauses.append("created >= %s")
            params.append(since_n)
        if until_n:
            clauses.append("created < %s")
            params.append(until_n)
        return " AND ".join(clauses), params

    # 🔴 **候选阶段只回「极轻列 + md5(content)」**（2026-10 ks_pgr 收尾）。
    #    原来候选 SQL 直接 SELECT 全部 SEARCH_FIELDS（content/tags/entities…），
    #    于是**候选集大小 × 正文体积**的字节全压在客户端：生产实测一次检索
    #    取回 1.2MB，而 SQL 只跑了 0.46s —— 端到端 1.2~3.4s 的差距全在这。
    #    现在融合/过滤/去重/重排都在 key 级别做（正文对最终 top-N **只取一次**），
    #    所以候选行只需要：
    #      * key        —— 身份（最终取正文的锚点）
    #      * md5(content) 前 16 位 —— RRF 按 content 去重的**代理身份**（16 字节）。
    #        截 16 位够用：这个摘要**只在同一次检索的候选集内**（≤200 行）两两比较，
    #        64 位碰撞概率 ~1e-15。
    #        必须按 content 去重而不是按 key：key 是 sha256(content)[:12] 加版本
    #        尾巴，同一份正文在不同版本下是两个 key，按 key 去重会漏合并。
    #      * created / sentiment_score / feedback_score —— rerank_with_decay 直接读
    #      * 两个布尔 —— rerank 只判 `tags` 里有没有 corrected、_apply_v2_filters
    #        只判 fragment_type == 'consumed'，那就只把「判据」取回来，别取原列
    #    正文/entities/category/source/invalid_at 全部留到 _hydrate_thin() 取。
    #: 「这段正文命中了哪些话题词、各值多少权重」在 SQL 侧算完，只回两个 float。
    #: topics/last_seen 与共用的 match_hot_topics / match_attention 同源同快照
    #: （都是 ≤10 个词），所以公式、顺序、判据逐条一致，只是把 strpos 挪到 PG 里做。
    #:
    #: 写法上必须是 **一次 LEFT JOIN + 聚合**，不能是每行一个相关子查询 ——
    #: 相关子查询要为每条候选各起一次子计划（改前实测 148 行候选就把这一段
    #: 拖到 ~0.7s，比整条检索其余部分加起来还多）。一次 JOIN 走的是
    #: 「候选行 × ≤10 个词」的嵌套循环，代价与候选数线性。
    _TOPIC_HITS_JOIN = (
        "LEFT JOIN unnest(%s::text[], %s::float[], %s::int[]) AS w(tw, wt, kind) "
        "  ON length(w.tw) >= 2 AND strpos({c}, w.tw) > 0"
    )
    _THIN_GROUP_BY_BM25 = (
        "GROUP BY cand.key, cand.chash, cand.created, cand.sentiment_score, "
        "cand.feedback_score, cand.corrected, cand.consumed, "
        "c.doclen, c.tfs, cand.score"
    )
    _THIN_GROUP_BY_KNN = (
        "GROUP BY key, chash, created, sentiment_score, feedback_score, "
        "corrected, consumed, d"
    )
    #: 热词(kind=0) 与注意力(kind=1) 的命中权重和，各自成一个 float。
    _TOPIC_HITS_SELECT = (
        "COALESCE(sum(w.wt) FILTER (WHERE w.kind = 0), 0)::float, "
        "COALESCE(sum(w.wt) FILTER (WHERE w.kind = 1), 0)::float"
    )

    def _rows_to_thin(
        self,
        rows: List[tuple],
        score_key: str,
        default_score: float,
        pre_weights: Dict[str, tuple],
        attn_total: float,
    ) -> List[Dict[str, Any]]:
        """候选行 → 轻量 dict（**不含正文**）。

        `content` 字段放的是 md5 摘要，不是正文：它只被两处用到 ——
        RRF 的去重键、以及热词/注意力加权的查表键（`_PrecomputedWeights`）。
        真正的正文在 `_hydrate_thin()` 里按 key 一次性取回后替换。
        """
        out: List[Dict[str, Any]] = []
        for row in rows:
            key, chash, created, sent, fb, corrected, consumed, hot_w, attn_w = row[:9]
            frag: Dict[str, Any] = {"content": chash}
            if created:
                frag["created"] = created
            if sent:
                frag["sentiment_score"] = sent if isinstance(sent, str) else str(sent)
            if fb:
                frag["feedback_score"] = fb if isinstance(fb, str) else str(fb)
            if corrected:
                frag["tags"] = "corrected"
            if consumed:
                frag["fragment_type"] = "consumed"
            frag["_key"] = key
            frag[score_key] = float(row[-1]) if row[-1] is not None else default_score
            frag["_chash"] = chash
            # attn_w 按共用的 attention_boost_from_topics 口径换算：
            # ratio = min(命中分数和 / 全部分数和, 1.0)，全部为 0 时不加权。
            ratio = min(float(attn_w) / attn_total, 1.0) if attn_total > 0 else 0.0
            pre_weights[chash] = (float(hot_w),
                                  1.0 + (self._attention_boost_max - 1.0) * ratio)
            out.append(frag)
        return out

    def search_bm25(
        self,
        query: str,
        tag_filter: str = "",
        agent_id: str = "",
        is_primary: Optional[bool] = None,
        visible_agents: Optional[Iterable[str]] = None,
        since: str = "",
        until: str = "",
    ) -> List[Dict[str, Any]]:
        """BM25 全文搜索（对外入口：内部薄候选 + 一次取回正文，形状逐字不变）。

        `since` / `until`（2026-12 ks_read_temporal）：可选时间窗，
        语义与格式见 `base.StorageBase.search`；空串 = 无约束（基线行为）。
        """
        results = self._hydrate_thin(self._bm25_thin(query, tag_filter, agent_id, is_primary,
                                                     visible_agents, since, until))
        self._fire_hits(results)        # 侧写打点：命中 keys，后台 + fail-open
        return results

    def _bm25_thin(
        self,
        query: str,
        tag_filter: str = "",
        agent_id: str = "",
        is_primary: Optional[bool] = None,
        visible_agents: Optional[Iterable[str]] = None,
        since: str = "",
        until: str = "",
    ) -> List[Dict[str, Any]]:
        """BM25 全文搜索（jieba 分词 → tsquery 召回 → **Python 侧真 BM25 打分**）。

        流程与 Redis 侧 search_bm25 同构：
          1. 分词（segment_query）→ 同义词扩展 → `_sanitize_terms`（含路径/连字符拆子词）
          2. tsquery OR 召回（GIN）；**打分**在 Python 侧算 BM25
          3. 共用的 rerank_with_decay 重排 → 取 final_limit
        空查询 → 空列表并记 WARNING（明确、不静默）。

        🔴 **只换打分，不换召回**：召回条件与候选窗口（`content_tsv @@ tsquery`
        + `ORDER BY ts_rank_cd LIMIT bm25_limit`）与改造前逐字相同 ——
        ts_rank_cd 退化成「召回窗口的粗排」，不再当相关性分输出。
        原来拿它当最终分的问题是**离散 + 大量并列**（覆盖密度不区分词频与长度），
        归一化后 `_sim` 失去分辨率 ⇒ 名次被非相关性维度决定。

        🔴 **不装任何新扩展**：BM25 要的语料统计全部用现有 tsvector 自带的
        `unnest` + `cardinality(positions)` 在一条聚合 SQL 里取齐
        （tf / doclen / df / N / avgdl），零新依赖、零新 DDL。
        """
        if not (query or "").strip():
            logger.warning("storage_pg: search_bm25 called with an empty query — "
                           "returning no results (explicit, not a backend outage)")
            return []

        # 1. 查询式构造 —— 复用 Redis 侧的同义词扩展 + sanitize（含拆子词那套）
        terms = _expand_terms(segment_query(query), self._load_synonym_map())
        terms = _sanitize_terms(terms)
        # 🔴 2026-10 ks_recall_v1：**查询侧与文档侧分词口径对齐**（共用一份实现）。
        # 改前这里原样把 sanitize 的结果送进 tsquery，而 sanitize 只按 `/-_.` 拆、
        # 不过 `segment_query`（纯英文查询压根不过 jieba）⇒ `2026-09-22`、`回测（`
        # 这类带符号整块在 content_tsv 里没有对应 lexeme，恒 0 命中
        # （生产实测 `search_bm25("StrategyCompare")` 返 0 条即此类）。
        # `query_lexemes` 按索引侧同一个 `\w+` 口径拆成子词（**只增不减**），
        # 词典缺失时由 `tsv_lexemes` 侧统一 WARNING，不静默换一套分词。
        terms = query_lexemes(terms)
        if not terms:
            logger.warning("storage_pg: query %r sanitized down to zero terms — "
                           "returning no results (explicit)", query[:50])
            return []

        # tsquery：每个词加单引号做 lexeme 引用（词内含 : ' 也不会破语法），
        # 单引号在 tsquery 里靠写两遍转义。
        tsquery = " | ".join("'" + t.replace("'", "''") + "'" for t in terms)
        # `to_tsvector('simple', ...)` 会把词元**小写化**，所以 tf / df 两处
        # 都拿小写词元比对（不清就查不到 tf，BM25 会整批算成 0）。
        lexemes = [t.lower() for t in terms]
        where_sql, params = self._search_filter_sql(tag_filter, agent_id, is_primary,
                                                     visible_agents, since, until)

        # 2. 召回 + 取打分素材。一条 SQL 同时拿：
        #    doclen = 该文档全部词元数（= 入库 jieba 分词后的词数，与分词口径一致）
        #    tfs    = 仅查询词的 tf（FILTER，词元少时不必把整篇倒回来）
        #    score  = ts_rank_cd，只用来给候选窗口粗排（取 bm25_limit 条）
        #
        # 🔴 **LATERAL 必须挂在 LIMIT 之上**（2026-10 ks_pgq 实测修掉的 147ms 主热点）：
        #   旧写法把 LATERAL 直接挂在 `ks_fragment f` 上，于是它在 **Sort 之下**，
        #   对**每一条 GIN 召回命中的行**都要 unnest 一遍 content_tsv
        #   （实测 rows=1013、loops=1013、每篇 15 个词元），
        #   而真正只要 top-bm25_limit 条。EXPLAIN 实锤：
        #       Limit  (actual time=147.464..147.469 rows=20)
        #         Sort  (Sort Key: ts_rank_cd(...))          <- 0ms
        #           Nested Loop Left Join (rows=1013.00)   <- 146ms  ← 全在这里
        #             Bitmap Heap Scan (rows=1013.00)       <- 3.3ms
        #   改法：先用 CTE（`MATERIALIZED`，显式挡住 pullup）选出 top-N 候选，
        #   再对**这 N 条**算 doclen/tfs。`doclen`/`tfs` 只依赖该行自己的
        #   content_tsv，无跨行依赖 ⇒ **候选集、排序、返回列序逐字不变**，
        #   排序公式/权重/过滤语义/候选集大小一律没动。
        outer_fields = ("cand.key, cand.chash, cand.created, cand.sentiment_score, "
                        "cand.feedback_score, cand.corrected, cand.consumed, ")
        topic_t, topic_w, topic_k, attn_total = self._topic_weight_args()
        # 候选 CTE 里顺手把 lower(content) 算好：话题命中在 PG 里做，正文不外传
        sql = (
            "WITH cand AS MATERIALIZED ("
            "  SELECT f.key, left(md5(f.content), 16) AS chash, f.created, f.sentiment_score, "
            "         f.feedback_score, CASE WHEN strpos(f.tags, 'corrected') > 0 THEN 1 ELSE 0 END AS corrected, "
            "         CASE WHEN f.fragment_type = 'consumed' THEN 1 ELSE 0 END AS consumed, "
            "         lower(f.content) AS clower, f.content_tsv AS tsv, "
            f"  ts_rank_cd(f.content_tsv, to_tsquery('simple', %s), {TS_RANK_NORM}) AS score "
            "  FROM ks_fragment f "
            "  WHERE f.content_tsv @@ to_tsquery('simple', %s) "
            f"    AND {where_sql} "
            "  ORDER BY score DESC, f.key LIMIT %s"
            ") "
            f"SELECT {outer_fields}"
            + self._TOPIC_HITS_SELECT + ", "
            + "c.doclen, COALESCE(c.tfs, '{}') AS tfs, cand.score "
            "FROM cand "
            "LEFT JOIN LATERAL ("
            "  SELECT COALESCE(sum(cardinality(t.positions)), 0)::float AS doclen, "
            "         array_agg(t.lexeme || ':' || cardinality(t.positions)::text) "
            "           FILTER (WHERE t.lexeme = ANY(%s)) AS tfs "
            "  FROM unnest(cand.tsv) t"
            ") c ON TRUE "
            + self._TOPIC_HITS_JOIN.format(c="cand.clower") + " "
            + self._THIN_GROUP_BY_BM25 + " "
            "ORDER BY cand.score DESC, cand.key"
        )
        # 语料统计：**一条** SQL 拿齐 N / 总长 / avgdl / 每个查询词的 df。
        # 🔴 绝不为每篇文档单独查一次 df（那是 N+1 往返）；df 用一条
        # `GROUP BY lexeme` 的聚合一次算完，词数再多也只有一趟。
        # 🔴 这条 SQL 里 `corpus` 那半边是**全表 unnest 扫描**（O(语料)），
        #    而 N / avgdl / df 只随「语料变化 + 过滤条件」变，与查询文本无关
        #    （df 另加词元集合）⇒ 走进程级 TTL 快照，命中就不发这条 SQL。
        #    写路径（store/upsert/supersede/correct/import）一律 `_snap_drop`，
        #    新写入立刻可见，不存在「陈旧到影响断言」的窗口。
        # 语料统计：**一条** SQL 拿齐 N / 总长 / avgdl / 每个查询词的 df。
        # 🔴 绝不为每篇文档单独查一次 df（那是 N+1 往返）；df 用一条
        # `GROUP BY lexeme` 的聚合一次算完，词数再多也只有一趟。
        # 🔴 `corpus` 那半边是**全表 unnest 扫描**（O(语料)），而 N / avgdl 只随
        #    「语料变化 + 过滤条件」变、与查询文本无关 ⇒ 走进程级 TTL 快照。
        #
        # 🔴 快照是**两个独立分组**（n_avgdl / dfs），因为生产流量里
        #    「不带 tag/agent 过滤的普通查询」每题词集都不同 ⇒ `dfs` 每次必然 miss，
        #    而 `n_avgdl`（键里没有查询词）几乎次次命中。于是这里按「缺哪半发哪半」
        #    拼 SQL：命中 n_avgdl 时**不再计算 corpus CTE**，否则等于每题白扫一遍
        #    全表（实测 corpus CTE 40ms / 合计 51ms，而只要 df 时只要 11ms）。
        _corpus_cte = (
            "WITH corpus AS ("
            "  SELECT (SELECT COALESCE(sum(cardinality(t.positions)), 0) "
            "          FROM unnest(f.content_tsv) t) AS doclen "
            "  FROM ks_fragment f "
            "  WHERE f.content_tsv IS NOT NULL AND " + where_sql + ")"
        )
        _dfs_cte = (
            "dfs AS ("
            "  SELECT t.lexeme, count(*)::float AS df "
            "  FROM ks_fragment f, unnest(f.content_tsv) t "
            "  WHERE t.lexeme = ANY(%s) "
            "    AND f.content_tsv @@ to_tsquery('simple', %s) "
            "    AND " + where_sql + " "
            "  GROUP BY t.lexeme"
            ")"
        )
        _df_json = "COALESCE((SELECT json_object_agg(lexeme, df) FROM dfs), '{}')"
        _n_json = ("(SELECT count(*) FROM corpus)::float, "
                   "(SELECT COALESCE(sum(doclen), 0)::float FROM corpus)")
        stat_sqls = {
            # 两半都要：一条 SQL 出齐（首次查询 / 刚被写路径失效）
            "both": (_corpus_cte + ", " + _dfs_cte + " SELECT " + _n_json + ", " + _df_json,
                     [*params, lexemes, tsquery, *params]),
            # 只缺 df（生产常态）
            "df": ("WITH " + _dfs_cte + " SELECT " + _df_json, [lexemes, tsquery, *params]),
            # 只缺 N/avgdl（不常发生：n_key 不含查询词）
            "n": (_corpus_cte + " SELECT " + _n_json, [*params]),
        }

        # 快照键：**逐项**包含影响结果的参数。
        #   n_avgdl ← 过滤 SQL + 过滤参数（不含查询词：N/avgdl 与查询词无关）
        #   dfs     ← 过滤 SQL + 过滤参数 + 查询词集合（df 只认 lexeme 集合，
        #             故按排序后的集合做键，同词集换顺序仍命中同一条快照）
        n_key = (where_sql, tuple(params))
        d_key = n_key + (tuple(sorted(lexemes)),)
        n_avgdl = self._snap_get("n_avgdl", n_key)
        df_cached = self._snap_get("dfs", d_key)

        need_n = n_avgdl is None
        need_df = df_cached is None
        is_fallback = False

        with self._ro() as cur:
            cur.execute(sql, [tsquery, tsquery, *params, self._bm25_limit, lexemes,
                              topic_t, topic_w, topic_k])
            rows = cur.fetchall()
            # 🔴 2026-10 ks_en_stem：**零命中救援档**（pg_trgm 子串匹配）。
            #    BM25 一条都没命中时才走 —— 有命中就**不多查**（多查 = 白扫一遍表）。
            #    可见性/标签过滤条件**原样带上**（`where_sql` 就是 BM25 那套），
            #    兜底档不因「是兜底」而破口。
            if not rows:
                rows = self._trgm_fallback_rows(cur, query, where_sql, params,
                                                topic_t, topic_w, topic_k)
                is_fallback = bool(rows)
            if not is_fallback and (need_n or need_df):
                which = "both" if (need_n and need_df) else ("df" if need_df else "n")
                stat_sql, stat_params = stat_sqls[which]
                cur.execute(stat_sql, stat_params)
                if need_n and need_df:
                    n_docs, total_len, df_raw = cur.fetchone()
                    n_avgdl = (float(n_docs or 0.0), float(total_len or 0.0))
                elif need_df:
                    (df_raw,) = cur.fetchone()
                else:
                    n_docs, total_len = cur.fetchone()
                    n_avgdl = (float(n_docs or 0.0), float(total_len or 0.0))
                if need_df:
                    df_cached = {str(k).lower(): float(v) for k, v in dict(df_raw or {}).items()}
                    self._snap_put("dfs", d_key, df_cached)
                if need_n:
                    self._snap_put("n_avgdl", n_key, n_avgdl)

        # 3. Python 侧 BM25（候选集不变，只把 ts_rank_cd 换成 BM25 分）
        dfs = df_cached or {}
        # 兜底档没有语料统计（不需要 BM25）⇒ 给中性值，避免解包 None
        n_docs, total_len = (0, 0) if is_fallback else n_avgdl
        avgdl = (float(total_len or 0.0) / n_docs) if n_docs > 0 else 0.0
        scored = []
        for row in rows:
            if is_fallback:
                # 子串命中没有词频口径（tf/doclen/df 都不成立）⇒ 给一个**常数分**。
                # 🔴 它只在「BM25 一条都没命中」时才出现 ⇒ 不与任何 BM25 分同场比较，
                #    作用仅是让这些行能过 v2 的相似度地板（0.05）。
                score = TRGM_FALLBACK_SCORE
            else:
                # 列序：… SELECT_FIELDS, doclen, tfs, ts_rank_cd（row[-1] 只是粗排分）
                score = bm25_score(_parse_tfs(row[-2]), float(row[-3] or 0.0),
                                   n_docs, avgdl, dfs)
            scored.append(tuple(row[:-1]) + (score,))

        pre_weights: Dict[str, tuple] = {}
        fragments = self._rows_to_thin(scored, "_bm25_score", 0.0,
                                       pre_weights, attn_total)
        fragments = self._rerank_with_pre(fragments, score_key="_bm25_score",
                                          pre_weights=pre_weights)
        # 🔴 tiebreak 在截断之前（理由同 `_knn_thin`）。
        return self._tiebreak(fragments)[: self._final_limit]

    def _trgm_fallback_rows(
        self,
        cur: Any,
        query: str,
        where_sql: str,
        params: List[Any],
        topic_t: List[str],
        topic_w: List[float],
        topic_k: List[int],
    ) -> List[tuple]:
        """**零命中救援档**：`content ILIKE '%query%'` 的子串匹配（pg_trgm）。

        🔴 **为什么需要这一档**：字面路（tsquery）对「连体标识符」无能为力
        —— `StrategyCompare01(2026` 这类串整体进不了 tsquery（词元切不开），
        于是**恒 0 命中**（生产实测的已知病灶）。子串匹配绕开分词，直接在正文
        上找。

        🔴 **只在 BM25 零命中时走**（调用点判据）：有命中就**不多查** ——
        多查一遍 = 白扫一次全表。

        🔴 **可见性不许破口**：`where_sql` 就是 BM25 那套（标签过滤 + agent
        归属 + 活记忆 + 链头），**原样带上** ⇒ 兜底档与主路召回面同权，
        非 primary 依然搜不到别人的正文。

        🔴 **打分是常数**：子串命中没有 tf / doclen / df 口径（BM25 公式用不了），
        而「检索融合评分不动」是硬约束 ⇒ 给一个常数分（`TRGM_FALLBACK_SCORE`），
        只保证能过 v2 的相似度地板，不与 BM25 分同场比较。

        索引：见 `ensure_index` 里的 `_ensure_trgm_support`（`content` 列上的
        `gin_trgm_ops` GIN 索引，老库自动补建）。**没有索引也能跑**（顺序扫，
        慢一点而已）⇒ 扩展装不上时只降级速度，不降级功能。
        """
        text = (query or "").strip()
        if not text:
            return []
        pattern = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        sql = (
            "WITH cand AS MATERIALIZED ("
            "  SELECT f.key, left(md5(f.content), 16) AS chash, f.created, f.sentiment_score, "
            "         f.feedback_score, "
            "         CASE WHEN strpos(f.tags, 'corrected') > 0 THEN 1 ELSE 0 END AS corrected, "
            "         CASE WHEN f.fragment_type = 'consumed' THEN 1 ELSE 0 END AS consumed, "
            "         lower(f.content) AS clower "
            "  FROM ks_fragment f "
            "  WHERE f.content ILIKE %s "
            f"    AND {where_sql} "
            "  ORDER BY f.key LIMIT %s"
            ") "
            "SELECT cand.key, cand.chash, cand.created, cand.sentiment_score, "
            "cand.feedback_score, cand.corrected, cand.consumed, "
            + self._TOPIC_HITS_SELECT + ", "
            f"{TRGM_FALLBACK_SCORE}::float AS score "
            "FROM cand "
            + self._TOPIC_HITS_JOIN.format(c="cand.clower") + " "
            "GROUP BY cand.key, cand.chash, cand.created, cand.sentiment_score, "
            "cand.feedback_score, cand.corrected, cand.consumed "
            "ORDER BY cand.key"
        )
        try:
            cur.execute(sql, [pattern, *params, self._bm25_limit,
                              topic_t, topic_w, topic_k])
            return cur.fetchall()
        except Exception as e:      # noqa: BLE001 — 兜底档失败不许拖垮主路
            logger.warning("storage_pg: pg_trgm 兜底档失败（%s: %s）—— 返回空结果",
                           type(e).__name__, e)
            return []

    def _text_to_vector(self, text: str) -> Optional[List[float]]:
        """文本 → float 向量（无 embedder 或取不到返回 None）。"""
        # 🔴 bytes 早失败：`get_embedding()` 会把它塞进 `json.dumps` 的 payload，
        # 报出来的错指向 embedder 而非真正的病因（上游漏了解码），排查成本极高。
        if isinstance(text, (bytes, bytearray)):
            raise _BytesFieldError(
                "storage_pg: _text_to_vector() 收到 bytes 类型的文本 "
                f"（{len(text)} 字节）。请先按 UTF-8 解码成 str 再传入，"
                "例如 value.decode('utf-8')。"
            )
        if not self._has_embedder():
            return None
        vec = self._embedder.get_embedding(text)
        return list(vec) if vec else None

    @staticmethod
    def _vector_literal(vec: List[float]) -> str:
        """向量 → pgvector 文本字面量（`[1.0,2.0]`）。

        🔴 为什么不直接传 list：pgvector 的 Python 适配器（`pgvector` 包）本机
        没装，也不该为「写个字符串」引入新依赖。psycopg 原生能把 text 参数
        按 `::vector` 转型，语义完全等价且零新依赖。
        """
        return "[" + ",".join(repr(float(x)) for x in vec) + "]"

    def search_knn(
        self,
        query: str,
        tag_filter: str = "",
        agent_id: str = "",
        is_primary: Optional[bool] = None,
        visible_agents: Optional[Iterable[str]] = None,
        since: str = "",
        until: str = "",
    ) -> List[Dict[str, Any]]:
        """KNN 向量搜索（对外入口：内部薄候选 + 一次取回正文）。

        `since` / `until`（2026-12 ks_read_temporal）：可选时间窗，
        语义与格式见 `base.StorageBase.search`；空串 = 无约束（基线行为）。
        """
        return self._hydrate_thin(self._knn_thin(query, tag_filter, agent_id, is_primary,
                                                  visible_agents, since, until))

    def _knn_thin(
        self,
        query: str,
        tag_filter: str = "",
        agent_id: str = "",
        is_primary: Optional[bool] = None,
        visible_agents: Optional[Iterable[str]] = None,
        since: str = "",
        until: str = "",
    ) -> List[Dict[str, Any]]:
        """KNN 向量搜索（HNSW + 余弦距离），经共用的时间衰减重排后返回。

        `embedding <=> $q` 返回**余弦距离**（0~2，越小越近），
        与 Redis `DISTANCE_METRIC COSINE` 的 doc.score 量纲一致，
        所以 `_rerank_with_decay(is_knn=True)` 可以两边共用同一个实现。
        ORDER BY 写成 `f.embedding <=> 常量` —— pgvector 正是这个形状才走 HNSW；
        但**过滤条件必须留在索引扫描之外**（见下面 fetch_n 处的注释），否则规划器
        会因过滤后的行数估偏而放弃索引、改走全表顺序扫。
        """
        if not (query or "").strip():
            logger.warning("storage_pg: search_knn called with an empty query — "
                           "returning no results (explicit, not a backend outage)")
            return []
        if not self._has_embedder():
            logger.warning("storage_pg: search_knn called but no usable embedder — "
                           "returning no results (vector path unavailable, BM25 unaffected)")
            return []

        vec = self._text_to_vector(query)
        if not vec:
            logger.warning("storage_pg: search_knn: embedder returned no vector — "
                           "returning no results (explicit, not a backend outage)")
            return []

        where_sql, params = self._search_filter_sql(tag_filter, agent_id, is_primary,
                                                     visible_agents, since, until)
        lit = self._vector_literal(vec)
        # 🔴 **内层子查询不带任何过滤**，「活记忆」过滤放在外层 WHERE：
        #   带过滤时规划器把过滤后的行数估成 rows=1218/3655，HNSW 索引路径的
        #   总代价被抬到 ≥ Seq Scan，于是**整条 KNN 退化成全表顺序扫**
        #   （EXPLAIN 证据：见 /tmp/ks_pgperf_rootcause.txt，
        #     Seq Scan 56ms/22171 buffers vs Index Scan 5ms/1229 buffers）。
        #   把过滤挪到外层后，内层只剩 `ORDER BY embedding <=> $q LIMIT n`，
        #   规划器必然选 HNSW；子查询带 LIMIT ⇒ PG 不做 subquery pullup，
        #   过滤不会被下推回索引扫描，语义与原写法逐条对齐。
        #   代价：HNSW 是「先给有序候选、过滤在扫描之后」，所以内层按
        #   KNN_OVERFETCH 多取几倍再由外层 LIMIT 收口，避免失效碎片把结果打空。
        fetch_n = max(self._candidate_count, self._candidate_count * KNN_OVERFETCH)
        topic_t, topic_w, topic_k, attn_total = self._topic_weight_args()
        # 同 BM25 侧：先把过完滤的候选（含 lower(content)）物化成 CTE，
        # 话题命中才在它上面算 —— 否则每个候选要 lower 正文 10 次。
        sql = (
            "WITH cand AS MATERIALIZED ("
            "  SELECT f.key, v.d, left(md5(f.content), 16) AS chash, lower(f.content) AS clower, "
            "         f.created, f.sentiment_score, f.feedback_score, "
            "         CASE WHEN strpos(f.tags, 'corrected') > 0 THEN 1 ELSE 0 END AS corrected, "
            "         CASE WHEN f.fragment_type = 'consumed' THEN 1 ELSE 0 END AS consumed "
            "  FROM ("
            "    SELECT f2.key AS key, (f2.embedding <=> %s::vector) AS d "
            "    FROM ks_fragment f2 "
            "    WHERE f2.embedding IS NOT NULL "
            "    ORDER BY f2.embedding <=> %s::vector "
            "    LIMIT %s"
            "  ) v "
            "  JOIN ks_fragment f ON f.key = v.key "
            f"  WHERE {where_sql} "
            "  ORDER BY v.d, f.key "
            "  LIMIT %s"
            ") "
            "SELECT key, chash, created, sentiment_score, feedback_score, "
            "corrected, consumed, "
            + self._TOPIC_HITS_SELECT + ", d AS score "
            "FROM cand "
            + self._TOPIC_HITS_JOIN.format(c="clower") + " "
            + self._THIN_GROUP_BY_KNN + " ORDER BY d, key"
        )
        with self._ro() as cur:
            cur.execute(sql, [lit, lit, fetch_n, *params, self._candidate_count,
                              topic_t, topic_w, topic_k])
            rows = cur.fetchall()

        pre_weights: Dict[str, tuple] = {}
        fragments = self._rows_to_thin(rows, "_knn_score", 1.0,
                                       pre_weights, attn_total)
        fragments = self._rerank_with_pre(fragments, score_key="_knn_score", is_knn=True,
                                          pre_weights=pre_weights)
        # 🔴 tiebreak 必须发生在**截断之前**：截断点正好落在同分档上时，
        #    「哪几条被切掉」本身就要确定，否则同题多查的返回条数都会不一样。
        return self._tiebreak(fragments)[: self._final_limit]

    def search(
        self,
        query: str,
        tag_filter: str = "",
        agent_id: str = "",
        is_primary: Optional[bool] = None,
        visible_agents: Optional[Iterable[str]] = None,
        since: str = "",
        until: str = "",
    ) -> List[Dict[str, Any]]:
        """统一检索入口（与 RedisStorage.search 同构）。

          1. BM25 全文搜索（零成本，有同义词扩展）
          2. 有 embedder 时并行取 KNN，两路都非空 → RRF 融合
          3. v2 后置过滤（剔除 consumed / superseded + 相似度地板）

        两步的重排/融合/过滤都走 `storage_shared` 的共用实现，不是副本。

        `since` / `until`（2026-12 ks_read_temporal）：可选时间窗，
        语义与格式见 `base.StorageBase.search`（`created >= since AND created < until`，
        闭开区间；`YYYY-MM-DD` / `YYYY-MM-DD HH:MM:SS`；非法格式抛 ValueError；
        空串 = 无约束 ⇒ 缺省行为与基线逐字节一致）。窗口拼在 `_search_filter_sql`
        的 WHERE 里（v2 后置过滤之前生效，少算分为先），BM25 / KNN 两路同窗。

        🔴 **两路并行**（2026-10 ks_ppar）：改前是 `bm25_thin()` 跑完再
        `knn_thin()` 的**串行**，端到端 = 两路耗时相加（180 实测 1.355s ≈
        0.919 + 0.412）。而 KNN 那 0.9s 里裸 SQL 只有 9ms，绝大部分是
        **查询向量那次 embedder HTTP 调用** —— 它与 BM25 完全无依赖，
        串行等于让 BM25 的 SQL 白等一次网络往返。现在两路各投一个 worker：
        KNN 先投（它要先做 HTTP），BM25 同时跑，墙钟 ≈ max(两路)。

        安全性：两路都是**只读**且各自 `self._ro()`；每个线程都从**连接池**里
        借一条自己的连接（psycopg Connection 非线程安全，共用一条会让两个
        cursor 的结果集互相踩 —— 池子按 checkout 天然隔离，见 `_borrow`）。
        合并顺序、融合/过滤/重排全部在主线程按**原顺序**执行，排序语义未动。

        查询向量**每次 search 只算一次**：`_knn_thin` 是唯一调
        `_text_to_vector(query)` 的地方，且这里只投一次 KNN（见 /tmp/ks_ppar_embed.txt）。
        """
        effective_agent_id = agent_id if agent_id else self._agent_id
        effective_is_primary = is_primary if is_primary is not None else self._is_primary

        if not self._has_embedder():
            bm25_results = self._bm25_thin(query, tag_filter, effective_agent_id,
                                            effective_is_primary, visible_agents,
                                            since, until)
            final = self._hydrate_thin(self._apply_v2_filters(bm25_results))
            self._fire_hits(final)     # 侧写打点：命中 keys，后台 + fail-open
            return final

        knn_results, bm25_results = self._search_parallel(
            query, tag_filter, effective_agent_id, effective_is_primary, visible_agents,
            since, until)
        if knn_results:
            fused = self._rrf_fuse(bm25_results, knn_results)
            final = self._hydrate_thin(self._apply_v2_filters(self._tiebreak(fused)))
        else:
            final = self._hydrate_thin(self._apply_v2_filters(bm25_results))
        self._fire_hits(final)
        return final

    def _search_parallel(
        self,
        query: str,
        tag_filter: str,
        agent_id: str,
        is_primary: Optional[bool],
        visible_agents: Optional[Iterable[str]] = None,
        since: str = "",
        until: str = "",
    ) -> tuple:
        """BM25 与 KNN 两路并行跑，返回 `(knn_results, bm25_results)`。

        🔴 异常语义**与串行版逐条一致**：任一路抛错就把那路的异常原样上抛，
        不吞、不降级（`future.result()` 会重抛 worker 里的原始异常）。
        两路都只读，所以「BM25 成功 / KNN 失败」不会留下写副作用。

        线程池**按实例复用**（`_pool` 惰性建、2 个 worker、`close()` 里
        shutdown）—— 每次 search 新建线程池会让 worker 反复借还连接，
        而建连到远端库要 2~4s，比省下的那点时间贵得多。
        """
        pool = self._search_pool()

        # KNN 先投：它要先做查询向量的 embedder HTTP 调用（最慢的一段），
        # 先投进去让 BM25 的 SQL 与它重叠，而不是排在它后面等。
        f_knn = pool.submit(self._knn_thin, query, tag_filter, agent_id, is_primary,
                            visible_agents, since, until)
        f_bm25 = pool.submit(self._bm25_thin, query, tag_filter, agent_id, is_primary,
                             visible_agents, since, until)
        # 取 BM25 的结果先（它通常更短），但两路都已 in-flight，取哪个不影响并行度
        bm25_results = f_bm25.result()
        knn_results = f_knn.result()
        # 融合前的输入顺序仍是「BM25 原序 + KNN 原序」，与串行版一致
        return knn_results, bm25_results

    def _hydrate_thin(self, fragments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """薄候选 → 完整结果：**对最终要返回的 N 条，一次 `key = ANY` 取回正文**。

        融合/过滤/去重/重排全在 key 级别做完，正文只需要取一次（≤1 条 SQL）。
        取回后按 SEARCH_FIELDS 的顺序重建成与改造前**逐字同形**的 dict
        （空值不进 dict + 非 str 转 str，与 Redis hash 稀疏语义一致），
        排序分（`_sim`/`_combined_score`/`_weights`/`_key`）原样保留。
        """
        need = [f for f in fragments if f.get("_chash")]
        if not need:
            return fragments
        cols = self._read_columns(FRAGMENT_COLUMNS)
        with self._ro() as cur:
            cur.execute(
                f"SELECT {', '.join(cols)} FROM ks_fragment WHERE key = ANY(%s)",
                ([f["_key"] for f in need],),
            )
            rows = {row[0]: self._row_to_fragment(row, cols) for row in cur.fetchall()}
        out: List[Dict[str, Any]] = []
        gone = 0
        for frag in fragments:      # 按原顺序走一遍，别把两段来源重排了
            if not frag.get("_chash"):
                out.append(frag)
                continue
            row = rows.get(frag.get("_key"))
            if row is None:
                # 候选与取正文之间被删/改写：正文已不存在，宁可不返回也不返回
                # 半条（md5 当正文会污染上层）
                gone += 1
                continue
            rest = {k: v for k, v in frag.items()
                    if k not in SEARCH_FIELDS and k != "_chash"}
            frag.clear()
            for name in SEARCH_FIELDS:
                value = row.get(name)
                if value is None or value == "":
                    continue
                frag[name] = value
            # rev 随检索结果一起回（**只是数据字段**，不进任何打分/排序公式）：
            # 代理拿到命中就能直接带着 rev 去 CAS 改写。
            frag[REV_COLUMN] = rev_of(row)
            frag.update(rest)
            out.append(frag)
        if gone:
            logger.debug("storage_pg: %d 条候选在取正文前已消失（并发写），已剔除", gone)
        return out

    # ------------------------------------------------------------------
    # 后端专属取数钩子（storage_shared 的两个后端接口）
    # ------------------------------------------------------------------

    def _fetch_superseded_by(self, keys: List[str]) -> Dict[str, str]:
        """批量读 superseded_by（一条 SQL，不 N+1）。"""
        if not keys:
            return {}
        with self._ro() as cur:
            cur.execute(
                "SELECT key, superseded_by FROM ks_fragment WHERE key = ANY(%s)",
                (list(keys),),
            )
            return {k: v for k, v in cur.fetchall() if v}

    def _fetch_tags(self, keys: List[str]) -> Dict[str, str]:
        """批量读 tags（ks_stale_gate 的薄候选行兜底；一条 SQL，不 N+1）。"""
        if not keys:
            return {}
        with self._ro() as cur:
            cur.execute(
                "SELECT key, COALESCE(tags, '') FROM ks_fragment WHERE key = ANY(%s)",
                (list(keys),),
            )
            return dict(cur.fetchall())

    def _fetch_fragments(self, keys: List[str]) -> Dict[str, Dict[str, Any]]:
        """批量读碎片（一条 SQL，不 N+1），字段裁到检索形状。"""
        out: Dict[str, Dict[str, Any]] = {}
        if not keys:
            return out
        cols = self._read_columns(FRAGMENT_COLUMNS)
        with self._ro() as cur:
            cur.execute(
                f"SELECT {', '.join(cols)} FROM ks_fragment WHERE key = ANY(%s)",
                (list(keys),),
            )
            for row in cur.fetchall():
                doc = self._row_to_fragment(row, cols)
                doc[REV_COLUMN] = rev_of(doc)   # 缺列环境容错 '1'
                out[row[0]] = doc
        return out

    # ------------------------------------------------------------------
    # 语料维护（批 3）：同义词自动发现 + jieba 用户词典
    #
    # 🔴 **本节与 `SqliteStorage` 逐条等价**，判定链（降噪筛 / 词频门槛 /
    #    Jaccard+共现成对 / 每词条截断 / 与手工项合并 / 词典选条）全在
    #    `storage_shared`，两侧调的是**同一批函数对象**，不是各写一份。
    #    这里只留后端相关的两件事：怎么把正文分页取出来、怎么把结果写回
    #    `ks_synonym`。字段、阈值口径、返回值形状、确定性保证与 SQLite 侧同形。
    # ------------------------------------------------------------------

    def discover_synonyms(self, rebuild: bool = False) -> Dict[str, Any]:
        """自动发现同义词组并写入 `ks_synonym`（`ks_synonym` 对齐 `keepsake:synonyms`）。

        语义基线 = `SqliteStorage.discover_synonyms`（该侧是最近一版、已验收）：
          * 候选词：jieba 切词后 `len>=2`、不在 `splitter._STOP_WORDS`、
            不在 `DENOISE_STOPWORDS`、非纯数字、非纯 ASCII 短词（<3 字）
          * 候选集：词频 >= `synonym_min_word_freq`
          * 成对：Jaccard >= `synonym_jaccard_threshold` **且**
            共现次数 >= `synonym_min_co_occurrence`（中文对至少一方 >=2 字；
            2026-11 synonym_giant_group_guard：共现下限对两条判据都生效，
            判定链本体在 storage_shared，本文件不再复述口径）
          * 每词条同义表截断到 8（按 Jaccard 降序 + 字典序 tiebreak，防 hub 泛连）
          * `rebuild=True` → 先清空 `ks_synonym` 再重建（洗历史碎渣）；
            默认**增量**（手动已有项优先，不覆盖）
        返回值多带 `degraded`（降级/跳过原因，非空即有 WARNING 日志）——
        铁律「不许静默跳过」：扫描覆盖不全、分词失败的条数都进这里。
        """
        degraded: List[str] = []

        if rebuild:
            try:
                with self._tx() as cur:
                    cur.execute("DELETE FROM ks_synonym")
            except Exception as e:      # noqa: BLE001
                # 清表失败**不吞**：按增量继续（保留手动项），但留痕。
                degraded.append(f"rebuild 清空 ks_synonym 失败，本轮按增量继续: {e}")
                logger.warning("storage_pg: discover_synonyms(rebuild=True) 清表失败，"
                               "本轮按增量继续: %s", e)
            # 表动过了 ⇒ 检索侧的同义词快照必须作废，否则下一轮增量读到的是删表前的词表
            self._snap_drop("syn")

        word_freq: Dict[str, int] = {}
        co_occur: Dict[Tuple[str, str], int] = {}
        scanned = 0
        for content in self._iter_fragment_contents(self._synonym_scan_batch):
            try:
                words = synonym_words(content)
            except Exception as e:      # noqa: BLE001
                degraded.append(f"分词失败跳过 1 条: {e}")
                logger.warning("storage_pg: discover_synonyms 分词失败，跳过一条正文: %s", e)
                continue
            if not words:
                continue
            scanned += 1
            accumulate_word_freq(words, word_freq)
            accumulate_co_occurrence(words, co_occur)

        note = self._scan_coverage_note("memory:frag:", scanned)
        if note:
            degraded.append(note)

        capped, discovered_groups = discover_synonym_pairs(
            word_freq, co_occur,
            self._synonym_min_word_freq,
            self._synonym_jaccard_threshold,
            self._synonym_min_co_occurrence,
        )
        merged = merge_synonym_maps(self._load_synonym_map(), capped)

        if merged:
            try:
                with self._tx() as cur:
                    # 同义词表逐行小（几十~几百），一次事务写完；JSON 串排序输出
                    # ⇒ 同语料重跑得到**逐字节相同**的表。
                    # `%s::jsonb` 是必要的：synonyms 列是 jsonb，不带这个 cast
                    # psycopg 会按 text 推断，整列被隐式转换依赖服务端默认值。
                    cur.executemany(
                        "INSERT INTO ks_synonym (term, synonyms) VALUES (%s, %s::jsonb) "
                        "ON CONFLICT (term) DO UPDATE SET synonyms = excluded.synonyms",
                        synonym_rows(merged),
                    )
            except Exception as e:      # noqa: BLE001
                degraded.append(f"写 ks_synonym 失败: {e}")
                logger.warning("storage_pg: discover_synonyms 写同义词表失败: %s", e)
            # 写成功/失败都作废快照：写失败时表可能已被部分改写，
            # 缓存里的旧词表比半张新表更容易误导下游（且不会报错）。
            self._snap_drop("syn")

        for reason in degraded:
            logger.warning("storage_pg: discover_synonyms 降级: %s", reason)
        return {
            "discovered_groups": discovered_groups,
            "total_terms": len(merged),
            "scanned_fragments": scanned,
            "rebuild": bool(rebuild),
            "degraded": degraded,
        }

    def generate_jieba_dict(self, output_path: str = None) -> Dict[str, Any]:
        """从碎片库 + 同义词表生成 jieba 用户词典（与 SQLite/Redis 侧同格式）。

        输出 `词 词频 nz`（`jieba.load_userdict()` 可直接加载）；默认路径同为
        `~/.config/keepsake/jieba_dict.txt`。排序键固定 `(-词频, 词)` ⇒
        **同语料重跑逐字节相同**（Redis 侧只按 `-词频` + dict 插入序，同频词的
        行序跨后端对不齐；这是更严格的一侧，不是分歧）。
        """
        if output_path is None:
            output_path = str(Path.home() / ".config" / "keepsake" / "jieba_dict.txt")
        degraded: List[str] = []

        word_freq: Dict[str, int] = {}
        scanned = 0
        for content in self._iter_fragment_contents(self._synonym_scan_batch):
            try:
                words = jieba_dict_words(content)
            except Exception as e:      # noqa: BLE001
                degraded.append(f"分词失败跳过 1 条: {e}")
                logger.warning("storage_pg: generate_jieba_dict 分词失败，跳过一条正文: %s", e)
                continue
            scanned += 1
            accumulate_word_freq(words, word_freq)

        note = self._scan_coverage_note("memory:frag:", scanned)
        if note:
            degraded.append(note)

        # 同义词表补全：term 至少算 3 次（与另两侧同口径，手工词不该被词频筛掉）
        selected = jieba_dict_entries(word_freq, list(self._load_synonym_map()))
        out = Path(output_path)
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text("".join(f"{w} {f} nz\n" for w, f in selected), encoding="utf-8")
        except OSError as e:
            # 写不出词典 = 消费方（jieba）拿不到自定义词表，属**降级**必须留痕
            degraded.append(f"写词典文件失败 {out}: {e}")
            logger.error("storage_pg: generate_jieba_dict 写文件失败 %s: %s", out, e)

        for reason in degraded:
            logger.warning("storage_pg: generate_jieba_dict 降级: %s", reason)
        return {
            "written_terms": len(selected),
            "total_candidates": len(word_freq),
            "output_path": str(out),
            "degraded": degraded,
        }

    # ------------------------------------------------------------------
    # 语料维护内部件：全库正文遍历 + 覆盖度自检
    # ------------------------------------------------------------------

    def _iter_fragment_contents(self, batch: int) -> Iterator[str]:
        """分页遍历全库正文（`memory:frag:` 前缀）。

        🔴 走**维护原语**（`scan_fragment_keys` + `get_fragments_batch`）而不是
        本文件另开一条 SELECT —— 同义词/词典与合并/遗忘共用同一条读路径，后端
        语义天然等价；逐条 `get_fragment` 则是 N+1 往返。
        空正文跳过（返回的条数 = 有正文的碎片数，与 `_scan_coverage_note` 的口径对齐）。
        """
        cursor = ""
        while True:
            cursor, keys = self.scan_fragment_keys(
                cursor=cursor, limit=max(1, int(batch)), prefix="memory:frag:",
            )
            if keys:
                docs = self.get_fragments_batch(keys)
                for key in keys:
                    content = (docs.get(key) or {}).get("content") or ""
                    if content:
                        yield content
            if not cursor:
                return

    def _scan_coverage_note(self, prefix: str, seen: int) -> str:
        """扫描覆盖度自检：扫到的条数与库内该前缀的「有正文」行数对不上 ⇒ 降级留痕。

        为什么需要：分页原语在异常时是 **fail-open**（`scan_fragment_keys` /
        `get_fragments_batch` 都只打 WARNING 返回空/残缺）—— 对维护类入口来说，
        「扫到 200/300 条却报告成功」就是**静默少做一半活**。一条 COUNT 聚合即可
        把这种形态变成可辨识的返回值。与 SQLite 侧同名方法同口径、只换 SQL。
        ponytail: 一条 COUNT，无缓存；只在低频的维护入口跑，代价可忽略。
        """
        try:
            with self._ro() as cur:
                cur.execute(
                    "SELECT COUNT(*) FROM ks_fragment WHERE key LIKE %s AND content <> ''",
                    (f"{prefix}%",),
                )
                total = cur.fetchone()[0]
        except Exception as e:      # noqa: BLE001
            return f"覆盖度自检失败（{type(e).__name__}: {e}）"
        if int(total) != int(seen):
            return f"扫描覆盖不全：扫到 {seen} 条，库内 {prefix}* 有正文者共 {total} 条"
        return ""

    # ------------------------------------------------------------------
    # 行 <-> 碎片 dict
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_fragment(row: tuple, cols: Tuple[str, ...] = FRAGMENT_COLUMNS) -> Dict[str, Any]:
        """DB 行 → 碎片 dict（键值全是 str，空值不进 dict）。

        与 Redis hash 语义对齐：Redis 只存写过的字段，这里靠「空串不进 dict」
        达到同样的稀疏效果（上层 get_fragment 的用法一致）。

        `cols` 缺省整表列；缺列降级时调用方传**实际 SELECT 出来的**那几列，
        出参就自然不带缺的键（与 tags/content_type 的降级出参同款）。
        """
        out: Dict[str, Any] = {}
        for name, value in zip(cols, row):
            if name == "key":
                continue
            if value is None or value == "":
                continue
            out[name] = value if isinstance(value, str) else str(value)
        return out

    @staticmethod
    def _fragment_key_for(text: str) -> str:
        """碎片 key —— 与 Redis/SQLite store() 同一套算法（sha256 前 12 位）。

        转调 `storage_shared.fragment_key_for`：控制台导入的去重判据也走那个
        函数，两处各拼一次 sha256 迟早漂一份，漂了就是「去重静默失效」。
        """
        return fragment_key_for(text)

    @staticmethod
    def _tsv_tokens(text: str) -> List[str]:
        """文本 → tsvector 的词元串（**分词口径单源**，纯 Python，不依赖任何 PG 扩展）。

        🔴 这是「不装 pg_jieba/zhparser」的落点：中文分词全在 Python 侧做，
        写进库时就算成 tsvector 存列，检索时只做 tsquery 匹配，PG 全程不碰分词。
        'simple' 配置只小写化、不做词干还原 ⇒ 一词一 token，不会二次合并。

        2026-10 ks_recall_v1：函数体改为直接复用 `storage_shared.tsv_lexemes`
        （jieba 切 + `\\w+` 词元口径），与查询侧 `query_lexemes` **同一份实现**。
        原实现不在 Python 侧切 `\\w+`，靠 PG 的 `to_tsvector` 代切 ⇒ 文档侧看到的
        词元与查询侧送进去的词元口径对不齐（`2026-09-22` / `回测（` 这类带符号整块
        在索引里根本不存在对应 lexeme ⇒ 恒 0 命中）。提前切只是把 PG 本来就要做的
        那一步提前，索引内容与召回面不变。
        """
        return tsv_lexemes(text)

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------

    # Redis hash 字段 → PG 列的映射（迁移脚本按 Redis 侧字段名喂进来）
    # 含 MAINTENANCE_COLUMNS（level/consumed_by/consumed_at）—— 合并要写它们，
    # 迁移脚本搬 Redis hash 时也顺带搬（Redis 侧这三个字段同样存在）。
    _HASH_TO_COLUMN = {c: c for c in FRAGMENT_COLUMNS + MAINTENANCE_COLUMNS}

    @with_deadlock_retry
    def upsert_fragment(self, fields: Dict[str, Any]) -> bool:
        """按给定字段**原样**写一条碎片（迁移专用，幂等）。

        与 `store()` 的区别（这正是迁移要用它的原因）：
          * `store()` 按内容 hash 造 key、遇同内容把旧版另起 `:<epoch>` 新键
            —— 那是「在线写入」的去重语义
          * 本方法**用调用方给的 key**，`ON CONFLICT (key) DO UPDATE` 覆盖
            ⇒ 重复跑不产生重复行，且 Redis 里是什么样 PG 里就什么样

        tsvector 照常现场算（迁移脚本不该也不需要自己分词）。
        未提供的列保持原值不被清空（`DO UPDATE` 只覆盖传入的列）。

        🔴 **文本字段必须是 str**：`fields` 若是 `decode_responses=False` 的
        Redis HGETALL 原样产物，值全是 bytes —— 那是上游漏了解码，不是本方法
        该兜底的（兜底会把向量 blob 之类真二进制字段静默毁成乱码）。故在此
        **入口显式抛 `_BytesFieldError`**，并点名是哪个字段。

        🔴 **向量优先搬运**：`fields["embed_bin"]`（float32 blob）若存在就
        原样搬到 `embedding` 列，**不重算** —— 对照评测要两边同源向量。
        只有确实没有向量时才调 embedder 现算。
        """
        key = fields.get("key")
        if not key:
            logger.warning("storage_pg: upsert_fragment 缺 key，跳过")
            return False

        # 写路径让检索快照立即失效：新写的 content_tsv 会改 N/avgdl/df。
        # （放在入口而不是提交后：upsert 失败也只是白丢一次快照，正确性不依赖它。）
        self._snap_drop("n_avgdl", "dfs")

        # INSERT 的列清单必须以 key 打头（参数也是 key 在最前），
        # 否则列数与参数数对不上，psycopg 直接报「placeholder 数不符」。
        cols: List[str] = ["key"]
        params: List[Any] = [key]
        missing = self._contract_v2_missing()
        for hash_field, column in self._HASH_TO_COLUMN.items():
            if hash_field == "key" or hash_field not in fields:
                continue
            # 缺列降级：调用方**明确给了**这根列却库里没有 ⇒ 报人话错（不静默丢字段）；
            # 没给的（老迁移脚本不带这四列）直接跳过，SQL 里连列名都不出现。
            if column in missing:
                self._require_contract_v2(column)
                continue
            cols.append(column)
            params.append(_text_field(fields[hash_field], hash_field))
        content = _text_field(fields.get("content"), "content")
        if "content" not in cols:
            cols.append("content")
            params.append(content)

        entities = _text_field(fields.get("entities"), "entities")
        tags = _text_field(fields.get("tags"), "tags")

        # 向量：Redis 已有就搬，没有才算。搬运后必须校验维度 —— 维度不符是
        # 配置/数据错误，重试与重算都没意义，显式抛错（同 _SchemaDimMismatch 语义）。
        blob = fields.get("embed_bin")
        if blob:
            vec = _blob_to_vector(blob)
            if len(vec) != self._embed_dim:
                raise _SchemaDimMismatch(
                    f"storage_pg: embed_bin 维度 {len(vec)} != embed_dim={self._embed_dim} "
                    f"(key={key})。Refusing to mix vector dimensions — 向量必须原样搬运，"
                    f"请核对 embedder 模型与 embed_dim 配置；不要靠重算掩盖。"
                )
        else:
            vec = self._text_to_vector(content)

        params.extend(tsv_expr_params(content, entities, tags))
        vec_sql = "%s::vector" if vec else "NULL::vector"
        if vec:
            params.append(self._vector_literal(vec))

        set_sql = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols)
        with self._tx() as cur:
            cur.execute(
                f"""
                INSERT INTO ks_fragment ({', '.join(cols)}, content_tsv, embedding)
                VALUES ({', '.join(['%s'] * len(cols))}, {TSV_SETWEIGHT_SQL}, {vec_sql})
                ON CONFLICT (key) DO UPDATE SET {set_sql},
                    content_tsv = EXCLUDED.content_tsv,
                    embedding = COALESCE(EXCLUDED.embedding, ks_fragment.embedding)
                """,
                params,
            )
        return True

    @with_deadlock_retry
    def store(
        self,
        text: str,
        tags: str = "",
        category: str = "",
        source: str = "",
        fragment_type: str = "",
        sentiment_score: Optional[float] = None,
        sentiment_label: Optional[str] = None,
        applicability: str = "",
        owner_agent_id: str = "",
    ) -> bool:
        """写入碎片。字段/去重/版本化/热词语义与 RedisStorage.store 一致。

        `applicability` 是契约 v2 的可选入参（默认空串 = 老调用方逐字不受影响）。
        缺列降级：**不传**时连列都不写（老库照常写碎片）；**传了**却缺列 ⇒ 抛
        `_ContractColumnMissing` 带迁移 SQL，绝不静默把适用条件丢掉。

        `owner_agent_id` 非空 ⇒ 归属章盖成它（凭据反查出的调用方），
        空 ⇒ 落进程默认身份（`self._agent_id`）。
        """
        # 写路径让检索快照立即失效：本次会改 ks_fragment 的 content_tsv（→ N/avgdl/df）、
        # 并累加 ks_hot_topic / ks_attention（→ 重排加权信号）。
        self._snap_drop(*self._SNAPSHOT_GROUPS)

        # 情绪分析（除非明确传入）
        if sentiment_score is None or sentiment_label is None:
            intensity, label = analyze_emotion(text)
        else:
            intensity, label = sentiment_score, sentiment_label

        keywords = extract_keywords(text, max_keywords=5)

        # agent tag 注入（与 Redis 侧同一套规则）
        # 🔴 `owner_agent_id` 非空 ⇒ 归属是**这次调用方**（MCP 凭据反查），
        #    自报的 agent: 标签一律被剥掉（不许自报归属）。
        final_tags = stamp_owner_tag(tags, str(owner_agent_id or "").strip() or self._agent_id)

        entities = extract_entities(text)
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        key = self._fragment_key_for(text)

        with self._tx() as cur:
            # 去重：同内容已存在 → 保留 feedback_score + 旧版标失效 + 新版独立 key
            # 2026-10 ks_retrieval_v3：链头判重（Hy-Memory `_retrieval/dedup.py` 移植）。
            # 同 key 命中行时，**只在它是链头**（is_latest≠'0'）才走版本化；
            # 链身是被 supersede 顶掉的旧条，由当前链头代表 ⇒ 不动它，
            # 直接新建独立 key。复本保留确定性 = 最早 created 者为链头代表
            # （同 key 唯一 ⇒ 行本身已是最早链头）。
            cur.execute(
                "SELECT feedback_score, valid_until, is_latest FROM ks_fragment "
                "WHERE key = %s",
                (key,),
            )
            row = cur.fetchone()
            existing_feedback = (row[0] if row and row[0] else "0") or "0"

            # is_latest 列缺时（老库未迁移）按链头处理（与 CHAIN_HEAD_SQL 同款纪律）
            row_is_latest = row[2] if row and len(row) >= 3 else None
            row_is_head = True if row is None else is_chain_head(row_is_latest)

            if row is not None:
                if row_is_head:
                    # 链头复本：版本化 → 旧条标归档、新条独立 key
                    cur.execute(
                        "UPDATE ks_fragment SET valid_until = %s, is_archived = '1' WHERE key = %s",
                        (now_iso, key),
                    )
                # 链身（被 supersede 顶掉的历史）：不动它，由当前链头代表；
                # 新写入照样要独立 key（hash+epoch），否则 PG 的 ks_fragment.key
                # 主键唯一约束会撞 —— 但**不**走版本化那条 UPDATE。
                key = f"{key}:{int(time.time())}"
            # row is None ⇒ 直接 INSERT（key 不变）

            # 🔴 **复活语义**（2026-11 ks_tombstone）：行不在但**墓碑在**
            #    ⇒ 「同正文重 add 复活已删条目」⇒ 新行 rev **从墓碑接续**
            #    （不再归 1 —— 版本历史不断裂），并**消费掉**这条墓碑。
            #    无墓碑 ⇒ 下面逐字不变（rev 走列默认值 '1'）。
            revive_rev = ""
            if row is None:
                cur.execute("SELECT COALESCE(rev, '1') FROM ks_tombstone WHERE key = %s",
                            (key,))
                tomb = cur.fetchone()
                if tomb is not None:
                    self._require_rev()          # rev 列不在 ⇒ 报人话错（不静默归 1）
                    revive_rev = next_rev(rev_of(tomb[0]))
                    cur.execute("DELETE FROM ks_tombstone WHERE key = %s", (key,))
            rev_col = ", rev" if revive_rev else ""
            rev_params = ", %s" if revive_rev else ""

            entities_str = ",".join(entities) if entities else ""
            # ---- 批 2：同步算好检索用的两列，别让调用方回填 ----
            # 1) content_tsv = A(content 的 jieba 分词) || B(entities + tags)
            #    与 Redis 侧的 @content / @entities / @tags 三路 OR 召回面同源。
            #    拼法/分词与 `update_fragment_content` 同一份（TSV_SETWEIGHT_SQL
            #    + tsv_expr_params）—— 改正文时索引才跟得上（见 tsv_expr_params 注释）。
            tsv_params = tsv_expr_params(text, entities_str, final_tags)
            # 2) embedding：与 Redis 侧同一 embedder 的 float32 向量
            # 无 embedder → 向量列留 NULL（KNN 查不到这条，但 BM25 照常命中；
            # 与 Redis 侧「没 embedder 就没 embed_bin」的处理完全一致）
            vec = self._text_to_vector(text)
            vec_sql = "%s::vector" if vec else "NULL::vector"

            # 适用条件：可选列，缺列时**只在真要写它**时才报错（见 docstring）
            app = (applicability or "").strip()
            app_cols = app_params = ""
            if app:
                self._require_contract_v2("applicability")
                app_cols, app_params = ", applicability", ", %s"

            cur.execute(
                f"""
                INSERT INTO ks_fragment (
                    key, content, tags, category, source, created,
                    sentiment_score, sentiment_label, feedback_score,
                    entities, fragment_type, content_tsv, embedding{app_cols}{rev_col}
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                          {TSV_SETWEIGHT_SQL}, {vec_sql}{app_params}{rev_params})
                """,
                (
                    key, text, final_tags, category, source, now_iso,
                    str(intensity), label, existing_feedback,
                    entities_str, fragment_type,
                    *tsv_params,
                    *([self._vector_literal(vec)] if vec else []),
                    *([app] if app else []),
                    *([revive_rev] if revive_rev else []),
                ),
            )
            self._record_attention(cur, keywords, intensity, now_ts=now.timestamp())
            if entities:
                self._record_entity_cooc(cur, entities, now_ts=now.timestamp())
                ts = time.time()
                self._insert_many(
                    cur, "ks_entity_timeline", ("entity", "frag_key", "ts"),
                    [(ent, key, ts) for ent in entities],
                    "ON CONFLICT (entity, frag_key) DO UPDATE SET ts = EXCLUDED.ts",
                )
            self._record_topics(cur, keywords, label, now_ts=now.timestamp())
        return True

    @staticmethod
    def _insert_many(
        cur: Any,
        table: str,
        columns: tuple,
        rows: List[tuple],
        on_conflict: str,
    ) -> None:
        """单条多行 INSERT（ON CONFLICT 由调用方给）—— **发 SQL 前统一排序**。

        ## 🔴 为什么行序 = 加锁顺序（这就是线上死锁的根因）

        `INSERT ... ON CONFLICT DO UPDATE` 碰到已存在的唯一键时，会先对该行
        拿一把**行级排他锁**再更新。也就是说：**PG 是按 VALUES 里的行顺序逐行加锁的**。
        两个事务若插入**同一批唯一键**却按**不同顺序**发出，就会互相等对方事务结束：

            A: 锁住 ('all','部署')，等 ('all','上线')  ← 这把锁在 B 手里
            B: 锁住 ('all','上线')，等 ('all','部署')  ← 这把锁在 A 手里
            ⇒ 环形等待 ⇒ deadlock detected

        主脑抓到的现场原文：
            DeadlockDetected: deadlock detected
            DETAIL: Process A waits for ShareLock on transaction 7581; blocked by B
                    Process B waits for ShareLock on transaction 7580; blocked by A
            CONTEXT: while inserting index tuple (0,86) in relation "ks_hot_topic"

        ## 🔴 为什么来自 set/dict 的输入**必须先排序**（不能靠调用方自觉）

        行序来自 `keywords` / `entities` 这类集合：Python 的 `set`/`dict` 迭代顺序
        由字符串哈希决定，而 **CPython 默认开启哈希随机化** ⇒ **不同进程里同一个
        set 的迭代顺序可以不同**。provider 与提炼 cron 各跑各的进程，同一批热词
        在两边的行序就可能相反 ⇒ 不是「偶尔撞上」，是**必然成环**。
        所以排序必须落在**所有多行写的唯一出口**（本函数），而不是每个调用点各写一遍
        —— 调用点有五六个，漏一个就退回原样，且漏的那个没人看得出来。

        ## 排序键怎么选

        本模块五张多行写的表，唯一键**一律是 columns 的前几列**
        （ks_hot_topic/ks_attention=(scope,topic)、ks_hot_topic_seen=(topic)、
        ks_entity_cooc=(pair)、ks_entity_timeline=(entity,frag_key)），
        所以**按整行 `sorted()`** 与「按唯一键排序」完全等价：唯一键互不相同时，
        决定顺序的只有前几列，后面的 score/ts 永远轮不到比较。
        不给每张表单开一份键列表 = 少一处会漂移的配置。

        ## 🔴 为什么还要**按绑定参数数切块**（真数据上炸出来的）

        psycopg3 走的是 PG 的扩展查询协议：一条语句的参数个数是 Int16，上限 65535。
        实体时间线在真数据上是「4964 个 zset、成员合计 49909 行」，单条 INSERT
        带 3 列就是 149727 个参数 ⇒ psycopg 在**发出之前**就抛：

            psycopg.OperationalError: sending query and params failed:
            number of parameters must be between 0 and 65535

        崩在客户端、库一个字都没写 ⇒ 迁移静默停在 0 行。上一单的夹具只有 2~3 行，
        量级根本够不到这条线（这正是本单要补的那道门）。
        所以切块放在**这里**（多行写的唯一出口），而不是在每个调用点各切一遍 ——
        调用点五六个 + 迁移路径一个，漏一处就退回原样，且漏的那个不报错、只是
        「这批表永远是 0 行」。

        **先排序、后切块**（不是反过来）：排序是按整行做的，切块只是把已排好序的
        列表切成连续段 ⇒ 跨块仍然单调。反过来（先切块再各块排序）会让「全局行序」
        随块边界错位，块与块之间又可能相反 ⇒ 死锁防线被悄悄破坏，而这类退化
        只在并发下偶发，测不出来。
        """
        if not rows:
            return
        ncol = len(columns)
        # 参数个数与列数必须一致，否则下面算出的块大小和实际发出的参数数会错位
        # （多退少补都算不出来，只能等 psycopg 抛一个和病因无关的错）
        for r in rows:
            if len(r) != ncol:
                raise ValueError(
                    f"storage_pg._insert_many: {table} 的行有 {len(r)} 个值，"
                    f"但 columns 有 {ncol} 列 —— 列与行必须一一对应"
                )
        rows = sorted(rows)          # ← 第一道防线的**单点**，见上文「为什么行序=加锁顺序」
        tuple_sql = "(" + ",".join(["%s"] * ncol) + ")"
        head = f"INSERT INTO {table} ({', '.join(columns)}) VALUES "
        chunk = max(1, SAFE_PARAM_CAP // ncol)
        n_blocks = -(-len(rows) // chunk)          # 向上取整；至少 1（rows 非空）
        for i, start in enumerate(range(0, len(rows), chunk), 1):
            block = rows[start:start + chunk]
            params: List[Any] = []
            for row in block:
                params.extend(row)
            try:
                cur.execute(
                    head + ",".join([tuple_sql] * len(block)) + " " + on_conflict,
                    params,
                )
            except Exception as e:              # noqa: BLE001 — 只为补上下文，原样重抛
                # 块内失败要能定位：只报「50000 行里第几块、哪张表、这块多少行」，
                # 否则重跑只能从头再猜一遍。异常本身不吞、不改写。
                logger.error(
                    "storage_pg: %s 写入失败于第 %d/%d 块（该块 %d 行，共 %d 行）: %s: %s",
                    table, i, n_blocks, len(block), len(rows), type(e).__name__, e,
                )
                raise

    @with_deadlock_retry
    def import_aux_rows(
        self,
        table: str,
        columns: tuple,
        rows: List[tuple],
        on_conflict: str,
    ) -> int:
        """🔴 **迁移专用**：按主键**覆盖**导入辅助结构的多行（热词/注意力/时间线/共现/同义词）。

        ## 为什么不能走 `_record_topics()` / `_record_attention()` / `_record_entity_cooc()`

        那三个是**在线累加**语义（`score = ks_x.score + EXCLUDED.score`）：
        每次 store() 都往同一个 (scope, topic) 上加一点。迁移要的是**镜像** ——
        「Redis 里是多少，PG 里就是多少」。用累加路径搬一遍，跑第二次分数就翻倍，
        对照评测的两侧加权数据从此不可比。所以这里换 `SET = EXCLUDED`：覆盖而非累加，
        **重复跑同一份 Redis 快照 ⇒ 行数与分数都不变**（幂等）。

        仍然复用 `_insert_many()` —— 它的「按整行排序再发」是死锁防线（见该方法
        docstring），迁移与在线写入走同一个出口 ⇒ 不会因为「这是迁移路径」就绕过它。

        `table`/`columns`/`on_conflict` 由调用方给（同 `_insert_many` 的约定）：
        表名只来自本模块的辅助表清单，**不接受外部输入**。
        """
        if not rows:
            return 0
        # 迁移会**整表覆盖**辅助结构 ⇒ 对应分组的快照全部作废。
        # 表名不在映射里就**全清**：迁移是低频路径，多清几个分组的代价是一次重查，
        # 漏清一个分组的代价是「迁移后仍读旧快照」。
        group_by_table = {
            "ks_hot_topic": "hot",
            "ks_hot_topic_seen": "hot",
            "ks_attention": "attn",
            "ks_synonym": "syn",
        }
        group = group_by_table.get(table)
        self._snap_drop(*(self._SNAPSHOT_GROUPS if group is None else (group,)))
        with self._tx() as cur:
            self._insert_many(cur, table, columns, rows, on_conflict)
        return len(rows)

    def _record_attention(
        self,
        cur: Any,
        keywords: List[str],
        intensity: float,
        now_ts: float,
    ) -> None:
        """注意力累加（对齐 attention.record_attention 的公式与三档 TTL）。"""
        if not keywords:
            return
        increment = self._attention_base_increment + intensity * self._attention_emotion_factor
        rows = []
        for kw in keywords:
            kw_lower = kw.lower().strip()
            if len(kw_lower) < 2:
                continue
            for scope in _ATTENTION_SCOPES:
                rows.append(
                    (scope, kw_lower, increment, now_ts + _ATTENTION_TTL.get(scope, 86400))
                )
        self._insert_many(
            cur, "ks_attention", ("scope", "topic", "score", "expire_ts"), rows,
            "ON CONFLICT (scope, topic) DO UPDATE"
            " SET score = ks_attention.score + EXCLUDED.score, expire_ts = EXCLUDED.expire_ts",
        )

    def _record_entity_cooc(self, cur: Any, entities: List[str], now_ts: float) -> None:
        """实体共现对累加（对齐 Redis _record_entity_cooccurrence）。"""
        if len(entities) < 2:
            return
        sorted_ents = sorted(e.lower().strip() for e in entities if e.strip())
        expire_ts = now_ts + _ENTITY_COOC_TTL
        rows = [
            (f"{sorted_ents[i]}||{sorted_ents[j]}", 1.0, expire_ts)
            for i in range(len(sorted_ents))
            for j in range(i + 1, len(sorted_ents))
        ]
        self._insert_many(
            cur, "ks_entity_cooc", ("pair", "score", "expire_ts"), rows,
            "ON CONFLICT (pair) DO UPDATE"
            " SET score = ks_entity_cooc.score + EXCLUDED.score, expire_ts = EXCLUDED.expire_ts",
        )

    def _record_topics(
        self,
        cur: Any,
        keywords: List[str],
        sentiment_label: str,
        now_ts: float,
    ) -> None:
        """热词累加（对齐 Redis _record_topics 的情感权重与三榜 TTL）。"""
        if not keywords:
            return
        sentiment_weight = 1.0
        if sentiment_label == "positive":
            sentiment_weight = 1.5
        elif sentiment_label == "negative":
            sentiment_weight = 1.3
        rows = [
            (scope, kw, sentiment_weight, now_ts + _TOPIC_TTL[scope])
            for kw in keywords
            for scope in _TOPIC_SCOPES
        ]
        self._insert_many(
            cur, "ks_hot_topic", ("scope", "topic", "score", "expire_ts"), rows,
            "ON CONFLICT (scope, topic) DO UPDATE"
            " SET score = ks_hot_topic.score + EXCLUDED.score, expire_ts = EXCLUDED.expire_ts",
        )
        self._insert_many(
            cur, "ks_hot_topic_seen", ("topic", "last_seen"), [(kw, now_ts) for kw in keywords],
            "ON CONFLICT (topic) DO UPDATE SET last_seen = EXCLUDED.last_seen",
        )

    @with_deadlock_retry
    def supersede_fragment(self, old_key: str, new_key: str, reason: str = "") -> bool:
        """封边 + **维护演化链**（不物理删）。

        本方法从「只打两个标记」升级成**链维护的唯一入口**（契约 v2）：
          * 旧条：`superseded_by=new_key`（DELETE 路径是 `__void__`）+
            `superseded_at=now` + **`is_latest='0'`**（打成链身）
          * 新条：**`supersedes` 追加 old_key** + `is_latest='1'` + `supersede_reason`
          * DELETE 路径（`new_key` 为空/`__void__`）没有新条 ⇒ 只动旧条，
            `supersede_reason` 记在**旧条**上（谁把它作废了，是唯一能记的地方）

        🔴 **对既有调用方逐字向后兼容**：`reason` 是可选参数，默认空串 ⇒
        superseded_by/superseded_at 的落库值与改造前**完全一致**，只是多了链维护。
        `supersedes` 用「追加」而不是「覆盖」：pipeline 的 `_do_update` 会先调
        `set_supersedes` 再调本方法，两步都写同一根列，覆盖会把前一步的信息抹掉。

        🔴 死锁纪律：两条 UPDATE 走 `sorted()` 固定加锁顺序（与 `correct_fragments`
        同款理由），而不是按调用顺序盲加锁。
        """
        if not old_key:
            return False
        self._require_contract_v2("is_latest", "supersede_reason")
        self._snap_drop("n_avgdl", "dfs")   # 封边不改 content_tsv，但会改「活记忆」口径的 N
        now_iso = datetime.now(timezone.utc).isoformat()
        voided = not new_key or new_key == VOID_KEY
        with self._tx() as cur:
            # 旧条：DELETE 路径没有新条，supersede_reason 只能记在旧条上
            if voided and reason:
                cur.execute(
                    "UPDATE ks_fragment SET superseded_by = %s, superseded_at = %s, "
                    "is_latest = '0', supersede_reason = %s WHERE key = %s",
                    (new_key or VOID_KEY, now_iso, reason, old_key),
                )
            else:
                cur.execute(
                    "UPDATE ks_fragment SET superseded_by = %s, superseded_at = %s, "
                    "is_latest = '0' WHERE key = %s",
                    (new_key or VOID_KEY, now_iso, old_key),
                )
            if not voided and new_key != old_key:
                self._require_contract_v2("supersedes")
                cur.execute(
                    "SELECT supersedes FROM ks_fragment WHERE key = %s", (new_key,)
                )
                row = cur.fetchone()
                cur.execute(
                    "UPDATE ks_fragment SET supersedes = %s, is_latest = '1', "
                    "supersede_reason = %s WHERE key = %s",
                    (append_supersedes(row[0] if row else "", old_key), reason, new_key),
                )
        return True

    @with_deadlock_retry
    def correct_fragments(self, keys: List[str]) -> int:
        """打 corrected 标签 + feedback_score=-1，返回实际处理条数。

        🔴 `SELECT ... WHERE key = ANY(%s)` 的返回顺序**没有任何保证**（PG 按
        物理位置返回），而下面逐行 UPDATE 是逐行拿行锁 ⇒ 两个进程并发纠正同一批
        碎片时会按不同顺序加锁 ⇒ 与 `_insert_many` 同款死锁。这里按 key 排序，
        把加锁顺序固定成全局一致的顺序（第一道防线，见 `_insert_many` docstring）。
        """
        if not keys:
            return 0
        self._snap_drop("n_avgdl", "dfs")   # corrected 会把 valid_until 置空 → 口径变
        now_iso = datetime.now(timezone.utc).isoformat()
        count = 0
        with self._tx() as cur:
            cur.execute(
                "SELECT key, tags FROM ks_fragment WHERE key = ANY(%s)",
                (list(keys),),
            )
            for key, tags in sorted(cur.fetchall()):     # ← 排序即固定加锁顺序
                tag_list = [t.strip() for t in (tags or "").split(",") if t.strip()]
                if "corrected" not in tag_list:
                    tag_list.append("corrected")
                    cur.execute(
                        """
                        UPDATE ks_fragment
                        SET tags = %s, feedback_score = '-1', corrected_at = %s
                        WHERE key = %s
                        """,
                        (",".join(tag_list), now_iso, key),
                    )
                else:
                    cur.execute(
                        "UPDATE ks_fragment SET feedback_score = '-1', corrected_at = %s"
                        " WHERE key = %s",
                        (now_iso, key),
                    )
                count += 1
        if count:
            logger.info("storage_pg: corrected %d fragments", count)
        return count

    @with_deadlock_retry
    def record_feedback(self, fragment_key: str, is_positive: bool) -> bool:
        """反馈累加：有用 +1 / 没用 -2（与 Redis hincrby 同公式）。

        语义对齐说明：Redis 的 HINCRBY 对不存在的 key 也会建 hash 并返回 True；
        PG 的 UPDATE 命中 0 行，同样按「调用成功即 True」返回（不改成报错，
        否则与 Redis 后端行为分叉）。上层只会对真实存在的碎片反馈。
        """
        delta = 1 if is_positive else -2
        with self._tx() as cur:
            cur.execute(
                """
                UPDATE ks_fragment
                SET feedback_score = (COALESCE(NULLIF(feedback_score, ''), '0')::numeric
                                      + %s)::text
                WHERE key = %s
                """,
                (delta, fragment_key),
            )
        return True

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------

    def get_fragment(self, key: str) -> Optional[Dict[str, Any]]:
        """读单个碎片全字段；不存在返回 None。"""
        if not key:
            return None
        cols = self._read_columns(FRAGMENT_COLUMNS)
        with self._ro() as cur:
            cur.execute(
                f"SELECT {', '.join(cols)} FROM ks_fragment WHERE key = %s",
                (key,),
            )
            row = cur.fetchone()
        if not row:
            return None
        frag = self._row_to_fragment(row, cols)
        frag[REV_COLUMN] = rev_of(frag)      # 缺列环境容错 '1'
        return frag

    def get_fragments_batch(self, keys: List[str]) -> Dict[str, Dict[str, Any]]:
        """批量读；缺失的 key 不出现在结果里。

        对齐 Redis 侧 `get_fragments_batch` 的 **HGETALL** 语义 ⇒ 这里也读**全列**，
        含 MAINTENANCE_COLUMNS（level/consumed_by/consumed_at，合并要读 level）。
        检索路径另有 `_fetch_fragments` 按 FRAGMENT_COLUMNS 裁剪，形状不受影响。
        """
        out: Dict[str, Dict[str, Any]] = {}
        if not keys:
            return out
        cols = self._read_columns(FRAGMENT_COLUMNS + MAINTENANCE_COLUMNS)
        with self._ro() as cur:
            cur.execute(
                f"SELECT {', '.join(cols)} FROM ks_fragment WHERE key = ANY(%s)",
                (list(keys),),
            )
            for row in cur.fetchall():
                doc: Dict[str, Any] = {}
                for name, value in zip(cols, row):
                    if name == "key":
                        continue
                    if value is None or value == "":
                        continue
                    doc[name] = value if isinstance(value, str) else str(value)
                doc[REV_COLUMN] = rev_of(doc)   # 缺列环境容错 '1'
                out[row[0]] = doc
        return out

    # ------------------------------------------------------------------
    # 常驻核心层（StorageBase 接口，2026-10 keepsake_core_tier_v1）
    # ------------------------------------------------------------------

    def list_by_tag(self, tag: str) -> List[Dict[str, Any]]:
        """按标签列碎片（逗号边界匹配）。见 `StorageBase.list_by_tag`。

        匹配判据直接复用 `storage_shared.tag_match_sql`（与检索侧 `tag_filter`
        同一份 SQL 片段），排序在 SQL 里做 —— PG 侧没有 `updated_at` 列
        （见 `touch_fragment` 的说明），排序键回落到 `created`，
        对齐 Redis 侧「`updated_at` 缺失时回落 created」的同一语义。

        🔴 排除已归档条目（`is_archived='1'`，见 `archive_fragment`）：
        归档 = 版本化失效的同款语义，列表视图只给**活的那一份**。
        判据 `COALESCE(is_archived,'') <> '1'` 兼容历史行：列值 `'1'` 才算归档，
        空串 / NULL / 从未写过这根列的行都算未归档。
        """
        clean = self._clean_tag(tag)
        if not clean:
            return []
        clause, args = tag_match_sql("tags", [clean], "%s", pos_fn="strpos")
        # rev 缺列时**不 SELECT 它**（老库未迁移 ⇒ 不能整条查询报 500）
        has_rev = not self._rev_missing()
        cols = "key, content, tags, created" + (", rev" if has_rev else "")
        with self._ro() as cur:
            cur.execute(
                f"SELECT {cols} FROM ks_fragment "
                f"WHERE {clause} AND COALESCE(is_archived, '') <> '1' "
                f"ORDER BY created ASC, key ASC",
                tuple(args),
            )
            out = []
            for r in cur.fetchall():
                item = {
                    "key": r[0],
                    "content": r[1] or "",
                    "tags": r[2] or "",
                    "updated_at": r[3] or "",
                }
                if has_rev:
                    item[REV_COLUMN] = rev_of(r[4])
                out.append(item)
            return out

    # ------------------------------------------------------------------
    # 维护原语（合并 / 遗忘）—— StorageBase 接口，PG 侧实现
    #
    # 🔴 扫描用 **keyset 分页**（`key > cursor ORDER BY key LIMIT n`），
    # 不用 OFFSET：ks_fragment 是全量表，`OFFSET n` 要先扫掉 n 行才吐数据，
    # 页数越多越慢。keyset 走主键索引，每页都是 O(limit)。
    # ------------------------------------------------------------------

    def scan_fragment_keys(
        self,
        cursor: str = "",
        limit: int = 200,
        prefix: str = "memory:frag:",
    ) -> Tuple[str, List[str]]:
        """keyset 分页扫描 key。对齐 Redis `SCAN MATCH prefix* COUNT limit`。

        游标 = 上一页最后一个 key（`""` = 从头）。返回 `next_cursor=""` 表示扫完
        （页不满即到底；页恰好满则下一轮返回空页 + `""`，多一次空查询，正确性不受影响）。
        """
        limit = max(1, int(limit))
        with self._ro() as cur:
            cur.execute(
                "SELECT key FROM ks_fragment "
                "WHERE key > %s AND key LIKE %s ORDER BY key LIMIT %s",
                (cursor or "", f"{prefix}%", limit),
            )
            keys = [r[0] for r in cur.fetchall()]
        if not keys:
            return "", []
        if len(keys) < limit:
            return "", keys
        return keys[-1], keys

    def daily_counts(self, days: int = 7) -> List[Dict[str, Any]]:
        """近 N 天的每日新增（PG 侧**一条 SQL**：`GROUP BY` 日期）。

        🔴 `created` 是 ISO 文本 ⇒ `substr(created, 1, 10)` 就是日期；
        与 `StorageBase.daily_counts`（中性扫描）**同一口径**，只是少一次往返。
        `created` 为空的老行不计入（判不出日期就不编一个）。
        """
        n = max(1, int(days))
        since = (datetime.now(timezone.utc).date() - timedelta(days=n - 1)).isoformat()
        with self._ro() as cur:
            cur.execute(
                "SELECT substr(created, 1, 10) AS d, COUNT(*) FROM ks_fragment "
                "WHERE created <> '' AND substr(created, 1, 10) >= %s "
                "GROUP BY d ORDER BY d",
                (since,),
            )
            rows = cur.fetchall()
        return [{"date": str(r[0]), "count": int(r[1] or 0)}
                for r in rows if r and r[0]]

    def daily_counts_by_agent(self, days: int = 7) -> List[Dict[str, Any]]:
        """近 N 天的每日新增**按代理分列**（PG 侧**一条 SQL**：`GROUP BY` 日期, 归属）。

        🔴 归属**不在独立列上**：`ks_fragment` 没有 `agent_id` 列 —— 归属记在
        `tags` 的 `agent:<id>` 标签里（与 `govern/visibility.py::fragment_owner`
        同一把尺子：逗号边界的**完整**标签）。这里用正则从 `tags` 里取**第一个**
        `agent:` 标签（与 `fragment_owner` 的「第一个命中」口径一致）：

            (?:^|,|\\|)\\s*agent:([^,|]*)

        取不到（老库没打归属标签）⇒ 归 `"-"` 桶（`UNATTRIBUTED_AGENT`），
        不假装它属于某个代理。

        ⚠️ 口径必须与中性实现（`StorageBase.daily_counts_by_agent`）**逐行一致** ——
        `tests/test_stats_daily_by_agent.py` 里有一条断言专门比对两边。
        """
        n = max(1, int(days))
        since = (datetime.now(timezone.utc).date() - timedelta(days=n - 1)).isoformat()
        with self._ro() as cur:
            cur.execute(
                "SELECT substr(created, 1, 10) AS d, "
                "COALESCE(NULLIF(btrim((regexp_match(tags, %s))[1]), ''), %s) AS agent, "
                "COUNT(*) AS n FROM ks_fragment "
                "WHERE created <> '' AND substr(created, 1, 10) >= %s "
                "GROUP BY d, agent ORDER BY d, agent",
                (_AGENT_TAG_RE, UNATTRIBUTED_AGENT, since),
            )
            rows = cur.fetchall()
        return [{"d": str(r[0]), "agent": str(r[1]), "n": int(r[2] or 0)}
                for r in rows if r and r[0]]

    def write_fragments_batch(self, rows: List[Dict[str, Any]]) -> int:
        """批量 upsert。复用 `upsert_fragment`（它已负责重算 content_tsv/embedding）。

        合并每组只写 1 条 consolidated 碎片 ⇒ 这里逐条调用即可，
        **不引入第二条写路径**（一条新 SQL = 一份要单独测的语义）。
        """
        n = 0
        for row in rows:
            if not row.get("key"):
                continue
            if self.upsert_fragment(row):
                n += 1
        return n

    def update_fragment_fields(self, key: str, fields: Dict[str, Any]) -> bool:
        """局部 UPDATE，**不碰 content / content_tsv / embedding**。

        只更新 FRAGMENT_COLUMNS ∪ MAINTENANCE_COLUMNS 里出现的字段；
        其它 key 一律忽略（不猜列 —— 拼 SQL 前必须白名单校验）。
        """
        if not key or not fields:
            return False
        # rev **不在这条路径里**：版本号只由 `cas_update` 递增（它是并发语义，
        # 不是普通字段）—— 局部更新顺手改 rev 会让 CAS 判据失真。
        allowed = ((set(FRAGMENT_COLUMNS) | set(MAINTENANCE_COLUMNS))
                   - {"key", REV_COLUMN})
        missing = self._contract_v2_missing()
        # 缺列时：调用方点名要写的契约 v2 列 → 报人话错；没点的照常写别的列。
        for c in fields:
            if c in missing:
                self._require_contract_v2(c)
        cols = [c for c in fields if c in allowed and c not in missing]
        if not cols:
            return False
        set_sql = ", ".join(f"{c} = %s" for c in cols)
        params = [_as_text(fields[c]) for c in cols] + [key]
        with self._tx() as cur:
            cur.execute(
                f"UPDATE ks_fragment SET {set_sql} WHERE key = %s",
                params,
            )
            return cur.rowcount > 0

    @with_deadlock_retry
    def update_fragment_content(
        self,
        key: str,
        content: str,
        tags: Optional[str] = None,
        entities: Optional[str] = None,
    ) -> bool:
        """改正文（可选同改标签/实体），**同事务内重算 `content_tsv`**。

        为什么必须有这条原语：`update_fragment_fields` 的契约是「不动
        content_tsv」（维护面更新用它），所以在 PG 上改正文若走那条路径，
        正文变了、BM25 索引还留着旧词 —— 检索**不报错、不空召回**，只是
        **召回旧内容**，控制台看着「改成功了」而记忆库在骗人。

        🔴 拼法与分词与 `store()` **同一个函数**（`TSV_SETWEIGHT_SQL` +
        `tsv_expr_params`，见模块里那一节的注释）：A = 新正文的 jieba 词元，
        B = 实体 + 标签的词元。另写一份 `to_tsvector` 就是上面那个 bug 复发。

        🔴 `entities` 传 `None` = **按新正文重抽取**（不是「这一列不动」）：
        entities 是正文的派生抽取物，正文换了它就该跟着换 —— 不换 ⇒ 旧正文的
        实体词留在 `entities` 列里，而 `content_tsv` 的 B 权重正是读这一列
        ⇒ 旧词**永久**留在 BM25 索引里（改成功了却召回旧内容，且不会自愈）。
        抽取口径与 `store()` 同一个函数（`base.entities_for_content` →
        `domain.splitter.extract_entities`）。调用方**显式**传 `entities` 时
        以显式值为准（**不重抽**）。

        `tags` 传 `None` = 标签这一列不动，但 **B 权重按库里现值算**
        （先 `SELECT ... FOR UPDATE` 取回，避免用空串把标签的召回面抹掉）。

        返回前**回读校验**正文确实变了：控制台要的是「报成功 == 真改到了」，
        后端静默丢弃不该被报成成功。key 不存在 / 正文为空 ⇒ False。
        """
        if not key or not (content or "").strip():
            return False
        # entities 只有一种「不动」写法：调用方显式传值（见上面的口径分工）。
        new_entities = entities if entities is not None else entities_for_content(content)
        with self._tx() as cur:
            # FOR UPDATE：同事务里取现值再改，别让并发写把 B 权重算成旧标签。
            cur.execute(
                "SELECT COALESCE(tags, '') FROM ks_fragment WHERE key = %s FOR UPDATE",
                (key,),
            )
            row = cur.fetchone()
            if row is None:
                return False
            cur_tags = row[0] if tags is None else tags

            set_parts = ["content = %s", f"content_tsv = {TSV_SETWEIGHT_SQL}",
                         "entities = %s"]
            params: List[Any] = [content]
            params.extend(tsv_expr_params(content, new_entities, cur_tags))
            params.append(new_entities)
            if tags is not None:
                set_parts.append("tags = %s")
                params.append(tags)
            params.append(key)
            cur.execute(
                f"UPDATE ks_fragment SET {', '.join(set_parts)} WHERE key = %s",
                params,
            )
            ok = cur.rowcount > 0
        if not ok:
            return False
        # 正文换了 ⇒ content_tsv 换了 ⇒ N/avgdl/df 快照陈旧（与 upsert/store 同款）
        self._snap_drop("n_avgdl", "dfs")
        now = self.get_fragment(key) or {}
        return str(now.get("content", "")) == content

    # ------------------------------------------------------------------
    # 乐观并发（CAS）—— 2026-10 ks_memory_rev_cas
    #
    # 🔴 **为什么共享记忆需要它**：两个代理基于同一版各自改写 ⇒ key=内容哈希
    #   ⇒ 各存一条 ⇒ 互相看不见对方（内容分叉）。这不是「谁覆盖谁」的问题，
    #   是**两版都活着**的问题 —— 检索时两条都命中，代理却以为自己改成功了。
    #   乐观并发（HTTP ETag / If-Match、CouchDB _rev）让「我读到的还是不是
    #   最新版」变成一次**可判定的比对**，对不上就拒并把最新版回给调用方。
    # ------------------------------------------------------------------

    def cas_update(
        self,
        key: str,
        fields: Dict[str, Any],
        expected_rev: str = "",
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """CAS 改写一条碎片（单事务：锁行 → 比版本 → 建新行 → 封旧边）。

        🔴 **锁级别 = 行级排他锁**（`SELECT ... FOR UPDATE`）：不是表锁、不是
        advisory lock ⇒ 只挡「同一个 key」的并发写，不同 key 互不干扰。
        两个代理同时改同一条时，第二个的 SELECT 会**阻塞**到第一个提交 ⇒
        它读到的是**新版本** ⇒ 版本对不上 ⇒ 判成 conflict。
        **没有窗口能让两人都通过** —— 那正是内容分叉的根因所在。

        🔴 **为什么是「新建一行」而不是原地 UPDATE**：记忆条目的 key 是
        **内容哈希**（`memory:frag:<sha12>`）—— 改正文就意味着换 key。原地
        UPDATE 会让同一个 key 在不同时间指向不同内容，而下游（去重 / 链回溯 /
        导出 / 代理手里的 key）都把 key 当**内容身份** ⇒ 改完所有人手里的 key
        都指向新内容、旧内容不可寻址。改写 = 新条目 + 旧条目转链身
        （`is_latest='0'` + `superseded_by`），演化链因此完整可回溯
        （语义与 `pipeline._do_update` 的 UPDATE 动作逐条同款）。

        返回 `(状态, 载荷)`，形状见 `StorageBase.cas_update`。
        """
        if not key:
            return ("not_found", None)
        content = str(fields.get("content") or "")
        if not content.strip():
            raise ValueError("storage_pg: cas_update 的 content 不能为空")
        self._require_rev()
        # 正文换了 ⇒ content_tsv / embedding 换了 ⇒ N/avgdl/df 快照陈旧
        # （与 store / upsert 同款，必须同事务外立即失效）。
        self._snap_drop(*self._SNAPSHOT_GROUPS)

        with self._tx() as cur:
            # 🔴 FOR UPDATE：同事务里取现值再改 —— 不加锁的话两个并发写会同时
            #    读到同一版 rev，然后双双通过比对 ⇒ 内容分叉（正是要防的事）。
            cur.execute(
                "SELECT key, COALESCE(rev, '1'), content, COALESCE(tags, ''), "
                "COALESCE(is_latest, '1'), COALESCE(superseded_by, ''), "
                "COALESCE(created, ''), COALESCE(category, ''), "
                "COALESCE(source, ''), COALESCE(fragment_type, ''), "
                "COALESCE(sentiment_score, ''), COALESCE(sentiment_label, ''), "
                "COALESCE(feedback_score, '0'), COALESCE(applicability, ''), "
                "COALESCE(valid_until, ''), COALESCE(is_archived, ''), "
                "COALESCE(supersedes, '') "
                "FROM ks_fragment WHERE key = %s FOR UPDATE",
                (key,),
            )
            row = cur.fetchone()
            if row is None:
                return ("not_found", None)
            head = self._resolve_chain_head(cur, row)
            if head is None:
                # 🔴 **orphan**（2026-11 ks_err_tiers）：行**还在**，但它是**演化链的
                #    历史链身**且**链头已被删除** ⇒ 链断裂 ⇒ 不可改写。
                #    这**不是**「不存在」（报 not_found 会让客户端以为这条从没存在过）。
                return ("orphan", None)
            if head["key"] != key:
                # 目标已经不是链头 ⇒ **有人先改了它** ⇒ 冲突（载荷指向当前链头）
                return ("conflict", self._conflict_payload(head))
            # 🔴 `expected_rev` 空 = **不做版本校验**（老调用方的兼容路径）。
            #    并发场景下**必须**传，否则照样分叉。
            want_rev = str(expected_rev or "").strip()
            if want_rev and head["rev"] != want_rev:
                return ("conflict", self._conflict_payload(head))

            # ---- 版本对上了：建新版本行 + 封旧边（同一个事务）----
            now = datetime.now(timezone.utc)
            now_iso = now.isoformat()
            new_key = self._free_fragment_key(cur, self._fragment_key_for(content))
            new_rev = next_rev(head["rev"])

            entities = extract_entities(content)
            entities_str = ",".join(entities) if entities else ""
            keywords = extract_keywords(content, max_keywords=5)
            if fields.get("sentiment_score") is None or fields.get("sentiment_label") is None:
                intensity, label = analyze_emotion(content)
            else:
                intensity = float(fields["sentiment_score"])
                label = str(fields["sentiment_label"])

            new_tags = fields.get("tags")
            new_tags = str(new_tags if new_tags is not None else row[3])
            new_category = str(fields.get("category") or row[7] or "")
            new_source = str(fields.get("source") or row[8] or "")
            new_type = str(fields.get("fragment_type") or row[9] or "")
            new_app = fields.get("applicability")
            new_app = str(new_app if new_app is not None else (row[13] or ""))
            reason = str(fields.get("supersede_reason") or "")
            feedback = row[12] or "0"

            tsv_params = tsv_expr_params(content, entities_str, new_tags)
            vec = self._text_to_vector(content)
            vec_sql = "%s::vector" if vec else "NULL::vector"
            cur.execute(
                f"""
                INSERT INTO ks_fragment (
                    key, content, tags, category, source, created,
                    sentiment_score, sentiment_label, feedback_score,
                    entities, fragment_type, content_tsv, embedding,
                    is_latest, supersedes, supersede_reason, applicability, rev
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                          {TSV_SETWEIGHT_SQL}, {vec_sql}, %s, %s, %s, %s, %s)
                """,
                (
                    new_key, content, new_tags, new_category, new_source, now_iso,
                    str(intensity), label, feedback,
                    entities_str, new_type,
                    *tsv_params,
                    *([self._vector_literal(vec)] if vec else []),
                    "1", append_supersedes("", key), reason, new_app, new_rev,
                ),
            )
            # 封旧边：旧条转链身（语义与 `supersede_fragment` / pipeline UPDATE 同款）
            cur.execute(
                "UPDATE ks_fragment SET superseded_by = %s, superseded_at = %s, "
                "is_latest = '0' WHERE key = %s",
                (new_key, now_iso, key),
            )
            self._record_attention(cur, keywords, intensity, now_ts=now.timestamp())
            if entities:
                self._record_entity_cooc(cur, entities, now_ts=now.timestamp())
                self._insert_many(
                    cur, "ks_entity_timeline", ("entity", "frag_key", "ts"),
                    [(ent, new_key, now.timestamp()) for ent in entities],
                    "ON CONFLICT (entity, frag_key) DO UPDATE SET ts = EXCLUDED.ts",
                )
            self._record_topics(cur, keywords, label, now_ts=now.timestamp())
            return ("ok", {"new_key": new_key, "new_rev": new_rev, "old_key": key})

    def cas_remove(
        self,
        key: str,
        expected_rev: str = "",
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """CAS 删除一条碎片（版本对不上 ⇒ **不删**，回报冲突载荷）。

        🔴 删的是**链头**：目标已经被人改过（成了链身）⇒ 冲突而不是删 ——
        否则「按旧版本号删记忆」会删掉别人刚写的新一版。
        """
        if not key:
            return ("not_found", None)
        self._require_rev()
        with self._tx() as cur:
            cur.execute(
                "SELECT key, COALESCE(rev, '1'), content, COALESCE(tags, ''), "
                "COALESCE(is_latest, '1'), COALESCE(superseded_by, ''), "
                "COALESCE(created, '') FROM ks_fragment WHERE key = %s FOR UPDATE",
                (key,),
            )
            row = cur.fetchone()
            if row is None:
                return ("not_found", None)
            head = self._resolve_chain_head(cur, row)
            if head is None:
                # 🔴 **orphan**（2026-11 ks_err_tiers）：行**还在**，但它是**演化链的
                #    历史链身**且**链头已被删除** ⇒ 链断裂 ⇒ 不可删除。
                #    这**不是**「不存在」（报 not_found 会让客户端以为这条从没存在过）。
                return ("orphan", None)
            want_rev = str(expected_rev or "").strip()
            if head["key"] != key or (want_rev and head["rev"] != want_rev):
                return ("conflict", self._conflict_payload(head))
            # 🔴 **留碑与删同事务**（2026-11 ks_tombstone）：先记「删的是哪一版、
            #    谁的」，再删。留碑失败 ⇒ 抛错 ⇒ 事务回滚 ⇒ **删不掉**
            #    （fail-closed：宁可删不掉，不可删无痕）。
            self._write_tombstone(cur, key, head["rev"], head.get("tags", ""))
            cur.execute("DELETE FROM ks_fragment WHERE key = %s", (key,))
            cur.execute("DELETE FROM ks_entity_timeline WHERE frag_key = %s", (key,))
            return ("ok", None)

    def _resolve_chain_head(self, cur: Any, row: tuple) -> Optional[Dict[str, Any]]:
        """给定目标行 ⇒ 它**当前的链头**（必要时沿 `superseded_by` 回溯）。

        为什么要回溯：目标 key 可能**已经被人改过**（成了链身，superseded_by
        指向新一版）。此时「目标行的 rev」还是旧值，光比 rev 会**误判成通过**
        ⇒ 第二个写会从链身再分叉出一条新链（内容分叉回来了）。
        所以判据是「**我是不是当前链头**」+「版本对不对」，两条都要成立。

        找不到链头（链头被删了）⇒ 返回 None ⇒ 上层判 **orphan**
        （行还在，是**历史链身**且链头已删 ⇒ 链断裂 ⇒ 不可操作；
        **不是** not_found —— 那条从没存在过）。
        """
        if is_chain_head(row[4]) or not row[5]:
            return {
                "key": row[0], "rev": rev_of(row[1]), "content": row[2] or "",
                "tags": row[3] or "", "updated_at": row[6] or "",
            }
        return self._follow_chain_head(cur, row[5])

    def _follow_chain_head(self, cur: Any, key: str, max_hops: int = 20
                           ) -> Optional[Dict[str, Any]]:
        """沿 `superseded_by` 回溯到当前链头（返回链头那行的关键字段）。

        `max_hops` 是防环保险：链是单向的（superseded_by 只指向更新的一版），
        但历史数据可能被人手工改过 ⇒ 兜一个上限，不许无限转圈。
        """
        current = key
        for _ in range(max_hops):
            cur.execute(
                "SELECT key, COALESCE(rev, '1'), content, COALESCE(tags, ''), "
                "COALESCE(is_latest, '1'), COALESCE(superseded_by, ''), "
                "COALESCE(created, '') FROM ks_fragment WHERE key = %s",
                (current,),
            )
            row = cur.fetchone()
            if row is None:
                return None
            if is_chain_head(row[4]) or not row[5]:
                return {
                    "key": row[0], "rev": rev_of(row[1]), "content": row[2] or "",
                    "tags": row[3] or "", "updated_at": row[6] or "",
                }
            current = row[5]
        return None

    @staticmethod
    def _conflict_payload(head: Dict[str, Any]) -> Dict[str, Any]:
        """conflict 载荷：**当前链头**的最新内容 + 版本号 + 归属 + 时间。

        🔴 载荷里给的是「链头」而不是「你提交的那一行」：输的一方必须拿到
        **对方刚写进去的那一版**（否则它只能再读一遍才知道自己被覆盖了什么）。
        """
        return {
            "current_key": head["key"],
            "current_rev": head["rev"],
            "current_content": head["content"],
            "updated_owner": fragment_owner(head.get("tags", "")),
            "updated_at": head.get("updated_at", ""),
        }

    def _free_fragment_key(self, cur: Any, base: str) -> str:
        """找一个没被占用的 key（内容哈希 base；被占则加 `:<epoch>` 后缀）。

        🔴 与 `store()` 的同内容去重路径**同一套规则**（base → base:`<epoch>`）：
        新正文算出的哈希可能已经存在（别处写过同一段内容）⇒ 不能复用那个 key
        （主键唯一约束会撞）。撞了就另起一个带 epoch 的 key。
        """
        cur.execute("SELECT 1 FROM ks_fragment WHERE key = %s", (base,))
        if cur.fetchone() is None:
            return base
        stamp = int(time.time())
        for n in range(0, 20):
            candidate = f"{base}:{stamp}" if n == 0 else f"{base}:{stamp}:{n}"
            cur.execute("SELECT 1 FROM ks_fragment WHERE key = %s", (candidate,))
            if cur.fetchone() is None:
                return candidate
        raise RuntimeError(
            f"storage_pg: 为内容哈希 {base} 找空闲 key 失败（20 次都撞车）"
        )

    @with_deadlock_retry
    def reassign_agent(self, old_id: str, new_id: str) -> int:
        """把归属 `agent:<old>` 的记忆整批搬到 `agent:<new>`（返回搬动行数）。

        🔴 **归属只有一个落库形态**：`ks_fragment` 没有 `agent_id` 列，归属就是
        `tags` 里的 `agent:<id>` 那个词（`store()` 按 `_agent_id` 注入）⇒
        「改 id」在存储层的全部含义 = **把这个词换掉**（判据见
        `storage_shared.replace_agent_tag`：逗号边界精确相等，
        `agent:win` 不会误伤 `agent:win-desktop`）。

        🔴 **tags 变了必须同事务重算 `content_tsv`**（B 权重含 tags）：不重算就是
        「库里写着新归属、BM25 还按旧标签召回」—— 不报错、不空召回，只是**召回
        旧归属**，这是本仓库已知坑。拼法与分词复用 `tsv_expr_params`
        （= `update_fragment_content` 的同一份函数），不另写一份 to_tsvector。

        consumed / superseded 的**历史行一起搬**（归属是事实，不是活跃状态）；
        `ks_hit_event`（key 维度，无 agent 列）与审计日志**不动** —— 那是历史。

        ponytail: 一次事务内「先 SELECT 出受影响的行 → 逐行算新 tsv → executemany
        一条 UPDATE」。纯 SQL 一条 UPDATE 做不到 —— A 权重（正文）的词元是
        jieba 在 Python 侧切的，SQL 侧重算不出同一份词元。
        """
        old_tag = agent_tag(old_id)
        new_tag = agent_tag(new_id)
        if not old_id or not new_id or old_id == new_id:
            return 0
        clause, args = tag_match_sql("tags", [old_tag], "%s", pos_fn="strpos")
        moved = 0
        with self._tx() as cur:
            cur.execute(
                "SELECT key, content, COALESCE(entities, ''), COALESCE(tags, '') "
                f"FROM ks_fragment WHERE {clause}",
                args,
            )
            rows = cur.fetchall()
            updates: List[List[Any]] = []
            for key, content, entities, tags in rows:
                new_tags = replace_agent_tag(tags, old_id, new_id)
                if new_tags == tags:
                    continue
                params = [new_tags]
                params.extend(tsv_expr_params(content, entities, new_tags))
                params.append(key)
                updates.append(params)
            if updates:
                cur.executemany(
                    f"UPDATE ks_fragment SET tags = %s, content_tsv = {TSV_SETWEIGHT_SQL} "
                    "WHERE key = %s",
                    updates,
                )
                moved = len(updates)
        if moved:
            # content_tsv 变了 ⇒ N/avgdl/df 快照陈旧（与 store/upsert 同款）
            self._snap_drop("n_avgdl", "dfs")
        return moved

    def tombstone_lookup(self, key: str) -> Optional[Dict[str, str]]:
        """查一条删除墓碑（命中 ⇒ 载荷；未命中 ⇒ None）。"""
        if not key:
            return None
        with self._ro() as cur:
            cur.execute(
                "SELECT key, COALESCE(agent_id, ''), COALESCE(rev, '1'), "
                "COALESCE(deleted_at, '') FROM ks_tombstone WHERE key = %s", (key,))
            row = cur.fetchone()
        if row is None:
            return None
        return {"key": row[0], "agent_id": row[1], "rev": row[2], "deleted_at": row[3]}

    def _write_tombstone(self, cur: Any, key: str, rev: str, tags: str) -> None:
        """写一条删除墓碑（**必须在删的那个事务里**）。

        🔴 **失败必须让整个删事务回滚**（`fail-closed`）：宁可删不掉，
           不可删无痕 —— 留痕是承诺，兑现不了就别删。这里**不吞异常**，
           异常往上抛 ⇒ 事务回滚 ⇒ 碎片还在、墓碑没写 ⇒ 一致。

        归属用 `govern.visibility.fragment_owner`（**唯一一份归属口径**，
        与检索 / core 可见性同一把尺子）—— 不自造第二套解析。
        """
        cur.execute(
            "INSERT INTO ks_tombstone (key, agent_id, rev, deleted_at) "
            "VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (key) DO UPDATE SET agent_id = EXCLUDED.agent_id, "
            "rev = EXCLUDED.rev, deleted_at = EXCLUDED.deleted_at",
            (key, fragment_owner(tags), rev_of(rev), tombstone_now_iso()),
        )

    def delete_fragments_batch(self, keys: List[str]) -> int:
        """批量硬删。一条 DELETE + 一条时间线清理（碎片没了，时间线成员就是死引用）。

        hot_topic / attention / hot_topic_seen 是**聚合信号**（话题级、非碎片级），
        Redis 侧 forget 也不动它们 ⇒ 这里同样不动，保持后端语义等价。

        🔴 **删前留碑**（2026-11 ks_tombstone）：先 SELECT 出将被删的各行
           `(key, rev, tags)`，删成功后**同事务**逐行写墓碑 ⇒ 批删也「删过可查证」。
           留碑失败 ⇒ 整个事务回滚 ⇒ **删不掉**（fail-closed：宁可删不掉，
           不可删无痕）。
        """
        keys = [k for k in keys if k]
        if not keys:
            return 0
        with self._tx() as cur:
            # 删前取行（key, rev, tags）—— 墓碑要记「删除时那一版」。
            # rev 列缺失的老库 ⇒ 一律按 '1' 记（与读路径的 rev_of 兜底同款）。
            rev_expr = ("COALESCE(rev, '1')" if not self._rev_missing() else "'1'")
            cur.execute(
                f"SELECT key, {rev_expr}, COALESCE(tags, '') "
                "FROM ks_fragment WHERE key = ANY(%s)", (list(keys),))
            rows = cur.fetchall()
            cur.execute(
                "DELETE FROM ks_fragment WHERE key = ANY(%s)", (list(keys),))
            deleted = cur.rowcount
            cur.execute(
                "DELETE FROM ks_entity_timeline WHERE frag_key = ANY(%s)", (list(keys),))
            # 墓碑与删**同事务**：留痕失败 ⇒ 整体回滚（不删无痕）
            for rkey, rrev, rtags in rows:
                self._write_tombstone(cur, rkey, rrev, rtags)
            return deleted

        # ------------------------------------------------------------------
    # 细粒度能力探针（StorageBase，2026-10 ks_pcli）
    # Redis 侧这三个方法走 EXISTS / pipeline HINCRBY / HSET；PG 侧逐个对照：
    #   fragment_exists  → ks_fragment.key 是主键，**完全等价**，真查库
    #   touch_fragment   → 无 touch_count/updated_at 列（R6 的核心语义「不覆盖
    #                      content」由调用方 store() 短路保证，与后端无关）
    #   set_supersedes   → 2026-10 契约 v2 起真落库（`supersedes` 列已补），不再是 unsupported
    # touch_fragment 仍返回 False 并留可辨识日志，**禁止静默跳过**。
    # ------------------------------------------------------------------

    def fragment_exists(self, key: str) -> Optional[bool]:
        """EXISTS 的等价实现：主键点查。真查库，不会返回 None（不可达时向上抛）。"""
        if not key:
            return False
        with self._ro() as cur:
            cur.execute("SELECT 1 FROM ks_fragment WHERE key = %s", (key,))
            return cur.fetchone() is not None

    def touch_fragment(self, key: str) -> bool:
        """unsupported：ks_fragment 无 touch_count / updated_at 列。

        为什么不为它建列：这两个字段**全仓无任何读取方**（唯一读点在
        `__init__.py:600` 的临时 dict 上，不碰碎片库）—— 建列即造无人读的数据。
        R6 真正要保的语义「命中后绝不覆盖原 content」由调用方 store() 短路保证，
        PG 后端照样成立。
        ponytail: 若将来要做「最近命中时间」排序/衰减，把这两列加进
        `_DDL_TABLES.ks_fragment` + FRAGMENT_COLUMNS，本方法改成一条 UPDATE 即可。
        """
        if not key:
            return False
        logger.info(
            "storage_pg: touch_fragment(%s) unsupported — ks_fragment 无 "
            "touch_count/updated_at 列（R6 的『不覆盖 content』语义不受影响，"
            "仅这两个遥测字段不持久化）",
            key,
        )
        return False

    def set_supersedes(self, new_key: str, old_key: str) -> bool:
        """单向留痕：新碎片 `supersedes` 追加 `old_key`。

        2026-10 keepsake_contract_v2 起**不再是 unsupported** —— 契约 v2 补了
        `supersedes` 列，本方法与 Redis / SQLite 侧同款真落库。
        值是 JSON 数组（`append_supersedes` 单点拼法，三后端同一份）。
        """
        if not new_key or not old_key:
            return False
        self._require_contract_v2("supersedes")
        with self._tx() as cur:
            cur.execute("SELECT supersedes FROM ks_fragment WHERE key = %s", (new_key,))
            row = cur.fetchone()
            cur.execute(
                "UPDATE ks_fragment SET supersedes = %s WHERE key = %s",
                (append_supersedes(row[0] if row else "", old_key), new_key),
            )
        return True

    # ------------------------------------------------------------------
    # 检索命中打点（2026-10 ks_hit_tracking）
    #
    # 落库形态：**ks_hit_event 追加行表**（PG 选表不选 zset 的理由见该表 DDL 注释
    # —— 命中是流水，要按天窗 `count(*)`，表一次 GROUP BY 就够；PG 侧没有
    # 「sorted set + hash 计数」那种为读放大设计的结构，硬凑只会多一层转换）。
    # 与 Redis 侧的差别只在落库语句，对外形状（hits_stats 的返回）完全一致。
    # ------------------------------------------------------------------

    def _submit_hit_work(self, fn: Any) -> bool:
        """PG 侧执行器：把打点丢进检索那条复用线程池（不打新线程 ⇒ 连接数有上界）。

        🔴 落库走**本线程从池里借的那条连接**，绝不与调用线程抢同一条
        （psycopg Connection 非线程安全，见 `_tx` 的注释）—— 池化之后这条
        纪律由池子兜住，不需要再打 `in_worker` 标记。
        """
        self._search_pool().submit(fn)
        return True

    def _fire_hits(self, fragments: List[Dict[str, Any]]) -> None:
        """检索返回前的命中打点：纯侧写，绝不影响检索结果（限频 / 异步 / fail-open
        三件事都在共用的 `fire_hits` 里）；PG 侧只多传一个自己的执行器。
        """
        try:
            fire_hits(self, [f.get("_key") for f in fragments if f.get("_key")],
                      submit=self._submit_hit_work)
        except Exception as e:      # noqa: BLE001
            logger.debug("storage_pg: 命中打点失败（fail-open）: %s: %s",
                         type(e).__name__, e)

    def record_hits(self, keys: List[str]) -> int:
        """一批命中事件追加成行（纯 INSERT，不碰 ks_fragment ⇒ 写放大零）。

        同一批里的重复 key 只写一行（一次检索每个 key 至多出现一次；同 key 的
        **跨批**重复命中由 `fire_hits` 的 300 秒限频挡掉）。
        """
        rows = [(k, datetime.now(timezone.utc)) for k in dict.fromkeys(keys) if k]
        if not rows:
            return 0
        with self._tx() as cur:
            cur.executemany("INSERT INTO ks_hit_event (key, ts) VALUES (%s, %s)", rows)
        return len(rows)

    def record_hits_repeat(self, key: str, times: int) -> int:
        """给一个 key 补 N 条命中事件（**一条多行 INSERT**，分块见 `_insert_many`）。

        走 `_insert_many`（多行写的唯一出口）⇒ 参数上限按 `SAFE_PARAM_CAP`
        自动切块，3000 条 = 一条语句 6000 个参数，不逐条 insert。
        """
        n = int(times or 0)
        if not key or n <= 0:
            return 0
        ts = datetime.now(timezone.utc)
        rows = [(key, ts)] * n
        with self._tx() as cur:
            self._insert_many(cur, "ks_hit_event", ("key", "ts"), rows, "")
        return n

    def hits_stats(
        self,
        window_days: int = 7,
        min_hits: int = 5,
        keys: Optional[List[str]] = None,
        limit: int = 500,
        since: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        """窗口内 `count(*)` 统计（见 StorageBase.hits_stats 的口径约定）。

        `since` 给了就以它为窗口起点（绝对时刻），否则是「现在减 window_days」。
        """
        if since is not None:
            sql = ("SELECT key, count(*) AS hits, max(ts) AS last_hit "
                   "FROM ks_hit_event WHERE ts >= %s")
            params: List[Any] = [since]
        else:
            sql = (
                "SELECT key, count(*) AS hits, max(ts) AS last_hit FROM ks_hit_event "
                "WHERE ts >= now() - (%s * interval '1 day')"
            )
            params = [int(window_days)]
        if keys:
            # 给了 keys 就只算这些 key，且**不再套 min_hits 门槛** ——
            # 调用方（下一单 core_tiering）已知候选集，要的是「各多少热度」，
            # 门槛是它自己的判断（7 天内 ≥5 次提名），不是这里该悄悄筛掉的。
            sql += " AND key = ANY(%s)"
            params.append(list(dict.fromkeys(keys)))
        sql += " GROUP BY key"
        if not keys:
            sql += " HAVING count(*) >= %s"
            params.append(int(min_hits))
        sql += " ORDER BY hits DESC, key LIMIT %s"
        params.append(int(limit))
        with self._ro() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        return [
            {
                "key": key,
                "hits": int(hits),
                # 统一归一到 UTC 再出参：timestamptz 取回时带的是**会话时区**
                # （线上是 +08:00），而另两个后端出参恒为 UTC —— 同一份东西
                # 三种时区形态，下游按字符串比就错了。
                "last_hit": last_hit.astimezone(timezone.utc).isoformat()
                            if last_hit is not None else "",
            }
            for key, hits, last_hit in rows
        ]

    def prune_hit_events(self, days: int = 90) -> int:
        """删掉 `days` 天前的命中事件行，返回删除条数。"""
        with self._tx() as cur:
            cur.execute(
                "DELETE FROM ks_hit_event WHERE ts < now() - (%s * interval '1 day')",
                (int(days),),
            )
            return cur.rowcount or 0

    # ------------------------------------------------------------------
    # 幂等键（2026-10 ks_idem）
    #
    # 落库形态：**ks_idem_event 登记表**（(owner, idem_key) 主键 → frag_key）。
    # 与 SQLite 侧同款语义，只有 SQL 方言不同（`%s` vs `?`）。
    #
    # ⚠️ **局限（别当互斥锁读）**：登记**只在成功落库后**写 ⇒ 并发的两个
    #    同键请求最坏**都写**（后到者登记撞主键被静默忽略）。它治的是
    #    「超时后客户端收不到响应再发同键」这一类**先后**重试。
    # ------------------------------------------------------------------

    def idem_lookup(self, owner: str, idem_key: str) -> Optional[Dict[str, str]]:
        """查幂等登记：命中且未过期 ⇒ `{"frag_key":…, "created":…}`；否则 None。

        过期 ⇒ **一条条件删**把那行带走（条件带 `created < 截止` ⇒ 并发下
        刚被刷新过的行不会被误删），随后回 None（调用方照常重写）。
        """
        owner = str(owner or "").strip()
        idem_key = str(idem_key or "").strip()
        if not idem_key:
            return None
        cutoff = idem_cutoff_iso()
        with self._tx() as cur:
            cur.execute(
                "DELETE FROM ks_idem_event "
                "WHERE owner = %s AND idem_key = %s AND created < %s",
                (owner, idem_key, cutoff),
            )
            cur.execute(
                "SELECT frag_key, created FROM ks_idem_event "
                "WHERE owner = %s AND idem_key = %s",
                (owner, idem_key),
            )
            row = cur.fetchone()
        if not row:
            return None
        return {"frag_key": str(row[0]), "created": str(row[1])}

    def idem_record(self, owner: str, idem_key: str, frag_key: str) -> bool:
        """登记幂等键 → 首次落库的碎片 key。

        并发同键 ⇒ **后到者静默忽略**（`ON CONFLICT DO NOTHING`）：先到者
        那次才是真·首次落库，覆盖它反而会让重试回执指向错的那条。
        """
        owner = str(owner or "").strip()
        idem_key = str(idem_key or "").strip()
        frag_key = str(frag_key or "").strip()
        if not idem_key or not frag_key:
            return False
        with self._tx() as cur:
            cur.execute(
                "INSERT INTO ks_idem_event (owner, idem_key, frag_key, created) "
                "VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (owner, idem_key) DO NOTHING",
                (owner, idem_key, frag_key, idem_now_iso()),
            )
        return True

    def idem_purge(self, older_than_iso: str) -> int:
        """删掉 `created < older_than_iso` 的幂等登记行，返回删除条数。"""
        with self._tx() as cur:
            cur.execute("DELETE FROM ks_idem_event WHERE created < %s",
                        (str(older_than_iso or ""),))
            return cur.rowcount or 0

    def entity_timeline(self, entity: str, limit: int = 20) -> List[Dict[str, Any]]:
        """按时间倒序返回某实体的记忆时间线。"""
        if not entity or not entity.strip():
            return []
        with self._ro() as cur:
            cur.execute(
                """
                SELECT f.content, f.created, f.valid_until
                FROM ks_entity_timeline t
                JOIN ks_fragment f ON f.key = t.frag_key
                WHERE t.entity = %s
                ORDER BY t.ts DESC
                LIMIT %s
                """,
                (entity.strip(), limit),
            )
            return [
                {
                    "content": content,
                    "created": created or None,
                    "valid_until": valid_until or None,
                }
                for content, created, valid_until in cur.fetchall()
            ]

    # ------------------------------------------------------------------
    # 加权信号
    # ------------------------------------------------------------------

    def _attn_snapshot(self, top_n: int) -> list:
        """注意力榜（进程级 TTL 快照）—— `match_attention` 与薄候选 SQL 共用同一批行。"""
        key = (top_n,)
        raw = self._snap_get("attn", key)
        if raw is None:
            with self._ro() as cur:
                cur.execute(
                    """
                    SELECT topic, score FROM ks_attention
                    WHERE scope = %s AND expire_ts > extract(epoch from now())
                    ORDER BY score DESC LIMIT %s
                    """,
                    (_TOPIC_SCOPE_ALL, top_n),
                )
                raw = cur.fetchall()
            self._snap_put("attn", key, raw)
        return raw

    def _hot_snapshot(self, limit: int) -> tuple:
        """热词榜 + last_seen（进程级 TTL 快照）—— 同上，两处共用。"""
        key = (limit,)
        snap = self._snap_get("hot", key)
        if snap is None:
            with self._ro() as cur:
                cur.execute(
                    """
                    SELECT topic FROM ks_hot_topic
                    WHERE scope = %s AND expire_ts > extract(epoch from now())
                    ORDER BY score DESC LIMIT %s
                    """,
                    (_TOPIC_SCOPE_ALL, limit),
                )
                topics = [t for (t,) in cur.fetchall()]
                last_seen: Dict[str, float] = {}
                if topics:
                    cur.execute(
                        "SELECT topic, last_seen FROM ks_hot_topic_seen WHERE topic = ANY(%s)",
                        (topics,),
                    )
                    last_seen = {t: float(ls) for t, ls in cur.fetchall()}
            snap = (topics, last_seen)
            self._snap_put("hot", key, snap)
        return snap

    def _topic_weight_args(self, limit: int = 10) -> tuple:
        """薄候选 SQL 用的话题参数：`(词表, 权重表, 类别表, 注意力总分)`。

        热词（kind=0）与注意力话题（kind=1）合成**一根平行数组**，
        候选 SQL 里一次 `LEFT JOIN unnest(...)` 就把两边的命中权重都算出来。

        每个词的权重与共用的 `hot_topic_weighted_hits` / `attention_boost_from_topics`
        逐条对齐（长度 <2 的词不进命中集；无 last_seen 按 0.5 折半；有则 2^(-天数/半衰期)；
        注意力分母含长度 <2 的词），唯一差别是「某段正文命中了哪些词」这一步从
        Python 挪进 PG（见 `_TOPIC_HITS_JOIN`）。命中之后 hot_w / attn_w 的换算仍在
        共用公式里跑，这里只交出词与权重。
        """
        topics, last_seen = self._hot_snapshot(limit)
        now_ts = datetime.now(timezone.utc).timestamp()
        half = self._hot_topic_decay_half_days
        terms: List[str] = []
        weights: List[float] = []
        kinds: List[int] = []
        for topic in topics:
            if len(topic) < 2:
                continue
            seen = last_seen.get(topic)
            terms.append(topic)
            kinds.append(0)
            weights.append(0.5 if not (seen and seen > 0)
                           else 2.0 ** (-max(0.0, (now_ts - seen) / 86400.0) / half))
        total = 0.0
        for topic, score in self._attn_snapshot(limit):
            terms.append(topic)
            kinds.append(1)
            weights.append(float(score))
            total += float(score)      # 长度 <2 的词也计入分母（与共用公式一致）
        return terms, weights, kinds, total

    def match_attention(self, content: str, top_n: int = 10) -> float:
        """内容命中高注意力话题的加权值（公式与 attention.match_attention_boost 同）。

        🔴 走进程级 TTL 快照：`rerank_with_decay` 对**每条候选**都调一次本方法，
        而它取回的那张榜（scope + top_n + 未过期）在整轮重排里是**同一批行**。
        不缓存就是「每条候选一次往返」——实测占了 search() 总耗时的大头
        （见 /tmp/ks_pgperf_rootcause.txt）。写路径一律 `_snap_drop("attn")`。
        """
        if not content:
            return 1.0
        # 加权公式是后端无关的纯计算 → 与 Redis 侧共用 storage_shared 同一份
        return attention_boost_from_topics(self._attn_snapshot(top_n), content,
                                            self._attention_boost_max)

    def match_hot_topics(self, text: str, limit: int = 10) -> float:
        """内容命中热词的衰减加权命中数（公式与 Redis match_hot_topics 同）。

        🔴 同 `match_attention`：热词榜 + last_seen 走进程级 TTL 快照，
        写路径 `_snap_drop("hot")` 后立刻失效。**只缓存取回的行**，
        `hot_topic_weighted_hits` 仍按每条候选的文本实算 ⇒ 加权公式与排序零改动。
        """
        if not text:
            return 0.0
        topics, last_seen = self._hot_snapshot(limit)
        if not topics:
            return 0.0

        # 衰减加权同样是纯计算 → 与 Redis 侧共用 storage_shared 同一份
        return hot_topic_weighted_hits(
            topics, last_seen, text,
            scoring_now_ts(),
            decay_half_days=self._hot_topic_decay_half_days,
        )

    def get_hot_topics(
        self,
        limit: int = 10,
        period: str = "all",
    ) -> List[Dict[str, Any]]:
        """热门话题榜；period ∈ {all, daily, weekly}（未知值同 Redis 回落 all）。"""
        scope = period if period in _TOPIC_SCOPES else _TOPIC_SCOPE_ALL
        with self._ro() as cur:
            cur.execute(
                """
                SELECT topic, score FROM ks_hot_topic
                WHERE scope = %s AND expire_ts > extract(epoch from now())
                ORDER BY score DESC LIMIT %s
                """,
                (scope, limit),
            )
            return [{"topic": t, "count": round(float(s), 1)} for t, s in cur.fetchall()]