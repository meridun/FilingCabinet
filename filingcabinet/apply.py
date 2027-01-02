"""Phase 6 plan execution: `apply`, the move log, and `undo` (docs/Architecture.md §6).

The one module in the package that renames a file under ``[paths].root``. Everything it does is
driven by an *explicit* plan file a human passed on the command line: it never calls
:func:`organize.build_plan`, never re-derives a proposal, and never touches a file the plan did
not already list with ``status == 'move'``. That is the shape of the project invariant "tools
never move or rename documents unasked".

The plan file is **untrusted, human-editable input**. ``entries[].target_path`` is the only value
acted on - a name is never re-rendered from ``entries[].fields``, whose ``party`` / ``detail`` /
``doc_date`` originate in OCR text (attacker-influenceable content inside a scanned document) -
and the containment check (``resolved.is_relative_to(root.resolve())``) is re-run per entry
immediately before the write, because `propose`'s own check is time-of-check and `apply` runs
later, against a filesystem that may have changed underneath it. The plan's ``root`` must also
match the root the CLI resolves, so a plan file cannot retarget the tool at another tree.

Ordering per move is **write-ahead**: the ``move_log`` row is committed *before* the irreversible
rename, so no move can ever be unlogged - and unlogged means unreversible, which §6 forbids. The
inverse failure, a committed row whose rename then failed, is visible and benign: the row is
deleted on an in-process failure, and a crash-orphan is reported by `undo` as "target no longer
on disk" and reconciled by the next `ingest`.

Every entry is independent: a skip is a report, never an abort. Commits are per entry (the same
contract `ingest.run_ingest` keeps - an interrupted run is resumable, and one bad entry never
rolls back an earlier good move).

A **merge** plan (``kind == 'merge'``, from `propose-merge`) goes through the same two verbs. It
is also the one place this package creates a document (the merged PDF) or deletes one (`undo`
removes that same PDF, only while its bytes still hash to what was logged and both originals are
back). A merge is one unit: it completes, or it is put back, or `undo` finishes the recovery.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import db, ingest, merge, ocr, organize


class PlanError(RuntimeError):
    """An unusable plan file: unreadable, malformed, or of an unsupported ``plan_version``."""


STATUS_MOVED = "moved"
STATUS_SKIPPED = "skipped"
STATUS_IGNORED = "ignored"
STATUS_REVERSED = "reversed"
STATUS_MERGED = "merged"  # the merged PDF was created
STATUS_ARCHIVED = "archived"  # a part was retired into the archive
STATUS_REMOVED = "removed"  # `undo` deleted the merged PDF

_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
# The exact shape `merge.build_merge_plan` generates: a merge's plan_id names a folder.
_MERGE_PLAN_ID_RE = re.compile(r"merge-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{6}")
_STAGED_NAME = "merged.tmp"


@dataclass(frozen=True)
class MoveOutcome:
    """What happened to one plan entry (or one ``move_log`` row, for `undo`)."""

    document_id: int
    from_path: str
    to_path: str
    status: str
    reason: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class ApplySummary:
    """Run counts, the reporting shape `propose` already prints from ``organize.PlanSummary``."""

    plan_id: str
    entries: int = 0
    moved: int = 0
    reversed: int = 0
    skipped: int = 0
    ignored: int = 0
    errors: int = 0
    dry_run: bool = False
    merged: int = 0
    archived: int = 0
    removed: int = 0

    def as_dict(self) -> dict:
        return asdict(self)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def read_plan(path: str | Path) -> dict:
    """Load and validate a plan file. Raises :class:`PlanError` on anything unusable.

    Shape only - the security-relevant re-validation of each entry happens per entry in
    :func:`apply_plan`, immediately before the write.
    """
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PlanError(f"cannot read plan {path}: {exc.strerror or exc}") from exc
    try:
        plan = json.loads(raw)
    except ValueError as exc:
        raise PlanError(f"plan {path} is not valid JSON: {exc}") from exc
    if not isinstance(plan, Mapping):
        raise PlanError(f"plan {path} is not a JSON object")
    version = plan.get("plan_version")
    if version != organize.PLAN_VERSION:
        raise PlanError(
            f"plan {path} has plan_version {version!r}; this build reads "
            f"{organize.PLAN_VERSION} - re-run `propose` to rebuild it"
        )
    plan_id = plan.get("plan_id")
    if not isinstance(plan_id, str) or not plan_id.strip():
        raise PlanError(f"plan {path} has no plan_id")
    if not isinstance(plan.get("entries"), list):
        raise PlanError(f"plan {path} has no entries list")
    kind = plan.get("kind", organize.PLAN_KIND_MOVE)
    if kind not in (organize.PLAN_KIND_MOVE, organize.PLAN_KIND_MERGE):
        raise PlanError(f"plan {path} has an unknown kind {kind!r}")
    if kind == organize.PLAN_KIND_MERGE:
        _check_merge_plan_id(plan_id)
    return dict(plan)


def _check_merge_plan_id(plan_id: object) -> str:
    if not isinstance(plan_id, str) or not _MERGE_PLAN_ID_RE.fullmatch(plan_id):
        raise PlanError(f"{plan_id!r} is not a merge plan_id - re-run `propose-merge`")
    return plan_id


def _resolve_under_root(root: Path, rel: str | None) -> Path | None:
    """The absolute path ``rel`` names under ``root``, or ``None`` when it is not inside it.

    Absolute, drive-qualified, and traversing values are rejected before resolution; the
    resolved result must still be strictly inside the root (the root itself is not a document).
    """
    if not isinstance(rel, str) or not rel.strip():
        return None
    if rel.startswith(("/", "\\")) or _DRIVE_RE.match(rel) or Path(rel).is_absolute():
        return None
    try:
        resolved_root = root.resolve()
        candidate = resolved_root / rel
        resolved = candidate.resolve()
    except (OSError, ValueError):
        return None
    if resolved == resolved_root or not resolved.is_relative_to(resolved_root):
        return None
    # Containment is judged on the fully resolved path, but the final component keeps the plan's
    # own spelling: on Windows ``resolve()`` rewrites an existing name to its on-disk case, which
    # would silently turn a case-only rename (`foo.pdf` -> `Foo.pdf`) into a no-op.
    return resolved.parent / candidate.name


def _stability_reason(path: Path, mtime: float | None, size: int | None) -> str | None:
    """``None`` when the file is exactly what the plan recorded, else the reason to skip it.

    The cheap proxy agreed for concurrency with the sync client: the (mtime, size) pair plus a
    read-open probe, mirroring `ingest`'s incremental-skip contract. Nothing is re-hashed here.
    """
    try:
        stat = path.stat()
    except OSError as exc:
        return f"cannot stat {path.name}: {exc.strerror or exc}"
    if not path.is_file():
        return f"{path.name} is not a regular file"
    if size is not None and int(stat.st_size) != int(size):
        return f"size changed since the plan was built ({size} -> {stat.st_size})"
    if mtime is not None and float(stat.st_mtime) != float(mtime):
        return f"mtime changed since the plan was built ({mtime} -> {stat.st_mtime})"
    try:  # the sync client holds a lock mid-write: the same failure `run_ingest` tolerates
        with path.open("rb"):
            pass
    except OSError as exc:
        return f"locked or unreadable: {exc.strerror or exc}"
    return None


def _is_case_only(src: Path, dest: Path) -> bool:
    """A rename that differs only in case - not a collision on the case-insensitive host."""
    return src.parent == dest.parent and src.name.casefold() == dest.name.casefold()


def _move(src: Path, dest: Path) -> None:
    """Rename ``src`` to ``dest``, creating the destination folder.

    ``os.rename``, never ``os.replace``: replace clobbers an existing file silently and a
    document is never worth overwriting. Windows refuses to clobber outright; on POSIX a
    residual TOCTOU window remains between the caller's existence check and this call, accepted
    for a single-user corpus.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.rename(src, dest)


