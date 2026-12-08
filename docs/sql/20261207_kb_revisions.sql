-- =============================================================================
-- KB 修订回滚 —— kb_doc_revisions 表（2026-12 kb_revision_rollback）
-- =============================================================================
--
-- 🔴 **执行者：主脑/运维。本文件只写不跑**（生产迁移由主脑亲验后自己上；
--    本单交付 + 隔离测试库自测，绝不连生产 180 / 88）。
--
-- ## 为什么
--
-- S5（kb_traceability）的修订审计行存 `documents.meta.revisions`，只有
-- `{ts, by, chunks}` 三样 —— **没存正文**，改坏了恢复不回来。本期把「回滚」
-- 补全：`replace_chunks` 每次重灌前的旧正文快照落进这张独立表
-- （seq 递增，每文档保留最近 10 条），回滚端点从这儿取快照走
-- `upsert_document` 正常更新链写回（写回自身也生成 revision 行 ⇒ 回滚可再回滚）。
--
-- 🔴 老库无此表 = 零改动：应用侧探表用 `to_regclass`，探不到就不写
-- （fail-open，与 S5 审计行同款纪律 —— 修订史是锦上添花，正文入库才是根本）。
--
-- ## 形状
--
--   * `doc_id bigint`    — 关联 documents.id（不加外键：删文档不清历史，回滚面板
--                          不因文档被真删而炸；孤儿行随文档消失自然失效）。
--   * `seq int`          — 每文档递增的快照序号（回滚请求按 seq 取）。
--   * `body text`        — 改前正文（重灌前 chunks 全文按序拼接，与读接口口径一致）。
--   * `content_type text`— 快照时点的类型（回滚写回按它分派切块）。
--   * `ts timestamptz`   — 快照时间（default now()）。
--   * `by text`          — 造成这次重灌的操作者（审计行的 by 同源）；revert 写回
--                          记 `revert:<操作者>`（回滚可再回滚的判据链）。
--
-- 主键 (doc_id, seq)；查询面恒按 `(doc_id, seq DESC)` 取历史（列表 + 截尾都走它）。

CREATE TABLE IF NOT EXISTS kb_doc_revisions (
  doc_id       bigint      NOT NULL,
  seq          int         NOT NULL,
  body         text,
  content_type text,
  ts           timestamptz NOT NULL DEFAULT now(),
  by           text,
  PRIMARY KEY (doc_id, seq)
);

CREATE INDEX IF NOT EXISTS kb_doc_revisions_doc_seq_idx
  ON kb_doc_revisions (doc_id, seq DESC);
