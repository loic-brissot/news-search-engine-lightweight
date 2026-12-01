import hashlib
import json
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import numpy as np
import psycopg
import pytest
from fastapi.testclient import TestClient

from newsearch.api import app
from newsearch.config import FeedConfig, SourceConfig, SourcesFileConfig, sync_sources
from newsearch.embeddings import EMBEDDING_DIM
from newsearch.ingest.fetcher import (
    MAX_FETCH_ATTEMPTS,
    ROBOTS_DISALLOW_ALL_SENTINEL,
    ClaimedFetchJob,
    check_robots_txt,
    claim_fetch_job,
    compute_backoff_seconds,
    compute_page_hash,
    extract_page_metadata_and_body,
    has_tdm_reservation,
    parse_retry_after,
    process_fetch_job,
)
from newsearch.ingest.poller import entry_to_feed_item, poll_feed
from newsearch.migrations import run_migrations
from newsearch.schema import PageRecord, SearchResponse, SearchResult
from newsearch.search import search_articles
from newsearch.store import RawArchive, upsert_feed_item, upsert_page_data

REPO_ROOT = Path(__file__).resolve().parent.parent
TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql://newsearch:newsearch@localhost:5432/newsearch",
)


class _DeterministicEmbedder:
    def encode(self, text: str, normalize_embeddings: bool = True) -> np.ndarray:
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        vals = np.array(
            [((digest[i % len(digest)] + i) % 256) / 255.0 - 0.5 for i in range(EMBEDDING_DIM)],
            dtype=np.float32,
        )
        if normalize_embeddings:
            norm = math.sqrt(float(np.sum(vals * vals)))
            if norm > 0:
                vals = vals / norm
        return vals


@pytest.fixture()
def db_conn():
    try:
        conn = psycopg.connect(TEST_DB_URL)
    except psycopg.OperationalError as exc:
        pytest.skip(f"Postgres not available at {TEST_DB_URL}: {exc}")

    run_migrations(conn, REPO_ROOT / "migrations")
    with conn.cursor() as cur:
        cur.execute(
            "TRUNCATE TABLE query_log, rejected_items, feed_polls, fetch_jobs, "
            "article_embeddings_e5s, article_urls, articles, hosts, sources CASCADE"
        )
    conn.commit()
    yield conn
    conn.close()


def _test_source(*, fetch_body: bool = True, paywalled: bool = False) -> SourceConfig:
    return SourceConfig(
        id="bbc",
        name="BBC News",
        homepage="https://www.bbc.com",
        country="GB",
        feeds=[
            FeedConfig(
                url="https://feeds.bbci.co.uk/news/world/rss.xml",
                language="en",
                section="world",
                poll_interval=600,
            )
        ],
        article_hosts=["www.bbc.com", "www.bbc.co.uk"],
        fetch_body=fetch_body,
        paywalled=paywalled,
    )


def _sample_html(
    *,
    lang: str = "en",
    canonical: str | None = None,
    date_published: str | None = None,
    date_modified: str | None = None,
    tdm_meta: bool = False,
    body_text: str = (
        "European leaders met in Brussels on Tuesday to agree on a new cross-border "
        "electricity grid investment package aimed at lowering industrial energy costs."
    ),
) -> str:
    canonical_tag = f'<link rel="canonical" href="{canonical}" />' if canonical else ""
    tdm_tag = '<meta name="tdm-reservation" content="1" />' if tdm_meta else ""
    jsonld_obj: dict[str, str] = {"@type": "NewsArticle", "headline": "Energy summit"}
    if date_published:
        jsonld_obj["datePublished"] = date_published
    if date_modified:
        jsonld_obj["dateModified"] = date_modified
    jsonld_tag = f'<script type="application/ld+json">{json.dumps(jsonld_obj)}</script>'

    return f"""<!DOCTYPE html>
<html lang="{lang}">
<head>
  <meta charset="utf-8" />
  <title>Energy summit</title>
  {canonical_tag}
  {tdm_tag}
  {jsonld_tag}
</head>
<body>
  <article>
    <h1>Energy summit</h1>
    <p>{body_text}</p>
    <p>Officials confirmed that construction on the interconnectors will begin next year.</p>
  </article>
</body>
</html>"""


