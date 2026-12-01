# Architecture

A news search engine for AI agents. It discovers articles from RSS/Atom feeds, enriches them with a polite page fetch, stores them in Postgres as the single source of truth and serving store, and answers queries with hybrid (lexical and semantic) retrieval and transparent re-ranking.

Each design choice points to its entry in [decision-log.md](decision-log.md) (`D1` to `D25`).

## Components

Three containers built from one image: `postgres`, `worker`, `api`.

```mermaid
flowchart LR
    subgraph config["config/ (git)"]
        SY[sources.yaml<br/>publishers, feeds, article_hosts,<br/>policies, trust_weight]
    end

    subgraph worker["worker container"]
        POLL[Feed poller<br/>conditional GET]
        NORM[Normalizer<br/>URL key, language, dates,<br/>Pydantic contract]
        FETCH[Page fetcher<br/>robots.txt, TDM, per-host spacing]
        EXTR[Extractor<br/>trafilatura, JSON-LD, canonical]
        EMB1[Embedder<br/>multilingual-e5-small]
    end

    subgraph pg["postgres container (pgvector)"]
        SRC[(sources, hosts)]
        ART[(articles, article_urls)]
        VEC[(article_embeddings_e5s)]
        JOBS[(fetch_jobs)]
        OPS[(feed_polls, rejected_items,<br/>query_log)]
    end

    RAW[/raw archive<br/>content-addressed, 30 days/]

    subgraph api["api container"]
        SEARCH[FastAPI<br/>/search /articles /sources /stats /health]
        EMB2[Embedder<br/>same pinned model]
    end

    AGENT((AI agent))

    SY -->|validated, synced at startup| SRC
    POLL --> RAW
    POLL --> NORM
    NORM -->|stage 1 upsert| ART
    NORM --> EMB1 --> VEC
    NORM -->|enqueue if policy allows| JOBS
    JOBS -->|claim, SKIP LOCKED| FETCH
    FETCH --> RAW
    FETCH --> EXTR
    EXTR -->|stage 2 upsert| ART
    NORM -. bad data .-> OPS
    AGENT --> SEARCH
    SEARCH --> EMB2
    SEARCH --> ART
    SEARCH --> VEC
    SEARCH --> OPS
```

## Ingestion in two stages (D9, D11, D12)

An article is searchable as soon as its feed item is seen. The page fetch adds body text and the canonical URL later. Each stage writes only the columns it owns, guarded by a version taken from the source.

```mermaid
sequenceDiagram
    participant F as Feed
    participant W as Worker
    participant DB as Postgres
    participant P as Publisher page

    W->>F: GET feed (If-None-Match / If-Modified-Since)
    F-->>W: 200 items (or 304, counted in feed_polls)
    W->>W: normalize URL, uuid5 key, detect language, validate
    W->>DB: stage 1 upsert (title, summary, feed_version), tsvector, embedding
    Note over DB: searchable now (indexed_at)
    W->>DB: enqueue fetch_job, or set body_status = blocked reason
    W->>DB: claim job where host.next_allowed_at <= now (SKIP LOCKED)
    W->>P: GET article (robots.txt and TDM checked, spaced per host)
    P-->>W: HTML
    W->>W: extract body, JSON-LD dates, canonical URL
    W->>DB: stage 2 upsert (body, canonical, page_version), add aliases
    Note over DB: canonical already known? set duplicate_of
```

**Write rule:** a stage's columns are overwritten only if the incoming version is strictly greater and the content hash differs. Replays do nothing, older records never overwrite newer ones, and two feeds carrying the same article don't make it flip between versions (D12).

## Data model (D11 to D15)

```mermaid
erDiagram
    sources ||--o{ articles : publishes
    articles ||--o{ article_urls : "known as"
    articles ||--o| article_embeddings_e5s : "embedded as"
    articles ||--o{ fetch_jobs : "fetched by"
    sources ||--o{ feed_polls : "polled as"
    hosts ||--o{ fetch_jobs : "spaces"

    articles {
        uuid article_id PK "uuid5(normalized URL)"
        text source_id FK
        text title "feed-owned"
        text summary "feed-owned"
        timestamptz feed_version
        text body "page-owned, purged after 30 days"
        text canonical_url "page-owned"
        timestamptz page_version
        timestamptz published_at "derived, plus published_at_source"
        text language "derived, plus language_source"
        regconfig ts_config
        tsvector tsv "title A, summary B, body C"
        text body_status
        uuid duplicate_of
        text ingest_channel "rss or ccnews"
        timestamptz discovered_at
        timestamptz indexed_at
        timestamptz body_indexed_at
        int normalizer_version
    }
    article_urls {
        text normalized_url PK
        uuid article_id FK
    }
    fetch_jobs {
        uuid article_id FK
        text host FK
        text state
        int attempts
        timestamptz enqueued_at
        timestamptz claimed_at
        timestamptz next_attempt_at
    }
    hosts {
        text host PK
        timestamptz next_allowed_at
        int crawl_delay
    }
```

