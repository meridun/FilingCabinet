"""The read-only half of a merge: two partial scans proposed as one PDF (docs/Architecture.md §6).

A human names the pair; this module resolves the two files, works out the order and the page
runs, and builds the plan. It also concatenates the pages, in memory: `apply` alone writes the
result under the root, and only from an explicit plan.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import db, ingest, organize

try:  # PyMuPDF is an optional extra ([ocr]/[dedup]).
    import pymupdf as _fitz
except Exception:  # pragma: no cover - depends on the local environment
    _fitz = None

_SHA256_RE = re.compile(r"[0-9a-fA-F]{64}")
_PRINTED_PAGE_RE = re.compile(r"\bpage\s+(\d{1,4})\b", re.IGNORECASE)
_RUN_RE = re.compile(r"([AB])(\d{1,6})(?:-(\d{1,6}))?", re.IGNORECASE)

Run = tuple[int, int, int]


class MergeError(ValueError):
    """The two files, or the page order asked for, cannot be merged. The message says why."""


@dataclass(frozen=True)
class Part:
    document_id: int
    sha256: str
    rel_path: str
    mtime: float
    size_bytes: int
    page_count: int


def require_pymupdf() -> None:
    if _fitz is None:
        raise MergeError(
            "merging needs PyMuPDF, which is not installed - install the [dedup] or [ocr] extra"
        )


def _open_pdf(data: bytes, name: str):
    """``data`` opened as a PDF this tool can copy pages from, or MergeError."""
    require_pymupdf()
    try:
        doc = _fitz.open(stream=data, filetype="pdf")
    except Exception as exc:  # PyMuPDF raises several unrelated types for a bad file
        raise MergeError(f"{name} cannot be read as a PDF: {exc}") from exc
    if not doc.is_pdf or doc.page_count < 1:
        doc.close()
        raise MergeError(f"{name} cannot be read as a PDF with pages")
    # An owner-only password opens without asking; copying its pages would drop the protection.
    if doc.needs_pass or (doc.metadata or {}).get("encryption"):
        doc.close()
        raise MergeError(f"{name} is encrypted - v1 merges unencrypted PDFs only")
    return doc


def page_count_of(data: bytes, name: str) -> int:
    with _open_pdf(data, name) as doc:
        return doc.page_count


def _rel_path(root: Path, value: str) -> str:
    path = Path(value)
    if not path.is_absolute():
        return path.as_posix()
    try:
        return ingest.rel_path_of(root.resolve(), path.resolve())
    except (OSError, ValueError) as exc:
        raise MergeError(f"{value} is outside the document root {root}") from exc


def resolve_part(conn: sqlite3.Connection, root: Path, value: str) -> Part:
    """The one live, unchanged PDF that ``value`` names: a full sha256, or a path in the root."""
    require_pymupdf()
    value = value.strip()
    if _SHA256_RE.fullmatch(value):
        column, key = "d.sha256", value.lower()
    else:
        column, key = "o.rel_path", _rel_path(root, value)
    rows = conn.execute(
        "SELECT d.document_id, d.sha256, o.rel_path FROM occurrence o "
        "JOIN document d ON d.document_id = o.document_id "
        f"WHERE {column} = ? AND o.missing_since IS NULL ORDER BY o.rel_path",
        (key,),
    ).fetchall()
    if not rows:
        raise MergeError(f"{value} is not in the index as a live file - run `ingest` first")
    if len(rows) > 1:
        paths = ", ".join(row["rel_path"] for row in rows)
        raise MergeError(f"{value} is held at several paths ({paths}) - name one by its path")
    (row,) = rows
    rel_path = row["rel_path"]
    if Path(rel_path).suffix.lower() != ".pdf":
        raise MergeError(f"{rel_path} is not a PDF - only PDF files can be merged")
    active = db.active_merge_of(conn, row["document_id"])
    if active is not None:
        raise MergeError(f"{rel_path} is already a part of merge {active} - undo that one first")
    path = Path(root) / rel_path
    try:
        stat = path.stat()
        data = path.read_bytes()
    except OSError as exc:
        raise MergeError(f"cannot read {rel_path}: {exc.strerror or exc}") from exc
    if hashlib.sha256(data).hexdigest() != row["sha256"]:
        raise MergeError(f"{rel_path} changed since it was indexed - run `ingest` first")
    return Part(
        document_id=row["document_id"],
        sha256=row["sha256"],
        rel_path=rel_path,
        mtime=stat.st_mtime,
        size_bytes=stat.st_size,
        page_count=page_count_of(data, rel_path),
    )


def _printed_pages(conn: sqlite3.Connection, part: Part) -> list[int]:
    return [
        int(number)
        for row in conn.execute(
            "SELECT text FROM page_ocr WHERE document_id = ? AND text IS NOT NULL",
            (part.document_id,),
        )
        for number in _PRINTED_PAGE_RE.findall(row["text"])
    ]


def propose_order(
    conn: sqlite3.Connection, first: Part, second: Part
) -> tuple[list[Part], dict]:
    """The likelier order and the evidence for it: the first rule that can tell them apart."""

    def scanned(part: Part) -> str:
        moment = datetime.fromtimestamp(part.mtime, timezone.utc)
        return f"{part.rel_path} {moment.isoformat(timespec='seconds')}"

    pages = {part: _printed_pages(conn, part) for part in (first, second)}
    for a, b in ((first, second), (second, first)):
        if pages[a] and pages[b] and max(pages[a]) < min(pages[b]):
            detail = "; ".join(
                f"{part.rel_path} prints pages {min(pages[part])}-{max(pages[part])}"
                for part in (a, b)
            )
            return [a, b], {"source": "printed_pages", "detail": detail}
    if first.mtime != second.mtime:
        order = sorted((first, second), key=lambda part: part.mtime)
        return order, {"source": "scan_time", "detail": "; ".join(map(scanned, order))}
    order = sorted((first, second), key=lambda part: (Path(part.rel_path).name, part.rel_path))
    return order, {"source": "filename", "detail": "; ".join(part.rel_path for part in order)}


def check_runs(runs: object, page_counts: Sequence[int]) -> None:
    """Every page of both parts exactly once, or MergeError. ``runs`` may come from a plan file."""
    if not isinstance(runs, (list, tuple)) or not runs:
        raise MergeError("the page order is empty or not a list")
    seen: set[tuple[int, int]] = set()
    for run in runs:
        # An exact type check: bool is a subclass of int.
        if (
            not isinstance(run, (list, tuple))
            or len(run) != 3
            or any(type(number) is not int for number in run)
        ):
            raise MergeError(f"the page run {run!r} is not [part, first, last]")
        part, first, last = run
        if not 1 <= part <= len(page_counts):
            raise MergeError(f"the page run {run!r} names no part")
        if not (1 <= first <= page_counts[part - 1] and 1 <= last <= page_counts[part - 1]):
            raise MergeError(
                f"pages {first}-{last} are out of range: part {part} has "
                f"{page_counts[part - 1]} page(s)"
            )
        for page in expand_run(run):
            if page in seen:
                raise MergeError(f"page {page[1]} of part {page[0]} is used more than once")
            seen.add(page)
    for part, count in enumerate(page_counts, start=1):
        for page in range(1, count + 1):
            if (part, page) not in seen:
                raise MergeError(f"page {page} of part {part} is left out")


def expand_run(run: Sequence[int]) -> list[tuple[int, int]]:
    """``(part, page)`` for each page of a checked run; a descending run reads backwards."""
    part, first, last = run
    step = 1 if last >= first else -1
    return [(part, page) for page in range(first, last + step, step)]


def parse_pages(spec: str, first: Part, second: Part) -> list[Run]:
    """An explicit order such as ``A1-3,B1-4``, where A and B are the files as typed."""
    runs: list[Run] = []
    for item in spec.split(","):
        match = _RUN_RE.fullmatch(item.strip())
        if match is None:
            raise MergeError(f"cannot read {item.strip()!r} in the page order - write A1-3,B1-4")
        letter, start, end = match.groups()
        runs.append(("AB".index(letter.upper()) + 1, int(start), int(end or start)))
    check_runs(runs, [first.page_count, second.page_count])
    return runs


def concatenate(parts: Sequence[bytes], runs: Sequence[Sequence[int]]) -> bytes:
    """The pages of ``parts`` in run order as one PDF: copied, never rendered or re-encoded."""
    require_pymupdf()
    sources = [_open_pdf(data, f"part {number}") for number, data in enumerate(parts, start=1)]
    try:
        with _fitz.open() as merged:
            for part, first, last in runs:
                merged.insert_pdf(sources[part - 1], from_page=first - 1, to_page=last - 1)
            return merged.tobytes(garbage=3, deflate=False)
    finally:
        for source in sources:
            source.close()


def _notes(conn: sqlite3.Connection, root: Path, part: Part) -> list[str]:
    notes = []
    with _open_pdf((Path(root) / part.rel_path).read_bytes(), part.rel_path) as doc:
        for label, present in (
            ("bookmarks", bool(doc.get_toc())),
            ("form fields", bool(doc.is_form_pdf)),
            ("attachments", doc.embfile_count() > 0),
        ):
            if present:
                notes.append(f"{part.rel_path}: its {label} will not be carried over")
    for row in conn.execute(
        "SELECT rel_path FROM occurrence WHERE document_id = ? AND rel_path != ? "
        "AND missing_since IS NULL ORDER BY rel_path",
        (part.document_id, part.rel_path),
    ):
        notes.append(f"{part.rel_path}: another copy at {row['rel_path']} is left alone")
    return notes


def build_merge_plan(
    conn: sqlite3.Connection,
    root: Path,
    parts: Sequence[Part],
    runs: Sequence[Run],
    evidence: dict,
    target_path: str,
    *,
    flipped: bool = False,
    explicit: bool = False,
) -> dict:
    """The plan payload `apply` reads back. ``runs`` index ``parts``, counting from 1."""
    if len({part.sha256 for part in parts}) != 2:
        raise MergeError("a merge needs two different documents")
    check_runs(runs, [part.page_count for part in parts])
    now = datetime.now(timezone.utc)
    return {
        "plan_version": organize.PLAN_VERSION,
        "kind": organize.PLAN_KIND_MERGE,
        "plan_id": f"merge-{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(3)}",
        "created_at": now.isoformat(timespec="microseconds"),
        "root": str(root),
        "entries": [
            {
                "parts": [
                    {
                        "sha256": part.sha256,
                        "current_path": part.rel_path,
                        "current_mtime": part.mtime,
                        "current_size": part.size_bytes,
                        "page_count": part.page_count,
                    }
                    for part in parts
                ],
                "page_runs": [list(run) for run in runs],
                "order_evidence": {**evidence, "flipped": flipped, "explicit": explicit},
                "expected_pages": sum(part.page_count for part in parts),
                "target_path": target_path,
                "notes": [note for part in parts for note in _notes(conn, root, part)],
            }
        ],
    }
