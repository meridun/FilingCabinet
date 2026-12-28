"""Hash lookup: resolve a document's sha256 to its current paths and approved metadata.

The contract is docs/Architecture_Interop.md §8. Read-only, and a projection of
`export.document_record`: the document columns and the field names live in `export` alone, so
`locate` and the export manifest cannot drift apart.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence

from . import db, export

LOCATE_FIELDS = ("doc_date", "party", "doc_type", "superseded_by", "occurrences")

_SHA256_LENGTH = 64
_HEX_DIGITS = frozenset("0123456789abcdef")


def normalise_hashes(values: Sequence[str]) -> list[str]:
    """Every value stripped and lower-cased; ValueError on the first that is not a full sha256.

    All or nothing, and it needs no database, so a caller can refuse a bad list before opening
    one.
    """
    hashes = []
    for position, value in enumerate(values, start=1):
        digest = value.strip().lower()
        if len(digest) != _SHA256_LENGTH or not _HEX_DIGITS.issuperset(digest):
            raise ValueError(
                f"sha256 {position} is {value!r}: a full 64-character hexadecimal sha256 is "
                "required, and prefixes are not accepted"
            )
        hashes.append(digest)
    return hashes


def _result(conn: sqlite3.Connection, sha256: str, superseded: Mapping[int, str]) -> dict:
    document = export.load_document(conn, sha256)
    if document is None:
        return {"sha256": sha256, "found": False}
    document_id = document["document_id"]
    # No entry at all for a document whose every path now holds other content.
    occurrences = export.load_occurrences(conn, document_id).get(document_id, [])
    record = export.document_record(
        document, occurrences, superseded_by=superseded.get(document_id)
    )
    return {
        "sha256": record["sha256"],
        "found": True,
        **{field: record[field] for field in LOCATE_FIELDS},
    }


def locate(conn: sqlite3.Connection, hashes: Sequence[str]) -> list[dict]:
    """One result per hash from `normalise_hashes`, in input order, repeats included.

    One read transaction, so a concurrent `ingest` or `apply` cannot leave the results from
    different moments.
    """
    db.require_migrated(conn)
    conn.execute("BEGIN")
    try:
        superseded = export.load_superseded(conn)
        return [_result(conn, sha256, superseded) for sha256 in hashes]
    finally:
        conn.rollback()
