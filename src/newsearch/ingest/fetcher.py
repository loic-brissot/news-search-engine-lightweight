from __future__ import annotations

import hashlib
import json
import logging
import math
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any, Literal
from urllib.parse import urljoin
from urllib.robotparser import RobotFileParser
from uuid import UUID

import httpx
import psycopg
import trafilatura

from newsearch.config import SourceConfig, SourcesFileConfig, UrlRulesConfig
from newsearch.db import get_connection
from newsearch.lang import normalize_declared_language
from newsearch.schema import BodyStatus, PageRecord
from newsearch.store import RawArchive, upsert_page_data
from newsearch.urls import extract_host, normalize_url

logger = logging.getLogger(__name__)

USER_AGENT = "LinkupNewsBot/0.1 (+https://github.com/newsearch)"
ROBOTS_PRODUCT_TOKEN = "LinkupNewsBot"
DEFAULT_MIN_DELAY_SECONDS = 5
ROBOTS_CACHE_TTL = timedelta(hours=24)
ROBOTS_DISALLOW_ALL_SENTINEL = "__ROBOTS_5XX_DISALLOW__"
MAX_FETCH_ATTEMPTS = 5
MAX_REDIRECTS = 5
MAX_BODY_BYTES = 5 * 1024 * 1024
_MIN_VALID_DATE = datetime(2000, 1, 1, tzinfo=timezone.utc)
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


class OffsiteRedirectError(ValueError):
    """Raised when a redirect leaves the source's allowed article_hosts."""


class TooManyRedirectsError(ValueError):
    """Raised when redirect hops exceed MAX_REDIRECTS."""


class ResponseTooLargeError(ValueError):
    """Raised when response body exceeds MAX_BODY_BYTES."""


@dataclass(frozen=True)
class ClaimedFetchJob:
    job_id: int
    article_id: UUID
    source_id: str
    host: str
    url: str
    attempts: int
    delay_seconds: int
    claimed_at: datetime


@dataclass(frozen=True)
class ExtractedPage:
    body: str
    canonical_url: str | None
    page_published_at: datetime | None
    page_modified_at: datetime | None
    page_lang: str | None


@dataclass(frozen=True)
class FetchOutcome:
    job_id: int
    article_id: UUID
    status: Literal["fetched", "retry_scheduled", "skipped", "failed"]
    body_status: BodyStatus
    error: str | None = None


