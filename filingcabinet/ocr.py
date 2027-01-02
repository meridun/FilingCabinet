"""Phase 4 OCR ladder (docs/Architecture.md §5).

Per-page ladder driven by `[ocr].ladder`: `local` reads the embedded PyMuPDF text layer and
falls back to tesseract on rasterized pages; `drive` fetches Google Drive's own text layer
through the Drive API (`filingcabinet.drive`) when the instance has authorized it; `vision` is
agent-driven, marked here and committed later by `submit_vision_text`. An unimplemented rung
name is still skipped with a recorded reason rather than treated as an error.

Drive returns one text blob per file, with no page boundaries. A one-page document is therefore
converted from its file on Drive, while in a longer one each page that reaches the `drive` rung is
cut out, uploaded as a one-page PDF and converted on its own, so the text on a page is that page's.
`page_ocr.ocr_source` says which: `drive_page` is one page's own text out of several, `drive` is
text for the whole document. Without a usable Drive session the rung records
`rung_unavailable:drive` and the next run resumes at it; `submit_drive_text` (`ocr submit --source
drive`) stays as the agent fallback for anything the API path skips. It gets one blob for the whole
document, so its text lands on the lowest-numbered waiting page.

A page is done when its recorded confidence reaches `[ocr].min_confidence`; a page below it
resumes at the rung *after* the one recorded, so re-runs strictly advance and a page whose
ladder is spent settles at `exhausted` instead of being retried forever. The exception is a rung
that was *unavailable* rather than insufficient (no tesseract, an unimplemented rung): the reason
is recorded on the page and that rung is retried on the next run, so installing the toolchain a
`doctor` report asked for actually fixes the page. Re-escalation never blanks an indexed page: a
deferral moves the ladder bookkeeping and keeps the text already read.

A one-page document Drive could not find (`drive_not_found`) may only be late in uploading, so
later runs ask Drive again: a bounded number of times, counted per document in `drive_lookup`
(migration 008) and spaced by `DRIVE_RETRY_DELAYS`. Such a retry asks Drive directly rather than
walking the ladder a second time, and one that finds nothing leaves the page as it was. An uploaded
page needs no file on Drive, so it has no such answer; a page of a longer document that an older
version recorded as not found is asked once, whatever its lookups.

Any other quality answer from Drive (`DRIVE_ANSWER_NOTES`) is final for the page: it is kept in
the page's note, beside the reason an earlier rung could not run (`tesseract_missing;drive_empty`),
and replayed instead of fetched. A local read that produced nothing is kept the same way while the
page waits for Drive (`drive_offline;tesseract_empty`), so tesseract does not read it again.

No lock is held while a page is read or fetched, so `ocr submit` can commit during a run. A page is
written only if its row is still the one read at the start of the document, checked under the write
lock; otherwise the run's result for it is discarded.

Read-only on the document tree - pages are opened read-only, and rasterized or cut out into an OS
temporary directory, never under [paths].root (docs/Architecture.md §6); every write lands in
the SQLite index. The toolchain is optional: a missing tesseract (or a missing PyMuPDF) makes
pages report `skipped` with a note, never raises and never fails the run.
"""

from __future__ import annotations

import re
import shutil
import sqlite3
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path

from . import db
from . import drive as drive_mod
from .ingest import rel_prefix_filter

RENDER_DPI = 300
MAX_SUBMIT_CHARS = 1_000_000
TESSERACT_TIMEOUT_S = 120

# Types the render stack is expected to open on every supported PyMuPDF, so a failure to open one
# means a corrupt or unreadable file and is counted in `errors`. Deliberately independent of
# ingest's defaults, and not a candidate filter: every live document is still attempted, so a
# type outside this set that the installed stack happens to open (office formats on a newer
# MuPDF) is OCR'd as before. One that does not open - a `.qfx` export an instance indexes by hash
# through `[ingest].extensions`, or `.webp` / `.heic`, which MuPDF has no decoder for - is left
# without OCR text and is not an error: nothing about the file is wrong, and it would otherwise
# be counted again on every run. Only that failure depends on this set: a file that is missing,
# locked or encrypted, or that fails after it opened, is an error whatever its type.
OCR_EXTENSIONS = frozenset(
    {
        ".pdf", ".xps", ".oxps", ".epub", ".cbz", ".fb2", ".mobi",
        ".svg", ".txt", ".html", ".htm", ".xhtml",
        ".png", ".jpg", ".jpeg", ".jpe", ".jfif", ".tif", ".tiff", ".bmp", ".gif", ".jp2", ".jpx",
        ".pnm", ".pgm", ".ppm", ".pbm", ".pam", ".psd",
    }
)  # fmt: skip

DEFAULT_LADDER: tuple[str, ...] = ("local", "vision")
DEFAULT_MIN_CONFIDENCE = 0.75

# Text density at which a page's confidence stops being scaled down: a page with fewer
# characters than this is treated as a fragment, not as a read text layer.
_DENSITY_CHARS = 200

STATUS_OK = "ok"
STATUS_PENDING_VISION = "pending_vision"
STATUS_PENDING_DRIVE = "pending_drive"
STATUS_SKIPPED = "skipped"
STATUS_EXHAUSTED = "exhausted"

# Statuses that park a page waiting for an agent round trip rather than finishing it.
_AGENT_PENDING = (STATUS_PENDING_VISION, STATUS_PENDING_DRIVE)

# Asserted, not measured - the same convention the vision rung uses. It means "an agent
# answered", never "the read is perfect": Drive returns no confidence score of its own.
DRIVE_CONFIDENCE = 1.0

# Notes record *why* a rung produced nothing. An availability reason (the toolchain or the rung
# itself is missing) describes the environment, not the page, so it is retryable; a quality
# reason (a thin or garbled read) is not - that is what the strictly-advancing resume rule is for.
NOTE_TESSERACT_MISSING = "tesseract_missing"
NOTE_RUNG_UNAVAILABLE = "rung_unavailable:"
# Drive answered with nothing. A quality reason, not an availability one: Drive OCR is
# opportunistic, so the rung is not retried and the page resumes strictly after it.
NOTE_DRIVE_EMPTY = "drive_empty"
# The API returned more text than any submit may carry. Quality class, like `drive_empty`.
NOTE_DRIVE_TOO_LONG = drive_mod.NOTE_TOO_LONG
# Drive's final answers. `drive_not_found` is deliberately not one: the file may only be late in
# uploading, and its bounded retry would never run if it were replayed.
DRIVE_ANSWER_NOTES = frozenset(
    {NOTE_DRIVE_EMPTY, NOTE_DRIVE_TOO_LONG, drive_mod.NOTE_CONVERT_FAILED}
)
# What `local` records when tesseract ran (or the page would not render) and nothing better came.
LOCAL_ANSWER_NOTES = frozenset({"tesseract_empty", "tesseract_below_text_layer", "render_failed"})
# A stored note is `<reason>;<local answer>;<drive answer>`, each part optional.
NOTE_SEPARATOR = ";"

# Minimum waits between lookups of a document Drive answered `drive_not_found` for: one first
# lookup, then at most one retry per entry, each only once its wait since the last miss is over.
DRIVE_RETRY_DELAYS: tuple[timedelta, ...] = (
    timedelta(0),
    timedelta(hours=1),
    timedelta(hours=6),
    timedelta(hours=24),
    timedelta(hours=72),
)

