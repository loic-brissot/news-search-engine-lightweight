import logging
import signal
import sys
import threading

import httpx

from newsearch.config import ConfigError, SourcesFileConfig, load_sources_config, sync_sources
from newsearch.db import get_connection
from newsearch.embeddings import load_embedding_model, verify_embedding_model
from newsearch.ingest.poller import poll_feed
from newsearch.migrations import run_migrations
from newsearch.settings import get_settings

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)


def poll_all_enabled_feeds(
    database_url: str,
    sources_cfg: SourcesFileConfig,
    model,
    *,
    model_id: str,
    stop_event: threading.Event | None = None,
) -> None:
    """Poll each enabled source's feeds once."""
    with get_connection(database_url) as conn:
        with httpx.Client(timeout=httpx.Timeout(15.0, connect=5.0)) as client:
            for source in sources_cfg.sources:
                if not source.enabled:
                    continue
                for feed in source.feeds:
                    if stop_event and stop_event.is_set():
                        return
                    result = poll_feed(conn, client, source, feed, model, model_id=model_id)
                    logger.info(
                        "Polled %s (%s): status=%s seen=%d inserted=%d updated=%d unchanged=%d rejected=%d",
                        result.source_id,
                        result.feed_url,
                        result.http_status,
                        result.items_seen,
                        result.inserted,
                        result.updated,
                        result.unchanged,
                        result.rejected,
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

    stop_event = threading.Event()

    def _handle_signal(signum, _frame):
        logger.info("Received signal %s, shutting down worker", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    logger.info("Worker polling loop started")
    while not stop_event.is_set():
        try:
            poll_all_enabled_feeds(
                settings.database_url,
                sources_cfg,
                model,
                model_id=settings.embedding_model,
                stop_event=stop_event,
            )
        except Exception:
            logger.exception("Unhandled error in worker poll cycle")
        stop_event.wait(timeout=600.0)

    logger.info("Worker stopped cleanly")
    return 0


if __name__ == "__main__":
    sys.exit(main())
