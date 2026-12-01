from pathlib import Path

import pytest

from newsearch.migrations import MigrationError, discover_migrations, run_migrations


class _FakeCursor:
    def __init__(self, applied: dict[str, str], executed: list[str]):
        self._applied = applied
        self._executed = executed
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql: str, params=None):
        stripped = sql.strip()
        if stripped.startswith("SELECT version, checksum FROM schema_migrations"):
            self._rows = list(self._applied.items())
        elif stripped.startswith("INSERT INTO schema_migrations"):
            version, checksum = params
            self._applied[version] = checksum
        elif stripped.startswith("SELECT pg_advisory_"):
            pass
        elif stripped.startswith("CREATE TABLE IF NOT EXISTS schema_migrations"):
            pass
        else:
            self._executed.append(stripped)

    def fetchall(self):
        return self._rows


class _FakeTx:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeConn:
    def __init__(self):
        self.applied: dict[str, str] = {}
        self.executed: list[str] = []

    def cursor(self):
        return _FakeCursor(self.applied, self.executed)

    def transaction(self):
        return _FakeTx()

    def commit(self):
        pass


def test_discover_migrations_orders_numerically(tmp_path: Path):
    (tmp_path / "010_ten.sql").write_text("SELECT 10;", encoding="utf-8")
    (tmp_path / "002_two.sql").write_text("SELECT 2;", encoding="utf-8")
    (tmp_path / "001_one.sql").write_text("SELECT 1;", encoding="utf-8")
    (tmp_path / "README.md").write_text("ignore", encoding="utf-8")

    files = discover_migrations(tmp_path)
    assert [f.name for f in files] == ["001_one.sql", "002_two.sql", "010_ten.sql"]


def test_discover_migrations_missing_dir(tmp_path: Path):
    with pytest.raises(MigrationError, match="does not exist"):
        discover_migrations(tmp_path / "nope")


def test_run_migrations_is_idempotent(tmp_path: Path):
    (tmp_path / "001_init.sql").write_text("CREATE TABLE foo (id int);", encoding="utf-8")
    conn = _FakeConn()

    first = run_migrations(conn, tmp_path)
    assert first == ["001_init.sql"]
    assert len(conn.executed) == 1

    second = run_migrations(conn, tmp_path)
    assert second == []
    assert len(conn.executed) == 1


def test_run_migrations_detects_checksum_mismatch(tmp_path: Path):
    mig = tmp_path / "001_init.sql"
    mig.write_text("CREATE TABLE foo (id int);", encoding="utf-8")
    conn = _FakeConn()

    assert run_migrations(conn, tmp_path) == ["001_init.sql"]
    mig.write_text("CREATE TABLE foo (id bigint);", encoding="utf-8")

    with pytest.raises(MigrationError, match="Checksum mismatch"):
        run_migrations(conn, tmp_path)