def _document_fields(fields: object) -> tuple[str | None, str | None, str | None, str | None]:
    """``(doc_date, party, doc_type, detail)`` from the plan's raw ``fields`` map.

    These are the pre-sanitization, OCR-derived values. They are bound as SQL parameters and
    never interpolated, and are never used to build a path - only ``target_path`` is. A
    ``doc_date`` that is not a plain ISO date is dropped rather than stored.
    """
    mapping = fields if isinstance(fields, Mapping) else {}

    def clean(key: str) -> str | None:
        value = mapping.get(key)
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    doc_date = clean("doc_date")
    if doc_date is not None and not _ISO_DATE_RE.fullmatch(doc_date):
        doc_date = None
    return doc_date, clean("party"), clean("doc_type"), clean("detail")


def _reindex(
    conn: sqlite3.Connection,
    document_id: int,
    from_path: str,
    to_path: str,
    landed: Path,
    fields: object,
    stamp: str,
) -> str | None:
    """Point the index at the moved file and commit the plan's fields.

    Never fatal: the file has already moved and the ``move_log`` row is truth, so index drift is
    appended to the outcome's reason and left for the next `ingest` to reconcile.
    """
    try:
        stat = landed.stat()
        mtime: float | None = stat.st_mtime
        size: int | None = stat.st_size
    except OSError:  # pragma: no cover - the file was just renamed into place
        mtime = size = None

    reason = None
    try:
        with conn:
            cursor = conn.execute(
                "UPDATE occurrence SET rel_path = ?, mtime = COALESCE(?, mtime), "
                "size_bytes = COALESCE(?, size_bytes) "
                "WHERE document_id = ? AND rel_path = ? AND missing_since IS NULL",
                (to_path, mtime, size, document_id, from_path),
            )
        if cursor.rowcount == 0:
            reason = "index not updated: no live occurrence at the old path; `ingest` reconciles"
    except sqlite3.IntegrityError:
        reason = f"index not updated: {to_path} is already indexed; `ingest` reconciles"

    with conn:
        conn.execute(
            "UPDATE document SET doc_date = ?, party = ?, doc_type = ?, detail = ?, "
            "updated_at = ? WHERE document_id = ?",
            (*_document_fields(fields), stamp, document_id),
        )
    return reason