# Drive returns image files with a trailing `Image labels: [...]` machine annotation. Anchored at
# the end of the string, so no interior line is touched. Both quantifiers are *possessive* (`*+`,
# Python >= 3.11) and that is load-bearing, not style: `[^\n]*` and `\s*` are adjacent over
# overlapping classes (space, tab) in front of an anchor, so a backtracking engine retries every
# split of a trailing whitespace run - quadratic in that run's length whenever the tail fails to
# match (measured 3.5 s at 32k spaces, extrapolating to about an hour at the MAX_SUBMIT_CHARS
# cap). Possessive quantifiers never give characters back, which makes the scan linear, and the
# accepted language is unchanged: any character `[^\n]*+` keeps from `\s*+` is itself whitespace
# that `\s*+` would have had to consume to reach `\Z` anyway.
# `test_strip_drive_trailer_runs_linearly` enforces the property instead of asserting it.
_DRIVE_TRAILER_RE = re.compile(r"(?:\A|\n)[ \t]*Image labels:[^\n]*+\s*+\Z")

# page_ocr.ocr_source is the fine vocabulary; document.ocr_source keeps §5's coarse one.
_COARSE_SOURCE = {
    "local_text": "local",
    "local_tesseract": "local",
    "drive": "drive",
    "drive_page": "drive",
    "vision": "vision",
}
_COARSE_RANK = {"local": 0, "drive": 1, "vision": 2}

# What `ocr_document` reads of a page and compares again before writing it. `text` is included
# because two writes can carry the same timestamp.
_PAGE_COLUMNS = "page_number, text, confidence, rung, ocr_source, status, note, updated_at"

try:  # PyMuPDF is an optional extra ([ocr]/[dedup]); OCR degrades to unavailable.
    import pymupdf as _fitz
except Exception:  # pragma: no cover - depends on the local environment
    _fitz = None


class UnrenderableDocument(Exception):
    """The render stack cannot parse a readable file as a document."""


@dataclass(frozen=True)
class OcrConfig:
    ladder: tuple[str, ...] = DEFAULT_LADDER
    min_confidence: float = DEFAULT_MIN_CONFIDENCE

    @classmethod
    def from_mapping(cls, mapping: dict | None) -> "OcrConfig":
        """Read `[ocr]`, tolerating a missing or malformed table (config is user input)."""
        if not isinstance(mapping, dict):
            return cls()
        raw_ladder = mapping.get("ladder")
        ladder: tuple[str, ...] = ()
        if isinstance(raw_ladder, (list, tuple)):
            # The separator is replaced so that a rung name, which `rung_unavailable:<name>` puts
            # in a note, can never be read as another part of it.
            ladder = tuple(
                str(name).strip().lower().replace(NOTE_SEPARATOR, "_")
                for name in raw_ladder
                if str(name).strip()
            )
        try:
            min_confidence = float(mapping.get("min_confidence", DEFAULT_MIN_CONFIDENCE))
        except (TypeError, ValueError):
            min_confidence = DEFAULT_MIN_CONFIDENCE
        return cls(
            ladder=ladder or DEFAULT_LADDER,
            min_confidence=min(1.0, max(0.0, min_confidence)),
        )


@dataclass(frozen=True)
class OcrSummary:
    documents: int = 0
    pages: int = 0
    ok: int = 0
    pending_vision: int = 0
    pending_drive: int = 0
    skipped: int = 0
    exhausted: int = 0
    # Pages whose recorded reason is an unavailable rung: the operator-facing signal that the run
    # degraded for an environment reason (KNOWN_ENV_LIMITS - tesseract may be absent) rather than
    # because the pages were unreadable. Counted alongside the statuses, never instead of them.
    degraded: int = 0
    errors: int = 0

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class PageResult:
    text: str | None = None
    confidence: float = 0.0
    rung: str | None = None
    ocr_source: str | None = None
    status: str = STATUS_SKIPPED
    note: str | None = None


def _now() -> str:
    """UTC ISO timestamp, microsecond precision (matches ingest._now)."""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _merge(a: OcrSummary, b: OcrSummary) -> OcrSummary:
    return OcrSummary(
        documents=a.documents + b.documents,
        pages=a.pages + b.pages,
        ok=a.ok + b.ok,
        pending_vision=a.pending_vision + b.pending_vision,
        pending_drive=a.pending_drive + b.pending_drive,
        skipped=a.skipped + b.skipped,
        exhausted=a.exhausted + b.exhausted,
        degraded=a.degraded + b.degraded,
        errors=a.errors + b.errors,
    )


def confidence_of(text: str | None) -> float:
    """Heuristic per-page confidence in [0.0, 1.0] for text with no OCR-reported score.

    Two factors: how much of the text is legible characters (mojibake and U+FFFD drag it
    down) and how much text there is at all (a five-character fragment is not a read page).
    A clean embedded text layer scores ~1.0; an empty or garbled one falls below the default
    0.75 threshold and escalates.
    """
    if not text or not text.strip():
        return 0.0
    stripped = text.strip()
    legible = sum(
        1 for ch in stripped if ch != "�" and (ch.isspace() or ch.isprintable())
    )
    printable_ratio = legible / len(stripped)
    density = min(1.0, len(stripped) / _DENSITY_CHARS)
    return round(printable_ratio * density, 3)


