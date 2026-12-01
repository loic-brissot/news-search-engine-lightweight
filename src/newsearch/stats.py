from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

import psycopg

from newsearch.schema import (
    BodyCoverageBreakdown,
    BodyCoverageStats,
    DelayBucket,
    DelaySummary,
    ExcludedCounts,
    FreshnessScopeStats,
    FreshnessStats,
    LanguageConflictStats,
    SourceStaleness,
    StatsResponse,
)

DELAY_SEGMENTS: tuple[str, ...] = (
    "pub_to_discovery_uncontrolled",
    "pub_to_discovery_controlled",
    "discovery_to_searchable",
    "queue_wait",
    "fetch_and_processing",
    "end_to_end",
)

PUBLICATION_SEGMENTS: frozenset[str] = frozenset(
    {"pub_to_discovery_uncontrolled", "end_to_end"}
)


@dataclass(frozen=True)
class FreshnessRow:
    """Raw timestamp row for computing freshness delay segments (D24)."""

    source_id: str
    ingest_channel: str
    published_at: Optional[datetime]
    published_at_source: str
    discovered_at: datetime
    prev_poll_at: Optional[datetime]
    indexed_at: Optional[datetime]
    enqueued_at: Optional[datetime]
    claimed_at: Optional[datetime]
    body_indexed_at: Optional[datetime]


@dataclass(frozen=True)
class StalenessRow:
    """Raw per-source staleness row (D24)."""

    source_id: str
    source_name: str
    enabled: bool
    last_poll_at: Optional[datetime]
    last_article_at: Optional[datetime]
    consecutive_failures: int


@dataclass(frozen=True)
class CoverageRow:
    """Aggregated body coverage row (D8)."""

    source_id: str
    language: str
    body_status: str
    count: int


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def floor_to_15min(dt: datetime) -> datetime:
    """Floor a timestamp to the start of its 15-minute UTC bucket."""
    utc = _ensure_utc(dt)
    minute = (utc.minute // 15) * 15
    return utc.replace(minute=minute, second=0, microsecond=0)


def compute_percentile(sorted_values: list[float], q: float) -> float:
    """Linear-interpolation percentile matching Postgres percentile_cont(q)."""
    n = len(sorted_values)
    if n == 0:
        raise ValueError("Cannot compute percentile of empty list")
    if n == 1:
        return float(sorted_values[0])
    pos = q * (n - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    frac = pos - lo
    return float(sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo]))


def summarize_delays(raw_seconds: Iterable[float]) -> DelaySummary:
    """Clamp negative delays to 0.0, count clamped values, and compute p50/p95/max."""
    clamped_values: list[float] = []
    clamped_count = 0
    for val in raw_seconds:
        if val < 0:
            clamped_count += 1
            clamped_values.append(0.0)
        else:
            clamped_values.append(float(val))

    if not clamped_values:
        return DelaySummary(count=0, clamped_count=0, p50=None, p95=None, max=None)

    clamped_values.sort()
    return DelaySummary(
        count=len(clamped_values),
        clamped_count=clamped_count,
        p50=round(compute_percentile(clamped_values, 0.50), 3),
        p95=round(compute_percentile(clamped_values, 0.95), 3),
        max=round(clamped_values[-1], 3),
    )


def _extract_row_delays(row: FreshnessRow) -> dict[str, float]:
    """Compute raw (unclamped) delay seconds for each applicable segment on one row."""
    delays: dict[str, float] = {}
    discovered = _ensure_utc(row.discovered_at)
    is_pub_reliable = row.published_at is not None and row.published_at_source != "discovered"

    if is_pub_reliable and row.prev_poll_at is not None:
        delays["pub_to_discovery_uncontrolled"] = (
            _ensure_utc(row.prev_poll_at) - _ensure_utc(row.published_at)  # type: ignore[arg-type]
        ).total_seconds()

    if row.prev_poll_at is not None:
        delays["pub_to_discovery_controlled"] = (
            discovered - _ensure_utc(row.prev_poll_at)
        ).total_seconds()

    if row.indexed_at is not None:
        delays["discovery_to_searchable"] = (
            _ensure_utc(row.indexed_at) - discovered
        ).total_seconds()

    if row.enqueued_at is not None and row.claimed_at is not None:
        delays["queue_wait"] = (
            _ensure_utc(row.claimed_at) - _ensure_utc(row.enqueued_at)
        ).total_seconds()

    if row.claimed_at is not None and row.body_indexed_at is not None:
        delays["fetch_and_processing"] = (
            _ensure_utc(row.body_indexed_at) - _ensure_utc(row.claimed_at)
        ).total_seconds()

    if is_pub_reliable and row.indexed_at is not None:
        delays["end_to_end"] = (
            _ensure_utc(row.indexed_at) - _ensure_utc(row.published_at)  # type: ignore[arg-type]
        ).total_seconds()

    return delays