def apply_plan(
    conn: sqlite3.Connection,
    plan: Mapping,
    *,
    root: Path,
    dry_run: bool = False,
    now: str | None = None,
) -> tuple[list[MoveOutcome], ApplySummary]:
    """Execute the ``status == 'move'`` entries of ``plan``, in plan order.

    Only entries the plan already marked ``move`` are acted on; ``noop`` / ``unclassified`` /
    ``collision`` / ``error`` are ignored and never retried. A skipped entry does not abort the
    batch. A merge plan is executed as one unit instead (:func:`_apply_merge`).
    """
    db.require_migrated(conn)
    root = Path(root)
    plan_id = str(plan.get("plan_id") or "")
    entries = plan.get("entries") or []
    stamp = now or _now()
    if plan.get("kind") == organize.PLAN_KIND_MERGE:
        return _apply_merge(conn, plan, root=root, dry_run=dry_run, stamp=stamp)

    outcomes: list[MoveOutcome] = []
    errors = 0

    def record(
        document_id: object, from_path: str, to_path: str, status: str, reason: str | None = None
    ) -> None:
        try:
            identifier = int(document_id)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            identifier = 0
        outcomes.append(MoveOutcome(identifier, from_path, to_path, status, reason))

    for entry in entries:
        if not isinstance(entry, Mapping):
            record(0, "", "", STATUS_IGNORED, "malformed plan entry")
            continue
        document_id = entry.get("document_id")
        from_path = str(entry.get("current_path") or "")
        to_path = str(entry.get("target_path") or "")
        status = entry.get("status")

        if status != organize.STATUS_MOVE:
            record(document_id, from_path, to_path, STATUS_IGNORED, f"plan status: {status}")
            continue
        try:
            document_id = int(document_id)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            record(document_id, from_path, to_path, STATUS_IGNORED, "entry has no document_id")
            continue

        # Re-run containment on both sides, now, against the live filesystem: `propose`'s check
        # was time-of-check and a plan file is hand-editable (docs/Architecture.md §6).
        source = _resolve_under_root(root, from_path)
        target = _resolve_under_root(root, to_path)
        if source is None or target is None:
            side = "current_path" if source is None else "target_path"
            record(
                document_id, from_path, to_path, STATUS_SKIPPED,
                f"{side} is outside the document root",
            )
            continue
        if _in_archive(root, source) or _in_archive(root, target):
            record(
                document_id, from_path, to_path, STATUS_SKIPPED,
                "the merge archive is not for ordinary moves - `undo` the merge instead",
            )
            continue

        unstable = _stability_reason(source, entry.get("current_mtime"), entry.get("current_size"))
        if unstable is not None:
            record(document_id, from_path, to_path, STATUS_SKIPPED, unstable)
            continue
        if target.exists() and not _is_case_only(source, target):
            record(document_id, from_path, to_path, STATUS_SKIPPED, "target already exists")
            continue
        if dry_run:
            record(document_id, from_path, to_path, STATUS_MOVED)
            continue

        with conn:  # write-ahead: logged before the irreversible rename, never after
            cursor = conn.execute(
                "INSERT INTO move_log (document_id, plan_id, from_path, to_path, applied_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (document_id, plan_id, from_path, to_path, stamp),
            )
        move_id = int(cursor.lastrowid)
        try:
            _move(source, target)
        except OSError as exc:
            with conn:  # the rename never happened: drop the row rather than leave it lying
                conn.execute("DELETE FROM move_log WHERE move_id = ?", (move_id,))
            errors += 1
            record(
                document_id, from_path, to_path, STATUS_SKIPPED,
                f"move failed: {exc.strerror or exc}",
            )
            continue
        reason = _reindex(
            conn, document_id, from_path, to_path, target, entry.get("fields"), stamp
        )
        record(document_id, from_path, to_path, STATUS_MOVED, reason)

    return outcomes, _summarize(plan_id, len(entries), outcomes, errors, dry_run)


