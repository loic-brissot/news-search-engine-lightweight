from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import psycopg
from pgvector.psycopg import register_vector

from newsearch.embeddings import DEFAULT_MODEL_NAME, embed_passage
from newsearch.schema import FeedItemRecord

ENVELOPE_VERSION = 1
MAX_REJECTED_PAYLOAD_BYTES = 65536


@dataclass(frozen=True)
class UpsertOutcome:
    article_id: UUID
    status: Literal["inserted", "updated", "unchanged"]


class RawArchive:
    """Content-addressed gzipped JSON envelope archive (D14, D15)."""

    def __init__(self, base_dir: Path | str):
        self.base_dir = Path(base_dir)

    @staticmethod
    def payload_sha256(payload: bytes) -> str:
        return hashlib.sha256(payload).hexdigest()

    @staticmethod
    def make_key(stage: str, source_id: str, observed_at: datetime, sha256: str) -> str:
        obs = (
            observed_at.astimezone(timezone.utc)
            if observed_at.tzinfo is not None
            else observed_at.replace(tzinfo=timezone.utc)
        )
        return f"raw/{stage}/{source_id}/{obs:%Y-%m-%d}/{sha256}.json.gz"

    def put(
        self,
        *,
        stage: str,
        source_id: str,
        url: str,
        observed_at: datetime,
        content_type: str,
        payload: bytes,
    ) -> str:
        digest = self.payload_sha256(payload)
        key = self.make_key(stage, source_id, observed_at, digest)
        target = self.base_dir / key
        if target.exists():
            return key

        target.parent.mkdir(parents=True, exist_ok=True)
        envelope = {
            "envelope_version": ENVELOPE_VERSION,
            "source_id": source_id,
            "stage": stage,
            "url": url,
            "observed_at": observed_at.isoformat(),
            "content_type": content_type,
            "payload": base64.b64encode(payload).decode("ascii"),
        }
        tmp_fd, tmp_name = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
        try:
            with os.fdopen(tmp_fd, "wb") as raw_fh:
                with gzip.GzipFile(fileobj=raw_fh, mode="wb", mtime=0) as gz:
                    gz.write(
                        json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")
                    )
            os.replace(tmp_name, target)
        except BaseException:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
        return key

    def get(self, key: str) -> dict[str, Any]:
        target = self.base_dir / key
        with gzip.open(target, "rb") as gz:
            envelope = json.loads(gz.read().decode("utf-8"))
        envelope["payload"] = base64.b64decode(envelope["payload"])
        return envelope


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
    language = EXCLUDED.language,
    language_source = EXCLUDED.language_source,
    language_conflict = EXCLUDED.language_conflict,
    ts_config = EXCLUDED.ts_config::regconfig,
    tsv = setweight(to_tsvector(EXCLUDED.ts_config::regconfig, EXCLUDED.title), 'A')
        || setweight(to_tsvector(EXCLUDED.ts_config::regconfig, COALESCE(EXCLUDED.summary, '')), 'B')
        || setweight(to_tsvector(EXCLUDED.ts_config::regconfig, COALESCE(articles.body, '')), 'C'),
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

_UPSERT_REJECTED_SQL = """
INSERT INTO rejected_items (
    stage,
    source_id,
    reason_code,
    error,
    raw_payload,
    payload_hash
)
VALUES (
    %(stage)s,
    %(source_id)s,
    %(reason_code)s,
    %(error)s,
    %(raw_payload)s,
    %(payload_hash)s
)
ON CONFLICT (stage, payload_hash) DO UPDATE SET
    reason_code = EXCLUDED.reason_code,
    error = EXCLUDED.error,
    last_seen_at = now(),
    occurrences = rejected_items.occurrences + 1
RETURNING id
"""


def _bound_payload(raw_payload: str, max_bytes: int = MAX_REJECTED_PAYLOAD_BYTES) -> str:
    encoded = raw_payload.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return raw_payload
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def record_rejected_item(
    conn: psycopg.Connection,
    *,
    stage: str,
    source_id: str | None,
    reason_code: str,
    error: str,
    raw_payload: str,
) -> int:
    """Quarantine an unprocessable item in rejected_items, deduplicated by (stage, payload_hash)."""
    bounded = _bound_payload(raw_payload)
    payload_hash = hashlib.sha256(bounded.encode("utf-8")).hexdigest()
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                _UPSERT_REJECTED_SQL,
                {
                    "stage": stage,
                    "source_id": source_id,
                    "reason_code": reason_code,
                    "error": error,
                    "raw_payload": bounded,
                    "payload_hash": payload_hash,
                },
            )
            row = cur.fetchone()
    return int(row[0])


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
