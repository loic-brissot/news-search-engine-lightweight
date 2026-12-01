-- 001_init.sql: Full initial schema for news-search-engine-lightweight
-- References: docs/architecture.md, docs/decision-log.md (D4, D7-D16, D21, D22, D24)

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now(),
    checksum text NOT NULL
);

-- Publisher definitions synced from config/sources.yaml + runtime polling state (D4, D7, D13)
CREATE TABLE sources (
    source_id text PRIMARY KEY,
    name text NOT NULL,
    homepage text NOT NULL,
    country text NOT NULL,
    feeds jsonb NOT NULL DEFAULT '[]'::jsonb,
    article_hosts text[] NOT NULL DEFAULT '{}',
    fetch_body boolean NOT NULL DEFAULT true,
    paywalled boolean NOT NULL DEFAULT false,
    trust_weight double precision NOT NULL DEFAULT 0.5 CHECK (trust_weight >= 0.0 AND trust_weight <= 1.0),
    url_rules jsonb NOT NULL DEFAULT '{}'::jsonb,
    min_delay_seconds integer CHECK (min_delay_seconds IS NULL OR min_delay_seconds >= 1),
    enabled boolean NOT NULL DEFAULT true,
    -- Runtime state preserved across config syncs
    etag text,
    last_modified text,
    last_poll_at timestamptz,
    consecutive_failures integer NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- Per-host politeness spacing and robots/TDM cache (D7)
CREATE TABLE hosts (
    host text PRIMARY KEY,
    next_allowed_at timestamptz NOT NULL DEFAULT now(),
    crawl_delay integer,
    robots_txt text,
    robots_fetched_at timestamptz,
    tdm_reserved boolean,
    consecutive_failures integer NOT NULL DEFAULT 0,
    circuit_open_until timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- Source of truth for articles (D6, D8, D9, D10, D11, D12, D14, D15, D24)
CREATE TABLE articles (
    article_id uuid PRIMARY KEY,
    source_id text NOT NULL REFERENCES sources(source_id),
    url text NOT NULL,
    -- Feed-owned columns (stage 1)
    title text NOT NULL,
    summary text,
    feed_published_at timestamptz,
    feed_version timestamptz,
    feed_hash text,
    -- Page-owned columns (stage 2)
    body text,
    canonical_url text,
    page_published_at timestamptz,
    page_lang text,
    page_version timestamptz,
    page_hash text,
    -- Derived columns
    published_at timestamptz NOT NULL,
    published_at_source text NOT NULL CHECK (published_at_source IN ('jsonld', 'feed', 'discovered')),
    language text NOT NULL,
    language_source text NOT NULL CHECK (language_source IN ('detected', 'declared', 'und')),
    language_conflict boolean NOT NULL DEFAULT false,
    ts_config regconfig NOT NULL DEFAULT 'simple'::regconfig,
    tsv tsvector,
    -- Status & lineage
    body_status text NOT NULL DEFAULT 'pending' CHECK (
        body_status IN (
            'fetched',
            'pending',
            'disabled_by_config',
            'robots_disallowed',
            'tdm_reserved',
            'paywalled',
            'fetch_failed',
            'extraction_failed'
        )
    ),
    duplicate_of uuid REFERENCES articles(article_id),
    ingest_channel text NOT NULL DEFAULT 'rss' CHECK (ingest_channel IN ('rss', 'ccnews')),
    -- Freshness timestamps (D24)
    discovered_at timestamptz NOT NULL DEFAULT now(),
    prev_poll_at timestamptz,
    indexed_at timestamptz NOT NULL DEFAULT now(),
    fetched_at timestamptz,
    body_indexed_at timestamptz,
    normalizer_version integer NOT NULL DEFAULT 1,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX idx_articles_tsv ON articles USING gin (tsv);
CREATE INDEX idx_articles_source_id ON articles (source_id);
CREATE INDEX idx_articles_language ON articles (language);
CREATE INDEX idx_articles_published_at ON articles (published_at DESC);
CREATE INDEX idx_articles_indexed_at ON articles (indexed_at DESC);
CREATE INDEX idx_articles_active ON articles (published_at DESC) WHERE duplicate_of IS NULL;
CREATE INDEX idx_articles_body_status ON articles (body_status);

-- URL alias table for deterministic deduplication across redirects and canonical URLs (D11)
CREATE TABLE article_urls (
    normalized_url text PRIMARY KEY,
    article_id uuid NOT NULL REFERENCES articles(article_id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX idx_article_urls_article_id ON article_urls (article_id);

-- Embeddings table for intfloat/multilingual-e5-small (384 dimensions) (D15, D21)
CREATE TABLE article_embeddings_e5s (
    article_id uuid PRIMARY KEY REFERENCES articles(article_id) ON DELETE CASCADE,
    model_id text NOT NULL,
    embedding vector(384) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX idx_article_embeddings_e5s_hnsw
    ON article_embeddings_e5s USING hnsw (embedding vector_cosine_ops);

-- Polite page-fetch queue (D7, D13, D24)
CREATE TABLE fetch_jobs (
    job_id bigserial PRIMARY KEY,
    article_id uuid NOT NULL UNIQUE REFERENCES articles(article_id) ON DELETE CASCADE,
    host text NOT NULL REFERENCES hosts(host),
    url text NOT NULL,
    state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'claimed', 'done', 'failed')),
    attempts integer NOT NULL DEFAULT 0,
    enqueued_at timestamptz NOT NULL DEFAULT now(),
    claimed_at timestamptz,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    last_error text,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX idx_fetch_jobs_claimable ON fetch_jobs (next_attempt_at, job_id) WHERE state = 'pending';
CREATE INDEX idx_fetch_jobs_host ON fetch_jobs (host);

-- Per-poll accounting (D13, D24)
CREATE TABLE feed_polls (
    poll_id bigserial PRIMARY KEY,
    source_id text NOT NULL REFERENCES sources(source_id) ON DELETE CASCADE,
    feed_url text NOT NULL,
    polled_at timestamptz NOT NULL DEFAULT now(),
    prev_poll_at timestamptz,
    http_status integer,
    items_seen integer NOT NULL DEFAULT 0,
    inserted integer NOT NULL DEFAULT 0,
    updated integer NOT NULL DEFAULT 0,
    unchanged integer NOT NULL DEFAULT 0,
    dropped_offsite integer NOT NULL DEFAULT 0,
    dropped_too_old integer NOT NULL DEFAULT 0,
    rejected integer NOT NULL DEFAULT 0,
    error text
);

CREATE INDEX idx_feed_polls_source_polled ON feed_polls (source_id, polled_at DESC);

-- Quarantine for deterministic bad feed inputs (D13)
CREATE TABLE rejected_items (
    id bigserial PRIMARY KEY,
    stage text NOT NULL,
    source_id text REFERENCES sources(source_id) ON DELETE SET NULL,
    reason_code text NOT NULL,
    error text NOT NULL,
    raw_payload text NOT NULL,
    payload_hash text NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    occurrences integer NOT NULL DEFAULT 1,
    UNIQUE (stage, payload_hash)
);

-- Query log for evaluation and latency tracking, 30-day retention (D22)
CREATE TABLE query_log (
    id bigserial PRIMARY KEY,
    queried_at timestamptz NOT NULL DEFAULT now(),
    q text NOT NULL,
    params jsonb NOT NULL DEFAULT '{}'::jsonb,
    top_article_ids uuid[] NOT NULL DEFAULT '{}',
    candidates_lexical integer NOT NULL DEFAULT 0,
    candidates_semantic integer NOT NULL DEFAULT 0,
    took_ms integer NOT NULL DEFAULT 0
);

CREATE INDEX idx_query_log_queried_at ON query_log (queried_at DESC);