def undo_plan(
    conn: sqlite3.Connection,
    plan_id: str,
    *,
    root: Path,
    dry_run: bool = False,
    now: str | None = None,
) -> tuple[list[MoveOutcome], ApplySummary]:
    """Reverse every un-undone ``move_log`` row of ``plan_id``, newest first.

    Reverse order so folder-creating moves unwind cleanly. An empty row set is a report, not an
    error: re-running `undo` on an already-undone plan is a no-op. A merge is reversed as one
    unit instead (:func:`_undo_merge`).
    """
    db.require_migrated(conn)
    root = Path(root)
    plan_id = str(plan_id)
    stamp = now or _now()
    if db.has_merges(conn):
        merged = conn.execute(
            "SELECT * FROM merge_log WHERE plan_id = ? AND undone_at IS NULL", (plan_id,)
        ).fetchone()
        if merged is not None:
            return _undo_merge(conn, merged, root=root, dry_run=dry_run, stamp=stamp)
    rows = conn.execute(
        "SELECT move_id, document_id, from_path, to_path FROM move_log "
        "WHERE plan_id = ? AND undone_at IS NULL ORDER BY move_id DESC",
        (plan_id,),
    ).fetchall()

    outcomes: list[MoveOutcome] = []
    errors = 0

    # An outcome names the movement *this* operation performs, so a reversal reads
    # from the log row's to_path back to its from_path.
    def record(row, status: str, reason: str | None = None) -> None:
        outcomes.append(
            MoveOutcome(
                int(row["document_id"]), str(row["to_path"]), str(row["from_path"]), status, reason
            )
        )

    for row in rows:
        move_id = int(row["move_id"])
        document_id = int(row["document_id"])
        from_path = str(row["from_path"])
        to_path = str(row["to_path"])

        source = _resolve_under_root(root, to_path)  # where the file is now
        target = _resolve_under_root(root, from_path)  # where it goes back to
        if source is None or target is None:
            record(row, STATUS_SKIPPED, "logged path is outside the document root")
            continue
        if not source.exists():
            record(row, STATUS_SKIPPED, "target no longer on disk")
            continue

        # The baseline is the pair `apply` wrote onto the occurrence row. Where the index has
        # since drifted there is nothing to compare, and the lock probe alone applies.
        occurrence = conn.execute(
            "SELECT mtime, size_bytes FROM occurrence WHERE rel_path = ? AND document_id = ?",
            (to_path, document_id),
        ).fetchone()
        if occurrence is None:
            note, baseline = "no indexed baseline; lock probe only", (None, None)
        else:
            note, baseline = None, (occurrence["mtime"], occurrence["size_bytes"])
        unstable = _stability_reason(source, *baseline)
        if unstable is not None:
            record(row, STATUS_SKIPPED, unstable)
            continue
        if target.exists() and not _is_case_only(source, target):
            record(row, STATUS_SKIPPED, "the original path is occupied")
            continue
        if dry_run:
            record(row, STATUS_REVERSED, note)
            continue

        try:
            _move(source, target)
        except OSError as exc:
            errors += 1
            record(row, STATUS_SKIPPED, f"reverse failed: {exc.strerror or exc}")
            continue
        with conn:  # the log first, as in `apply`: a crash mid-undo is reported, never silent
            conn.execute("UPDATE move_log SET undone_at = ? WHERE move_id = ?", (stamp, move_id))
        try:
            stat = target.stat()
            mtime: float | None = stat.st_mtime
            size: int | None = stat.st_size
        except OSError:  # pragma: no cover - the file was just renamed into place
            mtime = size = None
        try:
            with conn:
                conn.execute(
                    "UPDATE occurrence SET rel_path = ?, mtime = COALESCE(?, mtime), "
                    "size_bytes = COALESCE(?, size_bytes) "
                    "WHERE document_id = ? AND rel_path = ?",
                    (from_path, mtime, size, document_id, to_path),
                )
        except sqlite3.IntegrityError:
            note = f"index not updated: {from_path} is already indexed; `ingest` reconciles"
        record(row, STATUS_REVERSED, note)

    return outcomes, _summarize(plan_id, len(rows), outcomes, errors, dry_run)


def _summarize(
    plan_id: str, entries: int, outcomes: list[MoveOutcome], errors: int, dry_run: bool
) -> ApplySummary:
    counts: dict[str, int] = {}
    for outcome in outcomes:
        counts[outcome.status] = counts.get(outcome.status, 0) + 1
    return ApplySummary(
        plan_id=plan_id,
        entries=entries,
        moved=counts.get(STATUS_MOVED, 0),
        reversed=counts.get(STATUS_REVERSED, 0),
        skipped=counts.get(STATUS_SKIPPED, 0),
        ignored=counts.get(STATUS_IGNORED, 0),
        errors=errors,
        dry_run=bool(dry_run),
        merged=counts.get(STATUS_MERGED, 0),
        archived=counts.get(STATUS_ARCHIVED, 0),
        removed=counts.get(STATUS_REMOVED, 0),
    )


# --- merges --------------------------------------------------------------------------------


class _Refused(Exception):
    """A merge, or its undo, that may not go ahead. Nothing has been written when it is raised."""


@dataclass(frozen=True)
class _PartMove:
    """One part and the two places it can be: ``home`` before the merge, ``archived`` after."""

    document_id: int
    sha256: str
    page_count: int
    home: Path
    home_rel: str
    archived: Path
    archived_rel: str
    mtime: float | None = None
    size: int | None = None


def _in_archive(root: Path, path: Path) -> bool:
    """``path`` is a result of :func:`_resolve_under_root`.

    Trailing dots and spaces are folded because Windows drops them from a folder it creates.
    """
    parts = path.relative_to(root.resolve()).parts
    return any(part.rstrip(". ").casefold() == ingest.ARCHIVE_DIRNAME for part in parts)