def tesseract_version() -> str | None:
    """Installed tesseract version, or None when it is absent or unusable. Never raises."""
    if shutil.which("tesseract") is None:
        return None
    try:
        proc = subprocess.run(
            ["tesseract", "--version"],  # argv list, never shell=True
            capture_output=True,
            timeout=TESSERACT_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    output = (proc.stdout or proc.stderr or b"").decode("utf-8", errors="replace")
    first = output.strip().splitlines()[0] if output.strip() else ""
    return first.strip() or None


def pymupdf_version() -> str | None:
    """Installed PyMuPDF version, or None when the optional extra is absent."""
    if _fitz is None:
        return None
    return str(getattr(_fitz, "__version__", "unknown"))


def parse_tesseract_tsv(tsv: str) -> tuple[str, float]:
    """(text, confidence) from tesseract's TSV output.

    The input is derived from document content, so every row is treated as untrusted:
    short, malformed, or non-numeric rows are skipped rather than raising.
    """
    lines = tsv.splitlines()
    if not lines:
        return "", 0.0
    header = lines[0].split("\t")
    try:
        conf_index = header.index("conf")
        text_index = header.index("text")
    except ValueError:  # no header: fall back to tesseract's fixed column order
        conf_index, text_index = 10, 11
    words: list[str] = []
    confidences: list[float] = []
    for line in lines[1:]:
        fields = line.split("\t")
        if len(fields) <= max(conf_index, text_index):
            continue
        word = fields[text_index].strip()
        if not word:
            continue
        try:
            confidence = float(fields[conf_index])
        except ValueError:
            continue
        if confidence < 0:  # -1 marks layout rows, not words
            continue
        words.append(word)
        confidences.append(confidence)
    if not words:
        return "", 0.0
    return " ".join(words), round(sum(confidences) / len(confidences) / 100.0, 3)


def run_tesseract(image_path: Path) -> tuple[str, float]:
    """OCR one rendered page image. Returns ("", 0.0) rather than raising on any failure."""
    try:
        proc = subprocess.run(
            ["tesseract", str(image_path), "stdout", "tsv"],  # argv list, never shell=True
            capture_output=True,
            timeout=TESSERACT_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return "", 0.0
    if proc.returncode != 0:
        return "", 0.0
    return parse_tesseract_tsv((proc.stdout or b"").decode("utf-8", errors="replace"))


def extract_text_layer(page) -> str:
    """The page's embedded text layer, or "" when it has none."""
    return page.get_text("text") or ""


def _render_page(page, tmp_dir: Path) -> Path | None:
    """Rasterize a page into ``tmp_dir``. Never writes under the document root."""
    try:
        zoom = RENDER_DPI / 72.0
        pixmap = page.get_pixmap(matrix=_fitz.Matrix(zoom, zoom))
        target = Path(tmp_dir) / f"page-{getattr(page, 'number', 0) + 1}.png"
        pixmap.save(target)
        return target
    except Exception:  # render stacks raise library-private types
        return None


def _rung_local(
    page,
    *,
    tmp_dir: Path,
    min_confidence: float,
    extractor: Callable = extract_text_layer,
    runner: Callable[[Path], tuple[str, float]] = run_tesseract,
    **_kwargs,
) -> PageResult:
    """Text layer first; tesseract on the rasterized page only when the layer is too thin."""
    try:
        text = extractor(page) or ""
    except Exception:
        text = ""
    confidence = confidence_of(text)
    if confidence >= min_confidence:
        return PageResult(
            text=text,
            confidence=confidence,
            rung="local",
            ocr_source="local_text",
            status=STATUS_OK,
        )

    layer = PageResult(text=text or None, confidence=confidence, rung="local")
    if tesseract_version() is None:
        return replace(layer, status=STATUS_SKIPPED, note=NOTE_TESSERACT_MISSING)
    image_path = _render_page(page, tmp_dir)
    if image_path is None:
        return replace(layer, status=STATUS_SKIPPED, note="render_failed")

    ocr_text, ocr_confidence = runner(image_path)
    if ocr_confidence < confidence:  # keep whichever read was better
        return replace(layer, status=STATUS_SKIPPED, note="tesseract_below_text_layer")
    status = STATUS_OK if ocr_confidence >= min_confidence else STATUS_SKIPPED
    return PageResult(
        text=ocr_text or None,
        confidence=ocr_confidence,
        rung="local",
        ocr_source="local_tesseract" if ocr_text else None,
        status=status,
        note=None if ocr_text else "tesseract_empty",
    )


class _DrivePage:
    """One page's `drive` outcome, asked for at most once per run.

    ``fetch`` makes the call and ``source`` is the `ocr_source` of the text it returns.

    ``held`` answers `drive_not_found` without a call: the document's lookups are spent, or the
    next one is not due. ``answered`` is the final answer an earlier run recorded for the page; it
    is replayed without a call, a session or a count. ``lookup`` says what a real fetch means for
    that count: `"miss"`, `"answered"`, or None when Drive was not asked or could not answer.
    """

    def __init__(
        self,
        session: drive_mod.DriveSession | None,
        fetch: Callable[[], drive_mod.DriveText],
        *,
        source: str = "drive",
        held: bool = False,
        answered: str | None = None,
    ):
        self._session = session
        self._fetch_text = fetch
        self._source = source
        self._answered = answered
        self._held = held
        self.lookup: str | None = None
        self._outcome: PageResult | None = None

    def result(self) -> PageResult:
        if self._outcome is None:
            self._outcome = self._fetch()
        return self._outcome

    def _fetch(self) -> PageResult:
        if self._answered is not None:
            return PageResult(rung="drive", status=STATUS_SKIPPED, note=self._answered)
        if self._held:
            return PageResult(
                rung="drive", status=STATUS_SKIPPED, note=drive_mod.NOTE_NOT_FOUND
            )
        session = self._session
        if session is None or not session.available:
            return PageResult(
                rung="drive", status=STATUS_SKIPPED, note=f"{NOTE_RUNG_UNAVAILABLE}drive"
            )
        fetched = self._fetch_text()
        if fetched.note == drive_mod.NOTE_NOT_FOUND:
            self.lookup = "miss"
        elif _unavailable_rung(fetched.note) is None:
            self.lookup = "answered"
        if fetched.note or fetched.text is None:
            session.record("failed")
            return PageResult(
                rung="drive",
                status=STATUS_SKIPPED,
                note=fetched.note or drive_mod.NOTE_CONVERT_FAILED,
            )
        raw = fetched.text
        if len(raw) > MAX_SUBMIT_CHARS:  # cap the raw input, before any stripping
            session.record("failed")
            return PageResult(rung="drive", status=STATUS_SKIPPED, note=NOTE_DRIVE_TOO_LONG)
        cleaned = strip_drive_trailer(raw)
        if not cleaned.strip():
            session.record("empty")
            return PageResult(rung="drive", status=STATUS_SKIPPED, note=NOTE_DRIVE_EMPTY)
        session.record("fetched")
        return PageResult(
            text=cleaned,
            confidence=DRIVE_CONFIDENCE,
            rung="drive",
            ocr_source=self._source,
            status=STATUS_OK,
        )


def _rung_drive(page, *, drive_page: _DrivePage | None = None, **_kwargs) -> PageResult:
    """Drive's text for the page, via the page's memo."""
    if drive_page is None:
        return PageResult(
            rung="drive", status=STATUS_SKIPPED, note=f"{NOTE_RUNG_UNAVAILABLE}drive"
        )
    return drive_page.result()


def _rung_vision(page, **_kwargs) -> PageResult:
    """A marker, never work: vision needs an agent round trip (`ocr submit` commits it)."""
    return PageResult(rung="vision", status=STATUS_PENDING_VISION)


RUNGS: dict[str, Callable[..., PageResult]] = {
    "local": _rung_local,
    "drive": _rung_drive,
    "vision": _rung_vision,
}


def _row_note(row) -> str | None:
    """The row's note, tolerating a row selected without that column."""
    try:
        return row["note"]
    except (IndexError, KeyError, TypeError):
        return None


def _split_note(note: str | None) -> tuple[str | None, str | None, str | None]:
    """A stored note as (reason, local answer, Drive note).

    The Drive note is a Drive answer or `drive_not_found`; a Drive environment note is a reason.
    """
    parts = note.split(NOTE_SEPARATOR) if note else []
    drive_note = local_answer = None
    if parts and (parts[-1] in DRIVE_ANSWER_NOTES or parts[-1] == drive_mod.NOTE_NOT_FOUND):
        drive_note = parts.pop()
    if parts and parts[-1] in LOCAL_ANSWER_NOTES:
        local_answer = parts.pop()
    return NOTE_SEPARATOR.join(parts) or None, local_answer, drive_note


def _join_note(
    reason: str | None, local_answer: str | None, drive_note: str | None
) -> str | None:
    """The inverse of `_split_note`; `drive_not_found` is kept only when it is the whole note."""
    if drive_note == drive_mod.NOTE_NOT_FOUND and (reason or local_answer):
        drive_note = None
    return NOTE_SEPARATOR.join(filter(None, (reason, local_answer, drive_note))) or None


def note_without_drive_answer(note: str | None) -> str | None:
    """``note`` minus Drive's answer, for a page copied into a file Drive was never asked about."""
    reason, local_answer, drive_note = _split_note(note)
    if drive_note not in DRIVE_ANSWER_NOTES:
        return note
    return _join_note(reason, local_answer, None)


def _unavailable_rung(note: str | None) -> str | None:
    """The rung a note says could not run at all, or None for a quality reason.

    `tesseract_missing`, `rung_unavailable:<name>` and the Drive environment notes (offline,
    unauthenticated, quota) are properties of the environment, so the page is not finished with
    that rung - it never got a real answer from it. Only the note's reason part is judged.
    """
    note = _split_note(note)[0]
    if not note:
        return None
    if note == NOTE_TESSERACT_MISSING:
        return "local"
    if note in drive_mod.ENVIRONMENT_NOTES:
        return "drive"
    if note.startswith(NOTE_RUNG_UNAVAILABLE):
        return note[len(NOTE_RUNG_UNAVAILABLE) :] or None
    return None


def _is_drive_attempt(note: str | None) -> bool:
    """The note records an answer (or a failure) from the drive rung itself, alone or joined."""
    if not note:
        return False
    return note.startswith("drive_") or _split_note(note)[2] in DRIVE_ANSWER_NOTES


def _row_status(row) -> str | None:
    """The row's status, tolerating a row selected without that column."""
    try:
        return row["status"]
    except (IndexError, KeyError, TypeError):
        return None


def _resume_index(ladder: tuple[str, ...], row: sqlite3.Row | None) -> int:
    """The ladder index to resume at: the rung after the one recorded, or 0 for a new page.

    One exception to "strictly after": a page whose recorded note names a rung that was
    *unavailable* resumes **at** that rung, so a toolchain installed since the last run is
    actually used. The re-attempt is a cheap no-op while the rung stays unavailable, and the
    walk still advances past it, so nothing loops.

    Two more bring pages back to `drive` that never got an answer from it: a `pending_drive`
    row (parked for an agent by the older marker rung), and a `pending_vision` row recorded
    past `drive` with no drive attempt in its note (the pre-rung backlog). Once the rung has
    answered, the page's note carries the answer and it is not re-homed here; a page that walks
    through `drive` again for another rung's sake gets that answer replayed. The bounded retry of
    `drive_not_found` is separate (`_owed_drive_retry`).
    """
    if row is None or not row["rung"]:
        return 0
    note = _row_note(row)
    blocked = _unavailable_rung(note)
    if blocked is not None and blocked in ladder:
        return ladder.index(blocked)
    if "drive" in ladder:
        drive_at = ladder.index("drive")
        status = _row_status(row)
        if status == STATUS_PENDING_DRIVE:
            return drive_at
        if (
            status == STATUS_PENDING_VISION
            and not _is_drive_attempt(note)
            and row["rung"] in ladder
            and ladder.index(row["rung"]) > drive_at
        ):
            return drive_at
    try:
        return ladder.index(row["rung"]) + 1
    except ValueError:  # the ladder changed under us: start over rather than guess
        return 0


def _may_ask_drive(lookup: sqlite3.Row | None, now: str) -> bool:
    """Whether Drive may be asked about a document, given its `drive_lookup` row.

    A last-miss time that is unreadable, not comparable or in the future counts as long past:
    the number of misses still bounds the lookups.
    """
    if lookup is None:
        return True
    misses = lookup["misses"]
    if misses > len(DRIVE_RETRY_DELAYS):
        return False
    try:
        waited = datetime.fromisoformat(now) - datetime.fromisoformat(lookup["last_miss_at"])
    except (TypeError, ValueError):
        return True
    return waited < timedelta(0) or waited >= DRIVE_RETRY_DELAYS[misses - 1]


def _owed_drive_retry(
    ladder: tuple[str, ...], row: sqlite3.Row | None, start_index: int, *, missed: bool
) -> bool:
    """The page is past `drive`, and Drive's only answer for it was `drive_not_found`.

    ``missed`` says the document has a `drive_lookup` row. It covers the page whose note was
    replaced by a later rung's (`local` after `drive`); a page holding another `drive_*` note
    got a real answer and is never owed a retry.
    """
    if row is None or "drive" not in ladder or start_index <= ladder.index("drive"):
        return False
    note = _row_note(row)
    return note == drive_mod.NOTE_NOT_FOUND or (missed and not _is_drive_attempt(note))


def _record_drive_lookup(
    conn: sqlite3.Connection, document_id: int, lookup: str, now: str
) -> None:
    """Count a `"miss"`, or forget the document's misses once Drive `"answered"`."""
    if lookup == "miss":
        conn.execute(
            """
            INSERT INTO drive_lookup (document_id, misses, last_miss_at) VALUES (?, 1, ?)
            ON CONFLICT(document_id) DO UPDATE SET
              misses       = misses + 1,
              last_miss_at = excluded.last_miss_at
            """,
            (document_id, now),
        )
    else:
        conn.execute("DELETE FROM drive_lookup WHERE document_id = ?", (document_id,))


def _page_is_done(row: sqlite3.Row | None, min_confidence: float) -> bool:
    if row is None:
        return False
    return (row["confidence"] or 0.0) >= min_confidence


def walk_ladder(
    page,
    *,
    config: OcrConfig,
    start_index: int,
    tmp_dir: Path,
    extractor: Callable = extract_text_layer,
    runner: Callable[[Path], tuple[str, float]] = run_tesseract,
    drive_page: _DrivePage | None = None,
    seed_note: str | None = None,
    local_done: bool = False,
) -> PageResult:
    """Run the ladder from ``start_index`` until a rung clears the bar or the ladder is spent.

    Stops at the first rung whose confidence reaches `min_confidence` (`ok`) or that defers to
    an agent (`pending_vision`). An unimplemented rung name is recorded and stepped over. When
    no rung remains, the best result seen is recorded as `exhausted` - unless the last rung
    reported an environment reason (`skipped` + note), which is kept so an operator can see it.

    ``seed_note`` holds the answers the page already has: Drive's note, carried so a walk that
    starts past `drive` does not erase it (which would re-home the page to `drive` and re-fetch it
    on every run), and the local answer when ``local_done``. It never holds a reason: a stale one
    would outlive the outage it describes and send the page back to that rung on every run.

    ``local_done`` says the page was read while it waited for Drive. `local` is then stepped
    through without a read, so the page is still recorded as past it.

    With `drive` in the ladder the reason kept is the first in ladder order, so the page resumes at
    the earliest rung it is owed; an unimplemented rung's reason gives way to a later one. Without
    `drive` the last reason wins.
    """
    has_drive = "drive" in config.ladder
    _, local_answer, drive_note = _split_note(seed_note)
    reason: str | None = None

    def kept_note() -> str | None:
        if not has_drive:
            return reason or drive_note
        # A local answer only matters beside a reason that sends the page back through `local`.
        waits_for_drive = _unavailable_rung(reason) == "drive"
        again = waits_for_drive and "local" in config.ladder[config.ladder.index("drive") :]
        return _join_note(reason, local_answer if again else None, drive_note)

    best = PageResult()
    have_best = False
    last: PageResult | None = None
    for name in config.ladder[start_index:]:
        rung = RUNGS.get(name)
        if rung is None:
            last = PageResult(
                rung=name, status=STATUS_SKIPPED, note=f"{NOTE_RUNG_UNAVAILABLE}{name}"
            )
            if not has_drive or _unavailable_rung(reason) not in RUNGS:
                reason = last.note
            continue
        if name == "local" and local_done:
            result = PageResult(rung="local", status=STATUS_SKIPPED, note=local_answer)
        else:
            result = rung(
                page,
                tmp_dir=tmp_dir,
                min_confidence=config.min_confidence,
                extractor=extractor,
                runner=runner,
                drive_page=drive_page,
            )
        last = result
        if _unavailable_rung(result.note) is not None:
            if not has_drive or _unavailable_rung(reason) not in RUNGS:
                reason = result.note
        elif name == "drive":
            drive_note = result.note
        elif name == "local":
            local_answer = result.note
        if result.status in _AGENT_PENDING:
            # Carry the best read so far, so a partial local read is not lost while the page
            # waits for an agent - and carry the reason an earlier rung could not run, so a
            # missing toolchain stays visible (and retryable) on the deferred row instead of
            # being erased by the deferral.
            if have_best:
                return replace(
                    result,
                    text=best.text,
                    confidence=best.confidence,
                    ocr_source=best.ocr_source,
                    note=kept_note() or result.note,
                )
            return replace(result, note=kept_note() or result.note)
        if result.confidence >= config.min_confidence:
            return replace(result, status=STATUS_OK)
        if not have_best or result.confidence > best.confidence:
            best, have_best = result, True
    if last is not None and last.status == STATUS_SKIPPED and last.note:
        # An availability reason is more useful than a bare `exhausted`; a read an earlier rung
        # made is carried rather than dropped with it.
        if has_drive:
            last = replace(last, note=_skipped_note(last.note, reason, drive_note, kept_note()))
        if not _has_text(last) and have_best and _has_text(best):
            return replace(
                last, text=best.text, confidence=best.confidence, ocr_source=best.ocr_source
            )
        return last
    # Record the last rung attempted, so the next run resumes strictly after it.
    return replace(
        best,
        status=STATUS_EXHAUSTED,
        rung=last.rung if last is not None else best.rung,
        note=kept_note() or best.note,
    )


def _skipped_note(
    last_note: str, reason: str | None, drive_note: str | None, kept: str | None
) -> str | None:
    """The note of a page whose ladder, with `drive` in it, ended on a rung that was skipped."""
    if last_note == drive_mod.NOTE_NOT_FOUND:
        return last_note
    if last_note in DRIVE_ANSWER_NOTES:  # beside the only reason that still owes a local read
        return kept if reason == NOTE_TESSERACT_MISSING else last_note
    if last_note in LOCAL_ANSWER_NOTES and _unavailable_rung(reason) != "drive":
        return _join_note(None, last_note, drive_note)
    return kept


def _has_text(result: PageResult) -> bool:
    return bool(result.text and result.text.strip())


def _keep_earlier_read(
    conn: sqlite3.Connection, document_id: int, page_number: int, result: PageResult
) -> PageResult:
    """Never blank an indexed page: a deferral or a skip changes status, not content.

    A re-escalation - the operator raised `[ocr].min_confidence`, or the ladder grew a rung -
    resumes above the rung that did the reading, so its result carries no text of its own.
    Writing that over the stored read would drop the document out of the FTS index on a config
    change alone, so the earlier text, its confidence and its source are kept and only the ladder
    bookkeeping moves.
    """
    if result.text and result.text.strip():
        return result
    row = conn.execute(
        "SELECT text, confidence, ocr_source FROM page_ocr "
        "WHERE document_id = ? AND page_number = ?",
        (document_id, page_number),
    ).fetchone()
    if row is None or not row["text"] or not str(row["text"]).strip():
        return result
    return replace(
        result,
        text=row["text"],
        confidence=max(float(result.confidence), float(row["confidence"] or 0.0)),
        ocr_source=result.ocr_source or row["ocr_source"],
    )


def _page_unchanged(
    conn: sqlite3.Connection, document_id: int, page_number: int, seen: sqlite3.Row | None
) -> bool:
    """Whether the page's row is still ``seen`` (None: there was no row).

    Only meaningful inside `db.write_transaction`, which keeps the answer true until the write.
    """
    row = conn.execute(
        f"SELECT {_PAGE_COLUMNS} FROM page_ocr WHERE document_id = ? AND page_number = ?",
        (document_id, page_number),
    ).fetchone()
    return row == seen


def _upsert_page(
    conn: sqlite3.Connection, document_id: int, page_number: int, result: PageResult, now: str
) -> None:
    result = _keep_earlier_read(conn, document_id, page_number, result)
    conn.execute(
        """
        INSERT INTO page_ocr (document_id, page_number, text, confidence, rung, ocr_source,
                              status, note, updated_at)
        VALUES (:doc, :page, :text, :conf, :rung, :source, :status, :note, :now)
        ON CONFLICT(document_id, page_number) DO UPDATE SET
          text       = excluded.text,
          confidence = excluded.confidence,
          rung       = excluded.rung,
          ocr_source = excluded.ocr_source,
          status     = excluded.status,
          note       = excluded.note,
          updated_at = excluded.updated_at
        """,
        {
            "doc": document_id,
            "page": page_number,
            "text": result.text,
            "conf": float(result.confidence),
            "rung": result.rung,
            "source": result.ocr_source,
            "status": result.status,
            "note": result.note,
            "now": now,
        },
    )


def roll_up_document(conn: sqlite3.Connection, document_id: int, now: str | None = None) -> None:
    """Fold the document's page texts into document.ocr_text in one UPDATE.

    One update per document is what keeps the FTS triggers cheap: the index is rewritten
    once per OCR pass, not once per page.
    """
    rows = list(
        conn.execute(
            "SELECT text, ocr_source FROM page_ocr WHERE document_id = ? ORDER BY page_number",
            (document_id,),
        )
    )
    texts = [row["text"] for row in rows if row["text"] and row["text"].strip()]
    coarse = [
        _COARSE_SOURCE[row["ocr_source"]] for row in rows if row["ocr_source"] in _COARSE_SOURCE
    ]
    source = max(coarse, key=lambda name: _COARSE_RANK[name]) if coarse else None
    conn.execute(
        "UPDATE document SET ocr_text = ?, ocr_source = ?, updated_at = ? WHERE document_id = ?",
        ("\n\n".join(texts) if texts else None, source, now or _now(), document_id),
    )


def _open_document(path: Path):
    """Open ``path`` with PyMuPDF, raising `UnrenderableDocument` only when it cannot be parsed.

    PyMuPDF reports a locked or otherwise unreadable file with the same `FileDataError` as an
    unknown format, so after that failure the file is read through once: a read that fails
    surfaces as an OSError, and only a file that reads cleanly is reported as unrenderable.
    """
    try:
        return _fitz.open(path)
    except _fitz.FileDataError as exc:
        with open(path, "rb") as handle:
            while handle.read(1 << 20):
                pass
        raise UnrenderableDocument(str(exc)) from exc


def _page_pdf(document, index: int) -> bytes:
    """Page ``index`` (from 0) of an open document as a PDF of its own. Raises library types."""
    if not document.is_pdf:
        return document.convert_to_pdf(from_page=index, to_page=index)
    with _fitz.open() as single:
        single.insert_pdf(document, from_page=index, to_page=index)
        return single.tobytes()


def _fetch_page(
    session: drive_mod.DriveSession, document, index: int, tmp_dir: Path
) -> drive_mod.DriveText:
    """Drive's text for one page of a longer document, through a PDF file that is then removed.

    A page that cannot be cut out is an answer about that page. An `OSError` from writing the file
    is not, and propagates: the document counts as an error and the next run resumes it.
    """
    if session.tripped:  # no call will be made, so the page is not cut out either
        return drive_mod.DriveText(None, session.tripped)
    try:
        data = _page_pdf(document, index)
    except Exception:  # render stacks raise library-private types
        return drive_mod.DriveText(None, drive_mod.NOTE_CONVERT_FAILED)
    target = Path(tmp_dir) / f"page-{index + 1}.pdf"
    try:
        target.write_bytes(data)
        return session.fetch_page(target)
    finally:
        target.unlink(missing_ok=True)


def ocr_document(
    conn: sqlite3.Connection,
    document_id: int,
    path: Path,
    *,
    config: OcrConfig,
    now: str | None = None,
    extractor: Callable = extract_text_layer,
    runner: Callable[[Path], tuple[str, float]] = run_tesseract,
    drive: drive_mod.DriveSession | None = None,
    rel_prefix: str = "",
) -> OcrSummary:
    """Walk the ladder over every page of one document. Read-only on ``path``.

    ``rel_prefix`` limits the occurrences the `drive` rung may look up to those below that
    root-relative folder; the caller chooses ``path``.

    Raises `UnrenderableDocument` when the render stack cannot parse the file; any other failure
    propagates as raised.
    """
    if _fitz is None:  # pragma: no cover - depends on the local environment
        return OcrSummary(skipped=1)
    stamp = now or _now()
    existing = {
        row["page_number"]: row
        for row in conn.execute(
            f"SELECT {_PAGE_COLUMNS} FROM page_ocr WHERE document_id = ?", (document_id,)
        )
    }
    counts = {
        STATUS_OK: 0,
        STATUS_PENDING_VISION: 0,
        STATUS_PENDING_DRIVE: 0,
        STATUS_SKIPPED: 0,
        STATUS_EXHAUSTED: 0,
    }
    pages = 0
    degraded = 0
    has_table = missed = may_ask = False
    occurrences: list[tuple[str, int | None]] = []
    if "drive" in config.ladder:
        # Decided once per document: recording a miss changes the row, and re-reading it would
        # split one document's pages between two outcomes. Without migration 008 nothing is
        # retried, held back or recorded.
        has_table = db.has_drive_lookup(conn)
        lookup_row = None
        if has_table:
            lookup_row = conn.execute(
                "SELECT misses, last_miss_at FROM drive_lookup WHERE document_id = ?",
                (document_id,),
            ).fetchone()
        missed = lookup_row is not None
        may_ask = _may_ask_drive(lookup_row, stamp)
        clause, clause_params = rel_prefix_filter("rel_path", rel_prefix)
        occurrences = [
            (occurrence["rel_path"], occurrence["size_bytes"])
            for occurrence in conn.execute(
                "SELECT rel_path, size_bytes FROM occurrence "
                f"WHERE document_id = ? AND missing_since IS NULL{clause} ORDER BY rel_path",
                (document_id, *clause_params),
            )
        ]
    drive_usable = "drive" in config.ladder and drive is not None and drive.usable
    with tempfile.TemporaryDirectory(prefix="fc-ocr-") as tmp:
        tmp_dir = Path(tmp)  # never under [paths].root (docs/Architecture.md §6)
        with _open_document(path) as document:
            # One page: the file on Drive holds that page's text and nothing else, and looking it
            # up is bounded. Several: each page is uploaded, so nothing is looked up or held back.
            by_page = len(document) > 1
            retry = drive_usable and (by_page or (has_table and may_ask))
            for index, page in enumerate(document):
                page_number = index + 1
                row = existing.get(page_number)
                start_index = _resume_index(config.ladder, row)
                if _page_is_done(row, config.min_confidence):
                    continue
                note = _row_note(row) if row is not None else None
                reason, local_answer, drive_note = _split_note(note)
                answered = drive_note if drive_note in DRIVE_ANSWER_NOTES else None
                if by_page:
                    drive_page = _DrivePage(
                        drive,
                        partial(_fetch_page, drive, document, index, tmp_dir),
                        source="drive_page",
                        answered=answered,
                    )
                else:
                    drive_page = _DrivePage(
                        drive,
                        lambda: drive.fetch(occurrences),
                        held=has_table and not may_ask,
                        answered=answered,
                    )
                # Read already, and only waiting for Drive: `local` is not run again.
                local_done = _unavailable_rung(note) == "drive" and (
                    local_answer is not None or row["ocr_source"] == "local_tesseract"
                )
                result: PageResult | None = None
                new_note: str | None = None
                if retry and _owed_drive_retry(config.ladder, row, start_index, missed=missed):
                    answer = drive_page.result()
                    if answer.status == STATUS_OK:
                        result = answer
                    elif answer.note in DRIVE_ANSWER_NOTES:
                        # Seeds the walk below whatever the stored note was: the miss may be
                        # hidden behind `tesseract_missing`, and the answer must not be lost.
                        drive_note = answer.note
                        if note == drive_mod.NOTE_NOT_FOUND:
                            # Left as `drive_not_found`, the page would look like one from an older
                            # index, with no lookup on record, and be asked about for ever.
                            owes_local = (
                                "local" in config.ladder[: config.ladder.index("drive")]
                                and tesseract_version() is None
                            )
                            new_note = _join_note(
                                NOTE_TESSERACT_MISSING if owes_local else None, None, drive_note
                            )
                        elif by_page:
                            # The `drive_lookup` row outlives this run if an outage stops a later
                            # page, and would then have this one asked again.
                            new_note = _join_note(reason, local_answer, drive_note)
                if result is None and start_index < len(config.ladder):
                    result = walk_ladder(
                        page,
                        config=config,
                        start_index=start_index,
                        tmp_dir=tmp_dir,
                        extractor=extractor,
                        runner=runner,
                        drive_page=drive_page,
                        seed_note=_join_note(
                            None, local_answer if local_done else None, drive_note
                        ),
                        local_done=local_done,
                    )
                # Commit per page: an interrupted run resumes where it stopped.
                with db.write_transaction(conn):
                    unchanged = _page_unchanged(conn, document_id, page_number, row)
                    if not unchanged:
                        pass  # another command wrote the page meanwhile: its result stands
                    elif result is not None:
                        _upsert_page(conn, document_id, page_number, result, stamp)
                    elif new_note is not None:
                        conn.execute(
                            "UPDATE page_ocr SET note = ?, updated_at = ? "
                            "WHERE document_id = ? AND page_number = ?",
                            (new_note, stamp, document_id, page_number),
                        )
                    if has_table and not by_page and drive_page.lookup is not None:
                        _record_drive_lookup(conn, document_id, drive_page.lookup, stamp)
                if result is None or not unchanged:
                    continue  # discarded, or the ladder is spent (at most its note replaced)
                pages += 1
                counts[result.status] = counts.get(result.status, 0) + 1
                if _unavailable_rung(result.note) is not None:
                    degraded += 1
            if missed and by_page and drive_usable and drive.usable:
                # Every page that was owed an answer has one. Not after an outage: without the row
                # the pages it left unasked would no longer be known to be owed one.
                with db.write_transaction(conn):
                    _record_drive_lookup(conn, document_id, "answered", stamp)
    if pages:
        with db.write_transaction(conn):
            roll_up_document(conn, document_id, stamp)
    return OcrSummary(
        documents=1,
        pages=pages,
        ok=counts[STATUS_OK],
        pending_vision=counts[STATUS_PENDING_VISION],
        pending_drive=counts[STATUS_PENDING_DRIVE],
        skipped=counts[STATUS_SKIPPED],
        exhausted=counts[STATUS_EXHAUSTED],
        degraded=degraded,
    )


def count_mixed_drive_documents(conn: sqlite3.Connection) -> int | None:
    """Live documents where whole-document Drive text sits beside other pages' text.

    Before pages were converted one by one, `ocr run` stored such text, so parts of it repeat what
    the other pages hold. None when the index has no `page_ocr` table.
    """
    has_pages = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'page_ocr'"
    ).fetchone()
    if has_pages is None:
        return None
    return conn.execute(
        """
        SELECT COUNT(*) AS n FROM (
          SELECT p.document_id
          FROM page_ocr p
          WHERE TRIM(p.text, char(9, 10, 11, 12, 13, 32, 160)) <> ''
            AND EXISTS (SELECT 1 FROM occurrence o
                        WHERE o.document_id = p.document_id AND o.missing_since IS NULL)
          GROUP BY p.document_id
          HAVING COUNT(*) > 1 AND SUM(p.ocr_source = 'drive') > 0
        )
        """
    ).fetchone()["n"]


def pending_documents(
    conn: sqlite3.Connection,
    *,
    document_ids: Iterable[int] | None = None,
    limit: int | None = None,
    rel_prefix: str = "",
) -> list[sqlite3.Row]:
    """Documents with at least one live occurrence: (document_id, one rel_path).

    The path is a live occurrence with an `OCR_EXTENSIONS` suffix when the document has one,
    so identical bytes indexed under both a renderable and a hash-only name are opened by the
    name the render stack recognises; otherwise the first live occurrence.

    ``rel_prefix`` keeps only occurrences below that root-relative folder: the documents, the
    path chosen for each, and what ``limit`` counts all come from inside it.
    """
    # LIKE is ASCII case-insensitive in SQLite, matching ingest's lower-cased suffix test.
    renderable = " OR ".join("o.rel_path LIKE ?" for _ in OCR_EXTENSIONS)
    clause, clause_params = rel_prefix_filter("o.rel_path", rel_prefix)
    sql = f"""
        SELECT d.document_id AS document_id,
               COALESCE(MIN(CASE WHEN {renderable} THEN o.rel_path END), MIN(o.rel_path))
                 AS rel_path
        FROM document d
        JOIN occurrence o
          ON o.document_id = d.document_id AND o.missing_since IS NULL{clause}
    """
    # Bound by position: the extension patterns, then the prefix, then the document ids.
    params: list = [f"%{extension}" for extension in sorted(OCR_EXTENSIONS)]
    params.extend(clause_params)
    ids = list(document_ids) if document_ids is not None else None
    if ids is not None:
        if not ids:
            return []
        sql += f" WHERE d.document_id IN ({','.join('?' for _ in ids)})"
        params.extend(int(document_id) for document_id in ids)
    sql += " GROUP BY d.document_id ORDER BY d.document_id"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    return list(conn.execute(sql, params))


def run_ocr(
    conn: sqlite3.Connection,
    root: Path,
    *,
    config: OcrConfig | None = None,
    document_ids: Iterable[int] | None = None,
    limit: int | None = None,
    now: str | None = None,
    extractor: Callable = extract_text_layer,
    runner: Callable[[Path], tuple[str, float]] | None = None,
    drive: drive_mod.DriveSession | None = None,
    rel_prefix: str = "",
) -> OcrSummary:
    """Run the ladder over every live document under ``root``.

    Degrades rather than raises: without PyMuPDF every candidate is reported skipped, and a
    document that fails is counted in `errors` while the run carries on. The one exception is a
    readable file the render stack cannot parse whose type is outside `OCR_EXTENSIONS`, so was
    never expected to open (a hash-only `.qfx`): that is left without OCR text and counted
    nowhere. With a usable Drive session and `drive` in the ladder, stray temp copies an earlier
    crash left in Drive are swept once before any new work, if old enough that no other run can
    still be using them.

    ``rel_prefix`` limits the run to occurrences below that root-relative folder, on disk and on
    Drive: a copy of the same document elsewhere is never opened or looked up.
    """
    db.require_migrated(conn)
    config = config or OcrConfig()
    runner = runner or run_tesseract  # looked up now, so a replacement is honoured
    root = Path(root).resolve()
    candidates = pending_documents(
        conn, document_ids=document_ids, limit=limit, rel_prefix=rel_prefix
    )
    if _fitz is None:  # pragma: no cover - depends on the local environment
        return OcrSummary(skipped=len(candidates))

    if drive is not None and drive.available and "drive" in config.ladder:
        drive.sweep()
    summary = OcrSummary()
    for row in candidates:
        path = root / row["rel_path"]
        try:
            # Same guard as ingest.run_ingest: a rel_path was inside the root at scan time,
            # but a symlink planted since must never make us read outside it.
            path.resolve().relative_to(root)
        except (OSError, ValueError):
            summary = _merge(summary, OcrSummary(errors=1))
            continue
        try:
            summary = _merge(
                summary,
                ocr_document(
                    conn,
                    row["document_id"],
                    path,
                    config=config,
                    now=now,
                    extractor=extractor,
                    runner=runner,
                    drive=drive,
                    rel_prefix=rel_prefix,
                ),
            )
        except UnrenderableDocument:
            if path.suffix.lower() in OCR_EXTENSIONS:
                summary = _merge(summary, OcrSummary(errors=1))
        except (OSError, sqlite3.Error):
            summary = _merge(summary, OcrSummary(errors=1))
        except Exception:  # encrypted or damaged document: the render stack raises private types
            summary = _merge(summary, OcrSummary(errors=1))
    return summary


def submit_vision_text(
    conn: sqlite3.Connection,
    document_id: int,
    page_number: int,
    text: str,
    *,
    now: str | None = None,
) -> dict:
    """Commit agent-supplied text for one page as the terminal `vision` rung.

    The text is untrusted input: it is length-capped, bound as a SQL parameter, and never
    interpreted as a path or a shell argument. Raises ValueError on anything invalid.
    """
    db.require_migrated(conn)
    row = conn.execute(
        "SELECT page_count FROM document WHERE document_id = ?", (document_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"no document {document_id}")
    if not isinstance(page_number, int) or page_number < 1:
        raise ValueError("page must be a 1-based page number")
    page_count = row["page_count"]
    if page_count is not None and page_number > page_count:
        raise ValueError(f"page {page_number} is beyond the document's {page_count} page(s)")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("submitted text is empty")
    if len(text) > MAX_SUBMIT_CHARS:
        raise ValueError(f"submitted text exceeds {MAX_SUBMIT_CHARS} characters")

    stamp = now or _now()
    result = PageResult(
        text=text,
        confidence=1.0,
        rung="vision",
        ocr_source="vision",
        status=STATUS_OK,
    )
    with conn:
        _upsert_page(conn, document_id, page_number, result, stamp)
        roll_up_document(conn, document_id, stamp)
    return {
        "document_id": document_id,
        "page": page_number,
        "ocr_source": "vision",
        "chars": len(text),
    }


def strip_drive_trailer(text: str) -> str:
    """Drop Drive's trailing `Image labels: [...]` annotation from image-file text.

    Only a trailer is removed - an interior line that happens to mention `Image labels:` is
    part of the document and is kept. Trailing whitespace goes with it. Runs linear in the
    length of the input whether or not it matches (see `_DRIVE_TRAILER_RE`), because this is
    the first thing untrusted third-party text meets after the raw-length cap.
    """
    if not isinstance(text, str):
        raise ValueError("submitted text must be a string")
    return _DRIVE_TRAILER_RE.sub("", text).rstrip()


def _normalise_rel_path(rel_path: str) -> str:
    """occurrence.rel_path shape: forward slashes, no leading `./`."""
    cleaned = str(rel_path).replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _like_escaped(value: str) -> str:
    """Escape a LIKE pattern's wildcards; the caller pairs this with ``ESCAPE '\\'``."""
    for char in ("\\", "%", "_"):
        value = value.replace(char, "\\" + char)
    return value


def resolve_document(
    conn: sqlite3.Connection,
    *,
    document_id: int | None = None,
    sha256: str | None = None,
    rel_path: str | None = None,
) -> int:
    """The document one - and only one - of the three selectors names.

    Drive's own search is by title, and a title is ambiguous (the same name appears on several
    Drive copies and on sidecar JSONs), so a bare filename is refused outright: resolution keys
    on the content hash or on a path with a parent directory. Every miss and every ambiguity
    raises ValueError; this never returns a guess.
    """
    db.require_migrated(conn)
    selectors = [s for s in (document_id, sha256, rel_path) if s is not None]
    if len(selectors) != 1:
        raise ValueError("pass exactly one of --document, --sha256, --rel-path")

    if document_id is not None:
        row = conn.execute(
            "SELECT document_id FROM document WHERE document_id = ?", (int(document_id),)
        ).fetchone()
        if row is None:
            raise ValueError(f"no document {document_id}")
        return int(row["document_id"])

    if sha256 is not None:
        digest = str(sha256).strip().lower()
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise ValueError("sha256 must be 64 hexadecimal characters")
        row = conn.execute(
            "SELECT document_id FROM document WHERE sha256 = ?", (digest,)
        ).fetchone()
        if row is None:
            raise ValueError(f"no document with sha256 {digest}")
        return int(row["document_id"])

    wanted = _normalise_rel_path(rel_path)
    if not wanted:
        raise ValueError("rel-path is empty")
    row = conn.execute(
        "SELECT document_id FROM occurrence WHERE rel_path = ?", (wanted,)
    ).fetchone()
    if row is not None:
        return int(row["document_id"])
    if "/" not in wanted:
        raise ValueError(
            f"{wanted!r} is a bare filename, which is ambiguous across Drive copies - "
            "pass a path including its parent directory, or a sha256"
        )
    matches = [
        dict(candidate)
        for candidate in conn.execute(
            "SELECT document_id, rel_path FROM occurrence "
            "WHERE rel_path LIKE ? ESCAPE '\\' ORDER BY rel_path",
            ("%/" + _like_escaped(wanted),),
        )
    ]
    if not matches:
        raise ValueError(f"no occurrence at {wanted!r}")
    if len(matches) > 1:
        names = ", ".join(str(match["rel_path"]) for match in matches)
        raise ValueError(f"{wanted!r} matches {len(matches)} occurrences: {names}")
    return int(matches[0]["document_id"])


def _drive_target_pages(conn: sqlite3.Connection, document_id: int) -> list[int]:
    """Pages of this document still waiting on an agent, lowest page number first.

    `pending_vision` counts too: the rung exists to rescue pages the local rung already gave up
    on, and those are recorded as pending vision on every index that predates the drive rung.
    """
    return [
        int(row["page_number"])
        for row in conn.execute(
            "SELECT page_number FROM page_ocr WHERE document_id = ? AND status IN (?, ?) "
            "ORDER BY page_number",
            (document_id, STATUS_PENDING_DRIVE, STATUS_PENDING_VISION),
        )
    ]


def submit_drive_text(
    conn: sqlite3.Connection,
    document_id: int,
    text: str,
    *,
    now: str | None = None,
) -> dict:
    """Commit agent-supplied Drive text for a whole document at the `drive` rung.

    Unlike the `drive` rung of `ocr run`, which converts each page of a longer document on its own,
    this is document-level by necessity: the Drive connector returns one blob with no page
    boundaries and no confidence, so the blob lands on the lowest-numbered pending page and the
    document's other pending pages are marked resolved at `drive` with their own text preserved.
    The text is untrusted input: length-capped on the raw value, bound as a SQL parameter, never
    interpreted as a path or a shell argument. Raises ValueError on anything invalid.
    """
    db.require_migrated(conn)
    row = conn.execute(
        "SELECT document_id FROM document WHERE document_id = ?", (document_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"no document {document_id}")
    if not isinstance(text, str):
        raise ValueError("submitted text must be a string")
    if len(text) > MAX_SUBMIT_CHARS:  # cap the raw input, before any stripping
        raise ValueError(f"submitted text exceeds {MAX_SUBMIT_CHARS} characters")

    cleaned = strip_drive_trailer(text)
    empty = not cleaned.strip()
    stamp = now or _now()
    result: dict = {
        "document_id": document_id,
        "pages_marked": 0,
        "text_page": None,
        "ocr_source": "drive",
        "chars": len(cleaned),
        "empty": empty,
    }
    if empty:
        # A legitimate Drive answer - its OCR is opportunistic. `_keep_earlier_read` restores
        # whatever the local rung read, so low-confidence text stays as the fallback; the status
        # is not `pending_drive`, so the next run resumes strictly after `drive`.
        carried = PageResult(rung="drive", status=STATUS_SKIPPED, note=NOTE_DRIVE_EMPTY)
    else:
        carried = PageResult(
            text=cleaned,
            confidence=DRIVE_CONFIDENCE,
            rung="drive",
            ocr_source="drive",
            status=STATUS_OK,
        )
    # The pages are chosen under the write lock, so none can be submitted before it is written.
    with db.write_transaction(conn):
        targets = _drive_target_pages(conn, document_id)
        if not targets:  # nothing was waiting: a re-submit is a no-op, never an error
            return result
        for page_number in targets:
            page_result = carried if page_number == targets[0] else replace(carried, text=None)
            _upsert_page(conn, document_id, page_number, page_result, stamp)
        roll_up_document(conn, document_id, stamp)
    result["pages_marked"] = len(targets)
    if not empty:
        result["text_page"] = targets[0]
    return result