class _PageHeadParser(HTMLParser):
    """Lightweight HTML parser for <html lang>, <link rel=canonical>, <meta>, and JSON-LD."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.html_lang: str | None = None
        self.canonical_href: str | None = None
        self.tdm_meta_reserved: bool = False
        self.jsonld_blocks: list[str] = []
        self._in_jsonld = False
        self._jsonld_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if tag_l == "html" and self.html_lang is None:
            lang = attr_map.get("lang") or attr_map.get("xml:lang")
            if lang:
                self.html_lang = lang.strip()

        elif tag_l == "link" and self.canonical_href is None:
            rels = {r.strip().lower() for r in attr_map.get("rel", "").split()}
            if "canonical" in rels and attr_map.get("href"):
                self.canonical_href = attr_map["href"].strip()

        elif tag_l == "meta":
            name = attr_map.get("name", "").strip().lower()
            content = attr_map.get("content", "").strip().lower()
            if name == "tdm-reservation" and content in ("1", "true", "yes"):
                self.tdm_meta_reserved = True

        elif tag_l == "script":
            script_type = attr_map.get("type", "").split(";", 1)[0].strip().lower()
            if script_type == "application/ld+json":
                self._in_jsonld = True
                self._jsonld_chunks = []

    def handle_data(self, data: str) -> None:
        if self._in_jsonld:
            self._jsonld_chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_jsonld:
            raw = "".join(self._jsonld_chunks).strip()
            if raw:
                self.jsonld_blocks.append(raw)
            self._in_jsonld = False
            self._jsonld_chunks = []


def _parse_iso_datetime(value: Any, now: datetime) -> datetime | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    if dt < _MIN_VALID_DATE or dt > now + timedelta(hours=1):
        return None
    return dt


def _find_jsonld_dates(node: Any, now: datetime) -> tuple[datetime | None, datetime | None]:
    pub: datetime | None = None
    mod: datetime | None = None

    if isinstance(node, dict):
        if "datePublished" in node:
            pub = _parse_iso_datetime(node.get("datePublished"), now)
        if "dateModified" in node:
            mod = _parse_iso_datetime(node.get("dateModified"), now)
        if pub is not None or mod is not None:
            return pub, mod
        for val in node.values():
            sub_pub, sub_mod = _find_jsonld_dates(val, now)
            pub = pub or sub_pub
            mod = mod or sub_mod
            if pub is not None and mod is not None:
                return pub, mod
    elif isinstance(node, list):
        for item in node:
            sub_pub, sub_mod = _find_jsonld_dates(item, now)
            pub = pub or sub_pub
            mod = mod or sub_mod
            if pub is not None and mod is not None:
                return pub, mod

    return pub, mod


def has_tdm_reservation(headers: httpx.Headers, html_text: str | None = None) -> bool:
    """Return True if tdm-reservation header or <meta name='tdm-reservation'> opts out (D7)."""
    header_val = headers.get("tdm-reservation")
    if header_val is not None and header_val.strip().lower() in ("1", "true", "yes"):
        return True

    if html_text:
        parser = _PageHeadParser()
        try:
            parser.feed(html_text)
            parser.close()
        except Exception:
            return False
        return parser.tdm_meta_reserved

    return False


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> int | None:
    """Parse HTTP Retry-After header (integer seconds or HTTP-date) into delay seconds."""
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.isdigit():
        return max(1, int(raw))
    current = now or datetime.now(timezone.utc)
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return max(1, int((dt - current).total_seconds()))


def compute_backoff_seconds(
    attempts: int,
    *,
    retry_after: int | None = None,
    jitter_fn=random.uniform,
) -> int:
    """Compute retry delay using Retry-After when present, else exponential backoff with jitter."""
    if retry_after is not None:
        return max(1, retry_after)
    base = 30 * (2 ** max(0, attempts - 1))
    jitter = float(jitter_fn(0.0, base * 0.2))
    return max(1, int(base + jitter))


def extract_page_metadata_and_body(
    html_text: str,
    final_url: str,
    *,
    fetched_at: datetime,
    url_rules: UrlRulesConfig | None = None,
) -> ExtractedPage | None:
    """Extract body text (trafilatura), canonical URL, JSON-LD dates, and <html lang>."""
    parser = _PageHeadParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        pass

    strip_params = url_rules.strip_params if url_rules else []
    keep_params = url_rules.keep_params if url_rules else []

    canonical_url: str | None = None
    if parser.canonical_href:
        resolved = urljoin(final_url, parser.canonical_href)
        try:
            canonical_url = normalize_url(
                resolved,
                strip_params=strip_params,
                keep_params=keep_params,
            )
        except ValueError:
            canonical_url = None

    page_published_at: datetime | None = None
    page_modified_at: datetime | None = None
    for block in parser.jsonld_blocks:
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue
        pub, mod = _find_jsonld_dates(data, fetched_at)
        page_published_at = page_published_at or pub
        page_modified_at = page_modified_at or mod

    body = trafilatura.extract(
        html_text,
        url=final_url,
        include_comments=False,
        include_tables=True,
    )
    if not body or not body.strip():
        return None

    return ExtractedPage(
        body=body.strip(),
        canonical_url=canonical_url,
        page_published_at=page_published_at,
        page_modified_at=page_modified_at,
        page_lang=normalize_declared_language(parser.html_lang),
    )


def compute_page_hash(
    body: str,
    canonical_url: str | None,
    page_published_at: datetime | None,
    page_lang: str | None,
) -> str:
    payload = "\x1f".join(
        [
            body,
            canonical_url or "",
            page_published_at.isoformat() if page_published_at else "",
            page_lang or "",
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _parse_robots(robots_txt: str, url: str) -> tuple[bool, int | None]:
    rp = RobotFileParser()
    rp.parse(robots_txt.splitlines())
    allowed = rp.can_fetch(ROBOTS_PRODUCT_TOKEN, url)
    delay = rp.crawl_delay(ROBOTS_PRODUCT_TOKEN)
    crawl_delay = math.ceil(delay) if delay is not None else None
    return allowed, crawl_delay


def check_robots_txt(
    conn: psycopg.Connection,
    client: httpx.Client,
    host: str,
    url: str,
    *,
    now: datetime | None = None,
) -> tuple[bool, int | None]:
    """Check robots.txt for host, using 24h cache in hosts table; 5xx/error means disallow (D7)."""
    current = now or datetime.now(timezone.utc)

    with conn.cursor() as cur:
        cur.execute(
            "SELECT robots_txt, robots_fetched_at, crawl_delay FROM hosts WHERE host = %s",
            (host,),
        )
        row = cur.fetchone()

    if row is not None:
        cached_txt, fetched_at, cached_delay = row
        if fetched_at is not None and (current - fetched_at) < ROBOTS_CACHE_TTL:
            if cached_txt == ROBOTS_DISALLOW_ALL_SENTINEL:
                return False, cached_delay
            return _parse_robots(cached_txt or "", url)

    robots_url = f"https://{host}/robots.txt"
    try:
        resp = client.get(
            robots_url,
            headers={"User-Agent": USER_AGENT},
            follow_redirects=True,
        )
    except httpx.HTTPError as exc:
        logger.warning("robots.txt fetch error for %s: %s (disallowing)", host, exc)
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE hosts
                    SET robots_txt = %s,
                        robots_fetched_at = %s,
                        updated_at = %s
                    WHERE host = %s
                    """,
                    (ROBOTS_DISALLOW_ALL_SENTINEL, current, current, host),
                )
        return False, None

    if resp.status_code >= 500:
        logger.warning("robots.txt for %s returned %d (disallowing)", host, resp.status_code)
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE hosts
                    SET robots_txt = %s,
                        robots_fetched_at = %s,
                        updated_at = %s
                    WHERE host = %s
                    """,
                    (ROBOTS_DISALLOW_ALL_SENTINEL, current, current, host),
                )
        return False, None

    if 400 <= resp.status_code < 500:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE hosts
                    SET robots_txt = '',
                        robots_fetched_at = %s,
                        crawl_delay = NULL,
                        updated_at = %s
                    WHERE host = %s
                    """,
                    (current, current, host),
                )
        return True, None

    robots_txt = resp.text
    allowed, crawl_delay = _parse_robots(robots_txt, url)
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE hosts
                SET robots_txt = %s,
                    robots_fetched_at = %s,
                    crawl_delay = %s::integer,
                    next_allowed_at = CASE
                        WHEN %s::integer IS NOT NULL AND %s::integer > %s::integer
                        THEN GREATEST(next_allowed_at, %s::timestamptz + make_interval(secs => %s::integer))
                        ELSE next_allowed_at
                    END,
                    updated_at = %s
                WHERE host = %s
                """,
                (
                    robots_txt,
                    current,
                    crawl_delay,
                    crawl_delay,
                    crawl_delay,
                    DEFAULT_MIN_DELAY_SECONDS,
                    current,
                    crawl_delay,
                    current,
                    host,
                ),
            )
    return allowed, crawl_delay


def fetch_with_redirect_check(
    client: httpx.Client,
    url: str,
    *,
    allowed_hosts: set[str],
    max_redirects: int = MAX_REDIRECTS,
    max_bytes: int = MAX_BODY_BYTES,
) -> tuple[httpx.Response, str]:
    """GET url following at most max_redirects hops, all staying within allowed_hosts."""
    current_url = url
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"}

    for _ in range(max_redirects + 1):
        resp = client.get(current_url, headers=headers, follow_redirects=False)
        if resp.status_code in _REDIRECT_STATUSES:
            location = resp.headers.get("Location")
            if not location:
                return resp, current_url
            next_url = urljoin(current_url, location)
            try:
                next_host = extract_host(next_url)
            except ValueError as exc:
                raise OffsiteRedirectError(f"Invalid redirect target {next_url!r}") from exc
            if next_host not in allowed_hosts:
                raise OffsiteRedirectError(
                    f"Redirect to {next_host!r} outside allowed hosts {sorted(allowed_hosts)}"
                )
            current_url = next_url
            continue

        if len(resp.content) > max_bytes:
            raise ResponseTooLargeError(
                f"Response size {len(resp.content)} exceeds {max_bytes} bytes"
            )
        return resp, current_url

    raise TooManyRedirectsError(f"Exceeded {max_redirects} redirects for {url}")


_CLAIM_JOB_SQL = """
WITH candidate AS (
    SELECT
        j.job_id,
        j.article_id,
        a.source_id,
        j.host,
        j.url,
        j.attempts + 1 AS next_attempts,
        GREATEST(
            %(default_delay)s,
            COALESCE(h.crawl_delay, 0),
            COALESCE(s.min_delay_seconds, 0)
        ) AS delay_seconds
    FROM fetch_jobs j
    JOIN hosts h ON h.host = j.host
    JOIN articles a ON a.article_id = j.article_id
    JOIN sources s ON s.source_id = a.source_id
    WHERE j.state = 'pending'
      AND j.next_attempt_at <= %(now)s
      AND h.next_allowed_at <= %(now)s
      AND (h.circuit_open_until IS NULL OR h.circuit_open_until <= %(now)s)
    ORDER BY j.next_attempt_at ASC, j.job_id ASC
    LIMIT 1
    FOR UPDATE OF j, h SKIP LOCKED
),
upd_host AS (
    UPDATE hosts h
    SET next_allowed_at = %(now)s + make_interval(secs => c.delay_seconds),
        updated_at = %(now)s
    FROM candidate c
    WHERE h.host = c.host
),
upd_job AS (
    UPDATE fetch_jobs j
    SET state = 'claimed',
        claimed_at = %(now)s,
        attempts = c.next_attempts,
        updated_at = %(now)s
    FROM candidate c
    WHERE j.job_id = c.job_id
    RETURNING j.job_id
)
SELECT
    c.job_id,
    c.article_id,
    c.source_id,
    c.host,
    c.url,
    c.next_attempts,
    c.delay_seconds