def merge_target(root: Path, rel: object) -> tuple[Path, str]:
    """Where a merged file may be created, and its stored path; ValueError says why not.

    Shared by `propose-merge` and `apply`, which re-runs it on the untrusted plan.
    """
    target = _resolve_under_root(root, rel)  # type: ignore[arg-type]
    if target is None:
        raise ValueError(f"the destination {rel!r} is outside the document root")
    try:
        str(rel).encode("utf-8")
    except UnicodeEncodeError as exc:  # a lone surrogate: the index could not store it
        raise ValueError(f"the destination {rel!r} is not valid text") from exc
    if ":" in str(rel):
        raise ValueError(f"the destination {rel!r} contains ':'")
    if target.suffix.lower() != ".pdf":
        raise ValueError(f"the destination {rel!r} does not end in .pdf")
    if _in_archive(root, target):
        raise ValueError(f"the destination {rel!r} is inside the merge archive")
    if os.path.lexists(target):
        raise ValueError(f"the destination {rel!r} already exists")
    return target, ingest.rel_path_of(root.resolve(), target)


def _hash_or_none(path: Path) -> str | None:
    """The sha256 of the file at ``path``; None when nothing is there."""
    if not os.path.lexists(path):
        return None
    try:
        return ingest.sha256_file(path)
    except OSError as exc:
        raise _Refused(f"cannot read {path.name}: {exc.strerror or exc}") from exc


def _discard_staging(folder: Path) -> None:
    """Remove this plan's staged file and its folders, once empty. An archived part stays."""
    with contextlib.suppress(OSError):
        (folder / _STAGED_NAME).unlink()
    for leftover in (folder, folder.parent):
        with contextlib.suppress(OSError):
            leftover.rmdir()


def _merge_entry(plan: Mapping) -> Mapping:
    """The one entry of a merge plan, with the shape the checks below rely on."""
    entries = plan.get("entries")
    entry = entries[0] if isinstance(entries, list) and len(entries) == 1 else None
    parts = entry.get("parts") if isinstance(entry, Mapping) else None
    if (
        not isinstance(parts, list)
        or len(parts) != 2
        or not all(isinstance(part, Mapping) for part in parts)
    ):
        raise PlanError("a merge plan needs exactly one entry with two parts")
    return entry


def _check_not_applied(conn: sqlite3.Connection, plan_id: str) -> None:
    row = conn.execute(
        "SELECT completed_at, undone_at FROM merge_log WHERE plan_id = ?", (plan_id,)
    ).fetchone()
    if row is None:
        return
    if row["undone_at"] is not None:
        raise _Refused("this plan was applied and undone - re-run `propose-merge` to merge again")
    if row["completed_at"] is None:
        raise _Refused(
            f"an earlier apply of this plan was interrupted - `undo {plan_id}` recovers it"
        )
    raise _Refused("this plan was already applied")


def _check_part(
    conn: sqlite3.Connection, root: Path, plan_id: str, position: int, declared: Mapping
) -> tuple[_PartMove, bytes]:
    """One part of the plan, checked against the disk and the index, with the bytes hashed."""
    rel = str(declared.get("current_path") or "")
    source = _resolve_under_root(root, rel)
    if source is None:
        raise _Refused(f"part {position}: {rel!r} is outside the document root")
    if _in_archive(root, source):
        raise _Refused(f"part {position}: {rel} is inside the merge archive")
    mtime, size = declared.get("current_mtime"), declared.get("current_size")
    if type(mtime) not in (int, float) or type(size) is not int:
        raise _Refused(f"part {position}: the plan records no modification time or size")
    try:
        unstable = _stability_reason(source, mtime, size)
    except OverflowError:  # an integer no float can hold
        unstable = "the plan's modification time is out of range"
    if unstable is not None:
        raise _Refused(f"part {position}: {unstable}")
    try:
        data = source.read_bytes()
    except OSError as exc:
        raise _Refused(f"part {position}: cannot read {rel}: {exc.strerror or exc}") from exc
    sha256 = hashlib.sha256(data).hexdigest()
    if sha256 != declared.get("sha256"):
        raise _Refused(f"part {position}: the content changed since the plan was built")
    row = conn.execute(
        "SELECT d.document_id FROM occurrence o JOIN document d ON d.document_id = o.document_id "
        "WHERE o.rel_path = ? AND d.sha256 = ? AND o.missing_since IS NULL",
        (rel, sha256),
    ).fetchone()
    if row is None:
        raise _Refused(f"part {position}: the index has no live {rel} with this content")
    active = db.active_merge_of(conn, row["document_id"])
    if active is not None:
        raise _Refused(f"part {position}: {rel} is already a part of merge {active}")
    archived_rel = f"{ingest.ARCHIVE_DIRNAME}/{plan_id}/{position}_{source.name}"
    archived = _resolve_under_root(root, archived_rel)
    if archived is None:
        raise _Refused("the archive folder leads outside the document root")
    if os.path.lexists(archived):
        raise _Refused(f"{archived_rel} already exists")
    move = _PartMove(
        document_id=int(row["document_id"]),
        sha256=sha256,
        page_count=merge.page_count_of(data, rel),
        home=source,
        home_rel=rel,
        archived=archived,
        archived_rel=archived_rel,
        mtime=mtime,
        size=size,
    )
    return move, data


