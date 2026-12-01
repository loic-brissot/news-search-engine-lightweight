# news-search-engine-lightweight

A lightweight, local-first news search engine built for **AI agent callers**. It discovers articles from RSS/Atom feeds (stage 1, searchable within seconds), enriches them with a polite, robots/TDM-compliant page fetch for lexical body indexing (stage 2), and serves hybrid (lexical + semantic) search from a single Postgres 16 + pgvector store.

Design rationale and system diagrams live in [docs/decision-log.md](docs/decision-log.md) and [docs/architecture.md](docs/architecture.md).

---

## 1. Running the stack

### Prerequisites

- Docker & Docker Compose
- (Optional, for local tests/CLI) Python 3.12 and `uv`

### Start Postgres, Worker, and API

```bash
docker compose up -d --build
```

Three containers start:
- `postgres` (`pgvector/pgvector:pg16`, port `5432`)
- `worker` (runs `python -m newsearch.worker` — syncs `config/sources.yaml`, polls feeds, embeds title+summary with `intfloat/multilingual-e5-small`, and politely fetches article bodies)
- `api` (runs `uvicorn newsearch.api:app` on port `8000`)

The embedding model (`intfloat/multilingual-e5-small`, 384 dims) is downloaded at Docker image build time and runs completely offline at runtime (`HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`).

Verify the stack is healthy:

```bash
curl -s http://localhost:8000/health | python3 -m json.tool
```

### Configuration & Admin CLI

- Publisher definitions live in [`config/sources.yaml`](config/sources.yaml) (16 publishers, 27 feeds across `en`, `fr`, `de`). Changes are validated by Pydantic and synced to Postgres on startup.
- Replay quarantined items from `rejected_items`:

```bash
docker compose exec -T api uv run --no-sync python -m newsearch.cli reprocess-rejected
# Optional filters: --reason missing_link --stage feed
```

### Running the test suite

```bash
uv run pytest -q
```

> **Note:** Integration tests in `tests/` connect to `DATABASE_URL` (default `postgresql://newsearch:newsearch@localhost:5432/newsearch`) and `TRUNCATE` tables between runs. Stop the `worker` container (`docker compose stop worker`) before running `pytest` against the local Docker Postgres instance, then restart it afterwards (`docker compose start worker`).

---

## 2. Using the API

Interactive OpenAPI docs are available at `http://localhost:8000/docs`.

### Endpoints

| Method & Path | Purpose |
|---|---|
| `GET /search` | Hybrid lexical + semantic search with recency decay, trust prior, near-duplicate collapsing, and per-publisher cap |
| `GET /articles/{id}` | Article metadata (follows `duplicate_of` pointers to the survivor) |
| `GET /sources` | Configured publishers, languages, article counts, and body coverage |
| `GET /stats` | Freshness percentiles (15-min buckets over 24h), staleness, body coverage, queue depth, rejections, language conflicts |
| `GET /health` | DB connectivity, loaded embedding model, enabled sources, age of last successful poll |

### `GET /search` parameters & operators

- **Query parameters:** `q` (required), `lang`, `sources` (comma-separated or repeated), `from` / `to` (ISO-8601), `freshness` (`normal` default, `high`, `off`), `limit` (1–20, default 10), `offset` (0–100), `explain` (`true`/`false`, default `false`).
- **Deterministic operators inside `q`:** `site:<source_id_or_host>`, `lang:<code>`, `after:<YYYY-MM-DD>`, `before:<YYYY-MM-DD>`. Explicit query parameters override conflicting operators. `websearch_to_tsquery` also supports quoted phrases and `-exclusion`.
- **Legal/retention contract (D6):** Only title, canonical link, publisher metadata, and the feed summary truncated to 300 characters are returned. Full body text is never returned.

```bash
curl -s "http://localhost:8000/search?q=climate&freshness=high&explain=true&limit=3" | python3 -m json.tool
```

```bash
curl -s "http://localhost:8000/search?q=site:dw+lang:de+Energiewende&limit=5" | python3 -m json.tool
```

---

## 3. Running the evaluation

