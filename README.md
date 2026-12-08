# Keepsake — Memory Plugin for Hermes Agent

> Last calibrated: 2026-10-24 (aligned with HEAD 582a35d — LLM screening of search results, the console AI settings page, per-agent injection budgets, the agent-facing knowledge base, the todo board, push wake & notify outlets, a shared PG connection pool and a unified HTTP stack are all live).

The Keepsake system automatically retrieves relevant memories and injects them into the conversation context for each dialogue.

```text
User: "How did we set up that React project structure last time?"
                      ↓
         Keepsake System     ← PostgreSQL (pgvector) / SQLite
                      ↓
    ┌─────────────────────────────────────┐
    │  [1] User prefers TypeScript + Vite    │
    │  [2] Previous projects used pinia state management │
    │  [3] Backend suggested using .NET 10 implementation       │
    └─────────────────────────────────────┘
                      ↓
         Model directly uses memories to answer
```

## Features

- **Full Entry Storage** — stores complete text as-is, no semantic splitting
- **BM25 Full-Text Search** — works out of the box with no external API
- **Optional Vector Search** — KNN via pgvector (OpenAI / DashScope / local Ollama embedder; model must be registered in `_MODEL_DIMENSIONS`, see Embedding Models)
- **Time Decay** — newer entries rank higher (60-day half-life configurable)
- **Sentiment Weighting** — emotional entries get priority
- **User Feedback** — mark entries useful/useless to improve ranking
- **Hot Topic Boost** — frequently discussed topics rank higher
- **Entity Extraction** — auto-tags entries with entities (people, places, crypto tickers, domain terms) at store time; searched alongside content text for higher recall
- **Entity Co-occurrence** — auto-track which entities appear together, expand search to co-occurring entities for associative recall ("Python" → also finds entries mentioning "Django")
- **Domain Dictionary** — jieba user dictionary auto-generated from corpus + synonym table, loaded on `/new` for better Chinese tokenization
- **Workflow Lock** — insert a fragment keyed `keepsake:workflow_lock` into the configured backend to globally disable memory retrieval; delete it to release (see Workflow Lock section)
- **Skip Patterns** — define skip lists (via file) to avoid searching on trivial queries like "ok", "got it"
- **Memory Intake** — explicit `memory(action='add')` entries plus per-turn text screened by the v1 ingest gate (R1–R8); junk/system-injected content is rejected before storage, and the v2 pipeline distills turns into facts
- **Search-Time Expiry** — `invalid_at` field in index: set a timestamp and the entry is filtered out at search time (no data loss, can be reverted)
- **Auto Maintenance** — selective forgetting (multi-dimension low-value detection) run every 2h to keep storage tidy. Consolidation is no longer wired into the provider (2026-09) but stays available as an ops-invoked engine — see [Storage Backends](#storage-backends-postgresql--sqlite) and [Consolidation Retirement](#consolidation-retirement-2026-09-09).
- **Two Storage Backends** — `storage.backend` picks `postgres` or `sqlite`; **there is no default** (2.0.0 removed the Redis backend and its silent fallback): missing / invalid values fail loudly. Both backends are equivalent for write / BM25 search / consolidation / forgetting; only PostgreSQL additionally does KNN vector search; SQLite's `search_knn` is an explicit `NotImplementedError` stub (never a silent empty result). See [Storage Backends](#storage-backends-postgresql--sqlite).
- **RRF Fusion Ranking (v1.3)** — Reciprocal Rank Fusion combines BM25 full-text and semantic KNN results into a single ranked list for better recall
- **Local Semantic Search** — optional self-hosted Ollama embedder (e.g. `bge-m3`, 1024-dim) runs fully on-premise via the OpenAI-compatible `/v1/embeddings` endpoint — no external embedding API needed
- **Time-Aware Recall (v1.5)** — entity timelines (`keepsake:entity_timeline`) + versioned facts let searches leverage *when* things happened, not just what was said
- **Auto Memory Distillation** — `cron/memory_distill.py` (deployed at `/root/scripts/`) uses the keepsake LLM channel (config `llm` section, hot-reload) to distill recent conversations into one-line memories with watermark incremental updates; reserved governance tags self-invented by the LLM are stripped by a blacklist (toggleable)
- **Retrieval Quality Spot Checks** — `scripts/eval_spotcheck.py` runs 30 real-query regression tests to track search quality (v1.4 BM25-only: 60% → 67%; +vector KNN fusion 2026-09: 73%)
- **Auto-Registered Cron Jobs** — when used as a Hermes plugin, three cron jobs (memory maintenance every 2h, deduplication every 1h, synonym discovery every 8h) are automatically registered on plugin initialization — zero manual setup
- **Hermes Plugin Wrapper** — ready-to-use `hermes-plugin/` directory with `plugin.yaml` and `__init__.py` for drop-in installation
- **Two-Phase Pipeline (v2, 2026-09)** — Mem0-style extract/update phases run async on a daemon thread, sealing old facts via `superseded_by` edges (not physical delete) so stale snapshots (e.g. completed tasks marked pending) never reappear. Cost-capped at `llm_pipeline.max_calls_per_window`; any LLM/JSON failure or budget breach falls back to v1 rule-gate storage — messages are never silently dropped.
- **Generic Memory Interface & MCP** — `MemoryProvider` is a host-agnostic `Protocol` with three fixed failure tiers (injection fail-open / retrieval raises / write fail-closed); `build_server(provider)` wires any implementation into an MCP server in three lines. See [Generic Memory Interface & MCP](#generic-memory-interface--mcp)
- **Multi-Agent Memory Governance** — four gates keep sub-agents out of the resident layer's write path while leaving it readable: non-primary read-open on `core`, automatic `core_candidate` downgrade on write, a console review queue, and the main brain's `retrieval.exclude_tags` filter. See [Multi-Agent Memory Governance](#multi-agent-memory-governance)
- **Console Memory CRUD** — create, delete (confirm the last 8 characters of the key, backed up first), JSONL/CSV export and dry-run import from the console; the resident-layer list takes `?q=` free-text search
- **Knowledge Base CRUD and Ingestor** — document/chunk storage beside the memory store, with a manual domain owned by the console and a `skill` domain owned by the nightly ingestor; chunking is single-sourced in `keepsake.kb.ingest`. See [Knowledge Base (documents / chunks) and the Ingestor](#knowledge-base-documents--chunks-and-the-ingestor)
- **Standalone Memory Maintenance Page** — merge / forget dry-run and real run plus the resident-layer candidate review queue, split out of the dashboard into its own console page
- **LLM Screening of Search Results** — `memory_search` / `kb_search` take a `screen` flag: an LLM drops the irrelevant hits before they are injected, so a noisy query returns only what actually answers it. Configured from the console's AI settings page
- **Console AI Settings Page** — one page, four sections (LLM / embedder / screening / tiering review); credential values are never sent to the browser, the API only reports whether a key is set and which file holds it
- **Per-Agent Injection Budget** — every agent can carry its own resident-layer character budget; leaving it unset falls back to the global budget
- **Knowledge Base for Agents** — four tools (`kb_store` / `kb_search` / `kb_get` / `kb_remove`) give agents a document store whose ownership and visibility rules match the memory store's
- **Todo Board** — three tools (`todo_add` / `todo_done` / `todo_list`) plus a console board, so outstanding work is tracked next to the memories it depends on
- **Push Wake & Notify Outlets** — beside the private-message SSE stream, an HMAC-signed webhook wakes the host session and a notify URL pushes to a chat channel; both fail open, so a broken outlet never blocks a turn
- **Shared PG Connection Pool** — one pool per connection string, so a long-lived session no longer leaks connections
- **Unified HTTP Stack** — a single httpx + tenacity path serves the embedder and LLM channels, so timeouts and retries behave identically everywhere

## Design Philosophy: Clean Memory for LLMs

Keepsake stores **full, self-contained entries** — not split conversation snippets. The key insight is that LLMs need complete context to make use of stored information. An entry like "prefers TypeScript + Vite" without its surrounding context is useless; the full entry "User prefers TypeScript + Vite for frontend projects" is immediately actionable.

| Mechanism | Implementation |
|-----------|---------------|
| Complete Context | Stores full text entries, no splitting |
| Forgetting Curve | Time decay (60-day half-life) — old memories fade naturally |
| Emotion Deepens Memory | Emotional weight boost — intense moments stick |
| Repetition Reinforces | Attention tracking + hot topic scoring |
| Use It or Lose It | Feedback reinforcement (keepsake_feedback) |
| Association & Analogy | Synonym discovery (Jaccard co-occurrence statistics) — "deploy" ↔ "release" |
| Entity Association | Entity co-occurrence tracking — entries mentioning "BTC" also recall "halving" without being synonyms |
| Entity Tagging | Like the brain tagging memories with people/places/things — auto-extracted entities searched alongside content |
| Memory Intake | Explicit `memory(action='add')` writes, plus per-turn text screened by the ingest gate and distilled by the v2 pipeline |
| Sleep Consolidation | Background maintenance every 2h: selective forgetting (multi-dimension low-value detection). Consolidation is ops-invoked, not wired into the provider. |
| Context Isolation | agent_id tagging — different identities, separate memories |
| Fuzzy but Enough | BM25 full-text search — doesn't need an exact match to recall |

By default (BM25-only mode) Keepsake needs no vector database, no embedding API and no LLM: **pure statistical methods** run on the configured backend — the same signals the brain uses: frequency, recency, emotional salience, association, and feedback. Optional layers plug in without replacing this baseline: a self-hosted or hosted **embedding API** adds KNN semantic recall fused via RRF, and an **LLM** powers the v2 write pipeline. Every optional layer has an explicit degrade path — missing config never silently enables a fallback provider.

## Requirements

- **Python 3.10+**
- **Hermes Agent 0.12+** — provides `MemoryProvider` interface
- **PostgreSQL 14+** — with pgvector for optional KNN (BM25 works without it)
- *or nothing* — the `sqlite` backend is an embedded file using only the standard library
- **jieba** — Chinese tokenization (auto-installed)
- **Embedding API** (optional) — OpenAI / DashScope / any compatible `/v1/embeddings` service, including self-hosted [Ollama](https://ollama.com) (e.g. `bge-m3`)

## Installation

```bash
# Core install — BM25 full-text search; the sqlite backend needs no server
pip install keepsake-memory

# PostgreSQL backend (production / multi-agent)
pip install 'keepsake-memory[postgres]'

# Generic MCP server (keepsake.mcp_server)
pip install 'keepsake-memory[mcp]'
```

Or install directly from GitHub:

```bash
pip install 'git+https://github.com/j-zly/keepsake.git'
```

### Quickstart

Four steps, copy-paste ready.

**1. Install**

```bash
pip install keepsake-memory                # sqlite-capable core (BM25 only, no server)
pip install 'keepsake-memory[postgres]'    # or the PostgreSQL backend
```

**2. Configure** — create `~/.config/keepsake/config.json` (the storage backend and its connection details can only be declared here or in `config.yaml`; environment variables override retrieval parameters only):

```bash
mkdir -p ~/.config/keepsake
cat > ~/.config/keepsake/config.json <<'JSON'
{
  "storage": {
    "backend": "sqlite",
    "sqlite": {"path": "~/.keepsake/keepsake.db"}
  },
  "top_k": 5
}
JSON
```

Environment overrides for retrieval parameters (they win over the JSON file; `storage.*` is **not** env-overridable since 2.0.0):

```bash
export KEEPSAKE_TOP_K=5
export KEEPSAKE_TAG_FILTER=work
export KEEPSAKE_AGENT_ID=my-agent
```

**3. Point Hermes at it** — in `~/.hermes/config.yaml`:

```yaml
memory:
  provider: keepsake
```

**4. Restart the gateway**

```bash
# CLI mode: a new session is enough
# Gateway mode: restart the process
```

Without an `embedder` section the provider stays in BM25-only mode — no embedding API, no LLM, no vector index required.

## Configuration

Configuration precedence (high to low): **Environment variables > JSON config file > config.yaml inline > defaults**

### 1. Configuration Methods

There are three ways to configure Keepsake, listed in order of priority:

1. **Environment Variables** (Highest precedence)  
   Set environment variables like `KEEPSAKE_TOP_K`, `KEEPSAKE_EMBEDDER_MODEL`, etc. (storage backend / connection details are **config-file only** — see [Storage Backends](#storage-backends-postgresql--sqlite)).

2. **JSON Config File** (~/.config/keepsake/config.json)  
   A complete JSON configuration file for all settings.

3. **Code Defaults** (Lowest precedence)  
   Default values defined in the code.

### 2. Complete Configuration Example

Here's a comprehensive example of the configuration file `~/.config/keepsake/config.json` with all available options:

```json
{
  // Storage backend — REQUIRED, no default (2.0.0). Exactly one of:
  //   "postgres" (production / multi-agent; BM25+KNN; pip install 'keepsake-memory[postgres]', database needs pgvector)
  //   "sqlite"   (single file, zero third-party deps, BM25 only)
  // ⚠️ Without an embedder you MUST set top-level "embed_dim" (e.g. 1024) — see
  //    "Storage Backends" → "embed_dim".
  "storage": {
    "backend": "postgres",
    "postgres": {"host": "127.0.0.1", "port": 5432, "dbname": "keepsake",
                 "user": "keepsake", "password": "***", "sslmode": ""}
  },
  // "storage": { "backend": "sqlite", "sqlite": {"path": "~/.keepsake/keepsake.db", "busy_timeout_ms": 5000} }

  // Search settings
  "top_k": 5,
  "candidate_k": 10,
  "bm25_limit": 10,
  "tag_filter": "",

  // Skip patterns
  "skip_min_length": 2,
  "skip_patterns_file": "~/.config/keepsake/skip_patterns.txt",

  // Time decay
  "decay_half_days": 60,
  "hot_topic_decay_half_days": 30,
  
  // Ranking weights
  "sentiment_boost_positive": 1.5,
  "sentiment_boost_negative": 1.3,
  "feedback_positive_boost": 1.3,
  "feedback_negative_penalty": 0.5,
  "hot_topic_boost": 1.2,
  
  // Attention
  "attention_boost_max": 1.5,
  "attention_base_increment": 2.0,
  "attention_emotion_factor": 1.5,
  
  // Embedding (optional) — model MUST be registered in embedder.py _MODEL_DIMENSIONS;
  // unregistered model = explicit degrade to BM25-only (never a silent default dim).
  // Example: self-hosted Ollama bge-m3 (OpenAI-compatible endpoint, api_key any non-empty)
  "embedder": {
    "provider": "openai",
    "api_key": "***",
    "base_url": "http://127.0.0.1:11434/v1",
    "model": "bge-m3"
  },

  // LLM channel (v2 two-phase pipeline)
  // — unconfigured = no LLM = v1 rule-gate fallback, never a silent paid provider
  // base_url: chat completions endpoint root (no trailing /v1 for zhipu etc.)
  // model: e.g. glm-4-flash (REQUIRED — missing = channel invalid, v1 fallback)
  // api_key (testing) OR key_file (prod, supports hot-rotation)
  "llm": {"base_url": "https://open.bigmodel.cn/api/paas/v4", "model": "glm-4-flash", "key_file": "/path/to/key.pass"},

  // Query expansion (optional, on by default) — background LLM synonyms when BM25 hits < min_results
  // max_content_len = retrieval-side length floor (chars). Entries longer than this are treated
  // as noise and stay out of the retrieval surface. Default 5000 (the old hard limit of 600 hid
  // 103 legitimate long entries in production). BM25's own length normalization handles relevance.
  "retrieval": {"max_content_len": 5000},

  // Private-message push consumer (optional, OFF by default) — the provider hangs
  // an SSE stream on GET {base_url}/events so a fresh private message is noticed
  // at once instead of at the next conversation turn.
  // 🔴 The credential NEVER lives here: this section only names its SOURCE.
  //     enabled=false ⇒ zero threads, zero connections (behaviour byte-identical).
  //     ⚠️ Read at process start (the thread is loaded with the gateway) —
  //        changing it needs a gateway restart, there is no mtime hot reload.
  // "push_consumer": {
  //   "enabled": true,
  //   "base_url": "http://127.0.0.1:8210",              // SSE server root; /events is appended
  //   "credential_env": "KEEPSAKE_PUSH_CREDENTIAL",     // or "credential_file": "/path/to/secret"
  //   "notify_url": "https://example.invalid/hooks/xxx",// notify outlet (channel webhook); empty = zero outbound
  //   "notify_min_interval_s": 120,                     // same-watermark rate-limit window (s)
  //   "notify_format": "generic",                       // generic | feishu
  //   "wake_url": "http://127.0.0.1:8210/hooks/dm-wake",// wake outlet (host webhook); empty = zero outbound
  //   "wake_secret_env": "KEEPSAKE_WAKE_SECRET"         // or "wake_secret_file": "/path/to/secret"
  // },

  // Auto maintenance
  "consolidate_min_group": 3,
  "consolidate_min_overlap": 3,
  "consolidate_max_age_hours": 72,
  "forget_max_age_days": 30,
  "forget_dry_run": false,

  // Agent isolation
  "agent_id": "main-brain",
  "is_primary": true,

  // Synonym discovery
  "synonym_min_word_freq": 10,
  "synonym_jaccard_threshold": 0.5,
  "synonym_min_co_occurrence": 3,

  // Entity co-occurrence
  "entity_cooc_top_n": 3,
  "entity_cooc_min_count": 2,
  
  // Emotion intensity factor
  "emotion_intensity_factor": 0.4
}
```

>
> Note: **2.0.0 breaking change** — the Redis backend is removed and `storage.backend` has no default: it must be exactly `postgres` or `sqlite`; missing / empty / invalid / `redis` raises an explicit error at startup (never a silent fallback). Coming from a Redis install? See [Migrating from 1.x (Redis)](#migrating-from-1x-redis).

### 3. Environment Variables Reference

| Environment Variable | Corresponding Config Item | Description |
|----------------------|----------------------------|-------------|
| `KEEPSAKE_CONFIG` | — | Path to `config.json` (default `~/.config/keepsake/config.json`) |
| `KEEPSAKE_TOP_K` | `top_k` | Number of final entries returned |
| `KEEPSAKE_CANDIDATE_K` | `candidate_k` | Candidate entries count (for KNN) |
| `KEEPSAKE_TAG_FILTER` | `tag_filter` | Tag filtering (comma-separated) |
| `KEEPSAKE_AGENT_ID` | `agent_id` | Agent identity tag for isolation |
| `KEEPSAKE_IS_PRIMARY` | `is_primary` | `true` = sees all entries; `false` = only tagged ones |
| `KEEPSAKE_EMBEDDER` | — | **Retired**: the provider is config-file only (`embedder.provider`); this env var no longer switches the protocol |
| `KEEPSAKE_EMBEDDER_URL` | `embedder.base_url` | Embedding API endpoint |
| `KEEPSAKE_EMBEDDER_MODEL` | `embedder.model` | Embedding model name |
| `OPENAI_API_KEY` | `embedder.api_key` | Embedding API key |
| `KEEPSAKE_PUSH_CREDENTIAL` | `push_consumer.credential_env` | Credential for the private-message push consumer (**the default env name — the name itself is configurable**) |
| `KEEPSAKE_WAKE_SECRET` | `push_consumer.wake_secret_env` | Subscription secret for the **wake outlet** webhook (the HMAC-SHA256 signing key; **the default env name — the name itself is configurable**) |

> **Every other config item is `config.json`-only — there is no environment variable for it.** In particular `bm25_limit`, `decay_half_days`, `hot_topic_decay_half_days`, `embed_cache_ttl`, `storage.backend`, `embed_dim`, `consolidate_min_group`, `consolidate_min_overlap`, `consolidate_max_age_hours`, `forget_max_age_days`, `forget_dry_run` and `emotion_intensity_factor` are read from the config file only. See the [Configuration Reference](#configuration-reference) table below for defaults.

> 
> Note: Changes to config.json take effect immediately without restarting (just send `/new`).

### 4. Database / schema (first-time usage)

`ensure_index()` creates or self-heals the schema on its own for both backends —
no manual DDL needed. On PostgreSQL you only need the database and the extension:

```sql
CREATE EXTENSION IF NOT EXISTS vector;   -- only needed for KNN (optional)
```

> The vector column is `embedding vector(N)` with an HNSW cosine index; `N` must
> match your embedding model's registered dimension (see Embedding Models below;
> `bge-m3`=1024, `nomic-embed-text`=768, `text-embedding-3-small`=1536). Changing
> models requires purging existing `embed_bin` values and letting `ensure_index()`
> recreate the column at the new width (see the `embed_dim` section).

### 5. Hermes Configuration

Enable in `~/.hermes/config.yaml`:

```yaml
memory:
  provider: keepsake
```

If `embedder` is not configured, only BM25 full-text search mode will be used.

Also supports environment variable overrides for retrieval / embedder parameters (highest precedence; the `storage` section itself is config-file only):

```bash
export KEEPSAKE_TOP_K=5
export KEEPSAKE_CANDIDATE_K=20
export KEEPSAKE_EMBEDDER_MODEL=text-embedding-v2
export KEEPSAKE_EMBEDDER_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
export OPENAI_API_KEY=***           # embedder API key
```

### 6. Workflow Lock

Temporarily disable memory retrieval during automated workflows (like batch processing):

The lock is one fragment keyed `keepsake:workflow_lock` — existence disables
retrieval, deletion releases it (**no TTL on SQL backends; release explicitly**):

```sql
-- lock
INSERT INTO ks_fragment (key, content, tags) VALUES ('keepsake:workflow_lock', 'lock', '');
-- unlock
DELETE FROM ks_fragment WHERE key = 'keepsake:workflow_lock';
```

### 7. Skip Patterns File

Create a file (one pattern per line, `#` for comments):

```text
# ~/.config/keepsake/skip_patterns.txt
好的
嗯
对
是
哦
可以
没错
ok
okay
yes
yeah
```

Then reference it in config.json:

```json
{
  "skip_min_length": 2,
  "skip_patterns_file": "~/.config/keepsake/skip_patterns.txt"
}
```

### 8. Restart Gateway

```bash
# For CLI mode, restart session is sufficient
# For Gateway mode, restart the process
```

## Configuration Reference

| Config Item | Environment Variable | Default Value | Description |
|-------------|---------------------|---------------|-------------|
| `storage.backend` | — | **required, no default** | `postgres` / `sqlite`. Missing / empty / invalid / `redis` raises an explicit error. See [Storage Backends](#storage-backends-postgresql--sqlite) |
| `storage.postgres.host` | — | `127.0.0.1` | PostgreSQL host (only read when `backend` is `postgres`) |
| `storage.postgres.port` | — | `5432` | PostgreSQL port |
| `storage.postgres.dbname` | — | `keepsake` | PostgreSQL database |
| `storage.postgres.user` | — | `""` | PostgreSQL user |
| `storage.postgres.password` | — | `""` | PostgreSQL password |
| `storage.postgres.sslmode` | — | `""` | PostgreSQL sslmode |
| `storage.sqlite.path` | — | `~/.keepsake/keepsake.db` | SQLite database file (only read when `backend` is `sqlite`) |
| `storage.sqlite.busy_timeout_ms` | — | `5000` | SQLite `busy_timeout` — how long a writer waits for the write lock before a retry |
| `embed_dim` | — | `1536` | Vector width for the PG `embedding vector(N)` column. **Set this explicitly when no embedder is configured** — see [Storage Backends](#storage-backends-postgresql--sqlite) → `embed_dim` |
| `top_k` | `KEEPSAKE_TOP_K` | `5` | Number of final entries returned |
| `candidate_k` | `KEEPSAKE_CANDIDATE_K` | `10` | Candidate entries count (for KNN) |
| `tag_filter` | `KEEPSAKE_TAG_FILTER` | `""` | Tag filtering (comma-separated) |
| `bm25_limit` | — | `10` | BM25 search candidate count (config-file only) |
| `decay_half_days` | — | `60` | Time decay half-life (days) (config-file only) |
| `embed_cache_ttl` | — | `3600` | Embedding cache TTL (seconds) (config-file only) |
| `sentiment_boost_positive` | — | `1.5` | Positive entry weight multiplier |
| `sentiment_boost_negative` | — | `1.3` | Negative entry weight multiplier |
| `feedback_positive_boost` | — | `1.3` | Positive feedback bonus weight |
| `feedback_negative_penalty` | — | `0.5` | Negative feedback penalty coefficient |
| `hot_topic_boost` | — | `1.2` | Hot topic weighting multiplier |
| `embedder.provider` | — | `openai` | `openai` / `dashscope` (config file only — no env override) |
| `embedder.api_key` | `OPENAI_API_KEY` | — | Embedding API key |
| `embedder.base_url` | `KEEPSAKE_EMBEDDER_URL` | `https://api.openai.com/v1/embeddings` | API endpoint |
| `embedder.model` | `KEEPSAKE_EMBEDDER_MODEL` | `text-embedding-3-small` | Embedding model name |
| `consolidate_min_group` | — | `3` | Minimum entries to trigger consolidation |
| `consolidate_min_overlap` | — | `3` | Minimum shared keywords for two entries to count as the same topic. Invalid values log a warning and fall back to `3`. See [Storage Backends](#storage-backends-postgresql--sqlite) → "Consolidation thresholds" |
| `consolidate_max_age_hours` | — | `72` | Minimum age (hours) before consolidation. **Not read from config.json** — pass it as `Consolidator(max_age_hours=…)` |
| `forget_max_age_days` | — | `30` | Max age (days) before deletion |
| `forget_dry_run` | — | `true` | Safe mode: `true` = count only, `false` = delete |
| `agent_id` | — | `""` | Agent identity tag for isolation (e.g. `"main-brain"`) |
| `is_primary` | — | `false` | `true` = sees all entries; `false` = only tagged ones |
| `hot_topic_decay_half_days` | — | `30` | Hot topic time decay half-life (days) |
| `emotion_intensity_factor` | — | `0.4` | Emotion intensity → weight coefficient |
| `skip_min_length` | — | `2` | Minimum query length to trigger search |
| `skip_patterns_file` | — | `""` | Path to skip patterns file |
| `attention_boost_max` | — | `1.5` | Max attention weighting value |
| `attention_base_increment` | — | `2.0` | Base attention increment per mention |
| `attention_emotion_factor` | — | `1.5` | Emotion amplification for attention |
| `synonym_min_word_freq` | — | `10` | Min frequency for synonym candidate |
| `synonym_jaccard_threshold` | — | `0.5` | Jaccard threshold for synonym detection |
| `synonym_min_co_occurrence` | — | `3` | Min co-occurrence for synonym detection |
| `entity_cooc_top_n` | — | `3` | Number of co-occurring entities to expand search |
| `entity_cooc_min_count` | — | `2` | Min co-occurrence for entity association |
| `retrieval.exclude_tags` | — | `core_candidate` | Tags (comma-separated) excluded from retrieval. Empty string = gate off. Resolved once in `initialize()` ⇒ **restart to apply**. See [Multi-Agent Memory Governance](#multi-agent-memory-governance) |
| `retrieval.max_content_len` | — | `5000` | Retrieval-side **length floor**: entries longer than this many characters are treated as noise and stay out of the retrieval surface (all three backends). The old hard limit of `600` hid 103 legitimate long entries in production, so it is now a floor you can raise. Invalid values log a warning and fall back to `5000`. Length relevance itself is handled by BM25's document-length normalization (b=0.75) — no extra weight is added |
| `push_consumer.enabled` | — | `false` | Whether the provider hangs an SSE stream (the private-message push consumer). Off = zero threads, zero connections. Read at process start ⇒ **restart the gateway to apply** |
| `push_consumer.base_url` | — | `""` | SSE server root address (the consumer appends `/events` itself) |
| `push_consumer.credential_env` | `KEEPSAKE_PUSH_CREDENTIAL` | `KEEPSAKE_PUSH_CREDENTIAL` | **Env var name** holding the stream credential (the credential value never lives in `config.json`). `push_consumer.credential_file` points at a secrets file instead |
| `push_consumer.notify_url` | — | `""` | Channel webhook the unread-DM notification is POSTed to (e.g. a Feishu group bot). **Empty = the notify outlet is off** ⇒ zero outbound calls |
| `push_consumer.notify_min_interval_s` | — | `120` | Rate-limit window (s) for the notify outlet: the **same** unread count is announced at most once per window; a rising count is announced immediately |
| `push_consumer.notify_format` | — | `generic` | Payload shape of the notify outlet: `generic` (`{"text": …}`) or `feishu` (`{"msg_type": "text", "content": {"text": …}}`) |
| `nudge.publish_endpoint` | — | `http://127.0.0.1:8210/internal/publish` | Where the console **posts** a nudge frame (cross-process delivery — the stream lives in the MCP process). Env override: `KEEPSAKE_NUDGE_PUBLISH_ENDPOINT`. See [Nudge delivery across processes](#nudge-delivery-across-processes) |
| `push_consumer.wake_url` | — | `""` | Host webhook the **wake outlet** POSTs to (Hermes gateway webhook subscription) ⇒ the host starts an agent turn that reads the inbox itself. **Empty = the wake outlet is off** ⇒ zero outbound calls |
| `push_consumer.wake_secret_env` | `KEEPSAKE_WAKE_SECRET` | `KEEPSAKE_WAKE_SECRET` | **Env var name** holding the subscription secret (the `X-Hub-Signature-256` HMAC-SHA256 key; the value never lives in `config.json`). `push_consumer.wake_secret_file` points at a secrets file instead |


> `sentiment_*`, `feedback_*`, `hot_topic_*` and other ranking weight parameters currently only support configuration through JSON config file, not environment variables. Set to `1.0` to disable the effect of that dimension.

## Storage Backends (PostgreSQL / SQLite)

### Switching backends

One config line selects the backend — `storage.backend`:

```json
"storage": {
  "backend": "postgres",
  "postgres": {"host": "127.0.0.1", "port": 5432, "dbname": "keepsake",
               "user": "keepsake", "password": "***", "sslmode": ""}
}
```

```json
"storage": {
  "backend": "sqlite",
  "sqlite": {"path": "~/.keepsake/keepsake.db", "busy_timeout_ms": 5000}
}
```

`postgres` and `sqlite` are **equivalent for write / BM25 / consolidation / forgetting** — same `StorageBase` interface, two implementations. Only KNN is PostgreSQL-only; `sqlite` is the embedded tier — see [SQLite](#sqlite) for what it does and does not do.

- **There is no default backend (2.0.0).** A missing, empty, non-string, unrecognised or `redis` value raises an explicit `ValueError` at startup — a guessed backend would silently write memories into the wrong place, which is worse than failing to start.
- Install the optional dependency: `pip install 'keepsake-memory[postgres]'` (pulls `psycopg[binary,pool]`). For KNN the database also needs **pgvector** — the column is `embedding vector(N)` with an HNSW cosine index.
- Importing `storage_pg` does not require `psycopg`; the import happens at connect time, so the sqlite tier needs nothing beyond the standard library.

### `embed_dim`

Top-level key, default `1536`. It sets the width of the PG `embedding vector(N)` column.

**If no embedder is configured, set `embed_dim` explicitly** (e.g. `1024` for a library built with `bge-m3`). Without an embedder the provider falls back to the default `1536`; if the live column is `vector(1024)`, `ensure_index()` raises `_SchemaDimMismatch`, provider initialisation aborts, and every recall comes back empty. With an embedder configured, its registered dimension wins and `embed_dim` is only a fallback.

### Schema self-healing

`ensure_index()` is idempotent and repairs the schema on its own — it never blindly re-sends DDL:

1. **Check before applying** — it queries `information_schema` / `pg_indexes` and issues DDL only for what is actually missing. A complete schema gets no DDL at all.
2. **Once per process** — a memo keyed by `(target database, dimension)` short-circuits repeat calls.
3. **Serialised and bounded** — a fixed `pg_advisory_lock` plus `SET LOCAL lock_timeout = 5000`, with up to 3 retries and exponential backoff. Exceeding the retries logs an error and **returns `False`** — an explicit failure, never a silent success.

Concretely: an **old database missing columns** gets them back via `ALTER TABLE ... ADD COLUMN` for the maintenance columns and, when a dimension is known, for `content_tsv` / `embedding`; an **empty database** no longer collides with `CREATE TABLE` (the maintenance-column `ALTER`s carry `IF NOT EXISTS`, so the create path and the alter path are both idempotent).

### Maintenance capabilities and the four backend-agnostic primitives

Consolidation and forgetting reach storage **only** through four primitives on the `StorageBase` interface, which is why they behave identically on all backends:

| Primitive | PostgreSQL | SQLite |
|-----------|------------|--------|
| `scan_fragment_keys(cursor, limit, prefix)` | keyset pagination `WHERE key > :cursor ORDER BY key LIMIT n` (never a large `OFFSET`) | keyset pagination `WHERE key > ? AND key LIKE ? ORDER BY key LIMIT n` |
| `get_fragments_batch(keys)` | `WHERE key = ANY(...)` | `WHERE key IN (...)` |
| `write_fragments_batch(rows)` | upsert, recomputing `content_tsv` / `embedding` | `upsert_fragment` in a write transaction, refreshing FTS5 |
| `update_fragment_fields(key, fields)` | partial `UPDATE` (does not touch `content` / `content_tsv` / `embedding`) | partial `UPDATE` + reindex `content_tsv` / FTS5 |
| `delete_fragments_batch(keys)` | `DELETE ... WHERE key = ANY(...)` plus timeline cleanup | `DELETE ... WHERE key IN (...)` plus timeline **and FTS5** cleanup |

The cursor is an opaque string: `""` starts from the beginning, and an empty `next_cursor` means the scan is done.

PG-side maintenance columns — `level`, `consumed_by`, `consumed_at` — are `TEXT NOT NULL DEFAULT ''`. **Test "not set" with `= ''`, never `IS NULL`**; the default keeps existing rows valid.

Writing is equivalent too: same-content deduplication marks the old version `valid_until` / `is_archived` and files the new one under a `:<epoch>` key suffix, and the R6 rule "a duplicate hit never overwrites `content`" holds on all backends.

### Consolidation thresholds

Two top-level `config.json` keys (config file only — no environment variable):

| Key | Default | Meaning |
|-----|---------|---------|
| `consolidate_min_overlap` | `3` | Minimum shared keywords for two entries to count as the same topic |
| `consolidate_min_group` | `3` | Minimum entries in a group before it is actually merged |

`consolidate_min_overlap` used to be hard-coded at `2`, which on a production sample merged 1498 of 2819 entries (53%); at `3` it merges roughly 13%. An invalid value (non-integer, boolean, or `< 1`) logs a warning and falls back to the default — it never crashes.

Consolidation and forgetting are **constructed fresh each round by the ops script / cron**, not held by the provider — so changing these keys takes effect on the next round, **no restart required**. See [Consolidation Retirement](#consolidation-retirement-2026-09-09) for why the provider no longer keeps a consolidator.

### Migrating from 1.x (Redis)

The Redis backend was **removed in 2.0.0 (2026-11)**: two storage backends are
the supported surface, and the credential ledger (multi-credential / scopes) was
never implemented on Redis anyway.

Your data still migrates: `scripts/migrate_redis_to_pg.py` shipped in the last
Redis-capable release (1.1.x) is **strictly read-only against Redis**
(`SCAN` / `HGETALL` / `PING` only; an AST self-check rejects any write command),
idempotent (`ON CONFLICT (key) DO UPDATE`), copies existing `embed_bin` vectors
instead of recomputing, and moves the auxiliary structures (hot topics,
attention, entity timelines, co-occurrence, synonyms) with count checks.

Run it **from a 1.1.x checkout** (the script needs the old RedisStorage):

```bash
git clone https://github.com/j-zly/keepsake && cd keepsake && git checkout v1.1.1
python3 scripts/migrate_redis_to_pg.py --dry-run     # read-only, prints the plan
python3 scripts/migrate_redis_to_pg.py --limit 100   # try 100 fragments first
python3 scripts/migrate_redis_to_pg.py               # full migration
```

Then upgrade to 2.0.0 and point `storage.backend` at `postgres`.

### Known backend differences

Corpus maintenance is implemented identically on both backends; the differences that remain fail loudly rather than silently:

| Method | PostgreSQL | SQLite | Why |
|--------|------------|--------|-----|
| `discover_synonyms` | ✅ supported | ✅ supported | Corpus maintenance, orthogonal to search — both backends share the same judgement chain in `storage_shared` |
| `generate_jieba_dict` | ✅ supported | ✅ supported | Same. Given the same corpus, both produce a **byte-identical** vocabulary and dictionary |
| `search_knn` | ✅ vector search | raises `NotImplementedError` | Needs the `sqlite-vec` extension (optional lazy-load, not implemented). Fails loudly on purpose — **never a silent empty result**; `search` degrades to BM25-only with a WARNING |
| `touch_fragment` / `set_supersedes` | ✅ writes (`ks_fragment` columns) | ✅ writes | Both SQL backends keep the columns; single-direction metadata has no reader by design — reverse sealing uses `supersede_fragment` |

### Post-switch self-check checklist

Run these in order after pointing `storage.backend` at PostgreSQL. Each step is non-destructive until the last two, which are dry-runs.

```bash
export PYTHONPATH=src
export KEEPSAKE_CONFIG="$HOME/.config/keepsake/config.json"   # adjust if yours lives elsewhere
```

**1. `ensure_index()` → True** (builds / repairs the schema; prints `schema ready on …`):

```bash
python3 - <<'PY'
import os
from keepsake.storage import resolve_backend, storage_from_config
from keepsake import _load_json_config
cfg = _load_json_config()
print("backend =", resolve_backend(cfg))
st = storage_from_config(config=cfg, agent_id=cfg.get("agent_id", ""), is_primary=cfg.get("is_primary", False))
print("ensure_index =", st.ensure_index())
PY
```

**2. Health check** (`SELECT 1` on PG):

```bash
python3 - <<'PY'
from keepsake import _load_json_config
from keepsake.storage import storage_from_config
cfg = _load_json_config()
st = storage_from_config(config=cfg, agent_id=cfg.get("agent_id", ""), is_primary=cfg.get("is_primary", False))
print("health_check =", st.health_check())
PY
```

**3. One search** — expect hits with non-zero scores, not an empty list:

```bash
python3 - <<'PY'
from keepsake import _load_json_config
from keepsake.storage import storage_from_config
cfg = _load_json_config()
st = storage_from_config(config=cfg, agent_id=cfg.get("agent_id", ""), is_primary=cfg.get("is_primary", False))
for hit in st.search("a phrase you know is in memory"):
    print(hit.get("_key"), hit.get("_sim"), (hit.get("content") or "")[:60])
PY
```

**4. Consolidation dry-run** (zero writes — scans, clusters, reports group counts only):

```bash
python3 - <<'PY'
from keepsake import _load_json_config
from keepsake.storage import storage_from_config
from keepsake.consolidator import Consolidator
cfg = _load_json_config()
st = storage_from_config(config=cfg, agent_id=cfg.get("agent_id", ""), is_primary=cfg.get("is_primary", False))
print(Consolidator(storage=st, config=cfg).consolidate(dry_run=True))
PY
```

**5. Forgetting dry-run** (zero writes — counts candidates, deletes nothing):

```bash
python3 - <<'PY'
from keepsake import _load_json_config
from keepsake.storage import storage_from_config
from keepsake.forgetter import Forgetter
cfg = _load_json_config()
st = storage_from_config(config=cfg, agent_id=cfg.get("agent_id", ""), is_primary=cfg.get("is_primary", False))
print(Forgetter(storage=st, dry_run=True).forget())
PY
```

Both dry-runs report `dry_run: True` with `deleted: 0` / `would_merge` counts. Neither touches a row — verify by comparing fragment counts before and after.

> Credentials are read from `config.json` (or `KEEPSAKE_CONFIG`); none of the commands above take a password on the command line, and none of them print one.

### SQLite

The third backend, for the **single-machine / single-agent** tier. Pick by scale:

| Scale | Backend |
|-------|---------|
| Production / multi-agent / KNN | `postgres` |
| Single machine, embedded, single agent | `sqlite` |

The user red line still holds — **`storage.backend` selects exactly one backend**; there is no mixed or parallel mode.

(The former third row, `redis`, was removed together with the backend itself in 2.0.0.)

#### Implementation

**Pure standard-library `sqlite3`, zero third-party dependencies.** Switching is the same one config line as the other two:

```json
"storage": {
  "backend": "sqlite",
  "sqlite": {"path": "~/.keepsake/keepsake.db", "busy_timeout_ms": 5000}
}
```

There is no default backend — pick one explicitly. Importing `storage_sqlite` needs nothing beyond the standard library.

#### Capabilities

Shipped in three batches:

- **p1 — read/write primitives, schema self-healing, config wiring** (`e8b0398`); plus a write-path guard (`3099609`) that refuses writes when the schema is not ready (`StorageNotReadyError`, no silent no-op) and an in-process write lock covering the whole transaction body (`0fd1b54`).
- **p2 — search: FTS5 + jieba tokenisation + BM25 + the shared re-ranker** (`8078c6f`); then contract alignment — result limits and ranking weights read from the same config as PG (`c88070d`).
- **p3 — consolidation, forgetting, synonyms, jieba dictionary** (`38d5816`). On the same corpus, all three backends produce a **byte-identical vocabulary and dictionary** (`6a31b17`).

Tag filtering is shared by all three backends via one `tag_match_sql` helper (`2a9aabd`) — commas delimit tags in the database, so a substring match on `|`-padded tags silently missed every row with a second tag.

#### Boundaries — read this before choosing it

**Vector search `search_knn` is a stub that raises `NotImplementedError` explicitly.** `sqlite-vec` is an optional lazy-load and is not implemented. The convention is deliberate: it **never returns an empty result silently** — a silent empty means "memory can't be found and nothing says why", the worst failure mode in this project. `search` catches the error, logs a WARNING, and degrades to BM25-only, so the degradation is always visible in the log.

Writes *do* persist embeddings (`store()` persists a float32 little-endian blob, the same on-disk layout the old Redis backend used), so switching to SQLite does not strand history without vectors — only vector *retrieval* is missing.

#### Concurrency

`PRAGMA journal_mode=WAL` ⇒ **many readers, one writer**; reads stay available while a write transaction is in progress. Concurrent writes queue on `busy_timeout` (default 5000 ms) plus write retries (`WRITE_RETRY_ATTEMPTS = 6`, ≈ 34 s total budget). Write transactions always open with `BEGIN IMMEDIATE` — taking the write lock at statement one rather than upgrading at commit time, which is the classic source of `database is locked` deadlocks. Within one process all statements serialise on a single `RLock`, because a `check_same_thread=False` connection is not thread-safe on its own.

#### Chinese text

Tokenisation happens **Python-side with `jieba`** before insert: FTS5 matches on a space-separated token string, never on raw text.

> The `trigram` tokenizer is deliberately **not** used — it has a 3-character minimum, so a 2-character query term such as `证书` inside `证书续签` matches nothing. Two-character words are the bulk of Chinese queries, so **any 2-character query returns 0 hits** under trigram. jieba pre-tokenisation plus the default tokenizer is the supported path.

#### Why not DuckDB

DuckDB was evaluated and **rejected**: it takes an exclusive file lock, so a `read_only` connection cannot read even while a write transaction is in progress elsewhere — which defeats the point of choosing an embedded backend.

### Embedding Models and Dimensions

Embedding models must be **registered** in `embedder.py:_MODEL_DIMENSIONS` — an unregistered model is rejected with a clear log line and degrades to BM25-only, never a guessed default dimension (this prevents silent index corruption from dim mismatch).

| Model | Dimensions |
|-------|------------|
| OpenAI text-embedding-3-small | 1536 |
| OpenAI text-embedding-3-large | 3072 |
| OpenAI text-embedding-ada-002 | 1536 |
| DashScope text-embedding-v2 | 1536 |
| DashScope text-embedding-v3 | 1024 |
| BAAI bge-m3 (local Ollama) | 1024 |
| BAAI bge-large-zh-v1.5 / bge-large-en-v1.5 | 1024 |
| BAAI bge-base-zh-v1.5 | 768 |
| nomic-embed-text (local Ollama) | 768 |
| mxbai-embed-large (local Ollama) | 1024 |
| snowflake-arctic-embed (local Ollama) | 1024 |

> ⚠️ Switching models requires a dimension change procedure: purge existing `embed_bin` values, then let `ensure_index()` recreate the `embedding` column / HNSW index at the new width (see Database / schema and `embed_dim`). Old vectors are incompatible with a new DIM and would silently fail retrieval otherwise.

### Synonym Table

Stored in the backend's synonym table (`ks_synonym` on PostgreSQL / SQLite), expanded at search time to improve recall:

```bash
INSERT INTO ks_synonym(term, synonyms) VALUES ('setup', '["install","configure","deploy","setup"]');
INSERT INTO ks_synonym(term, synonyms) VALUES ('fix', '["fix","modify","correct","repair","solve"]');
```

### Ingest Gate v1 (2026-09)

Write-side gate (`src/keepsake/ingest_gate.py`) intercepts every `sync_turn()` call before storage. Rules short-circuit in order: **R1** system-injection prefixes (`[CONTEXT COMPACTION`, `[System note`) → reject; **R2** `len > max_len` (default 2000) → reject; **R3** blacklist / status questions / stripped length < 8 → reject; **R4** no letter/Chinese/digit at all → reject; **R5** `category="memory_tool"` → reject (MEMORY.md ↔ fragment library decoupled); **R6** same content hash already exists for `turn_memory`/`conversation` → `update_state` only (bump `updated_at`/`touch_count`, never overwrite `content`); **R7** else → store (with secrets scrubbed at every `storage.store()` call site — see R7 below). Toggle in `config.json` under `"ingest_gate": {"enabled": true, "max_len": 2000}`. Defaults: enabled. When Hermes adds a new kind of system-injected message text, its prefix must be added to `R1 _REJECT_PREFIXES`.

#### R7 — Secret Scrubbing (2026-09, write-side source gate)

Before any `storage.store()` call, `scrub_secrets(text) -> (cleaned_text, n_masks)` masks obvious credentials so they never enter the fragment library. Pure function, idempotent (calling twice returns `n_masks=0` on the second call). Wired at every store point: `sync_turn` v1 path (`_v1_store_after_decide` in `__init__.py`), v2 pipeline `_do_add` / `_do_update` / `_fallback_to_v1` raw-store in `pipeline.py`. The R6 `update_state` path is intentionally **not** scrubbed (only timestamps are bumped; original `content` is preserved).

| Category | Pattern | Example → Masked |
|---|---|---|
| 1 | `(密码\|口令\|password\|passwd) [是为:：=] value` | `密码是FAKEpw9` → `密码是***[REDACTED]` |
| 2 | `(api[_-]?key\|token\|secret\|密钥) [是为:：=] value` | `token: FAKEtok+enABCDEF0123456789xyzXYZaaaa==` → `token: ***[REDACTED]` |
| 3 | `Password=value` (case-insensitive; value stops at `; " ' &`) | `Password=FAKEpw1;` → `Password=***[REDACTED];` |
| 4 | `Bearer value` (value ≥ 16 base64 chars) | `Bearer abc123def456ghi789jkl0123456789` → `Bearer ***[REDACTED]` |
| 5 | Fallback: 12+ consecutive `[A-Za-z0-9+=_.-]` with conservative filter (reject pure-digit-dot strings like IPv4 / URL host parts / file paths) | `sk-FAKE0123456789ab` → `***[REDACTED]` |

Mask format: keep the matching prefix (label + separator), replace the value with `***[REDACTED]`. Categories 3 (Password=xxx) runs first to preserve `;` and other DSN terminators.

Conservative filtering of the high-entropy fallback (Category 5) avoids false positives on:

- **IPv4 addresses** — `203.0.113.7` → no mask
- **URL host / paths** — `https://api.example.com/v1/users`, `/var/log/keepsake/server.log` → no mask
- **Plain English** — `thequickbrownfoxjumpsoverthelazydog` → no mask
- **Chinese text** — `我的密码本很厚` (no separator) → no mask
- **Common `key=value` pairs** — `Server=localhost`, `Database=mydb` in DSN strings → no mask

## Knowledge Base (documents / chunks) and the Ingestor

Beside the memory store sits a document knowledge base (`kb_documents` + `kb_chunks`), searched from the console's knowledge base page. It is a separate store from `ks_fragment` — same PG database, different tables.

**Domain split by `source_type`** — who may write what:

| `source_type` | Owner | Console behaviour |
|---------------|-------|-------------------|
| `manual` | the console | Create / edit / delete freely. `source_key` is derived from the content hash, so re-importing identical content is idempotent rather than duplicating. |
| `skill` / `skill_hk` | the nightly ingestor | **HTTP 409** on any write — an edit would be overwritten by the next ingest run, and a delete would be undone when the skill reappears. The UI renders these read-only (a badge instead of the write buttons). |

**Chunking is single-sourced.** "How a document is cut into chunks, and how it lands idempotently" exists exactly once, in `keepsake.kb.ingest`: `split_chunks`, `upsert_document`, `content_hash`, `replace_chunks`, `update_document`. The console write endpoints and the ingestor CLI both import it, and a test asserts they are the *same* function object — otherwise the console would write documents the ingestor re-cuts at a different granularity, and search hits would disagree with what the page shows. Editing a body re-chunks **inside the same transaction** (delete old + insert new), so a document can never be left holding chunks that contradict its body. `MANUAL_SOURCE_TYPE` is exported from that same package, and every manual-domain check reads the constant rather than repeating the literal.

**The ingestor** — `scripts/kb_ingest.py` reads the source skill-document store and writes `documents` / `chunks`. Its behaviour is field-by-field equivalent to the version it absorbed (verified on a production database with both versions run in `--dry`). Credentials come only from environment variables or a password-file path — no plaintext in the source. Dry run first:

```bash
python3 scripts/kb_ingest.py --dry     # counts only, rolls back at the end
python3 scripts/kb_ingest.py           # real run
```

It also prunes dead documents: `skill` / `skill_hk` entries whose `(source_type, meta.node, meta.skill)` is no longer in the live set. `manual` is never touched — that domain belongs to the console. The production PG node's cron already points at this script.

**Console endpoints**: document list (paged, free-text and `source_type` filters, and `source_type` always present in the response so the UI knows which entries are writable), create / update (re-chunking) / delete (confirm = the document's full title; snapshot + backup written before the delete), JSONL import (dry-run preview, real run requires typing the `would_add` count), and JSONL export.

### The knowledge base is open to agents (kb_store / kb_search / kb_get / kb_remove)

The knowledge base used to be console-only; it is now open to **every agent** over MCP, governed by **the same yardstick as memory** (`keepsake.govern.visibility` — one implementation, not two). Three rules:

| Rule | Behaviour |
|------|-----------|
| **Ownership** | Every document records the agent that stored it (`documents.agent_id`, the credential-derived caller — a re-issued credential does not change it). Console-created documents stay `NULL` (= unowned), so the existing corpus is untouched. |
| **Visibility** | A non-primary agent sees only **its own** documents + those of agents with `share_memory` on + **unowned legacy documents** (the existing 1844 are all unowned). A primary agent sees everything. |
| **Deletion** | A non-primary agent may delete only **its own** documents (or unowned legacy ones); someone else's ⇒ refused with **zero content echoed** — and "not visible" and "not yours" answer identically, so existence is not leaked either. `confirm=true` is required. A primary agent may delete anything. |

The four tools reuse the existing ingest pipeline unchanged (chunking / idempotency / the review status chain): a sub-agent's submission lands in the console's review queue (`pending`, not chunked until approved), a primary agent's lands directly as `effective`. The console's knowledge base page shows a **source-agent chip** per document and filters by agent (`?agents=a,b`, server-side, before pagination). `agent_id` is a new column — the migration for an existing database is `ALTER TABLE documents ADD COLUMN IF NOT EXISTS agent_id text NULL;` (until it is applied every document reads as unowned, and `kb_store` refuses to write with a human-readable error).

## Todo (first-class citizen, 2026-10)

Todo used to be faked with `kind:pending` memory entries — 9 of 12 were stale bookkeeping (done but never closed, overdue but nobody knew). A todo needs a **state machine** and its own page, hence the `ks_todo` table.

| Rule | Behaviour |
|------|-----------|
| **Three states** | `open` / `done` / `obsolete` — "finished" and "this one is void" are different things; the DDL carries a CHECK constraint. |
| **Two ownership columns** | `owner` (who owes it) + `creator` (who wrote it down). Visible = **owner = me ∪ creator = me** (collaborative ledger: the assignee always sees their own work); primary sees everything. |
| **One due-date oracle** | `due_state` (`none` / `soon` / `overdue`) is computed **server-side** (base day = UTC today): due within 3 days = amber, past today = red. The frontend only translates it — it never computes dates itself. |
| **One semantics across both backends** | PG / SQLite are row tables (both DDL dialects live in `govern/todo.py` alone). |

Three agent-side tools (tool surface 15 → 18, all behind the credential gate): `todo_add(title, detail?, owner?, due?)` (owner defaults to the caller; you may assign it to someone else, but that agent must be registered **and approved**), `todo_list(scope?)` (`open` by default / `done` / `all`), `todo_done(id, status?)` (`done` / `obsolete` / `open`; only the owner, the creator, or the primary agent may change it).

Console page "待办" (sidebar, right before "审核"): cards grouped by state, owner chips, amber/red due badges, SelectionBar batch-close, a create form (owner dropdown = registered agents), and a real delete that requires **typing the title**. The dashboard gains a todo section (open N / overdue M, click through to the page); the maintenance page lists "suggest obsolete" nominations (**naming only, never changing state** — whether anyone still owns an overdue todo is a human decision).

Migrating the old entries (the script is **dry-run by default**; `--write` actually writes):

```bash
python3 scripts/migrate_pending_to_todo.py            # dry-run
python3 scripts/migrate_pending_to_todo.py --write    # real run
```

Mapping: title = first 60 chars of the body, detail = the **original text** (nothing is lost), owner = the entry's `agent:<id>` tag (when registered and approved) else the primary agent, status always `open`; the original entry is tagged `migrated-to-todo` and **kept** (deleting it would erase "why did we note this"). Idempotency key = that tag, so a second run reports `migrated=0`.

## Generic Memory Interface & MCP

`keepsake.adapters.generic.protocol.MemoryProvider` is a runtime-checkable `typing.Protocol` describing what a memory system exposes to its host. The module imports nothing host-specific — it describes the shape, not the caller — and the dependency direction is strictly `adapters.hermes → adapters.generic`.

Failure semantics are pinned per tier, so a new backend cannot invent its own:

| Tier | Methods | On backend failure |
|------|---------|--------------------|
| Injection | `system_prompt_block()`, `prefetch(query)` | **fail-open** — swallow the error, degrade to static text / empty string, at most a `logger.warning`. These sit on the critical path of every turn; an exception here fails the whole conversation, and memory is an enhancement, not a dependency. |
| Retrieval | `search(query, limit)`, `get(key)` | **raise.** A silent `[]` is the most dangerous failure shape: memories silently unfindable, no warning anywhere, and the user just concludes "the AI forgot". |
| Write | `add(text, tags)`, `update(key, …)`, `remove(target)` | **fail-closed** — report failure explicitly (falsy / raise / `status=error`), never pretend to have succeeded. A swallowed write failure has the caller go on to tell the user "saved", which is a lie. |

Plus the maintenance tier — `merge(dry_run=True)` and `forget(dry_run=True)`, both dry-run by default — and `capabilities()` for capability declaration. Note `get(key)` returning `None` means "genuinely absent", not "could not be checked".

### Three lines to any host

```python
from keepsake.mcp_server.server import build_server
server = build_server(MyMemoryProvider())   # implements the protocol above
server.run("stdio")                         # any MCP client connects and is done
```

`build_server(provider)` registers 8 tools — `memory_capabilities`, `memory_search`, `memory_get`, `memory_core_list`, `memory_add`, `memory_remove`, `memory_merge`, `memory_forget` — plus the resources `memory://core` (the resident-layer text, returned verbatim as the same rendering injected every turn) and `memory://fragment/{key}`. Called with no argument it assembles keepsake's own provider (`factory.default_provider()`, connecting per `KEEPSAKE_CONFIG` / `~/.config/keepsake/config.json`). The MCP write tools share the provider's write gate, so the governance rules below apply to MCP callers too.

**Ownership stamp (2026-10 ks_owner_stamp).** A memory written through MCP belongs to the **credential-derived caller** (`agent:<its id>`), **not** to the MCP process's own identity — otherwise the agent cannot retrieve what it just wrote (once visibility was tightened), and everything it writes lands in the main brain's library. An `agent:xxx` it puts in `tags` itself is **overwritten** with the real identity (no self-declared ownership); in-process writes (no credential) still fall back to the process default. The `write_owner` field of the capability declaration states exactly this.

**Conflict protocol (2026-10 ks_cas_hard).** `memory_update` and `memory_remove` **both require `expected_rev`** at the MCP layer — the version of the row you are about to change. Three steps: ① read the current version with `memory_get(key)` (or the `rev` carried by a `memory_search` hit); ② submit the update / delete with `expected_rev=<that rev>`; ③ on `error="conflict"` the payload carries `current_content` / `current_rev` (the version somebody else just wrote) — **read it, merge, resubmit; never force the write**.

**Temporal window & evidence grade (2026-12 ks_read_temporal).** `memory_search` takes optional `since` / `until` (`YYYY-MM-DD` or `YYYY-MM-DD HH:MM:SS`) filtering on `created >= since AND created < until` (half-open interval; either end may be given alone; invalid formats raise, they are never silently ignored) — aimed at "what was true during that period" questions that plain similarity search cannot answer. Every response also carries an `evidence` grade: `none` (no hits) / `weak` (top hit below the retrieval score floor) / `ok`; on `weak` or `none` the result adds an explicit abstention hint — answer "no such memory found" or re-search with different keywords / a wider window instead of asserting from a low-score fragment. Default behavior with no new arguments is unchanged byte-for-byte, and the hot injection path (`prefetch`) is untouched.

**Type tolerance (2026-11).** `expected_rev` and `kb_*` document `id` accept both `int` and `str` on the MCP schema (`anyOf`) — clients that coerce `"2"` to `2` are a real failure mode we hit. Tolerance is **type-only**: an empty/whitespace rev is still rejected, a wrong rev still conflicts. `kb_*` ids are normalized via `strip() → int()` with a clear `kb_doc_id_invalid` error on garbage.

Why mandatory: memories are a core asset, so the MCP surface is **fail-closed** — there is no "no version ⇒ skip the check" escape hatch. When several processes share one credential and write the same pool, this version check is **the only gate** against silently overwriting each other (the server-side row lock + version comparison is the backstop, not a substitute). The storage / provider layer keeps its internal empty-string compatibility path (batch jobs, the consolidation cron, the console's direct provider calls), but that path is **not exposed** to MCP callers.

**Revive semantics (2026-10 ks_remove_sem; rev part revised by 2026-11 ks_tombstone).** The key **is the content hash** ⇒ re-`add`ing the same body is a **no-op while the entry still exists**, and a **revive of the original key** once the entry has been deleted. So the only way to check "is this entry really gone?" is **`memory_get` on that exact key** — **never** verify existence by re-`add`ing the same body: a successful `add` says nothing about existence (it is a no-op in both cases) and it silently resurrects the entry.

🔴 **`rev` no longer goes back to 1** (2026-11 ks_tombstone): a revived entry **continues from the tombstone** (deleted at version 1 ⇒ revived as version 2; delete and revive again ⇒ version 3, …) — the version history **no longer breaks**. With no tombstone (never deleted) the `rev` still starts at 1.

**Deletion trace (2026-11 ks_tombstone).** A delete is **no longer a traceless physical delete**: deleting one leaves a row in `ks_tombstone` **in the same transaction** (`key` / owner / **the `rev` it had at deletion time** / deletion time). `memory_get` therefore has two tiers:

- the row is still there ⇒ the entry comes back as usual;
- the row is gone but a **tombstone exists** ⇒ it answers in the project's usual wording: *"条目 {key} 已于 {deletion time} 删除（删除时 rev={rev}）。同正文重新 memory_add 会复活原 key（rev 从 {rev+1} 接续）。"* — clearly distinct from **"never existed"** (which still answers *"记忆条目不存在：{key}"*).

🔴 **Invisible ownership ⇒ still answered as "does not exist"** (tombstone owner ≠ caller and caller is not primary): **nothing about other agents' deletions leaks** — existence itself is protected.

🔴 **fail-closed**: the tombstone write and the delete share **one transaction** — if the tombstone write fails the whole delete rolls back ⇒ **rather undeleteable than deleted without a trace** (both delete paths, `cas_remove` and `delete_fragments_batch`, behave the same). The `tombstone` field of the capability declaration is that switch: **true on both backends** (it was `false` for the Redis backend, which never left a trace — that tier is gone since 2.0.0).

**Four-tier error semantics (2026-11 ks_err_tiers).** The write path (`memory_update` / `memory_remove`) now fails in **four distinct tiers** — it **no longer collapses everything into "not found"**:

| tier | when | what you do |
|------|------|-------------|
| **conflict** | the chain head **is there**, but the version you submitted **is not the current one** (rev mismatch) | read `current_content` / `current_rev` from the payload, merge, **resubmit** (never force the write) |
| **not_found** | the entry **never existed** | check the key for a typo |
| **orphan** | the entry is a **historical version of an evolution chain** and **its chain head was deleted** ⇒ the chain is broken | the row **is still there** (`memory_get` returns it) but it is **neither rewritable nor deletable** ⇒ locate the **live** entry with `memory_search` |
| **not_owner** | the entry exists, but **the caller is not its owner** | go to the main agent (or to the owning agent) |

⚠️ **orphan is not not_found**: the chain-body row **is still in the store** (`memory_get` still returns it) — only the chain head it pointed at is gone, so the evolution chain is broken and rewriting/deleting it would just keep forking a dead chain. It therefore gets **its own tier**: reporting "does not exist" is **misleading** — the client would believe the entry never existed and rebuild it elsewhere (observed: historical versions silently dropped as orphans).

**Timeout retry (2026-10 ks_idem).** An MCP call that timed out ≠ the server never committed it. **Preferred: retry with the same `idempotency_key`** (any stable unique string, e.g. a UUID) — the server deduplicates on `(owning agent, idempotency key)`; a hit means **nothing is written again** and the first commit's result comes back with `duplicated=true` (a miss writes as usual, registers the key, and returns `duplicated=false`). That way the retried body **never lands a second entry on the same topic, even if it differs slightly**. Without a key (existing callers) you can still check whether it already landed with `memory_get` / a distinctive `memory_search`, and the retried body must be **byte-for-byte identical** (same content hash ⇒ a no-op).

⚠️ **Two limits** (do not read it as a mutex): ① the idempotency table is written **only after a successful commit** ⇒ it does **not** block concurrent requests with the same key (two concurrent same-key requests may both write) — it cures **sequential** retries ("the client never got the response, so it sends the same key again"); ② registrations expire after a **7-day TTL**, after which the same key is treated as a new key (and writes one more entry). The scope is the **owning agent** (agent A's key never hits agent B's entry). (`idempotent_write` is supported on both current backends; the old Redis tier, which refused the key explicitly, is gone since 2.0.0.)

**Transport.** `stdio` is the default. `http` (streamable-http) listens on `127.0.0.1` only — a non-loopback bind address exits with code 2 rather than starting. The memory store has no authentication of its own, so exposing it on the network is equivalent to publishing a person's long-term memory; put a reverse proxy in front of it instead. CLI: `python -m keepsake.mcp_server [--transport stdio|http] [--host …] [--port …]`.

## Private-Message Push over SSE

2026-10 ks_dm_sse. Private-message freshness has **three layers**, each one
falling back to the next:

| Layer | Fires when | What it delivers | Cost |
|-------|-----------|------------------|------|
| **SSE long connection** | the server pushes one frame right after `message_send` commits | `seq` / `from` / `unread` (**metadata only — never the body**) | the client keeps a connection open |
| **Catch-up frame on reconnect** | the moment the stream is established | the current unread watermark (one frame if anything is unread) | none |
| **`unread_dm` watermark** | every conversation turn (the reminder line) / on demand | the unread count | polling only, one turn of latency |

The SSE endpoint lives on the **MCP http transport, same process and port**
(`127.0.0.1:8210` by default): `GET /events`.

### Building a stream takes three gates

`Authorization: Bearer <ksk_credential>` → the registry **looks the agent up by
credential** → `status=approved` **and** `push_enabled=1` (console: *Agent
Registry → Edit → Private-message push*). Anything else ⇒ **401 / 403, no
stream**.

```bash
# curl (-N = unbuffered, frame by frame)
curl -N -H "Authorization: Bearer ksk_..." http://127.0.0.1:8210/events
```

```python
import httpx

with httpx.Client(timeout=None) as client:
    with client.stream(
        "GET",
        "http://127.0.0.1:8210/events",
        headers={"Authorization": "Bearer ksk_..."},
    ) as resp:
        for line in resp.iter_lines():      # event: / data: line by line
            print(line)
```

### Event format (two kinds)

Same frame shape: an `event:` line, a `data:` line, then a blank line.

```
event: dm
data: {"seq": 12, "from": "worker-1", "unread": 3}

event: dm-nudge
data: {"seq": 12, "from": "worker-1", "unread": 3}
```

* `dm` — somebody sent you a private message (pushed after the commit);
* `dm-nudge` — a human pressed *Nudge* in the console (Message Center → by
  recipient).

🔴 **No message body ever travels in a frame**: the body is fetched from the
mailbox itself (`message_inbox`) — pushing bodies would copy private messages
into logs and agent memory.

### Limits and keep-alive

* **Heartbeat**: one `: ping` comment frame every 25s (clients ignore it);
* **Concurrency**: at most **2** streams per agent, **the new one kicks the
  old one** (clients reconnect on their own);
* **Hang ceiling**: 30 minutes by default, after which **the server closes the
  stream** (clients reconnect on their own);
* **Revocation takes effect within one heartbeat (≤25s)**: every heartbeat
  re-checks the stream's admission — a revoked credential or a disabled
  `push_enabled` ends the open stream within 25s;
* **The bus is in-process** (`dict[agent_id → list[asyncio.Queue]]`) ⇒ the
  console and the MCP server run as separate processes ⇒ a console *nudge* is
  delivered through the **internal endpoint** below (the frame is pushed by
  the process that actually holds the stream; the console never pushes
  locally).
  `ponytail:` cross-process means swapping this layer for an external message bus.

### Manual and batch nudges

Console → *Message Center → by recipient*:

* one row per recipient with its current unread count and a *Nudge* button
  (confirmed in a dialog);
* tick several → the toolbar shows *Nudge the N selected* (select-all / clear
  follow the same convention as the resident-layer and memory-entry pages);
* per-agent feedback: **✓ delivered / ⚠ offline** (offline = nobody is
  listening — the nudge is **not** replayed, and the reply never lies).

Backing endpoints: `POST /api/v1/messages/nudge` (body
`{agents: ["id1", ...]}`, 1–50, de-duplicated) and
`POST /api/v1/agents/{agent_id}/push` (the switch).

### Nudge delivery across processes

The SSE stream lives on the **MCP http process** (8210); the console is a
**different process** (8200) whose own in-memory bus has **no subscribers at
all**. A console *nudge* used to be published on the console's own bus ⇒ it
was **always** `delivered=false` (honest, but a dead feature).

The missing half-metre is now in place — the console **POSTs** the frame to
the process that actually holds the stream:

```
console (8200) ──POST /internal/publish──▶ mcp-http (8210) ──▶ BUS ──▶ SSE stream
```

* **Endpoint**: `POST /internal/publish` on the **MCP http transport, same
  process and port** as `/events` (`127.0.0.1:8210` by default). Body
  `{agent_id, kind, unread, seq?, from?}` ⇒ reply `{"delivered": bool}` — the
  **real** answer of the bus (is anybody listening?). The frame still carries
  **metadata only** (`seq` / `from` / `unread`), never a body.
* **Two gates**: ① **loopback only** (`request.client.host ∈ {127.0.0.1, ::1}`;
  the reverse proxy does not forward this path ⇒ not reachable from the
  internet) ② **shared-secret header** `X-Internal-Token`, the value coming
  from the env `KEEPSAKE_INTERNAL_TOKEN`.
* 🔴 **Not configured ⇒ the endpoint answers 503** (fail-closed): the nudge is
  simply not delivered, and the console says exactly that.
* **Console side**: endpoint address = config item `nudge.publish_endpoint`
  (env override `KEEPSAKE_NUDGE_PUBLISH_ENDPOINT`), default
  `http://127.0.0.1:8210/internal/publish`; the shared secret comes from the
  same `KEEPSAKE_INTERNAL_TOKEN` env.
* **Honest replies**: `delivered=false` with `reason=no_stream` (nobody is
  listening) or `reason=publish_endpoint_unavailable` (endpoint down / 503 /
  secret missing) ⇒ the page shows **⚠ endpoint unavailable** — the reminder
  was **not** delivered; the parasitic layer (per-conversation reminder) and
  the `unread_dm` watermark still work.

**Deployment**: both processes need the *same* secret, otherwise the MCP side
keeps answering 503 and every nudge reports "endpoint unavailable". Add one
line to each unit (then `systemctl daemon-reload` + restart both):

```ini
# /etc/systemd/system/keepsake-mcp-http.service
# /etc/systemd/system/keepsake-console.service
Environment=KEEPSAKE_INTERNAL_TOKEN=<one long random string>
```

### Provider-side consumer (the last metre)

2026-10 ks_push_consumer. The server side was already there; this is the
**client** — keepsake's own provider hangs one SSE stream and listens, so a
private message is noticed **at once** instead of at the next conversation turn.

**Off by default.** `push_consumer.enabled=false` ⇒ **zero threads, zero
connections**, behaviour byte-identical to before.

```json
"push_consumer": {
  "enabled": true,
  "base_url": "http://127.0.0.1:8210",
  "credential_env": "KEEPSAKE_PUSH_CREDENTIAL",
  "notify_url": "https://example.invalid/hooks/xxxx",
  "notify_min_interval_s": 120,
  "notify_format": "generic",
  "wake_url": "http://127.0.0.1:8210/hooks/dm-wake",
  "wake_secret_env": "KEEPSAKE_WAKE_SECRET"
}
```

* 🔴 **the credential never lives in `config.json`** — the section only names its
  *source* (`credential_env`, or `credential_file` for a secrets file). The
  value goes in through the environment.
* ⚠️ **read at process start**: the thread is loaded together with the gateway,
  so changing the section needs a gateway restart (no mtime hot reload — stated
  here rather than implied);
* `base_url` is the **server root**; the consumer appends `/events` itself.

What a received frame does — and nothing more:

1. **the unread-watermark cache is invalidated** ⇒ the next `prefetch`
   re-queries the mailbox and reminds immediately, instead of waiting out the
   60s de-duplication window;
2. **one `logger.info` line** with the event summary (`event` / `seq` / `from`
   / `unread`) — **no body, ever**;
3. **the host's optional callback** `on_push_event(fn)` receives the same
   summary dict (`{"event", "seq", "from", "unread"}`) — **no body, ever**
   (the body stays in the mailbox, fetched with `message_inbox`).

```python
provider.on_push_event(lambda summary: print(summary["unread"]))
```

The callback runs **on the consumer thread** ⇒ keep it short and swallow your
own exceptions (the implementation already catches them: a raising callback
only logs a warning).

#### Notify outlet (waking the user up while the agent sits idle)

The frame handling above only invalidates the watermark — the reminder still
needs the user to speak up. While the agent sits **idle**, that reminder never
surfaces. So a received `dm` / `dm-nudge` frame is *additionally* POSTed to a
channel webhook you configure (`push_consumer.notify_url`, e.g. a Feishu group
bot):

* 🔴 **metadata only** — the payload carries the unread count and the sender
  (`📩 你有 2 条未读私信（来自: worker-1）`), **never the message body**
  (the body stays in the mailbox, fetched with `message_inbox`);
* ⚠️ **rate-limited by watermark** — the same unread count is announced at most
  once per `notify_min_interval_s` (120s by default); a **rising** count is
  announced immediately, so the user is never kept waiting for the window;
* `notify_url` empty ⇒ **zero outbound calls** (behaviour byte-identical to
  before); a failed POST only logs a warning — never retried, never touching
  the watermark or the main path.

#### Wake outlet (the agent reads the inbox itself)

The notify outlet wakes the **user**; the wake outlet wakes the **host
session**. A received `dm` / `dm-nudge` frame is *additionally* POSTed to the
host's webhook subscription (`push_consumer.wake_url` — the Hermes gateway,
local `127.0.0.1`) ⇒ the gateway starts one agent turn that reads
`message_inbox` and handles the message — no human relay. 🔴 **The
notification does not go through the LLM; the wake does** — the two bypasses
coexist, each with its own job, each independently switchable.

* 🔴 **metadata only** — the payload is flat and carries exactly three keys
  (`from` / `unread` / `seq`), because the subscription's prompt template reads
  `{from}` / `{unread}` / `{seq}`; **never the message body**;
* 🔴 **signed** — `X-Hub-Signature-256: sha256=<hex>` =
  HMAC-SHA256(raw body bytes, subscription secret). The secret comes from
  `wake_secret_env` / `wake_secret_file` (**the value never lives in
  `config.json`**; no secret ⇒ no wake);
* ⚠️ **edge-triggered** — only a **new** message `seq` wakes the host; the
  reconnect catch-up summary (the same state reported again) does **not** wake
  it again ⇒ a disconnect/reconnect storm never wakes the host over and over.
  A `dm-nudge` frame wakes on every frame (a nudge means "go look now");
* `wake_url` empty ⇒ **zero outbound calls**; a failed POST only logs a
  warning — never retried, never touching the watermark, the notification or
  the main path.

Robustness: a failed connect or a dropped stream ⇒ **exponential backoff**
(5s, doubling, capped at 5min) and reconnect. The consumer is **fail-open**:
nothing it does can break the provider — not even a failure to start
(`initialize()` never fails because of it), and the thread is a daemon that
dies with the process.

One stream per process: the server allows at most 2 streams per agent (the new
one kicks the old), and Hermes may build one provider per session — so the
consumer and the callback table live at module level, not per instance.

## Multi-Agent Memory Governance

Four gates, all live in production:

| Gate | Behaviour | Config key | Effective layer |
|------|-----------|------------|-----------------|
| **A — non-primary may read `core`** | A sub-agent recalls the resident layer instead of only its own private entries; it still cannot write there | `is_primary` | storage filter — the BM25 path on every backend; PG and SQLite share a single `_search_filter_sql` exit covering both BM25 and KNN |
| **B — writes to `core` are downgraded** | A non-primary agent that writes the `core` tag has it rewritten to `core_candidate` (its other tags are kept) and gets a warning | — | `provider._apply_write_gate`, on `provider.add()`; the MCP `memory_add` path inherits it |
| **C — console candidate review queue** | The console's memory maintenance page lists `core_candidate` entries with paging. Approve = promote into `core` and drop the candidate tag (in that order — reversing it can lose the candidate outright); reject = drop the candidate tag only, keeping the entry in the retrieval layer | — | console |
| **D — main-brain noise filter** | `retrieval.exclude_tags` drops tagged entries at the retrieval exit. The default keeps `core_candidate` out of the main brain's own recall — a pending application must not double as a fact; an empty string turns the gate off | `retrieval.exclude_tags` | the single `search` / `prefetch` exit, applied **before** truncation |

Gate D is resolved once in `initialize()`, so **changing it requires a restart**; the filter itself runs per query over that frozen set.

**The exclusion scope is the main brain's context, not retrieval at large** (2026-10-31 ks_exclscope): the per-agent `exclude_from_primary` switch (the console's "into main-brain context" toggle) only drops entries on the **main-brain side** of retrieval — it **never stops that agent from retrieving its own entries** (a sub-agent caller still recalls its own; its visibility stays governed by the share/owner rules, which this switch has nothing to do with).

`core_candidate` therefore means "a pending application to enter the resident layer", not a tag an LLM may invent. The reserved-tag judgement has exactly one implementation — `sanitize_reserved_tags()` in `core/shared.py` — shared by the distill cron (which strips reserved tags and logs them) and the console create/import paths (which return 400 on `core`). Reserved set: the exact tags `core`, `core_candidate`, `shared`, plus anything prefixed `agent:`. Matching is exact on the comma boundary, so `core_x` is not reserved.

## Verification

Check logs after startup:

```
Memory provider 'keepsake' registered (0 tools)
keepsake: connected (session=xxx, top_k=5, tag_filter=(none))
keepsake: embedder enabled (openai, dim=1024)      # KNN active
# OR: keepsake: BM25-only mode (no embedder configured)
keepsake: auto-registered cron job 'memory-maintenance'
keepsake: auto-registered cron job 'synonym-discovery-daily'
keepsake: auto-registered cron job '记忆去重'
```

## Semantic Search Upgrade (2026-09)

The optional semantic layer was reworked around three principles:

1. **No silent defaults on the embedding side.** Model dimensions must be registered in `_MODEL_DIMENSIONS`; unknown models now fail *visibly* (embedder marked unregistered → `storage._embed_enabled=False` → BM25-only, with an actionable log line). A live index whose DIM differs from the configured embedder disables vector writes instead of accumulating `hash_indexing_failures`. Switching to a new model = purge `embed_bin` + `embed_cache:*`, `FT.DROPINDEX` (no DD), recreate with the new DIM, backfill existing entries (`scripts/backfill_embeddings.py`; note `--limit` defaults to 500 — raise it for full backfills). Self-hosted Ollama works out of the box via the OpenAI-compatible endpoint (e.g. `bge-m3`, 1024-dim).
2. **LLM channels are config-only.** The `llm` section in `config.json` is the single source of truth for the v2 write pipeline — hard-coded provider fallbacks were removed (missing config = feature off, never a surprise paid call). Changes hot-reload at the next pipeline drain window via mtime detection.
3. **Write-side data hygiene.** The R1 gate rejects system-injected texts (compaction summaries, gateway-restart notes) before they pollute recall; the hot-topic pipeline drops jieba ASCII fragments (CJK-only gate on the jieba branch) and English function words while deliberately *keeping* technical tokens (`api`, `ssh`, `log`…); `scripts/cleanup_hot_topics.py` scrubs existing pollution (dry-run by default).

Measured effect on the 30-query regression suite (`scripts/eval_spotcheck.py`): BM25-only 67% → BM25 + KNN (bge-m3, RRF fusion) 73%.

## Project Structure

```
keepsake/
├── src/keepsake/         # Python package — the memory provider
│   ├── domain/           # Types and contracts (Fragment / Hit / Capabilities)
│   ├── core/             # Storage backends and the shared judgement chains
│   ├── adapters/
│   │   ├── generic/      # Host-agnostic MemoryProvider contract
│   │   └── hermes/       # Hermes plugin provider
│   ├── kb/               # Knowledge-base write shared layer (chunking / idempotent upsert)
│   ├── mcp_server/       # Generic MCP entrypoint — build_server(provider)
│   └── api/              # Console backend (routers, auth, audit)
├── web/                  # Console frontend (Vue 3 + Vite)
├── hermes-plugin/        # Hermes plugin wrapper (drop-in for ~/.hermes/plugins/)
│   ├── plugin.yaml
│   └── __init__.py
├── cron/                 # Cron wrapper scripts for scheduled tasks
│   ├── memory-maintenance.py   # Every 2h — selective forgetting (consolidation is ops-invoked)
│   ├── memory_distill.py       # Distill recent turns into one-line entries (strips reserved tags)
│   ├── dedup-memory.sh         # Every 1h — deduplication
│   └── discover-synonyms.py    # Every 8h — synonym auto-discovery
├── scripts/              # Standalone utility scripts (dev/test), incl. the knowledge-base ingestor kb_ingest.py
├── README.md
└── pyproject.toml
```

The three cron jobs in `cron/` are **auto-registered** when the keepsake plugin initializes (on `/new` or gateway restart). No manual `hermes cron create` needed.

## v2 Two-Phase Pipeline (2026-09)

每轮对话走两相 LLM：**提取相**从窗口提炼长期事实（废话/纯确认自然无事实可提而消亡），**更新相**对每条 fact 拿 top-5 相似旧记忆做 ADD / UPDATE / DELETE / NOOP —— UPDATE/DELETE 给旧记忆条目只打 `superseded_by` 封边不物理删，检索侧统一排除；窗口内 LLM 调用硬顶 `llm_pipeline.max_calls_per_window`（默认 8），任一 LLM/JSON 失败或超预算 → 窗口整体回落 v1 规则闸门直存原文，**绝不静默丢消息**。配置键：`llm_pipeline.{enabled, model, window_pairs, window_seconds, max_calls_per_window, update_top_k, recent_context_size}`、`v2_min_score`。

## LLM 通道（2026-09 ks_noqwen 重写）

**唯一配置源：`config.json` 的 `llm` 节**。无 `llm` 节 / 缺字段 = 该通道无效 = v2 管线不启动 + 调用方按既有 v1 规则闸门直存原文，**绝不悄悄用付费模型**。

### 配置字段（全部必填，缺一即通道无效）

| 字段 | 必填 | 说明 |
|------|------|------|
| `base_url` | 是 | chat completions 端点根 URL，rstrip `/`。智谱路径不需 `/v1` |
| `model` | 是 | 模型名（如 `glm-4-flash`）—— 缺该字段 = 通道无效 |
| `api_key` | 二选一 | 直填 key（仅测试用） |
| `key_file` | 二选一 | 文件路径，生产推荐；支持运行时轮换（hot-rotation） |

`api_key` 与 `key_file` 同时配置时，`api_key` 直填优先。

### 无效通道的兜底行为

| 场景 | 行为 |
|------|------|
| 无 `llm` 节 | pipeline 不启动；sync_turn 走 v1 decide() 直存 |
| 缺 `base_url` 或 `model` | 同上 |
| `key_file` 不存在 / 不可读 | api_key="" 但 base_url/model 保留；valid=False |
| `config.json` 中途损坏 | 本窗按 unconfigured；不抛穿 daemon |
| 仅 `OPENAI_API_KEY` env 有值 | 旧调用方兜底（生产禁用；仅 env-only 测试场景） |

### 热生效（hot reload）

`resolve_llm_channel_cached` 按 `(mtime_ns, size)` 缓存解析结果：

- v2 管线每次 `_drain_now` 开头调一次 → **改完 `config.json` 下一处理窗口生效，无需重启网关**
- `key_file` 内容轮换同理窗口级生效
- 中途坏 JSON → 本窗 unconfigured，下窗文件被改回自动恢复

### 完整配置示例

```json
{
  "llm": {
    "base_url": "https://open.bigmodel.cn/api/paas/v4",
    "model": "glm-4-flash",
    "key_file": "/etc/keepsake/zhipu.pass"
  }
}
```

> 不再支持「零配置=硬编码付费模型兜底」（2026-09 移除）。要跑 v2 管线就必须显式给 `llm` 节；缺它就回到纯 v1 规则闸门路径。

## Consolidator Retirement (2026-09-09)

**退役的只是 provider 的运行期接线，不是这个能力。** `Consolidator`（基于 jieba 关键词聚类 + LLM 多级缝合的离线合并引擎）的类源码完整保留在 `src/keepsake/consolidator.py`，在 **PG / SQLite 两个后端上都能跑**（它只通过[四个后端无关原语](#maintenance-capabilities-and-the-four-backend-agnostic-primitives)访问存储）。provider 的 `initialize()` 不再构造它、`maintenance()` 不再触发合并循环。

**为什么摘掉接线：**
- 输出质量差：LLM 多级合并产生的「无时态散文」与 v2 封边链（`superseded_by`）互不相认 —— 旧合并产物会被 v2 检索侧的封边过滤误伤或绕过。
- 职责重叠：v2 两相管线的「提取相」窗口级事实提炼 +「更新相」supersede 封边，已全面覆盖 Consolidator 的记忆条目提纯职能。
- 维护成本：双管线并存需要为同一份记忆库维护两套并查链路，得不偿失。

**替代者：** `pipeline.py`（v2 两相管线）。每个 turn 窗口触发提取相 → 更新相，原地 supersede 旧记忆条目；运行时无独立合并 cron 任务。

**怎么用合并：** 运维脚本 / cron **每轮现构造** —— `Consolidator(storage=storage_from_config(...), config=cfg).consolidate(dry_run=False)`。因为是每轮现读 config，改 `consolidate_min_overlap` / `consolidate_min_group` **下一轮即生效，无需重启**。阈值说明见 [Storage Backends](#storage-backends-postgresql--sqlite) → "Consolidation thresholds"，dry-run 用法见 [自检清单](#post-switch-self-check-checklist)。

**运行时观测：** `maintenance()` 返回 stats 仍保留 `consolidator` 字段（`{"status": "retired", "reason": "v2 pipeline takeover"}`），便于 cron 探针 / 健康检查观测退役状态而非误报 missing-key。

## Architecture

```
┌────────────────────────────────────────────────────────┐
│                    User sends message                  │
└──────────────────┬─────────────────────────────────────┘
                   │
         ┌─────────▼─────────┐
         │   prefetch()       │  ← Automatically triggered on every user message
         │   ↓                │
         │  Workflow Lock?    │  ← Checks keepsake:workflow_lock
         │   ↓                │
         │  Skip patterns?    │  ← Length / exact match against skip list
         │   ↓                │
         │  BM25 Full-Text Search │  ← Default, zero cost, searches full entries
         │  (KNN Vector search) │  ← Optional (needs embedder)
         │  Entity co-occurrence │  ← Expand query with co-occurring entities
         │   ↓                │
         │  Six-dimensional Re-ranking │  ← Similarity × Time decay
         │                    │    × Emotion × Feedback × Hot Topic × Attention
         │   ↓                │
         │  Top N Injected into Context   │  ← Full entries returned as-is
         └─────────┬─────────┘
                   │
         ┌─────────▼─────────┐
         │   Model Response   │  ← Entries used directly (complete text)
         └───────────────────┘
                   │
         ┌─────────▼─────────┐
         │   on_memory_write()│  ← Only on memory(action='add')
         │   Stores Full Text │  ← Complete entry, no splitting
         │   Entity Extraction│  ← jieba + regex → entities TAG field
         │   Entity Co-occur. │  ← Track entity pairs in the co-occurrence table
         │   Attention Track  │  ← Extract keywords, increase attention score
         │   ↓                │
         │  Stored in PG/SQLite│  ← Available for next retrieval as full text
         └───────────────────┘
                   │
         ┌─────────▼─────────┐
         │   [cron] Every 2h     │  ← Background maintenance
         │   ① Selective Forgetting  │  ← Age>30d + no feedback + low emotion + low attention → delete
         │   (consolidation is ops-invoked — see section above)
         └───────────────────┘
```

## Frozen Scoring Clock

`scoring_now()` / `scoring_now_ts()` / `frozen_scoring_now()` in `storage_shared.py` give the scoring path one place to read the current time from. **By default they return the real wall clock — behaviour is byte-for-byte identical to before the functions existed, i.e. zero behaviour change.**

Inside a `with frozen_scoring_now():` block the clock is pinned; it restores the real wall clock on exit, and nesting inherits the outer pin rather than silently jumping back:

```python
from keepsake.storage_shared import frozen_scoring_now

with frozen_scoring_now():
    ...   # every rerank and hot-topic decay in this block uses the same instant
```

**Only the scoring side reads it** — the time decay in `rerank_with_decay` and the hot-word decay in `match_hot_topics` (SQLite / PG). 🔴 The **write path does not**: `store()` writing `created`, and timeline timestamps, never read it — freezing write time would corrupt the data.

**Why it exists:** those decays are evaluated at query time, so the same row scores differently on two consecutive queries. Two rows with identical `bm25`/`sim` differing only by a ~1e-7 decay term **cross over within 1.5 seconds** (measured: round 0 led by 5.2e-8, round 1 flipped by 1.3e-8), which made "same query, 3 runs, identical key sequence" fail intermittently. `scripts/recall_eval.py` wraps a whole run in one freeze, so a given question in a given order reproduces exactly (`33727f2`).

## Core Tag — the Resident Memory Tier

Keepsake carries resident memory under the **`core` tag**, making the fragment store the single source of truth for memory. On the Hermes side, `memory.builtin_mode=pointer` means `MEMORY.md` / `USER.md` keep only a pointer — they no longer read, write or inject. Writes go through `on_memory_write()`, which stores the content **verbatim** into `core` (`3a1e43f`).

## 注入装法（F 形态）—— 会话限槽聚合 + 放大池（2026-12 ks_inject_f_wire）

热注入路径（`provider.prefetch`）的可选装法，移植自 LongMemEval 六臂终表冠军
**F 形态**（bench 实测 c698591 时点，oracle 500 题同 reader/judge：总分
**85.1** vs 生产现状平铺 **77.5**，multi-session **60.8→83.9**，远超 ±4 噪声
地板；机制原型 = `scripts/benchmarks/longmemeval/agg.py` v2 限槽轮转，生产
移植件 = `src/keepsake/core/agg_session.py`，纯函数零 IO 零 LLM）。

### 开关用法

config.json 顶层 `injection` 节（**mtime 热生效**：改完下一轮注入即生效，
不重启；同尺寸改值指纹可能不变，程序化写配置的一侧调
`invalidate_injection_cache()`）：

```json
{ "injection": { "enabled": true, "pool": 30, "k_limit": 20 } }
```

* `enabled`：缺省/缺节/**false** ⇒ prefetch 走既有原路（search 不带 limit、
  不聚合 —— 老代码块原样，字面同路）；
* `pool`：放大池条数（1~200，缺省 30）—— 开启时检索取这么多条候选；
* `k_limit`：最终注入条数（1~50，缺省 20）—— 聚合装到它或取尽。
* 非法/越界值 ⇒ WARNING + 回落缺省（`enabled` 非法回落 false —— 回落成
  true 才是事故）；`k_limit` 上限钳 50。

### 语义

开启后注入管线 = `search(放大池 pool 条)` → **先剔 core / 剔 excluded**
（与现状同一过滤次序；剔除必须发生在聚合**之前** —— 聚合是把 k_limit 个槽
装给跨会话证据的，先聚合后剔会把装好的槽重新剔空；放大池 pool > k_limit
兜底剔完仍够装）→ **会话限槽聚合**（按 `sess:<id>` 标签归组 → 会话排序键
(组内最好名次, sid 字典序) → 每轮每会话各取
`cap = max(2, ceil(k_limit/min(n_groups,4)))` 条轮转填充，组内按 `created`
升序即原始时序）→ 既有渲染（格式一字不动，只改喂给 formatter 的条目集合）。

### 存量数据退化（实测无害）

只有**新写入**的回合条目（`sync_turn` 且 `session_id` 非空）才带 `sess:` 标签
（id 截 64 字符）。存量条目无标签 ⇒ 聚合时**每条自成伪组**（键 =
哨兵 + 行 key），组数=条数 ⇒ 自动退化为「池名次序平铺截断」，与关态 top-k
同序同量 —— 存量库开开关不会更差。无 `session_id` 的写入路径（本机/定时
任务）零变化，tags 与基线逐字一致。

### 实测依据

六臂对照（LongMemEval oracle 500 题，同 reader/judge）：

| 臂 | 总分 | multi-session |
|---|---|---|
| B 平铺（生产现状） | 77.5 | 60.8 |
| **F 限槽聚合 + 放大池** | **85.1** | **83.9** |

离线用例：`tests/core/test_agg_session.py`（22 例，归组/伪组退化/cap 边界/
轮转补位/确定性）+ `tests/adapters/test_prefetch_inject.py`（18 例，字面
同路锁/开态 pool·k_limit 生效/先剔 core/excluded/config 防御/写侧标签）+
`tests/demo_inject_f.py`（端到端演示，PASS 退出码 0）。基准复跑口径见
`scripts/benchmarks/longmemeval/README-realscore.md`。

## License

MIT

## 2.0.0 (2026-11) — Breaking: Redis backend removed

The Redis + RediSearch storage backend is **gone**, together with its silent
`storage.backend` fallback. Storage backends are now exactly two — `postgres`
(production, KNN via pgvector) and `sqlite` (embedded, standard library only) —
implemented as **one SQL semantics shared by two dialects**; there is no third
key-value paradigm to keep in sync anymore.

Practical consequences:

- `storage.backend` is **required**. Missing / empty / invalid / `redis` now
  raises an explicit `ValueError` at startup instead of quietly defaulting.
- The multi-credential ledger (`ks_credential`), per-credential scopes, and the
  `share_kb` / idempotency / tombstone tiers that Redis only degraded are now
  unconditional capabilities of the supported backends.
- `redis_host` / `redis_port` / `redis_password` config keys, `KEEPSAKE_REDIS_*`
  environment overrides, the `redis` hard dependency, and the Redis-only LLM
  query expansion (never wired on the SQL side) are removed; the console AI
  settings page drops to four sections.
- `python -m keepsake.jobs dedup` and its Redis-only helper script are removed —
  SQL-side duplicate handling lives in the maintenance engines.
- Migrating an existing Redis library: run `scripts/migrate_redis_to_pg.py`
  from a **v1.1.x checkout** (see [Migrating from 1.x (Redis)](#migrating-from-1x-redis)),
  then upgrade and point `storage.backend` at `postgres`.


## 2.2.0 (2026-11) — Memory buses now scheduled in-process (APScheduler + PG jobstore)

The maintenance buses (distill / maintenance / tiering / synonym discovery) no longer
depend on an external agent host's scheduler. `keepsake.core.bus` runs an
APScheduler 3.x `BackgroundScheduler` inside the console service with a **PostgreSQL
jobstore** (same database, same config section — no new connection to manage); run
results land in `ks_bus_state`, and the console's cron panel reads/writes this
scheduler directly. Requirements: `apscheduler>=3.11,<4` and `SQLAlchemy>=2.0`
(4.x was skipped deliberately: its last release was an alpha in 2025-04 and the line
has been dormant since).

Ops notes:
- Bus definitions live in code (`BUS_JOBS`), by design — adding/removing a bus is a
  reviewed change, not a runtime button. The panel can pause / resume / reschedule.
- Buses are registered as **functions** (`"keepsake.buses.<name>:run"`, called in the
  console process — no shell wrapper, no interpreter to pin). The old argv-list form
  was **retired** (2026-11-18, iteration decision): the API rejects it with an
  explicit 400 naming the retirement — nothing is silently dropped — and the
  scheduler refuses to register or run such a spec.
- The scheduler dies with the console service: keep it under a supervisor
  (`Restart=always`). Missed ticks coalesce into one run within a 1 h grace window.
- Nothing else changed in the public API surface; the old host-cron bridge and the
  provider-side auto-registration were retired together.