def _stage(folder: Path, data: bytes) -> Path:
    """Write ``data`` into the plan's archive folder and prove the disk holds exactly that."""
    folder.mkdir(parents=True, exist_ok=True)
    staged = folder / _STAGED_NAME
    with staged.open("wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    if ingest.sha256_file(staged) != hashlib.sha256(data).hexdigest():
        raise OSError("the merged file did not reach the disk intact")
    return staged


def _log_merge(
    conn: sqlite3.Connection,
    plan_id: str,
    parts: list[_PartMove],
    *,
    merged_sha256: str,
    merged_rel: str,
    runs: list,
    stamp: str,
) -> int:
    """The write-ahead rows of one merge, in one transaction. Returns ``merge_id``."""
    with conn:
        merge_id = int(
            conn.execute(
                "INSERT INTO merge_log (plan_id, merged_sha256, merged_path, page_count, "
                "page_runs, applied_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    plan_id, merged_sha256, merged_rel, sum(part.page_count for part in parts),
                    json.dumps(runs), stamp,
                ),
            ).lastrowid
        )
        for position, part in enumerate(parts, start=1):
            move_id = conn.execute(
                "INSERT INTO move_log (document_id, plan_id, from_path, to_path, applied_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (part.document_id, plan_id, part.home_rel, part.archived_rel, stamp),
            ).lastrowid
            conn.execute(
                "INSERT INTO merge_part (merge_id, position, document_id, page_count, move_id) "
                "VALUES (?, ?, ?, ?, ?)",
                (merge_id, position, part.document_id, part.page_count, move_id),
            )
    return merge_id


def _mark_missing(conn: sqlite3.Connection, rel_path: str, stamp: str) -> None:
    conn.execute(
        "UPDATE occurrence SET missing_since = ? WHERE rel_path = ? AND missing_since IS NULL",
        (stamp, rel_path),
    )


def _index_merge(
    conn: sqlite3.Connection,
    root: Path,
    merge_id: int,
    parts: list[_PartMove],
    target: Path,
    merged_rel: str,
    merged_sha256: str,
    runs: list,
    stamp: str,
) -> int:
    """Point the index at the merged file and complete the log, in one transaction."""
    with conn:
        for part in parts:
            _mark_missing(conn, part.home_rel, stamp)
        _mark_missing(conn, merged_rel, stamp)  # a stale row must not pass for "unchanged"
        ingest.upsert_file(conn, root, target, now=stamp, scan_id=None)
        document_id = int(
            conn.execute(
                "SELECT document_id FROM document WHERE sha256 = ?", (merged_sha256,)
            ).fetchone()["document_id"]
        )
        pages = [page for run in runs for page in merge.expand_run(run)]
        carried = 0
        for number, (position, page) in enumerate(pages, start=1):
            source = (parts[position - 1].document_id, page)
            row = conn.execute(
                "SELECT p.note, p.ocr_source, d.page_count FROM page_ocr p "
                "JOIN document d ON d.document_id = p.document_id "
                "WHERE p.document_id = ? AND p.page_number = ?",
                source,
            ).fetchone()
            if row is None:
                continue
            # Drive answered for the part, never for the merged file, so its answer stays behind.
            note = ocr.note_without_drive_answer(row["note"])
            # The whole-document Drive text of a one-page part is this page's own.
            own_text = row["ocr_source"] == "drive" and row["page_count"] == 1
            ocr_source = "drive_page" if own_text else row["ocr_source"]
            carried += conn.execute(
                "INSERT OR IGNORE INTO page_ocr (document_id, page_number, text, confidence, "
                "rung, ocr_source, status, note, updated_at) "
                "SELECT ?, ?, text, confidence, rung, ?, status, ?, ? "
                "FROM page_ocr WHERE document_id = ? AND page_number = ?",
                (document_id, number, ocr_source, note, stamp, *source),
            ).rowcount
        if carried:
            ocr.roll_up_document(conn, document_id, stamp)
        conn.execute(
            "UPDATE merge_log SET completed_at = ? WHERE merge_id = ?", (stamp, merge_id)
        )
    return document_id


def _put_back(moved: list[_PartMove]) -> None:
    """Return archived parts to where they were. Raises OSError rather than overwrite."""
    for part in reversed(moved):
        if os.path.lexists(part.home):
            raise FileExistsError(17, "the original path is occupied", str(part.home))
        _move(part.archived, part.home)


