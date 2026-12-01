from __future__ import annotations

import argparse
import logging
import sys

from newsearch.config import ConfigError, load_sources_config
from newsearch.db import get_connection
from newsearch.embeddings import load_embedding_model
from newsearch.ingest.poller import replay_rejected_items
from newsearch.settings import get_settings

logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="newsearch", description="Newsearch administrative CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    reprocess = sub.add_parser(
        "reprocess-rejected",
        help="Replay quarantined items from rejected_items (D13)",
    )
    reprocess.add_argument(
        "--reason",
        dest="reason_code",
        default=None,
        help="Only replay items matching this reason_code",
    )
    reprocess.add_argument(
        "--stage",
        default="feed",
        help="Pipeline stage to replay (default: feed)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = get_settings()

    if args.command == "reprocess-rejected":
        try:
            sources_cfg = load_sources_config(settings.config_path)
        except ConfigError as exc:
            logger.error("Configuration error: %s", exc)
            return 1

        model = load_embedding_model(settings.embedding_model)
        with get_connection(settings.database_url) as conn:
            result = replay_rejected_items(
                conn,
                sources_cfg,
                model,
                reason_code=args.reason_code,
                stage=args.stage,
                model_id=settings.embedding_model,
            )
        print(
            f"reprocess-rejected: attempted={result.attempted} "
            f"replayed={result.replayed} still_failed={result.still_failed}"
        )
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