# ---------------------------------------------------------------------------
# Unit tests (no Postgres required)
# ---------------------------------------------------------------------------


def test_robots_txt_cache_24h_and_5xx_disallow():
    now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.url.host == "www.bbc.com":
            return httpx.Response(
                200,
                text="User-agent: *\nDisallow: /private/\nCrawl-delay: 10\n",
            )
        return httpx.Response(503, text="Service Unavailable")

    conn = MagicMock()
    cur = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        # 1. Cache miss -> fetches robots.txt, parses Disallow and Crawl-delay
        cur.fetchone.return_value = None
        allowed, delay = check_robots_txt(
            conn, client, "www.bbc.com", "https://www.bbc.com/news/1", now=now
        )
        assert allowed is True
        assert delay == 10
        assert calls == 1

        # 2. Cache hit within 24h -> no HTTP call, enforces Disallow: /private/
        cur.fetchone.return_value = (
            "User-agent: *\nDisallow: /private/\nCrawl-delay: 10\n",
            now - timedelta(hours=23),
            10,
        )
        allowed_priv, _ = check_robots_txt(
            conn, client, "www.bbc.com", "https://www.bbc.com/private/secret", now=now
        )
        assert allowed_priv is False
        assert calls == 1

        # 3. Cache expired (>= 24h) -> re-fetches
        cur.fetchone.return_value = (
            "User-agent: *\nDisallow: /\n",
            now - timedelta(hours=24, minutes=1),
            None,
        )
        allowed_after, _ = check_robots_txt(
            conn, client, "www.bbc.com", "https://www.bbc.com/news/1", now=now
        )
        assert allowed_after is True
        assert calls == 2

        # 4. 5xx on robots.txt -> disallows everything and caches sentinel
        cur.fetchone.return_value = None
        allowed_5xx, _ = check_robots_txt(
            conn, client, "down.example.com", "https://down.example.com/news/1", now=now
        )
        assert allowed_5xx is False
        assert calls == 3

        # 5. Cached 5xx sentinel -> still disallows without HTTP call
        cur.fetchone.return_value = (ROBOTS_DISALLOW_ALL_SENTINEL, now - timedelta(hours=1), None)
        allowed_cached_5xx, _ = check_robots_txt(
            conn, client, "down.example.com", "https://down.example.com/news/1", now=now
        )
        assert allowed_cached_5xx is False
        assert calls == 3


def test_tdm_reservation_header_and_meta_tag():
    assert has_tdm_reservation(httpx.Headers({"tdm-reservation": "1"})) is True
    assert has_tdm_reservation(httpx.Headers({"TDM-Reservation": "true"})) is True
    assert has_tdm_reservation(httpx.Headers({"tdm-reservation": "0"})) is False

    html_reserved = _sample_html(tdm_meta=True)
    html_open = _sample_html(tdm_meta=False)
    assert has_tdm_reservation(httpx.Headers({}), html_reserved) is True
    assert has_tdm_reservation(httpx.Headers({}), html_open) is False


