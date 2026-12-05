"""知识库的**数据层**与**代理面**服务（FastAPI-free）。

这一层是控制台路由（`keepsake.api.routers.kb`，人看的那一面）与 MCP 工具面
（`keepsake.mcp_server.tools` 的 `kb_store` / `kb_search` / `kb_get` /
`kb_remove`，代理用的那一面）**共用**的那一份：连接、探列、写事务、切块、
归属、可见性、删除判据，全在这里或 `keepsake.kb.ingest`（写判据的唯一来源）。

🔴 **这一层不 import fastapi**：MCP 服务只依赖 `mcp` + 存储后端，控制台的
fastapi 是**可选依赖**（`pyproject.toml` 里没有它）—— 代理侧的知识库工具
不能因为「这台机器没装控制台」就整个 import 失败。所以错误类型是本模块的
`KbError`（code + 人话 + 状态码），控制台在 `api/app.py` 里把它转成与
`HTTPException` **逐字同形**的 JSON，MCP 工具面把它转成 `ToolError`。
⇒ 代理看到的与人在控制台看到的是同一件事。

🔴 **归属与可见性用治理面那一把尺子**（`keepsake.govern.visibility`）：
`visible_agent_ids`（看得见谁的） / `can_remove_fragment`（能删谁的）——
不在这儿另发明一套。🔴 **kb 旗分旗**（2026-11 ks_share_kb）：知识库面读
`share_kb` 那一列（与记忆面的 `share_memory` **解耦**），**结构同尺**；
记忆面一个字节都不改（口径共用 ≠ 改记忆面）。

## 三条不可省的纪律

1. **写路径只经 `keepsake.kb.ingest`**：切块 / 内容 hash / 幂等键 / 审核
   status 链都在那儿（与控制台、灌入器 CLI 同一个函数对象）。
2. **列名不写死**：表结构在知识库 PG 里，不在本仓库 ⇒ 启动后按
   `information_schema` 探一次真实列名再拼查询，标识符过白名单正则。
3. **老库缺列 ⇒ 降级或人话报错，绝不裸崩**：读路径降级（缺列 = 没有这根列的
   语义），写路径给带迁移 SQL 的人话错误。
"""

from __future__ import annotations

import logging
import re
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from keepsake.api import audit, config
from keepsake.core.reranker import MAX_RERANK_DOCS, reranker_from_config
from keepsake.core.shared import query_lexemes, tsv_lexemes
from keepsake.govern.registry import SHARE_KB_COLUMN
from keepsake.govern.visibility import can_remove_fragment, visible_agent_ids
from keepsake.kb import ingest

logger = logging.getLogger("keepsake.kb.service")

__all__ = [
    "KbError",
    "clean_tags",
    "connect",
    "get_document",
    "kb_embedder",
    "remove_document",
    "rrf_fuse",
    "search_documents",
    "store_document",
    "table_columns",
    "visible_scope",
    "write_conn",
    "write_names",
]


class KbError(Exception):
    """知识库层的错误：`code`（错误码）+ `message`（人话）+ `status`（HTTP 状态码）。

    控制台路由把它转成 `{"detail": {"error": code, "message": message}}`
    （`api/app.py` 的异常处理器），MCP 工具面把它转成 `ToolError`（只带人话）。
    🔴 message 里**不许**出现连接串 / 口令 / 完整凭据。
    """

    def __init__(self, code: str, message: str, status: int = 500) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# --------------------------------------------------------------------------
# 列名候选（探到哪个用哪个；探不到就降级或人话报错）
# --------------------------------------------------------------------------
#: 标识符白名单：小写字母/数字/下划线，且不以数字开头。
_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")

_CAND_TEXT = ("content", "text", "body", "chunk_text", "page_content")
_CAND_ID = ("id", "chunk_id", "key", "uuid")
_CAND_DOC = ("doc_id", "document_id", "doc", "knowledge_id")
_CAND_TITLE = ("title", "name", "doc_title", "document_title")
_CAND_TSV = ("content_tsv", "tsv", "search_vector", "content_vector_ts")
#: 分词对齐列（chunks.text_seg，2026-12 kb_seg_recall_fix）。**可选探测**：
#: 老库未迁移时探不到 ⇒ 查询侧退回旧 `tsv`/ILIKE 路径（fail-open）。
_CAND_TSV_SEG = (ingest.TEXT_SEG_COLUMN,)
#: 语义向量列（chunks.embedding，2026-12 kb_embedding_hybrid）。**可选探测**：
#: 老库未迁移时探不到 ⇒ 语义路整个放弃、行为与改前一字不差（fail-open）。
_CAND_EMB = (ingest.KB_EMBEDDING_COLUMN,)

#: hybrid 检索逃生门（config `retrieval.kb_hybrid`，缺省 true）。读法随
#: `retrieval` 节既有惯例（core.shared / govern.registry 同款：`cfg.get("retrieval")`
#: 非字典 ⇒ 当没配）。false ⇒ 强制走 seg 路（语义路整个放弃）。
KB_HYBRID_DEFAULT = True
#: documents 表的时间列（可选）：探到就用，探不到就留空串 —— 时间列不是识别表结构的硬要求
_CAND_TIME = ("updated_at", "modified_at", "last_modified_at", "updated", "created_at", "date")

# ---- 写端点要的列（**必需**：探不到就报错，不许拿别的列凑合着写）----
_CAND_SRC_TYPE = ("source_type",)
_CAND_SRC_KEY = ("source_key",)
_CAND_META = ("meta",)
_CAND_HASH = ("content_hash",)
_CAND_ORD = ("ord", "ordinal", "seq", "chunk_no")
_CAND_SRC_PATH = ("source_path", "path", "key")

#: 内容类型列（documents）。**可选探测**：老库未迁移时读路径 SELECT '' 降级。
_CAND_CTYPE = ("content_type",)
#: 自由标签列（documents）。**可选探测**：同上。
_CAND_TAGS = ("tags",)
#: 审核状态与审核痕迹（documents）。**可选探测**：同上。
_CAND_STATUS = ("status",)
_CAND_RMETA = ("review_meta",)
#: 归属列（documents）：存这篇的代理 id。**可选探测**：老库未迁移时全库无主。
_CAND_AGENT_ID = (ingest.AGENT_ID_COLUMN,)

#: 来源类型的合法形态（只作为 WHERE 参数值校验，挡住 `'; drop` 这类噪声）
SOURCE_TYPE_RE = _IDENT_RE

#: **代理写入**允许的来源类型（`store_document` 的白名单）。
#:
#: 🔴 `skill` / `skill_hk` **不在里面**：那是夜间灌入器的地盘（代理写进去的文档
#: 会被死文档清理扫掉，等于凭空丢数据）。`agent` = 代理域（默认）；`manual` =
#: 控制台手建域（代理写进去的，控制台也能改删 —— 那是管理员的地盘，允许）。
AGENT_WRITABLE_SOURCE_TYPES = ("agent", "manual")

#: 老库未迁移各列时的修复 SQL —— **报给人看的，不自己跑**
#: （生产迁移由主脑执行；代码擅自 ALTER 生产表不是本项目的活）。
_CTYPE_MIGRATION_HINT = (
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS content_type text NOT NULL DEFAULT 'note'; "
    "UPDATE documents SET content_type='skill' WHERE source_type IN ('skill','skill_hk'); "
    "CREATE INDEX IF NOT EXISTS idx_documents_content_type ON documents(content_type);"
)
_TAGS_MIGRATION_HINT = (
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS tags text[] NOT NULL DEFAULT '{}'; "
    "CREATE INDEX IF NOT EXISTS idx_documents_tags_gin ON documents USING gin(tags);"
)
_STATUS_MIGRATION_HINT = (
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS status text NOT NULL DEFAULT 'effective'; "
    "ALTER TABLE documents ADD COLUMN IF NOT EXISTS review_meta jsonb NOT NULL DEFAULT '{}'; "
    "CREATE INDEX IF NOT EXISTS idx_documents_status ON documents(status);"
)

