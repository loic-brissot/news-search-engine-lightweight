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


class SearchResult(BaseModel):
    """API search result item (D6, D22)."""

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
    score: float
    lexical_rank: Optional[int] = None
    semantic_rank: Optional[int] = None


class SearchResponse(BaseModel):
    """Top-level GET /search response (D22)."""

    query: str
    applied_params: dict[str, Any]
    results: list[SearchResult]
    candidates_lexical: int
    candidates_semantic: int
    index_as_of: Optional[datetime] = None
    took_ms: int
