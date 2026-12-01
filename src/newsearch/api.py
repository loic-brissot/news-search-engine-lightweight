import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional
from uuid import UUID

import psycopg
from fastapi import FastAPI, HTTPException, Query

from newsearch.config import load_sources_config, sync_sources
from newsearch.db import get_connection
from newsearch.embeddings import load_embedding_model, verify_embedding_model
from newsearch.ingest.poller import truncate_summary
from newsearch.migrations import run_migrations
from newsearch.schema import (
    ArticleDetail,
    SearchResponse,
    SearchResultSource,
    SourceCoverage,
    SourcesResponse,
    StatsResponse,
)
from newsearch.search import FreshnessLevel, search_articles
from newsearch.settings import Settings, get_settings
from newsearch.stats import compute_stats

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings: Settings = get_settings()
    sources_cfg = load_sources_config(settings.config_path)

    with get_connection(settings.database_url) as conn:
        applied = run_migrations(conn, settings.migrations_dir)
        synced = sync_sources(conn, sources_cfg)
        logger.info("API startup: applied=%s synced_sources=%d", applied, synced)

    model = load_embedding_model(settings.embedding_model)
    dim = verify_embedding_model(model)
    logger.info("Embedding model verified offline-ready (dim=%d)", dim)

    app.state.settings = settings
    app.state.model = model
    yield


app = FastAPI(title="News Search Engine", version="0.1.0", lifespan=lifespan)


def fetch_article_detail(conn: psycopg.Connection, article_id: UUID) -> ArticleDetail | None:
    """Fetch article details, following duplicate_of pointers to the survivor (D11, D22)."""
    current_id = article_id
    visited: set[UUID] = set()

    with conn.cursor() as cur:
        for _ in range(10):
            if current_id in visited:
                break
            visited.add(current_id)

            cur.execute(
                """
                SELECT
                    a.article_id,
                    a.duplicate_of,
                    a.title,
                    COALESCE(a.canonical_url, a.url) AS url,
                    a.canonical_url,
                    a.source_id,
                    s.name AS source_name,
                    a.published_at,
                    a.published_at_source,
                    a.language,
                    a.language_source,
                    a.summary,
                    a.body_status,
                    a.body IS NOT NULL AS body_indexed,
                    a.discovered_at,
                    a.indexed_at
                FROM articles a
                JOIN sources s ON s.source_id = a.source_id
                WHERE a.article_id = %(article_id)s
                """,
                {"article_id": current_id},
            )
            row = cur.fetchone()
            if row is None:
                return None

            duplicate_of = row[1]
            if duplicate_of is not None:
                current_id = duplicate_of
                continue

            return ArticleDetail(
                id=row[0],
                title=row[2],
                url=row[3],
                canonical_url=row[4],
                source=SearchResultSource(id=row[5], name=row[6]),
                published_at=row[7],
                published_at_source=row[8],
                language=row[9],
                language_source=row[10],
                summary=truncate_summary(row[11], max_chars=300),
                body_status=row[12],
                body_indexed=bool(row[13]),
                discovered_at=row[14],
                indexed_at=row[15],
            )

    return None


def fetch_sources_coverage(conn: psycopg.Connection) -> SourcesResponse:
    """Return coverage, languages, and body coverage per source (D8, D22)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                s.source_id,
                s.name,
                s.homepage,
                s.country,
                s.enabled,
                s.fetch_body,
                s.paywalled,
                s.trust_weight,
                s.feeds,
                s.last_poll_at,
                count(a.article_id)::int AS article_count,
                count(a.article_id) FILTER (WHERE a.body_status = 'fetched')::int AS body_fetched_count,
                max(a.published_at) AS latest_article_at
            FROM sources s
            LEFT JOIN articles a
              ON a.source_id = s.source_id
             AND a.duplicate_of IS NULL
            GROUP BY
                s.source_id,
                s.name,
                s.homepage,
                s.country,
                s.enabled,
                s.fetch_body,
                s.paywalled,
                s.trust_weight,
                s.feeds,
                s.last_poll_at
            ORDER BY s.source_id
            """
        )
        source_rows = cur.fetchall()

        cur.execute(
            """
            SELECT source_id, body_status, count(*)::int
            FROM articles
            WHERE duplicate_of IS NULL
            GROUP BY source_id, body_status
            """
        )
        status_rows = cur.fetchall()

    status_by_source: dict[str, dict[str, int]] = {}
    for src_id, body_status, cnt in status_rows:
        status_by_source.setdefault(src_id, {})[body_status] = int(cnt)

    items: list[SourceCoverage] = []
    total_articles = 0
    for row in source_rows:
        (
            source_id,
            name,
            homepage,
            country,
            enabled,
            fetch_body,
            paywalled,
            trust_weight,
            feeds,
            last_poll_at,
            article_count,
            body_fetched_count,
            latest_article_at,
        ) = row

        langs: list[str] = []
        for feed in feeds or []:
            lang = feed.get("language") if isinstance(feed, dict) else None
            if lang and lang not in langs:
                langs.append(lang)

        coverage = (body_fetched_count / article_count) if article_count > 0 else 0.0
        total_articles += article_count

        items.append(
            SourceCoverage(
                source_id=source_id,
                name=name,
                homepage=homepage,
                country=country,
                enabled=bool(enabled),
                fetch_body=bool(fetch_body),
                paywalled=bool(paywalled),
                trust_weight=float(trust_weight),
                languages=langs,
                article_count=article_count,
                body_fetched_count=body_fetched_count,
                body_coverage=round(coverage, 4),
                body_status_counts=status_by_source.get(source_id, {}),
                last_poll_at=last_poll_at,
                latest_article_at=latest_article_at,
            )
        )

    return SourcesResponse(
        sources=items,
        total_sources=len(items),
        total_articles=total_articles,
    )