def _build_scope_stats(
    entries: list[tuple[datetime, dict[str, float]]],
    *,
    window_1h_start: datetime,
) -> FreshnessScopeStats:
    by_seg_24h: dict[str, list[float]] = {seg: [] for seg in DELAY_SEGMENTS}
    by_seg_1h: dict[str, list[float]] = {seg: [] for seg in DELAY_SEGMENTS}
    buckets: dict[datetime, dict[str, list[float]]] = defaultdict(
        lambda: {seg: [] for seg in DELAY_SEGMENTS}
    )

    for discovered_at, delays in entries:
        bucket_ts = floor_to_15min(discovered_at)
        in_1h = discovered_at >= window_1h_start
        for seg, val in delays.items():
            by_seg_24h[seg].append(val)
            buckets[bucket_ts][seg].append(val)
            if in_1h:
                by_seg_1h[seg].append(val)

    summary_1h = {seg: summarize_delays(by_seg_1h[seg]) for seg in DELAY_SEGMENTS}
    summary_24h = {seg: summarize_delays(by_seg_24h[seg]) for seg in DELAY_SEGMENTS}
    buckets_15m = [
        DelayBucket(
            bucket_start=bucket_ts,
            segments={seg: summarize_delays(seg_vals[seg]) for seg in DELAY_SEGMENTS},
        )
        for bucket_ts, seg_vals in sorted(buckets.items(), key=lambda item: item[0])
    ]
    return FreshnessScopeStats(
        summary_1h=summary_1h,
        summary_24h=summary_24h,
        buckets_15m=buckets_15m,
    )


def compute_freshness_stats(
    rows: Iterable[FreshnessRow],
    *,
    now: Optional[datetime] = None,
) -> tuple[FreshnessStats, ExcludedCounts]:
    """Compute global and per-source 24h freshness stats with 15-minute buckets (D24)."""
    ref_now = _ensure_utc(now or datetime.now(timezone.utc))
    window_24h_start = ref_now - timedelta(hours=24)
    window_1h_start = ref_now - timedelta(hours=1)

    ccnews_count = 0
    discovered_date_count = 0

    global_entries: list[tuple[datetime, dict[str, float]]] = []
    source_entries: dict[str, list[tuple[datetime, dict[str, float]]]] = defaultdict(list)

    for row in rows:
        if row.ingest_channel == "ccnews":
            ccnews_count += 1
            continue

        discovered = _ensure_utc(row.discovered_at)
        if discovered < window_24h_start or discovered > ref_now:
            continue

        if row.published_at_source == "discovered":
            discovered_date_count += 1

        delays = _extract_row_delays(row)
        entry = (discovered, delays)
        global_entries.append(entry)
        source_entries[row.source_id].append(entry)

    global_stats = _build_scope_stats(global_entries, window_1h_start=window_1h_start)
    by_source = {
        src: _build_scope_stats(entries, window_1h_start=window_1h_start)
        for src, entries in sorted(source_entries.items())
    }

    return (
        FreshnessStats(
            window_hours=24,
            bucket_minutes=15,
            global_stats=global_stats,
            by_source=by_source,
        ),
        ExcludedCounts(
            ccnews_articles=ccnews_count,
            discovered_date_articles=discovered_date_count,
        ),
    )


def compute_staleness(
    rows: Iterable[StalenessRow],
    *,
    now: Optional[datetime] = None,
) -> list[SourceStaleness]:
    """Compute per-source staleness from last_poll_at and last_article_at (D24)."""
    ref_now = _ensure_utc(now or datetime.now(timezone.utc))
    result: list[SourceStaleness] = []
    for row in sorted(rows, key=lambda r: r.source_id):
        sec_poll: Optional[float] = None
        if row.last_poll_at is not None:
            sec_poll = round(max(0.0, (ref_now - _ensure_utc(row.last_poll_at)).total_seconds()), 3)

        sec_article: Optional[float] = None
        if row.last_article_at is not None:
            sec_article = round(
                max(0.0, (ref_now - _ensure_utc(row.last_article_at)).total_seconds()), 3
            )

        result.append(
            SourceStaleness(
                source_id=row.source_id,
                source_name=row.source_name,
                enabled=row.enabled,
                last_poll_at=row.last_poll_at,
                seconds_since_last_poll=sec_poll,
                last_article_at=row.last_article_at,
                seconds_since_last_article=sec_article,
                consecutive_failures=row.consecutive_failures,
            )
        )
    return result


def compute_body_coverage(rows: Iterable[CoverageRow]) -> BodyCoverageStats:
    """Compute body coverage globally, by source, by language, and by body_status (D8)."""
    total = 0
    fetched = 0
    global_status: dict[str, int] = defaultdict(int)
    source_status: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    lang_status: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    for row in rows:
        total += row.count
        if row.body_status == "fetched":
            fetched += row.count
        global_status[row.body_status] += row.count
        source_status[row.source_id][row.body_status] += row.count
        lang_status[row.language][row.body_status] += row.count

    def _to_breakdown(status_map: dict[str, int]) -> BodyCoverageBreakdown:
        slice_total = sum(status_map.values())
        slice_fetched = status_map.get("fetched", 0)
        ratio = round(slice_fetched / slice_total, 4) if slice_total > 0 else 0.0
        return BodyCoverageBreakdown(
            total=slice_total,
            fetched=slice_fetched,
            coverage_ratio=ratio,
            by_status=dict(sorted(status_map.items())),
        )

    return BodyCoverageStats(
        total_articles=total,
        fetched_articles=fetched,
        coverage_ratio=round(fetched / total, 4) if total > 0 else 0.0,
        by_status=dict(sorted(global_status.items())),
        by_source={src: _to_breakdown(m) for src, m in sorted(source_status.items())},
        by_language={lang: _to_breakdown(m) for lang, m in sorted(lang_status.items())},
    )


