from __future__ import annotations

import calendar
import hashlib
import html
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import feedparser
import httpx
import psycopg

from newsearch.config import FeedConfig, SourceConfig
from newsearch.embeddings import DEFAULT_MODEL_NAME
from newsearch.lang import ts_config_for_language
from newsearch.schema import FeedItemRecord
from newsearch.store import upsert_feed_item
from newsearch.urls import article_id_for_url, normalize_url

logger = logging.getLogger(__name__)

USER_AGENT = "LinkupNewsBot/0.1 (+https://github.com/newsearch)"
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_MIN_VALID_DATE = datetime(2000, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class PollResult:
    source_id: str
    feed_url: str
    http_status: int | None
    items_seen: int = 0
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    rejected: int = 0
    error: str | None = None


def strip_html(raw_html: str | None) -> str:
    """Remove HTML tags, decode entities, and collapse whitespace."""
    if not raw_html:
        return ""
    no_tags = _TAG_RE.sub(" ", raw_html)
    unescaped = html.unescape(no_tags)
    return _WS_RE.sub(" ", unescaped).strip()


def truncate_summary(text: str | None, max_chars: int = 300) -> str | None:
    """Truncate summary at a word boundary to at most max_chars characters (D6)."""
    if not text:
        return None
    cleaned = _WS_RE.sub(" ", text).strip()
    if not cleaned:
        return None
    if len(cleaned) <= max_chars:
        return cleaned
    cutoff = cleaned[: max_chars - 3].rsplit(" ", 1)[0].strip()
    if not cutoff:
        cutoff = cleaned[: max_chars - 3].strip()
    return f"{cutoff}..."


def _parse_struct_time(st: Any, now: datetime) -> datetime | None:
    if st is None:
        return None
    try:
        ts = calendar.timegm(st)
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None
    if dt < _MIN_VALID_DATE or dt > now + timedelta(hours=1):
        return None
    return dt


def _compute_feed_hash(title: str, summary: str | None, feed_published_at: datetime | None) -> str:
    payload = "\x1f".join(
        [
            title,
            summary or "",
            feed_published_at.isoformat() if feed_published_at else "",
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _extract_entry_aliases(
    entry: Any,
    primary_norm_url: str,
    *,
    strip_params: list[str],
    keep_params: list[str],
) -> list[str]:
    aliases = [primary_norm_url]
    candidates: list[str] = []

    for link_obj in entry.get("links") or []:
        href = link_obj.get("href") if isinstance(link_obj, dict) else None
        rel = link_obj.get("rel", "alternate") if isinstance(link_obj, dict) else "alternate"
        if href and rel in ("alternate", "canonical", ""):
            candidates.append(href)

    if entry.get("guidislink") and entry.get("id"):
        candidates.append(str(entry["id"]))

    for candidate in candidates:
        try:
            norm = normalize_url(
                candidate,
                strip_params=strip_params,
                keep_params=keep_params,
            )
            if norm not in aliases:
                aliases.append(norm)
        except ValueError:
            continue

    return aliases


def entry_to_feed_item(
    entry: Any,
    *,
    source: SourceConfig,
    feed: FeedConfig,
    discovered_at: datetime,
    prev_poll_at: datetime | None,
) -> FeedItemRecord:
    """Convert a parsed feedparser entry into a validated FeedItemRecord."""
    raw_link = (entry.get("link") or "").strip()
    if not raw_link:
        raise ValueError("Feed entry missing link")

    raw_title = strip_html(entry.get("title"))
    if not raw_title:
        raise ValueError("Feed entry missing title")

    strip_params = source.url_rules.strip_params
    keep_params = source.url_rules.keep_params
    norm_url = normalize_url(raw_link, strip_params=strip_params, keep_params=keep_params)
    aliases = _extract_entry_aliases(
        entry,
        norm_url,
        strip_params=strip_params,
        keep_params=keep_params,
    )
    article_id = article_id_for_url(norm_url)

    raw_summary = entry.get("summary") or entry.get("description") or ""
    clean_summary = strip_html(raw_summary) or None

    feed_published_at = _parse_struct_time(entry.get("published_parsed"), discovered_at)
    feed_updated_at = _parse_struct_time(entry.get("updated_parsed"), discovered_at)
    # D12: feed_version = updated (Atom), otherwise published/pubDate, else None
    feed_version = feed_updated_at or feed_published_at

    if feed_published_at is not None:
        published_at = feed_published_at
        published_at_source = "feed"
    else:
        published_at = discovered_at
        published_at_source = "discovered"

    feed_hash = _compute_feed_hash(raw_title, clean_summary, feed_published_at)
    language = feed.language
    ts_config = ts_config_for_language(language)
    body_status = "pending" if source.fetch_body else "disabled_by_config"

    return FeedItemRecord(
        article_id=article_id,
        source_id=source.id,
        url=norm_url,
        aliases=aliases,
        title=raw_title,
        summary=clean_summary,
        feed_published_at=feed_published_at,
        feed_version=feed_version,
        feed_hash=feed_hash,
        published_at=published_at,
        published_at_source=published_at_source,
        language=language,
        language_source="declared",
        language_conflict=False,
        ts_config=ts_config,
        body_status=body_status,
        ingest_channel="rss",
        discovered_at=discovered_at,
        prev_poll_at=prev_poll_at,
    )


def _record_feed_poll(
    conn: psycopg.Connection,
    result: PollResult,
    *,
    polled_at: datetime,
    prev_poll_at: datetime | None,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO feed_polls (
                source_id, feed_url, polled_at, prev_poll_at, http_status,
                items_seen, inserted, updated, unchanged, rejected, error
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                result.source_id,
                result.feed_url,
                polled_at,
                prev_poll_at,
                result.http_status,
                result.items_seen,
                result.inserted,
                result.updated,
                result.unchanged,
                result.rejected,
                result.error,
            ),
        )
    conn.commit()


def poll_feed(
    conn: psycopg.Connection,
    client: httpx.Client,
    source: SourceConfig,
    feed: FeedConfig,
    model,
    *,
    model_id: str = DEFAULT_MODEL_NAME,
) -> PollResult:
    """Poll a single feed using conditional GET and store items via stage-1 upsert."""
    feed_url = str(feed.url)
    polled_at = datetime.now(timezone.utc)

    with conn.cursor() as cur:
        cur.execute(
            "SELECT etag, last_modified, last_poll_at FROM sources WHERE source_id = %s",
            (source.id,),
        )
        row = cur.fetchone()
    etag, last_modified, prev_poll_at = row if row else (None, None, None)

    headers = {"User-Agent": USER_AGENT}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    try:
        response = client.get(feed_url, headers=headers, follow_redirects=True)
    except httpx.HTTPError as exc:
        logger.warning("Feed fetch failed for %s (%s): %s", source.id, feed_url, exc)
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE sources
                SET last_poll_at = %s,
                    consecutive_failures = consecutive_failures + 1,
                    updated_at = now()
                WHERE source_id = %s
                """,
                (polled_at, source.id),
            )
        conn.commit()
        result = PollResult(
            source_id=source.id,
            feed_url=feed_url,
            http_status=None,
            error=str(exc),
        )
        _record_feed_poll(conn, result, polled_at=polled_at, prev_poll_at=prev_poll_at)
        return result

    if response.status_code == 304:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE sources
                SET last_poll_at = %s,
                    consecutive_failures = 0,
                    updated_at = now()
                WHERE source_id = %s
                """,
                (polled_at, source.id),
            )
        conn.commit()
        result = PollResult(
            source_id=source.id,
            feed_url=feed_url,
            http_status=304,
        )
        _record_feed_poll(conn, result, polled_at=polled_at, prev_poll_at=prev_poll_at)
        return result

    if response.status_code >= 400:
        err = f"HTTP {response.status_code}"
        logger.warning("Feed %s returned %s", feed_url, err)
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE sources
                SET last_poll_at = %s,
                    consecutive_failures = consecutive_failures + 1,
                    updated_at = now()
                WHERE source_id = %s
                """,
                (polled_at, source.id),
            )
        conn.commit()
        result = PollResult(
            source_id=source.id,
            feed_url=feed_url,
            http_status=response.status_code,
            error=err,
        )
        _record_feed_poll(conn, result, polled_at=polled_at, prev_poll_at=prev_poll_at)
        return result

    new_etag = response.headers.get("ETag") or etag
    new_last_modified = response.headers.get("Last-Modified") or last_modified
    parsed = feedparser.parse(response.content)

    inserted = 0
    updated = 0
    unchanged = 0
    rejected = 0
    entries = parsed.get("entries") or []

    for entry in entries:
        try:
            item = entry_to_feed_item(
                entry,
                source=source,
                feed=feed,
                discovered_at=polled_at,
                prev_poll_at=prev_poll_at,
            )
            outcome = upsert_feed_item(conn, item, model, model_id=model_id)
            if outcome.status == "inserted":
                inserted += 1
            elif outcome.status == "updated":
                updated += 1
            else:
                unchanged += 1
        except Exception as exc:
            rejected += 1
            logger.warning("Rejected item from %s (%s): %s", source.id, feed_url, exc)

    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE sources
            SET etag = %s,
                last_modified = %s,
                last_poll_at = %s,
                consecutive_failures = 0,
                updated_at = now()
            WHERE source_id = %s
            """,
            (new_etag, new_last_modified, polled_at, source.id),
        )
    conn.commit()

    result = PollResult(
        source_id=source.id,
        feed_url=feed_url,
        http_status=response.status_code,
        items_seen=len(entries),
        inserted=inserted,
        updated=updated,
        unchanged=unchanged,
        rejected=rejected,
    )
    _record_feed_poll(conn, result, polled_at=polled_at, prev_poll_at=prev_poll_at)
    return result
