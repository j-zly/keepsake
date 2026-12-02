# /// script
# requires-python = ">=3.12"
# ///
"""生产 PG 后端适配器 —— LongMemEval 第二检索臂（对照 sqlite BM25 单路）。

直接 import 主包 ``keepsake.core.pg.PgStorage`` 与 ``keepsake.core.embedder.
OpenAIEmbedder``（**只 import 不修改**）；DSN 走环境变量 ``KEEPSAKE_PG_DSN``
注入，嵌入器三旗标（base_url/model/key-file）透传，密钥零硬编码。

🔴 **惰性导入**：本模块顶层不 import keepsake / psycopg —— 执行节点只装
pytest（红线「不装任何新 pip 依赖」），缺 psycopg/pgvector/httpx/jieba 时
``import backend_pg`` 必须不炸；缺依赖在**构造时**报 :class:`PgDepsMissing`
（可辨识的运行时错误）。真跑分在主脑节点（全依赖齐备）。

协议（与 ``memory_store.MemoryStore`` 同接口）::

    ingest_turns(turns)                 批量灌轮（lme_data.Turn 或同形对象）
    recall(query, k) -> [(key, score, gold_flag_or_None)]
    render_texts(keys) -> {key: 「日期头\\nrole: 正文」}
    close()                             销毁本题临时库

库生命周期 = 一道题（与 sqlite 臂同纪律，README 偏差清单 3b）：每题用
``<前缀>_<uuid8>`` 独立库名（从 DSN 库名替换），跑完即 DROP。销毁动作走
psycopg 既有 API（``DROP DATABASE ... WITH (FORCE)``，PG 13+）——本任务书
不写 SQL 删除字面以外的清理；销毁失败**留库**并在日志/异常消息里报库名，
绝不静默吞掉（否则主脑节点会攒一堆孤儿评测库）。

与生产协议的偏差全部声明在 README-realscore.md「双臂协议与真实跑分」
一节（provider 筛选臂旁路、时间衰减/情感/反馈权重恒中性值等）。
"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from lme_data import SUMM_HEADER_FMT  # 摘要条目日期头单点：与 sqlite 臂逐字同模板

logger = logging.getLogger("lme.backend_pg")

#: DSN 环境变量名（与主包 api.config.PG_DSN_ENV 同名；独立声明避免 import 主包）
PG_DSN_ENV = "KEEPSAKE_PG_DSN"

#: 临时库名前缀（可 env 覆盖；默认值保证与真实业务库不会撞名）
DEFAULT_DB_PREFIX = "lme_bench"

#: 每题库建库/销毁的连接超时秒数
ADMIN_CONNECT_TIMEOUT_S = 10


class PgDepsMissing(RuntimeError):
    """缺 psycopg / pgvector / keepsake 依赖 —— 真跑分应在主脑节点执行。

    可辨识的运行时错误（import 期不炸、构造期才炸），消息里带缺哪个包，
    上层按「本环境跑不了 PG 臂」显式处理，不静默降级成另一条臂。
    """


def _import_pg_stack() -> Dict[str, Any]:
    """惰性导入主包 PG 栈（keepsake.core.pg + psycopg）。

    import 链：``keepsake.core.pg`` 走 ``keepsake/__init__`` 门面 →
    ``adapters.hermes.provider`` → ``core.embedder → core.http``（httpx）→
    ``domain.splitter``（jieba）⇒ 缺 httpx / jieba / psycopg 任一都在这里炸。
    统一转成 :class:`PgDepsMissing` 带缺失包名（ModuleNotFoundError 的 name）。
    """
    try:
        import psycopg  # noqa: PLC0415 — optional 依赖（主脑节点已装）
    except ModuleNotFoundError as e:
        raise PgDepsMissing(
            f"PG 臂缺依赖: {e.name or e}（psycopg[binary,pool]；"
            "真跑分在主脑节点执行，本环境只测假服务）") from e
    try:
        from keepsake.core.pg import PgStorage  # noqa: PLC0415
    except ModuleNotFoundError as e:
        raise PgDepsMissing(
            f"PG 臂缺依赖: {e.name or e}（keepsake 主包 import 链缺包，"
            "常见是 httpx / jieba / snowballstemmer 未装）") from e
    return {"psycopg": psycopg, "PgStorage": PgStorage}


def _import_embedder() -> Any:
    """惰性导入主包 OpenAIEmbedder（缺 httpx ⇒ PgDepsMissing）。"""
    try:
        from keepsake.core.embedder import OpenAIEmbedder  # noqa: PLC0415
    except ModuleNotFoundError as e:
        raise PgDepsMissing(
            f"PG 臂嵌入器缺依赖: {e.name or e}（keepsake.core.embedder "
            "import 链缺包，常见是 httpx 未装）") from e
    return OpenAIEmbedder


def _import_frozen_clock() -> Any:
    """惰性导入 frozen_scoring_now（keepsake.core.shared 兼容层同名导出）。"""
    try:
        from keepsake.core.shared import frozen_scoring_now  # noqa: PLC0415
    except ModuleNotFoundError as e:
        raise PgDepsMissing(f"PG 臂缺依赖: {e.name or e}") from e
    return frozen_scoring_now


def _dsn_dbname(dsn: str) -> str:
    """从 DSN 里抠 dbname（``postgresql://u:p@host:port/dbname`` 末段）。

    只认 URL 形态（``KEEPSAKE_PG_DSN`` 的口径）；抠不出（key=value 空格形态
    或无库名）回 ``postgres`` —— 管理连接的目标库。**不解析口令**，原样保留
    DSN 其余部分。
    """
    rest = dsn.split("://", 1)[-1] if "://" in dsn else dsn
    path = rest.split("/", 1)[1] if "/" in rest else ""
    dbname = path.split("?", 1)[0].strip()
    return dbname or "postgres"


def _dsn_with_dbname(dsn: str, dbname: str) -> str:
    """DSN 库名替换成 ``dbname``（URL 形态；key=value 形态原样返回前先拆）。"""
    if "://" in dsn:
        scheme, rest = dsn.split("://", 1)
        creds_host = rest.split("/", 1)[0]
        return f"{scheme}://{creds_host}/{dbname}"
    # key=value 形态：dbname= 有则替换、无则追加
    parts = dsn.split()
    out = []
    replaced = False
    for p in parts:
        if p.startswith("dbname="):
            out.append(f"dbname={dbname}")
            replaced = True
        else:
            out.append(p)
    if not replaced:
        out.append(f"dbname={dbname}")
    return " ".join(out)


class PGQuestionStore:
    """单题独立 PG 评测库（接口与 ``memory_store.MemoryStore`` 同形）。

    参数:
        dsn:         生产 DSN（库会被替换成 ``<prefix>_<uuid8>`` 临时库）
        prefix:      临时库名前缀（缺省 ``lme_bench``）
        embedder:    可注入嵌入器（缺省 None = BM25 单路；与 sqlite 臂对照时
                     传主包 OpenAIEmbedder 得 BM25+KNN 混合路）
        scoring_now: 评分时钟（时间衰减的「现在」；run_bench 每题钉 question_date）
        db_name:     显式指定临时库名（测试注入用；缺省自动 ``<prefix>_<uuid8>``）
    """

    def __init__(self, dsn: str = "", prefix: str = DEFAULT_DB_PREFIX,
                 embedder: Optional[Any] = None,
                 scoring_now: Optional[datetime] = None,
                 db_name: str = ""):
        stack = _import_pg_stack()
        self._psycopg = stack["psycopg"]
        self._PgStorage = stack["PgStorage"]
        self._frozen_scoring_now = _import_frozen_clock()
        dsn = dsn or os.environ.get(PG_DSN_ENV, "")
        if not dsn:
            raise PgDepsMissing(
                f"PG 臂需要 DSN：环境变量 {PG_DSN_ENV} 未设置（或显式传 dsn 参数）")
        self._base_dsn = dsn
        self._admin_db = _dsn_dbname(dsn)
        self.db_name = db_name or f"{prefix}_{uuid.uuid4().hex[:8]}"
        self._qdsn = _dsn_with_dbname(dsn, self.db_name)
        self._scoring_now = scoring_now
        # 金标对照表：{(session_id, session_turn_no): frag_key}（ingest 时登记）
        self._gold_keys: Dict[Tuple[str, int], str] = {}
        # {frag_key: (session_id, session_turn_no)} —— recall 回填 gold 对照用
        self._turn_of_key: Dict[str, Tuple[str, int]] = {}
        # {frag_key: 日期头+正文} —— render_texts 的渲染视图
        self._text_of_key: Dict[str, str] = {}
        # {session_id: (日期原串, ISO)} —— 摘要条目（ingest_summary）的
        # created/日期头来源（ingest_turns 逐轮登记，同 sid 后到覆先到）
        self._summary_date_of: Dict[str, str] = {}
        self._summary_created: Dict[str, str] = {}
        self._created = False
        self._store: Optional[Any] = None
        self._create_db()
        self._open_store(embedder)

    # ------------------------------------------------------------------
    # 临时库生命周期
    # ------------------------------------------------------------------

    def _admin_connect(self, dbname: str) -> Any:
        """管理连接（autocommit —— CREATE/DROP DATABASE 不能进事务块）。"""
        conn = self._psycopg.connect(_dsn_with_dbname(self._base_dsn, dbname),
                                     connect_timeout=ADMIN_CONNECT_TIMEOUT_S,
                                     autocommit=True)
        return conn

    def _create_db(self) -> None:
        """建本题临时库（幂等：已存在照常继续 —— DROP 是收口时的责任）。"""
        with self._admin_connect(self._admin_db) as conn:
            cur = conn.cursor()
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s",
                        (self.db_name,))
            if cur.fetchone() is None:
                # 标识符不能走参数占位 —— 库名由 prefix(uuid8) 生成，字符集封闭
                # （``[a-z0-9_]``），双引号包裹后无注入面。
                cur.execute(f'CREATE DATABASE "{self.db_name}"')
            cur.close()
        self._created = True

    def _drop_db(self) -> bool:
        """销毁本题临时库。失败**留库**并返回 False（调用方日志报库名）。"""
        try:
            with self._admin_connect("postgres") as conn:
                cur = conn.cursor()
                # WITH (FORCE)（PG 13+）：主动踢掉残余连接（PgStorage 的池在
                # close 后已释放，这里是兜底）。销毁失败留库、由调用方报库名。
                cur.execute(f'DROP DATABASE IF EXISTS "{self.db_name}" WITH (FORCE)')
                cur.close()
            return True
        except Exception as e:      # noqa: BLE001 — 销毁失败不挡主流程
            logger.error("backend_pg: 临时库销毁失败（留库待人工清理）: %s: %s",
                         self.db_name, e)
            return False

    def _open_store(self, embedder: Optional[Any]) -> None:
        """建 PgStorage 实例并 ensure_index（schema/索引/向量列一次到位）。"""
        store = self._PgStorage(dsn=self._qdsn, embedder=embedder,
                                agent_id="bench", is_primary=True)
        if not store.ensure_index():
            raise RuntimeError(
                f"backend_pg: ensure_index 失败（库 {self.db_name}）——"
                "schema/索引没建齐，检索面会缺列缺索引，不静默继续")
        self._store = store

    # ------------------------------------------------------------------
    # 灌库（与 memory_store.MemoryStore.ingest_turns 同口径）
    # ------------------------------------------------------------------

    @staticmethod
    def _key_for(turn: Any) -> str:
        """条目 key —— 与 sqlite 臂逐字同口径
        （memory_store.ingest_turns：question_id|session|turn_no|content 的 sha256 前 12 位）。
        两臂同 key 才能同题对齐逐轮命中（README 偏差清单第 2 条）。"""
        tid = (turn.session_id, turn.session_turn_no)
        h = hashlib.sha256(
            f"{turn.question_id}|{tid[0]}|{tid[1]}|{turn.content or ''}".encode()
        ).hexdigest()[:12]
        return f"memory:frag:{h}"

    def ingest_turns(self, turns: Iterable[Any]) -> int:
        """批量灌轮（upsert 幂等；返回**新写入**条数）。

        * 条目时间戳 = ``turn.session_date_iso``（时间衰减语义与 sqlite 臂一致；
          解析失败落空串 ⇒ 衰减按「空 created 最坏档 0.01」处理）。
        * ``created`` 是基准数据的会话时刻 —— ``upsert_fragment`` 按调用方给的
          字段原样落库（``store()`` 落「写入时刻」，这里必须落会话时刻）。
        * 情感/反馈/实体等字段落中性值（'' / '0'）：基准数据上不存在这些信号，
          生产公式对中性值恒权重 1.0 —— 偏差声明见 README 偏差清单 PG-1。
        """
        written = 0
        seen: set = set()
        for turn in turns:
            tid = (turn.session_id, turn.session_turn_no)
            if tid in seen:
                continue
            seen.add(tid)
            content = turn.content or ""
            if not content.strip():
                continue
            key = self._key_for(turn)
            fields = {
                "key": key,
                "content": content,
                "tags": "agent:bench",
                "category": "haystack",
                "source": "longmemeval",
                "created": turn.session_date_iso or "",
                "sentiment_score": "0",
                "sentiment_label": "",
                "feedback_score": "0",
                "fragment_type": "fact",
                "valid_until": "",
                "is_archived": "0",
                "invalid_at": "",
            }
            if not self._store.upsert_fragment(fields):
                raise RuntimeError(f"backend_pg: upsert 失败 key={key}")
            self._turn_of_key[key] = tid
            self._text_of_key[key] = turn.with_header()
            # 摘要条目（ingest_summary）的 created/日期头来源：同 sid 后到覆先到
            self._summary_date_of[turn.session_id] = turn.session_date
            self._summary_created[turn.session_id] = turn.session_date_iso or ""
            if getattr(turn, "gold", False):
                self._gold_keys[tid] = key
            written += 1
        return written

    # ------------------------------------------------------------------
    # 检索（生产混合路：有 embedder = BM25+KNN RRF 融合；无 = BM25 单路）
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # 摘要条目（G 形态：会话摘要中间层；与 sqlite 臂同口径）
    # ------------------------------------------------------------------

    def ingest_summary(self, question_id: str, session_id: str,
                       text: str) -> Optional[str]:
        """一个会话摘要 → 额外记忆条目（键 ``SUMM:<sid>``）。

        与 ``memory_store.MemoryStore.ingest_summary`` 逐字同口径：tags =
        ``agent:bench sess:<sid> kind:summary``（``sess:`` 归组正路 +
        ``kind:`` 识别），created = 该会话日期 ISO，gold=False，
        ``session_turn_no=0``（不与真轮撞号）。走 ``upsert_fragment`` 既有
        API（upsert 幂等 —— 重复调用覆盖同键，不重复计数）。返回键；
        ``text`` 空白 ⇒ None（宁缺毋滥的入库侧兜底）。
        """
        content = str(text or "").strip()
        if not content:
            return None
        key = f"SUMM:{session_id}"
        fields = {
            "key": key,
            "content": content,
            "tags": f"agent:bench sess:{session_id} kind:summary",
            "category": "summary",
            "source": "longmemeval",
            "created": self._summary_created.get(session_id, ""),
            "sentiment_score": "0",
            "sentiment_label": "",
            "feedback_score": "0",
            "fragment_type": "summary",
            "valid_until": "",
            "is_archived": "0",
            "invalid_at": "",
        }
        if not self._store.upsert_fragment(fields):
            raise RuntimeError(f"backend_pg: upsert 失败 key={key}")
        self._turn_of_key[key] = (session_id, 0)
        self._text_of_key[key] = (
            f"{SUMM_HEADER_FMT.format(date=self._summary_date_of.get(session_id, ''))}"
            f"\nsummary: {content}")
        return key

    def recall(self, query: str, k: int = 10) -> List[Tuple[str, float, Optional[bool]]]:
        """检索 top-k：``[(fragment_key, score, gold_flag_or_None)]``。

        走生产 ``search()`` 统一入口（有 embedder ⇒ BM25+KNN 两路并行 + RRF
        融合 + v2 后置过滤；无 ⇒ BM25 单路），**绕过 provider 层的筛选臂**
        （基准库里没有 screening 语义的输入，偏差声明 README PG-2）。
        ``is_primary=True`` + 单租户 ``agent:bench`` ⇒ 可见性恒全量。
        评分时钟在本调用期间钉死（镜像 sqlite 臂 per-question 的
        ``scoring_now`` 冻结用法）。
        """
        k = max(1, int(k))
        with self._frozen_scoring_now(self._scoring_now):
            ranked = self._store.search(query)
        # 命中不足 k 时按 created 降序补足（与 sqlite 臂 _pad_rows 同语义：
        # 检索器对每题总给出 k 条上下文；补足条 score=0.0）
        chosen = [(f.get("_key", ""), float(f.get("_combined_score", 0.0) or 0.0))
                  for f in ranked if f.get("_key")]
        seen: set = set()
        deduped: List[Tuple[str, float]] = []
        for key, score in chosen:
            if key in seen:
                continue
            seen.add(key)
            deduped.append((key, score))
        if len(deduped) < k:
            for key in self._pad_keys(exclude=seen):
                deduped.append((key, 0.0))
                if len(deduped) >= k:
                    break
        hits: List[Tuple[str, float, Optional[bool]]] = []
        for key, score in deduped[:k]:
            tid = self._turn_of_key.get(key)
            gold: Optional[bool] = None if tid is None else tid in self._gold_keys
            hits.append((key, score, gold))
        return hits

    def _pad_keys(self, exclude: set) -> List[str]:
        """补足窗口候选：全部有效条目按 created 降序（新→旧，空 created 最后）。

        经 ``scan_fragment_keys``（StorageBase 既有 keyset 分页入口）取全量 key，
        再用 ``get_fragments_batch`` 取 created 排序 —— 不写裸 SQL（本任务书纪律：
        清理/维护动作走主包既有 API）。候选量级 = 本题 haystack（≤百轮），一次
        全取没有分页压力。
        """
        keys: List[str] = []
        cursor = ""
        while True:
            cursor, page = self._store.scan_fragment_keys(cursor=cursor, limit=500)
            keys.extend(page)
            if not cursor:
                break
        keys = [k for k in keys if k and k not in exclude]
        if not keys:
            return []
        frags = self._store.get_fragments_batch(keys)
        rows = []
        for k in keys:
            created = str((frags.get(k) or {}).get("created", "") or "")
            rows.append((created, k))
        rows.sort(key=lambda ck: ck[0], reverse=True)
        return [k for _c, k in rows]

    # ------------------------------------------------------------------
    # 对外契约接口
    # ------------------------------------------------------------------

    def session_of(self, keys: List[str]) -> Dict[str, str]:
        """{frag_key: session_id} —— D 形态（agg.SessionAggregator）的键→会话映射。

        与 sqlite 臂同口径：载体是灌库时登记的内存对照表 ``_turn_of_key``
        （ingest_turns 本来就记 ``(session_id, session_turn_no)``），零 SQL、
        零 schema 变化。查不到的键不在返回映射里（agg 侧归 pseudo-session 兜底）。
        """
        out: Dict[str, str] = {}
        for k in keys:
            tid = self._turn_of_key.get(k)
            if tid is not None:
                out[k] = tid[0]
        return out

    def turn_no_of(self, keys: List[str]) -> Dict[str, int]:
        """{frag_key: session_turn_no} —— 聚合填充的「会话内原始轮次顺序」来源。"""
        out: Dict[str, int] = {}
        for k in keys:
            tid = self._turn_of_key.get(k)
            if tid is not None:
                out[k] = tid[1]
        return out

    def render_texts(self, keys: List[str]) -> Dict[str, str]:
        """{frag_key: 「日期头\\nrole: 正文」}（与 sqlite 臂同模板：Turn.with_header）。"""
        return {k: self._text_of_key[k] for k in keys if k in self._text_of_key}

    def gold_index(self) -> Dict[Tuple[str, int], str]:
        """金标轮对照表 ``{(session_id, session_turn_no): frag_key}``。"""
        return dict(self._gold_keys)

    def fragment_count(self) -> int:
        """已灌条数（ingest 登记口径；续跑幂等断言用）。"""
        return len(self._turn_of_key)

    def close(self) -> None:
        """关存储实例 + 销毁临时库。销毁失败留库并日志报库名（不静默）。"""
        store, self._store = self._store, None
        if store is not None:
            try:
                store.close()       # 关本实例检索线程池 + 私有池引用（共享池不关）
            except Exception as e:  # noqa: BLE001
                logger.warning("backend_pg: PgStorage.close 失败: %s: %s",
                               type(e).__name__, e)
        if self._created:
            if not self._drop_db():
                print(f"backend_pg: ⚠️ 临时库未销毁（请人工清理）: {self.db_name}",
                      file=sys.stderr)


def make_question_store(scoring_now: Optional[datetime] = None,
                        embedder: Optional[Any] = None,
                        dsn: str = "",
                        prefix: str = DEFAULT_DB_PREFIX) -> PGQuestionStore:
    """单题独立 PG 评测库工厂（lme_run_pg 逐题调用，用完即 close）。

    语义与 ``memory_store.make_question_store`` 同构：检索测量是
    per-question 的 —— num_gold / recall@k 分母 / BM25 的 df 统计都以本题
    haystack 为全集；每题独立临时库保证跨题零污染。
    """
    return PGQuestionStore(dsn=dsn, embedder=embedder, scoring_now=scoring_now,
                           prefix=prefix)


def make_embedder(base_url: str, model: str, key_file: str) -> Optional[Any]:
    """按三旗标造主包 OpenAIEmbedder（BM25+KNN 混合路用；无旗标 = BM25 单路）。

    密钥只从文件读（明文不进命令行/日志/代码）。``base_url`` 传 OpenAI 兼容
    服务根（如 ``https://api.siliconflow.cn/v1``），主包内部自行拼
    ``/embeddings`` 端点。模型未登记维度 ⇒ 主包按「不可用」降级（get_embedding
    恒 None ⇒ 纯 BM25 路），这里照常返回实例（行为归主包管，不重复实现）。
    """
    if not (base_url and model):
        return None
    OpenAIEmbedder = _import_embedder()
    key = ""
    if key_file:
        kf = Path(key_file).expanduser()
        if not kf.is_file():
            raise ValueError(f"--embed-key-file 不存在: {kf}")
        key = kf.read_text(encoding="utf-8").strip()
    return OpenAIEmbedder(api_key=key, base_url=base_url, model=model)