def _apply_merge(
    conn: sqlite3.Connection, plan: Mapping, *, root: Path, dry_run: bool, stamp: str
) -> tuple[list[MoveOutcome], ApplySummary]:
    """Create the merged PDF and retire its two parts: all of it, or none of it.

    Every check comes before the first write. After that the order is stage, log, rename, index:
    a failure in this process is put back here, and a crash leaves the logged rows from which
    `undo` recovers.
    """
    plan_id = _check_merge_plan_id(plan.get("plan_id"))
    entry = _merge_entry(plan)
    if not db.has_merges(conn):
        raise PlanError("this index has no merge tables - run `filingcabinet migrate` first")
    root = root.resolve()
    folder = root / ingest.ARCHIVE_DIRNAME / plan_id
    target_label = str(entry.get("target_path") or "")
    source_label = str(entry["parts"][0].get("current_path") or "")

    def refused(reason: str, errors: int = 0) -> tuple[list[MoveOutcome], ApplySummary]:
        outcomes = [MoveOutcome(0, source_label, target_label, STATUS_SKIPPED, reason)]
        return outcomes, _summarize(plan_id, 1, outcomes, errors, dry_run)

    try:
        _check_not_applied(conn, plan_id)
        checked = [
            _check_part(conn, root, plan_id, position, declared)
            for position, declared in enumerate(entry["parts"], start=1)
        ]
        parts = [part for part, _data in checked]
        if parts[0].document_id == parts[1].document_id:
            raise _Refused("both parts are the same document")
        runs = entry.get("page_runs")
        merge.check_runs(runs, [part.page_count for part in parts])
        target, merged_rel = merge_target(root, entry.get("target_path"))
        data = merge.concatenate([data for _part, data in checked], runs)
        pages = merge.page_count_of(data, "the merged file")
        if not pages == sum(part.page_count for part in parts) == entry.get("expected_pages"):
            raise _Refused(
                f"the page count check failed: the merged file has {pages} page(s), the plan "
                f"expects {entry.get('expected_pages')!r}"
            )
    except (_Refused, ValueError) as exc:  # MergeError is a ValueError
        return refused(str(exc))
    merged_sha256 = hashlib.sha256(data).hexdigest()

    def done(document_id: int) -> tuple[list[MoveOutcome], ApplySummary]:
        outcomes = [
            MoveOutcome(document_id, "", merged_rel, STATUS_MERGED),
            *(
                MoveOutcome(part.document_id, part.home_rel, part.archived_rel, STATUS_ARCHIVED)
                for part in parts
            ),
        ]
        return outcomes, _summarize(plan_id, 1, outcomes, 0, dry_run)

    if dry_run:
        return done(0)

    try:
        staged = _stage(folder, data)
        merge_id = _log_merge(
            conn, plan_id, parts,
            merged_sha256=merged_sha256, merged_rel=merged_rel, runs=runs, stamp=stamp,
        )
    except (OSError, sqlite3.Error) as exc:
        _discard_staging(folder)
        return refused(f"merge failed before any file moved: {exc}", errors=1)

    placed, moved = False, []
    try:
        _move(staged, target)
        placed = True
        for part in parts:
            changed = _stability_reason(part.home, part.mtime, part.size)
            if changed is not None:
                raise OSError(changed)
            _move(part.home, part.archived)
            moved.append(part)
        document_id = _index_merge(
            conn, root, merge_id, parts, target, merged_rel, merged_sha256, runs, stamp
        )
    except Exception as exc:  # whatever went wrong, the originals go back
        try:
            _put_back(moved)
            if placed:
                if _hash_or_none(target) != merged_sha256:
                    raise OSError(f"{merged_rel} is no longer the file this run created")
                target.unlink()
            with conn:  # children first: merge_part references both logs
                # By move_id: an edited move plan can share this plan_id, and its rows stay.
                move_ids = conn.execute(
                    "SELECT move_id FROM merge_part WHERE merge_id = ?", (merge_id,)
                ).fetchall()
                conn.execute("DELETE FROM merge_part WHERE merge_id = ?", (merge_id,))
                conn.executemany("DELETE FROM move_log WHERE move_id = ?", map(tuple, move_ids))
                conn.execute("DELETE FROM merge_log WHERE merge_id = ?", (merge_id,))
        except (OSError, sqlite3.Error, _Refused) as again:
            return refused(
                f"merge failed: {exc}; putting the files back also failed: {again} - run "
                f"`undo {plan_id}` to recover",
                errors=1,
            )
        _discard_staging(folder)
        return refused(f"merge failed: {exc}; both originals are in place", errors=1)
    return done(document_id)


def _check_undo_part(part: _PartMove, *, interrupted: bool) -> bool:
    """True when the part has to come back from the archive, False when it is already home."""
    archived, home = _hash_or_none(part.archived), _hash_or_none(part.home)
    if archived is not None:
        if archived != part.sha256:
            raise _Refused(f"the archived original {part.archived_rel} changed since the merge")
        if home is not None:
            raise _Refused(
                f"the original path {part.home_rel} is occupied; the original is at "
                f"{part.archived_rel}"
            )
        return True
    # An interrupted merge may never have moved this part, and its owner may have edited it since:
    # with no archived copy, whatever is at the original path is the part.
    if home is not None and (interrupted or home == part.sha256):
        return False
    raise _Refused(
        f"an original is missing: expected at {part.archived_rel} (or back at {part.home_rel}) "
        "with its original content - restore it there, then run `undo` again"
    )


