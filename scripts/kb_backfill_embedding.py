#!/usr/bin/env python3
"""KB 存量 chunks 的 `embedding` 回填 — 分批补齐语义向量列（2026-12 kb_embedding_hybrid）

## 为什么需要这个脚本

KB 语义路（chunks.embedding vector(1024) + HNSW + hybrid RRF）上线后，**新写入**
的 chunk 由 `kb/ingest.replace_chunks(embedder=...)` 在落库同一事务里顺手填向量；
但**存量行**这根列是 NULL（历史列 `vec_glm_e3` 收编改名而来，0 行有值）⇒ KNN 路
召回不到那批数据，语义路对存量库形同虚设。

⇒ 这个脚本按**与写路径同一个 embedder 取用入口**（`keepsake.kb.service.kb_embedder`
—— storage 侧已建的同一个实例，不新造、不第二份 build 逻辑）分批回填：
`UPDATE chunks SET embedding = %s::vector WHERE ... AND embedding IS NULL`。

## 用法

```bash
# 0) 先干跑（只报告，不写库）—— 任何时候都可以先跑这个
python3 scripts/kb_backfill_embedding.py --dsn "$KB_PG_DSN" --dry

# 1) 真写：--apply 才会落库
python3 scripts/kb_backfill_embedding.py --dsn "$KB_PG_DSN" --apply
```

🔴 **默认不写库**：不给 `--apply` 就只报告。
🔴 **不许连生产库跑**（除非主脑明确下令）：本脚本只交付 + 隔离测试库自测。
🔴 **可重入**：只碰 `embedding IS NULL` 的行；已回填过的行不重算不覆盖
（重跑 = 幂等 no-op）。
🔴 **embedder 不可用 / embedding 列不存在 ⇒ 人话退出**（列不存在时打印迁移
SQL 提示，**不自己 ALTER**——生产迁移由主脑执行）。
🔴 **每批 50 行、批间 sleep 0.1s**：嵌入是外部 API（config `embedder` 节），
打太快会撞限流；批间留口气（ponytail: 固定 0.1s 不做自适应退避，限流升级了
再改成指数退避）。
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from typing import Any, List, Tuple

# 让脚本能从仓库源码目录 import keepsake（部署机上源码布局同仓库）
_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
if os.path.isdir(_SRC) and _SRC not in sys.path:
    sys.path.insert(0, _SRC)

#: 每批行数（防限流：每行一次 embed 调用，批与批之间歇 0.1s）
BATCH_SIZE = 50
#: 批间停顿（秒）
BATCH_SLEEP_S = 0.1


def _backfill(dsn: str, apply: bool, batch: int, limit: int, sleep_s: float,
              schema: str = "public", embedder: Any = None) -> Tuple[int, int]:
    """分批回填 `chunks.embedding`。返回 `(待回填条数, 已回填条数)`。

    `embedder` 缺省时经 `kb.service.kb_embedder()` 取（storage 侧同一个实例）；
    测试可注入假 embedder（不真打外部 API）。
    """
    if not schema.replace("_", "").isalnum() or not schema.isidentifier():
        print(f"非法 schema：{schema!r}", file=sys.stderr)
        return 0, 0

    from keepsake.kb.ingest import KB_EMBEDDING_COLUMN, KB_EMBEDDING_MIGRATION_HINT, _vector_literal
    from keepsake.kb.service import kb_embedder

    if embedder is None:
        embedder = kb_embedder()
    if embedder is None:
        print("embedder 不可用（config `embedder` 节没配 / 模型未登记 / storage 未初始化）"
              "——没有语义路就谈不上回填；先修 embedder 配置再跑本脚本。", file=sys.stderr)
        return 0, 0

    import psycopg

    need = 0
    done = 0
    with psycopg.connect(dsn, autocommit=True, connect_timeout=30) as conn, \
            conn.cursor() as cur:
        # 列在不在：不在 ⇒ 给迁移 SQL 提示退出（脚本不擅自 ALTER）
        cur.execute(
            "SELECT COUNT(*) FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = 'chunks' AND column_name = %s",
            [schema, KB_EMBEDDING_COLUMN])
        if int(cur.fetchone()[0]) == 0:
            print("chunks 表未找到 embedding 列 —— 先跑迁移（幂等）：",
                  KB_EMBEDDING_MIGRATION_HINT, file=sys.stderr)
            return 0, 0
        cur.execute(f'SELECT COUNT(*) FROM "{schema}".chunks WHERE embedding IS NULL')
        need = int(cur.fetchone()[0])
        print(f"[backfill] 待回填 {need} 行（embedding IS NULL）")
        if limit > 0:
            need = min(need, limit)
            print(f"[backfill] --limit 生效：本轮最多 {limit} 行")
        if not apply:
            print("[backfill] --dry：未写库")
            return need, done
        # 分批：keyset 翻页（按 id 递增），每批独立提交 —— 中断后重跑不重复
        last_id = 0
        while True:
            cur.execute(
                f'SELECT id, text FROM "{schema}".chunks '
                "WHERE embedding IS NULL AND id > %s ORDER BY id LIMIT %s",
                [last_id, batch])
            rows: List[Tuple[int, str]] = [(int(r[0]), str(r[1] or "")) for r in cur.fetchall()]
            if not rows or (limit > 0 and done >= limit):
                break
            for cid, text in rows:
                vec = None
                try:
                    vec = embedder.get_embedding(text)
                except Exception as e:              # noqa: BLE001 —— 单行失败不拖垮整批
                    print(f"[backfill] 行 {cid} embed 失败（留 NULL，重跑可补）："
                          f"{type(e).__name__}: {e}", file=sys.stderr)
                if vec:
                    cur.execute(f'UPDATE "{schema}".chunks SET embedding = %s::vector '
                                "WHERE id = %s AND embedding IS NULL",
                                [_vector_literal(vec), cid])
                    done += 1
                else:
                    # embed 返回 None（不可用语义）：留 NULL，本批计数不含它
                    print(f"[backfill] 行 {cid} embed 返回 None（留 NULL）", file=sys.stderr)
                last_id = cid
            print(f"[backfill] 进度：{done}/{need}")
            if len(rows) == batch and not (limit > 0 and done >= limit):
                time.sleep(sleep_s)                  # 防限流：批间留口气
        print(f"[backfill] 完成：本轮回填 {done} 行")
    return need, done


def main() -> int:
    ap = argparse.ArgumentParser(description="回填 chunks.embedding（语义向量列，可重入）")
    ap.add_argument("--dsn", default=os.environ.get("KB_PG_DSN", ""),
                    help="KB 库连接串（默认环境变量 KB_PG_DSN）")
    ap.add_argument("--dry", action="store_true", help="只报告不写库（默认行为）")
    ap.add_argument("--apply", action="store_true", help="真的写库")
    ap.add_argument("--batch", type=int, default=BATCH_SIZE,
                    help=f"每批多少行（默认 {BATCH_SIZE}）")
    ap.add_argument("--limit", type=int, default=0, help="本轮最多回填多少行（0 = 全部）")
    ap.add_argument("--sleep", type=float, default=BATCH_SLEEP_S,
                    help=f"批间停顿秒数（默认 {BATCH_SLEEP_S}，防限流）")
    ap.add_argument("--schema", default=os.environ.get("KB_PG_SCHEMA", "public"),
                    help="chunks 所在 schema（默认 public，可用 KB_PG_SCHEMA 覆盖）")
    args = ap.parse_args()

    if not args.dsn:
        print("缺 DSN：用 --dsn 或环境变量 KB_PG_DSN", file=sys.stderr)
        return 2
    need, done = _backfill(args.dsn, args.apply, max(1, args.batch), args.limit,
                           max(0.0, args.sleep), schema=args.schema)
    print(f"完成：待回填 {need} 行，本轮回填 {done} 行"
          f"{'' if args.apply else '（dry-run，未写库）'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
