-- =============================================================================
-- KB 检索语义路 —— chunks.embedding vector(1024) + HNSW(cosine)（2026-12 kb_embedding_hybrid）
-- =============================================================================
--
-- 🔴 **执行者：主脑/运维。本文件只写不跑**（生产迁移由主脑执行；本单交付 +
--    隔离测试库自测，绝不连生产 180 / 88）。
--
-- ## 为什么
--
-- KB 词法路（text_seg/tsv_seg，20261204）已上线，本单接**语义路**：embedder
-- 生产现成（config.json `embedder` 段 = BAAI/bge-m3 @1024 维），历史手工挖的
-- `vec_glm_e3 vector(1024)` 列**已存在但 0 行有值、全仓零代码引用** —— 维度
-- 恰好与 bge-m3 对齐，直接收编改名为 `embedding`（与记忆侧 `ks_fragment.embedding`
-- 同名列同语义：`<=>` 余弦距离 KNN），不再留一根没人认领的孤儿列。
--
-- ## 幂等形状（DO 块三分支）
--
--   * `vec_glm_e3` 在        ⇒ RENAME 成 `embedding`（历史列收编，数据一个字节不丢）；
--   * `embedding` 已在       ⇒ no-op（重复跑 / 已迁移过的库）；
--   * 两列都不在（全新老库） ⇒ ADD COLUMN `embedding vector(1024)`。
--
-- 🔴 列名是代码单源 `keepsake.kb.ingest.KB_EMBEDDING_COLUMN`（= "embedding"）的
--    落库形态；写入经 `kb/ingest.replace_chunks(embedder=...)`（与 INSERT 同事务），
--    存量 NULL 行由 `scripts/kb_backfill_embedding.py` 回填。查询侧
--    `kb/service.search_documents(mode="hybrid")` 用 `embedding <=> 查询向量::vector`
--    KNN 路与分词路 RRF 融合（k=60）。
--
-- 🔴 HNSW 索引用 vector_cosine_ops（与记忆侧同款度量：`<=>` 返回余弦距离，
--    越小越近）。空表/全 NULL 列上建索引是合法 no-op。

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM information_schema.columns
             WHERE table_schema = current_schema()
               AND table_name = 'chunks' AND column_name = 'vec_glm_e3') THEN
    ALTER TABLE chunks RENAME COLUMN vec_glm_e3 TO embedding;
  ELSIF NOT EXISTS (SELECT 1 FROM information_schema.columns
             WHERE table_schema = current_schema()
               AND table_name = 'chunks' AND column_name = 'embedding') THEN
    ALTER TABLE chunks ADD COLUMN embedding vector(1024);
  END IF;
END $$;

CREATE INDEX IF NOT EXISTS chunks_embedding_hnsw
  ON chunks USING hnsw (embedding vector_cosine_ops);
