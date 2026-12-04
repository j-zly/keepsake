#!/usr/bin/env python3
"""KB 存量 chunks 的 `text_seg` 回填 — 分批补齐分词对齐列（2026-12 kb_seg_recall_fix）

## 为什么需要这个脚本

KB 检索分词对齐上线后，**新写入**的 chunk 由 `kb/ingest.replace_chunks` 在落库
同一事务里顺手填 `text_seg`（词元串，`core.shared.tsv_lexemes` 单源）；但**存量行**
这根列是 NULL ⇒ 生成列 `tsv_seg` 恒空 ⇒ 那批数据在新检索路里一条都召不回。
（老 `tsv` 列还在，fallback 路不受影响 —— 回填是为了让分词路真正覆盖全库。）

⇒ 这个脚本按**与写路径同一个函数**（`keepsake.kb.ingest.chunk_text_seg`）分批
回填：`UPDATE chunks SET text_seg = %s WHERE ... AND text_seg IS NULL`。
只回填 `text_seg` 一列，`tsv_seg` 由生成列自动算（PG 侧单点，Python 不算 tsv）。

## 用法

```bash
# 0) 先干跑（只报告，不写库）—— 任何时候都可以先跑这个
python3 scripts/kb_backfill_text_seg.py --dsn "$KB_PG_DSN" --dry

# 1) 真写：--apply 才会落库
python3 scripts/kb_backfill_text_seg.py --dsn "$KB_PG_DSN" --apply
```

🔴 **默认不写库**：不给 `--apply` 就只报告。
🔴 **不许连生产库跑迁移**（除非主脑明确下令）：本脚本只交付 + 隔离测试库自测。
🔴 **可重入**：只碰 `text_seg IS NULL` 的行；已回填过的行不重算不覆盖
（重跑 = 幂等 no-op）。列不存在 ⇒ 打印迁移 SQL 提示后退出（不自己 ALTER 生产表）。
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import List, Tuple

# 让脚本能从仓库源码目录 import keepsake（部署机上源码布局同仓库）
_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
if os.path.isdir(_SRC) and _SRC not in sys.path:
    sys.path.insert(0, _SRC)


def _backfill(dsn: str, apply: bool, batch: int, limit: int,
              schema: str = "public") -> Tuple[int, int]:
    """分批回填 `chunks.text_seg`。返回 `(待回填条数, 已回填条数)`。"""
    import psycopg

    from keepsake.kb.ingest import TEXT_SEG_MIGRATION_HINT, chunk_text_seg

    need = 0
    done = 0
    # schema 是标识符（默认 public）：过白名单再拼（表名/列名无法参数化）
    if not schema.replace("_", "").isalnum() or not schema.isidentifier():
        print(f"非法 schema：{schema!r}", file=sys.stderr)
        return 0, 0
    with psycopg.connect(dsn, autocommit=True, connect_timeout=30) as conn, \
            conn.cursor() as cur:
        # 列在不在：不在 ⇒ 给迁移 SQL 提示退出（脚本不擅自 ALTER）
        cur.execute(
            "SELECT COUNT(*) FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = 'chunks' AND column_name = 'text_seg'",
            [schema])
        if int(cur.fetchone()[0]) == 0:
            print("chunks 表未找到 text_seg 列 —— 先跑迁移（幂等）：",
                  TEXT_SEG_MIGRATION_HINT, file=sys.stderr)
            return 0, 0
        cur.execute(f'SELECT COUNT(*) FROM "{schema}".chunks WHERE text_seg IS NULL')
        need = int(cur.fetchone()[0])
        print(f"[backfill] 待回填 {need} 行（text_seg IS NULL）")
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
                "WHERE text_seg IS NULL AND id > %s ORDER BY id LIMIT %s",
                [last_id, batch])
            rows: List[Tuple[int, str]] = [(int(r[0]), str(r[1] or "")) for r in cur.fetchall()]
            if not rows or (limit > 0 and done >= limit):
                break
            for cid, text in rows:
                cur.execute(f'UPDATE "{schema}".chunks SET text_seg = %s WHERE id = %s',
                            [chunk_text_seg(text), cid])
                last_id = cid
                done += 1
            print(f"[backfill] 进度：{done}/{need}")
        print(f"[backfill] 完成：本轮回填 {done} 行")
    return need, done


def main() -> int:
    ap = argparse.ArgumentParser(description="回填 chunks.text_seg（分词对齐列，可重入）")
    ap.add_argument("--dsn", default=os.environ.get("KB_PG_DSN", ""),
                    help="KB 库连接串（默认环境变量 KB_PG_DSN）")
    ap.add_argument("--dry", action="store_true", help="只报告不写库（默认行为）")
    ap.add_argument("--apply", action="store_true", help="真的写库")
    ap.add_argument("--batch", type=int, default=500, help="每批多少行（默认 500）")
    ap.add_argument("--limit", type=int, default=0, help="本轮最多回填多少行（0 = 全部）")
    ap.add_argument("--schema", default=os.environ.get("KB_PG_SCHEMA", "public"),
                    help="chunks 所在 schema（默认 public，可用 KB_PG_SCHEMA 覆盖）")
    args = ap.parse_args()

    if not args.dsn:
        print("缺 DSN：用 --dsn 或环境变量 KB_PG_DSN", file=sys.stderr)
        return 2
    need, done = _backfill(args.dsn, args.apply, max(1, args.batch), args.limit,
                           schema=args.schema)
    print(f"完成：待回填 {need} 行，本轮回填 {done} 行"
          f"{'' if args.apply else '（dry-run，未写库）'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