The evaluation suite lives in `src/newsearch/eval/` with 12 queries in [`eval/queries.yaml`](eval/queries.yaml) covering English, French, German, cross-language (`lang:de` with an English query), and filtered queries.

### Label-free & ablation evaluation

Run `lexical`, `semantic`, `hybrid`, and `hybrid_no_body` frozen at a single `as_of` timestamp inside the `api` container (which has the offline embedding model cached):

```bash
docker compose cp eval/queries.yaml api:/tmp/queries.yaml
docker compose exec -T api uv run --no-sync python -m newsearch.eval.harness \
  --queries /tmp/queries.yaml \
  --output /tmp/eval_report.json
```

### Interactive pooling & relevance labelling (D23, D25)

To pool top-5 results per configuration (`hybrid`, `lexical`, `semantic`) and record `0/1/2` relevance grades frozen at `as_of`:

```bash
uv run python -m newsearch.eval.label --queries eval/queries.yaml --labels eval/labels.json
```

Then re-run the harness with `--labels /tmp/labels.json` to compute `nDCG@10`, `P@5`, `Recall@10`, and indicative per-language breakdowns.

---

## 4. Measured results & caveats

Snapshot captured from the live local stack on **2026-12-01T13:14:05Z** after the initial feed poll cycle.

### Corpus & body coverage (`/stats`)

- **Total articles indexed:** `992` across `14` active publishers (`2` items quarantined in `rejected_items` with `missing_link`; `cbc` feed poll timed out on initial cycle with `consecutive_failures = 1`; `language_conflicts = 3`, all on `faz`).
- **By `body_status`:**
  - `disabled_by_config`: **357** (36.0%) — paywalled publishers (`faz`: 199, `spiegel`: 47, `lemonde`: 42, `lefigaro`: 39, `sueddeutsche`: 15, `zeit`: 15) where `fetch_body: false` by policy (D4, D6).
  - `pending`: **635** (64.0%) — queued in `fetch_jobs` (`622` pending, `13` claimed) for polite 5s/host fetching.
  - `fetched`: **0** at snapshot time (the first page-fetch batch was in flight immediately after the initial poll).
- **By language:**
  - `de`: 478 total (273 `disabled_by_config`, 205 `pending`)
  - `en`: 387 total (3 `disabled_by_config`, 384 `pending`)
  - `fr`: 127 total (81 `disabled_by_config`, 46 `pending`)

**Caveat:** Paywalled French and German publishers are intentionally `disabled_by_config`, which concentrates missing body text in `de` (57.1%) and `fr` (63.8%) compared to `en` (0.8%).

### Freshness (`/stats`, 24h global summary)

| Segment | Count | p50 (s) | p95 (s) | Max (s) | Notes |
|---|---:|---:|---:|---:|---|
| `pub_to_discovery_uncontrolled` | 276 | 75,374.8 | 2,383,240.2 | 13,269,977.2 | Lower bound (`prev_poll_at - published_at`); reflects old items in initial feed snapshots |
| `pub_to_discovery_controlled` | 421 | 3.34 | 19.13 | 19.13 | Upper bound (`discovered_at - prev_poll_at`) |
| `discovery_to_searchable` | 992 | 1.25 | 6.50 | 7.89 | Stage-1 normalize + embed + upsert |
| `queue_wait` | 13 | 94.75 | 121.90 | 124.93 | `claimed_at - enqueued_at` |
| `end_to_end` | 766 | 40,790.7 | 5,422,923.7 | 55,061,179.5 | `indexed_at - published_at` |

**Caveats:**
- `226` rows with `published_at_source = discovered` (e.g., feeds omitting item dates) are excluded from publication-based metrics (`excluded_from_freshness.discovered_date_articles = 226`).
- On the initial cold-start poll, RSS feeds contain back-catalog items (days to months old), inflating `pub_to_discovery_uncontrolled` and `end_to_end`. Subsequent steady-state polls measure true incremental lag.
- `pub_to_discovery_uncontrolled` trusts publisher `published_at` timestamps (which can reflect embargoes or backdating).

