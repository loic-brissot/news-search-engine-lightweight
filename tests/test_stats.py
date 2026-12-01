from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from newsearch.api import app
from newsearch.migrations import run_migrations
from newsearch.settings import Settings
from newsearch.stats import (
    DELAY_SEGMENTS,
    CoverageRow,
    FreshnessRow,
    StalenessRow,
    compute_body_coverage,
    compute_freshness_stats,
    compute_percentile,
    compute_staleness,
    compute_stats,
    floor_to_15min,
    summarize_delays,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql://newsearch:newsearch@localhost:5432/newsearch",
)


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


def test_percentile_and_clamping():
    assert compute_percentile([10.0], 0.5) == 10.0
    assert compute_percentile([10.0, 20.0, 30.0, 40.0], 0.5) == 25.0
    assert compute_percentile([10.0, 20.0, 30.0, 40.0], 0.95) == pytest.approx(38.5)

    empty = summarize_delays([])
    assert empty.count == 0
    assert empty.clamped_count == 0
    assert empty.p50 is None
    assert empty.p95 is None
    assert empty.max is None

    summary = summarize_delays([-12.5, -0.1, 10.0, 20.0, 100.0])
    assert summary.count == 5
    assert summary.clamped_count == 2
    assert summary.p50 == 10.0
    assert summary.p95 == 84.0
    assert summary.max == 100.0


def test_floor_to_15min():
    dt = datetime(2026, 12, 1, 13, 44, 59, tzinfo=timezone.utc)
    assert floor_to_15min(dt) == datetime(2026, 12, 1, 13, 30, 0, tzinfo=timezone.utc)


def test_poll_bound_split_and_all_delay_segments():
    now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    published = now - timedelta(minutes=20)
    prev_poll = now - timedelta(minutes=12)
    discovered = now - timedelta(minutes=8)
    indexed = discovered + timedelta(seconds=5)
    enqueued = indexed
    claimed = enqueued + timedelta(seconds=15)
    body_indexed = claimed + timedelta(seconds=3)

    row = FreshnessRow(
        source_id="bbc",
        ingest_channel="rss",
        published_at=published,
        published_at_source="feed",
        discovered_at=discovered,
        prev_poll_at=prev_poll,
        indexed_at=indexed,
        enqueued_at=enqueued,
        claimed_at=claimed,
        body_indexed_at=body_indexed,
    )

    freshness, excluded = compute_freshness_stats([row], now=now)
    assert excluded.ccnews_articles == 0
    assert excluded.discovered_date_articles == 0

    g24 = freshness.global_stats.summary_24h
    assert set(g24.keys()) == set(DELAY_SEGMENTS)
    # Uncontrolled: prev_poll - published = 8 minutes = 480s
    assert g24["pub_to_discovery_uncontrolled"].p50 == 480.0
    # Controlled: discovered - prev_poll = 4 minutes = 240s
    assert g24["pub_to_discovery_controlled"].p50 == 240.0
    # Discovery to searchable: 5s
    assert g24["discovery_to_searchable"].p50 == 5.0
    # Queue wait: 15s
    assert g24["queue_wait"].p50 == 15.0
    # Fetch and processing: 3s
    assert g24["fetch_and_processing"].p50 == 3.0
    # End to end: indexed - published = 12m5s = 725s
    assert g24["end_to_end"].p50 == 725.0

    # Per-source and 15-minute bucket checks
    assert "bbc" in freshness.by_source
    bbc_stats = freshness.by_source["bbc"]
    assert len(bbc_stats.buckets_15m) == 1
    assert bbc_stats.buckets_15m[0].bucket_start == datetime(
        2026, 12, 1, 11, 45, 0, tzinfo=timezone.utc
    )
    assert bbc_stats.buckets_15m[0].segments["pub_to_discovery_controlled"].max == 240.0