#: 标签净化后的硬上限（前端即时提示引的就是这两个数 —— 一处定、两处抄，勿各自写死）
TAG_MAX_ITEMS = 12
TAG_MAX_LEN = 32

#: 控制字符（含 `\n` `\r` `\t` `\0`）—— 一律拒：标签要渲成 chip、还要进导出文件，
#: 串进换行/制表能把版面和 JSONL 行一起搞坏。
_TAG_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")

#: 列名缓存（进程级，只读 information_schema）。
_COLS_CACHE: Dict[str, Dict[str, set]] = {}
_COLS_LOCK = threading.Lock()


# --------------------------------------------------------------------------
# 连接 / 探列
# --------------------------------------------------------------------------

def ident(name: str) -> str:
    """标识符过白名单才允许进 SQL 文本（表名/列名无法参数化，只能这样拦）。"""
    if not _IDENT_RE.match(name):
        raise KbError("bad_identifier", f"非法标识符：{name}")
    return name


def _dsn() -> str:
    dsn = config.pg_dsn()
    if not dsn:
        raise KbError("kb_unconfigured",
                      f"知识库连接串未配置（{config.PG_DSN_ENV}）")
    return dsn


def _pg() -> Tuple[Any, Any]:
    """返回 (驱动模块, 行工厂)。psycopg2 优先，退 psycopg3 —— 两版 API 基本同构。

    🔴 **两版都要求显式 `import` 子模块**：`import psycopg2` 不会加载
    `psycopg2.extras`，直接取 `.RealDictCursor` 会裸炸
    `AttributeError: module 'psycopg2' has no attribute 'extras'`；
    psycopg3 同理（`psycopg.rows.dict_row`）。所以下面两行 import 都必须写。
    子模块缺失按「这版驱动不可用」处理（`AttributeError` 一起兜住），
    退另一版；两版都不可用 ⇒ 结构化 500 `kb_no_driver`，绝不漏裸 AttributeError。
    """
    try:
        import psycopg2                      # noqa: PLC0415 —— 延迟导入：没装也不影响非 KB 接口
        import psycopg2.extras               # noqa: PLC0415,F401 —— 行工厂在这个子模块里

        return psycopg2, psycopg2.extras.RealDictCursor
    except (ImportError, AttributeError) as e:
        first_error = e
    try:
        import psycopg                       # noqa: PLC0415
        import psycopg.rows                  # noqa: PLC0415,F401 —— 行工厂在这个子模块里

        return psycopg, psycopg.rows.dict_row
    except (ImportError, AttributeError) as e:
        raise KbError(
            "kb_no_driver",
            "未安装可用的 PostgreSQL 驱动（psycopg2 或 psycopg）："
            f"{first_error.__class__.__name__}/{e.__class__.__name__}",
        ) from e


def _connect_kwargs(pg: Any, row_factory: Any) -> Dict[str, Any]:
    """行工厂传给**哪个参数**取决于驱动版本（同名不同义）：

    * psycopg2：`cursor_factory=RealDictCursor`；
    * psycopg3：`row_factory=dict_row` —— 传 `cursor_factory` 会得到
      `row_factory() got an unexpected keyword argument 'row_factory'`（500）。

    🔴 **按模块名分流，不按签名猜**：两个驱动的 `connect()` 签名里两个参数都有，
    猜不出来；而假驱动（测试里塞进 `sys.modules` 的）没有 `__name__` ⇒ 走
    psycopg2 老口径，88/91 上的既有假驱动测试零改动。
    """
    if getattr(pg, "__name__", "") == "psycopg":
        return {"row_factory": row_factory}
    return {"cursor_factory": row_factory}


def connect() -> Any:
    """打开只读连接（上下文管理器）。

    🔴 **判断顺序硬约束**：先 `_dsn()` 判未配置，再 `_pg()` 载驱动。
    顺序反了的话，未配置 DSN 会被「驱动没装/不完整」盖住，客户端拿到的是
    `kb_no_driver` 而不是 `kb_unconfigured`，定位不了真因。所有取数都走这里，
    顺序只此一处，不再散落在各接口里。
    """
    dsn = _dsn()
    pg, row_factory = _pg()
    return pg.connect(dsn, connect_timeout=5, **_connect_kwargs(pg, row_factory))


#: 测试接缝：monkeypatch 这个别名（而不是动 search_documents 签名）即可替换取数连接
_connect = connect


@contextmanager
def write_conn() -> Iterator[Any]:
    """写连接：**成功提交 / 异常回滚 / 结束必关**。

    与读端点的 `connect()` 不同：读端点靠 GC 回收，写端点每请求一条连接不能攒；
    且「删旧 chunks + 插新 chunks」必须同事务 —— 提交权收在这里，调用方不出现
    `commit()`，抛出的错误都会走回滚分支（数据一行没动）。
    """
    dsn = _dsn()
    pg, row_factory = _pg()
    conn = pg.connect(dsn, connect_timeout=5, **_connect_kwargs(pg, row_factory))
    try:
        yield conn
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:                # noqa: BLE001 —— 回滚失败也得报原始异常
            pass
        raise
    finally:
        conn.close()


def table_columns(schema: str, tables: Sequence[str]) -> Dict[str, set]:
    """探一次三表的真实列名（进程级缓存，只读 information_schema）。"""
    key = f"{schema}:{','.join(tables)}"
    cached = _COLS_CACHE.get(key)
    if cached is not None:
        return cached
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                # 🔴 显式 cast 到 text[]：ANY 的元素类型 PG 没法从上下文推断，
                # 驱动会替我们选 —— psycopg2 把 str 列表适配成 text[]，
                # `sql_identifier = text` 无操作符 ⇒ 探列直接 500。
                "SELECT table_name, column_name FROM information_schema.columns "
                "WHERE table_schema = %s AND table_name = ANY(%s::text[])",
                (schema, list(tables)),
            )
            cols: Dict[str, set] = {t: set() for t in tables}
            for row in cur.fetchall():
                cols.setdefault(str(row["table_name"]), set()).add(str(row["column_name"]))
    with _COLS_LOCK:
        _COLS_CACHE[key] = cols
    return cols


def pick(cols: set, candidates: Sequence[str], table: str, what: str) -> str:
    """在真实列里挑第一个候选；挑不到 ⇒ 报错（结构不识别，不能装作没数据）。"""
    for c in candidates:
        if c in cols:
            return ident(c)
    raise KbError("kb_schema_unknown",
                  f"{table} 表未找到 {what} 列（候选：{', '.join(candidates)}）")


def missing(tables: Dict[str, set]) -> List[str]:
    """探不到列的表（表不存在）。"""
    return [t for t, cols in tables.items() if not cols]


