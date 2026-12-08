"""切块 + 幂等 upsert —— **知识库写入的唯一判据来源**。

收编自 180 本机灌入器 `kb_ingest_v3.py`（见 `scripts/kb_ingest.py`）：切块逻辑
`split_chunks`、内容 hash 判据、`documents`/`chunks` 的落库顺序全部**逐字保持**
v3 口径，控制台的写端点（`api/routers/kb.py`）也走这里 —— 两处各切一次块，
同一篇文档在页面上的切片数和检索命中就会对不上。

**按内容类型切块**（`chunk_document` 注册表）：note/article/skill 逐字走
`split_chunks`（分类只分池子，不改粒度），link 存单块 `标题\\nURL\\n摘要`
（一张卡片一条记录，切碎会命中半截裸 URL）。类型分派与切块必须同一个函数，
否则「link 被切碎」要等到检索命中才看得见。

🔴 **本模块不碰连接、不碰事务、不碰驱动**：`upsert_document` 只往调用方给的
游标上执行 SQL，提交/回滚由调用方持有（同事务里连带删 chunks 才靠得住）。
列名/表名走 `names` 覆盖（生产表结构是默认口径；API 侧按探出来的真实列名传）。

**审核状态**（status/review_meta）：状态判据与「什么时候切块」都在这里
（`upsert_document(chunk=...)` + `patch_review_meta`），控制台端点只负责判定
「这条写入是谁发起的」并翻译 HTTP 语义 —— 与切块/幂等同一口径，不另起一套。

**归属（agent_id）**：这篇文档是**哪个代理**存进来的（凭据反查的调用方）。
列的定义（`AGENT_ID_COLUMN` / `AGENT_ID_COLUMN_DECL`）与迁移 SQL
（`AGENT_ID_MIGRATION_HINT`）**只此一处**（纪律同 `govern.registry` 的
`share_memory` 列）；写路径经 `upsert_document(agent_id=...)`，**只在 INSERT 时
写**（撞键不改归属 —— 归属是文档的身份）。控制台手建**不传**这根列 ⇒ NULL = 无主。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("keepsake.kb.ingest")

#: 手动文档的 source_type。**灌入器的死文档清理只碰 skill/skill_hk，永不碰它**
#: —— 控制台新增/导入的东西不会被当晚那轮清理扫掉。
MANUAL_SOURCE_TYPE = "manual"

# --------------------------------------------------------------------------
# 内容类型（content_type：**分内容类型**，与 source_type 分「来源」是两回事）
# --------------------------------------------------------------------------
# 统一一张 documents 表 + 一根 content_type 列：一把尺子切所有内容的后果是
# 链接卡片被当长文硬切、技能文档与手记混在一个池子里互相淹没。列有 DEFAULT，
# 存量行不补也能读；新增类型只改这里 + 注册表一行。

CONTENT_TYPE_SKILL = "skill"        # 技能灌入（含 skill_hk 来源），仅灌入器能建
CONTENT_TYPE_NOTE = "note"          # 手记/粘贴正文（现 manual 语义），界面缺省值
CONTENT_TYPE_ARTICLE = "article"    # 长文章（结构预留，本期行为与 note 逐字相同）
CONTENT_TYPE_LINK = "link"          # 链接卡片：URL + 摘要，**不切正文**
CONTENT_TYPE_IMAGE = "image"        # 图文：枚举占位，创建端点 400（依赖向量路，后置）

#: 全部合法枚举（写面校验与过滤白名单共用这一份）
CONTENT_TYPES = (CONTENT_TYPE_SKILL, CONTENT_TYPE_NOTE, CONTENT_TYPE_ARTICLE,
                 CONTENT_TYPE_LINK, CONTENT_TYPE_IMAGE)

# --------------------------------------------------------------------------
# 审核状态（status：非可信来源写入的知识文档先审后用）
# --------------------------------------------------------------------------
# 判据与列定义：status ∈ pending / effective / rejected，review_meta 存审核痕迹
# （submitted_by / submitted_at / body / dup_of / reject_reason / approved_by…）。
# 灌入器与站内会话写进来的直接 `effective`（可信来源，不劳审）；**代理身份**写进来的
# 落 `pending`，进控制台待审队列。
#
# 🔴 **pending 阶段不切块**：正文存在 review_meta.body 里，等批准时才 chunk_document
# 落 chunks —— 「先入库再等审核」等于让未经审的正文先污染检索索引，等审核人的动作
# 只是事后洗白（而 pending 的文档又被检索过滤掉了，切出来的那堆块永远没人看）。
# 代价是 documents 没有正文列这件事必须靠 review_meta 兜住（见 `patch_review_meta`）。

STATUS_PENDING = "pending"
STATUS_EFFECTIVE = "effective"
STATUS_REJECTED = "rejected"
STATUSES = (STATUS_PENDING, STATUS_EFFECTIVE, STATUS_REJECTED)

#: 缺省状态：存量行与不显式给 status 的调用方一律按「已生效」处理（老库无该列时
#: 读路径也按这个口径兜底 —— 缺列即「全 effective」）。
DEFAULT_STATUS = STATUS_EFFECTIVE

#: 缺省类型：存量行与不传 content_type 的调用方一律按手记处理
DEFAULT_CONTENT_TYPE = CONTENT_TYPE_NOTE

#: 单块字符上限（v3 同值）。中文按字符切，不是按字节。
MAX_CHUNK_LEN = 1200

# --------------------------------------------------------------------------
# 分词对齐列（chunks.text_seg）：检索分词单源在 KB 的落点
# --------------------------------------------------------------------------
# 🔴 **本模块是这根列的唯一定义处**（纪律同 `AGENT_ID_COLUMN`）。
# 列的迁移 SQL 在 `TEXT_SEG_MIGRATION_HINT`（docs/sql/20261204_kb_text_seg.sql
# 同款）；写入经 `replace_chunks`（chunk 落库的唯一路径）。
#
# 🔴 **分词口径只有一份**：`core.shared.tsv_lexemes`（与记忆侧 `content_tsv`
# 同一个函数）—— 在 KB 侧另写一份 to_tsvector/分词 =「只放宽读、禁第二副本」
# 要防的那类漂移，不许。
#
# 🔴 **为什么存「词元串」而不是直接写 tsvector**：`tsv_seg` 是
# `GENERATED ALWAYS AS to_tsvector('simple', text_seg)` 的生成列（PG 侧单点），
# Python 只喂原料。`to_tsvector('simple', "记忆 存储")` 对**已切好的词元串**
# 不再二次分词（空格即边界），索引词元 = `tsv_lexemes` 的输出逐字同形。

#: chunks 分词对齐列名。
TEXT_SEG_COLUMN = "text_seg"

#: chunks 语义向量列名（2026-12 kb_embedding_hybrid）。🔴 **本模块是这根列的
#: 唯一定义处**（纪律同 `TEXT_SEG_COLUMN` / `AGENT_ID_COLUMN`）：迁移 SQL 见
#: `KB_EMBEDDING_MIGRATION_HINT`（docs/sql/20261205_kb_embedding.sql 同款，
#: 历史列 `vec_glm_e3` 收编改名）；写入经 `replace_chunks(embedder=...)`，
#: 与 INSERT 同事务。维度 1024 = bge-m3（config `embedder` 节的登记维度），
#: 查询侧 KNN 见 kb/service.py 的 hybrid 路。
KB_EMBEDDING_COLUMN = "embedding"
#: 老库补列的迁移 SQL —— 报给人看的（生产迁移由主脑执行；完整脚本见
#: `docs/sql/20261205_kb_embedding.sql`，含 vec_glm_e3 收编改名与 HNSW 索引）。
KB_EMBEDDING_MIGRATION_HINT = (
    "DO 块收编/补列 + CREATE INDEX，见 docs/sql/20261205_kb_embedding.sql"
)
#: 老库补列的迁移 SQL —— 报给人看的（生产迁移由主脑执行；完整脚本见
#: `docs/sql/20261204_kb_text_seg.sql`，含 tsv_seg 生成列与 GIN 索引）。
TEXT_SEG_MIGRATION_HINT = (
    "ALTER TABLE chunks ADD COLUMN IF NOT EXISTS text_seg text;"
    " ALTER TABLE chunks ADD COLUMN IF NOT EXISTS tsv_seg tsvector "
    "GENERATED ALWAYS AS (to_tsvector('simple', coalesce(text_seg,''))) STORED;"
    " CREATE INDEX IF NOT EXISTS chunks_tsv_seg_idx ON chunks USING gin(tsv_seg);"
)


def chunk_text_seg(text: str) -> str:
    """chunk 正文 → 词元串（`" ".join(tsv_lexemes(text))`，写 `text_seg` 专用）。

    🔴 与查询侧（`kb/service.py` 的 `query_lexemes`）**同一个单源**的两半：
    这半是索引侧。空正文返回空串（生成列 `to_tsvector('simple','')` = 空 tsv，
    该块 tsquery 查不到 —— 与 ILIKE 路径「空正文不命中非空查询」同语义）。
    """
    from keepsake.core.shared import tsv_lexemes        # noqa: PLC0415 — 延迟导入，避免加载期环
    return " ".join(tsv_lexemes(text or ""))

#: 灌入器负责的来源类型（死文档清理范围，只此两个）。清理的**判据本身**在
#: `scripts/kb_ingest.py`（灌入器专属：按 `(source_type, meta->>'node',
#: meta->>'skill')` 元组比对 v3 的 live 集，不属"两处共用"），这里只留类型白名单。
INGEST_SOURCE_TYPES = ("skill", "skill_hk")

# --------------------------------------------------------------------------
# 归属列（documents.agent_id）：这篇文档是**哪个代理**存进来的
# --------------------------------------------------------------------------
# 🔴 **本模块是这根列的唯一定义处**（建表与补列共用同一份 ⇒ 两边不会漂），
# 纪律与 `govern.registry` 的 `share_memory` 列同款。
#:
#: 列名。
AGENT_ID_COLUMN = "agent_id"
#: 列声明：**可空** —— NULL = **无主**（历史文档全是无主：加了列也不改存量语义）。
#: 与 `share_memory` 那种 NOT NULL + 默认值不同：这里「没有值」本身就是一种状态
#: （无主 = 收紧前的公共数据）。
AGENT_ID_COLUMN_DECL = "text NULL"
#: 老库补列的迁移 SQL —— **报给人看的，不自己跑**（生产迁移由主脑执行；
#: 代码擅自 ALTER 生产表不是本项目的活）。与 `content_type` / `tags` / `status`
#: 那几条提示同款纪律。
AGENT_ID_MIGRATION_HINT = (
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS agent_id text NULL;"
)

#: 表名与列名（生产 `keepsake` 库 documents/chunks 的口径）。
#: 值是**标识符**，会拼进 SQL 文本 ⇒ 调用方传进来的覆盖值必须过白名单
#: （`api/routers/kb.py` 用的是 `_ident()`）。
DEFAULT_NAMES: Dict[str, str] = {
    "documents": "documents",
    "chunks": "chunks",
    "doc_id": "id",
    "src_type": "source_type",
    "src_key": "source_key",
    "ctype": "content_type",
    # 自由标签列。🟡 **可选列**（与 ctype 同款纪律）：老库未迁移时这根键探不到，
    # 读路径降级、写路径由调用方先确认（API 侧 `_need_tags()` 给人话 500）。
    # 灌入器不传 tags ⇒ 压根不往这根列写（技能文档恒为 '{}'，界面上不给它开打标入口）。
    "tags": "tags",
    # 审核状态与审核痕迹。🟡 同样是可选列，但**灌入器一个字都不往这两根写**
    # （不传 status ⇒ 靠列的 DEFAULT 'effective'），老库未迁移时控制台写路径
    # 由 `_need_status()` 给人话 500，读路径按「缺列 = 全 effective」降级。
    "status": "status",
    "rmeta": "review_meta",
    # 归属列（存这篇的代理 id）。🟡 **可选列**：老库未迁移时探不到这根键，
    # 读路径降级（空串=无主）、写路径由调用方先确认（不给就不碰这根列）。
    "agent": AGENT_ID_COLUMN,
    "title": "title",
    "meta": "meta",
    "hash": "content_hash",
    "updated": "updated_at",
    "chunk_doc": "document_id",
    "chunk_ord": "ord",
    "chunk_text": "text",
    "chunk_path": "source_path",
    # KB 检索分词对齐（2026-12 kb_seg_recall_fix）：chunk 正文按 `tsv_lexemes`
    # 切好的词元串。🟡 **可选列**（同上面 tags/status/agent 的纪律）：老库未迁移
    # 时这根键探不到 ⇒ 调用方不传（空串）就压根不往这根列写（读路径的
    # `tsv_seg` 探不到会退回旧 `tsv`/ILIKE，见 kb/service.py 的检索分叉）。
    "chunk_seg": TEXT_SEG_COLUMN,
    # 语义向量列（chunks.embedding，2026-12 kb_embedding_hybrid）。🟡 **可选列**
    # （同上面 chunk_seg 的纪律）：老库未迁移时这根键探不到 ⇒ 调用方不传
    # （空串）就压根不往这根列写。给键不给 embedder 同样不写（无向量可写）。
    "chunk_emb": KB_EMBEDDING_COLUMN,
}

#: 标题行（Markdown 1~4 级）—— 分段的判据
_HEADING_RE = re.compile(r"^#{1,4} ")


# --------------------------------------------------------------------------
# 切块
# --------------------------------------------------------------------------

def split_chunks(text: str, max_len: int = MAX_CHUNK_LEN) -> List[str]:
    """按「标题行前断段 + 超长硬切」把正文切成检索块（v3 原逻辑，逐字保持）。

    行为等价约定（**不许顺手优化**）：
    1. 只有遇到标题行且当前缓冲区非空时才断段 —— 连续标题行不产生空块；
    2. 每段先 `strip()`，空段丢弃；
    3. 段超长按 `max_len` **硬切**（不按句/不重叠）；
    4. 全空输入兜底返回 `[text[:max_len]]`（空串时是 `[""]`），
       保证调用方永远拿到至少一块，不会把文档写成零切片。
    """
    paras: List[str] = []
    buf = ""
    for line in (text or "").splitlines():
        if _HEADING_RE.match(line) and buf:
            paras.append(buf)
            buf = line + "\n"
        else:
            buf += line + "\n"
    if buf:
        paras.append(buf)
    out: List[str] = []
    for p in paras:
        p = p.strip()
        if not p:
            continue
        while len(p) > max_len:
            out.append(p[:max_len])
            p = p[max_len:]
        if p:
            out.append(p)
    return out or [(text or "")[:max_len]]


# --------------------------------------------------------------------------
# 按类型切块（注册表分派）
# --------------------------------------------------------------------------

def link_body(title: str, url: str, summary: str = "") -> str:
    """链接卡片的**唯一一块**正文：`标题\\nURL\\n摘要`（摘要可空 ⇒ 省略该行）。

    🟡 **刻意为之**：链接不进 `split_chunks` 的标题分段/硬切 —— 一张卡片是
    一条记录，硬切出来的后半截是断头链接（"## 标题" 段 + 裸 URL 段），
    检索命中后 snippet 是半句话。摘要再长也不切（`ponytail:` 上限即调用方
    应控的摘要长度；要放开就改成按 max_len 切并保留 URL 行作为每块前缀）。
    """
    return "\n".join(p for p in (title, url, summary) if p)


def _chunker_text(text: str, *, title: str = "", url: str = "") -> List[str]:
    """skill / note / article 共用：`split_chunks` 逐字不变（article 只是结构预留）。"""
    return split_chunks(text)


def _chunker_link(text: str, *, title: str = "", url: str = "") -> List[str]:
    """link：单块组合文本，不切正文。"""
    return [link_body(title, url, text)]


#: content_type → 切块策略。新增类型只加一行 + 上面的枚举常量。
#: 未登记的类型按「文本」处理（存量行/脏值不炸，切块永远有兜底）。
CHUNK_REGISTRY = {
    CONTENT_TYPE_SKILL: _chunker_text,
    CONTENT_TYPE_NOTE: _chunker_text,
    CONTENT_TYPE_ARTICLE: _chunker_text,
    CONTENT_TYPE_LINK: _chunker_link,
    CONTENT_TYPE_IMAGE: _chunker_text,
}


def chunk_document(text: str, content_type: str = DEFAULT_CONTENT_TYPE,
                   *, title: str = "", url: str = "") -> List[str]:
    """按内容类型切块（注册表分派）——**写路径唯一的切块入口**。

    灌入器、控制台创建/编辑都走这里（`split_chunks` 只作为注册表里的文本策略
    出现）：类型分派与切块必须同一个函数，否则「link 被切碎」这种偏差要等到
    检索命中才看得见。
    """
    return CHUNK_REGISTRY.get(content_type, _chunker_text)(text, title=title, url=url)


# --------------------------------------------------------------------------
# 内容 hash 判据（手动域：内容级幂等）
# --------------------------------------------------------------------------

def _digest(title: str, content: str) -> str:
    """`sha256(title + \\x00 + content)` —— 分隔符防 `("ab","c")` 与 `("a","bc")` 撞同键。"""
    return hashlib.sha256(f"{title or ''}\x00{content or ''}".encode("utf-8")).hexdigest()


def manual_source_key(title: str, content: str) -> str:
    """手动文档的 `source_key` = `manual:<sha256(title+content)[:12]>`。

    **内容级幂等**：同 title+content 反复导入/重复提交都落到同一行
    （`upsert_document` 判 unchanged），改一个字才换键。
    """
    return f"{MANUAL_SOURCE_TYPE}:{_digest(title, content)[:12]}"


def content_hash(title: str, content: str) -> str:
    """手动文档写进 `content_hash` 列的值（判「内容是否变过」用）。"""
    return "sha256:" + _digest(title, content)


def agent_source_key(source_type: str, title: str, content: str,
                     agent_id: str = "") -> str:
    """**代理写入**的文档键：`<source_type>:<agent_id>:<sha256(title+content)[:12]>`。

    🔴 **键里必须带归属代理 id**：`(source_type, source_key)` 是唯一约束，
    键不带代理 ⇒ 两个代理存同一篇内容会撞成**同一行**（后写的覆盖先写的，
    归属也被改写成后写的那个 —— 代理的归属被别人的写入悄悄改掉，是最难查的一类坏）。
    带归属 id ⇒ 各自一行、各自的归属；同代理同内容重复提交仍是 `unchanged`
    （内容级幂等不变）。

    无归属（`agent_id` 空）⇒ 退成 `<source_type>:<hash>`（本机手建路径）。
    """
    owner = str(agent_id or "").strip()
    digest = _digest(title, content)[:12]
    return f"{source_type}:{owner}:{digest}" if owner else f"{source_type}:{digest}"


# --------------------------------------------------------------------------
# SQL 组装
# --------------------------------------------------------------------------

def _names(names: Optional[Dict[str, str]]) -> Dict[str, str]:
    """DEFAULT_NAMES 打底 + 调用方覆盖。

    🔴 **调用方「显式摘掉的键」保持摘掉**（2026-12 kb_seg_recall_fix）：老库没有
    `text_seg` 列时，灌入器/_write_names 会从覆盖 dict 里**删掉** `chunk_seg` 键
    （探到列才给）—— 这里若用 DEFAULT_NAMES 打底就会把键**偷偷接回去**，
    replace_chunks 立刻给老库发带 text_seg 的 INSERT（UndefinedColumn）。
    区分「没给」（用默认）与「给了空值」（禁写）：键存在但值为空串/None ⇒ 该列**不写**。
    """
    merged = {**DEFAULT_NAMES, **(names or {})}
    if names is not None and "chunk_seg" not in names:
        merged.pop("chunk_seg", None)
    # 语义向量列同款纪律：调用方显式摘掉的键保持摘掉（老库无 embedding 列 ⇒
    # 列清单与改前逐字一致，绝不给老库发带 embedding 的 INSERT）。
    if names is not None and "chunk_emb" not in names:
        merged.pop("chunk_emb", None)
    return merged


def _tags_col(n: Dict[str, str]) -> str:
    """要写 tags 就必须确认这根列在：不在 ⇒ 抛，**不静默丢标签**。

    「保存成功但标签没存上」是最坏的那种坏（用户以为打了标，筛的时候找不到）。
    API 侧先用 `_need_tags()` 给人话 500（带迁移 SQL），这里只是共用层的兜底断言。
    """
    if not n.get("tags"):
        raise RuntimeError(
            "documents 表未找到 tags 列，拒绝静默丢标签；"
            "请先执行迁移：ALTER TABLE documents ADD COLUMN IF NOT EXISTS "
            "tags text[] NOT NULL DEFAULT '{}'")
    return n["tags"]


def _status_col(n: Dict[str, str]) -> str:
    """要写 status / review_meta 就必须确认这两根列在：不在 ⇒ 抛，**不静默跳过审核**。

    「保存成功但文档其实没进待审队列」是最坏的那种坏（审核面板永远看不到它，
    而它又确实被检索过滤掉了 ⇒ 等于凭空消失）。API 侧先用 `_need_status()` 给人话
    500（带迁移 SQL），这里只是共用层的兜底断言（与 `_tags_col` 同款）。
    """
    if not n.get("status"):
        raise RuntimeError(
            "documents 表未找到 status 列，拒绝把待审文档写成「已生效」；"
            "请先执行迁移：ALTER TABLE documents ADD COLUMN IF NOT EXISTS "
            "status text NOT NULL DEFAULT 'effective'")
    return n["status"]


def _rmeta_col(n: Dict[str, str]) -> str:
    """review_meta 列（提交正文与审核痕迹都存这儿；没有它 pending 文档就没正文）。"""
    if not n.get("rmeta"):
        raise RuntimeError(
            "documents 表未找到 review_meta 列，拒绝静默丢掉审核痕迹；"
            "请先执行迁移：ALTER TABLE documents ADD COLUMN IF NOT EXISTS "
            "review_meta jsonb NOT NULL DEFAULT '{}'")
    return n["rmeta"]


def _agent_col(n: Dict[str, str]) -> str:
    """要写归属就得确认这根列在：不在 ⇒ 抛，**不静默丢归属**。

    与 `_tags_col` / `_status_col` 同款纪律：「存进去了但归属没存上」是最坏的
    那种坏（代理以为这篇归自己，其实成了无主的公共数据，谁都能删）。
    """
    if not n.get("agent"):
        raise RuntimeError(
            "documents 表未找到 agent_id 列，拒绝静默丢掉归属；"
            f"请先执行迁移：{AGENT_ID_MIGRATION_HINT}")
    return n["agent"]


def _scalar(row: Any) -> Any:
    """一行取第一列（`dict_row` / `RealDictCursor` 回字典，默认游标回元组）。"""
    if isinstance(row, dict):
        return next(iter(row.values()))
    return row[0]


def _val(row: Any, key: str, idx: int) -> Any:
    """按列名取值；默认游标（回元组）时退回列序号。"""
    return row[key] if isinstance(row, dict) else row[idx]


def _count_chunks(cur: Any, schema: str, n: Dict[str, str], doc_id: Any) -> int:
    cur.execute(f"SELECT COUNT(*) FROM {schema}.{n['chunks']} "
                f"WHERE {n['chunk_doc']} = %s", [doc_id])
    row = cur.fetchone()
    return int(_scalar(row) or 0)


def chunks_count(cur: Any, schema: str, doc_id: Any,
                 names: Optional[Dict[str, str]] = None) -> int:
    """该文档当前有几块切片（回包里「改完之后切成几块」用它）。"""
    return _count_chunks(cur, schema, _names(names), doc_id)


def replace_chunks(cur: Any, schema: str, doc_id: Any, text: str,
                   *, names: Optional[Dict[str, str]] = None,
                   source_path: str = "",
                   content_type: str = DEFAULT_CONTENT_TYPE,
                   title: str = "", url: str = "",
                   embedder: Any = None,
                   revision_by: str = "") -> int:
    """删掉该文档的旧切片 + 按 `content_type` 整体重插，返回新切片条数。

    必须在调用方的事务里（删+插要么都成要么都不成）；`source_path` 写回
    source_key（v3 同款，检索结果里看得出这块来自哪个 key）。

    🔴 **切块走 `chunk_document`（按类型注册表）而不是直接 `split_chunks`**：
    link 是单块，改文档时也必须仍按 link 单块重存，否则「改个摘要把 URL 切没了」。

    🆕 text_seg（2026-12 kb_seg_recall_fix）：chunk 落库的**同一事务**里顺手把
    分词词元串写进 `names["chunk_seg"]` 那根列 —— 调用方探到列才传（`write_names`
    / 灌入器 CLI 探不到就给空串 ⇒ **老库无此列时一字不写**，向后兼容，v3 口径的
    INSERT 列清单不变）。词元串经 `chunk_text_seg`（=`tsv_lexemes` 单源），
    `tsv_seg` 生成列由 PG 自动算。

    🆕 embedding（2026-12 kb_embedding_hybrid）：**同一事务**里再把语义向量写进
    `names["chunk_emb"]` 那根列 —— 前提是**列与 embedder 两者都在**（探到列才带
    键；embedder=None ⇒ 纯词法，与改前一字不差）。🔴 **不阻断入库**：单块算向量
    异常 / 返回 None ⇒ 该行 embedding 写 NULL + warning 一次（词法检索照常可用，
    语义路缺这一块，但「存不进知识库」比「少一路召回」坏得多）。向量列名探到而
    调用方没传 embedder 时同样一字不写（没值可写的列不出现在 INSERT 里）。

    🆕 `revision_by`（2026-12 kb_traceability）：chunk 落库**同事务**收尾追加一条
    修订审计行进 `documents.meta.revisions`（`{"ts","by","chunks"}`，保留最近
    10 条）。🔴 **fail-open**：meta 列探不到 / jsonb_set 失败 ⇒ WARN + 跳过，
    **绝不阻断切块主操作**（修订史是锦上添花，正文入库才是根本）；空串按
    `"system"` 记（灌入器等没报身份的调用方）。

    🆕 **修订快照**（2026-12 kb_revision_rollback）：删旧块**之前**取改前全文，
    与审计行**同一个事务**写 `kb_doc_revisions`（seq=旧最大+1，首次改文档先补记
    「改前当前版」为 seq=1）。🔴 fail-open 与 S5 完全同款：表不存在（探表
    `to_regclass`）/ INSERT 抛 ⇒ WARN 跳过，**绝不阻断正文入库主操作**。
    """
    n = _names(names)
    _snapshot_revision(cur, schema, doc_id, n,
                       content_type=content_type, by=revision_by)
    cur.execute(f"DELETE FROM {schema}.{n['chunks']} WHERE {n['chunk_doc']} = %s",
                [doc_id])
    rows = [(doc_id, i, c, source_path)
            for i, c in enumerate(chunk_document(text, content_type, title=title, url=url))]
    seg_col = n.get("chunk_seg") or ""
    emb_col = n.get("chunk_emb") or ""
    # 列在但没给 embedder ⇒ 与「列不在」同形：一字不写（纯词法，改前行为）
    if emb_col and embedder is None:
        emb_col = ""
    warned = False
    for row in rows:
        vec: Optional[List[float]] = None
        if emb_col:
            try:
                vec = embedder.get_embedding(row[2])
            except Exception as e:                # noqa: BLE001 —— 单块失败不阻断入库
                if not warned:
                    logger.warning("kb.ingest: chunk embedding 失败（该行写 NULL，"
                                   "入库照常）：%s", e)
                    warned = True
                vec = None
            if vec is None and not warned:
                logger.warning("kb.ingest: embedder 返回 None（该行 embedding 写 NULL，"
                               "入库照常）")
                warned = True
        if seg_col and emb_col:
            # 分词列与向量列都在：v3 四字段 + text_seg + embedding（同一条 INSERT）
            cur.execute(f"INSERT INTO {schema}.{n['chunks']}"
                        f"({n['chunk_doc']}, {n['chunk_ord']}, {n['chunk_text']}, "
                        f"{n['chunk_path']}, {seg_col}, {emb_col}) "
                        f"VALUES(%s, %s, %s, %s, %s, %s::vector)",
                        (*row, chunk_text_seg(row[2]),
                         _vector_literal(vec) if vec else None))
        elif seg_col:
            # 分词列在：四个 v3 字段 + text_seg 一起落（同一条 INSERT，同一事务）
            cur.execute(f"INSERT INTO {schema}.{n['chunks']}"
                        f"({n['chunk_doc']}, {n['chunk_ord']}, {n['chunk_text']}, "
                        f"{n['chunk_path']}, {seg_col}) "
                        f"VALUES(%s, %s, %s, %s, %s)",
                        (*row, chunk_text_seg(row[2])))
        elif emb_col:
            cur.execute(f"INSERT INTO {schema}.{n['chunks']}"
                        f"({n['chunk_doc']}, {n['chunk_ord']}, {n['chunk_text']}, "
                        f"{n['chunk_path']}, {emb_col}) "
                        f"VALUES(%s, %s, %s, %s, %s::vector)",
                        (*row, _vector_literal(vec) if vec else None))
        else:
            cur.execute(f"INSERT INTO {schema}.{n['chunks']}"
                        f"({n['chunk_doc']}, {n['chunk_ord']}, {n['chunk_text']}, {n['chunk_path']}) "
                        f"VALUES(%s, %s, %s, %s)", row)
    _append_revision(cur, schema, doc_id, n, by=revision_by, chunks=len(rows))
    return len(rows)


#: 修订审计保留条数（最近 10 条，丢最旧）—— 任务书口径，改这里即改全局。
REVISIONS_KEEP = 10

# --------------------------------------------------------------------------
# 修订快照表（2026-12 kb_revision_rollback）：回滚的正文真源
# --------------------------------------------------------------------------
# S5 的审计行只记 `{ts,by,chunks}` 计数，没存内容 —— 改坏了恢复不回来。
# 本期把「回滚」补全：`replace_chunks` 每次重灌**前**的旧正文快照落进
# `kb_doc_revisions`（seq 每文档递增，每文档保留最近 REVISIONS_KEEP 条），
# 控制台回滚端点从这儿取快照走正常更新链写回。
#
# 🔴 **列定义只此一处**（纪律同 AGENT_ID_COLUMN / TEXT_SEG_COLUMN）；迁移 SQL 见
# `KB_REVISIONS_MIGRATION_HINT`（docs/sql/20261207_kb_revisions.sql 同款）。
#
# 🔴 **fail-open 与 S5 完全同款**：表不存在（老库未迁移）⇒ 探表 `to_regclass`
# 返回 NULL，一个字都不发；INSERT 抛 ⇒ WARN + 跳过，**绝不阻断正文入库主操作**
# （快照是锦上添花，入库才是根本 —— 同一事务里也不能让快照的失败拖死主操作）。

#: 修订快照表名（迁移 SQL `20261207_kb_revisions.sql` 的落点）。
KB_REVISIONS_TABLE = "kb_doc_revisions"

#: 快照保留条数：与审计行 REVISIONS_KEEP 同一个 10（一段口径，改一处即改两处）。
REVISION_SNAPSHOT_KEEP = 10

#: 快照写不进时的人话迁移提示（控制台/日志都贴它，不裸报 UndefinedTable）。
KB_REVISIONS_MIGRATION_HINT = (
    "CREATE TABLE IF NOT EXISTS kb_doc_revisions ("
    "doc_id bigint NOT NULL, seq int NOT NULL, body text, content_type text, "
    "ts timestamptz NOT NULL DEFAULT now(), by text, PRIMARY KEY (doc_id, seq)); "
    "CREATE INDEX IF NOT EXISTS kb_doc_revisions_doc_seq_idx "
    "ON kb_doc_revisions (doc_id, seq DESC)")


def _append_revision(cur: Any, schema: str, doc_id: Any,
                     n: Dict[str, str], *, by: str, chunks: int) -> None:
    """往 `documents.meta.revisions` 追加一条修订审计行（**fail-open**）。

    与 chunk INSERT 同事务、同一个 cur（调用方的连接持有提交权）。meta 列探不到
    （老库未迁移）⇒ 一个字都不发；jsonb_set 执行失败 ⇒ WARN + 跳过 ——
    「修订史没记上」绝不把「切块入库」拖死。

    条目形状：`{"ts": <UTC ISO>, "by": <操作者>, "chunks": <本次块数>}`；
    追加后截到最近 `REVISIONS_KEEP` 条（`jsonb_path_query_array` 取尾段，
    丢最旧；数组不足保留数时整段原样返回，越界安全）。
    """
    meta_col = n.get("meta") or ""
    if not meta_col:
        return                                  # 老库无 meta 列：修订史整个不存在，跳过
    entry = json.dumps({"ts": _now_iso(), "by": str(by or "") or "system",
                        "chunks": int(chunks)}, ensure_ascii=False)
    try:
        cur.execute(
            f"UPDATE {schema}.{n['documents']} SET {meta_col} = "
            f"jsonb_set(COALESCE({meta_col}, '{{}}'::jsonb), '{{revisions}}', "
            f"jsonb_path_query_array("
            f"COALESCE({meta_col}->'revisions', '[]'::jsonb) || %s::jsonb, "
            f"'$[(last-{REVISIONS_KEEP - 1}) to last]')) "
            f"WHERE {n['doc_id']} = %s",
            [entry, doc_id])
    except Exception as e:                      # noqa: BLE001 —— fail-open：主操作照常
        logger.warning("kb.ingest: 修订审计行追加失败（跳过，切块照常）：%s", e)


def _now_iso() -> str:
    """修订条目的时间戳（UTC ISO，与 service 层审核痕迹同款口径）。"""
    from datetime import datetime, timezone     # noqa: PLC0415 —— 延迟导入，免顶层新增
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _snapshot_body(cur: Any, schema: str, doc_id: Any, n: Dict[str, str]) -> str:
    """改前正文快照 = 全部切片按 ord 拼接（与读接口 `get_document.content` 同口径）。

    🔴 必须在 DELETE 旧 chunks **之前**调（`replace_chunks` 开头），删完就没原料了。
    待审/空文档 0 块 ⇒ 空串（首次重灌前的 pending 文档正文还在 review_meta 里，
    那份由审核痕迹兜着，快照不重复管）。
    """
    cur.execute(f"SELECT {n['chunk_text']} FROM {schema}.{n['chunks']} "
                f"WHERE {n['chunk_doc']} = %s ORDER BY {n['chunk_ord']} ASC", [doc_id])
    return "\n\n".join(str(_val(r, n["chunk_text"], 0)) for r in cur.fetchall())


def _snapshot_revision(cur: Any, schema: str, doc_id: Any, n: Dict[str, str],
                       *, content_type: str, by: str) -> None:
    """把改前旧正文快照写 `kb_doc_revisions`（**fail-open，与 S5 完全同款**）。

    seq 判据（任务书口径）：seq = 旧最大 seq + 1（`COALESCE(MAX(seq),0)+1`）；
    **首次改文档**时表里无该 doc 的历史 ⇒ MAX 为 0，seq 自然落 1 —— 那条就是
    **改前当前版**（快照在 DELETE 之前取，取到的正是要被覆盖的这份正文）。
    之后每次重灌各追加一条；回滚写回也是一次重灌 ⇒ 自身也进历史（回滚可再回滚）。

    🔴 探表用 `to_regclass`：老库无表 ⇒ 一个 INSERT 都不发（零改动）+ WARN 一条
    （提个醒去跑迁移）。取正文 / INSERT / 截尾 DELETE 抛 ⇒ WARN + 跳过 ——
    🔴 **整个快照块（含取改前正文）都在 try 里**：任何一步失败都**绝不阻断正文
    入库主操作**（同一事务里抛出去会把整次入库回滚，正是 S5 纪律要防的
    「锦上添花拖死根本」）。

    截尾：INSERT 后 `DELETE ... WHERE seq <= MAX(seq) - 保留数`（每文档只留
    最近 `REVISION_SNAPSHOT_KEEP` 条，丢最旧）。
    """
    try:
        # 改前正文 = 当前全部切片按序拼接（必须在 DELETE 之前取，删完就没原料了）
        body = _snapshot_body(cur, schema, doc_id, n)
        cur.execute("SELECT to_regclass(%s) IS NOT NULL AS ok",
                    [f"{schema}.{KB_REVISIONS_TABLE}"])
        row = cur.fetchone()
        if not (row and _scalar(row)):
            logger.warning("kb.ingest: 修订快照表不存在（老库未迁移，快照跳过、切块照常；"
                           "需迁移表见 %s）", KB_REVISIONS_MIGRATION_HINT)
            return
        cur.execute(f"SELECT COALESCE(MAX(seq), 0) AS top "
                    f"FROM {schema}.{KB_REVISIONS_TABLE} WHERE doc_id = %s", [doc_id])
        top = int(_scalar(cur.fetchone()) or 0)
        cur.execute(f"INSERT INTO {schema}.{KB_REVISIONS_TABLE}"
                    f"(doc_id, seq, body, content_type, by) VALUES(%s, %s, %s, %s, %s)",
                    [doc_id, top + 1, body, content_type, str(by or "") or "system"])
        # 截尾：只留最近 REVISION_SNAPSHOT_KEEP 条（seq <= max-保留数 的全删）
        cur.execute(f"DELETE FROM {schema}.{KB_REVISIONS_TABLE} "
                    f"WHERE doc_id = %s AND seq <= (SELECT MAX(seq) - %s "
                    f"FROM {schema}.{KB_REVISIONS_TABLE} WHERE doc_id = %s)",
                    [doc_id, REVISION_SNAPSHOT_KEEP, doc_id])
    except Exception as e:              # noqa: BLE001 —— fail-open：主操作照常
        logger.warning("kb.ingest: 修订快照写入失败（跳过，切块照常；需迁移表见 %s）：%s",
                       KB_REVISIONS_MIGRATION_HINT, e)


def _vector_literal(vec: Sequence[float]) -> str:
    """向量 → pgvector 文本字面量（`[1.0,2.0]`），经 `%s::vector` 转型。

    与记忆侧（core/pg.py `_vector_literal`）同款口径：pgvector 的 Python 适配器
    本机没装，psycopg 原生把 text 按 `::vector` 转型，零新依赖。
    """
    return "[" + ",".join(repr(float(x)) for x in vec) + "]"


def upsert_document(cur: Any, schema: str, *, source_type: str, source_key: str,
                    title: str, meta: Optional[Dict[str, Any]], content_hash: str,
                    text: str, names: Optional[Dict[str, str]] = None,
                    content_type: str = DEFAULT_CONTENT_TYPE,
                    url: str = "", tags: Optional[Sequence[str]] = None,
                    status: Optional[str] = None, chunk: bool = True,
                    agent_id: Optional[str] = None,
                    embedder: Any = None,
                    revision_by: str = "") -> Tuple[str, Any, int]:
    """按 `(source_type, source_key)` 幂等落一篇文档，返回 `(状态, doc_id, 切片数)`。

    状态判据与 v3 同款，三种：
    * `unchanged`：同键且 `content_hash` 没变 ⇒ **提前返回，连 INSERT 都不发**
      （夜间全量跑的快路径：别把没改的文档重切成新的切片、别刷新 updated_at）；
    * `added`   ：新键；
    * `updated` ：键在但 hash 变了 ⇒ 改行 + 删旧 chunks + 重插。

    `meta` 序列化成 jsonb（v3 同款 `%s::jsonb`）；`updated_at` 交给库里的 `now()`。

    🔴 `content_type` 显式随 INSERT 写死（不走列 DEFAULT）：DEFAULT 只保证
    **存量/别的写入方**能落，本函数的值是调用方的判断（灌入器=skill、控制台按
    用户选的类型），靠 DEFAULT 兜底等于把这判断丢掉。

    🆕 `tags`：🔴 **`None` = 不碰这根列**（灌入器口径：技能文档恒为 `{}`，
    灌入器一个字都不往这写，界面上也不给它开打标入口）；给了列表才整列覆盖写
    （**替换不是追加**，净化已在上游做完）。`%s::text[]` 显式 cast：PG 推不出
    Python 列表的类型，不写 cast 要么驱动乱适配、要么 `could not determine
    data type of parameter`。

    🆕 `status`（审核状态）：**`None` = 不碰这根列**（灌入器与站内会话都走这条 ——
    可信来源直进 effective，不劳审；老库未迁移时它们照样能写）。给了就整列写死，
    并参与 ON CONFLICT 的 SET：**内容变了的代理重提交会把这一行重新打回 pending**
    （新正文还没人看过，不能沿用旧正文的批准）。取值非法直接抛，不写进库里。

    🆕 `chunk=False`：**不切块**（pending 阶段的专用姿势）。返回的切片数是 0，
    正文改由调用方存进 review_meta.body，等批准时才 `replace_chunks` ——
    未经审的正文不落 chunks，检索索引就不会被它污染。

    🆕 `agent_id`：**`None` = 不碰这根列**（站内手建路径：库里留着 NULL = 无主，
    存量语义不变）；给了就在 **INSERT 时**写死归属（**不进 ON CONFLICT 的 SET** ——
    归属是这篇文档的身份，撞键时那一行已经有个归属了，不许被后来的写入改掉）。

    🆕 `revision_by`：透传给 `replace_chunks`（修订审计行的操作者；切块路径只有
    那一处）。
    """
    n = _names(names)
    if status is not None and status not in STATUSES:
        raise RuntimeError(f"非法 status：{status!r}（只能是 {list(STATUSES)}）")
    cur.execute(f"SELECT {n['doc_id']}, {n['hash']} FROM {schema}.{n['documents']} "
                f"WHERE {n['src_type']} = %s AND {n['src_key']} = %s",
                [source_type, source_key])
    row = cur.fetchone()
    if row is not None and _val(row, n["hash"], 1) == content_hash:
        return ("unchanged", _val(row, n["doc_id"], 0),
                _count_chunks(cur, schema, n, _val(row, n["doc_id"], 0)))
    cols = [n["src_type"], n["src_key"], n["title"], n["meta"],
            n["hash"], n["ctype"], n["updated"]]
    vals = "%s, %s, %s, %s::jsonb, %s, %s, now()"
    params: List[Any] = [source_type, source_key, title,
                         json.dumps(meta or {}, ensure_ascii=False), content_hash, content_type]
    sets = [f"{n['title']} = EXCLUDED.{n['title']}",
            f"{n['meta']} = EXCLUDED.{n['meta']}",
            f"{n['hash']} = EXCLUDED.{n['hash']}",
            f"{n['ctype']} = EXCLUDED.{n['ctype']}",
            f"{n['updated']} = now()"]
    if tags is not None:
        tcol = _tags_col(n)
        cols.append(tcol)
        vals += ", %s::text[]"
        params.append(list(tags))
        sets.append(f"{tcol} = EXCLUDED.{tcol}")
    if status is not None:
        scol = _status_col(n)
        cols.append(scol)
        vals += ", %s::text"
        params.append(status)
        sets.append(f"{scol} = EXCLUDED.{scol}")
    if agent_id is not None:
        acol = _agent_col(n)
        cols.append(acol)
        vals += ", %s::text"
        params.append(str(agent_id))
        # 🔴 **归属只在 INSERT 时写**（不进 ON CONFLICT 的 SET）：归属是这篇文档的
        # **身份**，写进去就不该被后来的写入悄悄改掉 —— 键相同（内容级幂等）时
        # 那一行已经有个归属了，改它等于「别人的文档被我抢了归属」。
    cur.execute(
        f"INSERT INTO {schema}.{n['documents']}"
        f"({', '.join(cols)}) VALUES({vals}) "
        f"ON CONFLICT ({n['src_type']}, {n['src_key']}) DO UPDATE "
        f"SET {', '.join(sets)} "
        f"RETURNING {n['doc_id']}", params)
    doc_id = _scalar(cur.fetchone())
    if not chunk:
        return ("updated" if row is not None else "added"), doc_id, 0
    count = replace_chunks(cur, schema, doc_id, text, names=names, source_path=source_key,
                           content_type=content_type, title=title, url=url,
                           embedder=embedder, revision_by=revision_by)
    return ("updated" if row is not None else "added"), doc_id, count


def patch_review_meta(cur: Any, schema: str, doc_id: Any,
                      patch: Dict[str, Any], *, names: Optional[Dict[str, str]] = None) -> None:
    """把 `patch` **合并**进该文档的 `review_meta`（jsonb `||`，不覆盖已有键）。

    合并而不是整列替换：审核痕迹是**累积**的（谁提交、什么时候、驳回理由、谁批准），
    整列覆盖会在第二次动作时把第一次的痕迹抹掉 —— 台账就成了一条。
    必须与状态改动同事务（调用方的连接持有提交权）。
    """
    n = _names(names)
    cur.execute(f"UPDATE {schema}.{n['documents']} SET {_rmeta_col(n)} = "
                f"COALESCE({_rmeta_col(n)}, '{{}}'::jsonb) || %s::jsonb "
                f"WHERE {n['doc_id']} = %s",
                [json.dumps(patch or {}, ensure_ascii=False), doc_id])


def lookup_content_hash(cur: Any, schema: str, *, source_type: str, source_key: str,
                        names: Optional[Dict[str, str]] = None) -> Optional[str]:
    """只读地取同 `(source_type, source_key)` 那行的 `content_hash`，没有 ⇒ None。

    导入的 dry-run 用它判「会不会是 unchanged」，**不写任何一行**。
    """
    n = _names(names)
    cur.execute(f"SELECT {n['hash']} FROM {schema}.{n['documents']} "
                f"WHERE {n['src_type']} = %s AND {n['src_key']} = %s",
                [source_type, source_key])
    row = cur.fetchone()
    return None if row is None else _scalar(row)


def update_document(cur: Any, schema: str, doc_id: Any, *, title: str,
                    source_key: str, content_hash: Optional[str] = None,
                    names: Optional[Dict[str, str]] = None,
                    tags: Optional[Sequence[str]] = None,
                    status: Optional[str] = None) -> None:
    """按 **id** 改文档行（控制台改文档走这条，不走 `upsert_document`）。

    🔴 **必须按 id 改**：手动域的 `source_key` 是 `sha256(title+content)` 派生，
    改正文/标题后键会变 —— 按新键 upsert 会**另起一行**、把旧行留成孤儿文档。
    这里同时把 `source_key` 改成新值，于是「改完之后再导一次同一篇」仍然是
    命中同一行（内容级幂等不破）。`content_hash=None` 表示只改标题。

    撞上已存在的键 ⇒ 驱动抛 UniqueViolation，**由调用方翻译成 409**
    （别在这里吞成「更新成功」，那会静默把两篇合成一篇）。

    🆕 `tags=None` 表示**不动标签**（只改标题/正文时零影响）；给了列表就是
    **整体替换**（不是追加 —— 见 `upsert_document` 同款语义）。

    🆕 `status=None` 表示**不动审核状态**（站内会话改文档：现行为零变化）；
    代理改了正文才给 `pending`，把这一行打回待审队列。
    """
    n = _names(names)
    if status is not None and status not in STATUSES:
        raise RuntimeError(f"非法 status：{status!r}（只能是 {list(STATUSES)}）")
    sets = [f"{n['title']} = %s", f"{n['src_key']} = %s", f"{n['updated']} = now()"]
    params: List[Any] = [title, source_key]
    if content_hash is not None:
        sets.append(f"{n['hash']} = %s")
        params.append(content_hash)
    if tags is not None:
        sets.append(f"{_tags_col(n)} = %s::text[]")
        params.append(list(tags))
    if status is not None:
        sets.append(f"{_status_col(n)} = %s::text")
        params.append(status)
    params.append(doc_id)
    cur.execute(f"UPDATE {schema}.{n['documents']} SET {', '.join(sets)} "
                f"WHERE {n['doc_id']} = %s", params)


def load_document(cur: Any, schema: str, doc_id: Any, *,
                  names: Optional[Dict[str, str]] = None) -> Optional[Dict[str, Any]]:
    """取一行文档，**返回逻辑键**（`id`/`source_type`/`source_key`/`title`/
    `content_hash`/`content_type`/`status`/`agent_id`），不存在 ⇒ None。
    调用方不用关心真实列名。

    🟡 `content_type` / `status` / `agent_id` 是**可选投影**：`names["ctype"]` /
    `names["status"]` / `names["agent"]` 为假值（调用方探到表里没这列）时
    SELECT `''` —— 老库未迁移时读路径照常返回，不裸炸（写路径另由 `_write_names`
    的必需列判据挡住，见 `routers/kb.py`）。
    🔴 缺 status 列时这里给 `effective`：**缺列 = 全 effective**（存量行全可见，
    与未迁移时的既有行为一字不差）。
    🔴 缺 agent_id 列时这里给空串 = **无主**（与「库里就是 NULL」同义）——
    存量文档全是无主，缺列不能把可见性判成「不可见」。

    🆕 `meta`（2026-12 kb_traceability）：整列原样带回（dict / None 都不加工）——
    修订史计数（`meta.revisions`）与 link 的 url/summary 都从这儿读；旧形状 jsonb
    驱动给回字符串时由调用方归一（不在这儿猜类型）。meta 是**必需列**（`pick`
    判据），探不到⇒ KeyError 会当场炸 —— 走 `_val` 同款兜底（None 不炸）。
    """
    n = _names(names)
    # 显式 AS：dict_row 拿的是列名，裸 `SELECT ''` 的键是 "?column?"，取不到
    sel_ctype = f"{n['ctype']} AS content_type" if n.get("ctype") else "'' AS content_type"
    sel_status = f"{n['status']} AS status" if n.get("status") else "'' AS status"
    sel_agent = f"{n['agent']} AS agent_id" if n.get("agent") else "'' AS agent_id"
    cur.execute(f"SELECT {n['doc_id']}, {n['src_type']}, {n['src_key']}, "
                f"{n['title']}, {n['hash']}, {sel_ctype}, {sel_status}, {sel_agent}, "
                f"{n['meta']} AS meta "
                f"FROM {schema}.{n['documents']} WHERE {n['doc_id']} = %s", [doc_id])
    row = cur.fetchone()
    if row is None:
        return None
    return {"id": _val(row, n["doc_id"], 0),
            "source_type": _val(row, n["src_type"], 1),
            "source_key": _val(row, n["src_key"], 2),
            "title": _val(row, n["title"], 3),
            "content_hash": _val(row, n["hash"], 4),
            "content_type": _val(row, "content_type", 5) or DEFAULT_CONTENT_TYPE,
            "status": _val(row, "status", 6) or DEFAULT_STATUS,
            "agent_id": str(_val(row, "agent_id", 7) or ""),
            "meta": _val(row, "meta", 8)}


def document_chunks(cur: Any, schema: str, doc_id: Any, *,
                    names: Optional[Dict[str, str]] = None) -> List[str]:
    """按 ord 取该文档的切片正文（备份快照 / 导出的 `chunks` 字段用）。"""
    n = _names(names)
    cur.execute(f"SELECT {n['chunk_text']} FROM {schema}.{n['chunks']} "
                f"WHERE {n['chunk_doc']} = %s ORDER BY {n['chunk_ord']} ASC",
                [doc_id])
    rows = cur.fetchall()
    return [str(_val(r, n["chunk_text"], 0)) for r in rows]


def delete_document(cur: Any, schema: str, doc_id: Any, *,
                    names: Optional[Dict[str, str]] = None) -> int:
    """删 chunks + 删 documents，返回删掉的文档数（调用方的事务里）。

    先 chunks 后 documents：不依赖外键上的 `ON DELETE CASCADE` —— 生产表不一定建了。
    """
    n = _names(names)
    cur.execute(f"DELETE FROM {schema}.{n['chunks']} WHERE {n['chunk_doc']} = %s",
                [doc_id])
    cur.execute(f"DELETE FROM {schema}.{n['documents']} WHERE {n['doc_id']} = %s "
                f"RETURNING {n['doc_id']}", [doc_id])
    row = cur.fetchone()
    return 0 if row is None else 1
