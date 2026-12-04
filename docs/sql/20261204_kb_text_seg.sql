-- =============================================================================
-- KB 检索分词对齐 —— chunks.text_seg + tsv_seg 生成列（2026-12 kb_seg_recall_fix）
-- =============================================================================
--
-- 🔴 **执行者：主脑/运维。本文件只写不跑**（生产迁移由主脑执行；本单交付 +
--    隔离测试库自测，绝不连生产 180 / 88）。
--
-- ## 为什么（根因一句话）
--
-- `chunks.tsv = to_tsvector('simple', text)` 对**无空格的中文**整串成一个
-- token，查询侧 `plainto_tsquery('simple', 整串)` 同样整串一个 token ⇒
-- 搜「记忆」只命中「记忆」独立成词的碎片，生产实测（180 库 34894 chunks）
-- 大面积漏检。对齐方案 = 把 core.shared 的分词口径**单源**应用到 KB：
-- 入库/回填时把 `" ".join(tsv_lexemes(text))` 写进 `text_seg`，
-- `tsv_seg` 由生成列从它算，查询侧用 `query_lexemes` 拼 `to_tsquery`。
--
-- 🔴 **旧 `tsv` 列原样不动**：它是回滚 fallback（应用侧发现 `tsv_seg` 探不到
--    就退回 `tsv`/ILIKE 路径），不回灌、不删除、不改定义。
--
-- 幂等：三条全带 IF NOT EXISTS / IF NOT EXISTS，重复跑是 no-op。
-- 生成列在 PG ≥ 12 可用（生产 PG 16 ✅；本单隔离自测 PG 18 ✅）。

ALTER TABLE chunks ADD COLUMN IF NOT EXISTS text_seg text;

ALTER TABLE chunks ADD COLUMN IF NOT EXISTS tsv_seg tsvector
  GENERATED ALWAYS AS (to_tsvector('simple', coalesce(text_seg, ''))) STORED;

CREATE INDEX IF NOT EXISTS chunks_tsv_seg_idx ON chunks USING gin(tsv_seg);
