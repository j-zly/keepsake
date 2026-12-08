# /// script
# requires-python = ">=3.12"
# ///
"""keepsake 适配器 —— 进程内 SQLite 后端实例（离线自洽，零网络零生产库）。

🔴 **为什么是「镜像」而不是 `import keepsake`**：本执行环境（python3.12，红线
「不装任何新 pip 依赖」）缺 jieba / httpx / snowballstemmer，而主包的导入链
``keepsake/__init__ → adapters.hermes.provider → core.embedder → core.http``
一进来就拉 httpx、``domain.splitter`` 一进来就拉 jieba ⇒ **import 主包即炸**。
现有仓内测试同样如此（``tests/test_recall_quality.py`` 在本机 collect 就报
``No module named 'httpx'``）。所以本文件把被测语义**逐字镜像**进一个自包含
后端（sqlite3 标准库 + FTS5），每条口径在注释里标明镜像源（``镜像:``）。

镜像源清单（改任一侧必须对照另一侧，注释锚点与源文件同名）：
  * key 算法 / 三路索引拼装      — core/sqlite.py::store/_fts_tokens
  * BM25 公式与参数 (k1=1.2,b=.75) — core/pg.py::bm25_score
  * 候选窗口粗排 / 零命中救援档   — core/sqlite.py::search_bm25/_like_fallback_rows
  * 重排公式 / 后置过滤 / tiebreak — core/shared.py::rerank_with_decay/
    apply_v2_filters/tiebreak_by_key（本库无同义词表、无热词/注意力快照 ⇒
    hot_w=attn_w=1.0 天然成立；superseded 继承在「零封边」的评测库里是死路径）
  * 封边语义（is_latest/supersedes）— core/shared.py::CHAIN_HEAD_SQL 与
    base.StorageBase.supersede_fragment 契约
  * 检索过滤（链头/活记忆/长度地板）— core/sqlite.py::_search_filter_sql

🔴 **绝不连接任何生产库或本机 8210/8200 服务**：数据库文件落 `tempfile` 临时
目录（构造参数可显式指定），生命周期随适配器实例，`close()` 删除落盘痕迹。

嵌入器**必须可注入**（构造参数 ``embedder``），默认给确定性 stub
（sha256 派生定长向量）。生产嵌入器接入点见 ``StubEmbedder`` 尾部的注释锚点。
"""

from __future__ import annotations

import hashlib
import math
import re
import sqlite3
import struct
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from lme_data import DATE_HEADER_FMT, SUMM_HEADER_FMT, SUMM_TURN_NO  # noqa: F401 — DATE_HEADER_FMT 由 Turn.date_header 使用
# ---------------------------------------------------------------------------
# 常量 —— 逐字镜像自主包（镜像: core/pg.py / core/shared.py）
# ---------------------------------------------------------------------------

#: BM25 参数（镜像: core/pg.py::BM25_K1/BM25_B，RediSearch 默认）
BM25_K1 = 1.2
BM25_B = 0.75

#: 候选窗口 / 返回条数（镜像: core/pg.py::DEFAULT_BM25_LIMIT=200 / DEFAULT_FINAL_LIMIT=5）
BM25_LIMIT = 200
FINAL_LIMIT = 5

#: 时间衰减半衰期（镜像: core/shared.py::DECAY_HALF_DAYS=60）
DECAY_HALF_DAYS = 60

#: 检索面长度地板（镜像: core/shared.py::DEFAULT_MAX_CONTENT_LEN=5000）
MAX_CONTENT_LEN = 5000

#: v2 相似度地板（镜像: core/shared.py apply_v2_filters 的 floor 默认 0.05）
V2_MIN_SCORE = 0.05

#: 零命中救援档常数分（镜像: core/shared.py::TRGM_FALLBACK_SCORE=1.0）
TRGM_FALLBACK_SCORE = 1.0

#: 词元口径（镜像: core/shared.py::LEXEME_RE = r"\w+" unicode）
LEXEME_RE = re.compile(r"\w+", re.UNICODE)

#: ASCII 词摘取（镜像: domain/splitter.py::ASCII_WORD_RE）
ASCII_WORD_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9_\-']*")

#: ASCII 词的词元口径（镜像: domain/splitter.py::_ASCII_LEXEME_RE）
_ASCII_LEXEME_RE = re.compile(r"[^\W_]+|_+")