### Evaluation harness (`eval/queries.yaml`, 12 queries, `as_of=2026-12-01T13:13:15Z`)

| Config | Dup@10 | TopPub | MedAge(h) | ZeroRate | p50 (ms) | p95 (ms) |
|---|---:|---:|---:|---:|---:|---:|
| `lexical` | 0.000 | 0.000 | n/a | 1.000 | 1.9 | 3.7 |
| `semantic` | 0.000 | 0.358 | 3.46 | 0.000 | 133.6 | 165.0 |
| `hybrid` | 0.000 | 0.358 | 3.46 | 0.000 | 134.2 | 145.4 |
| `hybrid_no_body` | 0.000 | 0.358 | 3.46 | 0.000 | 160.2 | 183.2 |

**Caveats:**
- **Why `lexical` has `ZeroRate = 1.000`:** `websearch_to_tsquery` defaults to `AND` across all query terms. On a fresh 992-article corpus where only title + summary are indexed (no bodies fetched yet), multi-term queries (e.g., `"European Central Bank interest rates"`, 5 terms) rarely match all terms in a single headline/summary. Hybrid retrieval recovers gracefully via the semantic branch (`ZeroRate = 0.000`).
- **Labelled metrics (`nDCG@10`, `P@5`, `Recall@10`):** The pooling and labelling CLI (`newsearch.eval.label`) and metric computation (`newsearch.eval.metrics`) are implemented and unit-tested, but live corpus human labelling was not completed in the 4-hour build window, so only label-free metrics are reported above.
- **Sample size:** 12 queries (4 per language) is intended to catch regressions and large deltas, not fine-tune weights; per-language slices are indicative only (D23, D25).

---

## 5. What was left out and why

### CC-NEWS historical backfill (M7) — cut after measured NO-GO (D5, D25)

A yield spike (`python -m newsearch.ccnews_yield`) streamed 2 recent CC-NEWS WARC files (`CC-NEWS-20261201073237-00139.warc.gz` and `CC-NEWS-20261201092145-00140.warc.gz`: **88,482 total records**, **44,240 `response` records**, ~77 s/file) without storing them to disk:

- **Configured `config/sources.yaml` hosts** (`www.bbc.com`, `www.bbc.co.uk`, `www.france24.com`, `www.dw.com`): **0** host-matched records, **0** usable articles (**0.0/file**; 10-file projection: **0**).
- **Expanded 26-host EN/FR/DE set:** **22** host-matched records, **22** usable articles with extractable title and date (**11.0/file**; EN: 12, DE: 10, FR: 0; 10-file projection: **110**).

Both are far below the pre-set go/no-go threshold of **200 usable articles/file**, so the CC-NEWS adapter (`M7`) was cut per D5 and D25.

### Other items left out in the 4-hour time box

- **Automatic 30-day / 24-month purge job & `delist` CLI** (D6, D22, D25 #3): deferred; body text is still never returned by the API.
- **`/.well-known/tdmrep.json` check** (D7, D25 #6): `tdm-reservation` HTTP headers and `<meta name="tdm-reservation">` tags are enforced; `.well-known/tdmrep.json` was cut.
- **Web UI, authentication, rate limiting, multi-tenancy** (D1): the API targets AI agents locally over Docker Compose.
- **LLM query rewriting, cross-encoder rerankers, learned ranking** (D1, D17, D22): replaced by deterministic query operators, RRF, and mild floored recency/trust factors.
- **External queues (Kafka), orchestrators (Airflow/Dagster), Prometheus/Grafana, HA/backups** (D1, D7, D16): replaced by Postgres `SKIP LOCKED`, `/stats`, and structured logs.
- **Ingestion-time story clustering (MinHash/SimHash)** (D20): replaced by query-time collapsing (`cosine >= 0.92` or identical normalized title).
- **BM25 (`ParadeDB pg_search` / OpenSearch)** (D16): kept a single Postgres 16 + pgvector store for transactional index consistency; `ts_rank` lacks IDF, mitigated by RRF and multilingual embeddings.
