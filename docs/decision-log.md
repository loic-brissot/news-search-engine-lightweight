# Decision log

Every design decision taken before and during the build. Each entry records the question, the decision, the reason, and the alternatives that were rejected and why.

Context: take-home for a senior data engineering role at Linkup. Strict 4-hour budget, local only (Docker Compose), $0 spend, no licensing requirements. The main consumer of the search API is assumed to be an AI agent.

---

## D0. How the design phase is run

- **Decision:** Run the full 25-question design Q&A at full depth before writing any code.
- **Reason:** The decision log is a deliverable in itself and the interview will focus on defending choices. Shallow answers would be hard to defend.
- **Rejected alternatives:**
  - *Time-box the Q&A to about 40 minutes:* saves build time, but the reasoning behind each decision would be thinner.
- **Consequence:** Less time is left for the build, so the build plan must have strict cut points. Late stages (for example a historical backfill) are the first to be cut.

---

## D1. Scope: which parts get depth, which get a minimal version, which are cut (Q1)

- **Decision:** Put the depth on the data pipeline.
  - **Depth:** collection (sources defined in config, polite fetcher), processing (URL normalization, language detection, stable IDs), storage (source of truth separate from a rebuildable index, schema contract, idempotent upserts, a place for failed inputs), data quality and freshness metrics.
  - **Minimal but solid:** retrieval and ranking (hybrid retrieval, recency decay, simple deduplication), backed by a small labeled query set so that "minimal" never means "unmeasured". Query understanding is limited to explicit parameters. Operations are limited to Docker Compose, structured logs and a stats endpoint.
  - **Cut:** UI, auth, LLM query rewriting, rerankers, distributed crawling, orchestration frameworks.
- **Reason:** The role is data engineering. The parts that show data engineering skill are ingestion correctness, data modelling, idempotency, the ability to rebuild, and observability. A small evaluation set protects against a pipeline that is correct but returns irrelevant results.
- **Rejected alternatives:**
  - *A little of everything:* shows no depth anywhere and looks like a tutorial project.
  - *Depth on relevance (rerankers, query understanding, heavy evaluation):* shows ML skills rather than data skills, and turns ingestion into a throwaway script.
- **"What I left out" (first draft, refined as decisions are made):**
  - UI
  - Auth, rate limiting, multi-tenancy
  - LLM-based query understanding
  - Rerankers and learned ranking
  - Queues (Kafka) and orchestrators (Airflow, Dagster)
  - High availability, backups, horizontal scaling
  - Prometheus/Grafana monitoring stack
  - Entity extraction and story clustering beyond simple near-duplicate detection

---

## D2. Main risk for an AI agent caller (Q2)

- **Decision:** Priority order is: (1) correctness of the write path, (2) freshness, (3) relevance at a measured "good enough" level, (4) coverage, kept bounded on purpose and reported honestly.
- **Reason:** An agent can recover from poor relevance by rephrasing its query, but it cannot detect bad data. A wrong published date, a dead link, or one wire story shown as three "independent" results is passed straight into its answer: wrong "latest" claims, invented corroboration, wasted context window. Freshness comes next because agents often ask "what's the latest" and because freshness is cheap to measure if planned early. Coverage is capped by free sources and cannot change much in 4 hours.
- **Rejected alternatives:**
  - *Relevance first:* the right priority for a human looking at a results page, but for an agent a retrieval miss usually leads to another query, while a data error passes through silently.
  - *Freshness first:* worthless if the timestamps or IDs behind it are wrong. It depends on a correct write path.
  - *Coverage first:* the least reachable within $0 and 4 hours, and it shows quantity rather than engineering.
- **Impact on the roadmap:**
  - The real ID and upsert logic is part of the first end-to-end version, not added afterwards.
  - A timestamp is recorded at every stage from the start (`published_at`, `discovered_at`, `fetched_at`, `indexed_at`), because freshness metrics cannot be backfilled.
  - Write-path tests come before ranking work: polling the same feed twice gives the same row count, an older version never overwrites a newer one, URLs that differ only by tracking parameters collapse into one article.
  - Coverage target: about 20 to 40 feeds in English, French and German, with the real numbers in the README.

---

## D3. Where articles come from (Q3)

