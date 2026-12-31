"""Connection handling and migrations runner.

Pragmas on every connect: WAL journal mode and foreign_keys=ON. Migrations are plain
numbered .sql files in migrations/, applied in lexicographic order and tracked in
schema_migrations. Forward-only by design.

The live index DB must sit on a non-synced local path: cloud sync clients corrupt the
-wal/-shm sidecars mid-write. `VACUUM INTO` snapshots are the thing that syncs.
"""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"

# A core table from 001_init used to detect an un-migrated database.
_SENTINEL_TABLE = "document"


class NotMigratedError(RuntimeError):
    def __init__(self, message: str = "database not migrated - run `filingcabinet migrate` first"):
        super().__init__(message)


def database_exists(db_path: str | Path) -> bool:
    """True if ``db_path`` names a real, non-empty database file.

    ``sqlite3.connect`` creates the file eagerly and leaves a zero-byte file behind when
    nothing is written, so size matters, not just presence. ``:memory:`` always exists.
    """
    if str(db_path) == ":memory:":
        return True
    path = Path(db_path)
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open a connection with the required pragmas.

    Creates on connect: this is the low-level primitive. The refuse-to-create gate lives
    in the CLI entry points (:func:`database_exists`).
    """
    db_path = Path(db_path)
    if str(db_path) != ":memory:":
        db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextlib.contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """``with conn:`` that holds the write lock from the start: commit, or roll back on an error.

    Under sqlite3's default isolation a ``SELECT`` does not begin a transaction, so inside a plain
    ``with conn:`` another process can commit between a read and the write that depends on it.
    ``BEGIN IMMEDIATE`` closes that gap; a deferred ``BEGIN`` would make the write fail instead.
    A transaction already open on ``conn`` is joined, and committed at the end.
    """
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    with conn:
        yield


def _ensure_migrations_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
          version     TEXT PRIMARY KEY,
          applied_at  TEXT NOT NULL
        )
        """
    )


def applied_versions(conn: sqlite3.Connection) -> set[str]:
    _ensure_migrations_table(conn)
    return {row["version"] for row in conn.execute("SELECT version FROM schema_migrations")}


def pending_migrations(
    conn: sqlite3.Connection, migrations_dir: Path = DEFAULT_MIGRATIONS_DIR
) -> list[Path]:
    applied = applied_versions(conn)
    return [p for p in sorted(migrations_dir.glob("*.sql")) if p.name not in applied]


def migrate(conn: sqlite3.Connection, migrations_dir: Path = DEFAULT_MIGRATIONS_DIR) -> list[str]:
    """Apply every pending migration in order. Returns the versions applied."""
    applied: list[str] = []
    for path in pending_migrations(conn, migrations_dir):
        with conn:
            conn.executescript(path.read_text(encoding="utf-8"))
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (path.name, datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
        applied.append(path.name)
    return applied


def is_migrated(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_SENTINEL_TABLE,)
    ).fetchone()
    return row is not None


def require_migrated(conn: sqlite3.Connection) -> None:
    if not is_migrated(conn):
        raise NotMigratedError()


def has_merges(conn: sqlite3.Connection) -> bool:
    """True once migration 007 is applied. Readers must keep working on an older index."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'view' AND name = 'superseded'"
    ).fetchone()
    return row is not None


def has_drive_lookup(conn: sqlite3.Connection) -> bool:
    """True once migration 008 is applied. `ocr run` must keep working on an older index."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'drive_lookup'"
    ).fetchone()
    return row is not None


def merge_hidden_filter(conn: sqlite3.Connection, column: str) -> str:
    """SQL fragment dropping the documents `merge_hidden` lists; ``""`` on an older index.

    ``column`` is interpolated, so it must be a literal in the calling code.
    """
    if not has_merges(conn):
        return ""
    return f" AND {column} NOT IN (SELECT document_id FROM merge_hidden)"


def active_merge_of(conn: sqlite3.Connection, document_id: int) -> str | None:
    """``plan_id`` of the merge, not undone, that has this document as a part.

    An interrupted merge counts, which the `superseded` view would miss.
    """
    row = conn.execute(
        "SELECT m.plan_id FROM merge_part p JOIN merge_log m ON m.merge_id = p.merge_id "
        "WHERE p.document_id = ? AND m.undone_at IS NULL ORDER BY m.merge_id LIMIT 1",
        (document_id,),
    ).fetchone()
    return None if row is None else row["plan_id"]
