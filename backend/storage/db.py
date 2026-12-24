"""SQLite WAL database engine, version hard-check, migrations, and tiered durability (§5.4)."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


class SQLiteVersionError(RuntimeError):
    """Raised when the linked libsqlite3 does not include the WAL-reset fix (§5.4)."""


class MigrationChecksumError(RuntimeError):
    """Raised when an already-applied migration file was mutated."""


def parse_sqlite_version(version_str: str) -> tuple[int, int, int]:
    parts = version_str.strip().split(".")
    if len(parts) < 3:
        raise SQLiteVersionError(f"Unparseable sqlite3 version string: {version_str!r}")
    return int(parts[0]), int(parts[1]), int(parts[2])


def is_safe_sqlite_version(version_str: str) -> bool:
    """Validate sqlite3 version against §5.4 WAL-reset fix requirement.

    Accepted versions:
    - >= 3.51.3
    - Patched 3.50.x >= 3.50.7
    - Patched 3.44.x >= 3.44.6
    """
    major, minor, patch = parse_sqlite_version(version_str)
    if (major, minor, patch) >= (3, 51, 3):
        return True
    if (major, minor) == (3, 50) and patch >= 7:
        return True
    return bool((major, minor) == (3, 44) and patch >= 6)


def assert_safe_sqlite_version(version_str: str | None = None) -> str:
    actual = version_str if version_str is not None else sqlite3.sqlite_version
    if not is_safe_sqlite_version(actual):
        raise SQLiteVersionError(
            f"SQLite version {actual} is below the required WAL-reset patched baseline "
            "(>= 3.51.3, or patched 3.50.7+ / 3.44.6+). Refusing to start."
        )
    return actual


def utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class DatabaseManager:
    """Manages SQLite WAL connections, schema migrations, and tiered sync transactions."""

    def __init__(self, db_path: Path | str, *, busy_timeout_ms: int = 5000) -> None:
        assert_safe_sqlite_version()
        self.db_path = Path(db_path)
        self.busy_timeout_ms = busy_timeout_ms
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    def _connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        if read_only:
            uri = f"file:{self.db_path.as_posix()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, isolation_level=None, check_same_thread=False)
        else:
            conn = sqlite3.connect(
                str(self.db_path),
                isolation_level=None,
                check_same_thread=False,
            )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)};")
        conn.execute("PRAGMA foreign_keys = ON;")
        if read_only:
            conn.execute("PRAGMA query_only = ON;")
        else:
            mode = conn.execute("PRAGMA journal_mode = WAL;").fetchone()[0]
            if str(mode).lower() != "wal":
                conn.close()
                raise RuntimeError(f"Failed to enable SQLite WAL mode; got {mode!r}")
            conn.execute("PRAGMA synchronous = NORMAL;")
        return conn

    def open_writer(self) -> sqlite3.Connection:
        return self._connect(read_only=False)

    def open_reader(self) -> sqlite3.Connection:
        return self._connect(read_only=True)

    @contextmanager
    def writer_transaction(self, *, critical: bool = False) -> Iterator[sqlite3.Connection]:
        """Execute a short write transaction with tiered durability (§5.4).

        - critical=False: synchronous=NORMAL (high-frequency work item checkpoints)
        - critical=True:  synchronous=FULL (FINAL result freeze, REVIEWS, MEMBERS, CLEANUPS)
        """
        conn = self.open_writer()
        try:
            if critical:
                conn.execute("PRAGMA synchronous = FULL;")
            else:
                conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
            finally:
                if critical:
                    conn.execute("PRAGMA synchronous = NORMAL;")
        finally:
            conn.close()

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        conn = self.open_reader()
        try:
            yield conn
        finally:
            conn.close()

    def apply_migrations(self, migrations_dir: Path | None = None) -> list[str]:
        """Apply SQL migration scripts in lexical order and validate checksums."""
        target_dir = migrations_dir or MIGRATIONS_DIR
        sql_files = sorted(target_dir.glob("*.sql"))
        applied_now: list[str] = []

        conn = self.open_writer()
        try:
            conn.execute("PRAGMA synchronous = FULL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    checksum TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                );
                """
            )
            existing = {
                row["version"]: row["checksum"]
                for row in conn.execute(
                    "SELECT version, checksum FROM schema_migrations;"
                ).fetchall()
            }

            for sql_path in sql_files:
                version = sql_path.stem
                sql_bytes = sql_path.read_bytes()
                checksum = hashlib.sha256(sql_bytes).hexdigest()
                if version in existing:
                    if existing[version] != checksum:
                        raise MigrationChecksumError(
                            f"Migration {version} checksum mismatch: "
                            f"recorded={existing[version]}, file={checksum}"
                        )
                    continue

                sql_text = sql_bytes.decode("utf-8")
                # executescript issues implicit commit first; wrap record insert immediately after
                conn.executescript(sql_text)
                conn.execute("PRAGMA foreign_keys = ON;")
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    "INSERT INTO schema_migrations (version, checksum, applied_at) "
                    "VALUES (?, ?, ?);",
                    (version, checksum, utc_now_iso()),
                )
                conn.execute("COMMIT;")
                applied_now.append(version)
        finally:
            conn.close()

        return applied_now

    def wal_checkpoint(self, mode: str = "PASSIVE") -> tuple[int, int, int]:
        if mode not in {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}:
            raise ValueError(f"Unsupported WAL checkpoint mode: {mode}")
        conn = self.open_writer()
        try:
            row = conn.execute(f"PRAGMA wal_checkpoint({mode});").fetchone()
            return int(row[0]), int(row[1]), int(row[2])
        finally:
            conn.close()