- **Decision:** RSS/Atom feeds for discovery and the first indexed version of each article. A polite fetch of the article page for body text, only where robots.txt, the TDM opt-out and the source config allow it. Body text is used for indexing and snippets, never returned in full.
- **Reason:** Feeds are free, fresh (minutes), and published by publishers for syndication. Storing the title, link and summary and linking back is standard aggregator practice. Feeds are messy (RSS 2.0, Atom and RDF, inconsistent dates, HTML in summaries, the same article in several feeds), so normalization and deduplication show real data engineering. Page fetching adds the body text that feeds lack.
- **Rejected alternatives:**
  - *Commercial news APIs (NewsAPI, GNews, NewsData.io, Event Registry):* free tiers are development-only or non-commercial, rate-limited (around 100 requests a day), delayed and truncated, and the terms forbid redistribution. This breaks the "$0 and no licensing requirements" rule. Clean JSON also means the vendor did the data engineering.
  - *General crawling of publisher sites:* highest legal exposure (EU TDM opt-out under Article 4 of the 2019 Copyright Directive, French press publishers' neighbouring right) and doesn't fit in 4 hours (link discovery, boilerplate, paywalls, JavaScript-rendered pages).
  - *CC-NEWS as the only source:* lags by hours to a day, so it can't support freshness, which is ranked second. Kept as an optional backfill (D5).
  - *GDELT:* gives URLs and metadata but no text. Useful for discovery only, not needed with feeds.
  - *News sitemaps as a second discovery source:* cheap, but not needed for the core. Kept as a fallback for a thicker corpus if CC-NEWS fails its go/no-go.

---

## D4. How sources are described (Q4)

- **Decision:** One YAML file in git (`config/sources.yaml`), validated by a Pydantic model at startup, then synced into a `sources` table. The YAML holds the *definition*. The database holds *runtime state* (`ETag`, `Last-Modified`, last poll time, error counts). Articles keep a foreign key to their source.
- **Fields for each publisher:**
  - `id`: stable slug, stored on every article, never changes.
  - `name`, `homepage`, `country`.
  - `feeds[]`: `{url, language, section, poll_interval}`. Language is per feed because some publishers (DW, France24) publish feeds in several languages.
  - `article_hosts[]`: the hosts where article pages live, which are often different from the feed host (DW feeds are on `rss.dw.com`, articles on `www.dw.com`; BBC feeds are on `feeds.bbci.co.uk`, articles on `www.bbc.com` and `www.bbc.co.uk`). Used for robots.txt and rate limiting per article host, for attributing a resolved URL to its source after redirects, and for rejecting links that leave the publisher's site.
  - `fetch_body`: per-publisher legal and politeness switch.
  - `paywalled`: lets the coverage metric tell "blocked by design" apart from "failed".
  - `trust_weight`: editorial prior between 0 and 1 for ranking, documented.
  - `url_rules`: extra query parameters to strip or to keep. The default list strips `utm_*`, `fbclid`, `gclid` and `xtor`. Some sites carry the article's identity in a query parameter, so this can be overridden per source.
  - `min_delay_seconds`, `enabled`: optional overrides of the global defaults.
- **Effect on indexing:**
  - Postgres text search uses each article's *detected* language to pick a dictionary (`english`, `french`, `german`), stored in a `regconfig` column. A new language is a config entry mapping its code to a dictionary. Unsupported languages fall back to the `simple` dictionary (no stemming). Semantic search still covers them if the embedding model is multilingual.
  - Source-level ranking priors (`trust_weight`) are joined at query time and never stored in the index, so editing them needs no reindex.
  - Disabling a source stops polling and keeps its articles. Purging them is a separate, explicit operation.
- **Reason:** Adding a publisher or a language becomes a reviewed, versioned config change. Validation at startup turns a typo into a clear error instead of a feed that silently fails. Keeping definition and runtime state apart avoids writing state back into a file in git.
- **Rejected alternatives:**
  - *Hardcoded Python list:* every new publisher is a code change, which fails the requirement.
  - *Database table with an admin API:* changes at runtime, but it's more to build, and source definitions become state that isn't versioned or reviewed.
  - *OPML import:* the standard format for feed lists, but it carries only feed URLs and titles, not the per-publisher policy fields above.

---

## D5. Historical backfill from Common Crawl CC-NEWS (Q5)

- **Decision:** Yes, as the last stage of the build and the first to cut. A yield spike runs in the background early in the build, so the go/no-go uses measured numbers.
- **How it is filtered cheaply:**
  1. Use only recent files, listed in the monthly `warc.paths.gz`, so they overlap with the RSS window.
  2. Stream each file with `warcio`. Never store it in full.
  3. Filter on the record header first: compare the host in `WARC-Target-URI` with the configured `article_hosts`. This is a string check with no HTML parsing, and it drops most records.
  4. Only for records that match: extract with `trafilatura` (title, date, body), detect the language, then pass them through the same normalizer and upsert as the RSS path.
- **How the yield is estimated:** download one or two files and count total records, records on our hosts, and records with an extractable title and date, broken down by language. Yield per file times the number of files we accept to download gives the projected corpus. Go/no-go rule set before the spike: at least about 200 usable articles per file, so that about 10 files add around 20,000 articles.
- **Measured spike result (2026-12-01, `python -m newsearch.ccnews_yield`):**
  - Streamed 2 recent CC-NEWS WARC files without storing them to disk (`crawl-data/CC-NEWS/2026/12/CC-NEWS-20261201073237-00139.warc.gz` and `CC-NEWS-20261201092145-00140.warc.gz`): **88,482 total records** (**44,240 `response` records**), ~77 s per file.
  - **Current `config/sources.yaml` (4 `article_hosts` across 3 publishers: `www.bbc.com`, `www.bbc.co.uk`, `www.france24.com`, `www.dw.com`):** 0 host-matched records, 0 usable articles (0.0/file; EN: 0, FR: 0, DE: 0). **10-file projection: 0 articles.**
  - **Expanded 26-host EN/FR/DE news publisher set** (26 major EN/FR/DE hosts): 22 host-matched records, 22 usable articles with extractable title and date (**11.0/file**; EN: 12, DE: 10, FR: 0). **10-file projection: 110 usable articles** (EN: 60, DE: 50, FR: 0).
  - **Go/no-go decision: NO-GO** (both 0.0/file and 11.0/file are far below the 200 usable articles/file threshold; CC-NEWS is too dilute for a small curated publisher list). Per D5 and D25, M7 (CC-NEWS backfill) is cut.
- **Reason:**
  - RSS alone gives a small corpus (about 1,500 articles at first poll, growing slowly), which makes ranking evaluation weak.
  - A batch writer next to a streaming writer tests the write path from a second direction: an older CC-NEWS copy must never overwrite a fresher RSS record. That's exactly the risk ranked first in D2.
- **Design consequence, applies even if the stage is cut:** ingestion is built as "source adapter produces a normalized record, which goes through one shared upsert path". CC-NEWS is then an adapter, not a second pipeline.
- **Rejected alternatives:**
  - *CC-NEWS as a core stage:* about 45 to 60 minutes and gigabytes of download, on a schedule that is already tight because of D0.
  - *No backfill:* leaves a small corpus and no second writer to test idempotency.
  - *News sitemaps instead:* cheaper (about 20 minutes), but only 48 hours of history and no summaries. Kept as the fallback if CC-NEWS fails the go/no-go.
- **Legal note:** CC-NEWS contains full text, but the storage and return rules in Q6 apply no matter where the text came from.

---

## D6. What we store and return, retention, and where the summary comes from (Q6)

Engineering reading of the rules, not legal advice. It leans conservative on purpose.

- **Rules that apply (France, EU):**
  - Copyright on the text. Titles can be protected if original. Linking to freely accessible content is not infringement (EU Court of Justice, *Svensson*, 2014).
  - The press publishers' neighbouring right (Article 15 of the 2019 Copyright Directive, French law of 24 July 2019). Hyperlinks, individual words and "very short extracts" are excluded, but in France the extracts must not substitute for the article. Actively enforced (French competition authority fined Google €500M in 2021 and €250M in 2024). The right lasts 2 years from 1 January after publication.
  - The TDM exception (Article 4 of the Directive, transposed in France in 2021), which yields to a machine-readable opt-out (robots.txt, TDMRep). Copies may be kept "as long as necessary".
  - GDPR. A search engine processing articles that name people is a data controller (EU Court of Justice, *Google Spain*, 2014), so a delisting path is needed.
- **Decision:**
  - **Returned:** canonical link, publisher, published date, language, title, and the publisher's feed summary with HTML removed and cut to about 300 characters at a word boundary. Each result also carries `matched_in` (`title`, `summary`, `body`), so an agent knows when to fetch the page itself.
  - **Stored but never returned:** body text, used only for the lexical index.
  - **Never returned:** full text, or snippets taken from the body.
  - **Retention:** body text 30 days (configurable), then a purge job sets it to NULL and removes it from the lexical index. Metadata 24 months (configurable), matching the neighbouring right's duration. *(Implementation note: the automatic purge job and `delist` CLI were deferred in the 4-hour time box per D25 cut order #3; body text is still never returned by the API.)*
  - **Delisting:** delete by URL or by source, propagated to the index *(deferred per D25 cut order #3)*.
- **Reason:** Title, link and publisher facts are what every aggregator shows. The feed summary is the publisher's own text, written for syndication, and truncating it handles feeds that put long ledes or full text in it. Body snippets are exactly what French publishers charge Google for. For an agent caller the link is the real payload: the agent fetches the article itself under its own access rights.
- **Consequence for Q21 and Q15:** embedding only the title and summary means embeddings never depend on body text, so they can be rebuilt after a model change even once the body is purged.
- **Rejected alternatives:**
  - *Return a query-matched snippet from the body:* more useful to an agent, but it reproduces body text on demand, which is the use the neighbouring right targets.
  - *LLM-generated summary of the body:* costs money per article, can hallucinate (the worst failure for an agent, see D2), and is still arguably a derivative of the text.
  - *Never store body text, compute index fields at fetch time and discard it:* lowest legal exposure, but body changes to the lexical index (re-weighting, a new dictionary) would mean refetching every page under politeness limits.
  - *Title and link only:* safest, but too little context for an agent to decide whether to open the link.
- **Weak point to defend:** 30 days of body retention is a judgement call, not a legal threshold. The defence is purpose limitation (indexing only, never returned) plus enforced purging.

---

## D7. Polite crawling rules and per-host spacing (Q7)

- **Decision, rules:**
  1. Identify ourselves: User-Agent `LinkupNewsBot/0.1 (+contact URL)`.
  2. robots.txt for each article host, cached for 24 hours (RFC 9309). Obey `Disallow` for our User-Agent and for `*`, and obey `Crawl-delay`. If robots.txt returns 4xx, everything is allowed. If it returns 5xx or cannot be reached, nothing is allowed until the next check.
  3. TDM opt-out (`tdm-reservation` header, `/.well-known/tdmrep.json`): no body fetch, the feed metadata is kept. *(Implementation note: `tdm-reservation` HTTP header and `<meta name="tdm-reservation">` are enforced; `/.well-known/tdmrep.json` was left out per D25 cut order #6.)*
  4. `fetch_body: false` in the source config: no page fetch at all.
  5. At most one request at a time per host, at least 5 seconds apart by default. `Crawl-delay` or `min_delay_seconds` can only make it longer. About 8 concurrent requests globally.
  6. Feeds: conditional GET (`ETag`, `If-Modified-Since`), polled every 10 minutes by default, overridable per feed.
  7. On 429 or 503, obey `Retry-After`; otherwise exponential backoff with jitter. A per-host circuit breaker pauses a host after repeated failures.
  8. Connect timeout 5 seconds, read timeout 15 seconds, responses up to 5 MB, `text/html` only, at most 5 redirects, all of which must stay on the source's `article_hosts`.
  9. Each article page is fetched once. A refetch happens only if the feed reports an update.
- **Decision, enforcement:** a fetch-job table in Postgres plus a `hosts` table with `next_allowed_at`. A worker claims a job with `FOR UPDATE SKIP LOCKED`, only for hosts where `next_allowed_at <= now()`, and pushes that host's `next_allowed_at` forward by the delay in the same transaction.
- **Reason:** spacing is guaranteed by the database across any number of workers and survives restarts. The same table also provides the staged pipeline (Q9), retry state and failure handling (Q13), and the "delay we control" metric (time from enqueue to claim, Q24).
- **Rejected alternatives:**
  - *In memory in a single worker:* simplest, but lost on restart and breaks with a second worker. It also leaves no record of backlog or retries.
  - *Redis rate limiter:* works across processes, but adds infrastructure for one feature and still needs a separate job store.
- **Weak point to defend:** this commits to Postgres before the serving-store decision (Q16). It's consistent only if Q16 also justifies Postgres on its own merits, or accepts Postgres as the job store next to another search engine.

---

## D8. What missing body text costs, and how it is measured (Q8)

- **Decision:**
  - Each article carries a `body_status` with one value: `fetched`, `pending`, `disabled_by_config`, `robots_disallowed`, `tdm_reserved`, `paywalled`, `fetch_failed`, `extraction_failed`. "Pending" is not the same as "never".
  - `/stats` and the README report body coverage by source, language and reason.
  - The evaluation set is run twice, with and without body text in the lexical index. The nDCG@10 and recall@10 gap is the value of body text. Both runs are also broken down by language.
- **Reason:**
  - Missing body text lowers lexical recall: a title and summary are 30–60 words against 500–1,500 for a body.
  - Without field weighting it also biases scores toward articles that have a body. Weighting fixes this: title A, summary B, body C.
  - Semantic search barely suffers because embeddings use the title and summary (D6).
  - The real risk is a systematic bias, not an average loss: missing bodies cluster in the publishers that block crawlers, many of them French, so a language can quietly get worse results. Measuring by source and language makes that visible.
- **Rejected alternatives:**
  - *Coverage metrics only:* shows how much is missing, but not what it costs in ranking quality.
  - *Mention it in the README without measuring:* can't be defended in a role that emphasizes data quality.

---

## D9. Index in stages instead of waiting for the page (Q9)

- **Decision:** two stages.
  - **Stage 1, feed discovery:** upsert title, summary, feed date, embedding (title and summary) and lexical vector (title and summary). The article is searchable within seconds. Enqueue a fetch job if the policy allows; otherwise set `body_status` to the blocked reason right away.
  - **Stage 2, page fetch:** add body, canonical URL and page metadata (JSON-LD `datePublished`, `<html lang>`), then recompute the lexical vector with body weight C. The embedding is unchanged because it never uses the body (D6).
- **Column ownership:**
  - The feed owns `title`, `summary`, `feed_published_at`.
  - The page owns `body`, `canonical_url`, `page_published_at`, `page_lang`.
  - Derived fields (`published_at`, `language`, lexical vector) are recomputed by one function on every write.
  - A stage writes only its own columns, so a feed re-poll can never erase a body and a page fetch can never erase the feed data.
- **Published date rule:** JSON-LD `datePublished`, then feed `pubDate` or `published`, then `discovered_at`. Reject dates more than 1 hour in the future or before 2000. Record which source was used in `published_at_source`.
- **Reason:**
  - With 5 seconds between requests per host, waiting for the page puts minutes of delay we chose ourselves in front of every article.
  - It would also make articles with a blocked body (D7, D8) unsearchable forever.
  - Staged indexing splits freshness into two clear metrics, discovered to searchable and discovered to body (Q24).
- **Rejected alternatives:**
  - *Wait for the page:* one write per article, but slower and loses blocked articles.
  - *Feed only:* contradicts D3, and gives no canonical URL or body.
- **Weak point to defend:** an article's lexical score rises when its body arrives, so the same query can return different rankings minutes apart. For news, showing the article early is worth this.

---

## D10. How an article's language is determined (Q10)

- **Decision:**
  - Detector: `lingua`, loaded with all of its languages.
  - Run on title and summary at stage 1, and again on title, summary and the start of the body at stage 2.
  - **Short text** (under about 40 letters) **or confidence under 0.8:** use the declared language (page `<html lang>`, then the feed config). `language_source = declared`.
  - **Confident and agrees:** `language_source = detected`.
  - **Confident and disagrees:** the detector wins and `language_conflict = true`. Conflicts are counted per feed in `/stats`, because many conflicts point to a config error.
  - **Unsupported language** (no dictionary mapped in the config): keep the article, store the real code, index with the `simple` dictionary. It appears when the caller filters by that language or uses no language filter.
  - **No usable text and no declared language:** `und` (BCP 47 "undetermined").
  - If stage 2 changes the language, the lexical vector is recomputed in the same write.
- **Reason:**
  - Headlines are short, and `lingua` is the most accurate detector on short text among the options. It works offline and gives confidence scores.
  - A per-feed declared language is a sensible fallback but too coarse to trust over a confident detector.
  - Loading all languages is what lets us recognise "unsupported" instead of forcing an Italian article into "French".
  - Keeping unsupported articles avoids silently cutting coverage.
- **Rejected alternatives:**
  - *fastText `lid.176`:* fast and broad, but weaker on very short text, and its Python package is effectively unmaintained, with wheel problems on recent Python versions.
  - *`langdetect`:* gives different answers between runs unless seeded, and is weak on short text.
  - *Declared language only:* wrong for mixed or misconfigured feeds.
  - *Drop unsupported languages:* a silent coverage loss.
- **Weak point to defend:** the 40-letter and 0.8 thresholds are guesses. Every decision is recorded (`language_source`, `language_conflict`) so they can be tuned from data. A test set of about 20 tricky headlines checks them.

---

## D11. What an article's ID is derived from (Q11)

- **Scope:** identity means "these URLs are the same web page". Different outlets carrying the same wire story are near-duplicates, handled at ranking time (Q20), never merged at write time.
- **Decision:**
  1. **Normalize the URL:**
     - lowercase the scheme and host, convert the host to IDNA ASCII;
     - upgrade `http` to `https`;
     - remove the default port and the fragment;
     - remove tracking parameters (a global list plus the source's `url_rules`) and sort the rest;
     - do not strip `www.` or trailing slashes.
  2. `article_id = uuid5(namespace, normalized_url)` at first sight, stored as Postgres `uuid`.
  3. The `article_urls(normalized_url PK, article_id)` table records every URL form seen: feed link, URL after redirects, canonical URL.
  4. **Ingestion:** look up the alias. If found, use its ID. If not, create the article with the uuid5 ID and insert the alias.
  5. **At stage 2:** add the URL after redirects and the canonical URL as aliases. If the canonical URL already belongs to another article, mark the later-discovered one `duplicate_of = <earlier id>` (ties broken by the smallest ID) and move its feed appearances to the survivor. Search excludes duplicates. `GET /articles/{id}` on a duplicate returns the survivor.
- **Reason:**
  - Deterministic IDs make concurrent discovery of the same article by two workers harmless (`ON CONFLICT`), and make replays produce the same IDs.
  - The alias table absorbs tracking parameters, redirects and canonical URLs learned later.
  - A `duplicate_of` pointer is reversible, auditable and writes a single column.
- **Rejected alternatives:**
  - *Hash of the raw link:* breaks with tracking parameters, redirector links, and `http` versus `https`.
  - *Feed GUID:* unique only within one feed, often not a URL, sometimes changes or is reused.
  - *Hash of title and date:* collides on repeated headlines ("Live updates") and changes when a headline is edited.
  - *Canonical URL as the ID:* only known after stage 2.
  - *Auto-increment ID plus aliases:* concurrent discovery creates two rows unless inserts are serialized, and replays depend on lookups.
  - *Hard merge (copy fields, delete the loser):* destructive and harder to audit or undo, for a case that should be rare after normalization.
- **Weak point to defend:** the ID depends on which URL form was seen first, so two first-seen forms of the same page give two IDs joined by `duplicate_of`. Correct, not tidy. Normalization is covered by a table of tests (URL in, expected key out), because one bad rule can merge articles that should stay separate.

---

## D12. Idempotent writes, and older records never overwriting newer ones (Q12)

- **No duplicates:** deterministic IDs, a primary key on the alias table, `INSERT ... ON CONFLICT` (D11).
- **Ordering, decision:** each stage carries a version taken from the source, never the writer's clock.
  - `feed_version` = item `updated` (Atom), otherwise `published` or `pubDate`. **If the item has neither, it has no version:** inserted once, never updated by the feed stage afterwards. Using poll time as a fallback would increase on every poll and bring back flapping.
  - `page_version` = JSON-LD `dateModified`, otherwise the fetch time. For CC-NEWS records the fetch time is `WARC-Date`.
  - Each stage also stores a content hash (`feed_hash`, `page_hash`).
- **Write rule (per stage, only that stage's columns, see D9):**

  ```sql
  INSERT INTO articles (...) VALUES (...)
  ON CONFLICT (article_id) DO UPDATE SET <this stage's columns> = EXCLUDED.<...>
  WHERE articles.feed_version IS NULL
     OR (EXCLUDED.feed_version > articles.feed_version
         AND EXCLUDED.feed_hash IS DISTINCT FROM articles.feed_hash)
  ```

  Postgres applies this atomically per row, so concurrent workers are safe.
- **Reason:**
  - A replay has the same version, so nothing happens.
  - Two feeds carrying different summaries of the same article without `updated` dates don't flap: the first writer wins and stays.
  - Real edits with a later `updated` or `dateModified` overwrite the old version.
  - A backfilled CC-NEWS page can't overwrite a page fetched today, but can fill the page stage of an article whose fetch is pending or failed. The CC-NEWS adapter applies the same policy checks as the fetcher (`fetch_body`, robots.txt, TDM opt-out), so blocked bodies don't come in through the back door.
  - If search lives in Postgres (Q16), the index update is in the same transaction, so there's no dual-write problem.
- **How it is proven:**
  - Order-independence test: apply a fixed set of records (duplicates, stale versions, tracking-parameter variants) in many random orders and check that the final table is identical every time, and identical to applying them sorted by version.
  - Replay test: apply everything twice and check that row counts and `updated_at` values don't change.
- **Rejected alternatives:**
  - *Last writer wins on processing time:* replays and backfills process old content now, so old content would win. Flaps between feeds.
  - *Content hash only:* detects that something changed, not which version is newer.
- **Weak point to defend:** feeds without `updated` dates hide real edits until the page stage sees a newer `dateModified`. Reported in `/stats` as items whose content hash changed while their version didn't.

---

## D13. Inputs we can't process (Q13)

- **Principle:** one bad item never blocks its feed (each item is processed in its own try block), and nothing disappears without a count.
- **Decision:**
  - **Expected drops** (links outside `article_hosts`, items older than retention, known aliases with nothing new, `304 Not Modified`, non-HTML pages): counters only, in a `feed_polls` table with one row per poll (`items_seen`, `inserted`, `updated`, `unchanged`, `dropped_offsite`, `dropped_too_old`, `rejected`). A blocked body is not a drop: the article is kept and `body_status` records the reason.
  - **Bad data, deterministic** (unparseable feed XML even in tolerant mode, no link or title, URL that can't be normalized, Pydantic contract failure): `rejected_items` with stage, source, reason code, error, raw payload capped at 64 KB, payload hash, first seen, last seen and a count. Unique on (stage, payload hash), so re-polls increment the count. Feed item payloads only, never page HTML (D6). Replayed with `reprocess-rejected --reason X` after a fix, safe because writes are idempotent (D12). Only missing required fields reject. Other problems degrade with a flag (bad date: `published_at_source = discovered`; failed extraction: `body_status = extraction_failed`).
  - **Transient failures** (timeouts, 5xx, 429, DNS, reset connections, database serialization errors):
    - Page fetches retry in `fetch_jobs` (`attempts`, `next_attempt_at`, `last_error`) with exponential backoff, jitter and `Retry-After`. After 5 attempts (about 1 hour) the job is `failed` and `body_status = fetch_failed`, and the article stays searchable from stage 1.
    - Feed polls retry at the next scheduled poll. `sources.consecutive_failures` drives the circuit breaker and appears in `/stats`.
  - **Bugs in our own code** (unexpected exceptions): treated as transient for a few attempts, then quarantined with the exception type. They never crash the worker or loop forever on one item.
  - **HTTP 404 and 410** on article pages are permanent, with one delayed retry for 404 (a page can be in the feed before it is live).
- **Reason:** each category needs a different response. Drops need visibility, not storage. Bad data needs a fix and a replay. Transient failures need patience with a limit. Staged indexing (D9) turns a failed fetch into lower quality, not a missing article.
- **Rejected alternatives:**
  - *Log everything, no quarantine table:* failed inputs can't be queried, counted or replayed.
  - *One dead-letter table for everything:* mixes expected drops, bad data and retriable failures, so nobody can act on it.
- **Weak point to defend:** the categories are our judgement, and some errors are ambiguous (404 before a page is live). Reason codes make reclassifying a category a code change plus a replay.

---

## D14. Where the article schema is defined (Q14)

- **Decision:**
  1. **Contract:** Pydantic models in `schema.py` (`FeedItemRecord` for stage 1, `PageRecord` for stage 2, `SearchResult` for the API). Every adapter produces them. Validation failures go to `rejected_items`.
  2. **Database:** plain, numbered SQL migrations (`migrations/001_init.sql`, ...), applied at startup by a small runner that records them in `schema_migrations`.
  3. **Contract test:** reads `information_schema.columns` in the test database and checks that every field each stage writes exists with a compatible type and nullability.
  4. **Stored raw files:** wrapped in a versioned envelope `{envelope_version, source_id, stage, url, observed_at, content_type, payload}`. The payload is raw bytes, never normalized, so article schema changes don't touch raw files.
  5. **`normalizer_version` on each row:** reprocessing after a normalizer change targets `WHERE normalizer_version < N`.
- **Reason:** the project relies on Postgres-specific features (generated `tsvector` columns, `regconfig`, pgvector, partial indexes, `SKIP LOCKED`) that are clearest in plain SQL. Keeping the wire contract separate from the storage layout lets each change on its own, and the contract test catches drift between them.
- **Rejected alternatives:**
  - *SQLAlchemy with Alembic autogeneration:* handles those Postgres features poorly, so most migrations would be hand-written anyway.
  - *SQLModel (one definition generating the database):* couples the API contract to storage. Every API change becomes a migration.
  - *JSON Schema as the contract:* useful across several languages, unnecessary ceremony in a Python-only project.
- **Weak point to defend:** two definitions can drift, and the test checks columns and types, not meaning. Clear column names and the field-ownership rule (D9) are the protection there.

---

## D15. Source of truth and rebuilds (Q15)

- **Decision:** three layers.
  1. **Raw archive, immutable:** every feed response and fetched page in the D14 envelope.
     - The key is the SHA-256 of the payload, so identical responses are stored once and writes are idempotent.
     - Kept 30 days, because raw HTML is full text (D6).
     - Stored on the local filesystem (Docker volume) behind a `put`/`get` interface with S3-style keys: `raw/{stage}/{source}/{yyyy-mm-dd}/{sha256}.json.gz`.
  2. **`articles` table in Postgres:** the source of truth for serving. Versioned (D12), with `normalizer_version` (D14).
  3. **Search structures** (lexical vector, embeddings): derived from layer 2 and rebuildable.
- **Rebuild procedures:**
  - **Lexical change:** recompute the `tsvector` with a batch `UPDATE` or a migration.
  - **Embedding model change, blue/green switch:** a table per model (`article_embeddings_<model>`, because a pgvector column has a fixed dimension). Fill it in the background, build its HNSW index, switch `active_embedding_model` in config (instant, and instant to reverse), drop the old table later. Always possible because embeddings use only title and summary, kept 24 months.
  - **Normalizer change:** rerun from the raw archive for the last 30 days, targeting `normalizer_version < N`.
- **Reason:** feeds only list their latest items, so an index-only design loses everything older on a rebuild. Without raw payloads, parsing bugs can't be fixed retroactively. Content addressing makes raw writes idempotent like everything else.
- **Rejected alternatives:**
  - *Index as the only copy:* a rebuild needs refetching, which is impossible for items gone from feeds and slow under politeness limits.
  - *Articles table and index without a raw archive:* can't reparse old inputs after a bug fix or an extractor upgrade.
  - *MinIO instead of the filesystem:* closer to production object storage, but one more container and its setup for no functional gain here. The interface keeps the swap cheap.
- **Weak point to defend:** replays only reach back 30 days, a limit set by legal caution, not engineering. The filesystem stands in for object storage and S3 is never actually tested.

---

## D16. The serving store (Q16)

- **Decision:** one store, Postgres 16 with built-in full-text search (`tsvector`, GIN index) and pgvector (HNSW index).
- **Reason:**
  - The index update happens in the same transaction as the write: no dual-write, no outbox, no sync lag. Write-path correctness (D2) is solved by design rather than managed.
  - Filters are SQL `WHERE` clauses, hybrid retrieval fits in one query, and rebuilds are SQL.
  - Per-row language selection (`regconfig` column) is native, which D10 needs.
  - One container to run.
- **Known weaknesses, accepted:**
  - `ts_rank` is not BM25: it has no IDF (how rare a term is in the corpus), so common words weigh as much as rare names.
  - The `german` dictionary doesn't split compound words.
  - Filtered vector search can return too few results without pgvector 0.8 iterative scans (Q19).
  - Mitigations: fusion uses ranks rather than raw scores, the multilingual embedding catches what stemming misses, and the evaluation set measures what's left.
- **Evolution path:** above tens of millions of documents or significant query load, serving moves to OpenSearch, fed by an outbox or change data capture from Postgres, which stays the source of truth. The three layers from D15 keep that move cheap.
- **Rejected alternatives:**
  - *Elasticsearch or OpenSearch next to Postgres:* real BM25 and strong language analyzers, but a second store brings an outbox, lag and consistency bugs (the risk ranked first), 1 to 2 GB of JVM memory, and about 45 minutes or more of setup.
  - *Meilisearch or Typesense:* quick to set up, but less control over scoring, weaker ranking explanations (Q20), and still a second store.
  - *Dedicated vector database (Qdrant, Weaviate):* strong semantic search, weak lexical, and a second store for a part pgvector already covers.
  - *ParadeDB `pg_search` (BM25 in Postgres):* fixes IDF in one store, but its tokenizer is per field, not per row, so three languages need `title_en`, `title_fr` and `title_de` fields, and it's an unfamiliar extension inside the time box. It's the first upgrade to mention.
- **Weak point to defend:** "a search engine without BM25". This was a deliberate trade for write-path correctness within 4 hours, measured by the evaluation set, with a costed upgrade path.

---

## D17. Retrieval approach (Q17)

- **Decision:** hybrid retrieval with Reciprocal Rank Fusion (RRF, `1 / (60 + rank)` per list), 100 candidates per retriever, in one SQL query using CTEs.
  - **Lexical:** `websearch_to_tsquery`. If the caller passes `lang`, the query is parsed with that dictionary only. Otherwise it is parsed with each supported dictionary and the results are ORed, because the query's language is unknown and must match the documents' stemming.
  - **Semantic:** multilingual embeddings with an HNSW index (model in D21).
  - **Ablation:** the evaluation harness runs lexical only, semantic only and hybrid.
- **Reason:**
  - Lexical retrieval handles names, rare entities and numbers, and can return "no results".
  - Semantic retrieval handles paraphrase, synonyms and cross-language queries, but always returns a nearest neighbour.
  - News needs both: names are lexical, topics are semantic.
  - RRF needs no calibration between `ts_rank` and cosine similarity, which are on unrelated scales, has nothing to tune, explains easily ("rank 3 lexical, rank 12 semantic"), and dampens `ts_rank`'s missing IDF (D16).
- **Rejected alternatives:**
  - *Weighted sum of normalized scores:* keeps score magnitudes, but needs normalization and a tuned weight, and is fragile with `ts_rank`'s scale.
  - *Learning to rank:* needs labelled training data we don't have.
  - *Lexical only:* misses paraphrase and other languages.
  - *Semantic only:* fuzzy on names and numbers, and never returns "no match".
- **Weak point to defend:** RRF discards score magnitudes, and its scores are very flat, which constrains how ranking adjustments can be layered on top (D18).

---

## D18. Recency and publisher reliability (Q18)

- **Rule:** recency and trust re-rank candidates. They never retrieve them.
- **Decision:**

  ```
  score          = rrf × recency_factor × trust_factor
  recency_factor = floor + (1 − floor) × 2^(−age_hours / half_life)
  trust_factor   = 0.9 + 0.1 × trust_weight
  ```

  - `freshness` is a caller parameter: `normal` (default, half-life 48h, floor 0.75), `high` (half-life 12h, floor 0.4), `off` (factor = 1).
  - Age is computed from `published_at`. When that date is only our discovery time (`published_at_source = discovered`), the factor at the median age is used, so an unknown date isn't rewarded as brand new.
  - `trust_weight` is an editorial prior in the YAML config, kept within a 10% band so it only breaks near-ties.
  - Every factor is returned in the ranking explanation (D20).
- **Reason:**
  - RRF scores are flat: with k = 60, rank 1 in both lists scores about 0.033 and rank 20 in both scores 0.025, a 1.3× gap. Strong multiplicative boosts would dominate relevance, so the factors are mild and floored.
  - The agent knows its intent ("latest on X" versus background research), so it chooses the freshness level.
  - The trust bias toward large outlets is offset by the per-publisher cap (D20).
- **Rejected alternatives:**
  - *Sort matches by date:* relevance is lost below the first few results.
  - *Default date filter:* kills background queries.
  - *Recency as a third RRF list:* ranking by date loses magnitude (one hour old and three days old can sit at adjacent ranks).
  - *Additive boost:* needs weights scaled to RRF's tiny values. Fragile.
  - *One fixed decay without a caller parameter:* the right decay depends on intent, which only the caller knows.
- **Weak point to defend:** half-life, floor and trust band are judgement calls. About 20 evaluation queries can sanity-check them but not tune them precisely. The structure is what's defended: candidates only, mild factors, controlled by the caller, explained in every result.

---

## D19. Filters and truncated candidate lists (Q19)

- **Decision:**
  - Filters (`lang`, `sources`, `from`, `to`) are applied inside each retriever, before `LIMIT 100`.
  - Lexical: `WHERE` clauses with B-tree indexes on `language`, `source_id`, `published_at`, next to the GIN index.
  - Semantic: pgvector iterative index scans (`SET hnsw.iterative_scan = relaxed_order`, bounded by `hnsw.max_scan_tuples`), checked with `EXPLAIN`.
  - 100 candidates per retriever cover pages of at most 20 results after collapsing and the per-publisher cap (D20).
  - The response reports `candidates_lexical` and `candidates_semantic`, so a short page can be told apart from a truncated one.
  - Pagination is an offset within the fused list, capped at about 100 results deep.
  - Test: a rare filter (small source plus narrow date range) must return every matching article, while the same unfiltered query is dominated by other sources.
- **Reason:** post-filtering a truncated list is how a filter empties results that exist. An HNSW scan filters after it collects `ef_search` neighbours (40 by default), so selective filters starve it. Iterative scans fix this with one setting.
- **Rejected alternatives:**
  - *Partial HNSW index per language:* exact for language, but doesn't extend to source or date filters.
  - *Larger k, then post-filter:* only reduces the problem, and the right k is unknown.
  - *Exact search everywhere:* fine at our scale (milliseconds on tens of thousands of rows), doesn't scale. Kept as the planner's fallback when filters are very selective.
- **Weak point to defend:** `relaxed_order` can return neighbours slightly out of order, a trade of exactness for completeness. It's harmless with rank-based fusion.

---

## D20. Duplicates, diversity and explanations (Q20)

- **Decision:**
  - **Collapsing near-duplicates at query time:** among the fused candidates, group results whose title-and-summary embeddings have cosine similarity ≥ 0.92, or whose normalized titles are identical. The best-ranked article is shown; the others are attached as `also_reported_by: [{source, url, similarity}]`.
  - **Per-publisher cap:** at most 3 results per publisher per page. Further results are pushed down and come back only if the page can't be filled otherwise.
  - **Explanations:** `matched_in` is always returned. `explain=true` adds `lexical_rank`, `semantic_rank`, `rrf_score`, `age_hours`, `recency_factor`, `trust_factor`, `final_score`, `collapsed_count`, `demoted_by_source_cap`. Off by default, because an agent pays for every token.
- **Reason:**
  - Wire copy (AFP, Reuters, AP, dpa) republished at several outlets wastes an agent's context and looks like independent corroboration. Collapsing labels it honestly: near-identical text means one copy, while independent reports of the same event stay separate.
  - The embeddings already exist, and comparing 100 candidates pairwise is trivial.
  - The cap is easy to explain and offsets the trust bias toward large outlets (D18).
  - Explanations make ranking debuggable for callers and feed the evaluation reports.
- **Rejected alternatives:**
  - *MinHash or SimHash clustering at ingestion:* consistent and scalable with a stable story ID, but needs body text (often missing, D8) and cluster-merging logic. Too much for the time box. It's the "left out" upgrade.
  - *MMR for diversity:* more general, but needs a tuned weight and is harder to explain.
  - *No collapsing:* passes wire duplicates straight to the agent.
- **Weak point to defend:** the 0.92 threshold is set by eye on real data, and query-time collapsing gives no stable story ID across queries.

---

## D21. Embedding model (Q21)

- **Decision:** `intfloat/multilingual-e5-small` (MIT licence, about 118M parameters, 384 dimensions).
  - **Where it runs:** in-process in the worker and the API through `sentence-transformers` with CPU-only PyTorch wheels.
  - **Offline:** the model is downloaded when the Docker image is built.
  - **Pinned:** model name plus Hugging Face commit hash, recorded as `model_id` with the embeddings (D15).
  - **What is embedded:** `"passage: " + title + ". " + summary` for articles (the full feed summary, not the 300-character returned version) and `"query: " + q` for queries. A unit test checks the E5 prefixes.
- **Reason:**
  - Trained for retrieval, covers English, French and German plus cross-language matching.
  - About 10–30 ms per query on CPU, a few minutes to embed thousands of short texts.
  - 384 dimensions keeps the HNSW index small.
  - Meets $0, offline, CPU-only and an unrestricted licence.
  - Embedding only title and summary keeps D6 (retention) and D15 (rebuilds) valid.
- **Rejected alternatives:**
  - *API models (OpenAI, Cohere, Mistral):* not $0, need a network, and send every query to a third party.
  - *`multilingual-e5-base`:* a little better and about twice as slow. The first upgrade if the evaluation shows the small model is weak.
  - *`bge-m3`, `Qwen3-Embedding-0.6B`:* stronger, but 0.6B parameters or more is too slow on CPU for ingestion and queries within the time box.
  - *`paraphrase-multilingual-MiniLM-L12-v2`:* trained on paraphrase, not retrieval.
  - *`jina-embeddings-v3` (CC BY-NC), `EmbeddingGemma` (custom Gemma licence):* licence restrictions.
  - *Separate embedding service (Hugging Face TEI):* cleaner separation and batching, but one more container for no gain at this scale.
- **Weak point to defend:** e5-small is a deliberate floor, and its cross-language matching is moderate. The blue/green switch (D15) turns an upgrade into a background job plus a config change, and the evaluation harness says whether it's worth it.

---

## D22. Query understanding, API and query storage (Q22)

- **History:** the first answer was "explicit parameters plus light rule-based parsing (relative dates, `site:`)". It was challenged and revised to the decision below.
- **Decision:**
  - **Query understanding:** explicit parameters, plus deterministic operators inside `q`: `site:<host or source id>`, `lang:<code>`, `after:<YYYY-MM-DD>`, `before:<YYYY-MM-DD>`. Operators are stripped from `q` before matching and echoed in the response's applied parameters. If an explicit query parameter and an operator conflict, the explicit parameter wins. No natural-language date parsing. `websearch_to_tsquery` also gives quoted phrases and `-exclusion` for free.
  - **Endpoints:**
    - `GET /search`: `q`, `lang`, `sources`, `from`, `to`, `freshness` (`off`, `normal`, `high`), `limit` (at most 20), `offset`, `explain`.
    - `GET /articles/{id}`: follows `duplicate_of`.
    - `GET /sources`: coverage, languages and body coverage per source, so an agent can tell "no results" from "not covered".
    - `GET /stats`: freshness, coverage, queue, rejections.
    - `GET /health`: database, model, age of the last successful poll.
    - Delisting (GDPR) is a CLI command (`delist --url`), not an endpoint, because there is no auth.
  - **Response, top level:** `query`, the applied parameters (defaults included), `results`, `candidates_lexical`, `candidates_semantic`, `index_as_of` (time of the latest indexed article), `took_ms`.
  - **Response, each result:** `id`, `title`, canonical `url`, `source {id, name}`, `published_at`, `published_at_source`, `language`, `summary` (at most 300 characters), `matched_in`, `body_indexed`, `also_reported_by[]`, `score`, `explain{}` when asked.
  - **Query storage:** a `query_log` table (time, `q`, applied parameters, top 10 result IDs, candidate counts, latency), no IP address or caller identity, purged after 30 days by the same job as body text.
- **Reason:**
  - The caller is an LLM that knows its conversation: it fills structured parameters better than a parser second-guessing its text. Natural-language rules misfire silently (time zones, three languages, words that are the topic itself), which is the kind of data error ranked first in D2.
  - Operators are deterministic, unambiguous in every language, visible in the response, and familiar to agents from web search.
  - `index_as_of` and `published_at_source` let the agent state how current and how certain the data is.
  - Stored queries feed the evaluation set and latency figures; 30 days without identifiers keeps GDPR data minimisation.
- **Rejected alternatives:**
  - *LLM-based query understanding:* cost and latency per query, different answers between runs, misreadings, and duplicates what the calling LLM already does.
  - *Light natural-language rules (yesterday, hier, gestern, last week):* time zone ambiguity, three languages to cover, collisions with topical words, and silent wrong filters. Also contradicts D1.
  - *Explicit parameters only:* clean, but operators cost about 15 minutes and are an affordance agents already know.
  - *No query storage:* nothing to build the evaluation set from. *Permanent storage:* fails data minimisation, since agent queries can carry an end user's personal data.
- **Weak point to defend:** a human typing "Airbus last week" gets a lexical match on "last week". The API targets agents, and the README says so.

---

## D23. Evaluating ranking (Q23)

- **Amended by D25:** the set is reduced to about 12 queries with a pool of the top 5 per system (about 100 judgments), labelled after the freshness work in M5. With about 4 queries per language, per-language results are reported as indicative only.
- **Decision:**
  - About 20 queries with graded labels (0, 1, 2), labelled by the author with a small CLI. The mix covers entities, topics, recent events (`freshness=high`), French and German queries, cross-language queries, and queries with filters.
  - **Pooling:** top 10 from lexical only, semantic only and hybrid, merged (about 15 unique articles per query, about 300 judgments).
  - **Labelled metrics:** nDCG@10 (main), P@5, recall@10 relative to the pool. Broken down by language and run for each configuration: lexical, semantic, hybrid, hybrid without body text (D8).
  - **Label-free metrics, on every run:** duplicate rate in the top 10 before and after collapsing, maximum share of one publisher in the top 10, median age of the top 10 per freshness level, zero-result rate, latency p50 and p95.
  - **Reproducibility:** the harness passes an internal `as_of` timestamp (`WHERE indexed_at <= :as_of`), freezing the corpus to the labelling time. Unlabelled articles count as not relevant (standard pooling assumption).
  - **Timing:** query file and harness skeleton right after the first end-to-end checkpoint; labelling once the corpus is thick; a rerun after every ranking change.
- **Reason:** without a measurement set up before tuning, the ranking choices in D17, D18 and D20 are only assertions. Pooling over three systems keeps labelling affordable without favouring one of them. Freezing with `as_of` stops a growing corpus from invalidating the labels.
- **Rejected alternatives:**
  - *LLM as judge:* not $0 through an API, and a local model takes time to set up and judges poorly.
  - *Automatic known-item queries from an article's own text:* trivially solved by lexical search, so the numbers would flatter it.
  - *Label-free metrics only:* show duplicates, diversity and age, but nothing about relevance.
- **Weak point to defend:** 20 queries labelled by the system's author are biased and noisy. They catch regressions and large differences (hybrid versus lexical, with versus without body text), not small tuning gains. Reported with that caveat.

---

## D24. Measuring freshness (Q24)

- **History:** the first answer was "end-to-end delay only, averaged over 24 hours". It was challenged because it separates nothing, hides bursts, and removes the justification of D2, D7 and D9. It was revised to the decision below.
- **Decision:**
  - **Timestamps at every stage:** `published_at`, `discovered_at`, `indexed_at`, `enqueued_at`, `claimed_at`, `fetched_at`, `body_indexed_at`, plus `prev_poll_at` for the feed poll that discovered the article.
  - **Splitting publication to discovery with poll bounds:** an item appeared in the feed between the previous successful poll and the poll that found it.
    - Delay we don't control (publisher feed lag): at least `prev_poll_at − published_at`.
    - Delay we control (waiting for our poll): at most `discovered_at − prev_poll_at`, so never more than the poll interval.
  - **Delays we control, measured exactly:**
    - discovery to searchable (`indexed_at − discovered_at`);
    - queue wait (`claimed_at − enqueued_at`), where politeness spacing and bursts show up;
    - fetch and processing (`body_indexed_at − claimed_at`).
  - **End to end** (`indexed_at − published_at`), as the caller experiences it.
  - **Windows:** p50, p95 and maximum, in 15-minute buckets (`date_bin`) over the last 24 hours, plus 1-hour and 24-hour summaries, globally and per source.
  - **Staleness per source:** `now − max(discovered_at)`, to catch dead feeds and broken parsers that delay metrics can't see.
  - **Data hygiene:** CC-NEWS rows excluded (`ingest_channel`), rows with `published_at_source = discovered` excluded from publication-based metrics, negative delays clamped to zero and counted.
  - **Where:** SQL views over `articles`, `fetch_jobs` and `feed_polls`, served by `/stats` and quoted in the README.
- **Reason:** the question asks to separate controlled from uncontrolled delay and to make bursts visible. Percentiles in short buckets per source do both, while a 24-hour average hides exactly the bursts that matter. The timestamps are needed by the tables anyway, so the extra cost is a few SQL views (about 25 minutes).
- **Rejected alternatives:**
  - *End-to-end only, averaged over 24 hours:* answers neither part of the question.
  - *Middle version (three segments, 1-hour buckets, global only):* cheaper by about 10 minutes, but per-source breakdown and staleness are what catch a single slow or dead source.
- **Weak point to defend:** the uncontrolled delay is a lower bound that relies on publishers' `published_at` being honest. Some backdate to an embargo time or move the date on updates. `published_at_source` and the per-source breakdown expose this without fixing it.

---

## D25. Build order and checkpoints (Q25)

- **Context:** the design Q&A ran from 11:50 to 12:45. Build time runs from 12:50 to 15:50, with the last 10 minutes kept for the README, the final commit and the transcript export.
- **Decision:** build a thin end-to-end slice first, then add depth in priority order.

  | Milestone | Time | Contents | Checkpoint |
  |---|---|---|---|
  | M0 Skeleton | 12:50–13:05 | Docker Compose (`pgvector/pgvector:pg16`), `uv` project, migration runner, full schema in `001_init.sql`, `sources.yaml` with 3 feeds (EN, FR, DE), Pydantic config synced to `sources` | Stack starts, migrations applied |
  | M1 Thin slice | 13:05–13:45 | Feed poll with conditional GET, URL normalization, uuid5 IDs and aliases, versioned stage-1 upsert, `tsvector`, e5 embeddings, basic hybrid `/search` (RRF). Tests: URL normalization table, replay idempotency | **1: one feed indexed and searchable** |
  | M2 Write path | 13:45–14:15 | Order-independence test, `lingua` language rules, `rejected_items`, `feed_polls` counts, raw archive, 20 to 40 feeds, scheduler loop. In the background: CC-NEWS yield spike; query file and evaluation harness with label-free metrics | **2: re-polling idempotent, all feeds running** |
  | M3 Page stage | 14:15–14:55 | `fetch_jobs` and `hosts` (`SKIP LOCKED`), robots.txt and TDM checks, `trafilatura`, stage-2 upsert, canonical aliases and `duplicate_of`, `body_status`, retries | **3: bodies arriving politely**, corpus frozen with `as_of` |
  | M4 Ranking and API | 14:55–15:20 | Filters inside retrievers plus iterative scans, recency and trust, collapsing and per-publisher cap, `explain`, operators, `/articles`, `/sources`, `/stats`, `/health`, `query_log` | Full API |
  | M5 Measurement | 15:20–15:42 | Freshness views (D24) and coverage by reason first; then labelling about 12 queries (top-5 pool, about 100 judgments, about 12 minutes, by the author); then evaluation runs (lexical, semantic, hybrid, without body text) | Numbers for the README |
  | M6 Wrap-up | 15:42–15:50 | README with results and "what I left out" | Submission ready |
  | M7 CC-NEWS | Only if checkpoint 3 is reached by 14:40 and the spike passes its go/no-go | Adapter feeding the shared upsert path | Cut first |

- **Cut order if behind schedule:**
  1. CC-NEWS adapter (the yield spike numbers still go in the README). **[Cut — NO-GO in D5]**
  2. Query operators (D22). **[Built]**
  3. Automatic purge job (SQL and documentation stay). **[Cut — deferred, along with `delist` CLI]**
  4. Evaluation run without body text (coverage numbers stay). **[Built]**
  5. Per-source freshness breakdown and poll bounds (fall back to the middle version of D24). **[Built]**
  6. `/.well-known/tdmrep.json` check (the header check stays). **[Cut — header & meta tag checks built]**
- **Never cut:** idempotency and order-independence tests, stage timestamps, staged indexing, hybrid search, label-free evaluation metrics.
- **Labelling:** about 12 queries with a top-5 pool, labelled by the author after the freshness work in M5 (amends D23).
- **Reason:** a working end-to-end system exists from the first hour, built on the real ID and upsert logic (D2), so every later stage adds depth to something that runs, and running out of time cuts a stage instead of breaking the system.
- **Rejected alternatives:**
  - *Layer by layer:* more depth per part, but risks having no working search near the deadline.
  - *Search first on fixture data:* shows relevance early, but contradicts D2 and means retrofitting the write path.
  - *Labelling 20 queries in parallel with M4:* more labels, but the author would not be reviewing M4 as it is written.
  - *Agent-drafted labels reviewed by the author:* faster, but biases the labels toward what the system already returns.
- **Weak point to defend:** the timetable assumes nothing goes badly wrong. The most likely overruns are the Docker image with PyTorch (slow first build, started in the background during M0) and messy feeds. The clock is checked at each checkpoint against the cut order.