FROM candidate c
JOIN upd_job u ON u.job_id = c.job_id
"""


def claim_fetch_job(
    conn: psycopg.Connection,
    *,
    now: datetime | None = None,
) -> ClaimedFetchJob | None:
    """Atomically claim one pending fetch_job with SKIP LOCKED for an eligible host (D7)."""
    current = now or datetime.now(timezone.utc)
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                _CLAIM_JOB_SQL,
                {"now": current, "default_delay": DEFAULT_MIN_DELAY_SECONDS},
            )
            row = cur.fetchone()
    if row is None:
        return None

    job_id, article_id, source_id, host, url, attempts, delay_seconds = row
    return ClaimedFetchJob(
        job_id=int(job_id),
        article_id=article_id,
        source_id=source_id,
        host=host,
        url=url,
        attempts=int(attempts),
        delay_seconds=int(delay_seconds),
        claimed_at=current,
    )


def _mark_job_done_with_status(
    conn: psycopg.Connection,
    *,
    job_id: int,
    article_id: UUID,
    body_status: BodyStatus,
    host: str | None = None,
    tdm_reserved: bool | None = None,
    error: str | None = None,
    now: datetime,
) -> None:
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE articles
                SET body_status = %s,
                    updated_at = %s
                WHERE article_id = %s
                """,
                (body_status, now, article_id),
            )
            cur.execute(
                """
                UPDATE fetch_jobs
                SET state = 'done',
                    last_error = %s,
                    updated_at = %s
                WHERE job_id = %s
                """,
                (error, now, job_id),
            )
            if host is not None and tdm_reserved is not None:
                cur.execute(
                    """
                    UPDATE hosts
                    SET tdm_reserved = %s,
                        updated_at = %s
                    WHERE host = %s
                    """,
                    (tdm_reserved, now, host),
                )