@app.get("/health")
def health() -> dict:
    settings: Settings = app.state.settings
    model = getattr(app.state, "model", None)
    if model is None:
        raise HTTPException(status_code=503, detail="Embedding model not loaded")

    try:
        with get_connection(settings.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM sources WHERE enabled = true")
                enabled_sources = cur.fetchone()[0]
                cur.execute(
                    """
                    SELECT max(polled_at)
                    FROM feed_polls
                    WHERE error IS NULL
                    """
                )
                last_successful_poll_at = cur.fetchone()[0]
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Database unavailable: {exc}") from exc

    last_poll_age_seconds: float | None = None
    if last_successful_poll_at is not None:
        now = datetime.now(timezone.utc)
        poll_ts = (
            last_successful_poll_at
            if last_successful_poll_at.tzinfo is not None
            else last_successful_poll_at.replace(tzinfo=timezone.utc)
        )
        last_poll_age_seconds = round(max(0.0, (now - poll_ts).total_seconds()), 2)

    return {
        "status": "ok",
        "db": "ok",
        "model": settings.embedding_model,
        "enabled_sources": enabled_sources,
        "last_successful_poll_at": (
            last_successful_poll_at.isoformat() if last_successful_poll_at else None
        ),
        "last_poll_age_seconds": last_poll_age_seconds,
    }


@app.get("/stats", response_model=StatsResponse)
def stats() -> StatsResponse:
    settings: Settings = app.state.settings
    with get_connection(settings.database_url) as conn:
        return compute_stats(conn)


@app.get("/search", response_model=SearchResponse)
def search(
    q: str = Query(..., min_length=1, description="Search query"),
    lang: Optional[str] = Query(default=None, description="Optional ISO language code filter"),
    sources: Optional[list[str]] = Query(default=None, description="Optional source ID filters"),
    from_: Optional[datetime] = Query(default=None, alias="from", description="Start published_at"),
    to: Optional[datetime] = Query(default=None, description="End published_at"),
    freshness: FreshnessLevel = Query(default="normal", description="Recency decay: off, normal, high"),
    limit: int = Query(default=10, ge=1, le=20),
    offset: int = Query(default=0, ge=0, le=100),
    explain: bool = Query(default=False, description="Include per-result ranking explanation"),
) -> SearchResponse:
    settings: Settings = app.state.settings
    model = getattr(app.state, "model", None)
    if model is None:
        raise HTTPException(status_code=503, detail="Embedding model not loaded")

    with get_connection(settings.database_url) as conn:
        return search_articles(
            conn,
            model,
            q,
            lang=lang,
            sources=sources,
            date_from=from_,
            date_to=to,
            freshness=freshness,
            limit=limit,
            offset=offset,
            explain=explain,
            log_query=True,
        )


@app.get("/articles/{article_id}", response_model=ArticleDetail)
def get_article(article_id: UUID) -> ArticleDetail:
    settings: Settings = app.state.settings
    with get_connection(settings.database_url) as conn:
        detail = fetch_article_detail(conn, article_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Article not found")
    return detail


@app.get("/sources", response_model=SourcesResponse)
def get_sources() -> SourcesResponse:
    settings: Settings = app.state.settings
    with get_connection(settings.database_url) as conn:
        return fetch_sources_coverage(conn)
