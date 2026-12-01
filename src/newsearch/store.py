from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

import psycopg
from pgvector.psycopg import register_vector

from newsearch.embeddings import DEFAULT_MODEL_NAME, embed_passage
from newsearch.schema import FeedItemRecord


@dataclass(frozen=True)
class UpsertOutcome:
    article_id: UUID
    status: Literal["inserted", "updated", "unchanged"]


_ALIAS_LOOKUP_SQL = """
SELECT article_id
FROM article_urls
WHERE normalized_url = ANY(%(aliases)s)
LIMIT 1
"""

_UPSERT_ARTICLE_SQL = """
INSERT INTO articles (
    article_id,
    source_id,
    url,
    title,
    summary,
    feed_published_at,
    feed_version,
    feed_hash,
    published_at,
    published_at_source,
    language,
    language_source,
    language_conflict,
    ts_config,
    tsv,
    body_status,
    ingest_channel,
    discovered_at,
    prev_poll_at,
    indexed_at,
    normalizer_version
)
VALUES (
    %(article_id)s,
    %(source_id)s,
    %(url)s,
    %(title)s,
    %(summary)s,
    %(feed_published_at)s,
    %(feed_version)s,
    %(feed_hash)s,
    %(published_at)s,
    %(published_at_source)s,
    %(language)s,
    %(language_source)s,
    %(language_conflict)s,
    %(ts_config)s::regconfig,
    setweight(to_tsvector(%(ts_config)s::regconfig, %(title)s), 'A')
        || setweight(to_tsvector(%(ts_config)s::regconfig, COALESCE(%(summary)s, '')), 'B'),
    %(body_status)s,
    %(ingest_channel)s,
    %(discovered_at)s,
    %(prev_poll_at)s,
    %(indexed_at)s,
    %(normalizer_version)s
)
ON CONFLICT (article_id) DO UPDATE SET
    title = EXCLUDED.title,
    summary = EXCLUDED.summary,
    feed_published_at = EXCLUDED.feed_published_at,
    feed_version = EXCLUDED.feed_version,
    feed_hash = EXCLUDED.feed_hash,
    published_at = CASE
        WHEN articles.published_at_source = 'jsonld' THEN articles.published_at
        ELSE EXCLUDED.published_at
    END,
    published_at_source = CASE
        WHEN articles.published_at_source = 'jsonld' THEN articles.published_at_source
        ELSE EXCLUDED.published_at_source
    END,
    tsv = setweight(to_tsvector(articles.ts_config, EXCLUDED.title), 'A')
        || setweight(to_tsvector(articles.ts_config, COALESCE(EXCLUDED.summary, '')), 'B')
        || setweight(to_tsvector(articles.ts_config, COALESCE(articles.body, '')), 'C'),
    indexed_at = EXCLUDED.indexed_at,
    updated_at = now()
WHERE EXCLUDED.feed_hash IS DISTINCT FROM articles.feed_hash
  AND (
      (articles.feed_version IS NULL AND EXCLUDED.feed_version IS NOT NULL)
      OR (EXCLUDED.feed_version > articles.feed_version)
  )
RETURNING (xmax = 0) AS inserted
"""

_UPSERT_EMBEDDING_SQL = """
INSERT INTO article_embeddings_e5s (article_id, model_id, embedding)
VALUES (%(article_id)s, %(model_id)s, %(embedding)s)
ON CONFLICT (article_id) DO UPDATE SET
    model_id = EXCLUDED.model_id,
    embedding = EXCLUDED.embedding
"""

_INSERT_ALIAS_SQL = """
INSERT INTO article_urls (normalized_url, article_id)
VALUES (%(normalized_url)s, %(article_id)s)
ON CONFLICT (normalized_url) DO NOTHING
"""


def upsert_feed_item(
    conn: psycopg.Connection,
    item: FeedItemRecord,
    model,
    *,
    model_id: str = DEFAULT_MODEL_NAME,
    indexed_at: datetime | None = None,
) -> UpsertOutcome:
    """Atomically upsert a stage-1 feed item, its tsvector, embedding, and URL aliases (D11, D12)."""
    register_vector(conn)
    now_ts = indexed_at or datetime.now(timezone.utc)

    aliases: list[str] = []
    for candidate in [item.url, *item.aliases]:
        if candidate and candidate not in aliases:
            aliases.append(candidate)

    with conn.transaction():
        with conn.cursor() as cur:
            # Resolve existing article_id from any known URL alias first (D11)
            cur.execute(_ALIAS_LOOKUP_SQL, {"aliases": aliases})
            alias_row = cur.fetchone()
            target_id = alias_row[0] if alias_row is not None else item.article_id

            cur.execute(
                _UPSERT_ARTICLE_SQL,
                {
                    "article_id": target_id,
                    "source_id": item.source_id,
                    "url": item.url,
                    "title": item.title,
                    "summary": item.summary,
                    "feed_published_at": item.feed_published_at,
                    "feed_version": item.feed_version,
                    "feed_hash": item.feed_hash,
                    "published_at": item.published_at,
                    "published_at_source": item.published_at_source,
                    "language": item.language,
                    "language_source": item.language_source,
                    "language_conflict": item.language_conflict,
                    "ts_config": item.ts_config,
                    "body_status": item.body_status,
                    "ingest_channel": item.ingest_channel,
                    "discovered_at": item.discovered_at,
                    "prev_poll_at": item.prev_poll_at,
                    "indexed_at": now_ts,
                    "normalizer_version": item.normalizer_version,
                },
            )
            upsert_row = cur.fetchone()

            if upsert_row is not None:
                status: Literal["inserted", "updated", "unchanged"] = (
                    "inserted" if upsert_row[0] else "updated"
                )
                embedding = embed_passage(model, item.title, item.summary)
                cur.execute(
                    _UPSERT_EMBEDDING_SQL,
                    {
                        "article_id": target_id,
                        "model_id": model_id,
                        "embedding": embedding,
                    },
                )
            else:
                status = "unchanged"

            for alias in aliases:
                cur.execute(
                    _INSERT_ALIAS_SQL,
                    {"normalized_url": alias, "article_id": target_id},
                )

    return UpsertOutcome(article_id=target_id, status=status)