def test_buckets_and_1h_vs_24h_windows_and_per_source():
    now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    rows = [
        # 2 hours ago (in 24h, not in 1h)
        FreshnessRow(
            source_id="bbc",
            ingest_channel="rss",
            published_at=now - timedelta(hours=2, minutes=10),
            published_at_source="feed",
            discovered_at=now - timedelta(hours=2),
            prev_poll_at=now - timedelta(hours=2, minutes=5),
            indexed_at=now - timedelta(hours=2) + timedelta(seconds=10),
            enqueued_at=None,
            claimed_at=None,
            body_indexed_at=None,
        ),
        # 20 minutes ago (in both 1h and 24h)
        FreshnessRow(
            source_id="dw",
            ingest_channel="rss",
            published_at=now - timedelta(minutes=25),
            published_at_source="jsonld",
            discovered_at=now - timedelta(minutes=20),
            prev_poll_at=now - timedelta(minutes=22),
            indexed_at=now - timedelta(minutes=20) + timedelta(seconds=2),
            enqueued_at=None,
            claimed_at=None,
            body_indexed_at=None,
        ),
        # 25 hours ago (outside 24h window -> ignored)
        FreshnessRow(
            source_id="dw",
            ingest_channel="rss",
            published_at=now - timedelta(hours=25, minutes=5),
            published_at_source="feed",
            discovered_at=now - timedelta(hours=25),
            prev_poll_at=now - timedelta(hours=25, minutes=2),
            indexed_at=now - timedelta(hours=25) + timedelta(seconds=1),
            enqueued_at=None,
            claimed_at=None,
            body_indexed_at=None,
        ),
    ]

    freshness, _ = compute_freshness_stats(rows, now=now)
    assert freshness.global_stats.summary_24h["discovery_to_searchable"].count == 2
    assert freshness.global_stats.summary_24h["discovery_to_searchable"].p50 == 6.0
    assert freshness.global_stats.summary_24h["discovery_to_searchable"].max == 10.0

    assert freshness.global_stats.summary_1h["discovery_to_searchable"].count == 1
    assert freshness.global_stats.summary_1h["discovery_to_searchable"].p50 == 2.0

    assert len(freshness.global_stats.buckets_15m) == 2
    assert freshness.by_source["bbc"].summary_1h["discovery_to_searchable"].count == 0
    assert freshness.by_source["dw"].summary_1h["discovery_to_searchable"].count == 1


def test_exclusions_and_negative_delay_clamping():
    now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    rows = [
        # ccnews row: completely excluded from freshness metrics
        FreshnessRow(
            source_id="bbc",
            ingest_channel="ccnews",
            published_at=now - timedelta(hours=3),
            published_at_source="jsonld",
            discovered_at=now - timedelta(minutes=10),
            prev_poll_at=now - timedelta(minutes=20),
            indexed_at=now - timedelta(minutes=9),
            enqueued_at=None,
            claimed_at=None,
            body_indexed_at=None,
        ),
        # published_at_source == 'discovered': excluded from pub-based metrics only
        FreshnessRow(
            source_id="bbc",
            ingest_channel="rss",
            published_at=now - timedelta(minutes=10),
            published_at_source="discovered",
            discovered_at=now - timedelta(minutes=10),
            prev_poll_at=now - timedelta(minutes=15),
            indexed_at=now - timedelta(minutes=10) + timedelta(seconds=4),
            enqueued_at=None,
            claimed_at=None,
            body_indexed_at=None,
        ),
        # Reliable feed date, but published_at > prev_poll_at (negative uncontrolled delay)
        FreshnessRow(
            source_id="bbc",
            ingest_channel="rss",
            published_at=now - timedelta(minutes=10),
            published_at_source="feed",
            discovered_at=now - timedelta(minutes=5),
            prev_poll_at=now - timedelta(minutes=12),
            indexed_at=now - timedelta(minutes=5) + timedelta(seconds=2),
            enqueued_at=None,
            claimed_at=None,
            body_indexed_at=None,
        ),
    ]

    freshness, excluded = compute_freshness_stats(rows, now=now)
    assert excluded.ccnews_articles == 1
    assert excluded.discovered_date_articles == 1

    g24 = freshness.global_stats.summary_24h
    # Only the 3rd row contributes to publication-based segments, and its uncontrolled delay was -120s -> clamped to 0
    assert g24["pub_to_discovery_uncontrolled"].count == 1
    assert g24["pub_to_discovery_uncontrolled"].clamped_count == 1
    assert g24["pub_to_discovery_uncontrolled"].p50 == 0.0
    assert g24["end_to_end"].count == 1

    # Both non-ccnews rows contribute to non-publication segments
    assert g24["pub_to_discovery_controlled"].count == 2
    assert g24["discovery_to_searchable"].count == 2


