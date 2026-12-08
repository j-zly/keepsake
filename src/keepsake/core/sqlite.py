"""
SQLite 存储后端 — keepsake 第三个存储实现（批 1：读写原语 + schema 自愈；批 2：检索）。

🔴 **本批能力边界（务必先读）**
  已实现：health_check / ensure_index / close / store / get_fragment /
    get_fragments_batch / fragment_exists / touch_fragment / scan_fragment_keys /
    write_fragments_batch / update_fragment_fields / delete_fragments_batch /
    record_feedback / supersede_fragment / set_supersedes / correct_fragments
    —— 批 2 —— search / search_bm25（jieba + FTS5 + bm25 + 共用重排 + 加权信号）
    match_attention / match_hot_topics / get_hot_topics / entity_timeline /
    discover_synonyms / generate_jieba_dict（批 3：同义词 + jieba 词典）
  **未实现且显式抛 NotImplementedError**：search_knn（需要 `sqlite-vec` 扩展，
    第 3 批可选懒加载）
  —— 批 3 —— discover_synonyms / generate_jieba_dict（同语义基线是 Redis 侧；
    判定链在 `storage_shared` 与 PG 侧共用**同一批函数对象**，两侧只有「怎么取正文 /
    怎么写回表」不同 ⇒ 本后端与 PG 侧是等价实现，不是「谁强于谁」）
  —— **绝不返回空值假装成功**：静默空 = 记忆搜不到且无告警，是本项目最危险的
  失败形态。向量路径不可用时 `search_knn` **抛明确 NotImplementedError** 并说明
  需要该扩展，`search` 则记 WARNING 后降级为 BM25 单路（降级可辨识、不静默）。

## 为什么是 SQLite（定位）
  单机 / 单代理场景的**嵌入式**后端：单文件、零服务、零第三方依赖。
  用户红线仍是「不许双后端并行」——`storage.backend` 选一个，同一时刻只认一个。

## 为什么只用标准库 sqlite3
  不新增任何第三方硬依赖。`sqlite-vec`（向量检索）留到第 3 批做**可选懒加载**。

## 并发模型（WAL，实测口径）
  * `PRAGMA journal_mode=WAL` ⇒ **多进程可并发读，单写者**；写事务进行中别的进程仍能读。
  * 并发写：靠 `PRAGMA busy_timeout=<ms>` 排队 + 写重试（`WRITE_RETRY_ATTEMPTS`）。
  * 写事务一律 `BEGIN IMMEDIATE`：开口就拿写锁，**不等到提交时才升级**
    （延迟升级是 SQLite 最典型的 `database is locked` 死锁来源）。
  * 同一实例内所有语句走一把 `RLock`：`check_same_thread=False` 的连接对象
    本身不是线程安全的，Python 侧必须自己串行化。写事务是**整个事务体**都在锁内
    （BEGIN → 语句 → COMMIT，见 `_write`），不是只锁 BEGIN 那一步。
    ponytail: 进程内读写互斥（粗粒度）。跨进程读仍是并发的（WAL）。
    升级路径：读路径另开一条只读连接（`file:...?mode=ro`），不共用这把锁。

## schema 自愈（批 1 的重点）
  1. **建表即包含全部列** ⇒ 空库首次 `ensure_index()` 一次成功。
     （★ PG 踩过的坑：`CREATE TABLE` 与后续 `ALTER` 撞车 ⇒ 迁移段回滚 ⇒
       `ensure_index` 返回 False ⇒ provider 起不来。这里从根上避开。）
  2. **先查后补**：`PRAGMA table_info` 核对，缺哪列才 `ALTER TABLE ADD COLUMN`
     （幂等；SQLite 的 ADD COLUMN 要求新列有默认值，本表所有列都带 DEFAULT）。
  3. `CREATE TABLE/INDEX IF NOT EXISTS` —— SQLite 侧这俩在并发下拿 schema 锁，
     但**不发 DDL** 的健康路径（第 2 步）零锁，本实现优先走那条。

## 与 Redis / PG 的字段对齐
  列集合以 `storage_pg.FRAGMENT_COLUMNS + MAINTENANCE_COLUMNS` 为**基准**
  （两后端同一份真相，本文件直接引用那两个常量，不复制一份），
  另加 5 列本后端**确实有读取方/写入方**的列：
    updated / touch_count  → `touch_fragment` 真正落库（PG 侧无这两列、返回 False）
    supersedes             → `set_supersedes` 真正落库（PG 侧无该列、返回 False）
    hash                   → `store()` 落内容 hash（与 key 的哈希段同源）
    embed_bin              → `store()` 落 float32 blob（与 Redis 侧同一 struct.pack 格式）
    content_tsv            → 批 2：FTS5 的分词文本（jieba 切词后空格分隔）
    attention_score        → 任务书要求的列集覆盖（本批无读取方，第 2/3 批用）
  二进制只走 BLOB 列（`embed_bin` / `embedding`），文本列一律 str —— 与
  `storage_pg._text_field` / `storage._decode_hash_value` 同一口径：
  **静默兜底解码把二进制毁成乱码，比报错更糟。**

## 批 2：检索（FTS5 + jieba + BM25 + 共用重排 + 辅助结构）
  * **分词在 Python 侧**（jieba），与 PG 同路：写库时切一次存进 `content_tsv`，
    查库时 FTS5 只在**空格分隔的 token 串**上匹配。
    🔴 为什么不用 trigram 分词器：它有 3 字下限，「证书续签」里的「证书」这种
    2 字词查恒 0 —— 中文检索里 2 字词占大头，必须靠 jieba 预切 + 默认分词器。
  * **打分复用 PG 的同一个 `storage_pg.bm25_score`**（p2.1 起）：FTS5 只负责**召回**
    与候选窗口粗排（对应 PG 侧候选 CTE 里的 `ts_rank_cd`），最终相关性分在 Python 侧
    按 PG 的 RediSearch 公式算 —— 公式复制一份必然漂移，而漂移的后果就是两后端同一
    份语料的名次对不上（实测：`记忆检索` 这类同分密集的查询只有 2/5 重合）。
    FTS5 内建 `bm25()` 只在「取负翻正后」用来给候选窗口排序，不再当最终分。
  * **排序/融合/过滤一律复用 `storage_shared`**（`rerank_with_decay` /
    `apply_v2_filters` / `rrf_fuse` / `attention_boost_from_topics` /
    `hot_topic_weighted_hits`）—— 三后端一份实现是用户明确要求，本文件不重写。
  * **降级路径可辨识**：`sqlite-vec` 未装 ⇒ `search_knn` 抛
    `NotImplementedError`（消息点名需要该扩展），**绝不静默返回空**；
    `search` 在向量路不可用时记 WARNING 后降级 BM25 单路并照常返回结果。

## 向量
  **检索**本批不做（任务书明写）。但**写入已在**：`store()` 有 embedder 就落
  float32 blob（与 Redis/PG 同一 `struct.pack` 小端格式）—— 否则切到 sqlite 后端
  的历史记忆会全部无向量，回头得补一次全量 backfill。`embedding` 列与
  `sqlite-vec` 留到第 3 批（**可选懒加载**，不是硬依赖）。


> **2026-11 校准**：Redis 后端已整体移除（2.0.0）。本文件里大量「与 Redis / PG 侧对齐 /
> 同源 / 逐字一致」的行文是**设计出处记录**（列名、blob 布局、判据口径的历史来源），
> 指向 1.1.x 的实现，不是现行后端清单 —— 现行后端只有 PG / SQLite，共用实现看
> `core/shared.py` 与 `core/factory.py`。

"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import sqlite3
import struct
import threading
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from ..domain.emotion import analyze_emotion
from ..domain.splitter import extract_entities, extract_keywords, segment_query
# 代理注册表 `ks_agent` 的 DDL 唯一定义处（本模块只 import，不重复实现语义）
from ..govern.registry import (KS_AGENT_DDL, CRED_INDEX_DDL, CRED_INDEX_NAME,
                               KS_CREDENTIAL_DDL, TABLE_CREDENTIAL,
                               TABLE as TABLE_KS_AGENT)
# 归属判据（`agent:<id>` 标签）—— 与检索/core 可见性同一把尺子（govern 只依赖
# 标准库，不反向 import core ⇒ 不成环）。
from ..govern.visibility import fragment_owner
from .base import (
    TOMBSTONE_TABLE,
    StorageBase,
    fire_hits,
    idem_cutoff_iso,
    idem_now_iso,
    normalize_time_bound,
    tombstone_now_iso,
)
from . import shared as storage_shared
# 检索后处理与排序权重公式：与 Redis / PG **同一个函数对象**（不重写、不复制）。
from .shared import (
    DECAY_HALF_DAYS,
    DENOISE_STOPWORDS,
    agent_tag,
    replace_agent_tag,
    REV_COLUMN,
    next_rev,
    rev_of,
    FEEDBACK_NEGATIVE_PENALTY,
    FEEDBACK_POSITIVE_BOOST,
    HOT_TOPIC_BOOST,
    HOT_TOPIC_DECAY_HALF_DAYS,
    MAX_SYNONYMS_PER_WORD,
    SEARCH_FIELDS,
    CHAIN_HEAD_SQL,
    VOID_KEY,
    accumulate_co_occurrence,
    append_supersedes,
    accumulate_word_freq,
    _parse_iso_dt,
    apply_v2_filters,
    attention_boost_from_topics,
    discover_synonym_pairs,
    hot_topic_weighted_hits,
    is_chain_head,
    is_pure_ascii_short,
    jieba_dict_entries,
    jieba_dict_words,
    load_fragments_by_keys,
    merge_synonym_maps,
    rrf_fuse,
    rerank_with_decay,
    scoring_now_ts,
    stem_synonym_map,
    TRGM_FALLBACK_SCORE,
    synonym_rows,
    synonym_words,
    stamp_owner_tag,
    tag_match_sql,
    visibility_filter_sql,
    # 分词口径单源 + 确定性 tiebreaker（2026-10 ks_recall_v1，见 storage_shared 的说明）
    query_lexemes,
    tiebreak_by_key,
    tsv_lexemes,
    # 检索面长度地板（2026-10 ks_lenfloor，见 storage_shared 的说明）
    DEFAULT_MAX_CONTENT_LEN,
    content_len_clause,
    resolve_max_content_len,
)
# 查询式构造复用 Redis 侧的同一套（同义词扩展 + 拆子词的 sanitize），同 PG 侧口径。
from .shared import _expand_terms, _sanitize_terms
# 列集真相与 TTL 口径复用 PG 版同一份常量（不复制 —— 复制必漂移）。
from .pg import (
    DEFAULT_BM25_LIMIT,
    DEFAULT_CANDIDATE_COUNT,
    DEFAULT_FINAL_LIMIT,
    _ATTENTION_SCOPES,
    _ATTENTION_TTL,
    _ENTITY_COOC_TTL,
    _TOPIC_SCOPE_ALL,
    _TOPIC_SCOPES,
    _TOPIC_TTL,
    FRAGMENT_COLUMNS,
    MAINTENANCE_COLUMNS,
    # BM25 公式本身也**复用 PG 的同一个函数对象**（p2.1 B3）：打分公式复制一份
    # 必然漂移，而漂移的后果就是同序前缀对不上（实测：FTS5 内建 bm25 与它不一致）。
    bm25_score,
)

# 日志名**钉在搬家前的模块名上**：logger 名是对外可观测行为（外部 log 配置、
# caplog 过滤都按名找），搬目录不改名，否则等于悄悄改行为。
logger = logging.getLogger("keepsake.storage_sqlite")

# 有文档的默认路径：`~/.keepsake/keepsake.db`（单文件，目录自动创建）
DEFAULT_SQLITE_PATH = str(Path.home() / ".keepsake" / "keepsake.db")

# 并发写排队上限：busy_timeout 内等不到写锁就重试，重试用尽才抛错。
BUSY_TIMEOUT_MS = 5000
# 预算 = WRITE_RETRY_ATTEMPTS × busy_timeout + 退避总睡眠 ≈ 6×5s + 1.6~4.7s ≈ 34s。
# ★ 为什么从 3 次提到 6 次：实测（tests 见 test_two_processes_concurrent_write_lose_nothing）
#   两个进程抢**全新库**的建表锁时，慢的那方会在 3 次 ×(5s busy + 0.2/0.4/0.6s) ≈ 6.6s
#   内抢不到锁 ⇒ `upsert_fragment` fail-open（只 warning、返回 False、不抛）
#   ⇒ **进程退出码 0 且少行** —— 本项目最危险的「静默丢数据」形态，且跨环境偶发。
#   6 次把预算抬到 ~34s，覆盖「对方正在建全部表 + 索引」的启动期窗口。
WRITE_RETRY_ATTEMPTS = 6
# 退避底数：0.05/0.1/0.2/0.4/0.8/1.6（指数）。线性退避下两个竞争者睡眠等长、
# 永远同相位碰撞（惊群），指数 + 抖动才打散。
WRITE_RETRY_BACKOFF_S = 0.05
# `IN (...)` 的参数个数上限（SQLite 默认 SQLITE_MAX_VARIABLE_NUMBER=999），
# 留一半余量。批量读/删按此分块。
SQL_PARAM_CHUNK = 400

# 同义词发现的降噪黑名单 / 每词条上限 / 中文判据 / ASCII 短词判据：
# 2026-10 起**定义搬到了 `storage_shared`**，与 PG 侧共用同一份对象（不是副本）。
# 这里的三个名字是**别名**（不是复刻）：storage_shared 是唯一 `def`/`frozenset` 定义处，
# 外部代码与既有测试仍可 `from keepsake.storage_sqlite import _DENOISE_STOPWORDS …`。
# 判定逻辑本体见 storage_shared.discover_synonym_pairs / synonym_words。
# Redis 侧那份是 discover_synonyms 的**函数内局部变量**（历史形态，未并入共用层）。
_DENOISE_STOPWORDS = DENOISE_STOPWORDS
#: 每词条同义表上限（防 hub 式泛连）—— 同 Redis 侧 `_MAX_SYNS_PER_WORD`
MAX_SYNONYMS_PER_WORD = MAX_SYNONYMS_PER_WORD

# BLOB 列：只有它们允许 bytes；其余列收到 bytes 一律显式报错（同 PG _text_field）
_BLOB_COLUMNS = ("embed_bin", "embedding")

# 本后端独有的附加列（见模块 docstring「与 Redis / PG 的字段对齐」）
_EXTRA_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("updated", "TEXT NOT NULL DEFAULT ''"),
    ("touch_count", "TEXT NOT NULL DEFAULT '0'"),
    ("hash", "TEXT NOT NULL DEFAULT ''"),
    ("attention_score", "TEXT NOT NULL DEFAULT ''"),
    ("content_tsv", "TEXT NOT NULL DEFAULT ''"),
    ("embed_bin", "BLOB"),
    ("embedding", "BLOB"),
)
# 🔴 `supersedes` **从 _EXTRA_COLUMNS 挪进 FRAGMENT_COLUMNS**（2026-10 契约 v2）：
#    它不再是「本后端独有的附加列」，而是三后端同款的契约列 —— 留在 _EXTRA_COLUMNS
#    会与 FRAGMENT_COLUMNS 里那根**重名**，`ALL_COLUMNS` 里出现两次 ⇒ 建表语句
#    把同一根列定义两遍 ⇒ SQLite 直接报 duplicate column name。
#    （同一根列的历史值形态从裸 key 串变成 JSON 数组，由 `append_supersedes` 读时自愈。）

#: ks_fragment 全列（声明顺序 = 建表顺序 = 批量读的返回顺序）
ALL_COLUMNS: Tuple[str, ...] = FRAGMENT_COLUMNS + MAINTENANCE_COLUMNS + tuple(
    c for c, _ in _EXTRA_COLUMNS
)
#: 列名 → 列声明。**建表语句与补列语句同源生成**（只有这一份真相）——
#: 复制两遍必然漂移，而漂移的后果是老库补不上列 ⇒ `ensure_index` 直接 False。
_COLUMN_DDL: Dict[str, str] = {c: "TEXT NOT NULL DEFAULT ''"
                               for c in FRAGMENT_COLUMNS + MAINTENANCE_COLUMNS}
#: `is_latest` 默认 **'1'**（链头）而不是 ''：DEFAULT '' 会让「新增的这条到底是链头
#: 还是链身」变成靠猜，而猜错的后果是刚写的记忆检索不出来。老行 ALTER 补列时
#: SQLite 会用 DEFAULT 回填 ⇒ 存量行一律 '1'，迁移后检索面一字不变。
_COLUMN_DDL["is_latest"] = "TEXT NOT NULL DEFAULT '1'"
#: rev（2026-10 ks_memory_rev_cas）：乐观并发版本号，默认 '1' —— 存量行 ALTER
#: 补列时 SQLite 用 DEFAULT 回填 ⇒ 一律 '1' ⇒ 迁移后行为与迁移前逐字一致。
_COLUMN_DDL[REV_COLUMN] = "TEXT NOT NULL DEFAULT '1'"
_COLUMN_DDL.update(dict(_EXTRA_COLUMNS))
#: 批量读回哪几列（对齐 PG `get_fragments_batch`：全列，含维护列）
READ_COLUMNS: Tuple[str, ...] = ALL_COLUMNS

# ks_fragment 的建表语句**由 _COLUMN_DDL 生成**（与补列路径同一份声明），
# 保证「空库建全列」与「老库补缺列」永远一致。`key TEXT PRIMARY KEY` 等价 PG 的
# `key text PRIMARY KEY`（SQLite 的 TEXT 主键允许 NULL 以外的一切，唯一性由索引保证）。
_CREATE_FRAGMENT = (
    "CREATE TABLE IF NOT EXISTS ks_fragment (\n"
    + ",\n".join(
        f"    {c} {'TEXT PRIMARY KEY' if c == 'key' else _COLUMN_DDL[c]}"
        for c in ALL_COLUMNS
    )
    + "\n)"
)

#: FTS5 虚表名。**与 ks_fragment 解耦**（不是 external-content 表）——
#: SQLite 的 external-content 表要求删除时手工喂旧 token 串（`'delete'` 命令），
#: 一旦某条路径漏喂就留下不可见的僵尸行；独立虚表 `DELETE FROM ... WHERE key=?`
#: 语义直白、不可能漏。代价是 token 串存两份（content_tsv 是「真相」，虚表是索引）。
FTS_TABLE = "ks_fragment_fts"
_CREATE_FTS = (
    f"CREATE VIRTUAL TABLE IF NOT EXISTS {FTS_TABLE} USING fts5("
    # key 只作回表锚点，不进索引（UNINDEXED），与 PG 侧 tsvector 不含 key 同理。
    f"frag_key UNINDEXED, content_tok, tokenize='unicode61')"
)

# 表定义：(表名, CREATE TABLE 语句)
_DDL_TABLES: Tuple[Tuple[str, str], ...] = (
    ("ks_fragment", _CREATE_FRAGMENT),
    # 对齐 keepsake:entity_timeline:<实体> ZSET（member=碎片 key，score=时间戳）
    ("ks_entity_timeline", """
    
    CREATE TABLE IF NOT EXISTS ks_entity_timeline (
        entity   TEXT NOT NULL,
        frag_key TEXT NOT NULL,
        ts       REAL NOT NULL,
        PRIMARY KEY (entity, frag_key)
    )
    """),
    # 对齐 keepsake:entity_cooc ZSET（member="a||b"，score=共现次数）
    ("ks_entity_cooc", """
    CREATE TABLE IF NOT EXISTS ks_entity_cooc (
        pair      TEXT PRIMARY KEY,
        score     REAL NOT NULL DEFAULT 0,
        expire_ts REAL NOT NULL
    )
    """),
    # 对齐 keepsake:hot_topics{,:daily,:weekly} 三个 ZSET（scope 列区分）
    ("ks_hot_topic", """
    CREATE TABLE IF NOT EXISTS ks_hot_topic (
        scope     TEXT NOT NULL,
        topic     TEXT NOT NULL,
        score     REAL NOT NULL DEFAULT 0,
        expire_ts REAL NOT NULL,
        PRIMARY KEY (scope, topic)
    )
    """),
    # 对齐 keepsake:hot_topics:last_seen hash
    ("ks_hot_topic_seen", """
    CREATE TABLE IF NOT EXISTS ks_hot_topic_seen (
        topic     TEXT PRIMARY KEY,
        last_seen REAL NOT NULL
    )
    """),
    # 对齐 keepsake:attention{,:daily,:weekly} 三个 ZSET
    ("ks_attention", """
    CREATE TABLE IF NOT EXISTS ks_attention (
        scope     TEXT NOT NULL,
        topic     TEXT NOT NULL,
        score     REAL NOT NULL DEFAULT 0,
        expire_ts REAL NOT NULL,
        PRIMARY KEY (scope, topic)
    )
    """),
    # 对齐 keepsake:synonyms hash（term → JSON 数组）
    ("ks_synonym", """
    CREATE TABLE IF NOT EXISTS ks_synonym (
        term     TEXT PRIMARY KEY,
        synonyms TEXT NOT NULL DEFAULT '[]'
    )
    """),
    # 批 2：FTS5 虚表（与上表同源，ensure_index 的「先查后补」循环一并建）
    (FTS_TABLE, _CREATE_FTS),
    # 2026-10 ks_hit_tracking：检索命中事件（纯追加，无外键 —— 碎片归档后事件仍在）。
    # ts 存 ISO 字符串（本库既有时间列都是 TEXT，如 ks_fragment.updated）：
    # 一律 `datetime.now(timezone.utc).isoformat()` ⇒ 同一 UTC 形态、字典序 == 时序，
    # 窗口比较（`ts >= ?`）与 PG 侧 timestamptz 的语义等价，且不用引依赖。
    ("ks_hit_event", """
    CREATE TABLE IF NOT EXISTS ks_hit_event (
        key TEXT NOT NULL,
        ts  TEXT NOT NULL
    )
    """),
    # 2026-10 ks_idem：写请求幂等键登记（治「超时后重试落第二条同题条目」）。
    # owner = 归属代理（本次实际打标的 agent:<id>）⇒ A 代理的键命中不了 B 的条目。
    # created 用 TEXT 固定宽度 ISO-8601 UTC（见 core/base.idem_now_iso）——
    # TTL 判定按字典序 == 时序，与 PG 侧同口径。
    ("ks_idem_event", """
    CREATE TABLE IF NOT EXISTS ks_idem_event (
        owner    TEXT NOT NULL,
        idem_key TEXT NOT NULL,
        frag_key TEXT NOT NULL,
        created  TEXT NOT NULL,
        PRIMARY KEY (owner, idem_key)
    )
    """),
    # 2026-11 ks_tombstone：删除墓碑（删过可查证 + 复活 rev 接续）。
    # key 就是碎片的 key（内容哈希）⇒ 复活同正文时命中它，rev 从它接续。
    # agent_id = 被删那条的归属（写墓碑时用 govern.visibility.fragment_owner 解析）。
    ("ks_tombstone", """
    CREATE TABLE IF NOT EXISTS ks_tombstone (
        key        TEXT PRIMARY KEY,
        agent_id   TEXT NOT NULL DEFAULT '',
        rev        TEXT NOT NULL DEFAULT '1',
        deleted_at TEXT NOT NULL DEFAULT ''
    )
    """),
    # 2026-10 ks_agent_registry：代理注册表（身份 / 角色 / 凭据 / 上下文开关）。
    # DDL **不在这里另抄一份** —— 唯一定义处是 `govern/registry.py::KS_AGENT_DDL`
    # （它只依赖标准库，反向 import 不会成环）；两个后端建表语句复制一份必然漂，
    # 而漂的后果是「注册表在一侧永远不存在、治理在换后端时静默失效」。
    (TABLE_KS_AGENT, KS_AGENT_DDL),
    # 2026-11 ks_multi_credential：一代理多凭据（逐把作废 / 逐把看用量）。
    # 与 PG 侧同一份 DDL（定义在 `govern/registry.py`），两边不许各抄一份。
    (TABLE_CREDENTIAL, KS_CREDENTIAL_DDL),
)

_DDL_INDEXES: Tuple[Tuple[str, str], ...] = (
    # 多凭据（11-14）：哈希唯一，与 PG 侧同一条语句（定义在 registry）。
    (CRED_INDEX_NAME, CRED_INDEX_DDL),
    ("idx_ks_entity_timeline_ts",
     "CREATE INDEX IF NOT EXISTS idx_ks_entity_timeline_ts "
     "ON ks_entity_timeline (entity, ts DESC)"),
    ("idx_ks_fragment_consumed_by",
     "CREATE INDEX IF NOT EXISTS idx_ks_fragment_consumed_by "
     "ON ks_fragment (consumed_by)"),
    # ponytail: prune 按 ts 删走顺序扫（每 key 300 秒去抖，行量小），不另建 ts 索引。
    ("idx_ks_hit_event_key_ts",
     "CREATE INDEX IF NOT EXISTS idx_ks_hit_event_key_ts "
     "ON ks_hit_event (key, ts)"),
    # TTL 清理（idem_purge）按 created 删 ⇒ 一条 (created) 索引够了。
    ("idx_ks_idem_event_created",
     "CREATE INDEX IF NOT EXISTS idx_ks_idem_event_created "
     "ON ks_idem_event (created)"),
)


class _BytesFieldError(TypeError):
    """文本列收到 bytes —— 显式报错，绝不静默 str() 毁掉二进制。"""


class StorageNotReadyError(RuntimeError):
    """schema 未就绪 ⇒ 读/写路径**显式拒绝**（消息带 path 与最近一次 ensure 结果）。

    为什么不用「返回 False / 返回空」：表不存在时每条 upsert 都 `no such table`，
    逐条 warning 之后**进程照样退出码 0、库里 0 行** —— 静默丢数据，是本项目
    最危险的失败形态（实测见 docs 与 /tmp/ks_sqfl_mechanism_hold20.txt）。
    抛错后调用方至少能拿到非零退出码 + 明确的库路径，而不是「看起来成功」。
    """


def _text_value(value: Any, field: str) -> str:
    """列值 → str。bytes/bytearray **显式报错**（同 PG `_text_field`）。

    为什么不让 bytes 混进 TEXT 列：`str(b'\\xcd\\xbc')` 出来的是 `"b'\\xcd\\xbc'"`，
    读回再写就是第二次损坏 —— 与 Redis 侧 `embed_bin` 被解码成乱码是同一类事故。
    二进制只能走 BLOB 列（`embed_bin` / `embedding`）。
    """
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        raise _BytesFieldError(
            f"storage_sqlite: 列 {field!r} 收到二进制（{type(value).__name__}）。"
            f"二进制字段只能写 BLOB 列 {_BLOB_COLUMNS}；文本列收到 bytes 说明上游漏了"
            f"解码，静默 str() 会把它毁成 \"b'...'\" 字面量。"
        )
    return value if isinstance(value, str) else str(value)


def _blob_value(value: Any) -> Optional[bytes]:
    """BLOB 列值 → bytes | None（str 走 UTF-8 编码，bytes 原样）。"""
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8")
    return bytes(value)


def _as_text(value: Any) -> str:
    """任意标量 → str（局部更新用；**不做** bytes 报错 —— 上层语义见调用点）。"""
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return value if isinstance(value, str) else str(value)


def _chunks(seq: List[Any], size: int = SQL_PARAM_CHUNK) -> Iterator[List[Any]]:
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


#: 纯 ASCII 短词判据 —— **别名**，真身在 storage_shared（与 PG 共用一份）。
#: 保留私有名是为了不打乱既有 import（tests/test_storage_sqlite.py 直接 import 它）。
_is_pure_ascii_short = is_pure_ascii_short


def _sha12(text: str) -> str:
    """内容 hash 前 12 位 —— 与 Redis/PG 的 key 算法逐字同一套。"""
    return hashlib.sha256(text.encode()).hexdigest()[:12]


#: unicode61 的词元口径 = `\w+`（含下划线，ASCII 大小写由 unicode61 折叠）。
#: 2026-10 ks_recall_v1：这个词元口径改为与 PG 侧共用 `storage_shared.LEXEME_RE`
#: （同一个函数对象）—— 两个后端的「词」从此有同一个定义。
_WORD_RE = storage_shared.LEXEME_RE


def _tsv_lexemes(text: str) -> List[str]:
    """文本 → **词元**列表（按 unicode61 的口径切开；纯标点/空白自然消失）。

    🔴 为什么要多切一刀：jieba 会吐出带连字符/点号的整块（如 `needs-attention`）。
    FTS5 的 `unicode61` 会把它索引成**两个** token（needs / attention），PG 的
    `to_tsvector('simple', …)` 同样 ⇒ 但 `content_tsv` 里仍是一个空格分隔的「词」，
    于是「按空格数长度」与「按词元数长度」算出来的 doclen / avgdl 会漂。
    这里统一成 unicode61 词元（等价于 PG 的 lexeme），FTS5 索引内容**逐字不变**
    （unicode61 本来就是这么切的），但 Python 侧与 SQL 侧的计数口径对齐了。
    """
    return _WORD_RE.findall(text or "")


def _tok_string(text: str, stem: bool = True) -> str:
    """文本 → FTS5 可索引的**空格分隔 token 串**（jieba 切词，与 PG 同路）。

    🔴 为什么必须切：FTS5 的 `unicode61` 分词器按「非字母数字」切，
    一整串中文会被当成**一个** token ⇒ 查「流程」永远命中不了「部署流程」。
    预切 + 空格分隔后，unicode61 把空格当天然边界，索引/查询两侧口径一致。

    🔴 为什么不用 trigram 分词器：它有 3 字下限，中文里 2 字词（网关/备份）
    占大头 ⇒ 查 2 字恒 0 命中。任务书明写「不要 trigram」。

    2026-10 ks_recall_v1：函数体改为直接复用 `storage_shared.tsv_lexemes`
    （PG 侧 `_tsv_tokens` 用的同一个函数对象）⇒ 入库侧与查询侧共用一份分词实现，
    词典缺失时统一 WARNING，不静默退回另一套分词。
    """
    return " ".join(tsv_lexemes(text, stem=stem))


def _fts_match_expr(terms: List[str]) -> str:
    """查询词 → FTS5 MATCH 表达式（每个词用双引号包住，OR 连接）。

    为什么逐词加引号：FTS5 查询式里裸词含 `-` `.` `:` 等会被当语法（NEAR/`-` 排除），
    一个特殊符号就**整条查询报错** → 静默 0 召回（本项目最典型的静默失败形态）。
    引号内按字面量匹配，双引号本身按 FTS5 规则写两遍转义。
    """
    parts = ['"' + t.replace('"', '""') + '"' for t in terms if t]
    return " OR ".join(parts)


# `INSERT ... ON CONFLICT(key) DO UPDATE`（SQLite ≥3.24 内建 upsert，无外部依赖）。
# 列集是模块常量 ⇒ 语句拼一次即可。
_UPSERT_SQL = (
    f"INSERT INTO ks_fragment ({', '.join(ALL_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in ALL_COLUMNS)}) "
    "ON CONFLICT(key) DO UPDATE SET "
    + ", ".join(f"{c}=excluded.{c}" for c in ALL_COLUMNS if c != "key")
)


class SqliteStorage(StorageBase):
    """SQLite 存储后端（嵌入式单文件）。

    与另两个后端的**失败姿态**刻意一致：写/删路径出错记日志并返回 falsy
    （沿用 Redis 历史契约），但**留桩方法显式抛 NotImplementedError**，
    检索类绝不静默返回空列表。

    🔴 **唯一的例外是 schema 未就绪**（p1.2）：此时抛 `StorageNotReadyError`
    而不是 fail-open。理由：表不存在时 fail-open 的形态是「每条 upsert 打一行
    `no such table` warning，进程退出码仍是 0、库里 0 行」—— fail-open 在这里
    等于**静默丢数据**，比抛错坏得多。逐条级错误（锁竞争、单条脏值）仍然
    fail-open + 汇总告警，与 PG/Redis 同口径。
    """

    #: 本后端**支持** rev CAS（真实现：BEGIN IMMEDIATE + 同事务比对，见 `cas_update`）。
    supports_rev_cas = True

    #: 本后端**支持**幂等键（真实现：`ks_idem_event` 登记表，见 `idem_lookup`）。
    supports_idempotency = True

    #: 本后端**留删除墓碑**（2026-11 ks_tombstone）：删一条 ⇒ 同事务写一行
    #: `ks_tombstone`（key / 归属 / 删除时的 rev / 删除时刻）。
    supports_tombstone = True

    #: 检索面长度地板的**类级默认**（2026-10 ks_lenfloor）—— 缺省 5000。
    #: 实例值见 `self._max_content_len`（构造参数 `max_content_len` 覆盖它）。
    MAX_CONTENT_LEN = DEFAULT_MAX_CONTENT_LEN
    #: 类级兜底：`__new__` 造裸实例（不跑 `__init__`）时也能取到地板值。
    _max_content_len = MAX_CONTENT_LEN

    # ---- 检索后处理：与 Redis / PG **同一个函数对象**（三后端一份实现）----
    _rrf_fuse = rrf_fuse
    _apply_v2_filters = apply_v2_filters
    _rerank_with_decay = rerank_with_decay
    _load_fragments_by_keys = load_fragments_by_keys

    def __init__(
        self,
        path: str = "",
        agent_id: str = "",
        is_primary: bool = False,
        embedder: Optional[Any] = None,
        embed_dim: int = 1536,
        busy_timeout_ms: int = BUSY_TIMEOUT_MS,
        # ---- 检索参数（键名/默认值与 PG 版逐字同源，值全部来自配置）----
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
        # ---- 同义词发现阈值（键名/默认值与 RedisStorage.__init__ 逐字同源）----
        synonym_min_word_freq: int = 10,
        synonym_jaccard_threshold: float = 0.5,
        synonym_min_co_occurrence: int = 3,
        synonym_scan_batch: int = 500,
        # 2026-10 ks_recall_v1：只读连接（评测器用）——`file:...?mode=ro` URI，
        # 让「评测绝不写库」由**数据库本身**兜底，而不是靠调用方自觉不调写方法。
        readonly: bool = False,
        **_: Any,
    ):
        self._path = str(path or DEFAULT_SQLITE_PATH)
        self._readonly = bool(readonly)
        self._agent_id = agent_id
        self._is_primary = bool(is_primary)
        # ---- embedding 写开关（判据与 Redis/PG 两侧逐字同一套）----
        self._embed_enabled = True
        self._embedder = embedder
        if embedder is not None:
            # 用 _registered 判定（不要用 `dimension == 0` —— 0 是哨兵但语义是
            # 「未登记」，靠 _registered 显式判断最稳）
            if not getattr(embedder, "_registered", True):
                logger.error(
                    "storage_sqlite: embedder %r is unregistered (dimension=0 sentinel). "
                    "EMBEDDING DISABLED — vector writes will be skipped. Add the "
                    "model to src/keepsake/embedder.py:_MODEL_DIMENSIONS.",
                    getattr(embedder, "_model", "<unknown>"),
                )
                self._embed_enabled = False
            else:
                # embedder 在场时以它的真实维度为准（调用方可能漏传 embed_dim）
                embed_dim = int(getattr(embedder, "dimension", embed_dim) or embed_dim)
        self._embed_dim = int(embed_dim)
        self._busy_timeout_ms = int(busy_timeout_ms)
        # ---- 检索参数（与 PG 同名同义：共用重排按这些键取值，一个都不能少）----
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
        self._attention_boost_max = float(attention_boost_max)
        self._attention_base_increment = float(attention_base_increment)
        self._attention_emotion_factor = float(attention_emotion_factor)
        self._hot_topic_decay_half_days = int(hot_topic_decay_half_days)
        # ---- 同义词发现阈值（批 3；不写死魔数，全部可由配置覆盖）----
        # 2026-10 ks_sqlite_p3_1：`storage.storage_from_config` 的 sqlite 分支已补上
        # 这 3 个 kwarg（cfg 顶层键，键名/默认值与 RedisStorage.__init__ 同源），
        # 缺口已闭合 —— 经配置装配与直连构造取到的是同一套阈值。
        self._synonym_min_word_freq = int(synonym_min_word_freq)
        self._synonym_jaccard_threshold = float(synonym_jaccard_threshold)
        self._synonym_min_co_occurrence = int(synonym_min_co_occurrence)
        self._synonym_scan_batch = max(1, int(synonym_scan_batch))
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        # 最近一次 ensure_index 的结果（进异常消息 ⇒ 「未就绪」可定位，不用猜）
        self._last_ensure_ok: Optional[bool] = None
        self._last_ensure_error: Optional[str] = None
        # 最近一次 upsert_fragment 的失败原因（批量写的汇总告警要「原因分类」，
        # 而 upsert 本身是 fail-open 不抛 ⇒ 只能就地留痕）
        self._last_upsert_error: Optional[str] = None

    def _has_embedder(self) -> bool:
        """能否写向量（判据与 RedisStorage._has_embedder 一致）。"""
        return (
            self._embed_enabled
            and self._embedder is not None
            and hasattr(self._embedder, "get_embedding")
        )

    def _text_to_blob(self, text: str) -> Optional[bytes]:
        """文本 → float32 二进制 blob（小端，与 Redis 侧 `struct.pack` 同格式）。

        🔴 与 Redis 侧唯一差别：没有 `embed_cache` 往返（那依赖 Redis 缓存键），
        本地后端直接调 embedder —— 少一次网络往返，无功能差异。
        本批还没有向量**读取**方（第 3 批接 sqlite-vec），但写入必须先在：
        否则切到 sqlite 后端的历史记忆全部无向量，要回头补全量 backfill。
        """
        if not self._has_embedder():
            return None
        vec = self._embedder.get_embedding(text)
        if not vec:
            return None
        return struct.pack(f"{len(vec)}f", *vec)

    # ------------------------------------------------------------------
    # 连接管理
    # ------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        """建（并缓存）连接。`:memory:` 只对**本进程本连接**成立，故不缓存复用之外的东西。

        WAL + busy_timeout 是并发正确性的两个前提，每次建连都设一遍
        （WAL 是**文件级**属性但只在建连时生效一次，busy_timeout 是连接级）。

        🔴 `readonly=True`（2026-10 ks_recall_v1，评测器用）：走 `file:…?mode=ro`
        URI，**由 SQLite 自己**拒掉一切写语句 —— 「评测不污染记忆库」不再依赖
        调用方自觉。只读连接不能切 journal_mode（WAL 写文件头），故跳过该 PRAGMA。
        """
        if self._readonly:
            if self._path == ":memory:":
                raise ValueError("storage_sqlite: readonly=True 不支持 :memory:（无库可读）")
            conn = sqlite3.connect(
                f"file:{Path(self._path).expanduser().as_posix()}?mode=ro",
                uri=True, timeout=self._busy_timeout_ms / 1000.0,
                check_same_thread=False, isolation_level=None,
            )
            conn.execute(f"PRAGMA busy_timeout={int(self._busy_timeout_ms)}")
            return conn
        if self._path != ":memory:":
            Path(self._path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            self._path, timeout=self._busy_timeout_ms / 1000.0,
            check_same_thread=False, isolation_level=None,   # 自己管事务 ⇒ 显式 BEGIN IMMEDIATE
        )
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA busy_timeout={int(self._busy_timeout_ms)}")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _db(self) -> sqlite3.Connection:
        """取连接（可重复调用）。断了就重连一次。"""
        with self._lock:
            if self._conn is None:
                self._conn = self._connect()
                logger.info("storage_sqlite: connected to %s", self._path)
            return self._conn

    def health_check(self) -> bool:
        """后端中立存活探针：`SELECT 1`。"""
        try:
            with self._lock:
                self._db().execute("SELECT 1").fetchone()
            return True
        except Exception as e:      # noqa: BLE001 — 探针不许抛
            logger.warning("storage_sqlite: health_check failed: %s: %s", type(e).__name__, e)
            return False

    def close(self) -> None:
        """关连接，可重复调用。"""
        with self._lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception as e:  # noqa: BLE001
                logger.warning("storage_sqlite: close failed: %s", e)

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Cursor]:
        """写事务：`BEGIN IMMEDIATE` + busy_timeout 排队 + 有限重试。

        为什么是 IMMEDIATE：默认的 deferred 事务读到「写」时才申请写锁，
        两个事务都先读后写就会**锁升级互等** ⇒ `database is locked` 且 busy_timeout
        救不了。IMMEDIATE 开口就拿写锁，失败时立刻重试即可。

        重试只包住**拿写锁**这一步（`BEGIN`），不包事务体 —— 事务体重跑等于把
        上半截副作用再执行一遍。重试用尽 → 向上抛（调用点各自决定 fail-open 还是报错）。

        ★ 守卫放这里（而不是每个写方法各写一遍）：所有写路径都经过 `_write()`，
        一处守卫覆盖 store/upsert/删/改/反馈全部入口 —— 漏一个就是一个静默丢数据的洞。

        🔴 **p1.3：整个事务体（BEGIN → 语句 → COMMIT/ROLLBACK）都在 `self._lock` 内**
        —— 原来锁只在 `_begin_immediate()` 里持有/释放、事务体在锁外，于是同一实例
        的两个线程会共用一条 `check_same_thread=False` 的连接各开各的事务：
        后开的那个直接 `cannot start a transaction within a transaction`，
        先开的那个会被另一个线程的 COMMIT 提前提交（**静默丢数据**）。
        跨进程语义不变：WAL 照旧、`busy_timeout` 照旧 —— 进程内串行、跨进程仍排队。
        代价：同进程读写**粗粒度互斥**（写事务期间读要排队），单进程吞吐换正确性。
        ponytail: 单连接一把锁。要放开读并发就另开 `file:...?mode=ro` 只读连接。
        """
        self._require_ready("写路径")
        with self._lock:
            conn = self._begin_immediate()
            cur = conn.cursor()
            try:
                yield cur
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            try:
                conn.execute("COMMIT")
            except sqlite3.OperationalError as e:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise sqlite3.OperationalError(
                    f"storage_sqlite: COMMIT 失败（并发写被挤掉）: {e}"
                ) from e

    def _begin_immediate(self) -> sqlite3.Connection:
        """拿写锁（带重试 + 指数退避抖动），返回已开启事务的连接。"""
        last: Optional[Exception] = None
        for attempt in range(1, WRITE_RETRY_ATTEMPTS + 1):
            with self._lock:
                conn = self._db()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    return conn
                except sqlite3.OperationalError as e:
                    msg = str(e)
                    if "locked" not in msg and "busy" not in msg:
                        raise
                    last = e
                    logger.warning(
                        "storage_sqlite: 写锁被占用，第 %d/%d 次重试（%s）",
                        attempt, WRITE_RETRY_ATTEMPTS, e,
                    )
            # 抖动：多个竞争者等长睡眠会同相位碰撞（惊群），乘 0.5~1.5 打散
            time.sleep(WRITE_RETRY_BACKOFF_S * (2 ** (attempt - 1)) * (0.5 + random.random()))
        raise sqlite3.OperationalError(
            f"storage_sqlite: 取写锁重试 {WRITE_RETRY_ATTEMPTS} 次仍失败: {last}"
        ) from last

    # ------------------------------------------------------------------
    # schema 自愈
    # ------------------------------------------------------------------

    @staticmethod
    def _table_columns(cur: sqlite3.Cursor, table: str) -> set:
        """`PRAGMA table_info` → 列名集合（先查后补的依据）。"""
        return {r[1] for r in cur.execute(f"PRAGMA table_info({table})")}

    def ensure_index(self) -> bool:
        """幂等建表 + 补列。**成功 True / 失败 False**（接口约定）。

        两条路径都必须过：
          * 空库 —— 建表语句**已含全部列**，`IF NOT EXISTS` 一次成功
          * 老库 —— `PRAGMA table_info` 核对后只发**确实缺**的 `ALTER TABLE ADD COLUMN`

        🔴 与 PG 版的差别：这里**不**做「进程内一次性记忆」。SQLite 的健康路径
        只是几条 `PRAGMA table_info`（只读、不拿 schema 锁），自愈窗口内成本可忽略；
        记忆反而会让「别的进程刚补的列」在本进程里看不见。
        """
        try:
            with self._lock:
                conn = self._db()
                cur = conn.cursor()
                for name, ddl in _DDL_TABLES:
                    if name in self._table_columns(cur, name):
                        continue
                    cur.execute(ddl)          # 建表即含全部列 ⇒ 不与下面的 ALTER 撞车
                # 先查后补：只补真缺的列（SQLite 的 ADD COLUMN 要求新列有默认值）
                added: List[str] = []
                have = self._table_columns(cur, "ks_fragment")
                for col in ALL_COLUMNS:
                    if col == "key" or col in have:
                        continue
                    cur.execute(f"ALTER TABLE ks_fragment ADD COLUMN {col} {_COLUMN_DDL[col]}")
                    added.append(col)
                # 🔴 索引必须在补列**之后**建：老库上 consumed_by 列可能还没有，
                #    先建索引就是 `no such column: consumed_by` ⇒ ensure_index False。
                for _, ddl in _DDL_INDEXES:
                    cur.execute(ddl)
                # 🔴 FTS 自愈（批 2）：批 1 建的库**有数据但索引是空的**
                #    （虚表当时才建/才补）。行数不一致就全量重建一次。
                #    判据用「计数」而不是「是否存在」—— 空索引与满索引长得一样，
                #    只有计数能区分；重建是幂等的（DELETE + 逐行重插）。
                n_frag = cur.execute("SELECT COUNT(*) FROM ks_fragment").fetchone()[0]
                n_fts = cur.execute(f"SELECT COUNT(*) FROM {FTS_TABLE}").fetchone()[0]
                rebuilt = 0
                if n_frag != n_fts:
                    rebuilt = self._fts_rebuild(cur)
            if added:
                logger.info("storage_sqlite: ks_fragment 补列 %d 个: %s", len(added), added)
            if rebuilt:
                logger.info("storage_sqlite: FTS 索引重建 %d 行（批 1 老库补索引）", rebuilt)
            logger.info("storage_sqlite: schema ready on %s", self._path)
            self._last_ensure_ok, self._last_ensure_error = True, None
            return True
        except Exception as e:      # noqa: BLE001 — 接口约定：失败返回 False
            logger.error("storage_sqlite: ensure_index 失败: %s: %s", type(e).__name__, e)
            self._last_ensure_ok = False
            self._last_ensure_error = f"{type(e).__name__}: {e}"
            return False

    def _schema_ready(self) -> Tuple[bool, Optional[str]]:
        """`ks_fragment` 是否已具备**全部列** + FTS 虚表 + 墓碑表是否在（读写路径的前提）。

        只发 `PRAGMA table_info` / 查 `sqlite_master`（只读、不拿 schema 锁、不发 DDL），
        健康路径成本可忽略。表不存在 ⇒ 返回空集合 ⇒ 判为未就绪。
        **探测本身出错也判未就绪**（不是就绪）。返回 (是否就绪, 探测失败时的原因)。

        🔴 **墓碑表也在就绪判据里**（2026-11 ks_tombstone）：老库（本次上线前建的）
           没有 `ks_tombstone` ⇒ 判未就绪 ⇒ `_require_ready` 补跑一次
           `ensure_index()` 把表补上 ⇒ **删路径不会因为「表不存在」而删无痕**
           （表缺失时留碑会失败 ⇒ 整个删事务回滚 ⇒ 宁可删不掉）。
        """
        try:
            with self._lock:
                cur = self._db().cursor()
                have = self._table_columns(cur, "ks_fragment")
                has_fts = cur.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (FTS_TABLE,),
                ).fetchone() is not None
                has_tomb = cur.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (TOMBSTONE_TABLE,),
                ).fetchone() is not None
        except Exception as e:      # noqa: BLE001 — 探测失败即「未就绪」，绝不当作就绪
            return False, f"{type(e).__name__}: {e}"
        if not set(ALL_COLUMNS) <= have:
            return False, "ks_fragment 缺列: " + ",".join(sorted(set(ALL_COLUMNS) - have))
        if not has_fts:
            return False, f"{FTS_TABLE} 虚表不存在（FTS5 索引未就绪）"
        if not has_tomb:
            return False, f"{TOMBSTONE_TABLE} 表不存在（删除留痕未就绪）"
        return True, None

    def _require_ready(self, op: str) -> None:
        """读写路径入口守卫：schema 未就绪 ⇒ **补跑一次** `ensure_index()`，仍不就绪就抛。

        为什么要守卫：表不存在时每条 upsert 都会 `no such table`，逐条 warning 之后
        进程**照样退出码 0、库里 0 行** —— 这就是「静默丢数据」，必须消除。

        为什么允许补跑（而不是一次 ensure 失败就抛）：WAL 下「另一进程正在建表」
        是**可重试的竞争**（`ensure_index` 自带 busy_timeout 排队），此时显式拒绝会
        把「对方 3s 后就建好了」误判成永久故障。补跑一次仍不就绪 ⇒ 才判定为真故障。
        """
        ready, why = self._schema_ready()
        if not ready and self._readonly:
            # 只读连接**不许**补建 schema（那要发 DDL）——评测绝不允许写库。
            raise StorageNotReadyError(
                f"storage_sqlite: {op} 被拒绝 —— 只读连接（readonly=True）下 schema 未就绪"
                f"（path={self._path}；{why or '未知'}）。只读连接不会补建 schema。"
            )
        if not ready and self.ensure_index():
            ready, why = self._schema_ready()
        if not ready:
            raise StorageNotReadyError(
                f"storage_sqlite: {op} 被拒绝 —— schema 未就绪（path={self._path}；"
                f"补跑后仍不就绪：{why or '未知'}；最近一次 ensure_index()="
                f"{self._last_ensure_ok!r} err={self._last_ensure_error}）。"
                f"不做逐条写入 —— 那只会得到「进程退出码 0 + 库里 0 行」的静默丢数据。"
            )

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------

    @staticmethod
    def _fragment_key_for(text: str) -> str:
        """碎片 key —— 与 Redis/PG store() 同一套算法（sha256 前 12 位）。"""
        return f"memory:frag:{_sha12(text)}"

    def _agent_tags(self, tags: str, owner_agent_id: str = "") -> str:
        """注入 `agent:<id>` 标签（与 Redis/PG 同一套规则：旧的 agent: 全替换）。

        `owner_agent_id` 非空 ⇒ 归属是**这次调用方**（MCP 凭据反查），
        空 ⇒ 落进程默认身份（`self._agent_id`）。
        """
        return stamp_owner_tag(tags, str(owner_agent_id or "").strip() or self._agent_id)

    def upsert_fragment(self, fields: Dict[str, Any]) -> bool:
        """按给定字段**原样**写一条碎片（迁移专用，幂等）。

        与 `store()` 的区别：这里**用调用方给的 key**（`store()` 按内容 hash 造 key、
        遇同内容另起 `:<epoch>` 新键）；`ON CONFLICT DO UPDATE` 只覆盖传入的列，
        未提供的列保持原值不被清空。
        """
        key = fields.get("key")
        if not key:
            logger.warning("storage_sqlite: upsert_fragment 缺 key，跳过")
            self._last_upsert_error = "缺 key"
            return False
        self._last_upsert_error = None
        row: Dict[str, Any] = {}
        for col in ALL_COLUMNS:
            if col == "key":
                continue
            if col not in fields:
                continue
            row[col] = (_blob_value(fields[col]) if col in _BLOB_COLUMNS
                        else _text_value(fields[col], col))
        # 🔴 迁移/批量写（`write_fragments_batch` → 本方法）拿来的行往往**没有
        # entities 字段**（Redis hash / 导出 json 都可能缺），而 `store()` 是用
        # `extract_entities(content)` 落实体的 —— 两条写路径口径不一致 ⇒ 同一份
        # 语料经 PG 侧 store() 入库有 entities、经这里入库没有 ⇒ 检索返回的字段
        # 集合少一项（p2.1 B2）。这里补齐：**调用方给了就以调用方为准，没给才推导**。
        if not row.get("entities") and row.get("content"):
            ents = extract_entities(row["content"])
            if ents:
                row["entities"] = ",".join(ents)
        params: List[Any] = [str(key)]
        for col in ALL_COLUMNS:
            if col == "key":
                continue
            params.append(row.get(col, None if col in _BLOB_COLUMNS else ""))
        try:
            with self._write() as cur:
                cur.execute(_UPSERT_SQL, params)
                # FTS 索引：按**主表落库后的实际值**建（upsert 可能只覆盖部分列，
                # 用 fields 里的值会漏掉未传的 content/entities/tags）。
                row = cur.execute(
                    "SELECT content, COALESCE(entities,''), COALESCE(tags,'') "
                    "FROM ks_fragment WHERE key = ?", (str(key),),
                ).fetchone()
                if row is not None:
                    cur.execute(
                        "UPDATE ks_fragment SET content_tsv = ? WHERE key = ?",
                        (self._fts_tokens(*row), str(key)),
                    )
                    self._fts_write(cur, str(key), self._fts_tokens(*row))
            return True
        except (_BytesFieldError, StorageNotReadyError):
            raise
        except Exception as e:      # noqa: BLE001
            logger.warning("storage_sqlite: upsert_fragment(%s) failed: %s", key, e)
            self._last_upsert_error = f"{type(e).__name__}: {e}"
            return False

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
        """写入碎片。字段/去重/版本化/热词语义与 RedisStorage.store、PgStorage.store 一致。

        `applicability` 是契约 v2 的可选入参（默认空串 = 老调用方逐字不受影响）。

        `owner_agent_id` 非空 ⇒ 归属章盖成它（凭据反查出的调用方），
        空 ⇒ 落进程默认身份（`self._agent_id`）。
        """
        # 情绪分析（除非明确传入）
        if sentiment_score is None or sentiment_label is None:
            intensity, label = analyze_emotion(text)
        else:
            intensity, label = sentiment_score, sentiment_label

        keywords = extract_keywords(text, max_keywords=5)
        final_tags = self._agent_tags(tags, owner_agent_id)
        entities = extract_entities(text)
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        content_hash = _sha12(text)
        key = f"memory:frag:{content_hash}"

        try:
            with self._write() as cur:
                # 去重：同内容已存在 → 保留 feedback_score + 旧版标失效 + 新版独立 key
                # 2026-10 ks_retrieval_v3：链头判重（Hy-Memory `_retrieval/dedup.py` 移植）。
                # 同 key 命中行时，**只在它是链头**（is_latest≠'0'）才走版本化；
                # 链身是被 supersede 顶掉的旧条，由当前链头代表 ⇒ 不动它，
                # 直接走独立 key。复本保留确定性 = 最早 created 者为链头代表
                # （同 key 唯一 ⇒ 行本身已是最早链头）。is_latest 列缺时按链头处理
                # （与 PG `CHAIN_HEAD_SQL` 的 `COALESCE` 同款纪律）。
                row = cur.execute(
                    "SELECT feedback_score, is_latest FROM ks_fragment WHERE key = ?", (key,)
                ).fetchone()
                existing_feedback = (row[0] if row and row[0] else "0") or "0"
                if row is not None:
                    row_is_latest = row[1] if len(row) >= 2 else None
                    if is_chain_head(row_is_latest):
                        # 链头复本：版本化 → 旧条标归档、新条独立 key
                        cur.execute(
                            "UPDATE ks_fragment SET valid_until = ?, is_archived = '1' WHERE key = ?",
                            (now_iso, key),
                        )
                    # 链身（is_latest='0'）⇒ 不动它，新写入照样要独立 key（主键唯一约束）
                    key = f"{key}:{int(time.time())}"
                # 🔴 **复活语义**（2026-11 ks_tombstone）：行不在但**墓碑在**
                #    ⇒ 「同正文重 add 复活已删条目」⇒ 新行 rev **从墓碑接续**
                #    （不再归 1 —— 版本历史不断裂），并**消费掉**这条墓碑。
                #    无墓碑 ⇒ 下面逐字不变（rev 走列默认值 '1'）。
                revive_rev = ""
                if row is None:
                    tomb = cur.execute(
                        "SELECT COALESCE(rev, '1') FROM ks_tombstone WHERE key = ?",
                        (key,),
                    ).fetchone()
                    if tomb is not None:
                        revive_rev = next_rev(tomb[0])
                        cur.execute("DELETE FROM ks_tombstone WHERE key = ?", (key,))
                rev_col = ", rev" if revive_rev else ""
                rev_ph = ", ?" if revive_rev else ""
                rev_upd = ", rev=excluded.rev" if revive_rev else ""
                entities_str = ",".join(entities) if entities else ""
                # 批 2：分词文本与 FTS 索引**同一个写事务**、且在主表之后
                # —— 任一步抛错都整体 ROLLBACK，绝不出现「主表有行、索引没有」。
                tokens = self._fts_tokens(text, entities_str, final_tags)
                cur.execute(
                    f"""
                    INSERT INTO ks_fragment (
                        key, content, tags, category, source, created, updated, hash,
                        sentiment_score, sentiment_label, feedback_score,
                        entities, fragment_type, embed_bin, content_tsv,
                        applicability{rev_col}
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?{rev_ph})
                    ON CONFLICT(key) DO UPDATE SET
                        content=excluded.content, tags=excluded.tags,
                        category=excluded.category, source=excluded.source,
                        created=excluded.created, updated=excluded.updated,
                        hash=excluded.hash,
                        sentiment_score=excluded.sentiment_score,
                        sentiment_label=excluded.sentiment_label,
                        feedback_score=excluded.feedback_score,
                        entities=excluded.entities, fragment_type=excluded.fragment_type,
                        embed_bin=COALESCE(excluded.embed_bin, ks_fragment.embed_bin),
                        content_tsv=excluded.content_tsv,
                        applicability=excluded.applicability{rev_upd}
                    """,
                    (key, text, final_tags, category, source, now_iso, now_iso,
                     content_hash, str(intensity), label, existing_feedback,
                     entities_str, fragment_type, self._text_to_blob(text), tokens,
                     (applicability or "").strip(), *([revive_rev] if revive_rev else [])),
                )
                self._fts_write(cur, key, tokens)
                self._record_attention(cur, keywords, intensity, now_ts=now.timestamp())
                if entities:
                    self._record_entity_cooc(cur, entities, now_ts=now.timestamp())
                    ts = now.timestamp()
                    cur.executemany(
                        "INSERT INTO ks_entity_timeline (entity, frag_key, ts) VALUES (?,?,?) "
                        "ON CONFLICT(entity, frag_key) DO UPDATE SET ts=excluded.ts",
                        [(ent, key, ts) for ent in entities],
                    )
                self._record_topics(cur, keywords, label, now_ts=now.timestamp())
            return True
        except StorageNotReadyError:
            raise
        except Exception as e:      # noqa: BLE001
            logger.warning("storage_sqlite: store error: %s", e)
            return False

    # ------------------------------------------------------------------
    # FTS5 索引维护（批 2）
    # ------------------------------------------------------------------

    @staticmethod
    def _fts_tokens(content: str, entities: str, tags: str) -> str:
        """分词文本 = content 的 jieba 词 + entities/tags 的 jieba 词。

        与 PG 侧 `content_tsv = A(content) || B(entities + tags)` **同一召回面**：
        正文、实体、标签三路都进索引（对应 Redis 的 `@content|@entities|@tags`）。

        🔴 2026-10 ks_en_stem：**标签流不进词干化**（`stem=False`）—— 标签是
        「精确逗号边界」判据，词干化会破坏它（见 PG 侧 `tsv_expr_params` 的注释）。
        正文与实体是内容词，与 PG 侧同路词干化 ⇒ 两后端索引逐字同形。
        """
        return " ".join(x for x in (_tok_string(content or ""),
                                    _tok_string(entities or ""),
                                    _tok_string(tags or "", stem=False)) if x)

    def _fts_write(self, cur: sqlite3.Cursor, key: str, tokens: str) -> None:
        """FTS 行 upsert（先删后插 —— FTS5 没有 ON CONFLICT）。"""
        cur.execute(f"DELETE FROM {FTS_TABLE} WHERE frag_key = ?", (key,))
        if tokens:
            cur.execute(
                f"INSERT INTO {FTS_TABLE} (frag_key, content_tok) VALUES (?,?)",
                (key, tokens),
            )

    def _fts_delete(self, cur: sqlite3.Cursor, key: str) -> None:
        cur.execute(f"DELETE FROM {FTS_TABLE} WHERE frag_key = ?", (key,))

    def _fts_rebuild(self, cur: sqlite3.Cursor) -> int:
        """**全量重建** FTS（老库首次补索引 / 自愈用）。

        🔴 为什么需要：批 1 建的库已有数据但没有 FTS 表，补建虚表后索引是空的
        ⇒ 检索恒 0 命中，而「表在、查询正常执行、结果永远为空」正是最危险的
        静默失败形态。`ensure_index()` 用「行数不一致就重建」这条幂等判据兜住。
        """
        cur.execute(f"DELETE FROM {FTS_TABLE}")
        rows = cur.execute(
            "SELECT key, content, COALESCE(entities,''), COALESCE(tags,'') FROM ks_fragment"
        ).fetchall()
        for key, content, entities, tags in rows:
            self._fts_write(cur, key, self._fts_tokens(content, entities, tags))
        return len(rows)

    def _upsert_scores(self, cur: sqlite3.Cursor, table: str, key_cols: Tuple[str, ...],
                       rows: List[tuple]) -> None:
        """分数累加的 upsert（score 相加、expire_ts 覆盖）—— 对齐 PG 的 DO UPDATE。"""
        if not rows:
            return
        cols = key_cols + ("score", "expire_ts")
        placeholders = ", ".join("?" for _ in cols)
        updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c not in key_cols)
        cur.executemany(
            f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT({', '.join(key_cols)}) DO UPDATE SET {updates}",
            rows,
        )

    def _record_attention(self, cur: sqlite3.Cursor, keywords: List[str],
                          intensity: float, now_ts: float) -> None:
        """注意力累加（对齐 attention.record_attention 的公式与三档 TTL）。"""
        increment = self._attention_base_increment + intensity * self._attention_emotion_factor
        rows = [
            (scope, kw.lower().strip(), increment, now_ts + _ATTENTION_TTL.get(scope, 86400))
            for kw in keywords
            for scope in _ATTENTION_SCOPES
            if len(kw.lower().strip()) >= 2
        ]
        self._upsert_scores(cur, "ks_attention", ("scope", "topic"), rows)

    def _record_entity_cooc(self, cur: sqlite3.Cursor, entities: List[str],
                            now_ts: float) -> None:
        """实体共现对累加（对齐 Redis `_record_entity_cooccurrence`）。"""
        if len(entities) < 2:
            return
        ents = sorted(e.lower().strip() for e in entities if e.strip())
        expire_ts = now_ts + _ENTITY_COOC_TTL
        rows = [(f"{ents[i]}||{ents[j]}", 1.0, expire_ts)
                for i in range(len(ents)) for j in range(i + 1, len(ents))]
        self._upsert_scores(cur, "ks_entity_cooc", ("pair",), rows)

    def _record_topics(self, cur: sqlite3.Cursor, keywords: List[str],
                       sentiment_label: str, now_ts: float) -> None:
        """热词累加（对齐 Redis `_record_topics` 的情感权重与三榜 TTL）。"""
        if not keywords:
            return
        sentiment_weight = {"positive": 1.5, "negative": 1.3}.get(sentiment_label, 1.0)
        rows = [(scope, kw, sentiment_weight, now_ts + _TOPIC_TTL[scope])
                for kw in keywords for scope in _TOPIC_SCOPES]
        self._upsert_scores(cur, "ks_hot_topic", ("scope", "topic"), rows)
        cur.executemany(
            "INSERT INTO ks_hot_topic_seen (topic, last_seen) VALUES (?,?) "
            "ON CONFLICT(topic) DO UPDATE SET last_seen=excluded.last_seen",
            [(kw, now_ts) for kw in keywords],
        )

    def supersede_fragment(self, old_key: str, new_key: str, reason: str = "") -> bool:
        """封边 + **维护演化链**（不物理删）。语义与 PG / Redis 侧逐条对齐。

          * 旧条：`superseded_by=new_key`（DELETE 路径 `__void__`）+ `superseded_at`
            + `is_latest='0'`；DELETE 路径没有新条，`supersede_reason` 记在旧条上
          * 新条：`supersedes` 追加 old_key + `is_latest='1'` + `supersede_reason`

        `reason` 是可选参数 ⇒ 既有调用方（pipeline `_do_update` / `_do_delete`）
        不改一个字，落库值与改造前逐字一致，只是多了链维护。
        """
        if not old_key:
            return False
        voided = not new_key or new_key == VOID_KEY
        try:
            with self._write() as cur:
                if voided and reason:
                    cur.execute(
                        "UPDATE ks_fragment SET superseded_by = ?, superseded_at = ?, "
                        "is_latest = '0', supersede_reason = ? WHERE key = ?",
                        (new_key or VOID_KEY, datetime.now(timezone.utc).isoformat(),
                         reason, old_key),
                    )
                else:
                    cur.execute(
                        "UPDATE ks_fragment SET superseded_by = ?, superseded_at = ?, "
                        "is_latest = '0' WHERE key = ?",
                        (new_key or VOID_KEY, datetime.now(timezone.utc).isoformat(), old_key),
                    )
                if not voided and new_key != old_key:
                    # 追加而不是覆盖：pipeline 的 _do_update 先调 set_supersedes
                    # 再调本方法，两步写同一根列。
                    row = cur.execute(
                        "SELECT supersedes FROM ks_fragment WHERE key = ?", (new_key,)
                    ).fetchone()
                    cur.execute(
                        "UPDATE ks_fragment SET supersedes = ?, is_latest = '1', "
                        "supersede_reason = ? WHERE key = ?",
                        (append_supersedes(row[0] if row else "", old_key), reason, new_key),
                    )
            return True
        except StorageNotReadyError:
            raise
        except Exception as e:      # noqa: BLE001
            logger.warning("storage_sqlite: supersede_fragment %s→%s failed: %s",
                           old_key, new_key, e)
            return False

    # ------------------------------------------------------------------
    # 乐观并发（CAS）—— 2026-10 ks_memory_rev_cas
    #
    # 🔴 **与 PG 侧语义逐条同款**（同一条链、同一个冲突载荷形状），
    #    差别只在**锁的实现**：PG 侧是 `SELECT ... FOR UPDATE`（行级排他锁），
    #    SQLite 侧是 `BEGIN IMMEDIATE`（**开口就拿写锁**，不延迟升级 ——
    #    延迟升级是 SQLite 最典型的 `database is locked` 死锁来源）。
    #    两者都保证「同一时刻只有一个写者能改同一条」⇒ 没有窗口让两人都通过
    #    版本比对 ⇒ **不会内容分叉**。
    # ------------------------------------------------------------------

    def cas_update(
        self,
        key: str,
        fields: Dict[str, Any],
        expected_rev: str = "",
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """CAS 改写一条碎片（单事务：读版本 → 比对 → 建新行 → 封旧边）。

        🔴 **为什么是「新建一行」而不是原地 UPDATE**：记忆条目的 key 是
        **内容哈希** —— 改正文就意味着换 key（语义与 PG 侧逐条同款，理由见
        `core/pg.py::cas_update` 的 docstring）。改写 = 新条目 + 旧条目转链身
        （`is_latest='0'` + `superseded_by`），演化链完整可回溯。

        返回 `(状态, 载荷)`，形状见 `StorageBase.cas_update`。
        """
        if not key:
            return ("not_found", None)
        content = str(fields.get("content") or "")
        if not content.strip():
            raise ValueError("storage_sqlite: cas_update 的 content 不能为空")
        self._require_ready("cas_update")
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        try:
            with self._write() as cur:
                # BEGIN IMMEDIATE 已把写锁拿稳 ⇒ 这里读到的一定是**最新**那一版
                cur.execute(
                    "SELECT key, COALESCE(rev, '1'), content, COALESCE(tags, ''), "
                    "COALESCE(is_latest, '1'), COALESCE(superseded_by, ''), "
                    "COALESCE(created, ''), COALESCE(category, ''), "
                    "COALESCE(source, ''), COALESCE(fragment_type, ''), "
                    "COALESCE(sentiment_score, ''), COALESCE(sentiment_label, ''), "
                    "COALESCE(feedback_score, '0'), COALESCE(applicability, '') "
                    "FROM ks_fragment WHERE key = ?",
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
                    # 目标已经不是链头 ⇒ **有人先改了它** ⇒ 冲突
                    return ("conflict", self._conflict_payload(head))
                # 🔴 `expected_rev` 空 = **不做版本校验**（老调用方的兼容路径）。
                #    并发场景下**必须**传，否则照样分叉。
                want_rev = str(expected_rev or "").strip()
                if want_rev and head["rev"] != want_rev:
                    return ("conflict", self._conflict_payload(head))

                # ---- 版本对上了：建新版本行 + 封旧边（同一个事务）----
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
                tokens = self._fts_tokens(content, entities_str, new_tags)

                cur.execute(
                    """
                    INSERT INTO ks_fragment (
                        key, content, tags, category, source, created, updated, hash,
                        sentiment_score, sentiment_label, feedback_score,
                        entities, fragment_type, embed_bin, content_tsv, applicability,
                        is_latest, supersedes, supersede_reason, rev
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (new_key, content, new_tags, new_category, new_source,
                     now_iso, now_iso, _sha12(content),
                     str(intensity), label, feedback,
                     entities_str, new_type, self._text_to_blob(content), tokens, new_app,
                     "1", append_supersedes("", key), reason, new_rev),
                )
                self._fts_write(cur, new_key, tokens)
                # 封旧边：旧条转链身（语义与 `supersede_fragment` / pipeline UPDATE 同款）
                cur.execute(
                    "UPDATE ks_fragment SET superseded_by = ?, superseded_at = ?, "
                    "is_latest = '0' WHERE key = ?",
                    (new_key, now_iso, key),
                )
                self._record_attention(cur, keywords, intensity, now_ts=now.timestamp())
                if entities:
                    self._record_entity_cooc(cur, entities, now_ts=now.timestamp())
                    cur.executemany(
                        "INSERT INTO ks_entity_timeline (entity, frag_key, ts) "
                        "VALUES (?,?,?) ON CONFLICT(entity, frag_key) DO UPDATE SET ts = excluded.ts",
                        [(ent, new_key, now.timestamp()) for ent in entities],
                    )
                self._record_topics(cur, keywords, label, now_ts=now.timestamp())
            return ("ok", {"new_key": new_key, "new_rev": new_rev, "old_key": key})
        except (StorageNotReadyError, ValueError):
            raise
        except Exception as e:      # noqa: BLE001
            # 🔴 **异常原样上抛**（与 PG 侧同款）：吞掉再返回个假的 conflict
            #    =「静默降级」，调用方会以为「有人抢先改了」而重试 —— 真相是
            #    数据库挂了。重试一万次也是同样结果，必须让人看见。
            logger.warning("storage_sqlite: cas_update(%s) failed: %s: %s",
                           key, type(e).__name__, e)
            raise

    def cas_remove(
        self,
        key: str,
        expected_rev: str = "",
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """CAS 删除一条碎片（版本对不上 ⇒ **不删**，回报冲突载荷）。"""
        if not key:
            return ("not_found", None)
        self._require_ready("cas_remove")
        try:
            with self._write() as cur:
                cur.execute(
                    "SELECT key, COALESCE(rev, '1'), content, COALESCE(tags, ''), "
                    "COALESCE(is_latest, '1'), COALESCE(superseded_by, ''), "
                    "COALESCE(created, '') FROM ks_fragment WHERE key = ?",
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
                #    谁的」，再删。留碑失败 ⇒ 抛错 ⇒ `_write()` 回滚 ⇒ **删不掉**
                #    （fail-closed：宁可删不掉，不可删无痕）。
                self._write_tombstone(cur, key, head["rev"], head.get("tags", ""))
                cur.execute("DELETE FROM ks_fragment WHERE key = ?", (key,))
                cur.execute("DELETE FROM ks_entity_timeline WHERE frag_key = ?", (key,))
                self._fts_delete(cur, key)
                return ("ok", None)
        except StorageNotReadyError:
            raise
        except Exception as e:      # noqa: BLE001
            # 🔴 同 `cas_update`：异常原样上抛，不吞成假的 conflict。
            logger.warning("storage_sqlite: cas_remove(%s) failed: %s: %s",
                           key, type(e).__name__, e)
            raise

    def _resolve_chain_head(self, cur: sqlite3.Cursor, row: tuple
                            ) -> Optional[Dict[str, Any]]:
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

    def _follow_chain_head(self, cur: sqlite3.Cursor, key: str, max_hops: int = 20
                           ) -> Optional[Dict[str, Any]]:
        """沿 `superseded_by` 回溯到当前链头（返回链头那行的关键字段）。

        `max_hops` 是防环保险（历史数据可能被人手工改过 ⇒ 不许无限转圈）。
        """
        current = key
        for _ in range(max_hops):
            cur.execute(
                "SELECT key, COALESCE(rev, '1'), content, COALESCE(tags, ''), "
                "COALESCE(is_latest, '1'), COALESCE(superseded_by, ''), "
                "COALESCE(created, '') FROM ks_fragment WHERE key = ?",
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

    def _free_fragment_key(self, cur: sqlite3.Cursor, base: str) -> str:
        """找一个没被占用的 key（内容哈希 base；被占则加 `:<epoch>` 后缀）。

        🔴 与 `store()` 的同内容去重路径**同一套规则**（base → base:`<epoch>`）。
        """
        cur.execute("SELECT 1 FROM ks_fragment WHERE key = ?", (base,))
        if cur.fetchone() is None:
            return base
        stamp = int(time.time())
        for n in range(0, 20):
            candidate = f"{base}:{stamp}" if n == 0 else f"{base}:{stamp}:{n}"
            cur.execute("SELECT 1 FROM ks_fragment WHERE key = ?", (candidate,))
            if cur.fetchone() is None:
                return candidate
        raise RuntimeError(
            f"storage_sqlite: 为内容哈希 {base} 找空闲 key 失败（20 次都撞车）"
        )

    def correct_fragments(self, keys: List[str]) -> int:
        """打 corrected 标签 + feedback_score=-1，返回实际处理条数。"""
        keys = [k for k in keys if k]
        if not keys:
            return 0
        now_iso = datetime.now(timezone.utc).isoformat()
        count = 0
        try:
            with self._write() as cur:
                for chunk in _chunks(keys):
                    placeholders = ", ".join("?" for _ in chunk)
                    rows = cur.execute(
                        f"SELECT key, tags FROM ks_fragment WHERE key IN ({placeholders})",
                        chunk,
                    ).fetchall()
                    for key, tags in sorted(rows):   # 排序即固定加锁顺序（对齐 PG 侧）
                        tag_list = [t.strip() for t in (tags or "").split(",") if t.strip()]
                        if "corrected" not in tag_list:
                            tag_list.append("corrected")
                            cur.execute(
                                "UPDATE ks_fragment SET tags = ?, feedback_score = '-1',"
                                " corrected_at = ? WHERE key = ?",
                                (",".join(tag_list), now_iso, key),
                            )
                        else:
                            cur.execute(
                                "UPDATE ks_fragment SET feedback_score = '-1',"
                                " corrected_at = ? WHERE key = ?", (now_iso, key),
                            )
                        count += 1
        except StorageNotReadyError:
            raise
        except Exception as e:      # noqa: BLE001
            logger.warning("storage_sqlite: correct_fragments failed: %s", e)
            return 0
        if count:
            logger.info("storage_sqlite: corrected %d fragments", count)
        return count

    def record_feedback(self, fragment_key: str, is_positive: bool) -> bool:
        """反馈累加：有用 +1 / 没用 -2（与 Redis `HINCRBY` 同公式）。

        语义对齐 PG：UPDATE 命中 0 行也返回 True（Redis 的 HINCRBY 会建 hash，
        PG 的 UPDATE 命中 0 行；两边都按「调用成功即 True」处理，不分叉）。
        """
        delta = 1 if is_positive else -2
        try:
            with self._write() as cur:
                cur.execute(
                    "UPDATE ks_fragment SET feedback_score = CAST(ROUND("
                    "COALESCE(NULLIF(feedback_score, ''), '0') + ?"
                    ") AS TEXT) WHERE key = ?",
                    (delta, fragment_key),
                )
            return True
        except StorageNotReadyError:
            raise
        except Exception as e:      # noqa: BLE001
            logger.warning("storage_sqlite: record_feedback(%s) failed: %s", fragment_key, e)
            return False

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_fragment(row: tuple, columns: Tuple[str, ...] = READ_COLUMNS) -> Dict[str, Any]:
        """DB 行 → 碎片 dict（值全是 str/BLOB，空值不进 dict）。

        与 Redis hash / PG `_row_to_fragment` 同一份稀疏语义：只存写过的字段。
        **BLOB 列保持 bytes 原样**（不解码、不 str）—— 与 `storage._decode_hash_value`
        同一口径：解不了就原样留，静默兜底解码会把向量 blob 静默毁成乱码。
        """
        out: Dict[str, Any] = {}
        for name, value in zip(columns, row):
            if name == "key" or value is None or value == "":
                continue
            out[name] = value if isinstance(value, (bytes, bytearray)) else str(value)
        return out

    def get_fragment(self, key: str) -> Optional[Dict[str, Any]]:
        """读单个碎片全字段；不存在返回 None。**schema 未就绪则显式拒绝**（见 `_require_ready`）。"""
        if not key:
            return None
        self._require_ready("get_fragment")
        try:
            with self._lock:
                row = self._db().execute(
                    f"SELECT {', '.join(READ_COLUMNS)} FROM ks_fragment WHERE key = ?", (key,)
                ).fetchone()
        except Exception as e:      # noqa: BLE001
            logger.warning("storage_sqlite: get_fragment(%s) error: %s", key, e)
            return None
        if not row:
            return None
        frag = self._row_to_fragment(row)
        frag[REV_COLUMN] = rev_of(frag)      # 缺列环境容错 '1'
        return frag

    def get_fragments_batch(self, keys: List[str]) -> Dict[str, Dict[str, Any]]:
        """批量读；缺失的 key 不出现在结果里。

        🔴 对齐 Redis 侧 `get_fragments_batch` 的 **HGETALL** 语义 ⇒ 这里读**全列**。
        ★ Redis 踩过的坑（`embed_bin` 一律 utf-8 解码 ⇒ 抛异常被吞 ⇒ 整批返回空
        ⇒ 合并/遗忘静默扫 0 条）：SQLite 的 TEXT/BLOB 本就分型，**BLOB 原样返回 bytes**，
        结构上不可能复现那条 bug；真出错也只 `logger.warning`（不能是 debug）。
        """
        out: Dict[str, Dict[str, Any]] = {}
        keys = [k for k in keys if k]
        if not keys:
            return out
        self._require_ready("get_fragments_batch")
        cols = ("key",) + tuple(c for c in READ_COLUMNS if c != "key")
        sql = f"SELECT {', '.join(cols)} FROM ks_fragment WHERE key IN ({{}})"
        try:
            with self._lock:
                cur = self._db().cursor()
                for chunk in _chunks(keys):
                    placeholders = ", ".join("?" for _ in chunk)
                    for row in cur.execute(sql.format(placeholders), chunk):
                        doc = self._row_to_fragment(row, cols)
                        doc[REV_COLUMN] = rev_of(doc)   # 缺列环境容错 '1'
                        out[row[0]] = doc
        except Exception as e:      # noqa: BLE001
            # 带上 key 数便于判断是单页问题还是全库问题（同 Redis 侧）。
            logger.warning("storage_sqlite: get_fragments_batch failed (%d keys, got %d): %s",
                           len(keys), len(out), e)
        return out

    # ------------------------------------------------------------------
    # 常驻核心层（StorageBase 接口，2026-10 keepsake_core_tier_v1）
    # ------------------------------------------------------------------

    def list_by_tag(self, tag: str) -> List[Dict[str, Any]]:
        """按标签列碎片（逗号边界匹配）。见 `StorageBase.list_by_tag`。

        与 PG 侧同款：匹配判据复用 `storage_shared.tag_match_sql`（`instr` 两参形，
        占位符 `?`），排序键用本后端**真有的** `updated` 列（R6 刷的最近命中时间），
        空串回落 `created` —— 与 Redis 侧同一语义。

        🔴 排除已归档条目（`is_archived='1'`，见 `archive_fragment`）：归档 =
        版本化失效的同款语义，列表视图只给**活的那一份**。判据
        `COALESCE(is_archived,'') != '1'` 兼容历史行：空串 / NULL / 从未写过
        这根列的行都算未归档（别写 `is_archived = ''`，会误杀它们）。
        """
        clean = self._clean_tag(tag)
        if not clean:
            return []
        self._require_ready("list_by_tag")
        clause, args = tag_match_sql("tags", [clean], "?")
        with self._lock:
            rows = self._db().execute(
                "SELECT key, content, tags, updated, created, rev FROM ks_fragment "
                f"WHERE {clause} AND COALESCE(is_archived, '') != '1' "
                "ORDER BY COALESCE(NULLIF(updated, ''), created) ASC, key ASC",
                tuple(args),
            ).fetchall()
        return [
            {
                "key": r[0],
                "content": r[1] or "",
                "tags": r[2] or "",
                "updated_at": r[3] or r[4] or "",
                REV_COLUMN: rev_of(r[5]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # 维护原语（合并 / 遗忘）
    #
    # 🔴 扫描用 **keyset 分页**（`key > cursor ORDER BY key LIMIT n`），**禁止 OFFSET**：
    # 全量表上 `OFFSET n` 要先扫掉 n 行才吐数据，页数越多越慢。keyset 走主键索引。
    # ------------------------------------------------------------------

    def scan_fragment_keys(
        self,
        cursor: str = "",
        limit: int = 200,
        prefix: str = "memory:frag:",
    ) -> Tuple[str, List[str]]:
        """keyset 分页扫描 key。对齐 Redis `SCAN MATCH prefix*` 与 PG 侧同款 keyset。

        游标 = 上一页最后一个 key（`""` = 从头）。`next_cursor=""` 表示扫完
        （页不满即到底；页恰好满则下一轮返回空页 + `""`，多一次空查询，不影响正确性）。
        """
        limit = max(1, int(limit))
        self._require_ready("scan_fragment_keys")
        try:
            with self._lock:
                rows = self._db().execute(
                    "SELECT key FROM ks_fragment WHERE key > ? AND key LIKE ? "
                    "ORDER BY key LIMIT ?",
                    (cursor or "", f"{prefix}%", limit),
                ).fetchall()
        except Exception as e:      # noqa: BLE001
            logger.warning("storage_sqlite: scan_fragment_keys failed (cursor=%s): %s", cursor, e)
            return "", []
        keys = [r[0] for r in rows]
        if not keys:
            return "", []
        if len(keys) < limit:
            return "", keys
        return keys[-1], keys

    def write_fragments_batch(self, rows: List[Dict[str, Any]]) -> int:
        """批量 upsert。复用 `upsert_fragment`（它已负责分型/二进制校验）。

        合并每组只写 1 条 consolidated 碎片 ⇒ 逐条调用即可，
        **不引入第二条写路径**（一条新路径 = 一份要单独测的语义，同 PG 版口径）。

        🔴 **失败可见**（p1.2）：返回值是**实际成功条数**，且有失败时打**一条**汇总
        WARNING（成功 M / 失败 N + 原因分类）。「缺 key」的旧行为是静默 `continue`
        —— 调用方拿到 0 却不知道自己丢了东西；现在它计入失败数并出现在汇总里。
        与 PG/Redis 一致仍是 **fail-open**（个别条失败不抛；schema 整体未就绪由
        `_write()` 的守卫抛 `StorageNotReadyError`，那是另一回事、不在此列）。
        """
        if not rows:
            return 0
        n = 0
        reasons: Dict[str, int] = {}
        for row in rows:
            if not row.get("key"):
                why = "缺 key"
            elif self.upsert_fragment(row):
                n += 1
                continue
            else:
                why = self._last_upsert_error or "未知原因"
            reasons[why] = reasons.get(why, 0) + 1
        if reasons:
            logger.warning(
                "storage_sqlite: write_fragments_batch 部分失败：成功 %d / 共 %d（失败 %d）；"
                "原因分类: %s",
                n, len(rows), len(rows) - n,
                "; ".join(f"{why} ×{c}" for why, c in reasons.items()),
            )
        return n

    def update_fragment_fields(self, key: str, fields: Dict[str, Any]) -> bool:
        """局部 UPDATE，**不碰 content / content_tsv / embedding**。

        只更新白名单列里出现的字段；其它 key 一律忽略（拼 SQL 前必须白名单校验）。

        🔴 批 2 追加：若本次更新碰了**进索引的三列**（content/entities/tags），
        就地重算 `content_tsv` 并同步 FTS —— 否则正文改了、索引还是旧的，
        检索结果**静默错**（不是召回不到，是召回错误内容）。与 PG 侧
        `update_fragment_fields` 不碰 content_tsv 的差异就此消掉。
        """
        if not key or not fields:
            return False
        # rev **不在这条路径里**：版本号只由 `cas_update` 递增（它是并发语义，
        # 不是普通字段）—— 局部更新顺手改 rev 会让 CAS 判据失真。
        allowed = set(ALL_COLUMNS) - {"key", REV_COLUMN}
        cols = [c for c in fields if c in allowed]
        if not cols:
            return False
        set_sql = ", ".join(f"{c} = ?" for c in cols)
        params = [(_blob_value(fields[c]) if c in _BLOB_COLUMNS else _as_text(fields[c]))
                  for c in cols] + [key]
        reindex = bool({"content", "entities", "tags"} & set(cols))
        try:
            with self._write() as cur:
                cur.execute(f"UPDATE ks_fragment SET {set_sql} WHERE key = ?", params)
                ok = cur.rowcount > 0
                if ok and reindex:
                    row = cur.execute(
                        "SELECT content, COALESCE(entities,''), COALESCE(tags,'') "
                        "FROM ks_fragment WHERE key = ?", (key,),
                    ).fetchone()
                    if row is not None:
                        tokens = self._fts_tokens(*row)
                        cur.execute("UPDATE ks_fragment SET content_tsv = ? WHERE key = ?",
                                    (tokens, key))
                        self._fts_write(cur, key, tokens)
                return ok
        except StorageNotReadyError:
            raise
        except Exception as e:      # noqa: BLE001
            logger.warning("storage_sqlite: update_fragment_fields(%s) failed: %s", key, e)
            return False

    def reassign_agent(self, old_id: str, new_id: str) -> int:
        """把归属 `agent:<old>` 的记忆整批搬到 `agent:<new>`（返回搬动行数）。

        🔴 **归属只有一个落库形态**：`ks_fragment` 没有 `agent_id` 列，归属就是
        `tags` 里的 `agent:<id>` 那个词 ⇒ 「改 id」在存储层 = 换这个词
        （判据见 `storage_shared.replace_agent_tag`：逗号边界精确相等）。

        🔴 **tags 变了必须同事务重算 `content_tsv` 并同步 FTS5**：本后端有**两份**
        索引（`content_tsv` 列 + `ks_fragment_fts` 虚表），只改 tags 不重算 =
        「库里新归属、召回还是旧标签」—— 不报错、不空召回，只是召回旧归属。

        consumed / superseded 的**历史行一起搬**（归属是事实，不是活跃状态）。

        ponytail: 一条 UPDATE 的形状（逐行参数不同 ⇒ executemany），因为 FTS5
        虚表必须逐行重写（没有 ON CONFLICT upsert）。
        """
        old_tag = agent_tag(old_id)
        new_tag = agent_tag(new_id)
        if not old_id or not new_id or old_id == new_id:
            return 0
        clause, args = tag_match_sql("tags", [old_tag], "?")
        moved = 0
        try:
            with self._write() as cur:
                cur.execute(
                    "SELECT key, content, COALESCE(entities, ''), COALESCE(tags, '') "
                    f"FROM ks_fragment WHERE {clause}",
                    args,
                )
                rows = cur.fetchall()
                for key, content, entities, tags in rows:
                    new_tags = replace_agent_tag(tags, old_id, new_id)
                    if new_tags == tags:
                        continue
                    tokens = self._fts_tokens(content, entities, new_tags)
                    cur.execute(
                        "UPDATE ks_fragment SET tags = ?, content_tsv = ? WHERE key = ?",
                        (new_tags, tokens, key),
                    )
                    # 🔴 FTS 虚表同步（先删后插 —— FTS5 没有 ON CONFLICT）
                    self._fts_write(cur, key, tokens)
                    moved += 1
        except StorageNotReadyError:
            raise
        except Exception as e:      # noqa: BLE001
            logger.warning("storage_sqlite: reassign_agent failed: %s", e)
            return 0
        return moved

    # ------------------------------------------------------------------
    # 删除墓碑（2026-11 ks_tombstone）
    # ------------------------------------------------------------------

    def tombstone_lookup(self, key: str) -> Optional[Dict[str, str]]:
        """查一条删除墓碑（命中 ⇒ 载荷；未命中 ⇒ None）。

        🔴 **老库兜底**：本次上线前建的库还没有 `ks_tombstone` 表 ⇒ 首次查会
        `no such table` ⇒ **补建一次**（`ensure_index` 自愈）再查；补建不成
        （库坏了）⇒ 按「没有墓碑」处理（读路径不该因为一张附属表把整个读打断）。
        """
        if not key:
            return None
        sql = ("SELECT key, COALESCE(agent_id, ''), COALESCE(rev, '1'), "
               "COALESCE(deleted_at, '') FROM ks_tombstone WHERE key = ?")
        try:
            with self._lock:
                row = self._db().execute(sql, (key,)).fetchone()
        except sqlite3.OperationalError as e:
            if "no such table" not in str(e):
                raise
            if not self.ensure_index():
                return None
            with self._lock:
                row = self._db().execute(sql, (key,)).fetchone()
        if row is None:
            return None
        return {"key": row[0], "agent_id": row[1], "rev": row[2], "deleted_at": row[3]}

    def _write_tombstone(self, cur: sqlite3.Cursor, key: str, rev: str,
                         tags: str) -> None:
        """写一条删除墓碑（**必须在删的那个事务里**）。

        🔴 **失败必须让整个删事务回滚**（`fail-closed`）：宁可删不掉，
           不可删无痕 —— 留痕是承诺，兑现不了就别删。这里**不吞异常**，
           异常往上抛 ⇒ `_write()` 回滚 ⇒ 碎片还在、墓碑没写 ⇒ 一致。

        归属用 `govern.visibility.fragment_owner`（**唯一一份归属口径**，
        与检索 / core 可见性同一把尺子）—— 不自造第二套解析。
        """
        cur.execute(
            "INSERT INTO ks_tombstone (key, agent_id, rev, deleted_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET agent_id=excluded.agent_id, "
            "rev=excluded.rev, deleted_at=excluded.deleted_at",
            (key, fragment_owner(tags), rev_of(rev), tombstone_now_iso()),
        )

    def delete_fragments_batch(self, keys: List[str]) -> int:
        """批量硬删 + 时间线清理（碎片没了，时间线成员就是死引用）。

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
        deleted = 0
        try:
            with self._write() as cur:
                for chunk in _chunks(keys):
                    placeholders = ", ".join("?" for _ in chunk)
                    # 删前取行（key, rev, tags）—— 墓碑要记「删除时那一版」
                    rows = cur.execute(
                        f"SELECT key, COALESCE(rev, '1'), COALESCE(tags, '') "
                        f"FROM ks_fragment WHERE key IN ({placeholders})", chunk,
                    ).fetchall()
                    cur.execute(
                        f"DELETE FROM ks_entity_timeline WHERE frag_key IN ({placeholders})",
                        chunk,
                    )
                    deleted += cur.execute(
                        f"DELETE FROM ks_fragment WHERE key IN ({placeholders})", chunk,
                    ).rowcount
                    # 🔴 FTS 必须同步删：不删就是**僵尸行** —— 正文已不存在，
                    # 检索仍能召回它，取回正文时又查不到 ⇒ 静默错结果。
                    cur.execute(
                        f"DELETE FROM {FTS_TABLE} WHERE frag_key IN ({placeholders})", chunk,
                    )
                    # 墓碑与删**同事务**：留痕失败 ⇒ 整体回滚（不删无痕）
                    for rkey, rrev, rtags in rows:
                        self._write_tombstone(cur, rkey, rrev, rtags)
        except StorageNotReadyError:
            raise
        except Exception as e:      # noqa: BLE001
            logger.warning("storage_sqlite: delete_fragments_batch failed: %s", e)
            return 0
        return deleted

    # ------------------------------------------------------------------
    # 细粒度能力探针（StorageBase）
    #
    # 与 PG 侧的差别（**都是功能更全，不是降级**）：
    #   touch_fragment → PG 无 touch_count/updated_at 列、返回 False；
    #                   本后端建表时就有这两列 ⇒ 真落库返回 True
    #   set_supersedes → PG 无 supersedes 列、返回 False；本后端有 ⇒ 真落库
    # ------------------------------------------------------------------

    def fragment_exists(self, key: str) -> Optional[bool]:
        """EXISTS 的等价实现：主键点查。真查库（不可达时异常向上抛，绝不返回 None 假装「查不到」）。"""
        if not key:
            return False
        self._require_ready("fragment_exists")
        with self._lock:
            return self._db().execute(
                "SELECT 1 FROM ks_fragment WHERE key = ?", (key,)
            ).fetchone() is not None

    def touch_fragment(self, key: str) -> bool:
        """刷新「最近命中」：updated=now + touch_count+1，**绝不覆盖 content**。"""
        if not key:
            return False
        try:
            with self._write() as cur:
                cur.execute(
                    "UPDATE ks_fragment SET updated = ?, "
                    "touch_count = CAST(CAST(COALESCE(NULLIF(touch_count,''),'0') AS INTEGER)"
                    " + 1 AS TEXT) WHERE key = ?",
                    (datetime.now(timezone.utc).isoformat(), key),
                )
                return cur.rowcount > 0
        except StorageNotReadyError:
            raise
        except Exception as e:      # noqa: BLE001
            logger.warning("storage_sqlite: touch_fragment(%s) failed: %s", key, e)
            return False

    def set_supersedes(self, new_key: str, old_key: str) -> bool:
        """给新碎片打单向反向链留痕：`supersedes` **追加** `old_key`。

        值是 JSON 数组（`append_supersedes` 单点拼法，三后端同一份）。
        追加而非覆盖：一条记忆可能顶掉多条旧条。
        """
        if not new_key or not old_key:
            return False
        try:
            with self._write() as cur:
                row = cur.execute(
                    "SELECT supersedes FROM ks_fragment WHERE key = ?", (new_key,)
                ).fetchone()
                cur.execute(
                    "UPDATE ks_fragment SET supersedes = ? WHERE key = ?",
                    (append_supersedes(row[0] if row else "", old_key), new_key),
                )
                return cur.rowcount > 0
        except StorageNotReadyError:
            raise
        except Exception as e:      # noqa: BLE001
            logger.warning("storage_sqlite: set_supersedes(%s<-%s) failed: %s",
                           new_key, old_key, e)
            return False

    # ------------------------------------------------------------------
    # 检索命中打点（2026-10 ks_hit_tracking）
    #
    # 落库形态：**ks_hit_event 追加行表**（与 PG 侧同款；本库是单文件嵌入式，
    # 事件量随去抖后很小，行表比任何「计数列挂在主表上」的形态都更省写放大）。
    # 与 Redis 侧 zset+hash 的差别只在落库语句，对外形状完全一致。
    # ------------------------------------------------------------------

    def _fire_hits(self, fragments: List[Dict[str, Any]]) -> None:
        """检索返回前的命中打点（**侧写，绝不影响检索结果**）。

        限频 + 后台线程 + fail-open 三件事都在 `storage_shared.fire_hits` 里
        （三后端共用一份实现）；这里只摘 `_key`，并在最外层再兜一道 try/except。
        """
        try:
            fire_hits(self, [f.get("_key") for f in fragments if f.get("_key")])
        except Exception as e:      # noqa: BLE001
            logger.debug("storage_sqlite: 命中打点失败（fail-open）: %s: %s",
                         type(e).__name__, e)

    def record_hits(self, keys: List[str]) -> int:
        """一批命中事件追加成行（纯 INSERT，不碰 ks_fragment ⇒ 写放大零）。"""
        rows = [(k, datetime.now(timezone.utc).isoformat())
                for k in dict.fromkeys(keys) if k]
        if not rows:
            return 0
        with self._write() as cur:
            cur.executemany("INSERT INTO ks_hit_event (key, ts) VALUES (?, ?)", rows)
        return len(rows)

    def record_hits_repeat(self, key: str, times: int) -> int:
        """给一个 key 补 N 条命中事件（**一条多行 INSERT**，按参数上限分块）。

        分块口径与本模块其它批量写一致（`_chunks` + `SQL_PARAM_CHUNK`）：
        每行 2 个参数 ⇒ 一块 200 行 = 400 参数（SQLite 上限 999，留足余量）。
        """
        n = int(times or 0)
        if not key or n <= 0:
            return 0
        ts = datetime.now(timezone.utc).isoformat()
        total = 0
        with self._write() as cur:
            for chunk in _chunks([(key, ts)] * n, SQL_PARAM_CHUNK // 2):
                placeholders = ", ".join("(?, ?)" for _ in chunk)
                params = [v for row in chunk for v in row]
                cur.execute(f"INSERT INTO ks_hit_event (key, ts) VALUES {placeholders}",
                            params)
                total += len(chunk)
        return total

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
        start = (since if since is not None else
                 datetime.now(timezone.utc) - timedelta(days=int(window_days)))
        sql = "SELECT key, count(*) AS hits, max(ts) FROM ks_hit_event WHERE ts >= ?"
        params: List[Any] = [start.isoformat()]
        # 同 PG 侧：给了 keys 就只算这些 key，且**不再套 min_hits 门槛**
        # （调用方已知候选集，热度阈值是它自己的判断）
        wanted = list(dict.fromkeys(k for k in keys if k)) if keys else []
        if wanted:
            sql += " AND key IN (%s)" % ",".join("?" for _ in wanted)
            params.extend(wanted)
        sql += " GROUP BY key"
        if not wanted:
            sql += " HAVING count(*) >= ?"
            params.append(int(min_hits))
        sql += " ORDER BY hits DESC, key LIMIT ?"
        params.append(int(limit))
        with self._lock:
            rows = self._db().execute(sql, params).fetchall()
        return [
            {"key": key, "hits": int(hits), "last_hit": last_hit or ""}
            for key, hits, last_hit in rows
        ]

    def prune_hit_events(self, days: int = 90) -> int:
        """删掉 `days` 天前的命中事件行，返回删除条数。"""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=int(days))).isoformat()
        with self._write() as cur:
            cur.execute("DELETE FROM ks_hit_event WHERE ts < ?", (cutoff,))
            return cur.rowcount or 0

    # ------------------------------------------------------------------
    # 幂等键（2026-10 ks_idem）
    #
    # 落库形态：**ks_idem_event 登记表**（(owner, idem_key) 主键 → frag_key），
    # 与 PG 侧同款语义，只有 SQL 方言不同（`?` 占位 + `INSERT OR IGNORE`）。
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
        with self._write() as cur:
            cur.execute(
                "DELETE FROM ks_idem_event "
                "WHERE owner = ? AND idem_key = ? AND created < ?",
                (owner, idem_key, cutoff),
            )
            cur.execute(
                "SELECT frag_key, created FROM ks_idem_event "
                "WHERE owner = ? AND idem_key = ?",
                (owner, idem_key),
            )
            row = cur.fetchone()
        if not row:
            return None
        return {"frag_key": str(row[0]), "created": str(row[1])}

    def idem_record(self, owner: str, idem_key: str, frag_key: str) -> bool:
        """登记幂等键 → 首次落库的碎片 key。

        并发同键 ⇒ **后到者静默忽略**（`INSERT OR IGNORE`）：先到者那次才是
        真·首次落库，覆盖它反而会让重试回执指向错的那条。
        """
        owner = str(owner or "").strip()
        idem_key = str(idem_key or "").strip()
        frag_key = str(frag_key or "").strip()
        if not idem_key or not frag_key:
            return False
        with self._write() as cur:
            cur.execute(
                "INSERT OR IGNORE INTO ks_idem_event (owner, idem_key, frag_key, created) "
                "VALUES (?, ?, ?, ?)",
                (owner, idem_key, frag_key, idem_now_iso()),
            )
        return True

    def idem_purge(self, older_than_iso: str) -> int:
        """删掉 `created < older_than_iso` 的幂等登记行，返回删除条数。"""
        with self._write() as cur:
            cur.execute("DELETE FROM ks_idem_event WHERE created < ?",
                        (str(older_than_iso or ""),))
            return cur.rowcount or 0

    # ------------------------------------------------------------------
    # 检索（批 2：jieba + FTS5 + bm25 + 共用重排）
    # ------------------------------------------------------------------

    @staticmethod
    def _clean_tag(tag: str) -> str:
        """tag 值清理 —— 与 PG `PgStorage._clean_tag` / Redis `_tag_safe` 同意图。"""
        for ch in ("\\", "{", "}", "|", ",", '"', "'", " "):
            tag = tag.replace(ch, "")
        return tag.strip()

    def _search_filter_sql(
        self,
        tag_filter: str,
        agent_id: str,
        is_primary: Optional[bool],
        visible_agents: Optional[Iterable[str]] = None,
        since: str = "",
        until: str = "",
    ) -> Tuple[str, List[Any]]:
        """检索 WHERE 片段（标签 + agent 隔离 + 活记忆），语义逐条对齐 PG/Redis。

        🔴 tag 匹配用 `storage_shared.tag_match_sql`（`instr(','||tags||',', ',tag,')`）
        而不是 LIKE：库里 `tags` 是**逗号串**（`a,b`，Redis 侧索引也是
        `tags TAG SEPARATOR ,`）⇒ 判据必须是逗号边界上的**完整标签相等**
        （`agent:a` 不会命中 `agent:ab`），且 tag 里的 `%` `_` 不会被当通配符。

        🔴 修的是「竖线包裹」这个既有缺陷：竖线在库里不存在 ⇒ `tag_filter` 非空时
        召回恒 0、非主脑的 agent 隔离恒 0（实测见 /tmp/ks_tag_pre.txt）。
        多标签是 OR 并集（拼法用「重复 N 次再 OR 连起来」：**单标签时不能写成
        `(instr(...) > 0 OR )`** —— 那是语法错，整条检索抛 `near ")": syntax
        error`，p2.1 实测过）。

        `visible_agents`（2026-10 ks_share_memory）：**额外**可见的归属代理
        （共享集）。缺省 / 空 ⇒ 共享集那一档为空（其余口径见
        `storage_shared.visibility_filter_sql`）。

        `since` / `until`（2026-12 ks_read_temporal）：可选时间窗，
        `created >= since AND created < until`（闭开区间）。🔴 边界值经
        `normalize_time_bound` 校验归一（非法格式抛 ValueError，fail-closed）；
        **空串一段一个条件都不拼**（参数列表同步不加）⇒ 缺省生成的 WHERE
        与基线逐字节一致，BM25 主路 / 语料统计 / 子串兜底三处共用本片段，
        自动同窗。参数化占位符（`?`），绝不字符串拼接用户输入。
        与可见性过滤是 AND 交集（先可见性、后时间窗，拼进同一份 WHERE）。

        🔴 2026-10 ks_search_core_filter：非 primary 的**可见性**片段不再由本文件
        自己拼 —— 口径单点挪到 `storage_shared.visibility_filter_sql`（core 与
        普通条目同一把尺子：按归属判；无归属的老 core 条目仍可见）。
        """
        clauses: List[str] = []
        params: List[Any] = []
        effective_agent_id = agent_id if agent_id else self._agent_id
        effective_is_primary = is_primary if is_primary is not None else self._is_primary

        if not effective_is_primary:
            # 🔴 2026-10 ks_search_core_filter：core（常驻层）**不再无条件放行** ——
            #    旧口径「凡带 core 标签的条目人人可搜」绕过了归属过滤（非 primary 能搜到
            #    别人的常驻记忆）。口径单点在 `storage_shared.visibility_filter_sql`：
            #    可见归属 ∪ `shared` ∪ **无归属的** core（后者与 core_list 侧同口径，
            #    守住「现状不变」硬回归线）。
            agent_tags = ([self._clean_tag(f"agent:{effective_agent_id}")]
                          if effective_agent_id else [])
            # 共享集：这些代理的记忆对本次调用方可见（标签口径与检索过滤同款）
            agent_tags += [self._clean_tag(f"agent:{a}") for a in (visible_agents or []) if a]
            sql, args = visibility_filter_sql("tags", agent_tags, "?")
            clauses.append(sql)
            params.extend(args)

        if tag_filter:
            tags = [
                clean for clean in
                (self._clean_tag(t) for t in tag_filter.split(","))
                if clean
            ]
            sql, args = tag_match_sql("tags", tags, "?")
            if sql:
                clauses.append(sql)
                params.extend(args)

        clauses.append("invalid_at = ''")
        # 2026-10 ks_retrieval_v3：valid_until 放宽到「空串 OR 未来」——老行/版本化归档
        # 行为不变（它们写入时 valid_until 是当前时刻），新写的意图条目进入读路径
        # 才能在 apply_v2_filters 里惰性降级。
        params.append(datetime.now(timezone.utc).isoformat())
        clauses.append("(valid_until = '' OR valid_until > ?)")
        # 契约 v2：只要链头（已被顶掉的链身不进检索面）—— 与上面两条同款口径。
        # 常驻层（list_by_tag 的 core 列表）**不加**，见 storage_shared 的说明。
        clauses.append(CHAIN_HEAD_SQL)
        # 2026-10 ks_lenfloor：长度地板**可配置**（retrieval.max_content_len，缺省 5000）；
        # 超长条目视为噪音跳过。600 旧值曾把 103 条生产正经条目整条隐身（2026-10 ks_lenfloor 案）。
        # 谓词片段与 PG 侧同源（storage_shared.content_len_clause）。
        clauses.append(content_len_clause(self._max_content_len))
        # 2026-12 ks_read_temporal：时间窗（可选）。`created` 是 TEXT 列存固定宽度
        # ISO-8601 UTC ⇒ 字典序比较即时序（与上面 valid_until 的字符串比较同款）。
        # 🔴 空串不拼条件、不加参数 ⇒ 缺省 WHERE 与基线逐字节一致。
        since_n, until_n = (normalize_time_bound(since), normalize_time_bound(until))
        if since_n:
            clauses.append("created >= ?")
            params.append(since_n)
        if until_n:
            clauses.append("created < ?")
            params.append(until_n)
        return " AND ".join(clauses), params

    def _load_synonym_map(self) -> Dict[str, set]:
        """同义词表（对齐 Redis `keepsake:synonyms` / PG `ks_synonym`）。

        🔴 必须同源：PG/Redis 的 BM25 都拿它做查询式扩展，本后端自己造一张表
        就等于「同义词这条召回面单边失效」，三后端对照直接失真。

        🔴 **批 3 修的真 bug：`synonyms` 列是 `TEXT`（存 JSON 串），不是数组。**
        原来的 `for s in (syns or [])` 是在**逐字符**迭代 JSON 串 ⇒ 词表变成
        `{"[", "网", ...}` 这种单字碎片 ⇒ 查询式扩展注入一堆单字符 token，
        召回面被垃圾词撑大且**不报错**（本项目最典型的静默错形态）。
        现在按 JSON 解；解不开的行**打 WARNING 并跳过**，绝不静默当空。
        （PG 侧**没有**这个 bug：`ks_synonym.synonyms` 是 `jsonb`，psycopg 默认
          把它解成 Python list，实测确认（2026-10 ks_pg_syn）。本侧是 `TEXT` 存串，
          必须自己解 —— 两边写法不同是列类型不同导致的，不是同一处逻辑抄歪。）
        """
        out: Dict[str, set] = {}
        try:
            with self._lock:
                rows = self._db().execute("SELECT term, synonyms FROM ks_synonym").fetchall()
        except Exception as e:      # noqa: BLE001
            logger.warning("storage_sqlite: load synonyms error: %s", e)
            return out
        broken = 0
        for term, syns in rows:
            key = (term or "").lower().strip()
            if not key:
                continue
            bucket = out.setdefault(key, set())
            try:
                items = json.loads(syns) if syns else []
            except (ValueError, TypeError):
                items = None
            if not isinstance(items, list):
                broken += 1
                logger.warning("storage_sqlite: ks_synonym term=%r 的 synonyms 不是 JSON 数组，"
                               "跳过该行（不是静默当空）: %r", key, str(syns)[:60])
                continue
            for s in items:
                sl = str(s).lower().strip()
                if sl and sl != key:
                    bucket.add(sl)
                    out.setdefault(sl, set()).add(key)
        if broken:
            logger.warning("storage_sqlite: 同义词表 %d/%d 行格式非法已跳过", broken, len(rows))
        # 🔴 2026-10 ks_en_stem：同义词表统一按**词干**归一（老行原形 / 新行词干
        # → 归一后只有一条轨道，扩展出来的词才与索引里的词干对得上）。
        return stem_synonym_map(out)

    def _fetch_superseded_by(self, keys: List[str]) -> Dict[str, str]:
        """storage_shared 的后端钩子：批量读封边标记（一条 SQL，不 N+1）。"""
        if not keys:
            return {}
        out: Dict[str, str] = {}
        try:
            with self._lock:
                cur = self._db().cursor()
                for chunk in _chunks(list(keys)):
                    placeholders = ", ".join("?" for _ in chunk)
                    for k, sb in cur.execute(
                        f"SELECT key, superseded_by FROM ks_fragment "
                        f"WHERE key IN ({placeholders})", chunk,
                    ):
                        if sb:
                            out[k] = sb
        except Exception as e:      # noqa: BLE001
            logger.warning("storage_sqlite: _fetch_superseded_by failed: %s", e)
        return out

    def _fetch_tags(self, keys: List[str]) -> Dict[str, str]:
        """storage_shared 的后端钩子：批量读 tags（ks_stale_gate 兜底；不 N+1）。"""
        if not keys:
            return {}
        out: Dict[str, str] = {}
        try:
            with self._lock:
                cur = self._db().cursor()
                for chunk in _chunks(list(keys)):
                    placeholders = ", ".join("?" for _ in chunk)
                    for k, t in cur.execute(
                        f"SELECT key, COALESCE(tags, '') FROM ks_fragment "
                        f"WHERE key IN ({placeholders})", chunk,
                    ):
                        out[k] = t
        except Exception as e:      # noqa: BLE001
            logger.warning("storage_sqlite: _fetch_tags failed: %s", e)
        return out

    def _fetch_fragments(self, keys: List[str]) -> Dict[str, Dict[str, Any]]:
        """storage_shared 的后端钩子：批量读碎片（字段裁到检索形状）。"""
        if not keys:
            return {}
        cols = ("key",) + tuple(c for c in SEARCH_FIELDS if c != "key")
        out: Dict[str, Dict[str, Any]] = {}
        try:
            with self._lock:
                cur = self._db().cursor()
                for chunk in _chunks(list(keys)):
                    placeholders = ", ".join("?" for _ in chunk)
                    for row in cur.execute(
                        f"SELECT {', '.join(cols)} FROM ks_fragment "
                        f"WHERE key IN ({placeholders})", chunk,
                    ):
                        out[row[0]] = self._row_to_fragment(row, cols)
        except Exception as e:      # noqa: BLE001
            logger.warning("storage_sqlite: _fetch_fragments failed: %s", e)
        return out

    @staticmethod
    def _tiebreak(fragments: List[Dict[str, Any]],
                  score_key: str = "_combined_score") -> List[Dict[str, Any]]:
        """**并列 tiebreaker**：同分时按 `key` 字典序（升序）定序。

        与 `PgStorage._tiebreak` 同语义（2026-10 ks_recall_v1 起三者共用
        `storage_shared.tiebreak_by_key` 同一个函数对象）：共用重排只用一个分字段，
        BM25 归一化后大量候选挤在同一值上 ⇒ 排序不稳定会让「同一题连查多次
        结果不一致」。规则只改同分项之间的相对次序，不改分数、不改条数。
        """
        return tiebreak_by_key(fragments, score_key=score_key)

    def search(self, query: str, tag_filter: str = "", agent_id: str = "",
               is_primary: Optional[bool] = None,
               visible_agents: Optional[Iterable[str]] = None,
               since: str = "", until: str = "") -> List[Dict[str, Any]]:
        """统一检索入口（与 `RedisStorage.search` / `PgStorage.search` 同构）。

          1. BM25 全文（jieba + FTS5 + 内建 bm25）
          2. KNN 向量路（`sqlite-vec`，第 3 批可选懒加载）
          3. 两路都非空 → RRF 融合 → v2 后置过滤

        🔴 **降级路径可辨识**：向量扩展不可用时记一条 WARNING 后走 BM25 单路
        （与 PG「无 embedder 就只走 BM25」同构），**不是静默返回空**；
        需要向量结果的调用方请直接调 `search_knn`，那里抛的是明确的
        `NotImplementedError`。

        `visible_agents`：共享集（额外可见的归属代理），语义见 `base.StorageBase`。

        `since` / `until`（2026-12 ks_read_temporal）：可选时间窗，
        语义与格式见 `base.StorageBase.search`（`created >= since AND created < until`，
        闭开区间；`YYYY-MM-DD` / `YYYY-MM-DD HH:MM:SS`；非法格式抛 ValueError；
        空串 = 无约束 ⇒ 缺省行为与基线逐字节一致）。
        """
        effective_agent_id = agent_id if agent_id else self._agent_id
        effective_is_primary = is_primary if is_primary is not None else self._is_primary

        bm25_results = self.search_bm25(query, tag_filter, effective_agent_id,
                                        effective_is_primary, visible_agents,
                                        since, until)
        try:
            knn_results = self.search_knn(query, tag_filter, effective_agent_id,
                                          effective_is_primary, visible_agents)
        except NotImplementedError as e:
            logger.warning(
                "storage_sqlite: search() 向量路不可用，降级为 BM25 单路（不是静默空结果）：%s", e)
            knn_results = []
        if knn_results:
            fused = self._tiebreak(self._rrf_fuse(bm25_results, knn_results))
            final = self._apply_v2_filters(fused)
        else:
            final = self._apply_v2_filters(bm25_results)
        self._fire_hits(final)      # 侧写打点：命中 keys，后台 + fail-open
        return final

    def _bm25_stats(self, where_sql: str, params: List[Any],
                    terms: List[str]) -> Tuple[float, float, Dict[str, float]]:
        """语料统计 (N, avgdl, dfs) —— 与 PG `_bm25_thin` 的统计**同一口径**。

        * N / avgdl：过滤后的活记忆行数与平均长度（`content_tsv` 空格分隔 ⇒
          「空格数 + 1」就是词元数，与 PG 的 `sum(cardinality(positions))` 等价）。
        * df(t)：**含词元 t 的文档数**。PG 侧的口径是「lexeme = t 且命中 tsquery」
          ⇒ 等价于「该词元的文档频率」。本实现用 FTS5 `MATCH` 数（走索引，不扫表）。
          只有一个 unicode61 词元形态的查询词才可能有 df；含 `-`/空格等的多词查询词
          在 tsvector 里压根不存在这个 lexeme ⇒ df=0（与 PG 同，不特殊照顾）。

        ponytail: 每次查询两趟 SQL（N/avgdl 一趟、df 一趟 UNION ALL），无缓存。
        嵌入式单文件库上代价可忽略；语料量级上到十万行再给 df/avgdl 加 TTL 快照
        （PG 侧 `_snap_get` 那套，同款）。
        """
        # 只有「单词元」的查询词才可能有 df —— 与 PG 的 lexeme 口径逐字对齐
        singles = sorted({t.lower() for t in terms if _WORD_RE.fullmatch(t)})
        df_sql = " UNION ALL ".join(
            # 🔴 FTS5 的 MATCH 必须写**表名**（不能给虚表起别名），否则 no such column
            f"SELECT ? AS term, COUNT(*) AS df FROM ks_fragment f "
            f"JOIN {FTS_TABLE} ON {FTS_TABLE}.frag_key = f.key "
            f"WHERE {FTS_TABLE} MATCH ? AND {where_sql}" for _ in singles)
        df_params: List[Any] = []
        for t in singles:
            df_params.extend([t, _fts_match_expr([t]), *params])
        with self._lock:
            cur = self._db().cursor()
            cur.execute(
                f"SELECT COUNT(*), COALESCE(SUM("
                f"CASE WHEN content_tsv = '' THEN 0"
                f" ELSE length(content_tsv) - length(replace(content_tsv, ' ', '')) + 1 END"
                f"), 0) FROM ks_fragment WHERE {where_sql}", params)
            n_docs, total_len = cur.fetchone()
            dfs: Dict[str, float] = {}
            if singles:
                cur.execute(df_sql, df_params)
                for term, df in cur.fetchall():
                    dfs[str(term)] = float(df)
        n_docs_f = float(n_docs or 0.0)
        avgdl = (float(total_len or 0.0) / n_docs_f) if n_docs_f > 0 else 0.0
        return n_docs_f, avgdl, dfs

    def search_bm25(self, query: str, tag_filter: str = "", agent_id: str = "",
                    is_primary: Optional[bool] = None,
                    visible_agents: Optional[Iterable[str]] = None,
                    since: str = "", until: str = "") -> List[Dict[str, Any]]:
        """BM25 全文搜索（jieba 切词 → FTS5 MATCH 召回 → **PG 的同一个 BM25 公式**
        在 Python 侧打分 → 共用 `rerank_with_decay` 重排 → 取 `final_limit` 条）。

        🔴 **p2.1 B3：打分换回 PG 公式**。原来用 FTS5 内建 `bm25()`：它的 idf 变体
        （BM25 默认 vs RediSearch 的 `ln(1+…)`）与长度归一化口径都和 PG 不同，
        同一份语料两后端的名次对不上（同序前缀差一大截）。现在**召回**仍走 FTS5
        （索引在 SQLite 侧），但**打分**用 `storage_pg.bm25_score`（同一个函数
        对象）+ 同一份语料统计 ⇒ 分数与名次与 PG 逐条一致。
        FTS5 的 `bm25()` 只用来给**候选窗口**粗排（`ORDER BY … LIMIT bm25_limit`），
        对应 PG 侧候选 CTE 里的 `ts_rank_cd` —— 两边都是「窗口粗排、非最终分」。

        返回字段与 PG `search_bm25` 逐字段对齐（`SEARCH_FIELDS` + `_key` /
        `_bm25_score` / `_sim` / `_combined_score` / `_weights`）。
        """
        if not (query or "").strip():
            logger.warning("storage_sqlite: search_bm25 called with an empty query — "
                           "returning no results (explicit, not a backend outage)")
            return []
        self._require_ready("search_bm25")

        # 1. 查询式构造：与 PG 侧逐字同一套（同义词扩展 + sanitize 拆子词）
        terms = _sanitize_terms(
            _expand_terms(segment_query(query), self._load_synonym_map()))
        # 🔴 2026-10 ks_recall_v1：查询侧按**索引侧同一个 `\w+` 口径**归一词元
        # （PG 侧 `query_lexemes` 同一个函数对象）——改前 `2026-09-22` 这类带符号
        # 整块原样进 MATCH，而 `content_tsv` 里根本没有这个 token ⇒ 恒 0 命中。
        terms = query_lexemes(terms)
        if not terms:
            logger.warning("storage_sqlite: query %r sanitized down to zero terms — "
                           "returning no results (explicit)", query[:50])
            return []

        where_sql, params = self._search_filter_sql(tag_filter, agent_id, is_primary,
                                                     visible_agents, since, until)
        expr = _fts_match_expr(terms)
        try:
            with self._lock:
                cur = self._db().cursor()
                # 候选窗口：`content_tsv` 一并取回（Python 侧算 tf/doclen 用）
                cur.execute(
                    f"SELECT f.key, f.content, f.tags, f.category, f.source, f.created, "
                    f"f.sentiment_score, f.sentiment_label, f.feedback_score, "
                    f"f.entities, f.fragment_type, f.invalid_at, f.valid_until, f.applicability, "
                    f"f.content_tsv, "
                    # 🔴 FTS5 的 bm25() 只用来给**窗口粗排**（对应 PG 侧的 ts_rank_cd），
                    #    最终分在 Python 侧按 PG 公式重算 —— 见方法 docstring。
                    f"-bm25({FTS_TABLE}) AS bm25_pos, f.rev "
                    f"FROM {FTS_TABLE} JOIN ks_fragment f ON f.key = {FTS_TABLE}.frag_key "
                    f"WHERE {FTS_TABLE} MATCH ? AND {where_sql} "
                    f"ORDER BY bm25_pos DESC, f.key LIMIT ?",
                    [expr, *params, self._bm25_limit],
                )
                rows = cur.fetchall()
            # 🔴 2026-10 ks_en_stem：**零命中救援档**（子串匹配，等价于 PG 侧的
            #    pg_trgm 档）。BM25 一条都没命中时才走 —— 有命中就**不多查**。
            #    过滤条件**原样带上**（`where_sql` 就是主路那套）⇒ 兜底档不破口。
            is_fallback = False
            if not rows:
                rows = self._like_fallback_rows(query, where_sql, params)
                is_fallback = bool(rows)
            if not rows:
                return []      # 0 候选就不必算语料统计（N/avgdl 是全表聚合）
            if is_fallback:
                n_docs, avgdl, dfs = 0, 0.0, {}
            else:
                n_docs, avgdl, dfs = self._bm25_stats(where_sql, params, terms)
        except sqlite3.OperationalError as e:
            # FTS5 查询式语法错/表缺失 → **显式告警**（PG/Redis 都犯过「语法错被
            # debug 吞掉 ⇒ 整类查询静默 0 召回」的错，这里提到 warning 并向上抛）。
            logger.error("storage_sqlite: FTS MATCH 失败 (query=%r): %s", query[:50], e)
            raise
        except Exception as e:      # noqa: BLE001
            logger.warning("storage_sqlite: search_bm25 error: %s: %s", type(e).__name__, e)
            return []

        fragments: List[Dict[str, Any]] = []
        lower_terms = {t.lower() for t in terms}
        for row in rows:
            key, content, tags, category, source, created, sent, label, fb, \
                entities, ftype, invalid_at, valid_until, applic, tsv, _window_score, \
                rev = row
            # tf / doclen：词元口径与 PG 的 tsvector positions 逐字对齐
            # （content_tsv 落库时已按 unicode61 词元切分，见 `_tok_string`）
            words = [w.lower() for w in (tsv or "").split()]
            counts = Counter(words)
            tfs = {t: float(c) for t, c in counts.items() if c and t in lower_terms}
            # 兜底档是子串命中：没有 tf/doclen/df 口径 ⇒ 给常数分（见
            # `storage_shared.TRGM_FALLBACK_SCORE`），不新造打分公式。
            score = (TRGM_FALLBACK_SCORE if is_fallback
                     else bm25_score(tfs, float(len(words)), n_docs, avgdl, dfs))
            frag: Dict[str, Any] = {"_key": key, "_bm25_score": score}
            for name, value in (
                ("content", content), ("tags", tags), ("category", category),
                ("source", source), ("created", created), ("sentiment_score", sent),
                ("sentiment_label", label), ("feedback_score", fb),
                ("entities", entities), ("fragment_type", ftype), ("invalid_at", invalid_at),
                ("valid_until", valid_until),
                ("applicability", applic),
            ):
                if value is None or value == "":
                    continue          # 稀疏语义：空值不进 dict（同 PG/Redis）
                frag[name] = value if isinstance(value, str) else str(value)
            # rev 随检索结果一起回（**只是数据字段**，不进任何打分/排序公式）
            frag[REV_COLUMN] = rev_of(rev)
            if frag.get("content"):
                fragments.append(frag)
        if not fragments:
            return []

        # 2. 共用重排（时间衰减 × 情绪 × 反馈 × 热门 × 注意力）+ tiebreak + 截断。
        #    与 PG `search_bm25` 逐步同序：重排 → tiebreak → [:final_limit]。
        ranked = self._rerank_with_decay(fragments, score_key="_bm25_score")
        final = self._tiebreak(ranked)[: self._final_limit]
        self._fire_hits(final)      # 侧写打点：命中 keys，后台 + fail-open
        return final

    def _like_fallback_rows(self, query: str, where_sql: str,
                            params: List[Any]) -> List[tuple]:
        """**零命中救援档**：正文子串匹配（`content LIKE '%query%'`）。

        🔴 **为什么需要这一档**：字面路（FTS5 MATCH）对**连体标识符**无能为力
        —— `StrategyCompare01(2026` 这类串切不成词元 ⇒ 恒 0 命中（生产实测的
        已知病灶）。子串匹配绕开分词，直接在正文上找。

        🔴 **只在 FTS 零命中时走**（调用点在 `search_bm25`）：有命中就**不多查**。

        🔴 **可见性不许破口**：`where_sql` 就是主路那套（标签过滤 + agent 归属
        + 活记忆 + 链头），**原样带上** ⇒ 非 primary 依然搜不到别人的正文。

        🔴 **等价物说明**：PG 侧这一档是 `pg_trgm` + GIN 索引；SQLite 没有
        trigram 扩展，数据量也小 ⇒ 直接 LIKE（顺序扫）即可，语义等价。

        返回列序与主路**逐字同形**（含 `content_tsv` 与窗口分位），调用方
        的组包代码不用分叉。
        """
        text = (query or "").strip()
        if not text:
            return []
        # SQLite 的 LIKE 默认**没有**转义符 ⇒ 显式 ESCAPE '\\'，并把
        # % _ \ 三个字符自己转义（否则用户搜 "50%" 会变成通配）。
        pattern = ("%" + text.replace("\\", "\\\\").replace("%", "\\%")
                   .replace("_", "\\_") + "%")
        try:
            with self._lock:
                cur = self._db().cursor()
                cur.execute(
                    f"SELECT f.key, f.content, f.tags, f.category, f.source, f.created, "
                    f"f.sentiment_score, f.sentiment_label, f.feedback_score, "
                    f"f.entities, f.fragment_type, f.invalid_at, f.valid_until, "
                    f"f.applicability, f.content_tsv, 0 AS bm25_pos, f.rev "
                    f"FROM ks_fragment f "
                    f"WHERE f.content LIKE ? ESCAPE '\\' AND {where_sql} "
                    f"ORDER BY f.key LIMIT ?",
                    [pattern, *params, self._bm25_limit],
                )
                return cur.fetchall()
        except Exception as e:      # noqa: BLE001 — 兜底档失败不许拖垮主路
            logger.warning("storage_sqlite: 子串兜底档失败 (%s: %s) —— 返回空结果",
                           type(e).__name__, e)
            return []

    # ------------------------------------------------------------------
    # 加权信号（批 2）
    # ------------------------------------------------------------------

    def _hot_snapshot(self, limit: int) -> Tuple[List[str], Dict[str, float]]:
        """热词榜（scope=all、未过期）+ last_seen —— 与 PG 侧同源同口径。"""
        now_ts = time.time()
        with self._lock:
            cur = self._db().cursor()
            topics = [t for (t,) in cur.execute(
                f"SELECT topic FROM ks_hot_topic WHERE scope = ? AND expire_ts > ? "
                f"ORDER BY score DESC LIMIT ?", (_TOPIC_SCOPE_ALL, now_ts, int(limit)),
            )]
            last_seen: Dict[str, float] = {}
            if topics:
                placeholders = ", ".join("?" for _ in topics)
                last_seen = {t: float(ls) for t, ls in cur.execute(
                    f"SELECT topic, last_seen FROM ks_hot_topic_seen "
                    f"WHERE topic IN ({placeholders})", topics,
                )}
        return topics, last_seen

    def _attn_snapshot(self, top_n: int) -> List[tuple]:
        """注意力榜（scope=all、未过期）—— 与 PG 侧同源同口径。"""
        with self._lock:
            return self._db().execute(
                "SELECT topic, score FROM ks_attention "
                "WHERE scope = ? AND expire_ts > ? ORDER BY score DESC LIMIT ?",
                (_TOPIC_SCOPE_ALL, time.time(), int(top_n)),
            ).fetchall()

    def match_attention(self, content: str, top_n: int = 10) -> float:
        """内容命中高注意力话题的加权值（公式 = 共用 `attention_boost_from_topics`）。"""
        if not content:
            return 1.0
        return attention_boost_from_topics(self._attn_snapshot(top_n), content,
                                           self._attention_boost_max)

    def match_hot_topics(self, text: str, limit: int = 10) -> float:
        """内容命中热词的衰减加权命中数（公式 = 共用 `hot_topic_weighted_hits`）。"""
        if not text:
            return 0.0
        topics, last_seen = self._hot_snapshot(limit)
        if not topics:
            return 0.0
        return hot_topic_weighted_hits(
            topics, last_seen, text, scoring_now_ts(),
            decay_half_days=self._hot_topic_decay_half_days,
        )

    def get_hot_topics(self, limit: int = 10, period: str = "all") -> List[Dict[str, Any]]:
        """热门话题榜；period ∈ {all, daily, weekly}（未知值回落 all，同 PG/Redis）。"""
        scope = period if period in _TOPIC_SCOPES else _TOPIC_SCOPE_ALL
        with self._lock:
            rows = self._db().execute(
                "SELECT topic, score FROM ks_hot_topic "
                "WHERE scope = ? AND expire_ts > ? ORDER BY score DESC LIMIT ?",
                (scope, time.time(), int(limit)),
            ).fetchall()
        return [{"topic": t, "count": round(float(s), 1)} for t, s in rows]

    def entity_timeline(self, entity: str, limit: int = 20) -> List[Dict[str, Any]]:
        """按时间倒序返回某实体的记忆时间线（字段与 PG 侧逐字同形）。"""
        if not entity or not entity.strip():
            return []
        with self._lock:
            rows = self._db().execute(
                "SELECT f.content, f.created, f.valid_until "
                "FROM ks_entity_timeline t JOIN ks_fragment f ON f.key = t.frag_key "
                "WHERE t.entity = ? ORDER BY t.ts DESC LIMIT ?",
                (entity.strip(), int(limit)),
            ).fetchall()
        return [
            {"content": c, "created": cr or None, "valid_until": vu or None}
            for c, cr, vu in rows
        ]

    # ------------------------------------------------------------------
    # 留桩（仍未实现）—— 显式抛错，绝不静默返回空值
    # ------------------------------------------------------------------

    def search_knn(self, query: str, tag_filter: str = "", agent_id: str = "",
                   is_primary: Optional[bool] = None,
                   visible_agents: Optional[Iterable[str]] = None,
                   since: str = "", until: str = "") -> List[Dict[str, Any]]:
        """向量检索 —— 需要 `sqlite-vec` 扩展（第 3 批可选懒加载），本批未实现。

        since/until 仅为对齐接口签名（2026-12 ks_read_temporal）；本方法必抛。

        🔴 **绝不静默返回空列表**：向量路不可用时唯一正确的形态是抛错，
        让调用方明确知道「这条路没通」。`search()` 会捕获它并降级为 BM25 单路
        （且打 WARNING）。
        """
        raise NotImplementedError(
            "sqlite backend: search_knn 需要 sqlite-vec 扩展（向量检索属第 3 批，"
            "可选懒加载依赖）。本后端当前只有 BM25 全文检索可用；"
            "请调 search_bm25/search，或安装 sqlite-vec 后再启用向量路。"
        )

    # ------------------------------------------------------------------
    # 语料维护（批 3）：同义词自动发现 + jieba 用户词典
    # ------------------------------------------------------------------

    def discover_synonyms(self, rebuild: bool = False) -> Dict[str, Any]:
        """自动发现同义词组并写入 `ks_synonym`（批 3）。

        语义基线 = `RedisStorage.discover_synonyms`；判定链（降噪筛 → 词频门槛 →
        Jaccard/共现成对 → 每词条截断 → 与已有项合并）**不再在本文件**，在
        `storage_shared` 里与 PG 侧共用同一批函数对象（见 storage_shared 的说明）。
        本方法只剩「怎么取正文 / 怎么写回表」两件后端相关的事。
        本文件是 PG 侧该方法的**基准实现**（PG 侧不再抛 NotImplementedError）。

        返回值多带 `degraded`（降级/跳过原因，非空即有 WARNING 日志）——
        铁律「不许静默跳过」：扫描覆盖不全、分词失败的条数都进这里。
        """
        self._require_ready("discover_synonyms")
        degraded: List[str] = []

        if rebuild:
            try:
                with self._write() as cur:
                    cur.execute("DELETE FROM ks_synonym")
            except StorageNotReadyError:
                raise
            except Exception as e:      # noqa: BLE001
                # 清表失败**不吞**：按增量继续（保留手动项），但留痕。
                degraded.append(f"rebuild 清空 ks_synonym 失败，本轮按增量继续: {e}")
                logger.warning("storage_sqlite: discover_synonyms(rebuild=True) 清表失败，"
                               "本轮按增量继续: %s", e)

        word_freq: Dict[str, int] = {}
        co_occur: Dict[Tuple[str, str], int] = {}
        scanned = 0
        for content in self._iter_fragment_contents(self._synonym_scan_batch):
            try:
                words = synonym_words(content)
            except Exception as e:      # noqa: BLE001
                degraded.append(f"分词失败跳过 1 条: {e}")
                logger.warning("storage_sqlite: discover_synonyms 分词失败，跳过一条正文: %s", e)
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
                with self._write() as cur:
                    # 同义词表逐行小（几十~几百），一次事务写完；JSON 串排序输出
                    # ⇒ 同语料重跑得到**逐字节相同**的表（Redis 侧从 set 直出、
                    # 顺序不定，两边对不齐的正是这里）。
                    cur.executemany(
                        "INSERT INTO ks_synonym (term, synonyms) VALUES (?, ?) "
                        "ON CONFLICT(term) DO UPDATE SET synonyms = excluded.synonyms",
                        synonym_rows(merged),
                    )
            except StorageNotReadyError:
                raise
            except Exception as e:      # noqa: BLE001
                degraded.append(f"写 ks_synonym 失败: {e}")
                logger.warning("storage_sqlite: discover_synonyms 写同义词表失败: %s", e)

        for reason in degraded:
            logger.warning("storage_sqlite: discover_synonyms 降级: %s", reason)
        return {
            "discovered_groups": discovered_groups,
            "total_terms": len(merged),
            "scanned_fragments": scanned,
            "rebuild": bool(rebuild),
            "degraded": degraded,
        }

    def generate_jieba_dict(self, output_path: str = None) -> Dict[str, Any]:
        """从碎片库 + 同义词表生成 jieba 用户词典（批 3）。

        与 `RedisStorage.generate_jieba_dict` **同一格式**：`"<词> <词频> nz\\n"`，
        即 `jieba.load_userdict()` 可直接加载的格式；默认路径同为
        `~/.config/keepsake/jieba_dict.txt`。切词与选条**共用** `storage_shared`
        （与 PG 侧同一批函数对象）；本方法只负责取正文与写文件。
        与 Redis 侧的唯一差别（更严格、不是不一致）：排序键是 `(-词频, 词)`，
        Redis 是 `(-词频)` + dict 插入序 ⇒ 同频词的行序取决于写入顺序、跨后端对不齐。
        这里固定成字典序 ⇒ 同语料重跑逐字节相同，便于机械对照。
        """
        self._require_ready("generate_jieba_dict")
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
                logger.warning("storage_sqlite: generate_jieba_dict 分词失败，跳过一条正文: %s", e)
                continue
            scanned += 1
            accumulate_word_freq(words, word_freq)

        note = self._scan_coverage_note("memory:frag:", scanned)
        if note:
            degraded.append(note)

        # 同义词表补全：term 至少算 3 次（与 Redis 侧同口径，手工词不该被词频筛掉）
        selected = jieba_dict_entries(word_freq, list(self._load_synonym_map()))
        out = Path(output_path)
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text("".join(f"{w} {f} nz\n" for w, f in selected), encoding="utf-8")
        except OSError as e:
            # 写不出词典 = 消费方（jieba）拿不到自定义词表，属**降级**必须留痕
            degraded.append(f"写词典文件失败 {out}: {e}")
            logger.error("storage_sqlite: generate_jieba_dict 写文件失败 %s: %s", out, e)

        for reason in degraded:
            logger.warning("storage_sqlite: generate_jieba_dict 降级: %s", reason)
        return {
            "written_terms": len(selected),
            "total_candidates": len(word_freq),
            "output_path": str(out),
            "degraded": degraded,
        }

    # ------------------------------------------------------------------
    # 批 3 内部件：全库正文遍历 + 覆盖度自检
    # ------------------------------------------------------------------

    def _iter_fragment_contents(self, batch: int) -> Iterator[str]:
        """分页遍历全库正文（`memory:frag:` 前缀）。

        🔴 走**维护原语**（`scan_fragment_keys` + `get_fragments_batch`）而不是
        本文件另开一条 SQL —— 同义词/词典与合并/遗忘共用同一条读路径，后端语义
        天然等价；逐条 `get_fragment` 则是 N+1 往返。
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
        把这种形态变成可辨识的返回值。
        ponytail: 一条 COUNT，无缓存；只在低频的维护入口跑，代价可忽略。
        """
        try:
            with self._lock:
                total = self._db().execute(
                    "SELECT COUNT(*) FROM ks_fragment WHERE key LIKE ? AND content <> ''",
                    (f"{prefix}%",),
                ).fetchone()[0]
        except Exception as e:      # noqa: BLE001
            return f"覆盖度自检失败（{type(e).__name__}: {e}）"
        if int(total) != int(seen):
            return f"扫描覆盖不全：扫到 {seen} 条，库内 {prefix}* 有正文者共 {total} 条"
        return ""
