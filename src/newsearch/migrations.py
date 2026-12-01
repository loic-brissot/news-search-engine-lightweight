import hashlib
import logging
import re
from pathlib import Path

import psycopg

logger = logging.getLogger(__name__)

MIGRATION_FILE_RE = re.compile(r"^(\d+)_.*\.sql$")
MIGRATION_LOCK_ID = 7845123901  # Arbitrary stable advisory lock key


class MigrationError(RuntimeError):
    """Raised when migration discovery or execution fails."""


def discover_migrations(migrations_dir: Path) -> list[Path]:
    if not migrations_dir.exists() or not migrations_dir.is_dir():
        raise MigrationError(f"Migrations directory does not exist: {migrations_dir}")

    files = [
        p
        for p in migrations_dir.iterdir()
        if p.is_file() and MIGRATION_FILE_RE.match(p.name)
    ]
    return sorted(files, key=lambda p: (int(MIGRATION_FILE_RE.match(p.name).group(1)), p.name))


def _file_checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_migrations(conn: psycopg.Connection, migrations_dir: Path) -> list[str]:
    """Apply pending numbered SQL migrations in order and record them in schema_migrations.

    Uses a Postgres advisory lock so concurrent startups (worker + api) do not race.
    Returns the list of newly applied migration filenames.
    """
    migration_files = discover_migrations(migrations_dir)
    applied_now: list[str] = []

    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_ID,))
    conn.commit()

    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version text PRIMARY KEY,
                    applied_at timestamptz NOT NULL DEFAULT now(),
                    checksum text NOT NULL
                )
                """
            )
            cur.execute("SELECT version, checksum FROM schema_migrations")
            existing = {row[0]: row[1] for row in cur.fetchall()}
        conn.commit()

        for path in migration_files:
            version = path.name
            checksum = _file_checksum(path)
            if version in existing:
                if existing[version] != checksum:
                    raise MigrationError(
                        f"Checksum mismatch for already-applied migration {version}: "
                        f"expected {existing[version]}, got {checksum}"
                    )
                continue

            sql = path.read_text(encoding="utf-8")
            logger.info("Applying migration %s", version)
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(sql)
                    cur.execute(
                        "INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)",
                        (version, checksum),
                    )
            applied_now.append(version)
            logger.info("Applied migration %s", version)

        return applied_now
    finally:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_ID,))
        conn.commit()
