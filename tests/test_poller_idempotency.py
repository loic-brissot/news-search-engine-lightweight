import hashlib
import math
import os
from datetime import datetime, timezone
from pathlib import Path

import httpx
import numpy as np
import psycopg
import pytest

from newsearch.config import FeedConfig, SourceConfig, SourcesFileConfig, sync_sources
from newsearch.embeddings import EMBEDDING_DIM
from newsearch.ingest.poller import poll_feed
from newsearch.migrations import run_migrations
from newsearch.search import search_articles

REPO_ROOT = Path(__file__).resolve().parent.parent
TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql://newsearch:newsearch@localhost:5432/newsearch",
)


class _DeterministicEmbedder:
    """Fast deterministic 384-dim embedder for DB integration tests."""

    def encode(self, text: str, normalize_embeddings: bool = True) -> np.ndarray:
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        vals = np.array(
            [
                ((digest[i % len(digest)] + i) % 256) / 255.0 - 0.5
                for i in range(EMBEDDING_DIM)
            ],
            dtype=np.float32,
        )
        if normalize_embeddings:
            norm = math.sqrt(float(np.sum(vals * vals)))
            if norm > 0:
                vals = vals / norm
        return vals


def _make_rss(items: list[tuple[str, str, str, str]]) -> bytes:
    entries_xml = "\n".join(
        f"""
        <item>
            <title>{title}</title>
            <link>{link}</link>
            <description>{summary}</description>
            <pubDate>{pub_date}</pubDate>
        </item>
        """
        for title, link, summary, pub_date in items
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
        <channel>
            <title>Test Feed</title>
            <link>https://www.bbc.com</link>
            <description>World news</description>
            {entries_xml}
        </channel>
    </rss>
    """.encode("utf-8")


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


def _test_source() -> SourceConfig:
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
    )


def test_poller_replay_idempotency_and_timestamps(db_conn: psycopg.Connection):
    source = _test_source()
    sync_sources(db_conn, SourcesFileConfig(sources=[source]))
    embedder = _DeterministicEmbedder()

    rss_bytes = _make_rss(
        [
            (
                "European summit agrees on energy plan",
                "http://www.bbc.com/news/world-europe-100?utm_source=rss",
                "<p>Leaders met in <b>Brussels</b> to finalize grid investments.</p>",
                "Tue, 01 Dec 2026 10:00:00 GMT",
            ),
            (
                "Pacific storm approaches coastal towns",
                "https://www.bbc.com/news/world-asia-200#top",
                "Forecasters warn of heavy rain and high winds overnight.",
                "Tue, 01 Dec 2026 11:00:00 GMT",
            ),
        ]
    )

    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            content=rss_bytes,
            headers={"ETag": '"v1"', "Last-Modified": "Tue, 01 Dec 2026 11:05:00 GMT"},
        )
    )

    with httpx.Client(transport=transport) as client:
        res1 = poll_feed(db_conn, client, source, source.feeds[0], embedder)
        assert res1.http_status == 200
        assert res1.inserted == 2
        assert res1.updated == 0

        with db_conn.cursor() as cur:
            cur.execute(
                "SELECT article_id, updated_at, discovered_at, indexed_at, tsv IS NOT NULL "
                "FROM articles ORDER BY article_id"
            )
            rows_after_1 = cur.fetchall()
            cur.execute("SELECT count(*) FROM article_urls")
            url_count_1 = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM article_embeddings_e5s")
            emb_count_1 = cur.fetchone()[0]

        assert len(rows_after_1) == 2
        assert url_count_1 == 2
        assert emb_count_1 == 2
        for _aid, _upd, disc, idx, has_tsv in rows_after_1:
            assert disc is not None
            assert idx is not None
            assert has_tsv is True

        # Poll the same feed a second time (without 304) -> row counts and updated_at unchanged
        res2 = poll_feed(db_conn, client, source, source.feeds[0], embedder)
        assert res2.http_status == 200
        assert res2.inserted == 0
        assert res2.updated == 0
        assert res2.unchanged == 2

        with db_conn.cursor() as cur:
            cur.execute(
                "SELECT article_id, updated_at FROM articles ORDER BY article_id"
            )
            rows_after_2 = cur.fetchall()
            cur.execute("SELECT count(*) FROM article_urls")
            url_count_2 = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM article_embeddings_e5s")
            emb_count_2 = cur.fetchone()[0]

        assert [(r[0], r[1]) for r in rows_after_1] == rows_after_2
        assert url_count_2 == url_count_1
        assert emb_count_2 == emb_count_1


def test_poller_conditional_get_304_and_stale_version_protection(db_conn: psycopg.Connection):
    source = _test_source()
    sync_sources(db_conn, SourcesFileConfig(sources=[source]))
    embedder = _DeterministicEmbedder()

    rss_v2 = _make_rss(
        [
            (
                "Summit reaches final deal",
                "https://www.bbc.com/news/world-europe-100",
                "Updated summary after marathon talks.",
                "Tue, 01 Dec 2026 12:00:00 GMT",
            )
        ]
    )
    rss_stale = _make_rss(
        [
            (
                "OLD TITLE SHOULD NOT WIN",
                "https://www.bbc.com/news/world-europe-100?fbclid=track123",
                "Stale summary.",
                "Tue, 01 Dec 2026 09:00:00 GMT",
            )
        ]
    )

    seen_headers: list[dict[str, str]] = []
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        seen_headers.append(dict(request.headers))
        if call_count == 1:
            return httpx.Response(
                200,
                content=rss_v2,
                headers={"ETag": '"etag-2"', "Last-Modified": "Tue, 01 Dec 2026 12:01:00 GMT"},
            )
        if call_count == 2:
            return httpx.Response(304)
        return httpx.Response(200, content=rss_stale, headers={"ETag": '"etag-stale"'})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res1 = poll_feed(db_conn, client, source, source.feeds[0], embedder)
        assert res1.inserted == 1

        # 2nd poll should send If-None-Match & If-Modified-Since and handle 304
        res2 = poll_feed(db_conn, client, source, source.feeds[0], embedder)
        assert res2.http_status == 304
        assert seen_headers[1].get("if-none-match") == '"etag-2"'
        assert seen_headers[1].get("if-modified-since") == "Tue, 01 Dec 2026 12:01:00 GMT"

        # 3rd poll delivers stale version -> must NOT overwrite newer title
        res3 = poll_feed(db_conn, client, source, source.feeds[0], embedder)
        assert res3.unchanged == 1
        assert res3.updated == 0

    with db_conn.cursor() as cur:
        cur.execute("SELECT title FROM articles")
        assert cur.fetchone()[0] == "Summit reaches final deal"

    # Also verify hybrid RRF search works end-to-end against Postgres
    search_resp = search_articles(db_conn, embedder, "Summit deal")
    assert search_resp.candidates_lexical >= 1
    assert search_resp.candidates_semantic >= 1
    assert len(search_resp.results) == 1
    assert search_resp.results[0].title == "Summit reaches final deal"
    assert "title" in search_resp.results[0].matched_in
    assert "semantic" in search_resp.results[0].matched_in
