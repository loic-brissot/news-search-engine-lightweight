import logging
import signal
import sys
import threading

from newsearch.config import ConfigError, load_sources_config, sync_sources
from newsearch.db import get_connection
from newsearch.embeddings import load_embedding_model, verify_embedding_model
from newsearch.migrations import run_migrations
from newsearch.settings import get_settings

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)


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

    logger.info("Worker ready (skeleton idle loop)")
    while not stop_event.is_set():
        stop_event.wait(timeout=30.0)

    logger.info("Worker stopped cleanly")
    return 0


if __name__ == "__main__":
    sys.exit(main())
