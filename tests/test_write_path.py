import hashlib
import json
import math
import os
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import numpy as np
import psycopg
import pytest

from newsearch.cli import main as cli_main
from newsearch.config import FeedConfig, SourceConfig, SourcesFileConfig, sync_sources
from newsearch.embeddings import EMBEDDING_DIM
from newsearch.ingest.poller import (
    RejectItemError,
    entry_to_feed_item,
    poll_feed,
    replay_rejected_items,
)
from newsearch.migrations import run_migrations
from newsearch.schema import FeedItemRecord
from newsearch.store import RawArchive, upsert_feed_item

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


def test_dateless_entry_produces_none_feed_version():
    source = _test_source()
    feed = source.feeds[0]
    discovered = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)

    item = entry_to_feed_item(
        {
            "title": "Breaking update on transport talks",
            "link": "https://www.bbc.com/news/uk-123",
            "summary": "Ministers are meeting today to discuss rail funding.",
        },
        source=source,
        feed=feed,
        discovered_at=discovered,
        prev_poll_at=None,
    )
    assert item.feed_version is None
    assert item.feed_published_at is None
    assert item.published_at == discovered
    assert item.published_at_source == "discovered"


def test_entry_to_feed_item_records_language_source_and_conflict():
    source = _test_source()
    feed = source.feeds[0]  # declared 'en'
    discovered = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)

    # Short headline -> declared
    short_item = entry_to_feed_item(
        {"title": "Short title", "link": "https://www.bbc.com/news/1"},
        source=source,
        feed=feed,
        discovered_at=discovered,
        prev_poll_at=None,
    )
    assert short_item.language == "en"
    assert short_item.language_source == "declared"
    assert short_item.language_conflict is False

    # Confident French in EN feed -> detected + conflict
    fr_item = entry_to_feed_item(
        {
            "title": "Le gouvernement français annonce un plan ferroviaire ambitieux",
            "link": "https://www.bbc.com/news/2",
            "summary": "Les investissements permettront de moderniser plusieurs lignes régionales.",
        },
        source=source,
        feed=feed,
        discovered_at=discovered,
        prev_poll_at=None,
    )
    assert fr_item.language == "fr"
    assert fr_item.language_source == "detected"
    assert fr_item.language_conflict is True
    assert fr_item.ts_config == "french"


def test_entry_to_feed_item_raises_typed_reject_errors():
    source = _test_source()
    feed = source.feeds[0]
    discovered = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)

    with pytest.raises(RejectItemError) as exc1:
        entry_to_feed_item({"title": "No link"}, source=source, feed=feed, discovered_at=discovered, prev_poll_at=None)
    assert exc1.value.reason_code == "missing_link"

    with pytest.raises(RejectItemError) as exc2:
        entry_to_feed_item({"link": "https://www.bbc.com/news/1"}, source=source, feed=feed, discovered_at=discovered, prev_poll_at=None)
    assert exc2.value.reason_code == "missing_title"

    with pytest.raises(RejectItemError) as exc3:
        entry_to_feed_item({"title": "Bad URL", "link": "ftp://www.bbc.com/file"}, source=source, feed=feed, discovered_at=discovered, prev_poll_at=None)
    assert exc3.value.reason_code == "invalid_url"