_FRESHNESS_ROWS_SQL = """
SELECT
    a.source_id,
    a.ingest_channel,
    a.published_at,
    a.published_at_source,
    a.discovered_at,
    a.prev_poll_at,
    a.indexed_at,
    fj.enqueued_at,
    fj.claimed_at,
    a.body_indexed_at
FROM articles a
LEFT JOIN fetch_jobs fj ON fj.article_id = a.article_id
WHERE a.ingest_channel = 'ccnews'
   OR a.discovered_at >= %(window_start)s
"""

_STALENESS_ROWS_SQL = """
SELECT
    s.source_id,
    s.name,
    s.enabled,
    s.last_poll_at,
    MAX(a.discovered_at) FILTER (WHERE a.ingest_channel != 'ccnews') AS last_article_at,
    s.consecutive_failures
FROM sources s
LEFT JOIN articles a ON a.source_id = s.source_id
GROUP BY s.source_id, s.name, s.enabled, s.last_poll_at, s.consecutive_failures
ORDER BY s.source_id
"""

_COVERAGE_ROWS_SQL = """
SELECT
    source_id,
    language,
    body_status,
    COUNT(*)::int AS cnt
FROM articles
WHERE duplicate_of IS NULL
GROUP BY source_id, language, body_status
"""

_QUEUE_COUNTS_SQL = """
SELECT state, COUNT(*)::int AS cnt
FROM fetch_jobs
GROUP BY state
"""

_REJECTION_COUNTS_SQL = """
SELECT reason_code, COALESCE(SUM(occurrences), 0)::int AS cnt
FROM rejected_items
GROUP BY reason_code
"""

_LANGUAGE_CONFLICTS_SQL = """
SELECT source_id, COUNT(*)::int AS cnt
FROM articles
WHERE language_conflict = true
  AND duplicate_of IS NULL
GROUP BY source_id
"""


def compute_stats(
    conn: psycopg.Connection,
    *,
    now: Optional[datetime] = None,
) -> StatsResponse:
    """Query Postgres and compute the full /stats payload (D8, D10, D13, D22, D24)."""
    ref_now = _ensure_utc(now or datetime.now(timezone.utc))
    window_start = ref_now - timedelta(hours=24)

    with conn.cursor() as cur:
        cur.execute(_FRESHNESS_ROWS_SQL, {"window_start": window_start})
        freshness_rows = [
            FreshnessRow(
                source_id=r[0],
                ingest_channel=r[1],
                published_at=r[2],
                published_at_source=r[3],
                discovered_at=r[4],
                prev_poll_at=r[5],
                indexed_at=r[6],
                enqueued_at=r[7],
                claimed_at=r[8],
                body_indexed_at=r[9],
            )
            for r in cur.fetchall()
        ]

        cur.execute(_STALENESS_ROWS_SQL)
        staleness_rows = [
            StalenessRow(
                source_id=r[0],
                source_name=r[1],
                enabled=r[2],
                last_poll_at=r[3],
                last_article_at=r[4],
                consecutive_failures=r[5],
            )
            for r in cur.fetchall()
        ]

        cur.execute(_COVERAGE_ROWS_SQL)
        coverage_rows = [
            CoverageRow(source_id=r[0], language=r[1], body_status=r[2], count=r[3])
            for r in cur.fetchall()
        ]

        queue = {"pending": 0, "claimed": 0, "done": 0, "failed": 0}
        cur.execute(_QUEUE_COUNTS_SQL)
        for state, cnt in cur.fetchall():
            queue[state] = cnt

        cur.execute(_REJECTION_COUNTS_SQL)
        rejections = {reason: cnt for reason, cnt in sorted(cur.fetchall())}

        cur.execute(_LANGUAGE_CONFLICTS_SQL)
        conflicts_by_source = {src: cnt for src, cnt in sorted(cur.fetchall())}

    freshness, excluded = compute_freshness_stats(freshness_rows, now=ref_now)
    staleness = compute_staleness(staleness_rows, now=ref_now)
    body_coverage = compute_body_coverage(coverage_rows)

    return StatsResponse(
        generated_at=ref_now,
        freshness=freshness,
        staleness=staleness,
        body_coverage=body_coverage,
        queue=queue,
        rejections=rejections,
        language_conflicts=LanguageConflictStats(
            total=sum(conflicts_by_source.values()),
            by_source=conflicts_by_source,
        ),
        excluded_from_freshness=excluded,
    )