#: 词干化白名单（镜像: domain/splitter.py::STEM_EXEMPT，本环境无词干器，
#: 词干化恒等于「小写化」，保留清单是给「生产嵌入器/真词干器接入时」的锚点）
_STEM_EXEMPT = frozenset({
    "agent", "tier", "core", "core_candidate", "shared",
    "corrected", "consumed", "superseded",
})

#: 查询式 sanitize 的分隔符（镜像: core/shared.py::_sanitize_terms 的 r"[/\-_.]+"）
_SANITIZE_SPLIT_RE = re.compile(r"[/\-_.]+")

#: 链头判据 SQL（镜像: core/shared.py::CHAIN_HEAD_SQL）
CHAIN_HEAD_SQL = "COALESCE(is_latest, '1') <> '0'"

#: 评分默认身份（评测库单租户：所有条目归 agent:bench，检索以 primary 走全量）
AGENT_ID = "bench"

FTS_TABLE = "ks_fragment_fts"

_CREATE_FRAGMENT = """
CREATE TABLE IF NOT EXISTS ks_fragment (
    key TEXT PRIMARY KEY, content TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL DEFAULT '', sentiment_score TEXT NOT NULL DEFAULT '0',
    sentiment_label TEXT NOT NULL DEFAULT '', feedback_score TEXT NOT NULL DEFAULT '0',
    entities TEXT NOT NULL DEFAULT '', fragment_type TEXT NOT NULL DEFAULT '',
    valid_until TEXT NOT NULL DEFAULT '', is_archived TEXT NOT NULL DEFAULT '',
    superseded_by TEXT NOT NULL DEFAULT '', superseded_at TEXT NOT NULL DEFAULT '',
    corrected_at TEXT NOT NULL DEFAULT '', invalid_at TEXT NOT NULL DEFAULT '',
    is_latest TEXT NOT NULL DEFAULT '1', applicability TEXT NOT NULL DEFAULT '',
    hash TEXT NOT NULL DEFAULT '', content_tsv TEXT NOT NULL DEFAULT '', rev TEXT NOT NULL DEFAULT '1',
    embed_bin BLOB
)
"""
_CREATE_FTS = (
    f"CREATE VIRTUAL TABLE IF NOT EXISTS {FTS_TABLE} USING fts5("
    f"frag_key UNINDEXED, content_tok, tokenize='unicode61')"
)


def _sha12(text: str) -> str:
    """内容 hash 前 12 位（镜像: core/sqlite.py::_sha12）。"""
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def _stem_english(word: str) -> str:
    """英文词干化的**降级形态**：小写化。

    真正的 Porter2 需要 snowballstemmer（本环境红线不许装）。小写化保留了两头
    最要紧的对称性（索引与查询走同一个函数 ⇒ 不出现单边词干化），代价是
    "running"/"run" 不再合并 —— 记入 README 协议偏差清单第 4 条。

    # ⚓ 生产嵌入器/生产词干器接入锚点：这里替换成
    #    ``from keepsake.domain.splitter import stem_english; return stem_english(word)``
    #    （需环境已装 snowballstemmer；接口不变，索引/查询两侧自动同形）。
    """
    if not word or len(word) < 3 or not word.isascii() or not word.isalpha():
        return word
    low = word.lower()
    return low if low not in _STEM_EXEMPT else word


def segment_lexemes(text: str, stem: bool = True) -> List[str]:
    """文本 → 词元（镜像: domain/splitter.py::segment_lexemes）。
    ASCII 词先摘出（不过分词器），其余段按 unicode61 的 `\\w+` 口径切；
    ``stem=True`` 时对 ASCII 纯字母词追加词干化（本环境 = 小写化）。
    主包里「其余段进 jieba」那一步在本镜像里由 `\\w+` 直接覆盖 —— LongMemEval
    语料是英文，非 ASCII 段接近零；口径偏差记入 README 第 4 条。
    """
    if not text:
        return []
    lexemes: List[str] = []
    pos = 0
    for m in ASCII_WORD_RE.finditer(text):
        if m.start() > pos:
            lexemes.extend(LEXEME_RE.findall(text[pos:m.start()]))
        lexemes.extend(_ASCII_LEXEME_RE.findall(m.group()))
        pos = m.end()
    if pos < len(text):
        lexemes.extend(LEXEME_RE.findall(text[pos:]))
    if not stem:
        return lexemes
    return [_stem_english(x) for x in lexemes]