def _undo_merge(
    conn: sqlite3.Connection, logged: sqlite3.Row, *, root: Path, dry_run: bool, stamp: str
) -> tuple[list[MoveOutcome], ApplySummary]:
    """Bring both parts back and delete the merged PDF: all of it, or none of it.

    Also the recovery for an interrupted `apply` or `undo`, so each file may already be where it
    belongs. The merged file is deleted only while its bytes hash to ``merged_sha256`` and only
    after both originals are home.
    """
    root = root.resolve()
    plan_id, merged_rel = str(logged["plan_id"]), str(logged["merged_path"])
    merged_sha256 = str(logged["merged_sha256"])
    interrupted = logged["completed_at"] is None
    folder = root / ingest.ARCHIVE_DIRNAME / plan_id
    rows = conn.execute(
        "SELECT p.document_id, p.page_count, d.sha256, l.from_path, l.to_path "
        "FROM merge_part p JOIN document d ON d.document_id = p.document_id "
        "JOIN move_log l ON l.move_id = p.move_id WHERE p.merge_id = ? ORDER BY p.position",
        (logged["merge_id"],),
    ).fetchall()
    document = conn.execute(
        "SELECT document_id FROM document WHERE sha256 = ?", (merged_sha256,)
    ).fetchone()
    document_id = 0 if document is None else int(document["document_id"])

    def refused(reason: str, errors: int = 0) -> tuple[list[MoveOutcome], ApplySummary]:
        outcomes = [MoveOutcome(document_id, merged_rel, "", STATUS_SKIPPED, reason)]
        return outcomes, _summarize(plan_id, len(rows), outcomes, errors, dry_run)

    try:
        # Before any look at the disk: an archived merged file is not a missing one.
        later = db.active_merge_of(conn, document_id)
        if later is not None:
            raise _Refused(f"the merged file is a part of merge {later} - `undo {later}` first")
        parts = []
        for row in rows:
            home = _resolve_under_root(root, row["from_path"])
            archived = _resolve_under_root(root, row["to_path"])
            if home is None or archived is None:
                raise _Refused("logged path is outside the document root")
            parts.append(
                _PartMove(
                    int(row["document_id"]), row["sha256"], int(row["page_count"]),
                    home, row["from_path"], archived, row["to_path"],
                )
            )
        away = [part for part in parts if _check_undo_part(part, interrupted=interrupted)]
        target = _resolve_under_root(root, merged_rel)
        if target is None:
            raise _Refused("logged path is outside the document root")
        # A staged file means the merged one was never put in place: anything there is not ours.
        never_placed = interrupted and os.path.lexists(folder / _STAGED_NAME)
        current = None if never_placed else _hash_or_none(target)
        if current is not None and current != merged_sha256:
            raise _Refused(f"{merged_rel} changed since the merge; every file is left in place")
        if current is None:
            for row in conn.execute(
                "SELECT rel_path FROM occurrence WHERE document_id = ? AND rel_path != ? "
                "AND missing_since IS NULL ORDER BY rel_path",
                (document_id, merged_rel),
            ):
                if os.path.lexists(root / row["rel_path"]):
                    raise _Refused(
                        f"the merged file is now at {row['rel_path']} - undo that move first"
                    )
    except _Refused as exc:
        return refused(str(exc))

    if not dry_run:
        moved: list[_PartMove] = []
        try:
            for part in away:
                _move(part.archived, part.home)
                moved.append(part)
            if current is not None:
                if _hash_or_none(target) != merged_sha256:
                    raise OSError(f"{merged_rel} changed during the undo")
                target.unlink()
        except (OSError, _Refused) as exc:
            try:
                for part in reversed(moved):
                    _move(part.home, part.archived)
            except OSError as again:
                return refused(
                    f"undo failed: {exc}; returning the parts to the archive also failed: "
                    f"{again} - run `undo {plan_id}` again",
                    errors=1,
                )
            return refused(f"undo failed: {exc}; nothing was changed", errors=1)
        try:
            with conn:
                conn.execute(
                    "UPDATE merge_log SET undone_at = ? WHERE merge_id = ?",
                    (stamp, logged["merge_id"]),
                )
                conn.execute(  # not by plan_id, which an edited move plan can share
                    "UPDATE move_log SET undone_at = ? WHERE undone_at IS NULL AND move_id IN "
                    "(SELECT move_id FROM merge_part WHERE merge_id = ?)",
                    (stamp, logged["merge_id"]),
                )
                for part in parts:
                    ingest.upsert_file(conn, root, part.home, now=stamp, scan_id=None)
                if not never_placed:
                    _mark_missing(conn, merged_rel, stamp)
        except (OSError, sqlite3.Error) as exc:
            return refused(
                f"the files are restored but the index was not updated: {exc} - run "
                f"`undo {plan_id}` again",
                errors=1,
            )
        _discard_staging(folder)

    outcomes = [
        MoveOutcome(
            part.document_id, part.archived_rel, part.home_rel, STATUS_REVERSED,
            None if part in away else "already at its original path",
        )
        for part in parts
    ]
    if current is not None:
        outcomes.append(MoveOutcome(document_id, merged_rel, "", STATUS_REMOVED))
    else:
        reason = "the merged file was never created" if never_placed else "it was already gone"
        outcomes.append(MoveOutcome(document_id, merged_rel, "", STATUS_IGNORED, reason))
    return outcomes, _summarize(plan_id, len(rows), outcomes, 0, dry_run)
