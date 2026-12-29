#!/usr/bin/env python3
"""KB-PG 灌入器（仓库版）：PG skill_docs(唯一存储) → documents/chunks。

收编自 180 本机 `kb_ingest_v3.py`，**v3 是行为的唯一权威**。下面每条判据都与
v3 逐字对齐，改任何一条都等于偏离生产：

* **切块与 hash 判据不在本地一份** —— 一律
  `from keepsake.kb.ingest import split_chunks, upsert_document, ...`，与控制台
  写端点共用同一份（`src/keepsake/kb/ingest.py` 是唯一真源）；
* 正文来源：`body` 是 jsonb，取 `body["files"]` 这个 dict，逐 `(文件名, 内容)`；
  非 str 的 value 跳过、`TEXT_EXT` 后缀之外的跳过、含 `\\x00` 的先去 NUL；
* 分域：`source_type = 'skill' if category == 'main' else 'skill_hk'`；
* **内容类型恒为 `content_type='skill'`**（skill/skill_hk 都是技能内容；分的是来源
  不是内容类型），控制台的「按类型」Tab 与过滤靠这一列；
* `key = "<source_node>/<skill_name>/<文件名>"`，
  `hash = "<sha256 列>:<文件名>"`（幂等判据，变了才重切 chunks）；
* `title = <skill>`，只有非 `SKILL.md` 的文件才拼 ` · <文件名>`；
* `meta = {node, skill, file, col, skill_sha}` —— **死文档清理就是拿
  `meta->>'node'`/`meta->>'skill'` 跟 live 集合比**，meta 漂移 = 清理失效；
* 死文档清理：只删 `source_type IN ('skill','skill_hk')` 且
  `(source_type, meta->>'node', meta->>'skill')` 不在 live 集里的；
  手动文档（`source_type='manual'`）是控制台的地盘，本脚本永不动它；
* stats 以 JSON 打到 stdout（`added/updated/unchanged/files/skills/
  dead_docs_removed/dead_docs_would_remove/db`）。

口令一律走 **环境变量或口令文件路径**（默认对齐 180 现部署），源码零明文：

* 目标库：env `KB_PG_DSN`；没给就读 `KB_PG_PASS_FILE`（默认 `/root/.kb_pgapp.pass`），
  配上 `KB_PG_HOST/PORT/DBNAME/USER`（默认 127.0.0.1:5432/keepsake/kbapp）；
* 源库（`keepsake.skill_docs`，182 行）：env `KB_SRC_DSN`；没给读
  `KB_SRC_PASS_FILE`（默认 `/root/.kbpublisher.pass`），配上
  `KB_SRC_HOST/PORT/DBNAME/USER`（默认 127.0.0.1:5432/**keepsake**/kbpublisher）——
  源和目标是**两个独立 env 前缀**，设目标库的口令不会把源库连歪。

用法：`python3 scripts/kb_ingest.py --dry`（预演，末尾回滚）/ 不带 `--dry` 实跑。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

# 仓库没装进 site-packages 时（180 直接跑脚本）把 src 挂上
_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from keepsake.kb.ingest import (  # noqa: E402 —— 路径补齐后才能 import
    CONTENT_TYPE_SKILL,
    INGEST_SOURCE_TYPES,
    DEFAULT_NAMES,
    split_chunks,
    upsert_document,
)

#: 重导出说明：本模块**不**自己切块（`upsert_document` 内部调的就是
#: `split_chunks`）。这里 import 一份是为了让「API 与 CLI 拿到的是同一个函数
#: 对象」能被直接断言（测试 test_kb_crud 里就是这么钉的）。
__all__ = ["split_chunks", "upsert_document", "iter_files", "stype_for_category",
           "source_key", "doc_hash", "doc_title", "build_meta",
           "find_dead_docs", "delete_dead_docs", "ingest", "main"]

#: 源表里一个技能的可切分文件名后缀（v3 的 TEXT_EXT 口径）
TEXT_EXT = (".md", ".txt", ".json", ".yaml", ".yml", ".csv", ".sql", ".py", ".sh")

#: v3 里 `category` 为这个值时走 `skill` 域，其余一律 `skill_hk`（含空/None）
MAIN_CATEGORY = "main"

#: 主文档文件名：它不拼进 title（v3 口径）
MAIN_DOC = "SKILL.md"

# 目标库（KB_PG_*）的默认连接参数 —— v3 既有口径**单点常量化**：
# `_connect`（落库）与 `_dst_conn_params`（探 text_seg 列）共用同一份，
# 默认值漂了就会出现「探的是 A 库、写的是 B 库」。
KB_PG_DEFAULT_HOST = "127.0.0.1"
KB_PG_DEFAULT_PORT = "5432"
KB_PG_DEFAULT_DBNAME = "keepsake"
KB_PG_DEFAULT_USER = "kbapp"
KB_PG_DEFAULT_PASS_FILE = "/root/.kb_pgapp.pass"


# --------------------------------------------------------------------------
# 连库
# --------------------------------------------------------------------------

def _connect(dsn_env: str, pass_env: str, default_pass_file: str, *,
             host: str, port: str, dbname: str, user: str, prefix: str):
    """开一条连接：env DSN 优先；否则口令文件 + 默认连接参数。

    口令**只**从文件/环境读，源码里不出现任何明文；文件读不到直接报错退出
    （静默退化成无口令连接只会得到一个看不懂的认证错误）。

    `prefix` 是这条连接的**分侧 env 前缀**（源库 `KB_SRC_*`、目标库 `KB_PG_*`）——
    共用一个前缀的话，给目标库设的 `DBNAME` 会把源库一起连歪。
    """
    dsn = (os.environ.get(dsn_env) or "").strip()
    if not dsn:
        pw_path = Path((os.environ.get(pass_env) or "").strip() or default_pass_file)
        if not pw_path.exists():
            raise SystemExit(f"{dsn_env} 未设，且口令文件不存在：{pw_path}")
        password = pw_path.read_text(encoding="utf-8").strip()
        dsn = (f"host={os.environ.get(prefix + '_HOST', host)} "
               f"port={os.environ.get(prefix + '_PORT', port)} "
               f"dbname={os.environ.get(prefix + '_DBNAME', dbname)} "
               f"user={os.environ.get(prefix + '_USER', user)} password={password}")
    driver = _driver()
    return driver.connect(dsn, connect_timeout=30)


def _driver():
    """psycopg2 优先，退 psycopg3 —— 与 `api/routers/kb.py::_pg()` 同一取舍。"""
    try:
        import psycopg2  # noqa: PLC0415

        return psycopg2
    except ImportError:
        pass
    try:
        import psycopg  # noqa: PLC0415

        return psycopg
    except ImportError as e:                     # pragma: no cover —— 环境问题
        raise SystemExit("未安装 PostgreSQL 驱动（psycopg2 或 psycopg）") from e


# --------------------------------------------------------------------------
# 源数据 → (文件名, 正文)：v3 的 body jsonb 口径
# --------------------------------------------------------------------------

def iter_files(body: Any) -> Iterator[Tuple[str, str]]:
    """把一条 `skill_docs.body`（jsonb dict）里的 `files` 逐个吐出 `(文件名, 正文)`。

    v3 逐条口径（**都别顺手改**）：
    1. `body` 是 dict、正文在 `body["files"]` 里（不是一段大字符串）；
    2. `files` 的 value **不是 str 就跳过**（jsonb 里塞了 dict/list 的条目不炸）；
    3. 文件名后缀不在 `TEXT_EXT` 里就跳过（图片/二进制不进知识库）；
    4. 正文含 NUL（`chr(0)`）先 `replace(chr(0), "")` —— PG 的 text 存不下 NUL，
       不清掉整条 INSERT 会报 `unsupported Unicode escape sequence`。
    """
    files = body.get("files") if isinstance(body, dict) else None
    if not isinstance(files, dict):
        return
    for fname, fcontent in files.items():
        if not isinstance(fcontent, str):
            continue
        name = str(fname)
        if not name.endswith(TEXT_EXT):
            continue
        if chr(0) in fcontent:
            fcontent = fcontent.replace(chr(0), "")
        yield name, fcontent


# --------------------------------------------------------------------------
# 逐字判据（纯函数，单测直接钉这几条）
# --------------------------------------------------------------------------

def stype_for_category(category: Any) -> str:
    """`category == 'main'` ⇒ `'skill'`，其余（含空/None）⇒ `'skill_hk'`（v3 同款）。"""
    return "skill" if category == MAIN_CATEGORY else "skill_hk"


def source_key(node: Any, skill: Any, fname: str) -> str:
    """v3 的 `source_key`：`"<source_node>/<skill_name>/<文件名>"`。"""
    return f"{node}/{skill}/{fname}"


def doc_hash(sha: Any, fname: str) -> str:
    """v3 的嵌合式 hash：`"<sha256 列>:<文件名>"`（sha 为 NULL 时前段空串）。"""
    return f"{sha or ''}:{fname}"


def doc_title(skill: Any, fname: str) -> str:
    """v3 的标题规则：主文档 `SKILL.md` 用裸技能名，其余拼 `"<skill> · <文件名>"`。"""
    return f"{skill}" if fname == MAIN_DOC else f"{skill} · {fname}"


def build_meta(node: Any, skill: Any, fname: str, category: Any, sha: Any) -> Dict[str, Any]:
    """v3 的 `meta` 五键：`node/skill/file/col/skill_sha`（**键名不许改**）。

    死文档清理就是拿 `meta->>'node'`/`meta->>'skill'` 跟 live 集合比 —— 少一个键
    或改个键名，历史行就再也认不出来，一轮 changed 就可能把它们全判成 dead 删掉。
    """
    return {"node": node, "skill": skill, "file": fname,
            "col": category, "skill_sha": sha or ""}


# --------------------------------------------------------------------------
# 死文档清理（v3 的元组口径，灌入器专属逻辑 —— 只在本文件里有）
# --------------------------------------------------------------------------

def _cell(row: Any, idx: int, key: str) -> Any:
    """按列名取值；默认游标（回元组）时退回列序号。"""
    return row[key] if isinstance(row, dict) else row[idx]


def find_dead_docs(cur: Any, schema: str, live: Set[Tuple[Any, Any, Any]],
                   *, names: Optional[Dict[str, str]] = None,
                   source_types: Sequence[str] = INGEST_SOURCE_TYPES) -> List[Any]:
    """列出要清理的死文档 id：**只**扫 `source_type IN ('skill','skill_hk')`。

    判据是 v3 的 `(source_type, meta->>'node', meta->>'skill')` 三元组，不在 live
    集里就死 —— 所以 `meta` 的键名（`node`/`skill`）是这条判据的地基。
    `meta` 里取不到值时得到 `(stype, None, None)`，同样不在 live 里 ⇒ 判死，
    与 v3 同款（不额外兜底免得把该清的留在库里）。

    手动域（`source_type='manual'`）连查都查不到：它不在 `source_types` 白名单里。
    """
    n = {**DEFAULT_NAMES, **(names or {})}
    cur.execute(f"SELECT {n['doc_id']}, {n['src_type']}, "
                f"({n['meta']}->>'node') AS node, ({n['meta']}->>'skill') AS skill "
                f"FROM {schema}.{n['documents']} "
                f"WHERE {n['src_type']} = ANY(%s) ORDER BY {n['doc_id']}",
                [list(source_types)])
    dead: List[Any] = []
    for row in cur.fetchall():
        stype = _cell(row, 1, n["src_type"])
        if (stype, _cell(row, 2, "node"), _cell(row, 3, "skill")) not in live:
            dead.append(_cell(row, 0, n["doc_id"]))
    return dead


def delete_dead_docs(cur: Any, schema: str, doc_ids: Sequence[Any],
                     *, names: Optional[Dict[str, str]] = None) -> int:
    """按 id 批量删死文档的 chunks + 文档行，返回删掉的文档数。

    先 chunks 后 documents（生产表不一定建了级联外键）。`--dry` 走不到这里 ——
    预演只报 `dead_docs_would_remove`，不删。
    """
    n = {**DEFAULT_NAMES, **(names or {})}
    if not doc_ids:
        return 0
    ids = [int(i) for i in doc_ids]
    cur.execute(f"DELETE FROM {schema}.{n['chunks']} WHERE {n['chunk_doc']} = ANY(%s::bigint[])",
                [ids])
    cur.execute(f"DELETE FROM {schema}.{n['documents']} WHERE {n['doc_id']} = ANY(%s::bigint[]) "
                f"RETURNING {n['doc_id']}", [ids])
    deleted = 0
    while cur.fetchone() is not None:
        deleted += 1
    return deleted


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------

def _seg_names(dsn_params: Dict[str, str], names: Dict[str, str],
               *, schema: str = "") -> Dict[str, str]:
    """探测 chunks 的两根可选列（text_seg / embedding）：**一次连接探两根**，
    列在 ⇒ DEFAULT_NAMES 原样传（含 `chunk_seg`/`chunk_emb` 键），replace_chunks
    才会写；不在 ⇒ 摘掉对应键（老库口径与改前逐字一致——绝不给老库发带
    text_seg / embedding 的 INSERT）。探测只读 information_schema，不动数据。

    `schema` 是**探列用的 schema 名**，与连接参数分家传（🔴 `dsn_params` 会被
    非 DSN 分支 `connect(**)` 展开 —— 里面混进非 libpq 选项的键就是
    `invalid connection option "schema"` 实雷）；空串时 DSN 分支缺省 public、
    分离参数分支退回连接 `options` 的 search_path（`_conn_schema`）。"""
    seg = names.get("chunk_seg")
    emb = names.get("chunk_emb")
    if not seg and not emb:
        return names
    driver = _driver()
    if "dsn" in dsn_params:
        with driver.connect(dsn_params["dsn"], connect_timeout=30) as conn, \
                conn.cursor() as cur:
            have_seg = bool(seg) and _col_exists(cur, schema or "public", seg)
            have_emb = bool(emb) and _col_exists(cur, schema or "public", emb)
    else:
        with driver.connect(**dsn_params) as conn, conn.cursor() as cur:
            _schema = schema or _conn_schema(dsn_params)
            have_seg = bool(seg) and _col_exists(cur, _schema, seg)
            have_emb = bool(emb) and _col_exists(cur, _schema, emb)
    if not have_seg:
        names = {k: v for k, v in names.items() if k != "chunk_seg"}
    if not have_emb:
        names = {k: v for k, v in names.items() if k != "chunk_emb"}
    return names


def _col_exists(cur: Any, schema: str, col: str) -> bool:
    """information_schema 探一根列（探列的单点，text_seg / embedding 共用）。"""
    cur.execute("SELECT COUNT(*) FROM information_schema.columns "
                "WHERE table_schema = %s AND table_name = %s AND column_name = %s",
                [schema, "chunks", col])
    return int(cur.fetchone()[0]) > 0


def _conn_schema(params: Dict[str, str]) -> str:
    """连接参数里的 schema（`options=-c search_path=...` 或缺省 public）。"""
    import re

    opts = str(params.get("options") or "")
    m = re.search(r"search_path=([A-Za-z_][A-Za-z0-9_]*)", opts)
    return m.group(1) if m else "public"


def _dst_conn_params() -> Dict[str, str]:
    """还原目标库（KB_PG_*）的连接参数 —— `_seg_names` 探列复用同一套口径。

    🔴 默认值**抄 `_connect` 的同款**（KB_PG_DSN/口令文件/host 三者优先级一致）：
    探列连接与落库连接指向同一个库，否则探的是 A 库、写的是 B 库。
    （口令文件路径是 `_connect` 既有默认，本函数不复述 —— 见那边的 default 形参。）
    """
    pw_path = Path((os.environ.get("KB_PG_PASS_FILE") or "").strip()
                   or KB_PG_DEFAULT_PASS_FILE)
    params: Dict[str, str] = {
        "host": os.environ.get("KB_PG_HOST", KB_PG_DEFAULT_HOST),
        "port": os.environ.get("KB_PG_PORT", KB_PG_DEFAULT_PORT),
        "dbname": os.environ.get("KB_PG_DBNAME", KB_PG_DEFAULT_DBNAME),
        "user": os.environ.get("KB_PG_USER", KB_PG_DEFAULT_USER),
    }
    if os.environ.get("KB_PG_DSN", "").strip():
        params = {"dsn": os.environ["KB_PG_DSN"].strip()}
    elif pw_path.exists():
        params["password"] = pw_path.read_text(encoding="utf-8").strip()
    return params


def ingest(args: argparse.Namespace) -> Dict[str, Any]:
    schema = args.schema
    names = DEFAULT_NAMES
    stats: Dict[str, Any] = {
        "added": 0, "updated": 0, "unchanged": 0,
        "files": 0, "skills": 0,
        "dead_docs_removed": 0, "dead_docs_would_remove": 0, "db": [],
    }
    #: live = {(source_type, source_node, skill_name)}，清理判据的 live 集（v3 口径）
    live: Set[Tuple[Any, Any, Any]] = set()

    # ── 12-11 三连夜失败修复（A 案）────────────────────────────────────────
    # 根因：180 PG `idle_in_transaction_session_timeout = 5min`；深夜
    # embedder 维度探测/siliconflow 单行调用都能慢到 ~300s，原先连接先开、
    # 探测与逐行 embedding 都在事务存活期里跑 → 服务端掐线 → `with src`
    # 收口 COMMIT 处报 SSL connection has been closed unexpectedly（12-08
    # 起每晚 05:35:2x PG 日志 FATAL 与 cron 失败时刻逐一吻合，psycopg2
    # 发一条 SELECT 即 idle in transaction 已实测实锤）。
    # 修法两件套：① 探列 + embedder 构造全部**前置到开库连接之前**；
    # ② 两条长事务连接开好后立即本会话豁免空闲超时（逐行 embedding 期间
    # src 事务天然空转，这是唯一它扛得住的写法；SET 失败 fail-open 不阻断）。
    # 目标库连接参数从 env 还原一份供探测；🔴 探列 schema 走独立入参，
    # **不许**塞进连接参数字典（非 DSN 分支 connect(**params) 会把它当
    # libpq 连接选项展开 ⇒ 探列即崩）。
    _dst_params = _dst_conn_params()
    names = _seg_names(_dst_params, names,
                       schema=os.environ.get("KB_PG_SCHEMA", ""))
    # 🆕 语义向量（2026-12 kb_ingest_embedder_wire）：names 探到 chunk_emb 列
    # ⇒ 从 service.kb_embedder() **取**既有 embedder（🔴 唯一构造源在那边，
    # 这里只取不造）同事务写 embedding；否则 embedder=None（与改前一字不差）。
    # 🔴 fail-open：构造抛（config 无节/依赖缺）⇒ WARN 一行 + None 继续——
    # 「算不了向量」绝不阻断「正文入库」，退化为纯词法（= 改前行为）。
    embedder = None
    if names.get("chunk_emb"):
        try:
            from keepsake.kb.service import kb_embedder  # noqa: PLC0415 — 延迟导入
            embedder = kb_embedder()
        except Exception as e:                    # noqa: BLE001 — 算不了向量不阻断入库
            logging.getLogger(__name__).warning(
                "kb_ingest: embedder 构造失败，本次灌入不写 embedding（词法入库照常）：%s", e)
            embedder = None
        if embedder is None:
            # 12-29 应急接线：12-19 切桥后 get_storage()=StorageBridge（为记忆域服务，
            # 不持 _embedder），kb_embedder() 恒 None ⇒ 灌入侧静默裸写（与 eval 查询侧
            # 同根，但班车走的是同一个取口）。桥壳没有的东西不许假装有——直接从
            # config embedder 节按唯一构造源 factory 建一枚（与 storage 构造同源，不新造
            # 读取口径）。KB 灌入腿的终态是 .NET 班车单（迁移中），此段随退役。
            try:
                import json as _json
                from keepsake.core.embedder import (  # noqa: PLC0415
                    create_embedder as _ce, resolve_embedder_api_key as _rk)
                _cfgp = os.environ.get("KEEPSAKE_CONFIG", "/root/.config/keepsake/config.json")
                _sec = (_json.load(open(_cfgp)).get("embedder") or {})
                if _sec.get("base_url"):
                    embedder = _ce(provider=_sec.get("provider", "openai"),
                                   api_key=_rk(_sec), base_url=_sec["base_url"],
                                   model=_sec.get("model", "bge-m3"))
                    logging.getLogger(__name__).info(
                        "kb_ingest: bridge 壳无 embedder，已按 config embedder 节自建（%s）",
                        _sec.get("model"))
            except Exception as e:                # noqa: BLE001 — 同 fail-open
                logging.getLogger(__name__).warning("kb_ingest: 自建 embedder 亦失败：%s", e)
                embedder = None

    src = _connect("KB_SRC_DSN", "KB_SRC_PASS_FILE", "/root/.kbpublisher.pass",
                   host="127.0.0.1", port="5432", dbname="keepsake", user="kbpublisher",
                   prefix="KB_SRC")
    dst = _connect("KB_PG_DSN", "KB_PG_PASS_FILE", KB_PG_DEFAULT_PASS_FILE,
                   host=KB_PG_DEFAULT_HOST, port=KB_PG_DEFAULT_PORT,
                   dbname=KB_PG_DEFAULT_DBNAME, user=KB_PG_DEFAULT_USER,
                   prefix="KB_PG")
    for _conn in (src, dst):
        try:
            with _conn.cursor() as _cur:
                _cur.execute("SET idle_in_transaction_session_timeout = 0")
        except Exception as e:                    # noqa: BLE001 — 豁免不掉照常跑（探测已前置，主险已除）
            logging.getLogger(__name__).warning(
                "kb_ingest: 空闲事务超时豁免未生效（继续，慢点顶多再赌一晚）：%s", e)
            _conn.rollback()
    with src, src.cursor() as scur, dst, dst.cursor() as dcur:
        # ORDER BY：幂等对照要行序同构，逐字段对 JSON 才干净
        scur.execute("SELECT source_node, skill_name, category, sha256, body "
                     "FROM skill_docs ORDER BY source_node, skill_name")
        for node, skill, category, sha, body in scur.fetchall():
            stats["skills"] += 1
            stype = stype_for_category(category)
            for fname, text in iter_files(body):
                stats["files"] += 1
                live.add((stype, node, skill))
                status, _doc_id, _n = upsert_document(
                    dcur, schema, names=names, source_type=stype,
                    source_key=source_key(node, skill, fname),
                    title=doc_title(skill, fname),
                    meta=build_meta(node, skill, fname, category, sha),
                    content_hash=doc_hash(sha, fname), text=text,
                    # 🔴 灌入器产出的**一律是技能类**（skill 与 skill_hk 同属技能内容，
                    # source_type 分的是来源不是内容类型）；不显式写就落进列的
                    # DEFAULT='note'，界面 Tab 会把手记里混满技能文档。
                    content_type=CONTENT_TYPE_SKILL,
                    # 🆕 语义向量：探到 embedding 列且 embedder 可取 ⇒ 同事务写入；
                    # 单块失败由 replace_chunks fail-open（该行 NULL + warn，入库照常）。
                    embedder=embedder)
                stats[status] += 1

        dead = find_dead_docs(dcur, schema, live, names=names)
        if args.dry:
            stats["dead_docs_would_remove"] = len(dead)
        else:
            stats["dead_docs_removed"] = delete_dead_docs(dcur, schema, dead, names=names)

        # db 汇总：每个 source_type 的文档数与切片数（v3 的 `db` 字段）
        dcur.execute(
            f"SELECT d.{names['src_type']}, COUNT(DISTINCT d.{names['doc_id']}), "
            f"COUNT(c.{names['chunk_doc']}) "
            f"FROM {schema}.{names['documents']} d "
            f"LEFT JOIN {schema}.{names['chunks']} c "
            f"ON c.{names['chunk_doc']} = d.{names['doc_id']} "
            f"GROUP BY d.{names['src_type']} ORDER BY d.{names['src_type']}")
        stats["db"] = [list(r) for r in dcur.fetchall()]

        if args.dry:
            dst.rollback()
        else:
            dst.commit()
    return stats


def main(argv: Any = None) -> int:
    ap = argparse.ArgumentParser(description="KB-PG 灌入器（skill_docs → documents/chunks）")
    ap.add_argument("--dry", action="store_true",
                    help="预演：统计口径照算，零写入（结束时回滚）")
    ap.add_argument("--schema", default=(os.environ.get("KB_PG_SCHEMA") or "public"),
                    help="目标 schema（默认 public，可用 KB_PG_SCHEMA 覆盖）")
    args = ap.parse_args(argv)
    stats = ingest(args)
    print(json.dumps(stats, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
