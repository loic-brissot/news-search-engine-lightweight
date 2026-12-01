# News Search Engine (lightweight)

A local news search engine designed for AI agent callers. The app is based on 3 core pillars:
1. Ingesting articles from RSS/Atom feeds to make them searchable in seconds,
2. Enriching eligible articles via a polite and robots/TDM-compliant page fetch for lexical body indexing,
3. Serving hybrid search (lexical and semantic) from a single Postgres store.

Full architecture diagrams and design rationale live in [docs/architecture.md](docs/architecture.md) and [docs/decision-log.md](docs/decision-log.md).

## Design Highlights

- **Write-path correctness over relevance:** Everything that gets written into the index (articles, timestamps, URLs, versions) is trustworthy and stable, even when real-world ingestion gets messy. An AI agent can re-query around a recall miss but it would silently propagates bad timestamps, dead links, or duplicate wire stories as independent corroboration. Ingestion integrity, freshness instrumentation, and deduplication are first-class concerns for this app.
- **Two-stage ingestion with column ownership & monotonic versioning:** Stage 1 (feed) owns `(title, summary, feed_version)`; stage 2 (page fetch) owns `(body, canonical_url, page_version)`. Upserts overwrite a stage's columns only when the incoming version is strictly greater and the content hash differs—preventing replays, out-of-order batches, or overlapping feeds from clobbering newer state.
- **Deterministic identity & aliasing:** URL normalization for each source feeds a `uuid5` primary key, an `article_urls` alias table, and `duplicate_of` canonical merging on redirect/canonical resolution.
- **Source of truth, quarantine, and zero-reindex tuning:** Raw payloads are archived content-addressed; malformed items are quarantined in `rejected_items` with a CLI replay path rather than dropped silently. Editorial `trust_weight` priors are joined at query time so ranking adjustments never require a reindex.
- **Single-store pragmatism:** Postgres handles storage, lexical, vector, and the fetch queue with transactional consistency.
- **News publisher friendly:** The app respects `robots.txt`, `tdm-reservation` HTTP headers and HTML meta tags, and per-publisher `fetch_body` switches for paywalled outlets. Full body text is indexed for retrieval and never returned by the API (summaries are capped at 300 characters).

## Quickstart

Requires Docker & Docker Compose (plus Python 3.12 and `uv` if running tests or CLIs locally).

```bash
docker compose up -d --build
```

Three containers start from a single image plus Postgres:
- `postgres` (`pgvector/pgvector:pg16`, port `5432`)
- `worker` (`python -m newsearch.worker` — syncs `config/sources.yaml`, polls feeds with conditional GET, embeds title+summary with `intfloat/multilingual-e5-small`, and fetches article bodies at >=5 s/host)
- `api` (`uvicorn newsearch.api:app` on port `8000`)

`intfloat/multilingual-e5-small` (384 dims) is baked into the image at build time and runs offline (`HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`).

```bash
curl -s http://localhost:8000/health | python3 -m json.tool
```

### Configuration, Replay & Tests

- **Sources:** Defined in [`config/sources.yaml`](config/sources.yaml) (16 publishers, 27 feeds across `en`, `fr`, `de`), validated with Pydantic, and synced to Postgres on startup. Runtime poll state (`ETag`, `Last-Modified`, failure counts) stays in Postgres, separate from git-tracked definitions.
- **Replay quarantined items:**
  ```bash
  docker compose exec -T api uv run --no-sync python -m newsearch.cli reprocess-rejected
  # Optional filters: --reason missing_link --stage feed
  ```
- **Test suite:**
  ```bash
  docker compose stop worker && uv run pytest -q && docker compose start worker
  ```
  Integration tests target `DATABASE_URL` (`postgresql://newsearch:newsearch@localhost:5432/newsearch`) and `TRUNCATE` tables between runs, so stop `worker` first when testing against the local Docker Postgres instance.

## API

Interactive OpenAPI docs: `http://localhost:8000/docs`.