def write_names(schema: str) -> Dict[str, str]:
    """写端点要的表名/列名（复用读端点那套进程级探列缓存 + 标识符白名单）。

    写路径**没有降级余地**：缺哪根列都报 `kb_schema_unknown`，
    不许「这根列探不到就少写一个字段」—— 那会静默丢内容还报成功。

    🆕 `ctype`（content_type）与 `tags`（自由标签）是**仅有的两个例外：探不到就给
    空串**。老库未迁移时，不写这两样的端点（导出、真删）仍能跑；真要写类型的/
    标签的端点由调用方给出**人话错误**（提示跑迁移）。

    🆕 `agent`（归属列）同样**探不到就给空串**：老库未迁移 ⇒ 全库无主（读路径
    照旧），真要写归属的路径（代理存文档）由调用方给出带迁移 SQL 的人话错误。
    """
    tabs = table_columns(schema, (config.KB_TABLE_DOCUMENTS, config.KB_TABLE_CHUNKS))
    gone = missing(tabs)
    if gone:
        raise KbError("kb_table_missing", f"知识库表不存在：{', '.join(gone)}")
    docs, chunks = tabs[config.KB_TABLE_DOCUMENTS], tabs[config.KB_TABLE_CHUNKS]
    d, c = config.KB_TABLE_DOCUMENTS, config.KB_TABLE_CHUNKS
    return {
        "documents": ident(d), "chunks": ident(c),
        "doc_id": pick(docs, _CAND_ID, d, "主键"),
        "src_type": pick(docs, _CAND_SRC_TYPE, d, "来源类型"),
        "src_key": pick(docs, _CAND_SRC_KEY, d, "来源键"),
        "ctype": next((ident(x) for x in _CAND_CTYPE if x in docs), ""),
        "tags": next((ident(x) for x in _CAND_TAGS if x in docs), ""),
        # 审核两件套与 ctype/tags 同款降级纪律：**探不到就给空串**。
        "status": next((ident(x) for x in _CAND_STATUS if x in docs), ""),
        "rmeta": next((ident(x) for x in _CAND_RMETA if x in docs), ""),
        # 归属列：探不到 ⇒ 空串（老库全库无主；写归属的路径自己给人话错误）。
        "agent": next((ident(x) for x in _CAND_AGENT_ID if x in docs), ""),
        "title": pick(docs, _CAND_TITLE, d, "标题"),
        "meta": pick(docs, _CAND_META, d, "元数据"),
        "hash": pick(docs, _CAND_HASH, d, "内容哈希"),
        "updated": pick(docs, _CAND_TIME, d, "更新时间"),
        "chunk_doc": pick(chunks, _CAND_DOC, c, "外键(文档)"),
        "chunk_ord": pick(chunks, _CAND_ORD, c, "切片序号"),
        "chunk_text": pick(chunks, _CAND_TEXT, c, "正文"),
        "chunk_path": pick(chunks, _CAND_SRC_PATH, c, "来源路径"),
        # 分词对齐列：探不到 ⇒ 空串（老库未迁移；写路径不写、读路径退旧索引）。
        "chunk_seg": next((ident(x) for x in _CAND_TSV_SEG if x in chunks), ""),
        # 语义向量列：探不到 ⇒ 空串（老库未迁移；写路径不写、读路径无 KNN 路）。
        "chunk_emb": next((ident(x) for x in _CAND_EMB if x in chunks), ""),
    }


def _vector_literal(vec: Sequence[float]) -> str:
    """向量 → pgvector 文本字面量（`[1.0,2.0]`），经 `%s::vector` 转型。

    与记忆侧（core/pg.py `_vector_literal`）/ ingest 侧同一个口径：pgvector 的
    Python 适配器不引入依赖，psycopg 原生按 text → `::vector` 转型。
    """
    return "[" + ",".join(repr(float(x)) for x in vec) + "]"


def _kb_hybrid_enabled() -> bool:
    """config `retrieval.kb_hybrid`（缺省 true）—— **逃生门**：false ⇒ 强制 seg。

    读法随 `retrieval` 节既有惯例（core.shared.max_content_len_from_config /
    govern.registry.migrate_exclude_tags 同款：config 读不到/节不是字典 ⇒ 缺省，
    绝不因配置坏了把检索整个打死）。只认布尔：其他值一律按缺省 true（宁可多一路
    召回也不让一个写错的值静默关掉语义路 —— 真要关就写 false）。
    """
    try:
        from keepsake.core.factory import load_config   # noqa: PLC0415 — 延迟导入
        cfg = load_config()
    except Exception:                                   # noqa: BLE001 — 配置读不到 = 缺省
        return KB_HYBRID_DEFAULT
    retrieval = cfg.get("retrieval")
    raw = retrieval.get("kb_hybrid") if isinstance(retrieval, dict) else None
    if raw is None:
        return KB_HYBRID_DEFAULT
    return raw if isinstance(raw, bool) else KB_HYBRID_DEFAULT