def _handle_failure(
    conn: psycopg.Connection,
    *,
    job: ClaimedFetchJob,
    error: str,
    transient: bool,
    retry_after: int | None = None,
    body_status_on_permanent: BodyStatus = "fetch_failed",
    now: datetime,
) -> FetchOutcome:
    if transient and job.attempts < MAX_FETCH_ATTEMPTS:
        delay = compute_backoff_seconds(job.attempts, retry_after=retry_after)
        next_at = now + timedelta(seconds=delay)
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE fetch_jobs
                    SET state = 'pending',
                        next_attempt_at = %s,
                        last_error = %s,
                        updated_at = %s
                    WHERE job_id = %s
                    """,
                    (next_at, error, now, job.job_id),
                )
                cur.execute(
                    """
                    UPDATE hosts
                    SET consecutive_failures = consecutive_failures + 1,
                        next_allowed_at = CASE
                            WHEN %s IS NOT NULL
                            THEN GREATEST(next_allowed_at, %s + make_interval(secs => %s))
                            ELSE next_allowed_at
                        END,
                        updated_at = %s
                    WHERE host = %s
                    """,
                    (retry_after, now, retry_after, now, job.host),
                )
        return FetchOutcome(
            job_id=job.job_id,
            article_id=job.article_id,
            status="retry_scheduled",
            body_status="pending",
            error=error,
        )

    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE articles
                SET body_status = %s,
                    updated_at = %s
                WHERE article_id = %s
                """,
                (body_status_on_permanent, now, job.article_id),
            )
            cur.execute(
                """
                UPDATE fetch_jobs
                SET state = 'failed',
                    last_error = %s,
                    updated_at = %s
                WHERE job_id = %s
                """,
                (error, now, job.job_id),
            )
            cur.execute(
                """
                UPDATE hosts
                SET consecutive_failures = consecutive_failures + 1,
                    updated_at = %s
                WHERE host = %s
                """,
                (now, job.host),
            )

    return FetchOutcome(
        job_id=job.job_id,
        article_id=job.article_id,
        status="failed",
        body_status=body_status_on_permanent,
        error=error,
    )