def test_fetch_body_false_prevents_fetch_in_stage1_and_stage2():
    source_disabled = _test_source(fetch_body=False)
    discovered = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)

    # Stage 1 marks disabled_by_config
    item = entry_to_feed_item(
        {"title": "Policy disabled article", "link": "https://www.bbc.com/news/1"},
        source=source_disabled,
        feed=source_disabled.feeds[0],
        discovered_at=discovered,
        prev_poll_at=None,
    )
    assert item.body_status == "disabled_by_config"

    # Stage 2 makes zero HTTP calls if source has fetch_body=False
    http_called = False

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal http_called
        http_called = True
        return httpx.Response(200, text="<html></html>")

    conn = MagicMock()
    job = ClaimedFetchJob(
        job_id=1,
        article_id=item.article_id,
        source_id="bbc",
        host="www.bbc.com",
        url="https://www.bbc.com/news/1",
        attempts=1,
        delay_seconds=5,
        claimed_at=discovered,
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        outcome = process_fetch_job(conn, client, job, source_disabled, now=discovered)

    assert http_called is False
    assert outcome.status == "skipped"
    assert outcome.body_status == "disabled_by_config"


def test_retry_after_parsing_and_backoff():
    now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    assert parse_retry_after("120", now=now) == 120
    assert parse_retry_after("Tue, 01 Dec 2026 12:03:00 GMT", now=now) == 180
    assert parse_retry_after(None, now=now) is None

    assert compute_backoff_seconds(1, retry_after=90) == 90
    assert compute_backoff_seconds(1, jitter_fn=lambda _a, _b: 0.0) == 30
    assert compute_backoff_seconds(2, jitter_fn=lambda _a, _b: 0.0) == 60
    assert compute_backoff_seconds(3, jitter_fn=lambda _a, _b: 0.0) == 120
    assert compute_backoff_seconds(4, jitter_fn=lambda _a, _b: 0.0) == 240


def test_transient_failures_retry_then_fetch_failed_after_5_attempts():
    source = _test_source()
    now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    article_id = uuid4()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(429, headers={"Retry-After": "45"}, text="Too Many Requests")

    conn = MagicMock()
    cur = MagicMock()
    # robots cache hit (allow all)
    cur.fetchone.return_value = ("User-agent: *\nAllow: /\n", now - timedelta(hours=1), None)
    conn.cursor.return_value.__enter__.return_value = cur

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        # Attempt 1 -> retry_scheduled
        job1 = ClaimedFetchJob(
            job_id=10,
            article_id=article_id,
            source_id="bbc",
            host="www.bbc.com",
            url="https://www.bbc.com/news/retry-1",
            attempts=1,
            delay_seconds=5,
            claimed_at=now,
        )
        out1 = process_fetch_job(conn, client, job1, source, now=now)
        assert out1.status == "retry_scheduled"
        assert out1.body_status == "pending"

        # Attempt 5 (MAX_FETCH_ATTEMPTS) -> fetch_failed
        job5 = ClaimedFetchJob(
            job_id=10,
            article_id=article_id,
            source_id="bbc",
            host="www.bbc.com",
            url="https://www.bbc.com/news/retry-1",
            attempts=MAX_FETCH_ATTEMPTS,
            delay_seconds=5,
            claimed_at=now,
        )
        out5 = process_fetch_job(conn, client, job5, source, now=now)
        assert out5.status == "failed"
        assert out5.body_status == "fetch_failed"


def test_extract_page_metadata_and_body():
    fetched_at = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    html_text = _sample_html(
        lang="en-GB",
        canonical="http://www.bbc.com/news/canonical-story?utm_source=rss",
        date_published="2026-12-01T10:30:00Z",
        date_modified="2026-12-01T11:15:00Z",
    )
    extracted = extract_page_metadata_and_body(
        html_text,
        "https://www.bbc.com/news/redirected-story",
        fetched_at=fetched_at,
    )
    assert extracted is not None
    assert "electricity grid investment" in extracted.body
    assert extracted.canonical_url == "https://www.bbc.com/news/canonical-story"
    assert extracted.page_published_at == datetime(2026, 12, 1, 10, 30, 0, tzinfo=timezone.utc)
    assert extracted.page_modified_at == datetime(2026, 12, 1, 11, 15, 0, tzinfo=timezone.utc)
    assert extracted.page_lang == "en"


def test_api_never_exposes_body_text():
    assert "body" not in SearchResult.model_fields
    assert "body_text" not in SearchResult.model_fields
    assert "body" not in SearchResponse.model_fields
    assert "body_text" not in SearchResponse.model_fields

    resp = SearchResponse(
        query="energy",
        applied_params={"limit": 10, "offset": 0},
        results=[
            SearchResult(
                id=uuid4(),
                title="Energy summit",
                url="https://www.bbc.com/news/1",
                source={"id": "bbc", "name": "BBC News"},
                published_at=datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc),
                published_at_source="jsonld",
                language="en",
                summary="Short feed summary.",
                matched_in=["body", "semantic"],
                body_indexed=True,
                score=0.03,
                lexical_rank=1,
                semantic_rank=1,
            )
        ],
        candidates_lexical=1,
        candidates_semantic=1,
        took_ms=5,
    )
    dumped = resp.model_dump_json()
    assert "body_text" not in dumped
    assert '"body":' not in dumped


