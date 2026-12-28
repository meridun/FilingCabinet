"""Export manifest: one versioned JSON file sibling tools read instead of the index.

The format is the contract in docs/Architecture_Interop.md §9. This module only reads the index
and writes the one file it is given; the CLI decides whether that path may be written at all.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import tempfile
from collections import defaultdict
from collections.abc import Iterator, Sequence
from datetime import datetime, timezone
from pathlib import Path

from . import db

MANIFEST_VERSION = 1

_DOCUMENT_FIELDS = ("sha256", "size_bytes", "mime", "doc_date", "party", "doc_type", "detail")
_OCCURRENCE_FIELDS = ("rel_path", "missing_since")
_MOVE_FIELDS = ("plan_id", "from_path", "to_path", "applied_at", "undone_at")


def _utc_iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _pick(row: sqlite3.Row, fields: Sequence[str]) -> dict:
    return {field: row[field] for field in fields}


def _by_document(rows: Iterator[sqlite3.Row]) -> dict[int, list[sqlite3.Row]]:
    grouped: defaultdict[int, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        grouped[row["document_id"]].append(row)
    return dict(grouped)


def document_record(
    document: sqlite3.Row,
    occurrences: Sequence[sqlite3.Row],
    *,
    moves: Sequence[sqlite3.Row] | None = None,
    include_text: bool = False,
    superseded_by: str | None = None,
) -> dict:
    """The per-document shape `export` and `locate` (#40) both build on, so they cannot drift.

    Pure: it runs no SQL, and the caller loads only the rows it wants. Omitting ``moves`` omits
    the key. OCR text is present only when asked for.
    """
    record = _pick(document, _DOCUMENT_FIELDS)
    record["superseded_by"] = superseded_by
    record["occurrences"] = [_pick(row, _OCCURRENCE_FIELDS) for row in occurrences]
    if moves is not None:
        record["moves"] = [_pick(row, _MOVE_FIELDS) for row in moves]
    if include_text:
        record["ocr_text"] = document["ocr_text"]
    return record


def load_occurrences(
    conn: sqlite3.Connection, document_id: int | None = None
) -> dict[int, list[sqlite3.Row]]:
    """Occurrences by document_id, ordered by rel_path: the whole table, or one document's."""
    where, params = ("", ()) if document_id is None else ("WHERE document_id = ?", (document_id,))
    return _by_document(
        conn.execute(
            f"SELECT document_id, rel_path, missing_since FROM occurrence {where} "
            "ORDER BY rel_path",
            params,
        )
    )


def load_document(conn: sqlite3.Connection, sha256: str) -> sqlite3.Row | None:
    """The one document with exactly this sha256, with the columns `document_record` reads.

    OCR text is not among them.
    """
    return conn.execute(
        f"SELECT document_id, {', '.join(_DOCUMENT_FIELDS)} FROM document WHERE sha256 = ?",
        (sha256,),
    ).fetchone()


def load_superseded(conn: sqlite3.Connection) -> dict[int, str]:
    """document_id of every merged-away part -> sha256 of the merged file that holds its pages.

    Empty on an index older than migration 007.
    """
    if not db.has_merges(conn):
        return {}
    return {
        row["document_id"]: row["superseded_by"]
        for row in conn.execute("SELECT document_id, superseded_by FROM superseded")
    }


def load_moves(conn: sqlite3.Connection) -> dict[int, list[sqlite3.Row]]:
    """Every move by document_id, in move order.

    Always the whole table: move_log has no index on document_id, so a query per document would
    scan it once per document.
    """
    return _by_document(
        conn.execute(
            "SELECT document_id, plan_id, from_path, to_path, applied_at, undone_at "
            "FROM move_log ORDER BY move_id"
        )
    )


def _at_or_after(stamp: str | None, since: datetime) -> bool:
    """A stamp that cannot be compared counts as a match: an extra document beats a missing one."""
    if stamp is None:
        return False
    try:
        moment = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return True
    return moment.utcoffset() is None or moment >= since


def changed_since(
    document: sqlite3.Row,
    occurrences: Sequence[sqlite3.Row],
    moves: Sequence[sqlite3.Row],
    since: datetime,
) -> bool:
    """True when the document, or any of its occurrences or moves, changed at or after ``since``."""
    stamps = [document["first_seen_at"], document["updated_at"]]
    stamps += [row["missing_since"] for row in occurrences]
    for row in moves:
        stamps += [row["applied_at"], row["undone_at"]]
    return any(_at_or_after(stamp, since) for stamp in stamps)


def build_manifest(
    conn: sqlite3.Connection,
    root: str | Path,
    *,
    since: datetime | None = None,
    include_text: bool = False,
    now: str | None = None,
) -> dict:
    """The whole manifest as a dict. ``since`` must be timezone-aware.

    Five SELECTs whatever the corpus size, in one read transaction, so a concurrent `ingest` or
    `apply` cannot leave the documents and their moves from different moments.
    """
    generated_at = now or _utc_iso(datetime.now(timezone.utc))
    columns = ["document_id", *_DOCUMENT_FIELDS, "first_seen_at", "updated_at"]
    if include_text:
        columns.append("ocr_text")

    documents = []
    conn.execute("BEGIN")
    try:
        occurrences = load_occurrences(conn)
        moves = load_moves(conn)
        superseded = load_superseded(conn)
        for row in conn.execute(f"SELECT {', '.join(columns)} FROM document ORDER BY sha256"):
            own_occurrences = occurrences.get(row["document_id"], [])
            own_moves = moves.get(row["document_id"], [])
            if since is None or changed_since(row, own_occurrences, own_moves, since):
                documents.append(
                    document_record(
                        row,
                        own_occurrences,
                        moves=own_moves,
                        include_text=include_text,
                        superseded_by=superseded.get(row["document_id"]),
                    )
                )
    finally:
        conn.rollback()

    return {
        "manifest_version": MANIFEST_VERSION,
        "generated_at": generated_at,
        "root": str(Path(root).resolve()),
        "since": None if since is None else _utc_iso(since),
        "documents": documents,
    }


def manifest_counts(manifest: dict) -> dict:
    documents = manifest["documents"]
    return {
        "documents": len(documents),
        "occurrences": sum(len(document["occurrences"]) for document in documents),
        "moves": sum(len(document["moves"]) for document in documents),
    }


def is_manifest(path: Path) -> bool:
    """True when ``path`` holds an export manifest of any version: what `export` may replace."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):  # ValueError covers bad JSON and bad UTF-8
        return False
    # An exact type check: bool is a subclass of int.
    return isinstance(data, dict) and type(data.get("manifest_version")) is int


def write_manifest(manifest: dict, path: Path) -> Path:
    """Write atomically: a reader sees the old file or the new one, never part of either.

    `organize.write_plan`'s pattern with a unique temp name, so two concurrent exports to one
    path cannot write into each other's temp file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix=f"{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(manifest, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise
    return path
