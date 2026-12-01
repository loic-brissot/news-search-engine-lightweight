import logging
import signal
import sys
import threading
import time
from typing import Callable

import httpx

from newsearch.config import ConfigError, SourcesFileConfig, load_sources_config, sync_sources
from newsearch.db import get_connection
from newsearch.embeddings import load_embedding_model, verify_embedding_model
from newsearch.ingest.fetcher import fetch_due_pages
from newsearch.ingest.poller import PollResult, poll_feed
from newsearch.migrations import run_migrations
from newsearch.settings import get_settings
from newsearch.store import RawArchive

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)


class FeedScheduler:
    """Tracks per-feed poll_interval schedules across enabled sources (D4, D7)."""

    def __init__(
        self,
        sources_cfg: SourcesFileConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._clock = clock
        self._next_due: dict[tuple[str, str], float] = {}
        now = self._clock()
        for source in sources_cfg.sources:
            if not source.enabled:
                continue
            for feed in source.feeds:
                self._next_due[(source.id, str(feed.url))] = now

    def is_due(self, source_id: str, feed_url: str, now: float | None = None) -> bool:
        current = self._clock() if now is None else now
        key = (source_id, feed_url)
        return current >= self._next_due.get(key, 0.0)

    def mark_polled(self, source_id: str, feed_url: str, poll_interval: int, now: float | None = None) -> None:
        current = self._clock() if now is None else now
        self._next_due[(source_id, feed_url)] = current + poll_interval

    def seconds_until_next(self, now: float | None = None, max_wait: float = 60.0) -> float:
        if not self._next_due:
            return max_wait
        current = self._clock() if now is None else now
        earliest = min(self._next_due.values())
        return max(0.0, min(max_wait, earliest - current))


def poll_due_feeds(
    database_url: str,
    sources_cfg: SourcesFileConfig,
    model,
    *,
    model_id: str,
    scheduler: FeedScheduler | None = None,
    raw_archive: RawArchive | None = None,
    stop_event: threading.Event | None = None,
    poll_fn: Callable[..., PollResult] = poll_feed,
) -> list[PollResult]:
    """Poll each enabled source's due feeds once."""
    sched = scheduler or FeedScheduler(sources_cfg)
    results: list[PollResult] = []
    with get_connection(database_url) as conn:
        with httpx.Client(timeout=httpx.Timeout(15.0, connect=5.0)) as client:
            for source in sources_cfg.sources:
                if not source.enabled:
                    continue
                for feed in source.feeds:
                    if stop_event and stop_event.is_set():
                        return results
                    feed_url = str(feed.url)
                    if not sched.is_due(source.id, feed_url):
                        continue
                    result = poll_fn(
                        conn,
                        client,
                        source,
                        feed,
                        model,
                        model_id=model_id,
                        raw_archive=raw_archive,
                    )
                    sched.mark_polled(source.id, feed_url, feed.poll_interval)
                    results.append(result)
                    logger.info(
                        "Polled %s (%s): status=%s seen=%d inserted=%d updated=%d "
                        "unchanged=%d offsite=%d too_old=%d rejected=%d",
                        result.source_id,
                        result.feed_url,
                        result.http_status,
                        result.items_seen,
                        result.inserted,
                        result.updated,
                        result.unchanged,
                        result.dropped_offsite,
                        result.dropped_too_old,
                        result.rejected,
                    )
    return results


def poll_all_enabled_feeds(
    database_url: str,
    sources_cfg: SourcesFileConfig,
    model,
    *,
    model_id: str,
    raw_archive: RawArchive | None = None,
    stop_event: threading.Event | None = None,
) -> None:
    """Poll all enabled feeds immediately (one-shot helper)."""
    poll_due_feeds(
        database_url,
        sources_cfg,
        model,
        model_id=model_id,
        scheduler=FeedScheduler(sources_cfg),
        raw_archive=raw_archive,
        stop_event=stop_event,
    )


def main() -> int:
    settings = get_settings()

    try:
        sources_cfg = load_sources_config(settings.config_path)
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 1

    with get_connection(settings.database_url) as conn:
        applied = run_migrations(conn, settings.migrations_dir)
        synced = sync_sources(conn, sources_cfg)
        logger.info("Worker startup: applied_migrations=%s synced_sources=%d", applied, synced)

    model = load_embedding_model(settings.embedding_model)
    dim = verify_embedding_model(model)
    logger.info("Worker embedding model ready (model=%s, dim=%d)", settings.embedding_model, dim)

    raw_archive = RawArchive(settings.raw_archive_dir)
    scheduler = FeedScheduler(sources_cfg)
    stop_event = threading.Event()

    def _handle_signal(signum, _frame):
        logger.info("Received signal %s, shutting down worker", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    logger.info("Worker polling loop started")
    while not stop_event.is_set():
        try:
            poll_due_feeds(
                settings.database_url,
                sources_cfg,
                model,
                model_id=settings.embedding_model,
                scheduler=scheduler,
                raw_archive=raw_archive,
                stop_event=stop_event,
            )
        except Exception:
            logger.exception("Unhandled error in worker poll cycle")
        try:
            outcomes = fetch_due_pages(
                settings.database_url,
                sources_cfg,
                max_jobs=10,
                raw_archive=raw_archive,
            )
            if outcomes:
                logger.info("Processed %d page fetch job(s)", len(outcomes))
        except Exception:
            logger.exception("Unhandled error in worker page-fetch cycle")
        wait_for = max(1.0, min(5.0, scheduler.seconds_until_next()))
        stop_event.wait(timeout=wait_for)

    logger.info("Worker stopped cleanly")
    return 0


if __name__ == "__main__":
    sys.exit(main())
