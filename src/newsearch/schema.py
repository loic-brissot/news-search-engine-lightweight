from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field

PublishedAtSource = Literal["jsonld", "feed", "discovered"]
LanguageSource = Literal["detected", "declared", "und"]
BodyStatus = Literal[
    "fetched",
    "pending",
    "disabled_by_config",
    "robots_disallowed",
    "tdm_reserved",
    "paywalled",
    "fetch_failed",
    "extraction_failed",
]
IngestChannel = Literal["rss", "ccnews"]


class FeedItemRecord(BaseModel):
    """Stage-1 normalized feed item contract (D9, D14)."""

    article_id: UUID
    source_id: str = Field(min_length=1)
    url: str = Field(min_length=1)
    aliases: list[str] = Field(default_factory=list)
    title: str = Field(min_length=1)
    summary: Optional[str] = None
    feed_published_at: Optional[datetime] = None
    feed_version: Optional[datetime] = None
    feed_hash: str = Field(min_length=1)
    published_at: datetime
    published_at_source: PublishedAtSource
    language: str = Field(min_length=1)
    language_source: LanguageSource = "declared"
    language_conflict: bool = False
    ts_config: str = "simple"
    body_status: BodyStatus = "pending"
    ingest_channel: IngestChannel = "rss"
    discovered_at: datetime
    prev_poll_at: Optional[datetime] = None
    normalizer_version: int = 1


class PageRecord(BaseModel):
    """Stage-2 normalized page extraction contract (D9, D14)."""

    article_id: UUID
    source_id: str = Field(min_length=1)
    final_url: str = Field(min_length=1)
    canonical_url: Optional[str] = None
    body: str = Field(min_length=1)
    page_published_at: Optional[datetime] = None
    page_lang: Optional[str] = None
    page_version: datetime
    page_hash: str = Field(min_length=1)
    fetched_at: datetime


class SearchResultSource(BaseModel):
    id: str
    name: str


class AlsoReportedBy(BaseModel):
    """Collapsed near-duplicate source reference (D20)."""

    source: str
    url: str
    similarity: float


class ExplainInfo(BaseModel):
    """Per-result ranking explanation returned when explain=true (D20)."""

    lexical_rank: Optional[int] = None
    semantic_rank: Optional[int] = None
    rrf_score: float
    age_hours: float
    recency_factor: float
    trust_factor: float
    final_score: float
    collapsed_count: int = 0
    demoted_by_source_cap: bool = False


class SearchResult(BaseModel):
    """API search result item (D6, D20, D22)."""

    id: UUID
    title: str
    url: str
    source: SearchResultSource
    published_at: datetime
    published_at_source: str
    language: str
    summary: Optional[str] = None
    matched_in: list[str] = Field(default_factory=list)
    body_indexed: bool = False
    also_reported_by: list[AlsoReportedBy] = Field(default_factory=list)
    score: float
    lexical_rank: Optional[int] = None
    semantic_rank: Optional[int] = None
    explain: Optional[ExplainInfo] = None


class SearchResponse(BaseModel):
    """Top-level GET /search response (D22)."""

    query: str
    applied_params: dict[str, Any]
    results: list[SearchResult]
    candidates_lexical: int
    candidates_semantic: int
    index_as_of: Optional[datetime] = None
    took_ms: int


class ArticleDetail(BaseModel):
    """GET /articles/{id} response, following duplicate_of and never returning body (D6, D11, D22)."""

    id: UUID
    title: str
    url: str
    canonical_url: Optional[str] = None
    source: SearchResultSource
    published_at: datetime
    published_at_source: PublishedAtSource
    language: str
    language_source: LanguageSource
    summary: Optional[str] = None
    body_status: BodyStatus
    body_indexed: bool = False
    discovered_at: datetime
    indexed_at: datetime


class SourceCoverage(BaseModel):
    """Per-source coverage summary for GET /sources (D8, D22)."""

    source_id: str
    name: str
    homepage: str
    country: str
    enabled: bool
    fetch_body: bool
    paywalled: bool
    trust_weight: float
    languages: list[str] = Field(default_factory=list)
    article_count: int = 0
    body_fetched_count: int = 0
    body_coverage: float = 0.0
    body_status_counts: dict[str, int] = Field(default_factory=dict)
    last_poll_at: Optional[datetime] = None
    latest_article_at: Optional[datetime] = None


class SourcesResponse(BaseModel):
    """Top-level GET /sources response (D22)."""

    sources: list[SourceCoverage]
    total_sources: int
    total_articles: int


class DelaySummary(BaseModel):
    """Percentile summary for a single delay segment (D24)."""

    count: int = 0
    clamped_count: int = 0
    p50: Optional[float] = None
    p95: Optional[float] = None
    max: Optional[float] = None


class DelayBucket(BaseModel):
    """15-minute bucketed delay summary (D24)."""

    bucket_start: datetime
    segments: dict[str, DelaySummary]


class FreshnessScopeStats(BaseModel):
    """Freshness metrics for a scope (global or a single source) (D24)."""

    summary_1h: dict[str, DelaySummary]
    summary_24h: dict[str, DelaySummary]
    buckets_15m: list[DelayBucket]


class FreshnessStats(BaseModel):
    """Global and per-source freshness metrics over 24h (D24)."""

    window_hours: int = 24
    bucket_minutes: int = 15
    global_stats: FreshnessScopeStats
    by_source: dict[str, FreshnessScopeStats]


class SourceStaleness(BaseModel):
    """Per-source staleness metrics (D24)."""

    source_id: str
    source_name: str
    enabled: bool
    last_poll_at: Optional[datetime] = None
    seconds_since_last_poll: Optional[float] = None
    last_article_at: Optional[datetime] = None
    seconds_since_last_article: Optional[float] = None
    consecutive_failures: int = 0


class BodyCoverageBreakdown(BaseModel):
    """Body coverage counts and ratio for a slice (D8)."""

    total: int = 0
    fetched: int = 0
    coverage_ratio: float = 0.0
    by_status: dict[str, int] = Field(default_factory=dict)


class BodyCoverageStats(BaseModel):
    """Body coverage broken down by reason, source, and language (D8)."""

    total_articles: int = 0
    fetched_articles: int = 0
    coverage_ratio: float = 0.0
    by_status: dict[str, int] = Field(default_factory=dict)
    by_source: dict[str, BodyCoverageBreakdown] = Field(default_factory=dict)
    by_language: dict[str, BodyCoverageBreakdown] = Field(default_factory=dict)


class LanguageConflictStats(BaseModel):
    """Language conflict counts (D10)."""

    total: int = 0
    by_source: dict[str, int] = Field(default_factory=dict)


class ExcludedCounts(BaseModel):
    """Counts of rows excluded from freshness/publication metrics (D24)."""

    ccnews_articles: int = 0
    discovered_date_articles: int = 0


class StatsResponse(BaseModel):
    """Top-level GET /stats response (D8, D10, D13, D22, D24)."""

    generated_at: datetime
    freshness: FreshnessStats
    staleness: list[SourceStaleness]
    body_coverage: BodyCoverageStats
    queue: dict[str, int] = Field(default_factory=dict)
    rejections: dict[str, int] = Field(default_factory=dict)
    language_conflicts: LanguageConflictStats
    excluded_from_freshness: ExcludedCounts