# ---------------------------------------------------------------------------
# Postgres integration tests (skipped automatically if Postgres unavailable)
# ---------------------------------------------------------------------------


def test_skip_locked_host_spacing_db(db_conn: psycopg.Connection):
    """AC #1: SKIP LOCKED claims one job per host and enforces >=5s spacing across workers."""
    source = _test_source()
    sync_sources(db_conn, SourcesFileConfig(sources=[source]))
    embedder = _DeterministicEmbedder()
    t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)

    for i in range(2):
        item = entry_to_feed_item(
            {
                "title": f"Article {i}",
                "link": f"https://www.bbc.com/news/spacing-{i}",
                "summary": "Summary text.",
            },
            source=source,
            feed=source.feeds[0],
            discovered_at=t0,
            prev_poll_at=None,
        )
        upsert_feed_item(db_conn, item, embedder, indexed_at=t0)

    # Worker 1 claims first job at t0 -> host next_allowed_at moves to t0 + 5s
    job1 = claim_fetch_job(db_conn, now=t0)
    assert job1 is not None
    assert job1.host == "www.bbc.com"
    assert job1.claimed_at == t0

    # Worker 2 tries at t0 + 2s -> host is still in 5s cooldown -> returns None
    job2_early = claim_fetch_job(db_conn, now=t0 + timedelta(seconds=2))
    assert job2_early is None

    # Worker 2 tries at t0 + 5s -> cooldown passed -> claims second job
    job2 = claim_fetch_job(db_conn, now=t0 + timedelta(seconds=5))
    assert job2 is not None
    assert job2.job_id != job1.job_id
    assert job2.claimed_at == t0 + timedelta(seconds=5)