| Endpoint | Purpose |
|---|---|
| `GET /search` | Hybrid lexical + semantic search (RRF, floored recency decay, query-time trust prior, near-duplicate collapsing, per-publisher cap) |
| `GET /articles/{id}` | Article metadata (follows `duplicate_of` to the canonical survivor) |
| `GET /sources` | Configured publishers, languages, article counts, and body coverage |
| `GET /stats` | Freshness percentiles (15-min buckets over 24h), source staleness, body coverage, queue depth, rejections, language conflicts |
| `GET /health` | DB connectivity, loaded embedding model, enabled sources, age of last successful poll |

**`GET /search` parameters & operators:**
- Query params: `q` (required), `lang`, `sources` (comma-separated or repeated), `from` / `to` (ISO-8601), `freshness` (`normal` default, `high`, `off`), `limit` (1–20, default 10), `offset` (0–100), `explain` (`true`/`false`).
- Inline operators in `q`: `site:<source_id_or_host>`, `lang:<code>`, `after:<YYYY-MM-DD>`, `before:<YYYY-MM-DD>` (explicit query params override conflicting operators), plus `websearch_to_tsquery` quoted phrases and `-exclusion`.

```bash
curl -s "http://localhost:8000/search?q=site:dw+lang:de+Energiewende&freshness=high&explain=true&limit=3" | python3 -m json.tool
```

## Measured Results

Snapshot captured from the live local stack on **2026-12-01T13:55:56Z** (~34 minutes after cold start, once the initial stage-2 fetch backlog drained).

### Corpus & Body Coverage (`/stats`, `/sources`)

- **Indexed articles:** `1,044` across `14` active publishers out of `16` configured (`cbc` had 3 consecutive feed poll failures; `franceinfo` polled with 0 articles returned).
- **Data quality:** `2` items quarantined in `rejected_items` (`missing_link`), `3` feed-vs-detected language conflicts (all on `faz`), `0` failed fetch jobs. Stage-2 JSON-LD date extraction backfilled missing feed timestamps, reducing fallback `discovered`-date articles from `226` at cold start to `0`.
- **Body coverage:** `652 / 653` eligible articles fetched (**99.8%** of fetchable corpus; **62.5%** overall), `1` in flight, `391` intentionally `disabled_by_config` for paywalled publishers (`faz`: 206, `spiegel`: 55, `lemonde`: 45, `lefigaro`: 43, `zeit`: 27, `sueddeutsche`: 15).
  - By language: `en` **99.0%** (`389/393`), `de` **41.3%** (`211/511`, 300 paywalled), `fr` **37.1%** (`52/140`, 88 paywalled).

### Freshness (`/stats`, 24h global summary)

| Segment | Count | p50 | p95 | Max | Meaning |
|---|---:|---:|---:|---:|---|
| `discovery_to_searchable` | 1,044 | 1.35 s | 7.09 s | 33.6 min | Stage-1 normalize + embed + upsert |
| `pub_to_discovery_controlled` | 475 | 4.35 s | 11.2 min | 13.7 min | Upper bound (`discovered_at - prev_poll_at`) |
| `queue_wait` | 653 | 9.8 min | 24.3 min | 33.6 min | Cold-start backlog drain under 5 s/host spacing |
| `pub_to_discovery_uncontrolled` | 475 | 27.5 h | 26.1 d | 1,518 d | `prev_poll_at - published_at` (cold-start back-catalog) |
| `end_to_end` | 1,044 | 19.5 h | 46.6 d | 1,518 d | `indexed_at - published_at` (cold-start back-catalog) |

**Caveats:** On cold start, RSS feeds include back-catalog items (days to years old), which dominates `pub_to_discovery_uncontrolled` and `end_to_end`; steady-state incremental lag is reflected by `pub_to_discovery_controlled` and `discovery_to_searchable`. Publisher `published_at` timestamps are also trusted as-is and can reflect embargoes or backdating.

### Evaluation Harness (`eval/queries.yaml`, 12 queries, `as_of=2026-12-01T13:56:00Z`)

| Config | Dup@10 | TopPub | MedAge(h) | ZeroRate | p50 (ms) | p95 (ms) |
|---|---:|---:|---:|---:|---:|---:|
| `lexical` | 0.000 | 0.871 | 9.68 | 0.417 | 2.9 | 9.3 |
| `semantic` | 0.000 | 0.358 | 5.95 | 0.000 | 141.9 | 155.3 |
| `hybrid` | 0.000 | 0.358 | 6.04 | 0.000 | 139.8 | 173.7 |
| `hybrid_no_body` | 0.000 | 0.358 | 5.95 | 0.000 | 166.3 | 196.7 |