def _fts_tokens(content: str, entities: str, tags: str) -> str:
    """三路索引拼装（镜像: core/sqlite.py::_fts_tokens：正文+实体词干化、标签流不词干化）。"""
    parts = []
    for text, do_stem in ((content, True), (entities, True), (tags, False)):
        toks = segment_lexemes(text or "", stem=do_stem)
        if toks:
            parts.append(" ".join(toks))
    return " ".join(parts)


def _fts_match_expr(terms: List[str]) -> str:
    """查询词 → FTS5 MATCH 表达式（逐词双引号、OR 连接；镜像: core/sqlite.py）。"""
    parts = ['"' + t.replace('"', '""') + '"' for t in terms if t]
    return " OR ".join(parts)


def bm25_score(tfs: Dict[str, float], doclen: float, n_docs: float,
               avgdl: float, dfs: Dict[str, float]) -> float:
    """RediSearch 变体 BM25（镜像: core/pg.py::bm25_score，逐字同公式）。

        idf(t) = ln(1 + (N - df(t) + 0.5) / (df(t) + 0.5))
        score  = Σ_t idf(t) * tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl/avgdl))
    """
    if not tfs or n_docs <= 0 or avgdl <= 0:
        return 0.0
    denom_base = BM25_K1 * (1.0 - BM25_B + BM25_B * (float(doclen) / avgdl))
    total = 0.0
    for term, tf in tfs.items():
        tf = float(tf)
        if tf <= 0:
            continue
        df = float(dfs.get(term, 0.0))
        if df <= 0:
            continue
        idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
        total += idf * (tf * (BM25_K1 + 1.0)) / (tf + denom_base)
    return total


class StubEmbedder:
    """确定性 stub 嵌入器：文本 sha256 → 定长 float 向量（零网络零依赖）。

    只为满足存储层的「embedder 注入点」契约（写 float32 blob），**不参与检索
    排序**（BM25 是唯一打分路，与 keepsake 生产「无向量路时 BM25 单路」同构）。
    同文本恒同向量、异文本几乎必异向量 —— 断言确定性测试靠这个性质。

    # ⚓ 生产嵌入器接入锚点（同名接口替换）：实现 ``get_embedding(text) ->
    #    Optional[list[float]]`` 与 ``dimension`` 属性即可传入 ``MemoryStore(
    #    embedder=...)``。参考 keepsake 生产实现 src/keepsake/core/embedder.py
    #    的 ``OpenAIEmbedder``（OpenAI 兼容 /v1/embeddings，模型维度登记表见
    #    同文件 ``_MODEL_DIMENSIONS``）。评测口径影响记入 README 第 5 条。
    """

    dimension = 256

    def get_embedding(self, text: str) -> Optional[list]:
        if not text:
            return None
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        # digest 32 字节 → 64 个分量（高半字节序 + 低半字节序）→ 复读 4 遍补满 256 维
        vec = [((b >> 4) - 7.5) / 7.5 for b in digest]
        vec += [((b & 0x0F) - 7.5) / 7.5 for b in digest]
        return (vec * 4)[: self.dimension]