def _now_iso() -> str:
    """审核痕迹里的时间戳（UTC ISO，与注册表 `Registry._now_iso` 同款口径）。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# 语义路共用件（2026-12 kb_embedding_hybrid）：embedder 取用 + RRF 纯函数
# --------------------------------------------------------------------------

def kb_embedder() -> Any:
    """KB 写/查两路共用的 embedder —— **storage 侧已建的同一个实例**。

    🔴 **禁止新造 embedder / 禁止第二份 build 逻辑**：embedder 的构造只有一处
    （`core.factory._build_embedder`），storage 单例持有它（`api.deps.get_storage`
    → `PgStorage._embedder` / `SqliteStorage._embedder`，同一份实例）。这里只从
    既有实例上**取**（属性名按持有形状探，不 new、不再读一遍 config 重建）——
    再造一份 = 第二份 base_url/key 读取口径，改配置页迁移 key 时两边必然漂。

    拿不到的形状（MCP 直连不装控制台 deps、storage 未初始化、embedder 段没配、
    `_registered=False` 即维度哨兵 0）⇒ None ⇒ KB 写路径不写向量、查询路纯词法
    （= 改前行为，fail-open，绝不抛）。
    """
    try:
        from keepsake.api.deps import get_storage       # noqa: PLC0415 — 延迟导入：
        # 控制台 fastapi 是可选依赖（见模块 docstring），MCP 直连时取不到就 None
        storage = get_storage()
    except Exception:                                   # noqa: BLE001 — 取不到 = 没有语义路
        return None
    emb = getattr(storage, "_embedder", None)
    if emb is None or not hasattr(emb, "get_embedding"):
        return None
    if not getattr(emb, "_registered", True):
        # 维度哨兵 0（模型未登记）：与 PgStorage._has_embedder 同一判据 ——
        # 不可用的 embedder 不许把未知维度的向量灌进 chunks
        return None
    return emb


def rrf_fuse(seg_items: List[Dict[str, Any]], knn_items: List[Dict[str, Any]],
             k: int = 60, limit: int = 10) -> List[Dict[str, Any]]:
    """RRF 融合 —— 🔴 **纯函数**：不碰库、不碰 config，任何环境可单测。

    score(chunk) = Σ 1/(k + 该路排名)，k=60（业界常用值，与记忆侧
    `core.shared.rrf_fuse` 同 k 不同键 —— 记忆侧按 content 去重，KB 的天然
    主键是 chunk_id，按它合并）。规则：

    * 只在某一路出现的条目得该路排名分；两路都出现 ⇒ 分数叠加（交叉验证排前）；
    * **平手按 chunk_id 升序**（两路各自已按分数排好 ⇒ 输入序跨次运行不保证
      完全一致，固定 tiebreaker 才有确定序 —— 与记忆侧 `tiebreak_by_key` 同款纪律）；
    * 融合后取前 `limit` 条，条目对象**原样透传**（调用方拿到的还是各路 SELECT
      出来的 dict，不重建）。

    与记忆侧那台 RRF **不共用**：那边耦合 `storage._final_limit` 与 content 去重键，
    KB 的身份键/limit 语义都不同，硬套一个函数会互迁出双份语义（本函数保持无状态，
    记忆侧的成熟口径以注释对照，不再抄第二个 storage 耦合进来）。
    """
    scores: Dict[str, float] = {}
    items: Dict[str, Dict[str, Any]] = {}
    for rank, row in enumerate(seg_items, 1):
        cid = str(row.get("chunk_id") or "")
        if not cid:
            continue
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank)
        items.setdefault(cid, row)
    for rank, row in enumerate(knn_items, 1):
        cid = str(row.get("chunk_id") or "")
        if not cid:
            continue
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank)
        items.setdefault(cid, row)
    # 排序键 (-score, chunk_id)：同分按 chunk_id 升序（确定序，输入序无关）
    ordered = sorted(items.values(),
                     key=lambda r: (-scores[str(r.get("chunk_id") or "")],
                                    str(r.get("chunk_id") or "")))
    return ordered[: max(1, int(limit))]


# --------------------------------------------------------------------------
# 重排层（2026-12 kb_rerank）：融合后接 rerank —— 🔴 全链 fail-open
# --------------------------------------------------------------------------

#: KB 检索重排的送排上限：融合候选取前 30 条（KNN 路的 LIMIT 30 同源同一份
#: 常量 —— core.reranker.MAX_RERANK_DOCS，不各写一份数字）。


def _kb_reranker() -> Any:
    """KB 检索共用的 reranker —— 从 config `reranker` 节构造（**每次读热配置**）。

    与 `kb_embedder()` 的差别：embedder 是 storage 单例持有的既有实例（写路径
    也用，必须同源）；reranker **只有检索这一个消费方**，且 v2 管线的 config
    读取口自带 mtime 热载 —— 从 `load_config()` 每次现取，改 config 立即生效，
    不需要第三个单例缓存。缺节 / 读不到 / 构造失败 ⇒ None ⇒ 重排层整个不存在
    （= 改前行为，与 embedder 红线同口径：缺配置只降级、绝不打断检索）。

    🔴 **模块级别名是测试接缝**：monkeypatch `kb_service._kb_reranker`
    即可注入假 reranker，不用动 `search_documents` 签名（`_connect` 别名
    同款纪律）。
    """
    try:
        from keepsake.core.factory import load_config   # noqa: PLC0415 — 延迟导入
        return reranker_from_config(load_config())
    except Exception:                                   # noqa: BLE001 — 配置读不到 = 没有重排层
        return None


def _apply_rerank(query: str, items: List[Dict[str, Any]], *,
                  mode: str, limit: Optional[int] = None) -> Dict[str, Any]:
    """融合后的候选接 rerank 层（**纯排序变换**，不碰库）。

    * 送排池 = max(limit, 30)（仅 page=1 的 hybrid 路由调用方扩容传入），回参
      条数 = limit，送排条数 = min(池, 30)。候选取前 `MAX_RERANK_DOCS`（30）条
      送排；正文字段用**已有的 snippet
      截断文本**（doc 文本 = snippet，不再取全 chunk 正文 —— 检索主路零额外
      查询）；可见性 / status 谓词在 SQL 守卫束里已生效，送进 rerank 的
      必然是已过闸的候选；
    * reranker 可用且成功 ⇒ 按 `relevance_score` 降序重排，`score` 字段替换
      为 relevance_score（保留 6 位，`_row_out` 同款精度），`mode` 追加
      `+rerank`；排序判据在服务层：/rerank 协议不约定回包有序，`_apply_rerank`
      自身按 relevance_score 降序（平手按原下标升序）。
    * reranker 缺席 / rerank 返 None（失败/超时/异常，内部已吞成 None）⇒
      原 RRF 序原样返回、`mode` 不变 —— **fail-open 是设计，不是缺陷**；
    * 回参条数 = limit：超出 limit 的重排结果按分序截回（不返超过 limit 条）；
      送排池 = max(limit, 30)（仅 page=1 的 hybrid 路），回参条数 = limit，
      送排条数 = min(池, 30)。
    """
    def _cap(out: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        # 池扩到 30 是为了「送排」；**回参条数仍必须等于调用方要的 limit**
        # （console/分页契约），故重排完再截回。
        return out[: int(limit)] if limit is not None else out

    if not items:
        return {"mode": mode, "items": _cap(items)}
    # 送排条数 = min(池, 30)：显式 min 与切片同义（不足 30 送全部），
    # MAX_RERANK_DOCS 是送排上限的唯一来源（与 pool 扩容行同源）。
    cand = items[: min(len(items), MAX_RERANK_DOCS)]
    rr = _kb_reranker()
    if rr is None:
        return {"mode": mode, "items": _cap(items)}
    try:
        pairs = rr.rerank(query,
                          [str(it.get("snippet") or "") for it in cand],
                          top_n=len(cand))
    except Exception as e:                              # noqa: BLE001 —— 重排失败绝不打断检索
        # 真客户端（core.reranker）自己把网络/超时/解析吞成 None，走不到这；
        # 这里兜的是实现面之外的意外（假实现/bug）—— 行级守卫与 None 守卫
        # 同款口径：原 RRF 序不动、mode 不变。
        logger.warning("kb.service: rerank 调用失败，按无重排层处理: %s", e)
        return {"mode": mode, "items": _cap(items)}
    if not pairs:
        # None / 空回包：原序不动（rerank 一次 WARN 的纪律在 reranker 内部）
        return {"mode": mode, "items": _cap(items)}
    # 🔴 排序判据落在这里，不依赖上游：/rerank 协议只约定 results[{index,
    # relevance_score}]，**不约定回包有序**（core.reranker 现在自己排了，
    # 但 _apply_rerank 是服务层契约，换任何 Reranker 实现都必须成立）。
    pairs = sorted(pairs, key=lambda p: (-float(p[1]), int(p[0])))
    # relevance_score 贴回候选：只认送出去的那批下标；分数字段按任务口径
    # 整体替换（score = relevance_score，6 位精度）。不在回包里的候选（
    # 服务端 top_n 截尾等）⇒ 排在已重排的后面、保持原相对序，不丢条目。
    ranked: List[Dict[str, Any]] = []
    seen: set[int] = set()
    for idx, rel in pairs:
        if not 0 <= idx < len(cand) or idx in seen:
            continue
        seen.add(idx)
        it = dict(cand[idx])
        it["score"] = round(float(rel), 6)
        ranked.append(it)
    tail = [it for i, it in enumerate(items) if i not in seen]
    return {"mode": f"{mode}+rerank", "items": _cap(ranked + tail)}


# --------------------------------------------------------------------------
# 标签净化（控制台写端点与代理面共用同一份口径）
# --------------------------------------------------------------------------

def clean_tags(raw: Any) -> List[str]:
    """自由标签的**唯一净化入口**（控制台新增/改/导入 + 代理 `kb_store` 共用）。

    规则按序执行，违规一律报错（**不静默截断**：用户打了 13 个标却被悄悄
    砍掉一个，回头按那个标筛会以为「标签坏了」）：

    1. 非列表（None / 标量）⇒ 当作没给；元素必须都是字符串（非字符串报错）；
    2. 逐项 `strip()`，空串直接丢（`["量化", ""]` 与 `["量化"]` 等价）；
    3. 含控制字符（含换行 / 制表 / 回车）⇒ 拒（`bad_tag`）；
    4. 单项 > `TAG_MAX_LEN` 字符 ⇒ 拒（超长标签在 chip 行里必然折行）；
    5. 去重**保序**（先出现的赢 ⇒ 卡片上的顺序与用户输入一致，可预期）；
    6. 去重后 > `TAG_MAX_ITEMS` 项 ⇒ 拒（`too_many_tags`）。

    🟡 **长度按字符数**（中文按字算，不是字节）：限的是「chip 行看不看得下」。
    """
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise KbError("bad_tag", f"tags 必须是字符串数组：收到 {type(raw).__name__}", 400)
    out: List[str] = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            raise KbError("bad_tag", f"tags 里每一项都必须是字符串：收到 {type(item).__name__}", 400)
        t = item.strip()
        if not t:
            continue                       # 空串不是「一个空标签」，直接丢
        if _TAG_CTRL_RE.search(t):
            raise KbError("bad_tag", f"标签不许含换行/制表等控制字符：{t[:40]!r}", 400)
        if len(t) > TAG_MAX_LEN:
            raise KbError("bad_tag", f"单个标签最多 {TAG_MAX_LEN} 字（收到 {len(t)} 字）：{t[:40]!r}", 400)
        if t in seen:
            continue
        seen.add(t)
        out.append(t)
    if len(out) > TAG_MAX_ITEMS:
        raise KbError("too_many_tags",
                      f"每篇最多 {TAG_MAX_ITEMS} 个标签，本次 {len(out)} 个：请分批提交", 400)
    return out


# --------------------------------------------------------------------------
# 可见性 / 归属（**与记忆同一把尺子**）
# --------------------------------------------------------------------------

def visible_scope(caller_agent_id: str, registry: Any, *,
                  is_primary: bool) -> Optional[List[str]]:
    """这个调用方看得见哪些**归属代理**（`None` = 全量，不过滤）。

    判据只有一份：`govern.visibility.visible_agent_ids` —— **kb 旗分旗，结构同尺**：
    非 primary = {自己} ∪ {`share_kb=1` 的已批准代理}；primary = 全量。

    🔴 知识库面读**自己那一列**（`share_kb`），与记忆面（`share_memory`）
    **解耦**：开记忆共享**不会**让知识库文档外露，反之亦然。
    记忆面的可见性一个字都没改（那边缺省仍是 `share_memory`）。

    **无主文档（`agent_id IS NULL`）人人可见**（收紧前的公共数据，历史 1844 篇
    全是无主）：这条由调用方的 SQL 谓词补上（`agent_id IS NULL OR ...`），
    与记忆侧「无归属的条目人人可见」同一条纪律。
    """
    ids = visible_agent_ids(caller_agent_id, registry, is_primary=is_primary,
                            flag=SHARE_KB_COLUMN)
    return sorted(ids) if ids is not None else None


def _owner_of(doc: Dict[str, Any]) -> str:
    """文档的归属代理 id（没有 ⇒ 空串 = 无主）。"""
    return str((doc or {}).get("agent_id") or "").strip()


def _visible(owner: str, agent_scope: Optional[Sequence[str]]) -> bool:
    """这篇文档对当前调用方可见吗（`agent_scope=None` ⇒ 全量可见）。"""
    if agent_scope is None:
        return True
    if not owner:
        return True                       # 无主老文档 = 收紧前的公共数据
    return owner in set(agent_scope)


# --------------------------------------------------------------------------
# 代理面服务（kb_store / kb_search / kb_get / kb_remove 的实现）
# --------------------------------------------------------------------------

def store_document(*, title: str, content: str, tags: Sequence[str] = (),
                   source_type: str = "agent", agent_id: str = "",
                   is_primary: bool = False) -> Dict[str, Any]:
    """存一篇文档（**走既有 ingest 管线**：切块 / 幂等 / 审核 status 链全不变）。

    * **归属** = `agent_id`（凭据反查的调用方；primary 也打 —— 主脑写的归主脑）；
    * **审核链不变**：非 primary ⇒ `pending`（**不切块**，正文存 `review_meta.body`，
      等控制台批准时才切）；primary ⇒ `effective`（直进，与站内手建同款）；
    * **键带归属**（`ingest.agent_source_key`）：两个代理存同一篇内容不撞行
      （`(source_type, source_key)` 是唯一约束，撞了就是「后写的覆盖先写的，
      归属还被改掉」——最难查的一类坏）。
    """
    title = str(title or "").strip()
    content = str(content or "").strip()
    if not title or not content:
        raise KbError("empty_document", "title 与 content 都不能为空", 400)
    st = str(source_type or "").strip()
    if not SOURCE_TYPE_RE.match(st):
        raise KbError("bad_source_type",
                      f"source_type 只能是标识符（小写字母/数字/下划线）：{source_type}", 400)
    if st not in AGENT_WRITABLE_SOURCE_TYPES:
        # 🔴 灌入器的地盘（skill / skill_hk）**代理不许写**：写进去的文档会被
        # 死文档清理扫掉（等于凭空丢数据），还会搅乱灌入器的 live 集。
        raise KbError("bad_source_type",
                      f"source_type 只能是：{', '.join(AGENT_WRITABLE_SOURCE_TYPES)}；"
                      f"收到 {source_type}（skill/skill_hk 是夜间灌入器的地盘）", 400)
    clean = clean_tags(tags)
    schema = ident(config.pg_schema())
    names = write_names(schema)
    if not names.get("agent"):
        raise KbError("kb_schema_unknown",
                      f"{config.KB_TABLE_DOCUMENTS} 表未找到 agent_id 列，无法记录归属；"
                      f"请先执行迁移：{ingest.AGENT_ID_MIGRATION_HINT}")
    if not names.get("tags"):
        raise KbError("kb_schema_unknown",
                      f"{config.KB_TABLE_DOCUMENTS} 表未找到 tags 列，无法写入标签；"
                      f"请先执行迁移：{_TAGS_MIGRATION_HINT}")
    pending = not is_primary
    if pending and not (names.get("status") and names.get("rmeta")):
        raise KbError("kb_schema_unknown",
                      f"{config.KB_TABLE_DOCUMENTS} 表未找到 status / review_meta 列，"
                      f"无法写入审核状态；请先执行迁移：{_STATUS_MIGRATION_HINT}")
    key = ingest.agent_source_key(st, title, content, agent_id)
    meta = {"origin": "agent", "agent_id": agent_id}
    with write_conn() as conn:
        with conn.cursor() as cur:
            status, doc_id, count = ingest.upsert_document(
                cur, schema, source_type=st, source_key=key, title=title, meta=meta,
                text=content, names=names,
                content_hash=ingest.content_hash(title, content),
                content_type=ingest.DEFAULT_CONTENT_TYPE, tags=clean,
                # 🔴 待审时**不切块**（chunk=False）：正文改存 review_meta.body，
                # 等批准时才 replace_chunks —— 未审正文不进检索索引。
                status=ingest.STATUS_PENDING if pending else None,
                chunk=not pending,
                agent_id=agent_id or None,
                # 🆕 语义向量：embedder 可用 + names 探到 chunk_emb 列 ⇒ 同事务写
                # embedding（replace_chunks 内部单块失败不阻断入库）；否则与改前
                # 一字不差（列清单/事务形状零变化）。
                embedder=kb_embedder() if names.get("chunk_emb") else None,
                # 🆕 修订审计操作者：代理面 = 调用方归属；夜间灌入器（agent_id 空）
                # 记 source_type（= skill/skill_hk，看得出是哪个域灌的）。
                revision_by=agent_id or st)
            # `unchanged` = 同键同 hash，一行都没动 ⇒ 不许往已生效那篇的
            # review_meta 里塞「待审正文」（那会把一篇在用的文档搅进审核台账）。
            staged = pending and status != "unchanged"
            if staged:
                ingest.patch_review_meta(cur, schema, doc_id, {
                    "submitted_by": agent_id,
                    "submitted_at": _now_iso(),
                    "body": content,
                }, names=names)
    audit.record("kb.document.create", key, ok=True,
                 reason=f"source=mcp; status={status}; chunks={count}; by={agent_id}"
                        + ("; review=pending" if staged else ""))
    return {"id": str(doc_id), "status": status, "chunks_count": count,
            "review": ingest.STATUS_PENDING if staged else ingest.STATUS_EFFECTIVE,
            "agent_id": agent_id, "source_type": st}


def search_documents(*, query: str, limit: int = 10, page: int = 1,
                     agent_scope: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """全文检索（chunk 级命中），**可见性谓词按 `agent_scope` 收窄**。

    * `agent_scope=None` ⇒ 不过滤（primary / 控制台 / 老库没有归属列）；
    * 否则只回 `agent_id IS NULL`（无主老文档）或 `agent_id ∈ scope` 的文档。

    🔴 **待审 / 已驳回的文档检索一律不可见**（`status='effective'` 谓词）——
    与控制台检索同一口径（pending 阶段压根没切块，这里仍要带上谓词：防的是
    「批准前的行被人绕过写面塞了块」与已驳回行残留的旧块）。
    老库没有 status 列 ⇒ 不加这个谓词（存量行照常可检索，与迁移前一字不差）。

    🆕 分词查询路（2026-12 kb_seg_recall_fix，`mode="seg"`）：探到 chunks 的
    分词对齐列（`text_seg` ⇒ 生成列 `tsv_seg`）时优先走 —— 查询词先过
    `query_lexemes(tsv_lexemes(q))`（与记忆侧**逐字同口径**的单源），再拼
    `to_tsquery('simple', '词元' | …)` 召回 + `ts_rank` 排序；多词 AND（每个
    分词都要命中）由同列上的 AND 式 tsquery 复核闸补齐。
    🔴 **fail-open**：分词列不存在（老库未迁移）**或**查询词归一后为空 ⇒
    退回旧 `tsv`/ILIKE 路径 —— 行为一字不变（旧 `tsv` 列原样保留当 fallback，
    迁移 SQL 不回灌不删它）。

    🆕 hybrid 语义路（2026-12 kb_embedding_hybrid，`mode="hybrid"`）：**三个
    条件全满足**才走 —— 分词列在 ∧ embedder 可用（`kb_embedder()`）∧ chunks
    有 embedding 列（且 config `retrieval.kb_hybrid` 未显式关掉，缺省 true）。
    两路各取 top30，RRF（k=60，`rrf_fuse` 纯函数）融合后取 limit：

    * **seg 路** = 现逻辑原样（`ORDER BY score DESC LIMIT 30`）；
    * **KNN 路** = `ORDER BY c.embedding <=> %s::vector LIMIT 30`（查询向量 =
      `embedder.get_embedding(q)`；返回 None ⇒ 整路放弃退回 seg）；
    * 🔴 **谓词拆两束（r3）**：`q_where`（分词 tsquery / 多词 AND 复核）只进
      seg 主查询；`g_where`（status 过滤 + agent_scope 可见性）**两路都必须带**
      —— KNN 路漏了 status 就是 pending 文档泄题；KNN 路**不带查询谓词**（带了
      就被词法预过滤成 0 行，语义召回失效）；
    * 任一条件不满足 ⇒ 行为与改前**一字不差**（seg/tsvector/ilike 三态原样）。
    """
    q = str(query or "").strip()
    if not q:
        raise KbError("empty_query", "检索词不能为空", 400)
    schema = ident(config.pg_schema())
    tabs = table_columns(schema, (config.KB_TABLE_DOCUMENTS, config.KB_TABLE_CHUNKS))
    gone = missing(tabs)
    if gone:
        raise KbError("kb_table_missing", f"知识库表不存在：{', '.join(gone)}")
    chunks = tabs[config.KB_TABLE_CHUNKS]
    docs = tabs[config.KB_TABLE_DOCUMENTS]

    c_text = pick(chunks, _CAND_TEXT, config.KB_TABLE_CHUNKS, "正文")
    c_id = pick(chunks, _CAND_ID, config.KB_TABLE_CHUNKS, "主键")
    c_doc = pick(chunks, _CAND_DOC, config.KB_TABLE_CHUNKS, "外键(文档)")
    d_id = pick(docs, _CAND_ID, config.KB_TABLE_DOCUMENTS, "主键")
    c_tsv = next((ident(c) for c in _CAND_TSV if c in chunks), None)
    # 分词对齐列（text_seg/生成列 tsv_seg）。老库未迁移 ⇒ None ⇒ 走旧路径。
    c_seg = next((ident(c) for c in _CAND_TSV_SEG if c in chunks), None)
    # 语义向量列（embedding）。老库未迁移 ⇒ None ⇒ 无 KNN 路。
    c_emb = next((ident(c) for c in _CAND_EMB if c in chunks), None)
    # hybrid 逃生门（config `retrieval.kb_hybrid` 缺省 true；false ⇒ 强制 seg）
    if not _kb_hybrid_enabled():
        c_emb = None

    joined = (f"FROM {schema}.{config.KB_TABLE_CHUNKS} c "
              f"LEFT JOIN {schema}.{config.KB_TABLE_DOCUMENTS} d "
              f"ON d.{d_id} = c.{c_doc}")
    d_title = next((ident(t) for t in _CAND_TITLE if t in docs), None)
    select_doc = f"COALESCE(d.{d_title}, '')" if d_title else "''"
    d_ctype = next((ident(c) for c in _CAND_CTYPE if c in docs), None)
    select_ctype = f"COALESCE(d.{d_ctype}, '')" if d_ctype else "''"
    d_tags = next((ident(c) for c in _CAND_TAGS if c in docs), None)
    # 老库没有 tags 列 ⇒ 投影**空数组**（不是 NULL、不是缺键）
    select_tags = f"COALESCE(d.{d_tags}, '{{}}'::text[])" if d_tags else "'{}'::text[]"
    # 来源路径列（chunks.source_path，v3 起每块落 source_key —— 溯源断点收口）。
    # 🔴 可选探测（同 chunk_text 探列纪律）：老库无此列 ⇒ 投影空串，不崩不缺键。
    c_path = next((ident(c) for c in _CAND_SRC_PATH if c in chunks), None)
    select_path = f"COALESCE(c.{c_path}, '')" if c_path else "''"
    d_status = next((ident(c) for c in _CAND_STATUS if c in docs), None)
    d_agent = next((ident(c) for c in _CAND_AGENT_ID if c in docs), None)

    # 查询词归一：**与记忆侧逐字同口径**（`query_lexemes(tsv_lexemes(q))`，
    # 同一个单源 `core.shared` —— 在 KB 侧另写一份分词正是「禁第二副本」要防的）。
    # 只增不减：词干/子词/去重都在单源里做，这里不加工。
    seg_lex = query_lexemes(tsv_lexemes(q)) if c_seg else []
    # 分词列在但配不上生成列名（迁移形状被改过，不该发生）⇒ fail-open 退旧路。
    # 生成列名 = text_seg 的前缀 `tsv` + `_seg`（`text_seg` → `tsv_seg`，迁移 SQL 配套）。
    if c_seg and not (c_seg.endswith("_seg") and "tsv" + c_seg[-4:] in chunks):
        c_seg = None
        seg_lex = []

    if c_seg and seg_lex:
        # ---- 分词查询路（新，2026-12 kb_seg_recall_fix）----
        # 列名不另写死：分词列探到的是 `text_seg`，其生成列就是 `tsv` 前缀 +
        # `_seg` 后缀（`text_seg` → `tsv_seg`）—— 两根列在迁移 SQL 里一对一配套
        # （docs/sql/20261204_kb_text_seg.sql）；上面已验过生成列真在探到的列集里。
        tsv_seg = "tsv" + c_seg[-4:]
        # 每个词元单引号引用（词内含 : ' 也不破语法；' 靠写两遍转义），
        # OR 召回 + ts_rank 排序（**同一个** to_tsquery：召回与打分同口径）。
        # 🔴 q_where/q_params = 查询相关谓词束（r3 拆束）：只进 seg 主查询，
        #    KNN 语义路不带（语义路必须能召回词法漏检的块）。
        tsquery = " | ".join("'" + lex.replace("'", "''") + "'" for lex in seg_lex)
        seg_tq = "to_tsquery('simple', %s)"
        mode, q_where, q_params = "seg", f"c.{tsv_seg} @@ {seg_tq}", [tsquery]
        rank = f"ts_rank(c.{tsv_seg}, {seg_tq})"
        rank_params = [tsquery]
        # 🔴 多词 AND：OR 召回吃 GIN 索引，候选里却混着「只命中部分词元」的行
        #    ⇒ 收尾追加同一根列上的 AND 式 tsquery（`词元1 & 词元2 & …`，
        #    每个词元都要命中 —— 与「每个分词都要命中」同义；tsvector 对 tsvector
        #    的 `@>` 在 PG 里没有操作符，AND 复核就用 tsquery 的 & 组合）。
        #    单/零词元不进这支（len(seg_lex) ≤ 1 时 OR 即 AND）。
        if len(seg_lex) > 1:
            and_query = " & ".join("'" + lex.replace("'", "''") + "'"
                                   for lex in seg_lex)
            q_where, q_params = f"{q_where} AND c.{tsv_seg} @@ {seg_tq}", [*q_params, and_query]
    elif c_tsv:
        # ---- 旧 tsvector 路（fallback，行为一字不变）----
        # 中文语料用 simple 分词（PG 默认 english 会把中文切成一坨）
        mode, q_where, q_params = "tsvector", f"c.{c_tsv} @@ plainto_tsquery('simple', %s)", [q]
        rank = f"ts_rank(c.{c_tsv}, plainto_tsquery('simple', %s))"
        rank_params = [q]
    else:
        mode, q_where, q_params = "ilike", f"c.{c_text} ILIKE %s", [f"%{q}%"]
        rank, rank_params = "0.0::float8", []

    # 🔴 **谓词拆两束**（2026-12 kb_embedding_hybrid r3，修「KNN 路被词法谓词
    # 预过滤成 0 行」——语义召回等于没上的设计级缺陷）：
    #   * `q_where / q_params` = **查询相关谓词**（分词 tsquery 及多词 AND 复核，
    #     或旧 tsv / ILIKE 匹配条件）—— **只进 seg 主查询**；
    #   * `g_where / g_params` = **守卫谓词**（status 过滤 + agent_scope 可见性，
    #     沿用原拼装逻辑）—— **两路都必须带**：seg 路漏了是泄题，KNN 路漏了
    #     status 同样是 pending 泄题（KNN 排序只看向量距离，待审块与已生效块
    #     的向量毫无区别）。反过来，KNN 路**绝不带查询谓词** —— 词法切不出
    #     查询词的目标块正是要靠语义路捞的，带了就退回「词法预过滤成 0 行」，
    #     hybrid 形同虚设。
    g_wheres: List[str] = []
    g_params: List[Any] = []
    if d_status:
        g_wheres.append(f"d.{d_status} = %s")
        g_params.append(ingest.STATUS_EFFECTIVE)
    if agent_scope is not None and d_agent:
        # 🔴 可见性谓词：**无主人人可见** + 归属在可见集里的。
        # 「无主」= NULL **或空串**（空串 = 没人认领，与记忆侧「空归属 = 无归属」
        # 同一把尺子；判成「有主但没人叫那个名字」会把无主文档藏起来）。
        # 归属列不存在（老库未迁移）⇒ 全库无主 ⇒ 不过滤（与「无主=可见」同口径）。
        g_wheres.append(f"(d.{d_agent} IS NULL OR d.{d_agent} = '' OR "
                        f"d.{d_agent} = ANY(%s::text[]))")
        g_params.append(list(agent_scope))
    g_where = " AND ".join(g_wheres)
    # seg 主查询：WHERE = q_where AND g_where（🔴 查询谓词在前、守卫在后，params 同序）。
    where = f"{q_where} AND {g_where}" if g_where else q_where
    params = [*q_params, *g_params]

    # KNN 路的占位符顺序（🔴 照 SQL 文本逐字对齐）：SELECT 投影
    # `(c.{c_emb} <=> %s::vector) AS distance` 是第 1 个（位置在 WHERE **之前**），
    # WHERE 只放守卫束（status → 可见性，按 g_where 语序），ORDER BY 的
    # `%s::vector` 是最后 1 个 ⇒ knn_params = [向量字面量, *g_params, 向量字面量]
    # （同一个字面量传两份：首尾各一）。
    # 🔴 送排候选池（kb_rerank_r3，修 F2）：hybrid 路的重排要从 30 条里挑，
    # 融合前就不能先把池截到 limit。只对 page=1 的 hybrid 路扩容；seg/旧路
    # 与深翻页保持原分页口径（页间不重叠）。缺省 = limit（旧三态路）。
    # 🔴 池判定后置于 q_vec（拿到查询向量才能断定 hybrid 路成立 = 任务书口径
    # 「knn_sql 非空」；但必须先于 knn_sql 拼装求值 —— f-string 求值顺序，
    # LIMIT {int(pool)} 写进 KNN SQL 文本，池后置即 NameError）。
    pool = int(limit)
    knn_sql = ""
    knn_params: List[Any] = []
    if c_emb and c_seg:
        emb = kb_embedder()
        q_vec = emb.get_embedding(q) if emb is not None else None
        if q_vec:
            if int(page) == 1:
                pool = max(int(limit), MAX_RERANK_DOCS)
            # 🔴 KNN 的 WHERE **只用守卫束 g_where**：语义路必须能召回词法漏检
            # 的块（这正是 hybrid 的意义）；查询谓词是 seg 路的私产。
            g_clause = f" WHERE {g_where}" if g_where else ""
            knn_sql = (
                f"SELECT c.{c_id} AS chunk_id, CAST(c.{c_doc} AS text) AS doc_id, "
                f"{select_doc} AS title, LEFT(c.{c_text}, 300) AS snippet, "
                f"{select_ctype} AS content_type, {select_tags} AS tags, "
                f"{select_path} AS source_path, "
                f"(c.{c_emb} <=> %s::vector) AS distance {joined}{g_clause} "
                f"ORDER BY c.{c_emb} <=> %s::vector LIMIT {int(pool)}"
            )
            lit = _vector_literal(q_vec)
            # 占位符按 SQL 文本出现序绑：SELECT 投影的 %s::vector 在 WHERE 之前
            # ⇒ [lit, *g_params, lit]（同一字面量首尾各一份）。
            knn_params = [lit, *g_params, lit]

    sql = (
        f"SELECT c.{c_id} AS chunk_id, CAST(c.{c_doc} AS text) AS doc_id, "
        f"{select_doc} AS title, LEFT(c.{c_text}, 300) AS snippet, "
        f"{select_ctype} AS content_type, {select_tags} AS tags, "
        f"{select_path} AS source_path, "
        f"{rank} AS score {joined} WHERE {where} "
        f"ORDER BY score DESC, chunk_id ASC LIMIT %s OFFSET %s"
    )
    # 🔴 取数连接走 `connect()`（**模块属性查名访问**）：测试接缝靠
    # monkeypatch.setattr(kb_service, "connect", ...) 生效 —— 别名 `_connect`
    # 在 import 时已绑定原函数对象，patch `connect` 不影响它（r3 修
    # test_kb_share_kb_scope 的 fake_kb 夹具被别名绕过的回归）。`_connect`
    # 别名保留：hybrid 执行级用例显式 patch 两个名字。
    with connect() as conn:
        with conn.cursor() as cur:
            # 🔴 占位符顺序 = SQL 文本里的出现顺序：ts_rank(%s) 在 SELECT（第 1 个），
            # WHERE 的 tsquery(%s) 与 status(%s) 在后 ⇒ 必须 **rank_params 在前**、
            # params 在后。批2 前两边都是同一个 q、顺序无所谓；批2 往 params 里追加了
            # status 值后，[*params, *rank_params] 会把 'effective' 喂给 tsquery、
            # 把 q 喂给 status ⇒ 迁移后生产（有 tsv 列）检索恒 0（91 测试库无 tsv 列
            # 走 ILIKE 路径，逮不住这个错位 —— 回归判据见 test_kb_review 的 tsvector 用例）。
            cur.execute(sql, [*rank_params, *params, pool, (page - 1) * limit])
            rows = cur.fetchall()
            knn_rows: List[Any] = []
            if knn_sql:
                # KNN 路：knn_params = [向量字面量, *g_params(守卫), 向量字面量]
                # —— 🔴 WHERE 只带守卫束（status/可见性两路同带，漏了就是 pending
                # 泄题），不带查询谓词（语义路必须能召回词法漏检的块）。执行失败
                # （老 pgvector / 维度漂移等）⇒ 整路放弃退回 seg，不阻断检索。
                try:
                    cur.execute(knn_sql, knn_params)
                    knn_rows = cur.fetchall()
                except Exception as e:              # noqa: BLE001 —— 语义路 fail-open
                    logger.warning("kb.service: KNN 路执行失败，退回纯词法（seg）: %s", e)
                    knn_rows = []
    if knn_rows:
        # ---- hybrid（RRF 融合，k=60）----
        # 两路 SELECT 的投影同形 ⇒ 出参归一只写一份（rrf_fuse 是纯函数，条目
        # 原样透传）；seg 路 score 是 ts_rank，KNN 路 distance 是余弦距离
        # （越小越近，仅展示用 —— 排序判据是 RRF 名次分，不是这个数）。
        seg_items = [_row_out(r, score_key="score") for r in rows]
        knn_items = [_row_out(r, score_key="distance") for r in knn_rows]
        fused = rrf_fuse(seg_items, knn_items, k=60, limit=pool)
        return _apply_rerank(q, fused, mode="hybrid", limit=int(limit))
    return {"mode": mode, "items": [_row_out(r, score_key="score") for r in rows]}


def _row_out(r: Any, *, score_key: str) -> Dict[str, Any]:
    """一行 SELECT 结果 → 检索出参 dict（seg 路与 KNN 路投影同形，归一只写一份）。

    `score_key`：seg 路 = `score`（ts_rank），KNN 路 = `distance`（余弦距离，
    越小越近 —— 原样放进 `score` 字段仅作展示，排序判据是 RRF 名次分）。
    🆕 `source_path`（溯源断点收口）：命中块的出处（建库时落的 source_key）；
    老库无该列时投影空串（键恒在，取不到 = 没有出处语义，与 ctype/tags 同款降级）。
    """
    return {"chunk_id": str(r["chunk_id"]), "doc_id": str(r["doc_id"] or ""),
            "title": str(r["title"] or ""), "snippet": str(r["snippet"] or ""),
            "content_type": str(r.get("content_type") or ""),
            "tags": _tags_out(r.get("tags")),
            "source_path": str(r.get("source_path") or ""),
            "score": round(float(r.get(score_key) or 0.0), 6)}


def _doc_int(raw: Any) -> int:
    """文档 id 必须是整数（PG 的 bigserial）—— 不是 ⇒ 报错，不进 SQL。

    🔴 不做隐式转换：字符串 id 进 `= %s` 会变成 `bigint = text`（无操作符炸库）；
    而「看起来能跑」的驱动适配差异更危险 —— 显式报错最省事。
    """
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        raise KbError("kb_doc_id_invalid", f"文档 id 必须是整数：{raw}", 400)


def get_document(*, doc_id: Any,
                 agent_scope: Optional[Sequence[str]] = None) -> Optional[Dict[str, Any]]:
    """取一篇文档的详情（标题 + 全部切片正文 + 归属 + 状态）。

    🔴 **不可见 ⇒ None**（not-found 语义：存在性本身也不许泄露，与 `memory_get`
    同纪律 —— 未共享代理的条目按「不存在」回）。

    返回的 `content` 是**全部切片正文按序拼起来**（正文只存在于切片里）。
    """
    doc_id = _doc_int(doc_id)
    schema = ident(config.pg_schema())
    names = write_names(schema)
    with connect() as conn:
        with conn.cursor() as cur:
            doc = ingest.load_document(cur, schema, doc_id, names=names)
            if doc is None:
                return None
            if not _visible(_owner_of(doc), agent_scope):
                return None                     # 不可见 = 不存在（不泄露存在性）
            chunks = ingest.document_chunks(cur, schema, doc_id, names=names)
    doc = dict(doc)
    doc["chunks"] = chunks
    doc["content"] = "\n\n".join(c for c in chunks if c)
    return doc


def remove_document(*, doc_id: Any, confirm: bool, caller_agent_id: str,
                     is_primary: bool,
                     agent_scope: Optional[Sequence[str]]) -> Dict[str, Any]:
    """删一篇文档（**真删**：chunks + documents，同一事务；删前备份全文）。

    🔴 **删除口径比读更严**（与记忆同一把尺子，`govern.visibility.can_remove_fragment`）：

    * **primary** ⇒ 全量可删（= 主脑现状逐字不变）；
    * **非 primary** ⇒ 只有**自己名下**的与**无主的老文档**可删；
      别人的 —— **含 `share_memory=1` 的共享代理的** —— 一律拒（**不回显任何
      正文**，只说「不是你的」）。

    🔴 拒的文案**不区分「不存在」与「不是你的」**（与 `memory_remove` 同纪律）：
    存在性本身也不许泄露。

    🔴 **灌入器维护的文档（skill / skill_hk）代理不许删**：那是夜间灌入器的
    地盘（改了当晚就被覆盖、被删的文档也会被清理扫掉）—— 与控制台的
    `kb_doc_immutable` 同一口径。
    """
    if not confirm:
        raise KbError("confirm_required",
                      "删除需要显式确认：确认后请重新调用 kb_remove(id=..., confirm=True)", 400)
    doc_id = _doc_int(doc_id)
    schema = ident(config.pg_schema())
    names = write_names(schema)
    with write_conn() as conn:
        with conn.cursor() as cur:
            doc = ingest.load_document(cur, schema, doc_id, names=names)
            if doc is None or not _visible(_owner_of(doc), agent_scope):
                if is_primary:
                    raise KbError("kb_doc_missing", f"知识库文档不存在：{doc_id}", 404)
                # 不可见（别人的 / 不存在的）⇒ 与「不是你的」同一句，零内容回显
                raise KbError("kb_not_owner",
                              "这篇知识库文档不是你的 —— 子代理只能删自己名下的文档", 403)
            owner = _owner_of(doc)
            if not can_remove_fragment(owner, caller_agent_id, is_primary=is_primary):
                raise KbError("kb_not_owner",
                              "这篇知识库文档不是你的 —— 子代理只能删自己名下的文档", 403)
            if str(doc.get("source_type") or "") in ingest.INGEST_SOURCE_TYPES:
                raise KbError("kb_doc_immutable",
                              f"这篇由夜间灌入器维护（source_type={doc.get('source_type')}），"
                              f"代理不许删：{doc_id}", 409)
            # 🔴 与控制台真删同款：只对**已生效**的文档开放（待审/已驳回归审核
            # 面板管；正文还在 review_meta 里，从这里删就是绕过审核动作）。
            st = str(doc.get("status") or ingest.STATUS_EFFECTIVE)
            if st != ingest.STATUS_EFFECTIVE:
                raise KbError("kb_doc_not_effective",
                              f"知识库文档还在审核队列里（status={st}），"
                              f"删请到待审面板批准或驳回：{doc_id}", 409)
            # 🔴 删前备份全文与全部切片（备份写不成功 ⇒ 一行都不删）
            snapshot = {"document": dict(doc),
                        "chunks": ingest.document_chunks(cur, schema, doc_id, names=names)}
            backup = audit.backup_document(doc_id, snapshot)
            deleted = ingest.delete_document(cur, schema, doc_id, names=names)
            if deleted != 1:                   # pragma: no cover —— 取到行又删不掉＝并发
                raise KbError("kb_delete_failed",
                              f"删除了 {deleted} 篇（应为 1），文档可能已被并发删掉：{doc_id}")
    audit.record("kb.document.delete", str(doc_id), ok=True,
                 reason=f"source=mcp; deleted=1; by={caller_agent_id}; backup={backup}")
    return {"id": str(doc_id), "removed": True, "backup": backup,
            "title": str(doc.get("title") or ""), "agent_id": owner}


def _tags_out(raw: Any) -> List[str]:
    """出参归一：库里/驱动给回来的 text[] 一律成 `list[str]`。

    NULL（LEFT JOIN 没匹上文档）、`'{}'`、PG 文本形态 `'{a,b}'`（假驱动/别的客户端
    可能给这种串）都收成空数组或拆开的列表 —— **绝不把内部形态漏给前端**。
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        body = raw.strip().lstrip("{").rstrip("}").strip()
        return [x.strip().strip('"') for x in body.split(",") if x.strip()] if body else []
    try:
        return [str(x) for x in raw]
    except TypeError:                                # 既不是 str 也不是序列 ⇒ 当没打标
        return []