**Observations & caveats:**
- **Stage-2 body impact:** Before body fetching completed, `lexical` had `ZeroRate = 1.000`; indexing article bodies cut lexical zero-result queries to `0.417`.
- **Why `lexical` still misses 41.7% of queries:** `websearch_to_tsquery` defaults to strict `AND` across all query terms, which drops multi-term queries (e.g., `"European Central Bank interest rates"`) when a single term is absent and concentrates hits on longer-body publishers (`TopPub = 0.871`). Hybrid retrieval eliminates zero-result queries (`ZeroRate = 0.000`) and lowers top-publisher share to `0.358`.
- **Labelled metrics (`nDCG@10`, `P@5`, `Recall@10`):** The pooling/labelling CLI (`newsearch.eval.label`) and metric computation (`newsearch.eval.metrics`) are implemented and unit-tested, but live human labelling was not completed in the 4-hour build window. 12 queries (4 per language) serve as a regression harness rather than a weight-tuning benchmark.

## Running the Evaluation

Run `lexical`, `semantic`, `hybrid`, and `hybrid_no_body` frozen at a single `as_of` timestamp inside the `api` container:

```bash
docker compose cp eval/queries.yaml api:/tmp/queries.yaml
docker compose exec -T api uv run --no-sync python -m newsearch.eval.harness \
  --queries /tmp/queries.yaml --output /tmp/eval_report.json
```

Pool top-5 results per configuration for `0/1/2` relevance grading, then pass `--labels /tmp/labels.json` to the harness for `nDCG@10`, `P@5`, and `Recall@10`:

```bash
uv run python -m newsearch.eval.label --queries eval/queries.yaml --labels eval/labels.json
```

## Trade-offs & Scope Cuts

### CC-NEWS Historical Backfill — Cut After Measured NO-GO

An early yield spike (`python -m newsearch.ccnews_yield`) streamed 2 recent CC-NEWS WARC files (`CC-NEWS-20261201073237-00139.warc.gz`, `CC-NEWS-20261201092145-00140.warc.gz`; **88,482 records**, **44,240 HTTP responses**, ~77 s/file) without writing them to disk:

- **Initial 3-publisher config** (`www.bbc.com`, `www.bbc.co.uk`, `www.france24.com`, `www.dw.com`): **0** matches (**0.0/file**).
- **Expanded 26-host EN/FR/DE publisher set:** **22** usable articles with extractable title and date (**11.0/file**; EN: 12, DE: 10, FR: 0; 10-file projection: **110**).

Both are far below the pre-set **200 usable articles/file** threshold—CC-NEWS is too dilute for a small curated publisher set—so the backfill adapter was cut. Because ingestion uses a shared normalized-record upsert contract, a batch backfill adapter can still be added later without risking stale overwrites.

### Deliberate Simplifications & Graduation Paths

- **Single Postgres store (`SKIP LOCKED` + `ts_rank` + `pgvector`):** Eliminates cross-store index drift and operational overhead at local/medium scale. *Graduate to:* dedicated crawl queue + BM25 (`ParadeDB pg_search` or OpenSearch) once IDF-less `ts_rank` or strict `AND` recall limits relevance, or when write/search I/O needs isolation.
- **Query-time near-duplicate collapsing (`cosine >= 0.92` or normalized title):** Avoids maintaining ingestion-time cluster state at ~1k–100k articles. *Graduate to:* ingestion-time MinHash/LSH story clustering at higher volume.
- **Deterministic operators + RRF over LLM query rewriting / cross-encoder rerankers:** Keeps p95 latency predictable (~170 ms on CPU) and debuggable via `explain=true`.
- **Retention & compliance gaps:** Automatic 30-day body purge, `delist` CLI, and `/.well-known/tdmrep.json` parsing were deferred in the 4-hour time box. `tdm-reservation` headers/meta tags and the no-body-return API contract are enforced today.
- **Ops & surface area:** No web UI, auth, rate limiting, multi-tenancy, external orchestrator (Airflow/Dagster), or Prometheus/Grafana stack; structured logs and `/stats` provide local observability.