def test_staleness_per_source():
    now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    rows = [
        StalenessRow(
            source_id="bbc",
            source_name="BBC News",
            enabled=True,
            last_poll_at=now - timedelta(minutes=3),
            last_article_at=now - timedelta(minutes=15),
            consecutive_failures=0,
        ),
        StalenessRow(
            source_id="stale_src",
            source_name="Stale Source",
            enabled=True,
            last_poll_at=None,
            last_article_at=None,
            consecutive_failures=4,
        ),
    ]

    staleness = compute_staleness(rows, now=now)
    assert [s.source_id for s in staleness] == ["bbc", "stale_src"]
    assert staleness[0].seconds_since_last_poll == 180.0
    assert staleness[0].seconds_since_last_article == 900.0
    assert staleness[1].seconds_since_last_poll is None
    assert staleness[1].seconds_since_last_article is None
    assert staleness[1].consecutive_failures == 4


def test_body_coverage_breakdown():
    rows = [
        CoverageRow(source_id="bbc", language="en", body_status="fetched", count=8),
        CoverageRow(source_id="bbc", language="en", body_status="fetch_failed", count=2),
        CoverageRow(source_id="lemonde", language="fr", body_status="paywalled", count=5),
        CoverageRow(source_id="lemonde", language="fr", body_status="fetched", count=5),
    ]

    cov = compute_body_coverage(rows)
    assert cov.total_articles == 20
    assert cov.fetched_articles == 13
    assert cov.coverage_ratio == 0.65
    assert cov.by_status == {"fetch_failed": 2, "fetched": 13, "paywalled": 5}
    assert cov.by_source["bbc"].coverage_ratio == 0.8
    assert cov.by_source["lemonde"].by_status == {"fetched": 5, "paywalled": 5}
    assert cov.by_language["fr"].coverage_ratio == 0.5


def test_get_stats_endpoint_with_fake_connection():
    now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    expected = compute_stats_mock_payload(now)

    class _DummyConn:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    app.state.settings = Settings(database_url="postgresql://unused")
    with (
        patch("newsearch.api.get_connection", return_value=_DummyConn()),
        patch("newsearch.api.compute_stats", return_value=expected),
    ):
        client = TestClient(app)
        resp = client.get("/stats")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["body_coverage"]["total_articles"] == 2
    assert payload["freshness"]["global_stats"]["summary_24h"]["discovery_to_searchable"]["p50"] == 5.0
    assert payload["staleness"][0]["source_id"] == "bbc"


def compute_stats_mock_payload(now: datetime):
    freshness, excluded = compute_freshness_stats(
        [
            FreshnessRow(
                source_id="bbc",
                ingest_channel="rss",
                published_at=now - timedelta(minutes=15),
                published_at_source="feed",
                discovered_at=now - timedelta(minutes=5),
                prev_poll_at=now - timedelta(minutes=10),
                indexed_at=now - timedelta(minutes=5) + timedelta(seconds=5),
                enqueued_at=now - timedelta(minutes=5) + timedelta(seconds=5),
                claimed_at=now - timedelta(minutes=5) + timedelta(seconds=20),
                body_indexed_at=now - timedelta(minutes=5) + timedelta(seconds=23),
            )
        ],
        now=now,
    )
    staleness = compute_staleness(
        [
            StalenessRow(
                source_id="bbc",
                source_name="BBC News",
                enabled=True,
                last_poll_at=now - timedelta(minutes=2),
                last_article_at=now - timedelta(minutes=5),
                consecutive_failures=0,
            )
        ],
        now=now,
    )
    body_coverage = compute_body_coverage(
        [
            CoverageRow(source_id="bbc", language="en", body_status="fetched", count=1),
            CoverageRow(source_id="bbc", language="en", body_status="paywalled", count=1),
        ]
    )
    from newsearch.schema import LanguageConflictStats, StatsResponse

    return StatsResponse(
        generated_at=now,
        freshness=freshness,
        staleness=staleness,
        body_coverage=body_coverage,
        queue={"pending": 0, "claimed": 0, "done": 1, "failed": 0},
        rejections={"missing_title": 2},
        language_conflicts=LanguageConflictStats(total=0, by_source={}),
        excluded_from_freshness=excluded,
    )