def test_stage2_page_version_guard_tsv_weight_c_and_timestamps_db(db_conn: psycopg.Connection):
    """AC #4, #6, #7: page-owned columns, page_version guard, tsv weight C, timestamps, API omission."""
    source = _test_source()
    sync_sources(db_conn, SourcesFileConfig(sources=[source]))
    embedder = _DeterministicEmbedder()
    t0 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)

    item = entry_to_feed_item(
        {
            "title": "Brussels summit opens",
            "link": "https://www.bbc.com/news/summit-1",
            "summary": "Leaders gather for annual talks.",
            "published_parsed": t0.utctimetuple(),
        },
        source=source,
        feed=source.feeds[0],
        discovered_at=t0,
        prev_poll_at=None,
    )
    upsert_feed_item(db_conn, item, embedder, indexed_at=t0)

    job = claim_fetch_job(db_conn, now=t0 + timedelta(seconds=10))
    assert job is not None

    html_v2 = _sample_html(
        lang="en",
        canonical="https://www.bbc.com/news/summit-1",
        date_published="2026-12-01T09:30:00Z",
        date_modified="2026-12-01T11:00:00Z",
        body_text="Supercalifragilistic grid interconnector agreement reached in Brussels.",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(
            200,
            text=html_v2,
            headers={"Content-Type": "text/html; charset=utf-8"},
        )

    t_fetch = t0 + timedelta(minutes=5)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        outcome = process_fetch_job(db_conn, client, job, source, feed_lang="en", now=t_fetch)

    assert outcome.status == "fetched"
    assert outcome.body_status == "fetched"

    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT title, summary, body, body_status, published_at_source,
                   fetched_at, body_indexed_at, tsv::text
            FROM articles
            WHERE article_id = %s
            """,
            (item.article_id,),
        )
        title, summary, body, body_status, pub_src, fetched_at, body_indexed_at, tsv_text = (
            cur.fetchone()
        )
        cur.execute(
            "SELECT enqueued_at, claimed_at, state FROM fetch_jobs WHERE article_id = %s",
            (item.article_id,),
        )
        enqueued_at, claimed_at, job_state = cur.fetchone()

    # Feed-owned columns untouched
    assert title == "Brussels summit opens"
    assert summary == "Leaders gather for annual talks."
    # Page-owned columns & derived fields updated
    assert "Supercalifragilistic" in body
    assert body_status == "fetched"
    assert pub_src == "jsonld"
    # AC #7 timestamps recorded
    assert enqueued_at is not None
    assert claimed_at is not None
    assert fetched_at == t_fetch
    assert body_indexed_at == t_fetch
    assert job_state == "done"
    # Weight A on title, B on summary, C on body
    assert "'brussel':1A" in tsv_text or "A" in tsv_text
    assert "C" in tsv_text

    # Stale page_version must NOT overwrite newer page
    stale_body = "Stale body text that must never overwrite."
    stale_page = PageRecord(
        article_id=item.article_id,
        source_id="bbc",
        final_url="https://www.bbc.com/news/summit-1",
        canonical_url="https://www.bbc.com/news/summit-1",
        body=stale_body,
        page_published_at=datetime(2026, 12, 1, 9, 30, 0, tzinfo=timezone.utc),
        page_lang="en",
        page_version=datetime(2026, 12, 1, 10, 30, 0, tzinfo=timezone.utc),
        page_hash=compute_page_hash(stale_body, "https://www.bbc.com/news/summit-1", None, "en"),
        fetched_at=t_fetch + timedelta(minutes=1),
    )
    stale_out = upsert_page_data(db_conn, stale_page, feed_lang="en")
    assert stale_out.status == "unchanged"

    with db_conn.cursor() as cur:
        cur.execute("SELECT body FROM articles WHERE article_id = %s", (item.article_id,))
        assert "Supercalifragilistic" in cur.fetchone()[0]

    # Search matches body-only term and never returns body text
    search_resp = search_articles(db_conn, embedder, "Supercalifragilistic")
    assert len(search_resp.results) == 1
    assert "body" in search_resp.results[0].matched_in
    assert search_resp.results[0].body_indexed is True
    assert "Supercalifragilistic" not in search_resp.model_dump_json()


def test_canonical_and_redirect_aliases_and_duplicate_of_db(db_conn: psycopg.Connection):
    """AC #5: Redirect & canonical URLs become aliases; owned canonical sets duplicate_of."""
    source = _test_source()
    sync_sources(db_conn, SourcesFileConfig(sources=[source]))
    embedder = _DeterministicEmbedder()
    t1 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 1, 11, 0, 0, tzinfo=timezone.utc)

    # Earlier article discovered at t1 with canonical URL
    art1 = entry_to_feed_item(
        {
            "title": "Original canonical story",
            "link": "https://www.bbc.com/news/canonical-100",
            "summary": "First discovery.",
        },
        source=source,
        feed=source.feeds[0],
        discovered_at=t1,
        prev_poll_at=None,
    )
    upsert_feed_item(db_conn, art1, embedder, indexed_at=t1)

    # Later article discovered at t2 with a shortlink that redirects and has canonical -> canonical-100
    art2 = entry_to_feed_item(
        {
            "title": "Duplicate shortlink story",
            "link": "https://www.bbc.com/news/short-200",
            "summary": "Second discovery.",
        },
        source=source,
        feed=source.feeds[0],
        discovered_at=t2,
        prev_poll_at=None,
    )
    upsert_feed_item(db_conn, art2, embedder, indexed_at=t2)

    # Claim art1 first, then art2 after cooldown
    job1 = claim_fetch_job(db_conn, now=t2)
    assert job1 is not None and job1.article_id == art1.article_id
    job2 = claim_fetch_job(db_conn, now=t2 + timedelta(seconds=10))
    assert job2 is not None and job2.article_id == art2.article_id

    html_doc = _sample_html(canonical="https://www.bbc.com/news/canonical-100")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        if request.url.path == "/news/short-200":
            return httpx.Response(
                302,
                headers={"Location": "https://www.bbc.com/news/redirected-200"},
            )
        return httpx.Response(
            200,
            text=html_doc,
            headers={"Content-Type": "text/html"},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        out2 = process_fetch_job(
            db_conn, client, job2, source, feed_lang="en", now=t2 + timedelta(seconds=15)
        )
    assert out2.status == "fetched"

    with db_conn.cursor() as cur:
        cur.execute("SELECT duplicate_of FROM articles WHERE article_id = %s", (art2.article_id,))
        assert cur.fetchone()[0] == art1.article_id

        cur.execute(
            "SELECT article_id FROM article_urls WHERE normalized_url = %s",
            ("https://www.bbc.com/news/redirected-200",),
        )
        assert cur.fetchone()[0] == art2.article_id

    # Search excludes duplicate_of IS NOT NULL
    resp = search_articles(db_conn, embedder, "story")
    returned_ids = {r.id for r in resp.results}
    assert art2.article_id not in returned_ids


def test_5_transient_failures_keep_article_searchable_db(db_conn: psycopg.Connection):
    """AC #3: 5 transient failures -> fetch_failed, article remains searchable from Stage 1."""
    source = _test_source()
    sync_sources(db_conn, SourcesFileConfig(sources=[source]))
    embedder = _DeterministicEmbedder()
    t0 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)

    rss_bytes = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>BBC</title>
        <item>
            <title>Resilient quantum computing breakthrough</title>
            <link>https://www.bbc.com/news/quantum-1</link>
            <description>Researchers announced a new error-correction milestone.</description>
            <pubDate>Tue, 01 Dec 2026 09:00:00 GMT</pubDate>
        </item>
    </channel></rss>"""

    def feed_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=rss_bytes)

    with httpx.Client(transport=httpx.MockTransport(feed_handler)) as client:
        poll_res = poll_feed(db_conn, client, source, source.feeds[0], embedder)
        assert poll_res.inserted == 1

    def page_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(503, headers={"Retry-After": "10"}, text="Busy")

    current_t = t0 + timedelta(minutes=1)
    with httpx.Client(transport=httpx.MockTransport(page_handler)) as client:
        for attempt in range(1, MAX_FETCH_ATTEMPTS + 1):
            job = claim_fetch_job(db_conn, now=current_t)
            assert job is not None
            assert job.attempts == attempt
            out = process_fetch_job(db_conn, client, job, source, now=current_t)
            if attempt < MAX_FETCH_ATTEMPTS:
                assert out.status == "retry_scheduled"
            else:
                assert out.status == "failed"
                assert out.body_status == "fetch_failed"
            current_t += timedelta(seconds=60)

    with db_conn.cursor() as cur:
        cur.execute("SELECT body_status FROM articles")
        assert cur.fetchone()[0] == "fetch_failed"

    # Article is still searchable from Stage 1
    resp = search_articles(db_conn, embedder, "quantum computing")
    assert len(resp.results) == 1
    assert resp.results[0].body_indexed is False
