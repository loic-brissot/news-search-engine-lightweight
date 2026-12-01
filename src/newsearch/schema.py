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