def test_get_stats_postgres_integration(db_conn):
    now = datetime.now(timezone.utc)
    with db_conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO sources (source_id, name, homepage, country, last_poll_at, consecutive_failures)
            VALUES ('bbc', 'BBC News', 'https://www.bbc.com', 'GB', %s, 1)
            """,
            (now - timedelta(minutes=3),),
        )
        cur.execute("INSERT INTO hosts (host) VALUES ('www.bbc.com')")

        art_rss = uuid4()
        art_disc = uuid4()
        art_cc = uuid4()

        cur.execute(
            """
            INSERT INTO articles (
                article_id, source_id, url, title, published_at, published_at_source,
                language, language_source, language_conflict, body_status, ingest_channel,
                discovered_at, prev_poll_at, indexed_at, body_indexed_at
            )
            VALUES
            (%s, 'bbc', 'https://www.bbc.com/1', 'RSS One', %s, 'feed', 'en', 'detected', false, 'fetched', 'rss', %s, %s, %s, %s),
            (%s, 'bbc', 'https://www.bbc.com/2', 'Discovered Date', %s, 'discovered', 'en', 'declared', true, 'paywalled', 'rss', %s, %s, %s, NULL),
            (%s, 'bbc', 'https://www.bbc.com/3', 'CC News', %s, 'jsonld', 'en', 'detected', false, 'fetched', 'ccnews', %s, NULL, %s, NULL)
            """,
            (
                art_rss,
                now - timedelta(minutes=20),
                now - timedelta(minutes=5),
                now - timedelta(minutes=10),
                now - timedelta(minutes=5) + timedelta(seconds=4),
                now - timedelta(minutes=5) + timedelta(seconds=19),
                art_disc,
                now - timedelta(minutes=4),
                now - timedelta(minutes=4),
                now - timedelta(minutes=9),
                now - timedelta(minutes=4) + timedelta(seconds=2),
                art_cc,
                now - timedelta(hours=2),
                now - timedelta(minutes=1),
                now - timedelta(minutes=1),
            ),
        )

        cur.execute(
            """
            INSERT INTO fetch_jobs (article_id, host, url, state, enqueued_at, claimed_at)
            VALUES (%s, 'www.bbc.com', 'https://www.bbc.com/1', 'done', %s, %s)
            """,
            (
                art_rss,
                now - timedelta(minutes=5) + timedelta(seconds=4),
                now - timedelta(minutes=5) + timedelta(seconds=14),
            ),
        )
        cur.execute(
            """
            INSERT INTO rejected_items (stage, source_id, reason_code, error, raw_payload, payload_hash, occurrences)
            VALUES ('feed', 'bbc', 'missing_title', 'title missing', '<item/>', 'abc123', 3)
            """
        )
    db_conn.commit()

    stats = compute_stats(db_conn, now=now)
    assert stats.excluded_from_freshness.ccnews_articles == 1
    assert stats.excluded_from_freshness.discovered_date_articles == 1
    assert stats.freshness.global_stats.summary_24h["pub_to_discovery_uncontrolled"].count == 1
    assert stats.freshness.global_stats.summary_24h["discovery_to_searchable"].count == 2
    assert stats.freshness.global_stats.summary_24h["queue_wait"].p50 == 10.0
    assert stats.freshness.global_stats.summary_24h["fetch_and_processing"].p50 == 5.0
    assert stats.body_coverage.total_articles == 3
    assert stats.body_coverage.by_status == {"fetched": 2, "paywalled": 1}
    assert stats.queue["done"] == 1
    assert stats.rejections == {"missing_title": 3}
    assert stats.language_conflicts.total == 1
    assert stats.language_conflicts.by_source == {"bbc": 1}
    assert stats.staleness[0].consecutive_failures == 1

    app.state.settings = Settings(database_url=TEST_DB_URL)
    client = TestClient(app)
    resp = client.get("/stats")
    assert resp.status_code == 200
    assert resp.json()["body_coverage"]["total_articles"] == 3
