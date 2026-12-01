from datetime import datetime, timezone
from pathlib import Path

from newsearch.store import ENVELOPE_VERSION, RawArchive


def test_raw_archive_put_and_get_roundtrip(tmp_path: Path):
    archive = RawArchive(tmp_path)
    observed = datetime(2026, 12, 1, 14, 30, 0, tzinfo=timezone.utc)
    raw_bytes = b"<?xml version='1.0'?><rss><channel><title>BBC</title></channel></rss>"

    key = archive.put(
        stage="feed",
        source_id="bbc",
        url="https://feeds.bbci.co.uk/news/world/rss.xml",
        observed_at=observed,
        content_type="application/rss+xml; charset=utf-8",
        payload=raw_bytes,
    )

    expected_sha = RawArchive.payload_sha256(raw_bytes)
    assert key == f"raw/feed/bbc/2026-12-01/{expected_sha}.json.gz"
    assert (tmp_path / key).exists()

    envelope = archive.get(key)
    assert envelope["envelope_version"] == ENVELOPE_VERSION
    assert envelope["source_id"] == "bbc"
    assert envelope["stage"] == "feed"
    assert envelope["url"] == "https://feeds.bbci.co.uk/news/world/rss.xml"
    assert envelope["observed_at"] == observed.isoformat()
    assert envelope["content_type"] == "application/rss+xml; charset=utf-8"
    assert envelope["payload"] == raw_bytes


def test_raw_archive_is_content_addressed_and_idempotent(tmp_path: Path):
    archive = RawArchive(tmp_path)
    observed = datetime(2026, 12, 1, 15, 0, 0, tzinfo=timezone.utc)
    payload = b"<rss>same content</rss>"

    key1 = archive.put(
        stage="feed",
        source_id="france24",
        url="https://www.france24.com/fr/rss",
        observed_at=observed,
        content_type="application/xml",
        payload=payload,
    )
    mtime1 = (tmp_path / key1).stat().st_mtime_ns

    key2 = archive.put(
        stage="feed",
        source_id="france24",
        url="https://www.france24.com/fr/rss",
        observed_at=observed,
        content_type="application/xml",
        payload=payload,
    )
    mtime2 = (tmp_path / key2).stat().st_mtime_ns

    assert key1 == key2
    assert mtime1 == mtime2