Source of truth is the `articles` table. The `tsvector` and embedding tables are derived and rebuildable. Raw payloads (30 days) allow re-normalizing after a parser fix. A new embedding model is filled into its own table and switched over in config (D15).

## Query path (D17 to D20, D22)

```mermaid
flowchart TD
    Q[GET /search<br/>q, lang, sources, from, to, freshness, limit, offset, explain]
    OP[Strip operators site: lang: after: before:<br/>explicit params win]
    LEX[Lexical top 100<br/>websearch_to_tsquery per dictionary<br/>filters inside WHERE]
    SEM[Semantic top 100<br/>e5 query embedding, HNSW<br/>iterative scan, filters inside WHERE]
    RRF[RRF fusion<br/>1 / 60 + rank]
    RR[Re-rank<br/>x recency_factor freshness level<br/>x trust_factor 0.9 to 1.0]
    COL[Collapse near-duplicates<br/>cosine >= 0.92 or same title<br/>also_reported_by]
    CAP[Max 3 per publisher per page]
    OUT[Response<br/>applied params, index_as_of, candidate counts,<br/>results with matched_in, explain]
    LOG[(query_log, 30 days)]

    Q --> OP --> LEX & SEM --> RRF --> RR --> COL --> CAP --> OUT
    OUT --> LOG
```

Only the title, link, metadata and the feed summary cut to 300 characters are returned. Body text is used for matching only (D6).

## Observability and evaluation (D8, D23, D24)

- **`/stats`:**
  - freshness percentiles in 15-minute buckets, globally and per source, split into delay we control and delay we don't;
  - staleness per source;
  - body coverage by source, language and reason;
  - queue depth;
  - rejections by reason;
  - language conflicts.
- **Evaluation harness:**
  - about 12 queries labelled by the author, frozen with `as_of`;
  - nDCG@10, P@5 and recall@10 for lexical, semantic, hybrid, and hybrid without body text;
  - label-free metrics (duplicate rate, publisher concentration, age of results, latency).

## Stack

Python 3.12 managed with `uv`, FastAPI, `httpx`, `feedparser`, `trafilatura`, `lingua`, `sentence-transformers` (CPU), `psycopg` 3, Pydantic v2, `pytest`. Postgres 16 with pgvector 0.8 or later. Docker Compose for local runs.

## Repository layout

```
config/sources.yaml        publisher definitions (D4)
migrations/001_init.sql    database schema (D14)
src/newsearch/
  config.py                Pydantic models for sources.yaml, sync to DB
  settings.py              environment settings
  db.py                    Postgres connection helper
  migrations.py            plain SQL migration runner
  schema.py                record contracts: FeedItemRecord, PageRecord, SearchResult, StatsResponse
  urls.py                  URL normalization and uuid5 keys
  lang.py                  lingua language detection and regconfig mapping
  embeddings.py            offline sentence-transformers wrapper (multilingual-e5-small)
  ingest/poller.py         feed polling, stage 1
  ingest/fetcher.py        fetch queue, politeness, stage 2
  store.py                 versioned upserts, aliases, rejected_items, raw archive
  search.py                hybrid query, operators, re-ranking, collapsing
  api.py                   FastAPI app (/search, /articles, /sources, /stats, /health)
  stats.py                 freshness and coverage views
  worker.py                scheduler loop for feed polling and page fetching
  cli.py                   admin CLI (reprocess-rejected)
  ccnews_yield.py          CC-NEWS yield spike script (D5)
  eval/                    queries, metrics, labelling CLI, evaluation harness
eval/queries.yaml          12 evaluation queries across EN, FR, DE
tests/                     URL table, idempotency, order independence, filters, page stage, stats, eval
docs/                      decision log, this file
```