def process_fetch_job(
    conn: psycopg.Connection,
    client: httpx.Client,
    job: ClaimedFetchJob,
    source: SourceConfig,
    *,
    feed_lang: str | None = None,
    raw_archive: RawArchive | None = None,
    now: datetime | None = None,
) -> FetchOutcome:
    """Execute Stage-2 polite page fetch, extraction, and upsert for a claimed job."""
    current = now or datetime.now(timezone.utc)

    if not source.fetch_body:
        _mark_job_done_with_status(
            conn,
            job_id=job.job_id,
            article_id=job.article_id,
            body_status="disabled_by_config",
            now=current,
        )
        return FetchOutcome(
            job_id=job.job_id,
            article_id=job.article_id,
            status="skipped",
            body_status="disabled_by_config",
        )

    allowed, _crawl_delay = check_robots_txt(conn, client, job.host, job.url, now=current)
    if not allowed:
        _mark_job_done_with_status(
            conn,
            job_id=job.job_id,
            article_id=job.article_id,
            body_status="robots_disallowed",
            now=current,
        )
        return FetchOutcome(
            job_id=job.job_id,
            article_id=job.article_id,
            status="skipped",
            body_status="robots_disallowed",
        )

    allowed_hosts = set(source.article_hosts) | {job.host}
    try:
        resp, raw_final_url = fetch_with_redirect_check(
            client, job.url, allowed_hosts=allowed_hosts
        )
    except httpx.HTTPError as exc:
        return _handle_failure(
            conn,
            job=job,
            error=str(exc),
            transient=True,
            now=current,
        )
    except (OffsiteRedirectError, TooManyRedirectsError, ResponseTooLargeError) as exc:
        return _handle_failure(
            conn,
            job=job,
            error=str(exc),
            transient=False,
            now=current,
        )

    if resp.status_code == 429 or resp.status_code >= 500:
        retry_after = parse_retry_after(resp.headers.get("Retry-After"), now=current)
        return _handle_failure(
            conn,
            job=job,
            error=f"HTTP {resp.status_code}",
            transient=True,
            retry_after=retry_after,
            now=current,
        )

    if resp.status_code == 404:
        # D13: 404 gets one delayed retry (page can appear in feed before live)
        return _handle_failure(
            conn,
            job=job,
            error="HTTP 404",
            transient=(job.attempts == 1),
            now=current,
        )

    if resp.status_code in (401, 402, 403):
        perm_status: BodyStatus = "paywalled" if source.paywalled else "fetch_failed"
        return _handle_failure(
            conn,
            job=job,
            error=f"HTTP {resp.status_code}",
            transient=False,
            body_status_on_permanent=perm_status,
            now=current,
        )

    if resp.status_code >= 400:
        return _handle_failure(
            conn,
            job=job,
            error=f"HTTP {resp.status_code}",
            transient=False,
            now=current,
        )

    content_type = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type and content_type not in ("text/html", "application/xhtml+xml"):
        _mark_job_done_with_status(
            conn,
            job_id=job.job_id,
            article_id=job.article_id,
            body_status="extraction_failed",
            error=f"Unsupported content-type {content_type!r}",
            now=current,
        )
        return FetchOutcome(
            job_id=job.job_id,
            article_id=job.article_id,
            status="skipped",
            body_status="extraction_failed",
            error=f"Unsupported content-type {content_type!r}",
        )

    if raw_archive is not None:
        raw_archive.put(
            stage="page",
            source_id=source.id,
            url=raw_final_url,
            observed_at=current,
            content_type=resp.headers.get("content-type", ""),
            payload=resp.content,
        )

    html_text = resp.text
    if has_tdm_reservation(resp.headers, html_text):
        _mark_job_done_with_status(
            conn,
            job_id=job.job_id,
            article_id=job.article_id,
            body_status="tdm_reserved",
            host=job.host,
            tdm_reserved=True,
            now=current,
        )
        return FetchOutcome(
            job_id=job.job_id,
            article_id=job.article_id,
            status="skipped",
            body_status="tdm_reserved",
        )

    extracted = extract_page_metadata_and_body(
        html_text,
        raw_final_url,
        fetched_at=current,
        url_rules=source.url_rules,
    )
    if extracted is None:
        _mark_job_done_with_status(
            conn,
            job_id=job.job_id,
            article_id=job.article_id,
            body_status="extraction_failed",
            error="Empty extracted body",
            now=current,
        )
        return FetchOutcome(
            job_id=job.job_id,
            article_id=job.article_id,
            status="skipped",
            body_status="extraction_failed",
            error="Empty extracted body",
        )

    final_url = normalize_url(
        raw_final_url,
        strip_params=source.url_rules.strip_params,
        keep_params=source.url_rules.keep_params,
    )
    page_version = extracted.page_modified_at or current
    page_hash = compute_page_hash(
        extracted.body,
        extracted.canonical_url,
        extracted.page_published_at,
        extracted.page_lang,
    )

    page_record = PageRecord(
        article_id=job.article_id,
        source_id=source.id,
        final_url=final_url,
        canonical_url=extracted.canonical_url,
        body=extracted.body,
        page_published_at=extracted.page_published_at,
        page_lang=extracted.page_lang,
        page_version=page_version,
        page_hash=page_hash,
        fetched_at=current,
    )

    upsert_page_data(
        conn,
        page_record,
        feed_lang=feed_lang,
        body_indexed_at=current,
    )

    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE fetch_jobs
                SET state = 'done',
                    last_error = NULL,
                    updated_at = %s
                WHERE job_id = %s
                """,
                (current, job.job_id),
            )
            cur.execute(
                """
                UPDATE hosts
                SET consecutive_failures = 0,
                    circuit_open_until = NULL,
                    updated_at = %s
                WHERE host = %s
                """,
                (current, job.host),
            )

    return FetchOutcome(
        job_id=job.job_id,
        article_id=job.article_id,
        status="fetched",
        body_status="fetched",
    )


def fetch_due_pages(
    database_url: str,
    sources_cfg: SourcesFileConfig,
    *,
    max_jobs: int = 10,
    raw_archive: RawArchive | None = None,
) -> list[FetchOutcome]:
    """Claim and process up to max_jobs eligible fetch_jobs."""
    sources_by_id = {s.id: s for s in sources_cfg.sources}
    outcomes: list[FetchOutcome] = []

    with get_connection(database_url) as conn:
        with httpx.Client(timeout=httpx.Timeout(15.0, connect=5.0)) as client:
            for _ in range(max_jobs):
                job = claim_fetch_job(conn)
                if job is None:
                    break
                source = sources_by_id.get(job.source_id)
                if source is None:
                    _mark_job_done_with_status(
                        conn,
                        job_id=job.job_id,
                        article_id=job.article_id,
                        body_status="disabled_by_config",
                        error=f"Unknown source_id {job.source_id!r}",
                        now=datetime.now(timezone.utc),
                    )
                    continue
                feed_lang = source.feeds[0].language if source.feeds else None
                outcome = process_fetch_job(
                    conn,
                    client,
                    job,
                    source,
                    feed_lang=feed_lang,
                    raw_archive=raw_archive,
                )
                outcomes.append(outcome)

    return outcomes