class MemoryStore:
    """进程内 SQLite keepsake 镜像后端。

    参数:
        db_path: 数据库文件路径；缺省落临时目录（``tempfile.mkdtemp``）。
                 传 ``:memory:`` 走纯内存（测试隔离用）。
        embedder: 可注入嵌入器（缺省 :class:`StubEmbedder`）。

    接口（本任务契约）:
        ingest_turns(turns)                    批量灌轮
        recall(query, k) -> [RecallHit]        检索 + 金标对照
        gold_index()                           金标轮集合（对照用）
        close()                                关连接并清临时目录
    """

    def __init__(self, db_path: str = "", embedder: Optional[Any] = None,
                 keep_db: bool = False,
                 scoring_now: Optional[datetime] = None):
        if db_path:
            self._db_path = db_path
            self._tmp_dir: Optional[str] = None
        else:
            self._tmp_dir = tempfile.mkdtemp(prefix="lme_bench_")
            self._db_path = str(Path(self._tmp_dir) / "bench.db")
        self._embedder = embedder if embedder is not None else StubEmbedder()
        self._keep_db = bool(keep_db)
        # 评分时钟（镜像: core/shared.py::frozen_scoring_now 的评测器用法）：
        # 给了就把时间衰减的「现在」钉死（run_bench 每题钉在 question_date），
        # 不给读真实墙钟（交互调试用）。⇒ 检索结果跨轮逐字可复现。
        self._scoring_now = scoring_now
        self._conn: Optional[sqlite3.Connection] = None
        # 金标对照表：{(session_id, session_turn_no): frag_key}（ingest 时登记）
        self._gold_keys: Dict[Tuple[str, int], str] = {}
        # {frag_key: (session_id, session_turn_no)} —— recall 回填 gold 对照用
        self._turn_of_key: Dict[str, Tuple[str, int]] = {}
        # {frag_key: 日期头+正文} —— render_texts 的渲染视图（ingest 时登记）
        self._text_of_key: Dict[str, str] = {}
        # {session_id: 已灌 session_turn_no 集合} —— 续跑幂等判重键
        self._ingested_turns: Dict[str, set] = {}
        # {session_id: (日期原串, ISO)} —— 摘要条目（ingest_summary）的
        # created/日期头来源（ingest_turns 逐轮登记，同 sid 后到覆先到）
        self._summary_date_of: Dict[str, str] = {}
        self._summary_created: Dict[str, str] = {}
        self._ensure_schema()

    # ------------------------------------------------------------------
    # 连接与 schema
    # ------------------------------------------------------------------

    def _conn_or_raise(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(self._db_path, check_same_thread=False,
                                         isolation_level=None)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
        return self._conn

    def _ensure_schema(self) -> None:
        conn = self._conn_or_raise()
        conn.execute(_CREATE_FRAGMENT)
        conn.execute(_CREATE_FTS)
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS idx_ks_frag_created ON ks_fragment (created)")

    # ------------------------------------------------------------------
    # 灌库
    # ------------------------------------------------------------------

    def ingest_turns(self, turns: Iterable[Any]) -> int:
        """批量灌入轮（lme_data.Turn 或同形对象）。返回**新写入**条数。

        * 条目时间戳 = session 日期的 ISO 形态（``turn.session_date_iso``）；
          解析失败落空串（衰减按「空 created 最坏档 0.01」处理，与主包同口径）。
        * 幂等：同 session 同轮次（``session_id, session_turn_no``）重复灌入
          直接跳过（run_bench 续跑不重复灌库靠这一层）。
        * 同正文不同轮 = 不同条目（key 带 turn 序号后缀），不触发主包
          ``store()`` 的版本化分叉 —— 评测库里每轮唯一，检索面不丢任何轮。
        * 归属：全部落 ``agent:bench`` 标签 + 检索恒 primary，可见性恒全量。
        """
        written = 0
        conn = self._conn_or_raise()
        for turn in turns:
            tid = (turn.session_id, turn.session_turn_no)
            seen = self._ingested_turns.setdefault(turn.session_id, set())
            if tid[1] in seen:
                continue
            content = turn.content or ""
            if not content.strip():
                self._ingested_turn_keys.add(tid)
                continue
            created = turn.session_date_iso or ""
            tags = f"agent:{AGENT_ID}"
            # entities 列：内容词元（去重排序截断）——进三路索引的第二路
            #（镜像: store() 落 extract_entities 后逗号串、索引三路都读 entities）
            entities = ",".join(sorted({w for w in LEXEME_RE.findall(content)}))[:2000]
            tokens = _fts_tokens(content, entities, tags)
            # 主包 key = memory:frag:<sha12>；这里把轮身份并进 hash 输入，
            # 同正文跨轮/跨题不撞 key（主包撞 key 走版本化，评测库语义=逐轮独立）
            key = f"memory:frag:{hashlib.sha256(f'{turn.question_id}|{tid[0]}|{tid[1]}|{content}'.encode()).hexdigest()[:12]}"
            blob = None
            vec = None
            if self._embedder is not None:
                vec = self._embedder.get_embedding(content)
            if vec:
                blob = struct.pack(f"{len(vec)}f", *vec)
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT INTO ks_fragment (key, content, tags, category, source, "
                    "created, sentiment_score, sentiment_label, feedback_score, "
                    "entities, fragment_type, valid_until, is_archived, "
                    "superseded_by, superseded_at, corrected_at, invalid_at, "
                    "is_latest, applicability, "
                    "hash, content_tsv, rev) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (key, content, tags, "haystack", "longmemeval",
                     created, "0", "", "0", entities, "fact", "", "0",
                     "", "", "", "", "1", "", _sha12(content), tokens, "1"),
                )
                if blob:
                    conn.execute("UPDATE ks_fragment SET embed_bin = ? WHERE key = ?",
                                 (sqlite3.Binary(blob), key))
                conn.execute(f"DELETE FROM {FTS_TABLE} WHERE frag_key = ?", (key,))
                if tokens:
                    conn.execute(
                        f"INSERT INTO {FTS_TABLE} (frag_key, content_tok) VALUES (?,?)",
                        (key, tokens))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            self._ingested_turns[turn.session_id].add(tid[1])
            self._turn_of_key[key] = tid
            self._text_of_key[key] = turn.with_header()
            # 摘要条目（ingest_summary）的 created/日期头来源：同 sid 后到覆先到
            # （同会话多轮同日期，值恒同 —— 覆盖无信息损失）
            self._summary_date_of[turn.session_id] = turn.session_date
            self._summary_created[turn.session_id] = turn.session_date_iso or ""
            if getattr(turn, "gold", False):
                self._gold_keys[tid] = key
            written += 1
        return written

    # ------------------------------------------------------------------
    # 检索（镜像 search_bm25 + rerank_with_decay + apply_v2_filters）
    # ------------------------------------------------------------------

    @staticmethod
    def _sanitize_terms(terms: Iterable[str], limit: int = 40) -> List[str]:
        """查询词清理（镜像: core/shared.py::_sanitize_terms，逐条同判据）。"""
        out: List[str] = []
        seen: set = set()
        for t in terms:
            for piece in str(t).split():
                piece = piece.strip()
                if not piece:
                    continue
                candidates = ([p for p in _SANITIZE_SPLIT_RE.split(piece) if p]
                              if _SANITIZE_SPLIT_RE.search(piece) else [piece])
                for cand in candidates:
                    if not cand or cand in seen:
                        continue
                    if not any(ch.isalnum() or "一" <= ch <= "鿿" for ch in cand):
                        continue
                    if len(cand) <= 2 and cand.isascii() and cand.islower():
                        continue
                    seen.add(cand)
                    out.append(cand)
                    if len(out) >= limit:
                        return out
        return out

    @staticmethod
    def _query_lexemes(terms: Iterable[str]) -> List[str]:
        """查询词 → 与索引同形词元（镜像: core/shared.py::query_lexemes）。"""
        out: List[str] = []
        seen: set = set()
        for t in terms:
            for lex in LEXEME_RE.findall(str(t)):
                low = lex.lower()
                if not low or low in seen:
                    continue
                if not any(ch.isalnum() for ch in lex):
                    continue
                if low.isdigit() and len(low) <= 2:
                    continue
                seen.add(low)
                out.append(lex)
                st = _stem_english(lex)
                sl = st.lower()
                if sl and sl != low and sl not in seen:
                    seen.add(sl)
                    out.append(st)
        return out

    def _bm25_stats(self, terms: List[str]) -> Tuple[float, float, Dict[str, float]]:
        """语料统计 (N, avgdl, dfs)（镜像: core/sqlite.py::_bm25_stats 的 SQL 口径）。"""
        conn = self._conn_or_raise()
        n_docs, total_len = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(CASE WHEN content_tsv = '' THEN 0 ELSE "
            "length(content_tsv) - length(replace(content_tsv, ' ', '')) + 1 END), 0) "
            "FROM ks_fragment").fetchone()
        singles = sorted({t.lower() for t in terms if LEXEME_RE.fullmatch(t)})
        dfs: Dict[str, float] = {}
        for t in singles:
            dfs[t] = float(conn.execute(
                f"SELECT COUNT(*) FROM ks_fragment f JOIN {FTS_TABLE} "
                f"ON {FTS_TABLE}.frag_key = f.key WHERE {FTS_TABLE} MATCH ?",
                (_fts_match_expr([t]),)).fetchone()[0])
        n_docs_f = float(n_docs or 0)
        avgdl = (float(total_len or 0) / n_docs_f) if n_docs_f > 0 else 0.0
        return n_docs_f, avgdl, dfs

    def _candidate_rows(self, expr: str) -> List[tuple]:
        """候选窗口（镜像: search_bm25 主路 SQL；过滤谓词逐条同口径）。"""
        conn = self._conn_or_raise()
        where = " AND ".join([
            "invalid_at = ''",
            "(valid_until = '' OR valid_until > ?)",
            CHAIN_HEAD_SQL,
            "content <> '' AND length(content) <= %d" % MAX_CONTENT_LEN,
        ])
        rows = conn.execute(
            f"SELECT f.key, f.content, f.tags, f.created, f.content_tsv, "
            f"-bm25({FTS_TABLE}) AS bm25_pos "
            f"FROM {FTS_TABLE} JOIN ks_fragment f ON f.key = {FTS_TABLE}.frag_key "
            f"WHERE {FTS_TABLE} MATCH ? AND {where} "
            f"ORDER BY bm25_pos DESC, f.key LIMIT ?",
            (expr, self._now_for_scoring().isoformat(), BM25_LIMIT)).fetchall()
        return rows

    def _now_for_scoring(self) -> datetime:
        """"现在"：评分时钟冻结值优先（镜像: shared.scoring_now 的语义）。"""
        return self._scoring_now or datetime.now(timezone.utc)

    def _like_fallback_rows(self, query: str) -> List[tuple]:
        """零命中救援档：正文子串匹配（镜像: core/sqlite.py::_like_fallback_rows）。"""
        text = (query or "").strip()
        if not text:
            return []
        pattern = ("%" + text.replace("\\", "\\\\").replace("%", "\\%")
                   .replace("_", "\\_") + "%")
        conn = self._conn_or_raise()
        return conn.execute(
            "SELECT f.key, f.content, f.tags, f.created, f.content_tsv, "
            "0 AS bm25_pos FROM ks_fragment f WHERE f.content LIKE ? ESCAPE '\\' "
            "ORDER BY f.key LIMIT ?",
            (pattern, BM25_LIMIT)).fetchall()

    def _rank(self, query: str) -> List[Dict[str, Any]]:
        """打分重排主链（镜像: search_bm25 → rerank_with_decay → tiebreak）。"""
        terms = self._query_lexemes(self._sanitize_terms([query]))
        if not terms:
            return []
        expr = _fts_match_expr(terms)
        rows = self._candidate_rows(expr)
        is_fallback = False
        if not rows:
            rows = self._like_fallback_rows(query)
            is_fallback = bool(rows)
        if not rows:
            return []
        if is_fallback:
            n_docs, avgdl, dfs = 0, 0.0, {}
        else:
            n_docs, avgdl, dfs = self._bm25_stats(terms)

        lower_terms = {t.lower() for t in terms}
        frags: List[Dict[str, Any]] = []
        now = self._now_for_scoring()
        for key, content, tags, created, tsv, _pos in rows:
            words = [w.lower() for w in (tsv or "").split()]
            counts: Dict[str, float] = {}
            for w in words:
                if w in lower_terms:
                    counts[w] = counts.get(w, 0.0) + 1.0
            score = (TRGM_FALLBACK_SCORE if is_fallback
                     else bm25_score(counts, float(len(words)), n_docs, avgdl, dfs))
            frags.append({"_key": key, "content": content, "tags": tags,
                          "created": created, "_bm25_score": score})

        # -- rerank_with_decay（镜像）: 归一化 sim + 时间衰减。
        #    情绪/反馈权重按中性值 1.0（评测库 sentiment='0'、feedback='0'
        #    时主包公式恰为 1.0，逐字等价）；热词/注意力快照为空 ⇒ 1.0。
        #    🔴 与主包的一致性细节：BM25 分为 0 的候选（候选窗口在「有分候选」
        #    之前截断的余行），主包 rerank 里 sim=0、combined=0、过 0.05 地板被剔
        #    ⇒ 结果一致；但 FTS 候选**不为空**时主包不触发救援档（救援档只在
        #    search_bm25 的 rows 全空时走）—— 这里同样只在 is_fallback 时给常数分。
        max_raw = max((f["_bm25_score"] for f in frags), default=1.0)
        if max_raw < 0.001:
            max_raw = 1.0
        for f in frags:
            f["_sim"] = f["_bm25_score"] / max_raw
            decay = 0.01
            if f["created"]:
                try:
                    # 镜像: rerank_with_decay 用 datetime.fromisoformat 直读；
                    # 主包落库恒 aware UTC ⇒ 评测库的 created 也恒 aware，
                    # naive 值视为坏值走 0.01 最坏档（不假设时区、不静默拼钟）
                    dt = datetime.fromisoformat(f["created"])
                    if dt.tzinfo is None:
                        decay = 0.01
                    else:
                        age_days = max(0.0, (now - dt).total_seconds() / 86400.0)
                        decay = 2.0 ** (-age_days / DECAY_HALF_DAYS)
                except (ValueError, TypeError):
                    decay = 0.01
            f["_combined_score"] = f["_sim"] * decay
        frags.sort(key=lambda x: x["_combined_score"], reverse=True)
        # tiebreak（镜像: storage_shared.tiebreak_by_key）：总分降序为主键、
        # 同分按 key 字典序升序 —— 单次组合排序，不是三连 sort
        frags.sort(key=lambda f: (-f["_combined_score"], f["_key"]))
        # v2 min_score 地板（镜像: apply_v2_filters 第四道）
        kept = [f for f in frags if f["_sim"] >= V2_MIN_SCORE]
        return kept[:FINAL_LIMIT]

    # ------------------------------------------------------------------
    # 对外契约接口
    # ------------------------------------------------------------------

    def recall(self, query: str, k: int = 10) -> List[Tuple[str, float, Optional[bool]]]:
        """检索 top-k：``[(fragment_key, score, gold_flag_or_None)]``。

        ``gold_flag``：True/False = 该命中轮的 has_answer 真值；None = 该 key
        不在金标对照表里（理论上不出现，兜底给 None 表示「对照不到」）。
        ``score`` = 重排后的 combined（0~1 相对值，只作名次依据不作绝对口径）。
        """
        k = max(1, int(k))
        ranked = self._rank(query)
        # 命中不足 k 时按「补足窗口」填满（语义=检索器总会给出 top-k 条上下文）：
        # 先按 created 降序（新→旧；created 空串排最后），同位次按 key 字典序稳定序
        chosen = [f["_key"] for f in ranked[:k]]
        if len(chosen) < k:
            chosen_set = set(chosen)
            pad = [f["key"] for f in self._pad_rows() if f["key"] not in chosen_set]
            chosen += pad[: k - len(chosen)]
        hits: List[Tuple[str, float, Optional[bool]]] = []
        for rank, key in enumerate(chosen, start=1):
            tid = self._turn_of_key.get(key)
            gold: Optional[bool] = None
            if tid is not None:
                gold = tid in self._gold_keys
            score = 0.0
            for f in ranked:
                if f["_key"] == key:
                    score = float(f["_combined_score"])
                    break
            hits.append((key, score, gold))
        return hits

    def _pad_rows(self) -> List[Dict[str, Any]]:
        """补足窗口候选：库内全部有效条目按 created 降序（新→旧，空 created 最后）。

        LongMemEval 的弃权判定需要「检索器在该题语料上返回了什么」的完整画像，
        命中窗口不足 k 时用日期序补齐，而不是让 top-k 缩水成命中数。
        """
        conn = self._conn_or_raise()
        where = " AND ".join([
            "invalid_at = ''",
            "(valid_until = '' OR valid_until > ?)",
            CHAIN_HEAD_SQL,
            "content <> '' AND length(content) <= %d" % MAX_CONTENT_LEN,
        ])
        rows = conn.execute(
            f"SELECT key, content, tags, created, content_tsv FROM ks_fragment "
            f"WHERE {where} ORDER BY created DESC, key LIMIT ?",
            (self._now_for_scoring().isoformat(), BM25_LIMIT)).fetchall()
        return [{"key": r[0], "content": r[1], "tags": r[2], "created": r[3],
                 "_bm25_score": 0.0, "_sim": 0.0, "_combined_score": 0.0}
                for r in rows]

    def set_scoring_now(self, ts: Optional[datetime]) -> None:
        """重钉评分时钟（run_bench 逐题调用：钉在该题 question_date）。"""
        self._scoring_now = ts

    def render_texts(self, keys: List[str]) -> Dict[str, str]:
        """{frag_key: 「日期头\\nrole: 正文」} —— 检索命中片段的上下文渲染视图。

        与灌库时逐轮存的 ``Turn.with_header()`` 同一模板（日期头逐字保留原题
        表达），键回查走灌库时登记的 ``_text_of_key``。
        """
        return {k: self._text_of_key[k] for k in keys if k in self._text_of_key}

    def session_of(self, keys: List[str]) -> Dict[str, str]:
        """{frag_key: session_id} —— D 形态（agg.SessionAggregator）的键→会话映射。

        数据载体是灌库时登记的内存对照表 ``_turn_of_key``（ingest_turns 本来就
        把 ``(session_id, session_turn_no)`` 记在对照表里，本任务零 schema 变化、
        不动 tags 流 —— tags 进 FTS 索引，追加会话词面会改变 avgdl/BM25 排序，
        破坏「缺省与基线逐字节一致」）。查不到的键不在返回映射里（agg 侧归
        pseudo-session 兜底），老数据形状 / 未灌键不报错。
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

    def gold_index(self) -> Dict[Tuple[str, int], str]:
        """金标轮对照表 ``{(session_id, session_turn_no): frag_key}``（只读视图）。"""
        return dict(self._gold_keys)

    # ------------------------------------------------------------------
    # 摘要条目（G 形态：会话摘要中间层；键 SUMM:<sid>，tags 带 sess/kind）
    # ------------------------------------------------------------------

    def ingest_summary(self, question_id: str, session_id: str,
                       text: str) -> Optional[str]:
        """一个会话摘要 → 额外记忆条目（键 ``SUMM:<sid>``）。

        * tags = ``agent:bench sess:<sid> kind:summary``：``sess:`` 标签是
          生产聚合的归组正路（基准臂走 ``session_of`` 内存映射，两者同值），
          ``kind:summary`` 供按种类单独识别；tags 进 FTS 第三路（不词干化，
          与主包口径一致）—— 摘要条目因此可被 ``sess``/``kind`` 词面召回。
        * 复用轮次条目的写库管线（三路索引/entities/embed/hash 全同路），
          零 schema 变化；``session_turn_no=0``（真轮次从 1 起 ⇒ session_of/
          turn_no_of 归组不与真轮撞号，聚合「会话内原始轮次序」把预览板排在
          会话首轮之前）。
        * created = 该会话日期 ISO（摘要与本会话轮次同钟，时间衰减不越位）；
          gold=False（摘要不是金标轮，recall 的 gold 对照天然 False）。
        * 幂等：同键重复灌入走 SQLite 主键冲突 —— 这里显式先查后插，
          重复调用返回 None 不重写。
        * 返回写入的键；``text`` 空白 ⇒ None（宁缺毋滥的入库侧兜底）。
        """
        content = str(text or "").strip()
        if not content:
            return None
        key = f"SUMM:{session_id}"
        conn = self._conn_or_raise()
        if conn.execute("SELECT 1 FROM ks_fragment WHERE key = ?",
                        (key,)).fetchone():
            return None
        created = self._summary_created.get(session_id, "")
        tags = f"agent:{AGENT_ID} sess:{session_id} kind:summary"
        entities = ",".join(sorted({w for w in LEXEME_RE.findall(content)}))[:2000]
        tokens = _fts_tokens(content, entities, tags)
        blob = None
        if self._embedder is not None:
            vec = self._embedder.get_embedding(content)
            if vec:
                blob = struct.pack(f"{len(vec)}f", *vec)
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO ks_fragment (key, content, tags, category, source, "
                "created, sentiment_score, sentiment_label, feedback_score, "
                "entities, fragment_type, valid_until, is_archived, "
                "superseded_by, superseded_at, corrected_at, invalid_at, "
                "is_latest, applicability, "
                "hash, content_tsv, rev) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, content, tags, "summary", "longmemeval",
                 created, "0", "", "0", entities, "summary", "", "0",
                 "", "", "", "", "1", "", _sha12(content), tokens, "1"),
            )
            if blob:
                conn.execute("UPDATE ks_fragment SET embed_bin = ? WHERE key = ?",
                             (sqlite3.Binary(blob), key))
            conn.execute(f"DELETE FROM {FTS_TABLE} WHERE frag_key = ?", (key,))
            if tokens:
                conn.execute(
                    f"INSERT INTO {FTS_TABLE} (frag_key, content_tok) VALUES (?,?)",
                    (key, tokens))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        self._turn_of_key[key] = (session_id, 0)
        self._text_of_key[key] = f"{SUMM_HEADER_FMT.format(date=self._summary_date_of.get(session_id, ''))}\nsummary: {content}"
        return key

    def turn_count(self) -> int:
        """已灌轮数（已灌条目计数，含空轮）—— 续跑幂等断言用。"""
        return sum(len(s) for s in self._ingested_turns.values())

    def close(self) -> None:
        """关连接；临时目录随实例清掉（``keep_db=True`` 保留排查现场）。"""
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if self._tmp_dir and not self._keep_db:
            import shutil
            shutil.rmtree(self._tmp_dir, ignore_errors=True)


def make_question_store(scoring_now: Optional[datetime] = None,
                        embedder: Optional[Any] = None) -> MemoryStore:
    """单题独立评测库工厂（run_bench 逐题调用，用完即 close）。

    LongMemEval 的检索测量是 **per-question** 的：每题只灌自己的 haystack、
    只和自己的金标轮对照，num_gold/recall@k 的分母都以该题为准。共享一个库
    跨题灌入会让上一题的轮次进本题的候选窗（污染 num_gold 与 BM25 的 df 统计），
    所以评测库生命周期 = 一道题。
    """
    return MemoryStore(db_path="", embedder=embedder, scoring_now=scoring_now)