def test_poll_feed_stores_raw_response_and_quarantines_without_blocking(tmp_path: Path):
    """Unit test with fake DB cursor verifying RawArchive + quarantine + offsite/old drops."""
    source = _test_source()
    feed = source.feeds[0]
    archive = RawArchive(tmp_path)
    embedder = _DeterministicEmbedder()

    rss_bytes = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>BBC</title>
        <item>
            <title>Missing link item</title>
            <description>Should be quarantined</description>
        </item>
        <item>
            <title>Offsite link</title>
            <link>https://external.example.com/story</link>
            <pubDate>Tue, 01 Dec 2026 10:00:00 GMT</pubDate>
        </item>
        <item>
            <title>Ancient item</title>
            <link>https://www.bbc.com/news/old-1</link>
            <pubDate>Mon, 01 Jan 2024 10:00:00 GMT</pubDate>
        </item>
    </channel></rss>
    """

    transport = httpx.MockTransport(
        lambda _req: httpx.Response(
            200,
            content=rss_bytes,
            headers={"Content-Type": "application/rss+xml"},
        )
    )

    conn = MagicMock()
    cur = MagicMock()
    cur.fetchone.side_effect = [(None, None, None), (1,)]
    conn.cursor.return_value.__enter__.return_value = cur

    with httpx.Client(transport=transport) as client:
        result = poll_feed(
            conn,
            client,
            source,
            feed,
            embedder,
            raw_archive=archive,
        )

    assert result.http_status == 200
    assert result.items_seen == 3
    assert result.rejected == 1
    assert result.dropped_offsite == 1
    assert result.dropped_too_old == 1
    assert result.raw_key is not None
    assert archive.get(result.raw_key)["payload"] == rss_bytes


def test_order_independence_db(db_conn: psycopg.Connection):
    """AC #1: Fixed record set applied in 15 random orders == sorted by version."""
    source = _test_source()
    sync_sources(db_conn, SourcesFileConfig(sources=[source]))
    embedder = _DeterministicEmbedder()
    feed = source.feeds[0]
    base_time = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)

    # Fixed record set: duplicates, stale/newer versions, tracking-param variants, dateless item
    raw_entries = [
        {
            "title": "Climate talks open in Geneva",
            "link": "http://www.bbc.com/news/climate-1?utm_source=rss",
            "summary": "Initial report from delegates.",
            "published_parsed": (base_time).utctimetuple(),
        },
        {
            "title": "Climate talks reach draft agreement",
            "link": "https://www.bbc.com/news/climate-1?fbclid=abc123",
            "summary": "Delegates agreed on a framework after overnight talks.",
            "published_parsed": (base_time).utctimetuple(),
            "updated_parsed": (base_time + timedelta(hours=2)).utctimetuple(),
        },
        # Exact duplicate of v2
        {
            "title": "Climate talks reach draft agreement",
            "link": "https://www.bbc.com/news/climate-1",
            "summary": "Delegates agreed on a framework after overnight talks.",
            "published_parsed": (base_time).utctimetuple(),
            "updated_parsed": (base_time + timedelta(hours=2)).utctimetuple(),
        },
        # Intermediate stale version v1.5
        {
            "title": "Climate talks continue into evening",
            "link": "https://www.bbc.com/news/climate-1?gclid=xyz",
            "summary": "Talks are ongoing.",
            "published_parsed": (base_time).utctimetuple(),
            "updated_parsed": (base_time + timedelta(hours=1)).utctimetuple(),
        },
        # Second article with dateless version (inserted once, identical across duplicates)
        {
            "title": "Briefing note on maritime trade",
            "link": "https://www.bbc.com/news/trade-2",
            "summary": "Shipping volumes rose slightly in November.",
        },
        {
            "title": "Briefing note on maritime trade",
            "link": "https://www.bbc.com/news/trade-2?utm_medium=social",
            "summary": "Shipping volumes rose slightly in November.",
        },
    ]

    records: list[FeedItemRecord] = [
        entry_to_feed_item(
            entry,
            source=source,
            feed=feed,
            discovered_at=base_time,
            prev_poll_at=None,
        )
        for entry in raw_entries
    ]

    def _snapshot() -> tuple[list[tuple], list[tuple]]:
        with db_conn.cursor() as cur:
            cur.execute(
                """
                SELECT article_id, source_id, url, title, summary,
                       feed_published_at, feed_version, feed_hash,
                       published_at, published_at_source,
                       language, language_source, language_conflict, ts_config::text
                FROM articles
                ORDER BY article_id
                """
            )
            articles = cur.fetchall()
            cur.execute(
                "SELECT normalized_url, article_id FROM article_urls ORDER BY normalized_url"
            )
            urls = cur.fetchall()
        return articles, urls

    def _reset_articles():
        with db_conn.cursor() as cur:
            cur.execute("TRUNCATE TABLE article_embeddings_e5s, article_urls, articles CASCADE")
        db_conn.commit()

    sorted_records = sorted(
        records,
        key=lambda r: (r.feed_version is not None, r.feed_version or datetime.min.replace(tzinfo=timezone.utc)),
    )
    for rec in sorted_records:
        upsert_feed_item(db_conn, rec, embedder)
    expected = _snapshot()

    rng = random.Random(42)
    for _ in range(15):
        _reset_articles()
        shuffled = list(records)
        rng.shuffle(shuffled)
        for rec in shuffled:
            upsert_feed_item(db_conn, rec, embedder)
        assert _snapshot() == expected


def test_dateless_item_never_overwritten_db(db_conn: psycopg.Connection):
    """AC #2: Items without updated or published dates are inserted once and never overwritten."""
    source = _test_source()
    sync_sources(db_conn, SourcesFileConfig(sources=[source]))
    embedder = _DeterministicEmbedder()

    rss_1 = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>BBC</title>
        <item>
            <title>Original dateless title</title>
            <link>https://www.bbc.com/news/dateless-1</link>
            <description>Original dateless summary.</description>
        </item>
    </channel></rss>
    """
    rss_2 = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>BBC</title>
        <item>
            <title>Modified dateless title should not overwrite</title>
            <link>https://www.bbc.com/news/dateless-1</link>
            <description>Modified dateless summary.</description>
        </item>
    </channel></rss>
    """

    calls = 0

    def handler(_req):
        nonlocal calls
        calls += 1
        return httpx.Response(200, content=rss_1 if calls == 1 else rss_2)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        r1 = poll_feed(db_conn, client, source, source.feeds[0], embedder)
        assert r1.inserted == 1

        r2 = poll_feed(db_conn, client, source, source.feeds[0], embedder)
        assert r2.inserted == 0
        assert r2.updated == 0
        assert r2.unchanged == 1

    with db_conn.cursor() as cur:
        cur.execute("SELECT title, summary, feed_version, published_at_source FROM articles")
        title, summary, feed_version, pub_src = cur.fetchone()
    assert title == "Original dateless title"
    assert summary == "Original dateless summary."
    assert feed_version is None
    assert pub_src == "discovered"


def test_quarantine_dedup_replay_and_feed_polls_db(db_conn: psycopg.Connection, tmp_path: Path):
    """AC #4, #5, #6: rejected_items dedup + replay, feed_polls outcomes, and RawArchive."""
    source = _test_source()
    sync_sources(db_conn, SourcesFileConfig(sources=[source]))
    embedder = _DeterministicEmbedder()
    archive = RawArchive(tmp_path)

    rss_with_bad_item = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>BBC</title>
        <item>
            <title>Valid article in same feed</title>
            <link>https://www.bbc.com/news/valid-1</link>
            <description>This valid article must still be ingested.</description>
            <pubDate>Tue, 01 Dec 2026 10:00:00 GMT</pubDate>
        </item>
        <item>
            <title>Broken item without link</title>
            <description>Should be quarantined.</description>
        </item>
        <item>
            <title>Offsite article</title>
            <link>https://other-site.example.org/story</link>
            <pubDate>Tue, 01 Dec 2026 10:00:00 GMT</pubDate>
        </item>
    </channel></rss>
    """

    transport = httpx.MockTransport(
        lambda _req: httpx.Response(
            200,
            content=rss_with_bad_item,
            headers={"Content-Type": "application/rss+xml"},
        )
    )
    with httpx.Client(transport=transport) as client:
        res1 = poll_feed(db_conn, client, source, source.feeds[0], embedder, raw_archive=archive)
        assert res1.inserted == 1
        assert res1.rejected == 1
        assert res1.dropped_offsite == 1
        assert res1.raw_key is not None
        assert archive.get(res1.raw_key)["payload"] == rss_with_bad_item

        # Re-poll: rejected item increments occurrences, does not create duplicate row
        res2 = poll_feed(db_conn, client, source, source.feeds[0], embedder, raw_archive=archive)
        assert res2.unchanged == 1
        assert res2.rejected == 1

    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM feed_polls")
        assert cur.fetchone()[0] == 2
        cur.execute(
            "SELECT items_seen, inserted, unchanged, dropped_offsite, rejected "
            "FROM feed_polls ORDER BY poll_id"
        )
        polls = cur.fetchall()
        assert polls == [(3, 1, 0, 1, 1), (3, 0, 1, 1, 1)]

        cur.execute("SELECT id, reason_code, occurrences, raw_payload FROM rejected_items")
        rej_rows = cur.fetchall()
        assert len(rej_rows) == 1
        rej_id, reason_code, occurrences, raw_payload = rej_rows[0]
        assert reason_code == "missing_link"
        assert occurrences == 2

        # Fix the quarantined payload (simulating a parser/data fix) and replay
        fixed = json.loads(raw_payload)
        fixed["entry"]["link"] = "https://www.bbc.com/news/replayed-1"
        cur.execute(
            "UPDATE rejected_items SET raw_payload = %s WHERE id = %s",
            (json.dumps(fixed), rej_id),
        )
    db_conn.commit()

    replay_res = replay_rejected_items(
        db_conn,
        SourcesFileConfig(sources=[source]),
        embedder,
        reason_code="missing_link",
    )
    assert replay_res.attempted == 1
    assert replay_res.replayed == 1
    assert replay_res.still_failed == 0

    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM rejected_items")
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT count(*) FROM articles")
        assert cur.fetchone()[0] == 2
