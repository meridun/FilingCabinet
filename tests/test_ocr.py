import contextlib
import hashlib
import itertools
import random
import shutil
import sqlite3
import time
import types
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from filingcabinet import db, ocr, search

NOW = "2026-01-01T00:00:00.000000+00:00"

# 200+ characters of ordinary prose: dense and fully legible, so it clears the default
# confidence bar without any OCR pass.
CLEAN_TEXT = (
    "Invoice 2026-014 from Northwind Supplies, dated 3 February 2026, for office "
    "consumables delivered to the Camden depot. Payment is due within thirty days of "
    "the invoice date by bank transfer to the account named on this page."
)


@pytest.fixture()
def conn():
    c = db.connect(":memory:")
    db.migrate(c)
    yield c
    c.close()


def _add_document(conn, sha: str, *, page_count: int | None = None) -> int:
    cursor = conn.execute(
        "INSERT INTO document (sha256, size_bytes, page_count, first_seen_at, updated_at) "
        "VALUES (?, 1, ?, ?, ?)",
        (sha, page_count, NOW, NOW),
    )
    return int(cursor.lastrowid)


def _add_occurrence(conn, document_id: int, rel_path: str, *, missing: bool = False) -> None:
    conn.execute(
        "INSERT INTO occurrence (document_id, rel_path, mtime, size_bytes, seen_at, "
        "missing_since) VALUES (?, ?, 0.0, 1, ?, ?)",
        (document_id, rel_path, NOW, NOW if missing else None),
    )


def _pages(conn, document_id: int) -> list[dict]:
    return [
        dict(row)
        for row in conn.execute(
            "SELECT page_number, text, confidence, rung, ocr_source, status, note "
            "FROM page_ocr WHERE document_id = ? ORDER BY page_number",
            (document_id,),
        )
    ]


# The ladder walk itself needs a real page object only to hand to the rungs; PyMuPDF is the
# optional `ocr` extra, so every test that opens a document is skipped where it is absent.
requires_pymupdf = pytest.mark.skipif(
    ocr.pymupdf_version() is None, reason="optional `ocr` extra (PyMuPDF)"
)
requires_tesseract = pytest.mark.skipif(
    shutil.which("tesseract") is None, reason="tesseract is not installed on this host"
)


def _write_pdf(path: Path, pages: int = 1, lines: list[str] | None = None) -> None:
    import fitz

    doc = fitz.open()
    for index in range(pages):
        page = doc.new_page()
        if lines is not None and index < len(lines):
            page.insert_text((72, 100), lines[index])
    doc.save(path)
    doc.close()


@pytest.fixture()
def indexed(conn, tmp_path):
    """One indexed single-page document with a real (blank) PDF behind it."""
    root = tmp_path / "docs"
    root.mkdir()
    _write_pdf(root / "a.pdf")
    document_id = _add_document(conn, "sha-a", page_count=1)
    _add_occurrence(conn, document_id, "a.pdf")
    return root, document_id


def _never_called(*_args, **_kwargs):
    pytest.fail("the tesseract runner should not have been invoked")


def test_confidence_of_empty_and_clean_text():
    assert ocr.confidence_of("") == 0.0
    assert ocr.confidence_of("   \n\t ") == 0.0
    assert ocr.confidence_of(CLEAN_TEXT) >= 0.75
    assert ocr.confidence_of("Total") < 0.75  # a fragment is not a read page
    assert ocr.confidence_of("�" * 400) < 0.75  # mojibake is not a read page


def test_ocr_config_tolerates_a_malformed_table():
    assert ocr.OcrConfig.from_mapping(None) == ocr.OcrConfig()
    assert ocr.OcrConfig.from_mapping({}) == ocr.OcrConfig()
    assert ocr.OcrConfig.from_mapping({"ladder": "local"}).ladder == ocr.DEFAULT_LADDER
    assert ocr.OcrConfig.from_mapping({"min_confidence": "nope"}).min_confidence == 0.75
    assert ocr.OcrConfig.from_mapping({"min_confidence": 9}).min_confidence == 1.0
    assert ocr.OcrConfig.from_mapping({"min_confidence": -1}).min_confidence == 0.0
    assert ocr.OcrConfig.from_mapping({"ladder": ["Drive", " local "]}).ladder == (
        "drive",
        "local",
    )


def test_parse_tesseract_tsv_tolerates_malformed_rows():
    tsv = "\n".join(
        [
            "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight"
            "\tconf\ttext",
            "5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t95.5\tInvoice",
            "5\t1\t1\t1\t1\t2\t0\t0\t1\t1\t-1\t ",  # layout row: no word, no confidence
            "truncated",
            "5\t1\t1\t1\t1\t3\t0\t0\t1\t1\tnot-a-number\tskipped",
            "5\t1\t1\t1\t1\t4\t0\t0\t1\t1\t85.5\t2026",
        ]
    )
    text, confidence = ocr.parse_tesseract_tsv(tsv)
    assert text == "Invoice 2026"
    assert confidence == pytest.approx(0.905)
    assert ocr.parse_tesseract_tsv("") == ("", 0.0)


@requires_pymupdf
def test_ladder_stops_at_local_when_confident(conn, indexed):
    root, document_id = indexed
    summary = ocr.run_ocr(
        conn,
        root,
        config=ocr.OcrConfig(ladder=("local", "vision"), min_confidence=0.75),
        extractor=lambda page: CLEAN_TEXT,
        runner=_never_called,
        now=NOW,
    )
    assert (summary.documents, summary.pages, summary.ok) == (1, 1, 1)
    page = _pages(conn, document_id)[0]
    assert (page["status"], page["rung"], page["ocr_source"]) == ("ok", "local", "local_text")
    assert page["confidence"] >= 0.75
    stored = conn.execute(
        "SELECT ocr_text, ocr_source FROM document WHERE document_id = ?", (document_id,)
    ).fetchone()
    assert stored["ocr_text"] == CLEAN_TEXT and stored["ocr_source"] == "local"


@requires_pymupdf
def test_ladder_escalates_to_tesseract_then_pending_vision(conn, indexed, monkeypatch):
    root, document_id = indexed
    monkeypatch.setattr(ocr, "tesseract_version", lambda: "tesseract v5.4.0")
    monkeypatch.setattr(ocr, "_render_page", lambda page, tmp_dir: Path(tmp_dir) / "page-1.png")
    calls: list[Path] = []

    def runner(image_path):
        calls.append(image_path)
        return "sm dged tex", 0.3

    summary = ocr.run_ocr(
        conn,
        root,
        config=ocr.OcrConfig(ladder=("local", "vision"), min_confidence=0.75),
        extractor=lambda page: "",
        runner=runner,
        now=NOW,
    )
    assert (summary.pages, summary.pending_vision, summary.ok) == (1, 1, 0)
    assert len(calls) == 1  # the local rung really did try tesseract before deferring
    page = _pages(conn, document_id)[0]
    assert page["status"] == "pending_vision" and page["rung"] == "vision"
    assert page["text"] == "sm dged tex"  # the partial local read is carried, not lost


@requires_pymupdf
def test_rerun_skips_confident_pages(conn, tmp_path, monkeypatch):
    root = tmp_path / "docs"
    root.mkdir()
    _write_pdf(root / "two.pdf", pages=2)
    document_id = _add_document(conn, "sha-two", page_count=2)
    _add_occurrence(conn, document_id, "two.pdf")
    monkeypatch.setattr(ocr, "tesseract_version", lambda: None)
    config = ocr.OcrConfig(ladder=("local",), min_confidence=0.75)

    first = ocr.run_ocr(
        conn,
        root,
        config=config,
        extractor=lambda page: CLEAN_TEXT if page.number == 0 else "",
        runner=_never_called,
        now=NOW,
    )
    assert (first.pages, first.ok, first.skipped) == (2, 1, 1)

    def extractor(page):
        if page.number == 0:
            pytest.fail("a page at/above min_confidence was re-read")
        return ""

    # Page 1 is done and never re-read; page 2 was skipped because tesseract is absent, which
    # is an environment reason, so it stays retryable rather than being written off.
    second = ocr.run_ocr(conn, root, config=config, extractor=extractor, now=NOW)
    assert (second.pages, second.skipped, second.degraded) == (1, 1, 1)
    assert _pages(conn, document_id)[0]["status"] == "ok"


@requires_pymupdf
def test_sub_threshold_page_re_escalates_to_the_next_rung(conn, indexed, monkeypatch):
    """A rung that ran and read too little is finished with: the next pass resumes above it."""
    root, document_id = indexed
    monkeypatch.setattr(ocr, "tesseract_version", lambda: "tesseract v5.4.0")
    monkeypatch.setattr(ocr, "_render_page", lambda page, tmp_dir: Path(tmp_dir) / "page-1.png")
    ocr.run_ocr(
        conn,
        root,
        config=ocr.OcrConfig(ladder=("local",), min_confidence=0.75),
        extractor=lambda page: "",
        runner=lambda image_path: ("blurry", 0.2),
        now=NOW,
    )
    assert _pages(conn, document_id)[0]["rung"] == "local"

    # The operator adds the vision rung: the page resumes *after* local, never from the top.
    summary = ocr.run_ocr(
        conn,
        root,
        config=ocr.OcrConfig(ladder=("local", "vision"), min_confidence=0.75),
        extractor=_never_called,
        now=NOW,
    )
    assert (summary.pages, summary.pending_vision) == (1, 1)
    page = _pages(conn, document_id)[0]
    assert page["rung"] == "vision"
    assert page["text"] == "blurry"  # the read that got this far is kept, not blanked


@requires_pymupdf
def test_tesseract_absent_under_the_default_ladder_keeps_the_reason(conn, indexed, monkeypatch):
    """The deferral to vision must not erase why the local rung produced nothing.

    `[ocr].ladder` ships as ("local", "vision"), so this - not a single-rung ladder - is what an
    operator on a tesseract-less host actually runs.
    """
    root, document_id = indexed
    monkeypatch.setattr(ocr, "tesseract_version", lambda: None)
    summary = ocr.run_ocr(
        conn,
        root,
        config=ocr.OcrConfig(),  # the shipped default ladder
        extractor=lambda page: "",
        runner=_never_called,
        now=NOW,
    )
    assert (summary.pages, summary.pending_vision, summary.degraded) == (1, 1, 1)
    assert summary.errors == 0
    page = _pages(conn, document_id)[0]
    assert (page["status"], page["rung"], page["note"]) == (
        "pending_vision",
        "vision",
        "tesseract_missing",
    )


@requires_pymupdf
def test_page_skipped_for_a_missing_toolchain_recovers_when_it_appears(
    conn, indexed, monkeypatch
):
    """`doctor` tells the operator to install tesseract; the re-run after they do must read the
    page instead of reporting nothing to do."""
    root, document_id = indexed
    monkeypatch.setattr(ocr, "tesseract_version", lambda: None)
    ocr.run_ocr(conn, root, config=ocr.OcrConfig(), extractor=lambda page: "", now=NOW)
    assert _pages(conn, document_id)[0]["note"] == "tesseract_missing"

    monkeypatch.setattr(ocr, "tesseract_version", lambda: "tesseract v5.4.0")
    monkeypatch.setattr(ocr, "_render_page", lambda page, tmp_dir: Path(tmp_dir) / "page-1.png")
    summary = ocr.run_ocr(
        conn,
        root,
        config=ocr.OcrConfig(),
        extractor=lambda page: "",
        runner=lambda image_path: (CLEAN_TEXT, 0.92),
        now=NOW,
    )
    assert (summary.pages, summary.ok, summary.degraded) == (1, 1, 0)
    page = _pages(conn, document_id)[0]
    assert (page["status"], page["rung"], page["ocr_source"]) == (
        "ok",
        "local",
        "local_tesseract",
    )
    assert page["text"] == CLEAN_TEXT


@requires_pymupdf
def test_raising_min_confidence_keeps_the_indexed_text(conn, indexed, monkeypatch):
    """Re-escalation changes a page's status, never its content: a config change alone must not
    drop a document out of the search index."""
    root, document_id = indexed
    monkeypatch.setattr(ocr, "tesseract_version", lambda: None)
    text = CLEAN_TEXT[:150]  # dense enough to clear 0.5, not dense enough to clear 0.99
    ocr.run_ocr(
        conn,
        root,
        config=ocr.OcrConfig(ladder=("local", "vision"), min_confidence=0.5),
        extractor=lambda page: text,
        runner=_never_called,
        now=NOW,
    )
    assert _pages(conn, document_id)[0]["status"] == "ok"
    assert [hit.document_id for hit in search.find(conn, "northwind")] == [document_id]

    summary = ocr.run_ocr(
        conn,
        root,
        config=ocr.OcrConfig(ladder=("local", "vision"), min_confidence=0.99),
        extractor=_never_called,
        now=NOW,
    )
    assert (summary.pages, summary.pending_vision) == (1, 1)
    page = _pages(conn, document_id)[0]
    assert page["status"] == "pending_vision" and page["text"] == text
    stored = conn.execute(
        "SELECT ocr_text, ocr_source FROM document WHERE document_id = ?", (document_id,)
    ).fetchone()
    assert stored["ocr_text"] == text and stored["ocr_source"] == "local"
    assert [hit.document_id for hit in search.find(conn, "northwind")] == [document_id]


@requires_pymupdf
def test_exhausted_page_is_not_retried(conn, indexed, monkeypatch):
    root, document_id = indexed
    monkeypatch.setattr(ocr, "tesseract_version", lambda: "tesseract v5.4.0")
    monkeypatch.setattr(ocr, "_render_page", lambda page, tmp_dir: Path(tmp_dir) / "page-1.png")
    config = ocr.OcrConfig(ladder=("local",), min_confidence=0.75)

    first = ocr.run_ocr(
        conn,
        root,
        config=config,
        extractor=lambda page: "",
        runner=lambda image_path: ("blurry", 0.2),
        now=NOW,
    )
    assert (first.pages, first.exhausted) == (1, 1)
    assert _pages(conn, document_id)[0]["status"] == "exhausted"

    second = ocr.run_ocr(conn, root, config=config, extractor=_never_called, now=NOW)
    assert second.pages == 0
    assert _pages(conn, document_id)[0]["status"] == "exhausted"


@requires_pymupdf
def test_unknown_rung_is_skipped_not_fatal(conn, indexed, monkeypatch):
    root, document_id = indexed
    monkeypatch.setattr(ocr, "tesseract_version", lambda: None)
    summary = ocr.run_ocr(
        conn,
        root,
        config=ocr.OcrConfig(ladder=("cloud", "local"), min_confidence=0.75),
        extractor=lambda page: CLEAN_TEXT,
        runner=_never_called,
        now=NOW,
    )
    assert summary.ok == 1  # the unimplemented `cloud` rung was stepped over, local still ran
    assert _pages(conn, document_id)[0]["rung"] == "local"


@requires_pymupdf
def test_tesseract_absent_degrades(conn, indexed, monkeypatch):
    root, document_id = indexed
    monkeypatch.setattr(ocr, "tesseract_version", lambda: None)
    summary = ocr.run_ocr(
        conn,
        root,
        config=ocr.OcrConfig(ladder=("local",), min_confidence=0.75),
        extractor=lambda page: "",
        runner=_never_called,
        now=NOW,
    )
    assert (summary.skipped, summary.errors) == (1, 0)
    page = _pages(conn, document_id)[0]
    assert (page["status"], page["note"]) == ("skipped", "tesseract_missing")


@requires_pymupdf
def test_run_ocr_skips_a_path_outside_the_root(conn, tmp_path, monkeypatch):
    root = tmp_path / "docs"
    root.mkdir()
    document_id = _add_document(conn, "sha-out", page_count=1)
    _add_occurrence(conn, document_id, "../outside.pdf")
    monkeypatch.setattr(
        ocr, "ocr_document", lambda *a, **k: pytest.fail("read a file outside the root")
    )
    summary = ocr.run_ocr(conn, root, config=ocr.OcrConfig(), now=NOW)
    assert (summary.documents, summary.errors) == (0, 1)


@requires_pymupdf
def test_run_ocr_leaves_out_documents_the_render_stack_cannot_open(conn, indexed):
    """A hash-only `[ingest].extensions` type (`.qfx`) is not a candidate, so never an error."""
    root, document_id = indexed
    (root / "bank.QFX").write_text("OFXHEADER:100\nDATA:OFXSGML\n", encoding="utf-8")
    export_id = _add_document(conn, "sha-qfx")
    _add_occurrence(conn, export_id, "bank.QFX")

    config = ocr.OcrConfig(ladder=("local",), min_confidence=0.75)
    first = ocr.run_ocr(conn, root, config=config, extractor=lambda page: CLEAN_TEXT, now=NOW)
    assert (first.documents, first.ok, first.errors) == (1, 1, 0)
    second = ocr.run_ocr(conn, root, config=config, extractor=lambda page: CLEAN_TEXT, now=NOW)
    assert (second.documents, second.pages, second.errors) == (1, 0, 0)  # not retried either
    assert _pages(conn, export_id) == []
    assert _pages(conn, document_id)[0]["status"] == "ok"


@requires_pymupdf
def test_run_ocr_reads_a_renderable_type_outside_the_ingest_defaults(conn, tmp_path):
    """`.txt` is not an ingest default, but an instance may index it and MuPDF opens it."""
    from filingcabinet import ingest

    assert ".txt" not in ingest.DEFAULT_EXTENSIONS
    root = tmp_path / "docs"
    root.mkdir()
    (root / "note.TXT").write_text(CLEAN_TEXT, encoding="utf-8")
    document_id = _add_document(conn, "sha-txt")
    _add_occurrence(conn, document_id, "note.TXT")

    summary = ocr.run_ocr(conn, root, config=ocr.OcrConfig(ladder=("local",)), now=NOW)
    assert (summary.documents, summary.ok, summary.errors) == (1, 1, 0)
    assert "Northwind" in _pages(conn, document_id)[0]["text"]


@requires_pymupdf
def test_run_ocr_opens_the_renderable_occurrence_of_a_mixed_document(conn, tmp_path):
    """Same bytes under a hash-only name and a renderable one: the renderable name is opened."""
    root = tmp_path / "docs"
    root.mkdir()
    _write_pdf(root / "z-statement.pdf")
    shutil.copyfile(root / "z-statement.pdf", root / "a-statement.qfx")
    document_id = _add_document(conn, "sha-mixed", page_count=1)
    _add_occurrence(conn, document_id, "a-statement.qfx")  # sorts first, must not be chosen
    _add_occurrence(conn, document_id, "z-statement.pdf")

    assert [row["rel_path"] for row in ocr.pending_documents(conn)] == ["z-statement.pdf"]
    opened = []
    real_open = ocr._fitz.open
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ocr._fitz, "open", lambda path: opened.append(path.name) or real_open(path))
        summary = ocr.run_ocr(
            conn,
            root,
            config=ocr.OcrConfig(ladder=("local",)),
            extractor=lambda page: CLEAN_TEXT,
            now=NOW,
        )
    assert opened == ["z-statement.pdf"]
    assert (summary.documents, summary.ok, summary.errors) == (1, 1, 0)


@requires_pymupdf
def test_run_ocr_with_only_a_hash_only_occurrence_left_is_not_an_error(conn, tmp_path):
    """The renderable occurrence went missing; the surviving `.qfx` name is not a failure."""
    root = tmp_path / "docs"
    root.mkdir()
    (root / "bank.qfx").write_text("OFXHEADER:100\nDATA:OFXSGML\n", encoding="utf-8")
    document_id = _add_document(conn, "sha-gone", page_count=1)
    _add_occurrence(conn, document_id, "bank.pdf", missing=True)
    _add_occurrence(conn, document_id, "bank.qfx")

    assert [row["rel_path"] for row in ocr.pending_documents(conn)] == ["bank.qfx"]
    summary = ocr.run_ocr(conn, root, config=ocr.OcrConfig(ladder=("local",)), now=NOW)
    assert (summary.documents, summary.errors) == (0, 0)
    assert _pages(conn, document_id) == []


@requires_pymupdf
@pytest.mark.parametrize("name", ["scan.webp", "photo.HEIC"])
def test_run_ocr_does_not_count_an_undecodable_image_type_as_an_error(conn, tmp_path, name):
    """Ingest defaults MuPDF has no decoder for: no OCR text, but not a per-run error."""
    root = tmp_path / "docs"
    root.mkdir()
    (root / name).write_bytes(b"RIFF\x00\x00\x00\x00WEBPVP8 ")
    document_id = _add_document(conn, "sha-img")
    _add_occurrence(conn, document_id, name)

    summary = ocr.run_ocr(conn, root, config=ocr.OcrConfig(ladder=("local",)), now=NOW)
    assert (summary.documents, summary.errors) == (0, 0)
    assert _pages(conn, document_id) == []


@requires_pymupdf
def test_run_ocr_still_counts_a_corrupt_pdf_as_an_error(conn, indexed):
    root, _document_id = indexed
    (root / "broken.pdf").write_bytes(b"this is not a pdf")
    broken_id = _add_document(conn, "sha-broken", page_count=1)
    _add_occurrence(conn, broken_id, "broken.pdf")

    summary = ocr.run_ocr(
        conn,
        root,
        config=ocr.OcrConfig(ladder=("local",), min_confidence=0.75),
        extractor=lambda page: CLEAN_TEXT,
        now=NOW,
    )
    assert (summary.documents, summary.ok, summary.errors) == (1, 1, 1)
    assert _pages(conn, broken_id) == []


@requires_pymupdf
@pytest.mark.parametrize("name", ["gone.qfx", "gone.HEIC", "gone"])
def test_run_ocr_counts_a_missing_file_of_any_type_as_an_error(conn, tmp_path, name):
    """Still live in the index but deleted from disk since: a failure, not a hash-only type."""
    root = tmp_path / "docs"
    root.mkdir()
    (root / name).write_text("OFXHEADER:100\n", encoding="utf-8")
    document_id = _add_document(conn, "sha-deleted")
    _add_occurrence(conn, document_id, name)
    (root / name).unlink()

    summary = ocr.run_ocr(conn, root, config=ocr.OcrConfig(ladder=("local",)), now=NOW)
    assert (summary.documents, summary.errors) == (0, 1)


@requires_pymupdf
@pytest.mark.parametrize("offset", [0, 40_000])  # the second is past any first read buffer
def test_run_ocr_counts_a_locked_file_of_any_type_as_an_error(conn, tmp_path, offset):
    msvcrt = pytest.importorskip("msvcrt", reason="mandatory file locks are Windows-only")
    root = tmp_path / "docs"
    root.mkdir()
    path = root / "bank.qfx"
    path.write_text("OFXHEADER:100\n" * 4096, encoding="utf-8")
    document_id = _add_document(conn, "sha-locked")
    _add_occurrence(conn, document_id, "bank.qfx")

    with open(path, "r+b") as holder:
        holder.seek(offset)
        msvcrt.locking(holder.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            summary = ocr.run_ocr(conn, root, config=ocr.OcrConfig(ladder=("local",)), now=NOW)
        finally:
            holder.seek(offset)
            msvcrt.locking(holder.fileno(), msvcrt.LK_UNLCK, 1)
    assert (summary.documents, summary.errors) == (0, 1)


@requires_pymupdf
def test_run_ocr_counts_an_encrypted_pdf_of_any_name_as_an_error(conn, tmp_path):
    import fitz

    root = tmp_path / "docs"
    root.mkdir()
    doc = fitz.open()
    doc.new_page()
    doc.save(
        root / "enc.bak", encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="owner", user_pw="user"
    )
    doc.close()
    document_id = _add_document(conn, "sha-enc", page_count=1)
    _add_occurrence(conn, document_id, "enc.bak")

    summary = ocr.run_ocr(conn, root, config=ocr.OcrConfig(ladder=("local",)), now=NOW)
    assert (summary.documents, summary.errors) == (0, 1)
    assert _pages(conn, document_id) == []


@requires_pymupdf
@pytest.mark.parametrize("read_pages", [0, 1])
def test_run_ocr_counts_a_failure_after_the_open_as_an_error(
    conn, tmp_path, monkeypatch, read_pages
):
    """The runner raises on the page after `read_pages` good ones, in a PDF named `.bak`."""
    root = tmp_path / "docs"
    root.mkdir()
    _write_pdf(root / "scan.bak", pages=read_pages + 1)
    document_id = _add_document(conn, "sha-mid", page_count=read_pages + 1)
    _add_occurrence(conn, document_id, "scan.bak")
    monkeypatch.setattr(ocr, "tesseract_version", lambda: "tesseract v5.4.0")
    monkeypatch.setattr(ocr, "_render_page", lambda page, tmp_dir: Path(tmp_dir) / "page.png")
    calls: list[Path] = []

    def runner(image_path):
        calls.append(image_path)
        raise RuntimeError("ocr engine failed")

    summary = ocr.run_ocr(
        conn,
        root,
        config=ocr.OcrConfig(ladder=("local",)),
        extractor=lambda page: CLEAN_TEXT if page.number < read_pages else "",
        runner=runner,
        now=NOW,
    )
    assert len(calls) == 1  # the document opened and the walk reached the runner
    assert (summary.documents, summary.errors) == (0, 1)
    assert len(_pages(conn, document_id)) == read_pages  # pages read before it stay committed


@requires_pymupdf
@pytest.mark.parametrize("name", ["scan.jfif", "scan.jpe"])
def test_run_ocr_opens_the_less_common_expected_types(conn, tmp_path, name):
    import fitz

    root = tmp_path / "docs"
    root.mkdir()
    pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 20, 20))
    pixmap.clear_with(255)
    (root / name).write_bytes(pixmap.tobytes("jpeg"))
    document_id = _add_document(conn, "sha-type")
    _add_occurrence(conn, document_id, name)

    assert Path(name).suffix in ocr.OCR_EXTENSIONS
    summary = ocr.run_ocr(
        conn,
        root,
        config=ocr.OcrConfig(ladder=("local",)),
        extractor=lambda page: CLEAN_TEXT,
        now=NOW,
    )
    assert (summary.documents, summary.ok, summary.errors) == (1, 1, 0)


def test_submit_vision_commits_and_rolls_up(conn):
    document_id = _add_document(conn, "sha-v", page_count=2)
    result = ocr.submit_vision_text(conn, document_id, 1, "handwritten note", now=NOW)
    assert result == {
        "document_id": document_id,
        "page": 1,
        "ocr_source": "vision",
        "chars": len("handwritten note"),
    }
    row = conn.execute(
        "SELECT ocr_text, ocr_source FROM document WHERE document_id = ?", (document_id,)
    ).fetchone()
    assert row["ocr_text"] == "handwritten note" and row["ocr_source"] == "vision"
    page = _pages(conn, document_id)[0]
    assert (page["status"], page["confidence"], page["rung"]) == ("ok", 1.0, "vision")


def test_submit_vision_rejects_bad_input(conn):
    document_id = _add_document(conn, "sha-bad", page_count=2)
    with pytest.raises(ValueError):
        ocr.submit_vision_text(conn, document_id, 1, "   ", now=NOW)
    with pytest.raises(ValueError):
        ocr.submit_vision_text(conn, document_id, 1, "x" * (ocr.MAX_SUBMIT_CHARS + 1), now=NOW)
    with pytest.raises(ValueError):
        ocr.submit_vision_text(conn, document_id, 0, "text", now=NOW)
    with pytest.raises(ValueError):
        ocr.submit_vision_text(conn, document_id, 3, "text", now=NOW)  # beyond page_count
    with pytest.raises(ValueError):
        ocr.submit_vision_text(conn, document_id + 999, 1, "text", now=NOW)
    assert _pages(conn, document_id) == []


def test_submit_vision_text_is_never_interpreted_as_sql(conn):
    document_id = _add_document(conn, "sha-inj", page_count=1)
    payload = "'); DROP TABLE document; --"
    ocr.submit_vision_text(conn, document_id, 1, payload, now=NOW)
    assert _pages(conn, document_id)[0]["text"] == payload
    assert conn.execute("SELECT COUNT(*) AS n FROM document").fetchone()["n"] == 1


def _tree_fingerprint(root: Path) -> dict:
    return {
        p.relative_to(root).as_posix(): (
            p.stat().st_size,
            hashlib.sha256(p.read_bytes()).hexdigest(),
        )
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


@requires_pymupdf
def test_ocr_leaves_document_tree_untouched(conn, tmp_path):
    """docs/Architecture.md §6: OCR reads documents and writes only the index."""
    root = tmp_path / "docs"
    root.mkdir()
    _write_pdf(root / "letter.pdf", pages=1, lines=[CLEAN_TEXT])
    document_id = _add_document(conn, "sha-letter", page_count=1)
    _add_occurrence(conn, document_id, "letter.pdf")

    before = _tree_fingerprint(root)
    summary = ocr.run_ocr(conn, root, config=ocr.OcrConfig(), now=NOW)
    assert summary.documents == 1
    assert _tree_fingerprint(root) == before  # nothing rendered, moved, or written under root


@requires_pymupdf
@requires_tesseract
def test_local_rung_reads_a_rasterized_page_with_real_tesseract(conn, tmp_path):
    """Opt-in end-to-end of the real toolchain: no text layer, so tesseract must do the work."""
    import fitz

    root = tmp_path / "docs"
    root.mkdir()
    source = fitz.open()
    page = source.new_page()
    page.insert_text((72, 100), "INVOICE 2026", fontsize=48)
    pixmap = page.get_pixmap(matrix=fitz.Matrix(3, 3))
    rasterized = fitz.open()
    image_page = rasterized.new_page(width=page.rect.width, height=page.rect.height)
    image_page.insert_image(image_page.rect, pixmap=pixmap)
    rasterized.save(root / "scan.pdf")
    rasterized.close()
    source.close()

    document_id = _add_document(conn, "sha-scan", page_count=1)
    _add_occurrence(conn, document_id, "scan.pdf")
    ocr.run_ocr(conn, root, config=ocr.OcrConfig(ladder=("local",)), now=NOW)
    stored = conn.execute(
        "SELECT ocr_text FROM document WHERE document_id = ?", (document_id,)
    ).fetchone()["ocr_text"]
    assert stored and "INVOICE" in stored.upper()


# --- drive rung (agent-driven, document-level) --------------------------------------------

DRIVE_TEXT = (
    "Statement of account for February 2026, Northwind Supplies, reference NW-2026-014."
)


def _add_page(
    conn,
    document_id: int,
    page_number: int,
    *,
    status: str,
    text: str | None = None,
    confidence: float = 0.0,
    rung: str | None = None,
    ocr_source: str | None = None,
    note: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO page_ocr (document_id, page_number, text, confidence, rung, ocr_source, "
        "status, note, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (document_id, page_number, text, confidence, rung, ocr_source, status, note, NOW),
    )


def test_strip_drive_trailer_only_strips_a_trailer():
    assert ocr.strip_drive_trailer("body\n\nImage labels: [receipt, paper]\n") == "body"
    assert ocr.strip_drive_trailer("Image labels: [receipt]") == ""
    # An interior mention is document content, not Drive's annotation.
    interior = "Image labels: [a]\nthe real last line"
    assert ocr.strip_drive_trailer(interior) == interior
    assert ocr.strip_drive_trailer("body") == "body"


def test_strip_drive_trailer_runs_linearly():
    """Drive text is untrusted, so the trailer scan must not backtrack.

    A long whitespace run before a non-matching tail is the pathological shape: with greedy
    quantifiers the engine retries every split of the run and the cost is quadratic (about 3.5 s
    at 32k spaces, an hour at the MAX_SUBMIT_CHARS cap). The bound below is deliberately loose -
    it is a regression trip-wire on the shape of the pattern, not a benchmark.
    """
    run = " " * 200_000
    pathological = "Image labels: x" + run + "\ny"

    started = time.perf_counter()
    assert ocr.strip_drive_trailer(pathological) == pathological
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0, f"strip_drive_trailer backtracked: {elapsed:.1f}s on 200k spaces"

    # The same run in a position that *does* match is stripped, and just as promptly.
    started = time.perf_counter()
    assert ocr.strip_drive_trailer("body\nImage labels: [a]" + run) == "body"
    assert time.perf_counter() - started < 2.0


def test_submit_drive_marks_every_pending_page(conn):
    document_id = _add_document(conn, "sha-drive-3", page_count=3)
    _add_page(conn, document_id, 1, status="pending_vision", rung="vision")
    _add_page(
        conn,
        document_id,
        2,
        status="ok",
        text="page two local text",
        confidence=0.9,
        rung="local",
        ocr_source="local_text",
    )
    _add_page(
        conn,
        document_id,
        3,
        status="pending_vision",
        text="page three scraps",
        confidence=0.3,
        rung="vision",
        ocr_source="local_tesseract",
    )

    result = ocr.submit_drive_text(conn, document_id, DRIVE_TEXT, now=NOW)
    assert result == {
        "document_id": document_id,
        "pages_marked": 2,
        "text_page": 1,
        "ocr_source": "drive",
        "chars": len(DRIVE_TEXT),
        "empty": False,
    }

    pages = {page["page_number"]: page for page in _pages(conn, document_id)}
    assert pages[1]["text"] == DRIVE_TEXT  # the blob lands on the lowest-numbered pending page
    assert (pages[1]["status"], pages[1]["rung"], pages[1]["ocr_source"]) == (
        "ok",
        "drive",
        "drive",
    )
    assert pages[2] == {  # a page already done is never a target
        "page_number": 2,
        "text": "page two local text",
        "confidence": 0.9,
        "rung": "local",
        "ocr_source": "local_text",
        "status": "ok",
        "note": None,
    }
    # The carrier page moves to the drive rung but keeps the text it already had.
    assert pages[3]["text"] == "page three scraps"
    assert (pages[3]["status"], pages[3]["rung"], pages[3]["ocr_source"]) == (
        "ok",
        "drive",
        "drive",
    )
    stored = conn.execute(
        "SELECT ocr_text, ocr_source FROM document WHERE document_id = ?", (document_id,)
    ).fetchone()
    assert stored["ocr_source"] == "drive" and DRIVE_TEXT in stored["ocr_text"]


def test_submit_drive_rescues_pending_vision_pages(conn):
    """The live corpus's stuck pages predate the rung: they are recorded `pending_vision`."""
    document_id = _add_document(conn, "sha-drive-rescue", page_count=1)
    _add_page(conn, document_id, 1, status="pending_vision", rung="vision")
    result = ocr.submit_drive_text(conn, document_id, DRIVE_TEXT, now=NOW)
    assert (result["pages_marked"], result["text_page"]) == (1, 1)
    assert _pages(conn, document_id)[0]["ocr_source"] == "drive"


def test_submit_drive_strips_image_labels_trailer(conn):
    document_id = _add_document(conn, "sha-drive-trailer", page_count=1)
    _add_page(conn, document_id, 1, status="pending_drive", rung="drive")
    ocr.submit_drive_text(
        conn, document_id, f"{DRIVE_TEXT}\n\nImage labels: [document, paper, text]\n", now=NOW
    )
    assert _pages(conn, document_id)[0]["text"] == DRIVE_TEXT


@pytest.mark.parametrize("payload", ["", "   \n\t ", "\nImage labels: [receipt, paper]\n"])
def test_submit_drive_empty_keeps_local_text(conn, payload):
    """Drive OCR is opportunistic: an empty answer must not blank a low-confidence local read."""
    document_id = _add_document(conn, f"sha-drive-empty-{len(payload)}", page_count=1)
    _add_page(
        conn,
        document_id,
        1,
        status="pending_drive",
        text="weak local read",
        confidence=0.535,
        rung="drive",
        ocr_source="local_tesseract",
    )
    result = ocr.submit_drive_text(conn, document_id, payload, now=NOW)
    assert result["empty"] is True and result["pages_marked"] == 1
    page = _pages(conn, document_id)[0]
    assert (page["text"], page["confidence"], page["ocr_source"]) == (
        "weak local read",
        0.535,
        "local_tesseract",
    )
    assert (page["status"], page["rung"], page["note"]) == ("skipped", "drive", "drive_empty")


def test_submit_drive_is_idempotent(conn):
    document_id = _add_document(conn, "sha-drive-idem", page_count=1)
    _add_page(conn, document_id, 1, status="pending_drive", rung="drive")
    ocr.submit_drive_text(conn, document_id, DRIVE_TEXT, now=NOW)
    before = _pages(conn, document_id)
    result = ocr.submit_drive_text(conn, document_id, DRIVE_TEXT, now=NOW)
    assert (result["pages_marked"], result["text_page"]) == (0, None)
    assert _pages(conn, document_id) == before


def test_submit_drive_rejects_bad_input(conn):
    document_id = _add_document(conn, "sha-drive-bad", page_count=1)
    _add_page(conn, document_id, 1, status="pending_drive", rung="drive")
    with pytest.raises(ValueError):
        ocr.submit_drive_text(conn, document_id + 999, "text", now=NOW)
    with pytest.raises(ValueError):
        ocr.submit_drive_text(conn, document_id, "x" * (ocr.MAX_SUBMIT_CHARS + 1), now=NOW)
    with pytest.raises(ValueError):
        ocr.submit_drive_text(conn, document_id, None, now=NOW)
    assert _pages(conn, document_id)[0]["status"] == "pending_drive"


def test_submit_drive_text_is_never_interpreted_as_sql(conn):
    document_id = _add_document(conn, "sha-drive-inj", page_count=1)
    _add_page(conn, document_id, 1, status="pending_drive", rung="drive")
    payload = "'); DROP TABLE document; --"
    ocr.submit_drive_text(conn, document_id, payload, now=NOW)
    assert _pages(conn, document_id)[0]["text"] == payload
    assert conn.execute("SELECT COUNT(*) AS n FROM document").fetchone()["n"] == 1


def test_submit_drive_writes_nothing_under_root(conn, tmp_path):
    """docs/Architecture.md sections 6/9: the drive path persists to SQLite only."""
    root = tmp_path / "docs"
    (root / "scans").mkdir(parents=True)
    (root / "scans" / "bill.pdf").write_bytes(b"not really a pdf")
    document_id = _add_document(conn, "sha-drive-root", page_count=1)
    _add_occurrence(conn, document_id, "scans/bill.pdf")
    _add_page(conn, document_id, 1, status="pending_drive", rung="drive")

    before = _tree_fingerprint(root)
    ocr.submit_drive_text(conn, document_id, DRIVE_TEXT, now=NOW)
    assert _tree_fingerprint(root) == before


def test_resolve_document_by_sha256_and_rel_path(conn):
    digest = "ab" * 32
    document_id = _add_document(conn, digest, page_count=1)
    _add_occurrence(conn, document_id, "invoices/2026/bill.pdf")

    assert ocr.resolve_document(conn, document_id=document_id) == document_id
    assert ocr.resolve_document(conn, sha256=digest.upper()) == document_id
    assert ocr.resolve_document(conn, rel_path="invoices/2026/bill.pdf") == document_id
    assert ocr.resolve_document(conn, rel_path=r".\invoices\2026\bill.pdf") == document_id
    assert ocr.resolve_document(conn, rel_path="2026/bill.pdf") == document_id  # path suffix

    for kwargs in (
        {},
        {"document_id": document_id, "sha256": digest},
        {"sha256": "not-hex"},
        {"sha256": "cd" * 32},
        {"document_id": document_id + 999},
        {"rel_path": "elsewhere/bill.pdf"},
        {"rel_path": ""},
    ):
        with pytest.raises(ValueError):
            ocr.resolve_document(conn, **kwargs)


def test_resolve_document_rejects_bare_filename_and_ambiguous_suffix(conn):
    first = _add_document(conn, "sha-amb-1", page_count=1)
    second = _add_document(conn, "sha-amb-2", page_count=1)
    third = _add_document(conn, "sha-amb-3", page_count=1)
    _add_occurrence(conn, first, "one/sub/bill.pdf")
    _add_occurrence(conn, second, "two/sub/bill.pdf")
    _add_occurrence(conn, third, "three/only/other.pdf")

    with pytest.raises(ValueError, match="bare filename"):
        ocr.resolve_document(conn, rel_path="bill.pdf")
    with pytest.raises(ValueError, match="matches 2 occurrences"):
        ocr.resolve_document(conn, rel_path="sub/bill.pdf")
    assert ocr.resolve_document(conn, rel_path="only/other.pdf") == third


def test_resolve_document_suffix_wildcards_are_literal(conn):
    """`_` and `%` are LIKE wildcards; an unescaped one would match the wrong document."""
    literal = _add_document(conn, "sha-like-1", page_count=1)
    other = _add_document(conn, "sha-like-2", page_count=1)
    _add_occurrence(conn, literal, "deep/scans/a_b.pdf")
    _add_occurrence(conn, other, "deep/scans/axb.pdf")
    assert ocr.resolve_document(conn, rel_path="scans/a_b.pdf") == literal


@requires_pymupdf
def test_ladder_walks_drive_before_vision_without_a_session(conn, tmp_path, monkeypatch):
    """No usable Drive session: the rung is unavailable, never a parking spot for an agent."""
    root = tmp_path / "docs"
    root.mkdir()
    _write_pdf(root / "one.pdf")
    _write_pdf(root / "two.pdf")
    first = _add_document(conn, "sha-drive-ladder-1", page_count=1)
    _add_occurrence(conn, first, "one.pdf")
    second = _add_document(conn, "sha-drive-ladder-2", page_count=1)
    _add_occurrence(conn, second, "two.pdf")
    monkeypatch.setattr(ocr, "tesseract_version", lambda: "tesseract v5.4.0")
    monkeypatch.setattr(ocr, "_render_page", lambda page, tmp_dir: Path(tmp_dir) / "page-1.png")

    summary = ocr.run_ocr(
        conn,
        root,
        config=ocr.OcrConfig(ladder=("local", "drive", "vision"), min_confidence=0.75),
        document_ids=[first],
        extractor=lambda page: "",
        runner=lambda image_path: ("weak", 0.2),
        now=NOW,
    )
    assert (summary.pending_drive, summary.pending_vision, summary.degraded) == (0, 1, 1)
    page = _pages(conn, first)[0]
    assert (page["status"], page["rung"], page["note"]) == (
        "pending_vision",
        "vision",
        "rung_unavailable:drive",
    )
    assert page["text"] == "weak"  # the local read is carried, not lost

    # The default ladder has no drive rung: the same shape of page still defers to vision.
    default_summary = ocr.run_ocr(
        conn,
        root,
        config=ocr.OcrConfig(min_confidence=0.75),
        document_ids=[second],
        extractor=lambda page: "",
        runner=lambda image_path: ("weak", 0.2),
        now=NOW,
    )
    assert (default_summary.pending_drive, default_summary.pending_vision) == (0, 1)
    assert default_summary.degraded == 0
    assert _pages(conn, second)[0]["status"] == "pending_vision"


@requires_pymupdf
def test_legacy_pending_drive_page_resumes_at_drive(
    conn, indexed, monkeypatch, fake_drive, drive_session
):
    """A page the marker rung parked for an agent is no longer sticky: it resumes at drive."""
    root, document_id = indexed
    _add_page(conn, document_id, 1, status="pending_drive", text="weak", confidence=0.2,
              rung="drive", ocr_source="local_tesseract")
    with_drive = ocr.OcrConfig(ladder=("local", "drive", "vision"), min_confidence=0.75)

    # Without a session the page moves on to vision, keeps its text, and stays retryable.
    unauthorized = ocr.run_ocr(conn, root, config=with_drive, extractor=_never_called, now=NOW)
    assert (unauthorized.pages, unauthorized.pending_vision, unauthorized.degraded) == (1, 1, 1)
    page = _pages(conn, document_id)[0]
    assert (page["status"], page["note"], page["text"]) == (
        "pending_vision",
        "rung_unavailable:drive",
        "weak",
    )

    # Authorized: the next run resumes at drive, not past it, and the API answers.
    fake_drive.add_path("a.pdf", size=1, text=DRIVE_TEXT)
    summary = ocr.run_ocr(
        conn, root, config=with_drive, extractor=_never_called, now=NOW, drive=drive_session()
    )
    assert (summary.pages, summary.ok, summary.degraded) == (1, 1, 0)
    page = _pages(conn, document_id)[0]
    assert (page["status"], page["rung"], page["ocr_source"], page["text"]) == (
        "ok",
        "drive",
        "drive",
        DRIVE_TEXT,
    )


@requires_pymupdf
def test_submit_drive_empty_then_run_falls_through_to_vision(conn, indexed, monkeypatch):
    root, document_id = indexed
    monkeypatch.setattr(ocr, "tesseract_version", lambda: "tesseract v5.4.0")
    monkeypatch.setattr(ocr, "_render_page", lambda page, tmp_dir: Path(tmp_dir) / "page-1.png")
    with_drive = ocr.OcrConfig(ladder=("local", "drive", "vision"), min_confidence=0.75)
    ocr.run_ocr(
        conn,
        root,
        config=with_drive,
        extractor=lambda page: "",
        runner=lambda image_path: ("weak", 0.2),
        now=NOW,
    )
    ocr.submit_drive_text(conn, document_id, "", now=NOW)
    assert _pages(conn, document_id)[0]["note"] == "drive_empty"

    summary = ocr.run_ocr(conn, root, config=with_drive, extractor=_never_called, now=NOW)
    assert summary.pending_vision == 1  # resumes strictly after `drive`, never retrying it
    page = _pages(conn, document_id)[0]
    assert (page["status"], page["rung"], page["text"]) == ("pending_vision", "vision", "weak")


# --- the unattended drive rung (Drive API through a fake client) ------------------------------

DRIVE_LADDER = ocr.OcrConfig(ladder=("local", "drive", "vision"), min_confidence=0.75)


def _weak_local(monkeypatch):
    """Every page reads below the bar locally, with a little text to carry."""
    monkeypatch.setattr(ocr, "tesseract_version", lambda: "tesseract v5.4.0")
    monkeypatch.setattr(ocr, "_render_page", lambda page, tmp_dir: Path(tmp_dir) / "page.png")


def _three_page_document(conn, tmp_path):
    root = tmp_path / "docs"
    (root / "scans").mkdir(parents=True)
    _write_pdf(root / "scans" / "three.pdf", pages=3)
    document_id = _add_document(conn, "sha-three", page_count=3)
    _add_occurrence(conn, document_id, "scans/three.pdf")
    return root, document_id


@requires_pymupdf
def test_drive_rung_commits_each_page_s_own_api_text(
    conn, tmp_path, monkeypatch, fake_drive, drive_session
):
    root, document_id = _three_page_document(conn, tmp_path)
    _weak_local(monkeypatch)
    texts = {"page-2.pdf": DRIVE_TEXT + "\n\nImage labels: [paper]\n", "page-3.pdf": "Terms apply."}
    fake_drive.read_page = lambda path, data: texts[path.name]

    summary = ocr.run_ocr(
        conn,
        root,
        config=DRIVE_LADDER,
        extractor=lambda page: CLEAN_TEXT if page.number == 0 else "",
        runner=lambda image_path: (f"weak {image_path.name}", 0.2),
        now=NOW,
        drive=drive_session(),
    )
    assert (summary.pages, summary.ok, summary.pending_vision, summary.degraded) == (3, 3, 0, 0)
    pages = _pages(conn, document_id)
    assert (pages[0]["rung"], pages[0]["text"]) == ("local", CLEAN_TEXT)
    # Trailer stripped.
    assert (pages[1]["status"], pages[1]["rung"], pages[1]["ocr_source"]) == (
        "ok",
        "drive",
        "drive_page",
    )
    assert pages[1]["text"] == DRIVE_TEXT
    assert pages[1]["confidence"] == ocr.DRIVE_CONFIDENCE
    assert (pages[2]["status"], pages[2]["rung"], pages[2]["text"]) == (
        "ok",
        "drive",
        "Terms apply.",
    )
    # One conversion per page that needed Drive; the file itself is neither looked up nor copied.
    assert len(fake_drive.called("upload_as_doc")) == 2
    assert fake_drive.called("children") == fake_drive.called("copy_as_doc") == []
    stored = conn.execute(
        "SELECT ocr_text, ocr_source FROM document WHERE document_id = ?", (document_id,)
    ).fetchone()
    assert stored["ocr_source"] == "drive"
    assert stored["ocr_text"] == "\n\n".join([CLEAN_TEXT, DRIVE_TEXT, "Terms apply."])
    assert search.find(conn, "NW-2026-014") and search.find(conn, "Northwind")


@requires_pymupdf
@pytest.mark.parametrize(
    "setup, note, environment",
    [
        (lambda fake: fake.errors.__setitem__("children", "drive_offline"), "drive_offline", True),
        (
            lambda fake: fake.errors.__setitem__("children", "drive_unauthenticated"),
            "drive_unauthenticated",
            True,
        ),
        (lambda fake: fake.errors.__setitem__("copy_as_doc", "drive_quota"), "drive_quota", True),
        (lambda fake: fake.nodes.clear(), "drive_not_found", False),
        (lambda fake: fake.texts.update({k: "  \n" for k in fake.texts}), "drive_empty", False),
        (
            lambda fake: fake.errors.__setitem__("export_text", "drive_convert_failed"),
            "drive_convert_failed",
            False,
        ),
    ],
)
def test_each_drive_failure_lands_skipped_and_walks_on(
    conn, indexed, monkeypatch, fake_drive, drive_session, setup, note, environment
):
    root, document_id = indexed
    _weak_local(monkeypatch)
    fake_drive.add_path("a.pdf", size=1, text=DRIVE_TEXT)
    setup(fake_drive)
    summary = ocr.run_ocr(
        conn,
        root,
        config=DRIVE_LADDER,
        extractor=lambda page: "",
        runner=lambda image_path: ("weak", 0.2),
        now=NOW,
        drive=drive_session(),
    )
    assert summary.errors == 0 and summary.pending_vision == 1  # the walk went on to vision
    assert summary.degraded == (1 if environment else 0)
    page = _pages(conn, document_id)[0]
    assert (page["status"], page["note"], page["text"]) == ("pending_vision", note, "weak")

    # Environment failures resume at drive; quality failures are never re-fetched.
    fake_drive.errors.clear()
    calls = len(fake_drive.calls)
    rerun = ocr.run_ocr(
        conn, root, config=DRIVE_LADDER, extractor=_never_called, now=NOW, drive=drive_session()
    )
    page = _pages(conn, document_id)[0]
    if environment:
        assert (rerun.pages, rerun.ok) == (1, 1)
        assert (page["status"], page["ocr_source"], page["text"]) == ("ok", "drive", DRIVE_TEXT)
    else:
        assert rerun.pages == 0
        if note != "drive_not_found":  # that one is retried within a bound, tested below
            assert not [
                c for c in fake_drive.calls[calls:] if c[0] in ("children", "copy_as_doc")
            ]
        assert page["note"] == note


@requires_pymupdf
def test_no_session_is_unavailable_and_resumes_once_authorized(
    conn, indexed, monkeypatch, fake_drive, drive_session
):
    root, document_id = indexed
    _weak_local(monkeypatch)
    first = ocr.run_ocr(
        conn,
        root,
        config=DRIVE_LADDER,
        extractor=lambda page: "",
        runner=lambda image_path: ("weak", 0.2),
        now=NOW,
        drive=ocr.drive_mod.DriveSession(ocr.drive_mod.DriveConfig(), reason="token_missing"),
    )
    assert first.degraded == 1
    assert _pages(conn, document_id)[0]["note"] == "rung_unavailable:drive"

    fake_drive.add_path("a.pdf", size=1, text=DRIVE_TEXT)
    second = ocr.run_ocr(
        conn, root, config=DRIVE_LADDER, extractor=_never_called, now=NOW, drive=drive_session()
    )
    assert (second.ok, second.degraded) == (1, 0)
    assert _pages(conn, document_id)[0]["text"] == DRIVE_TEXT


@requires_pymupdf
def test_legacy_pending_vision_backlog_is_rehomed_once(
    conn, indexed, fake_drive, drive_session
):
    root, document_id = indexed
    _add_page(conn, document_id, 1, status="pending_vision", text="earlier read",
              confidence=0.4, rung="vision", ocr_source="local_tesseract")
    fake_drive.add_path("a.pdf", size=1, text="  \n")

    first = ocr.run_ocr(
        conn, root, config=DRIVE_LADDER, extractor=_never_called, now=NOW, drive=drive_session()
    )
    assert first.pages == 1  # re-homed to drive: no drive attempt was on record
    page = _pages(conn, document_id)[0]
    assert (page["status"], page["note"], page["text"]) == (
        "pending_vision",
        "drive_empty",
        "earlier read",
    )
    assert page["confidence"] == 0.4 and page["ocr_source"] == "local_tesseract"

    calls = len(fake_drive.calls)
    second = ocr.run_ocr(
        conn, root, config=DRIVE_LADDER, extractor=_never_called, now=NOW, drive=drive_session()
    )
    assert second.pages == 0
    assert not [c for c in fake_drive.calls[calls:] if c[0] == "children"]


@requires_pymupdf
def test_drive_answer_never_blanks_earlier_text(conn, indexed, fake_drive, drive_session):
    root, document_id = indexed
    _add_page(conn, document_id, 1, status="pending_vision", text="earlier read",
              confidence=0.4, rung="vision", ocr_source="local_tesseract")
    fake_drive.add_path("a.pdf", size=1, text="\nImage labels: [blank page]\n")
    ocr.run_ocr(
        conn, root, config=DRIVE_LADDER, extractor=_never_called, now=NOW, drive=drive_session()
    )
    page = _pages(conn, document_id)[0]
    assert (page["note"], page["text"], page["confidence"]) == ("drive_empty", "earlier read", 0.4)


@requires_pymupdf
def test_drive_text_over_the_cap_is_refused(
    conn, indexed, monkeypatch, fake_drive, drive_session
):
    root, document_id = indexed
    _weak_local(monkeypatch)
    monkeypatch.setattr(ocr, "MAX_SUBMIT_CHARS", 16)
    fake_drive.add_path("a.pdf", size=1, text="x" * 17)
    ocr.run_ocr(
        conn,
        root,
        config=DRIVE_LADDER,
        extractor=lambda page: "",
        runner=lambda image_path: ("weak", 0.2),
        now=NOW,
        drive=drive_session(),
    )
    page = _pages(conn, document_id)[0]
    assert (page["note"], page["text"]) == ("drive_too_long", "weak")


@requires_pymupdf
def test_drive_text_is_never_interpreted_as_sql(conn, indexed, fake_drive, drive_session):
    root, document_id = indexed
    hostile = "'); DROP TABLE page_ocr; -- " + CLEAN_TEXT
    fake_drive.add_path("a.pdf", size=1, text=hostile)
    _add_page(conn, document_id, 1, status="pending_drive", rung="drive")
    ocr.run_ocr(
        conn, root, config=DRIVE_LADDER, extractor=_never_called, now=NOW, drive=drive_session()
    )
    assert _pages(conn, document_id)[0]["text"] == hostile


@requires_pymupdf
def test_drive_only_ladder_keeps_the_local_read_on_a_failure(
    conn, indexed, monkeypatch, drive_session
):
    """With no rung after drive, the skipped drive row still carries the page's local read."""
    root, document_id = indexed
    _weak_local(monkeypatch)
    ocr.run_ocr(
        conn,
        root,
        config=ocr.OcrConfig(ladder=("local", "drive"), min_confidence=0.75),
        extractor=lambda page: "",
        runner=lambda image_path: ("weak", 0.2),
        now=NOW,
        drive=drive_session(),
    )
    page = _pages(conn, document_id)[0]
    assert (page["status"], page["rung"], page["note"], page["text"]) == (
        "skipped",
        "drive",
        "drive_not_found",
        "weak",
    )


@requires_pymupdf
def test_run_sweeps_stray_copies_before_new_work(conn, indexed, fake_drive, drive_session):
    root, document_id = indexed
    folder = fake_drive.add_folder("root", "filingcabinet-ocr-tmp", mark="ocr-tmp-folder")
    stray = fake_drive.add_file(folder, "fc-ocr-crashed", mark="ocr-copy")
    fake_drive.add_path("a.pdf", size=1, text=DRIVE_TEXT)
    _add_page(conn, document_id, 1, status="pending_vision", rung="vision")
    session = drive_session()
    ocr.run_ocr(conn, root, config=DRIVE_LADDER, extractor=_never_called, now=NOW, drive=session)
    methods = [call[0] for call in fake_drive.calls]
    assert ("delete", stray) in fake_drive.calls
    assert methods.index("delete") < methods.index("children")  # swept before new work
    assert session.swept == 1 and stray not in fake_drive.nodes
    assert _pages(conn, document_id)[0]["text"] == DRIVE_TEXT


@requires_pymupdf
def test_no_drive_in_the_ladder_opens_nothing(conn, indexed, fake_drive, drive_session):
    root, _document_id = indexed
    fake_drive.add_file("root", "stray", mark="ocr-copy")
    ocr.run_ocr(
        conn, root, config=ocr.OcrConfig(ladder=("local",)), extractor=lambda page: CLEAN_TEXT,
        runner=_never_called, now=NOW, drive=drive_session(),
    )
    assert fake_drive.calls == []


# --- the inbox scope, `rel_prefix` (#69) -------------------------------------------------


def _recording_run(conn, root, **kwargs):
    """`run_ocr`, plus the root-relative path of every file it opened."""
    opened = []
    real_open = ocr._fitz.open
    resolved = Path(root).resolve()

    def record(path):
        opened.append(Path(path).relative_to(resolved).as_posix())
        return real_open(path)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ocr._fitz, "open", record)
        summary = ocr.run_ocr(conn, root, now=NOW, **kwargs)
    return summary, opened


def _pdf_document(conn, root, sha: str, *rel_paths: str) -> int:
    document_id = _add_document(conn, sha, page_count=1)
    for rel_path in rel_paths:
        (root / rel_path).parent.mkdir(parents=True, exist_ok=True)
        _write_pdf(root / rel_path)
        _add_occurrence(conn, document_id, rel_path)
    return document_id


@requires_pymupdf
def test_scoped_run_opens_and_writes_only_inbox_documents(conn, tmp_path):
    root = tmp_path / "docs"
    outside = _pdf_document(conn, root, "sha-root", "filed.pdf")
    sibling = _pdf_document(conn, root, "sha-old", "_inboxold/old.pdf")
    inside = _pdf_document(conn, root, "sha-new", "_inbox/new.pdf")

    summary, opened = _recording_run(
        conn,
        root,
        config=ocr.OcrConfig(ladder=("local",)),
        extractor=lambda page: CLEAN_TEXT,
        rel_prefix="_inbox",
    )
    assert opened == ["_inbox/new.pdf"]
    assert (summary.documents, summary.ok, summary.errors) == (1, 1, 0)
    assert _pages(conn, inside)[0]["text"] == CLEAN_TEXT
    assert _pages(conn, outside) == [] and _pages(conn, sibling) == []


@requires_pymupdf
def test_scoped_run_opens_a_duplicate_by_its_inbox_path(conn, tmp_path):
    root = tmp_path / "docs"
    _pdf_document(conn, root, "sha-dup", "A_filed.pdf", "_inbox/new.pdf")
    config = ocr.OcrConfig(ladder=("local",))
    _summary, opened = _recording_run(
        conn, root, config=config, extractor=lambda page: CLEAN_TEXT, rel_prefix="_inbox"
    )
    assert opened == ["_inbox/new.pdf"]
    _summary, opened = _recording_run(
        conn, root, config=config, extractor=lambda page: CLEAN_TEXT
    )
    assert opened == ["A_filed.pdf"]


def test_pending_documents_prefix_filters_occurrences(conn):
    duplicate = _add_document(conn, "sha-dup")
    _add_occurrence(conn, duplicate, "A_filed.pdf")
    _add_occurrence(conn, duplicate, "_inbox/new.pdf")
    sibling = _add_document(conn, "sha-old")
    _add_occurrence(conn, sibling, "_inboxold/old.pdf")
    gone = _add_document(conn, "sha-gone")
    _add_occurrence(conn, gone, "_inbox/gone.pdf", missing=True)
    _add_occurrence(conn, gone, "gone.pdf")

    rows = ocr.pending_documents(conn, rel_prefix="_inbox")
    assert [tuple(row) for row in rows] == [(duplicate, "_inbox/new.pdf")]
    assert [tuple(row) for row in ocr.pending_documents(conn)] == [
        (duplicate, "A_filed.pdf"),
        (sibling, "_inboxold/old.pdf"),
        (gone, "gone.pdf"),
    ]


def test_pending_documents_prefix_combines_with_limit_and_ids(conn):
    outside = _add_document(conn, "sha-outside")
    _add_occurrence(conn, outside, "filed.pdf")
    first = _add_document(conn, "sha-first")
    _add_occurrence(conn, first, "_inbox/first.pdf")
    second = _add_document(conn, "sha-second")
    _add_occurrence(conn, second, "_inbox/second.pdf")

    limited = ocr.pending_documents(conn, limit=1, rel_prefix="_inbox")
    assert [tuple(row) for row in limited] == [(first, "_inbox/first.pdf")]
    chosen = ocr.pending_documents(conn, document_ids=[outside, second], rel_prefix="_inbox")
    assert [tuple(row) for row in chosen] == [(second, "_inbox/second.pdf")]


@requires_pymupdf
@pytest.mark.parametrize("inbox_copy_on_drive", [True, False])
def test_scoped_drive_rung_never_reads_the_copy_outside(
    conn, tmp_path, monkeypatch, fake_drive, drive_session, inbox_copy_on_drive
):
    root = tmp_path / "docs"
    document_id = _pdf_document(conn, root, "sha-dup", "A_filed.pdf", "_inbox/new.pdf")
    _weak_local(monkeypatch)
    fake_drive.add_path("A_filed.pdf", size=1, text="the copy outside")
    inbox_id = None
    if inbox_copy_on_drive:
        inbox_id = fake_drive.add_path("_inbox/new.pdf", size=1, text="the inbox copy")

    _recording_run(
        conn,
        root,
        config=DRIVE_LADDER,
        extractor=lambda page: "",
        runner=lambda image_path: ("weak", 0.2),
        drive=drive_session(),
        rel_prefix="_inbox",
    )
    page = _pages(conn, document_id)[0]
    copied = [call[1] for call in fake_drive.called("copy_as_doc")]
    if inbox_copy_on_drive:
        assert copied == [inbox_id]
        assert (page["status"], page["text"]) == ("ok", "the inbox copy")
    else:
        assert copied == []
        assert (page["note"], page["text"]) == ("drive_not_found", "weak")


@requires_pymupdf
def test_scoped_run_over_an_empty_inbox_opens_nothing_but_still_sweeps(
    conn, tmp_path, fake_drive, drive_session
):
    root = tmp_path / "docs"
    outside = _pdf_document(conn, root, "sha-root", "filed.pdf")  # pending, and out of scope
    folder = fake_drive.add_folder("root", "filingcabinet-ocr-tmp", mark="ocr-tmp-folder")
    stray = fake_drive.add_file(folder, "fc-ocr-crashed", mark="ocr-copy")
    session = drive_session()

    summary, opened = _recording_run(
        conn,
        root,
        config=DRIVE_LADDER,
        extractor=lambda page: CLEAN_TEXT,
        drive=session,
        rel_prefix="_inbox",
    )
    assert opened == [] and summary == ocr.OcrSummary()
    assert _pages(conn, outside) == []
    assert session.swept == 1 and stray not in fake_drive.nodes


# --- bounded retries of `drive_not_found` (issue #71) -------------------------------------------

TESSERACT_MODES = ("weak", "empty", "missing")


def _tesseract(monkeypatch, mode: str):
    """Set what tesseract does; returns the matching runner."""
    version = None if mode == "missing" else "tesseract v5.4.0"
    monkeypatch.setattr(ocr, "tesseract_version", lambda: version)
    monkeypatch.setattr(ocr, "_render_page", lambda page, tmp_dir: Path(tmp_dir) / "page.png")
    if mode == "missing":
        return _never_called
    return lambda image_path: ("weak", 0.2) if mode == "weak" else ("", 0.0)


def _at(hours: float) -> str:
    """The run clock, ``hours`` after NOW."""
    return (datetime.fromisoformat(NOW) + timedelta(hours=hours)).isoformat(timespec="microseconds")


def _run(conn, root, session, runner, *, ladder=DRIVE_LADDER.ladder, hours=0.0, layer=""):
    summary = ocr.run_ocr(
        conn,
        root,
        config=ocr.OcrConfig(ladder=tuple(ladder), min_confidence=0.75),
        extractor=lambda page: layer,
        runner=runner,
        now=_at(hours),
        drive=session,
    )
    assert summary.errors == 0
    return summary


def _lookup(conn, document_id: int) -> tuple | None:
    row = conn.execute(
        "SELECT misses, last_miss_at FROM drive_lookup WHERE document_id = ?", (document_id,)
    ).fetchone()
    return None if row is None else tuple(row)


def _rows(conn, document_id: int) -> list[tuple]:
    """Whole page rows, `updated_at` included: equal means no write touched them."""
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT * FROM page_ocr WHERE document_id = ? ORDER BY page_number", (document_id,)
        )
    ]


def test_may_ask_drive_waits_between_lookups_and_stops():
    def lookup(misses, last_miss_at=NOW):
        return {"misses": misses, "last_miss_at": last_miss_at}

    assert ocr._may_ask_drive(None, NOW) is True
    for misses, wait in enumerate(ocr.DRIVE_RETRY_DELAYS, start=1):
        limit = datetime.fromisoformat(NOW) + wait
        assert ocr._may_ask_drive(lookup(misses), limit.isoformat()) is True
        if wait:
            early = (limit - timedelta(microseconds=1)).isoformat()
            assert ocr._may_ask_drive(lookup(misses), early) is False
    spent = len(ocr.DRIVE_RETRY_DELAYS) + 1
    assert ocr._may_ask_drive(lookup(spent), _at(100_000)) is False
    # A time that proves nothing never blocks a retry, but the count still does.
    for odd in (_at(5), "not a time", "2026-01-01T00:00:00"):
        assert ocr._may_ask_drive(lookup(3, odd), NOW) is True
        assert ocr._may_ask_drive(lookup(spent, odd), NOW) is False


@requires_pymupdf
@pytest.mark.parametrize("mode", TESSERACT_MODES)
@pytest.mark.parametrize(
    "ladder",
    [
        ("local", "drive"),
        ("local", "drive", "vision"),
        ("drive", "local"),
        ("drive", "local", "vision"),
    ],
)
def test_a_file_that_reaches_drive_late_gets_its_text(
    conn, indexed, monkeypatch, fake_drive, drive_session, ladder, mode
):
    root, document_id = indexed
    runner = _tesseract(monkeypatch, mode)
    _run(conn, root, drive_session(), runner, ladder=ladder)
    assert _pages(conn, document_id)[0]["status"] != "ok"

    fake_drive.add_path("a.pdf", size=1, text=DRIVE_TEXT)
    summary = _run(conn, root, drive_session(), runner, ladder=ladder)
    page = _pages(conn, document_id)[0]
    assert (page["status"], page["ocr_source"], page["text"]) == ("ok", "drive", DRIVE_TEXT)
    assert (summary.pages, summary.ok) == (1, 1)
    assert _lookup(conn, document_id) is None
    assert search.find(conn, "Northwind")

    calls = len(fake_drive.called("children"))
    _run(conn, root, drive_session(), runner, ladder=ladder, hours=1000)
    assert len(fake_drive.called("children")) == calls  # done: never fetched again


@requires_pymupdf
@pytest.mark.parametrize(
    "ladder, status, rung",
    [
        (("local", "drive", "vision"), "pending_vision", "vision"),
        (("local", "drive"), "skipped", "drive"),
    ],
)
def test_a_not_found_page_from_an_older_index_is_retried(
    conn, indexed, fake_drive, drive_session, ladder, status, rung
):
    root, document_id = indexed
    _add_page(conn, document_id, 1, status=status, text="weak", confidence=0.2, rung=rung,
              ocr_source="local_tesseract", note="drive_not_found")
    fake_drive.add_path("a.pdf", size=1, text=DRIVE_TEXT)
    _run(conn, root, drive_session(), _never_called, ladder=ladder)
    page = _pages(conn, document_id)[0]
    assert (page["status"], page["rung"], page["text"]) == ("ok", "drive", DRIVE_TEXT)


@requires_pymupdf
@pytest.mark.parametrize("mode", ["weak", "missing"])
def test_lookups_of_a_file_drive_never_has_are_bounded(
    conn, indexed, monkeypatch, fake_drive, drive_session, mode
):
    """Hourly runs. With tesseract missing the page walks to `drive` on every run by itself."""
    root, document_id = indexed
    runner = _tesseract(monkeypatch, mode)
    asked = []
    for hour in range(130):
        before = len(fake_drive.called("children"))
        _run(conn, root, drive_session(), runner, hours=hour)
        if len(fake_drive.called("children")) > before:
            asked.append(hour)
    assert asked == [0, 1, 2, 8, 32, 104]
    assert _lookup(conn, document_id) == (6, _at(104))

    calls = len(fake_drive.called("children"))
    fake_drive.add_path("a.pdf", size=1, text=DRIVE_TEXT)  # too late: only `ocr submit` helps
    _run(conn, root, drive_session(), runner, hours=100_000)
    assert len(fake_drive.called("children")) == calls


@requires_pymupdf
@pytest.mark.parametrize("note", ["drive_empty", "drive_convert_failed", "drive_too_long"])
@pytest.mark.parametrize("missed_first", [False, True])
def test_other_quality_notes_are_not_fetched_again(
    conn, indexed, monkeypatch, fake_drive, drive_session, note, missed_first
):
    root, document_id = indexed
    runner = _tesseract(monkeypatch, "weak")
    if missed_first:  # as an older index holds it: the note, and no `drive_lookup` row
        _add_page(conn, document_id, 1, status="pending_vision", text="weak", confidence=0.2,
                  rung="vision", ocr_source="local_tesseract", note="drive_not_found")
    fake_drive.add_path("a.pdf", size=1, text="  " if note == "drive_empty" else DRIVE_TEXT)
    if note == "drive_convert_failed":
        fake_drive.errors["export_text"] = note
    if note == "drive_too_long":
        monkeypatch.setattr(ocr, "MAX_SUBMIT_CHARS", 16)
    summary = _run(conn, root, drive_session(), runner)
    assert summary.pages == (0 if missed_first else 1)  # a replaced note is not a processed page
    page = _pages(conn, document_id)[0]
    assert (page["status"], page["note"], page["text"]) == ("pending_vision", note, "weak")
    assert len(fake_drive.called("copy_as_doc")) == 1
    assert _lookup(conn, document_id) is None

    calls = len(fake_drive.called("children"))
    for hours in (0, 1, 24, 1000):
        _run(conn, root, drive_session(), runner, hours=hours)
    assert len(fake_drive.called("children")) == calls


@requires_pymupdf
def test_a_quality_answer_ends_the_retries_when_the_local_note_hid_the_miss(
    conn, indexed, monkeypatch, fake_drive, drive_session
):
    root, document_id = indexed
    runner = _tesseract(monkeypatch, "empty")
    ladder = ("drive", "local")
    _run(conn, root, drive_session(), runner, ladder=ladder)
    assert _pages(conn, document_id)[0]["note"] == "tesseract_empty"
    assert _lookup(conn, document_id) == (1, NOW)

    fake_drive.add_path("a.pdf", size=1, text="  ")
    before = _rows(conn, document_id)
    _run(conn, root, drive_session(), runner, ladder=ladder, hours=1)
    assert (_rows(conn, document_id), _lookup(conn, document_id)) == (before, None)

    calls = len(fake_drive.called("children"))
    _run(conn, root, drive_session(), runner, ladder=ladder, hours=1000)
    assert len(fake_drive.called("children")) == calls


@requires_pymupdf
def test_a_missed_retry_leaves_the_page_available_to_vision(
    conn, indexed, monkeypatch, fake_drive, drive_session
):
    root, document_id = indexed
    runner = _tesseract(monkeypatch, "weak")
    _run(conn, root, drive_session(), runner)
    before = _rows(conn, document_id)
    summary = _run(conn, root, drive_session(), runner, hours=1)
    assert _lookup(conn, document_id) == (2, _at(1))  # Drive was asked
    assert summary.pages == 0 and _rows(conn, document_id) == before
    page = _pages(conn, document_id)[0]
    assert (page["status"], page["text"], page["confidence"], page["ocr_source"]) == (
        "pending_vision", "weak", 0.2, "local_tesseract",
    )

    ocr.submit_vision_text(conn, document_id, 1, "read by the agent", now=_at(2))
    fake_drive.add_path("a.pdf", size=1, text=DRIVE_TEXT)
    calls = len(fake_drive.called("children"))
    _run(conn, root, drive_session(), runner, hours=1000)
    assert len(fake_drive.called("children")) == calls
    assert _pages(conn, document_id)[0]["text"] == "read by the agent"


@requires_pymupdf
def test_a_retry_never_reruns_the_local_rung(
    conn, indexed, monkeypatch, fake_drive, drive_session
):
    """`local` after `drive`: with tesseract gone, a second walk would keep a worse read."""
    root, document_id = indexed
    ladder = ("drive", "local", "vision")
    _run(conn, root, drive_session(), _tesseract(monkeypatch, "weak"), ladder=ladder)
    before = _rows(conn, document_id)
    runner = _tesseract(monkeypatch, "missing")
    _run(conn, root, drive_session(), runner, ladder=ladder, hours=1, layer="thin")
    assert _lookup(conn, document_id) == (2, _at(1))
    assert _rows(conn, document_id) == before


@requires_pymupdf
def test_an_environment_failure_spends_no_retry(
    conn, indexed, monkeypatch, fake_drive, drive_session
):
    root, document_id = indexed
    runner = _tesseract(monkeypatch, "weak")
    _run(conn, root, drive_session(), runner)
    before = (_rows(conn, document_id), _lookup(conn, document_id))
    assert before[1] == (1, NOW)

    fake_drive.errors["children"] = "drive_offline"
    calls = len(fake_drive.called("children"))
    _run(conn, root, drive_session(), runner, hours=1)
    assert len(fake_drive.called("children")) == calls + 1  # it was asked, and could not answer
    assert (_rows(conn, document_id), _lookup(conn, document_id)) == before

    fake_drive.errors.clear()
    tripped = drive_session()
    tripped.tripped = "drive_quota"
    unusable = ocr.drive_mod.DriveSession(ocr.drive_mod.DriveConfig(), reason="token_missing")
    for session in (None, unusable, tripped):
        _run(conn, root, session, runner, hours=2)
        assert (_rows(conn, document_id), _lookup(conn, document_id)) == before

    fake_drive.add_path("a.pdf", size=1, text=DRIVE_TEXT)
    _run(conn, root, drive_session(), runner, hours=3)
    assert _pages(conn, document_id)[0]["text"] == DRIVE_TEXT


@requires_pymupdf
def test_an_index_without_the_lookup_table_behaves_as_before(
    indexed, monkeypatch, fake_drive, drive_session, tmp_path
):
    root, _document_id = indexed
    older = tmp_path / "migrations"
    older.mkdir()
    for path in db.DEFAULT_MIGRATIONS_DIR.glob("00[1-7]_*.sql"):
        shutil.copy(path, older)
    conn = db.connect(":memory:")
    db.migrate(conn, older)
    seen = _add_document(conn, "sha-a", page_count=1)
    _add_occurrence(conn, seen, "a.pdf")
    _add_page(conn, seen, 1, status="pending_vision", text="weak", confidence=0.2,
              rung="vision", note="drive_not_found")
    runner = _tesseract(monkeypatch, "weak")
    summary = _run(conn, root, drive_session(), runner)  # asserts errors == 0
    assert summary.pages == 0 and fake_drive.called("children") == []

    # A first lookup works without the table too, and is not repeated.
    conn.execute("DELETE FROM page_ocr")
    for _ in range(2):
        _run(conn, root, drive_session(), runner)
    assert _pages(conn, seen)[0]["note"] == "drive_not_found"
    assert len(fake_drive.called("children")) == 1
    conn.close()


@requires_pymupdf
def test_only_a_drive_note_is_carried_into_a_resumed_walk(conn, indexed, monkeypatch):
    """Seeding `tesseract_missing` would keep it on the page and rerun `local` on every run."""
    root, document_id = indexed
    _add_page(conn, document_id, 1, status="pending_vision", text="thin", confidence=0.1,
              rung="vision", note="tesseract_missing")
    weak = _tesseract(monkeypatch, "weak")
    reads = []

    def runner(image_path):
        reads.append(image_path)
        return weak(image_path)

    for hours in range(3):
        _run(conn, root, None, runner, ladder=("local", "vision"), hours=hours)
    assert len(reads) == 1
    page = _pages(conn, document_id)[0]
    assert (page["status"], page["note"], page["text"]) == ("pending_vision", None, "weak")


@requires_pymupdf
def test_scoped_and_plain_runs_share_the_drive_lookups(
    conn, tmp_path, monkeypatch, fake_drive, drive_session
):
    """Only the copy outside the inbox is on Drive: a scoped run misses it, a plain run reads it,
    unless scoped runs have already spent the document's lookups (#69 with #71)."""
    root = tmp_path / "docs"
    found = _pdf_document(conn, root, "sha-dup", "A_filed.pdf", "_inbox/new.pdf")
    runner = _tesseract(monkeypatch, "weak")
    fake_drive.add_path("A_filed.pdf", size=1, text="the copy outside")

    def run(hours, rel_prefix=""):
        summary = ocr.run_ocr(
            conn, root, config=DRIVE_LADDER, extractor=lambda page: "", runner=runner,
            now=_at(hours), drive=drive_session(), rel_prefix=rel_prefix,
        )
        assert summary.errors == 0

    run(0, "_inbox")
    assert _lookup(conn, found) == (1, _at(0))
    run(0)
    assert _pages(conn, found)[0]["text"] == "the copy outside"
    assert _lookup(conn, found) is None

    spent = _pdf_document(conn, root, "sha-two", "B_filed.pdf", "_inbox/two.pdf")
    fake_drive.add_path("B_filed.pdf", size=1, text="too late")
    for hours in (0, 0, 1, 7, 31, 103):
        run(hours, "_inbox")
    assert _lookup(conn, spent) == (6, _at(103))
    run(10_000)
    assert (_pages(conn, spent)[0]["note"], _pages(conn, spent)[0]["text"]) == (
        "drive_not_found", "weak",
    )
    assert len(fake_drive.called("copy_as_doc")) == 1


# --- a Drive answer is recorded once and replayed (issue #78) -----------------------------------

ANSWERS = ("drive_empty", "drive_convert_failed", "drive_too_long")
NO_SESSION = "no session"
OFFLINE = "drive_offline"
MISSED = "drive_not_found"


class _StubSession:
    """The part of `DriveSession` the engine uses, giving fixed replies and counting fetches.

    ``reply`` answers everything, or is a dict of replies by page number.
    """

    def __init__(self, reply: str | dict[int, str]):
        self.reply = reply
        self.available = reply != NO_SESSION
        self.tripped = None
        self.asked = 0
        self.asked_pages: list[int] = []  # the pages uploaded, in order

    @property
    def usable(self):
        return self.available and not self.tripped

    def sweep(self):
        return 0

    def record(self, _outcome):
        pass

    def fetch(self, _occurrences):
        if isinstance(self.reply, dict):  # the whole file: every page's text in one blob
            return self._answer("\n".join(self.reply.values()))
        return self._answer(self.reply)

    def fetch_page(self, pdf):
        assert pdf.read_bytes()
        number = int(pdf.stem.removeprefix("page-"))
        self.asked_pages.append(number)
        reply = self.reply[number] if isinstance(self.reply, dict) else self.reply
        assert reply != MISSED  # an uploaded page is never looked up
        return self._answer(reply)

    def _answer(self, reply):
        self.asked += 1
        if reply in ocr.drive_mod.ENVIRONMENT_NOTES:
            self.tripped = reply
        if reply == "drive_empty":
            return ocr.drive_mod.DriveText("  ", None)
        if reply.startswith("drive_"):
            return ocr.drive_mod.DriveText(None, reply)
        return ocr.drive_mod.DriveText(reply, None)


class _Bench:
    """One document of fake pages, so the ladder runs without PyMuPDF (as in CI)."""

    def __init__(self, conn, root: Path, monkeypatch):
        self.conn, self.root = conn, root
        self.page_count = 1
        self.tesseract = "missing"
        self.reads: list[int] = []  # the page number of every tesseract run
        self.layers: dict[int, str] = {}  # embedded text layers by page number
        self.hours = 0
        self.document_id = 0

        @contextlib.contextmanager
        def open_document(_path):
            yield [types.SimpleNamespace(number=index) for index in range(self.page_count)]

        monkeypatch.setattr(ocr, "_fitz", object())
        monkeypatch.setattr(ocr, "_open_document", open_document)
        monkeypatch.setattr(ocr, "_page_pdf", lambda _document, index: b"page %d" % (index + 1))
        monkeypatch.setattr(ocr, "_render_page", lambda page, _tmp: Path(str(page.number + 1)))
        monkeypatch.setattr(
            ocr, "tesseract_version", lambda: None if self.tesseract == "missing" else "v5"
        )

    def add(self, sha: str = "sha-bench", pages: int = 1) -> int:
        self.page_count = pages
        self.document_id = _add_document(self.conn, sha, page_count=pages)
        _add_occurrence(self.conn, self.document_id, f"{sha}.pdf")
        self.reads.clear()
        return self.document_id

    def _runner(self, image_path):
        self.reads.append(int(image_path.name))
        return ("weak", 0.2) if self.tesseract == "weak" else ("", 0.0)

    def run(self, ladder, drive: str | dict[int, str], tesseract: str | None = None) -> int:
        """One run, long after the last one; returns the number of Drive fetches it made."""
        self.tesseract = tesseract or self.tesseract
        self.hours += 1000  # any `drive_not_found` retry is due
        session = self.session = _StubSession(drive)
        config = ocr.OcrConfig(ladder=tuple(ladder), min_confidence=0.75)
        summary = ocr.run_ocr(
            self.conn, self.root, config=config, document_ids=[self.document_id],
            extractor=lambda page: self.layers.get(page.number + 1, ""), runner=self._runner,
            now=_at(self.hours), drive=session,
        )
        assert summary.errors == 0
        return session.asked

    def ask(self, ladder, drive, tesseract: str | None = None) -> list[int]:
        """One run; returns the pages it uploaded."""
        self.run(ladder, drive, tesseract)
        return self.session.asked_pages

    def page(self, number: int = 1) -> dict:
        return _pages(self.conn, self.document_id)[number - 1]

    def column(self, name: str) -> list:
        """One `page_ocr` column over every page, in page order."""
        return [page[name] for page in _pages(self.conn, self.document_id)]

    def document(self) -> tuple:
        return tuple(
            self.conn.execute(
                "SELECT ocr_text, ocr_source FROM document WHERE document_id = ?",
                (self.document_id,),
            ).fetchone()
        )


@pytest.fixture()
def bench(conn, tmp_path, monkeypatch):
    return _Bench(conn, tmp_path, monkeypatch)


def _drive_ladders() -> list[tuple[str, ...]]:
    """Every ladder with `drive` in it and `vision`, if any, after `drive`."""
    return [
        ladder
        for size in range(1, 5)
        for ladder in itertools.permutations(("local", "drive", "vision", "cloud"), size)
        if "drive" in ladder
        and ("vision" not in ladder or ladder.index("vision") > ladder.index("drive"))
    ]


def _before(ladder, first: str, second: str) -> bool:
    return first in ladder and second in ladder and ladder.index(first) < ladder.index(second)


def test_drive_ladders_covers_every_order():
    assert len(set(_drive_ladders())) == 30


@pytest.mark.parametrize("ladder", _drive_ladders(), ids="-".join)
def test_no_sequence_of_runs_repeats_drive_or_tesseract_work(bench, ladder):
    """Random tesseract and Drive states over several runs of a one-page document."""
    rng = random.Random("-".join(ladder))
    drive_states = (NO_SESSION, OFFLINE, MISSED, "drive_empty", "drive_convert_failed", DRIVE_TEXT)
    local_reachable = "local" in ladder and not _before(ladder, "vision", "local")
    for sequence in range(40):
        bench.add(f"sha-{sequence}", pages=1)
        steps = [
            (rng.choice(TESSERACT_MODES), rng.choice(drive_states)) for _ in range(4)
        ]
        answered = missed = resolved = False
        answered_without_tesseract = False
        environment_failure = False
        total = {1: 0}
        streak = {1: 0}  # reads since tesseract was last missing
        had_text = {1: False}
        for number, (tesseract, drive) in enumerate(steps, start=1):
            context = f"{ladder} {steps[:number]}"
            owed = answered_without_tesseract and local_reachable and tesseract != "missing"
            owed_pages = [page for page in (1,) if owed and total[page] == 0]
            bench.reads.clear()
            asked = bench.run(ladder, drive, tesseract)

            assert asked <= (0 if answered else 1), context
            if environment_failure and not (answered or missed or resolved):
                assert asked == (0 if drive == NO_SESSION else 1), context
            for page in (1,):
                reads = bench.reads.count(page)
                total[page] += reads
                streak[page] = 0 if tesseract == "missing" else streak[page] + reads
                if page in owed_pages:
                    assert reads == 1, context
                if asked and drive == MISSED:
                    missed = True
                if not _before(ladder, "cloud", "local"):
                    assert streak[page] <= (2 if missed else 1), context
                has_text = bool(bench.page(page)["text"])
                assert has_text or not had_text[page], context
                had_text[page] = has_text
            environment_failure = drive in (NO_SESSION, OFFLINE)
            if asked and drive in ANSWERS:
                answered = True
                answered_without_tesseract = tesseract == "missing"
            resolved = resolved or bool(asked and drive == DRIVE_TEXT)


ANSWER_LADDERS = [
    ("local", "drive", "vision"),
    ("drive", "local", "vision"),
    ("local", "drive"),
]


@pytest.mark.parametrize("answer", ANSWERS)
@pytest.mark.parametrize("ladder", ANSWER_LADDERS, ids="-".join)
def test_a_drive_answer_is_fetched_once_and_tesseract_still_gets_its_turn(bench, ladder, answer):
    bench.add()
    fetches = 0
    for _ in range(4):
        fetches += bench.run(ladder, answer, "missing")
        assert bench.page()["note"] == f"tesseract_missing;{answer}"
    assert (fetches, bench.reads) == (1, [])
    for _ in range(4):
        fetches += bench.run(ladder, answer, "weak")
        assert bench.reads == [1]  # the first run after the install reads it, no later one does
    assert fetches == 1
    assert (bench.page()["note"], bench.page()["text"]) == (answer, "weak")


@pytest.mark.parametrize("ladder", ANSWER_LADDERS, ids="-".join)
def test_an_answer_after_a_miss_is_kept(bench, ladder):
    bench.add()
    assert bench.run(ladder, MISSED, "missing") == 1
    fetches = sum(bench.run(ladder, "drive_empty") for _ in range(3))
    assert (fetches, bench.page()["note"]) == (1, "tesseract_missing;drive_empty")
    fetches = sum(bench.run(ladder, "drive_empty", "weak") for _ in range(3))
    assert (fetches, bench.reads) == (0, [1])


def test_an_answer_that_ends_a_hidden_miss_seeds_the_walk(bench):
    """The miss sits behind `tesseract_missing`, and the answer comes after the install."""
    ladder = ("drive", "local", "vision")
    bench.add()
    bench.run(ladder, MISSED, "missing")
    assert bench.page()["note"] == "tesseract_missing"
    assert bench.run(ladder, "drive_empty", "weak") == 1
    assert bench.page()["note"] == "drive_empty"
    assert sum(bench.run(ladder, "drive_empty") for _ in range(3)) == 0
    assert bench.reads == [1]


@pytest.mark.parametrize("tesseract", ["missing", "weak"])
def test_an_answer_after_an_environment_failure_is_final(bench, tesseract):
    ladder = ("local", "drive", "vision")
    bench.add()
    bench.run(ladder, OFFLINE, tesseract)
    assert sum(bench.run(ladder, "drive_empty") for _ in range(10)) == 1


def test_an_empty_local_read_does_not_hide_a_drive_outage(bench):
    bench.add()
    bench.run(("drive", "local"), OFFLINE, "empty")
    assert bench.page()["note"] == "drive_offline;tesseract_empty"
    assert bench.run(("drive", "local"), DRIVE_TEXT) == 1
    assert (bench.page()["status"], bench.page()["text"]) == ("ok", DRIVE_TEXT)


@pytest.mark.parametrize("drive", [NO_SESSION, OFFLINE])
@pytest.mark.parametrize("tesseract", ["empty", "weak"])
@pytest.mark.parametrize(
    "ladder",
    [("drive", "local"), ("drive", "local", "vision"), ("drive", "local", "cloud")],
    ids="-".join,
)
def test_a_page_is_read_once_while_drive_is_unavailable(bench, ladder, tesseract, drive):
    bench.add()
    for _ in range(10):
        bench.run(ladder, drive, tesseract)
    assert bench.reads == [1]
    assert (bench.page()["text"] or "") == ("weak" if tesseract == "weak" else "")


def test_a_page_read_during_an_outage_is_not_read_again_when_drive_answers(bench):
    bench.add()
    bench.run(("drive", "local"), OFFLINE, "weak")
    assert sum(bench.run(("drive", "local"), "drive_empty") for _ in range(5)) == 1
    assert bench.reads == [1]
    assert (bench.page()["note"], bench.page()["text"]) == ("drive_empty", "weak")


@pytest.mark.parametrize(
    "ladder", [("local", "drive", "vision"), ("drive", "local", "vision")], ids="-".join
)
def test_a_page_from_an_older_index_is_fetched_at_most_once_more(bench, ladder):
    document_id = bench.add()
    _add_page(bench.conn, document_id, 1, status="pending_vision", rung="vision",
              note="tesseract_missing")
    fetches = sum(bench.run(ladder, "drive_empty", "missing") for _ in range(4))
    fetches += sum(bench.run(ladder, "drive_empty", "weak") for _ in range(4))
    assert fetches <= 1


def test_one_page_s_answer_is_not_replayed_for_another_page(bench):
    ladder = ("local", "drive", "vision")
    document_id = bench.add(pages=2)
    _add_page(bench.conn, document_id, 1, status="pending_vision", rung="vision",
              note="drive_convert_failed")
    assert bench.ask(ladder, DRIVE_TEXT, "weak") == [2]
    assert (bench.page(1)["note"], bench.page(1)["text"]) == ("drive_convert_failed", None)
    assert (bench.page(2)["note"], bench.page(2)["text"]) == (None, DRIVE_TEXT)


@pytest.mark.parametrize(
    "note, parts",
    [
        (None, (None, None, None)),
        ("tesseract_missing", ("tesseract_missing", None, None)),
        ("tesseract_empty", (None, "tesseract_empty", None)),
        ("drive_empty", (None, None, "drive_empty")),
        ("drive_not_found", (None, None, "drive_not_found")),
        ("drive_offline", ("drive_offline", None, None)),
        ("rung_unavailable:cloud", ("rung_unavailable:cloud", None, None)),
        ("tesseract_missing;drive_too_long", ("tesseract_missing", None, "drive_too_long")),
        ("rung_unavailable:drive;render_failed", ("rung_unavailable:drive", "render_failed", None)),
        ("tesseract_empty;drive_empty", (None, "tesseract_empty", "drive_empty")),
        (
            "drive_quota;tesseract_below_text_layer;drive_convert_failed",
            ("drive_quota", "tesseract_below_text_layer", "drive_convert_failed"),
        ),
    ],
)
def test_note_parts_split_and_join(note, parts):
    assert ocr._split_note(note) == parts
    assert ocr._join_note(*parts) == note


def test_note_helpers_judge_the_reason_part():
    assert ocr._join_note("tesseract_missing", None, "drive_not_found") == "tesseract_missing"
    assert ocr._unavailable_rung("tesseract_missing;drive_empty") == "local"
    assert ocr._unavailable_rung("drive_offline;tesseract_empty") == "drive"
    assert ocr._unavailable_rung("rung_unavailable:cloud;drive_empty") == "cloud"
    assert ocr._unavailable_rung("tesseract_empty;drive_empty") is None
    assert ocr._is_drive_attempt("tesseract_missing;drive_empty") is True
    assert ocr._is_drive_attempt("tesseract_missing") is False
    for note, kept in (
        ("tesseract_missing;drive_empty", "tesseract_missing"),
        ("drive_convert_failed", None),
        ("drive_not_found", "drive_not_found"),
        ("drive_offline;tesseract_empty", "drive_offline;tesseract_empty"),
        (None, None),
    ):
        assert ocr.note_without_drive_answer(note) == kept


def test_a_rung_name_cannot_forge_a_drive_answer(bench):
    ladder = ocr.OcrConfig.from_mapping({"ladder": ["x;drive_empty", "drive"]}).ladder
    assert ladder == ("x_drive_empty", "drive")
    document_id = bench.add()
    bench.run(ladder[:1], NO_SESSION)
    assert bench.page()["note"] == "rung_unavailable:x_drive_empty"
    bench.conn.execute("DELETE FROM page_ocr WHERE document_id = ?", (document_id,))
    bench.run(ladder, OFFLINE)
    assert bench.run(ladder, DRIVE_TEXT) == 1


def test_a_merged_document_does_not_inherit_a_drive_answer(bench):
    """The merged PDF is a new file, which Drive was never asked about."""
    from filingcabinet import apply as apply_mod

    conn = bench.conn
    parts = []
    for name, note in (("a", "drive_convert_failed"), ("b", "drive_offline"),
                       ("c", "tesseract_missing;drive_empty")):
        document_id = _add_document(conn, f"sha-{name}", page_count=1)
        _add_occurrence(conn, document_id, f"{name}.pdf")
        _add_page(conn, document_id, 1, status="pending_vision", rung="vision", note=note)
        parts.append(types.SimpleNamespace(document_id=document_id, home_rel=f"{name}.pdf"))

    def merge(name, pair):
        target = bench.root / name
        target.write_bytes(f"merged {name}".encode())
        sha = hashlib.sha256(target.read_bytes()).hexdigest()
        return apply_mod._index_merge(
            conn, bench.root, 0, pair, target, name, sha, [(1, 1, 1), (2, 1, 1)], NOW
        )

    bench.page_count = 2
    bench.document_id = merge("m.pdf", parts[:2])
    assert [bench.page(n)["note"] for n in (1, 2)] == [None, "drive_offline"]
    fetches = [bench.run(("local", "drive", "vision"), DRIVE_TEXT, "weak") for _ in range(3)]
    assert fetches == [2, 0, 0]
    assert bench.column("text") == [DRIVE_TEXT, DRIVE_TEXT]

    bench.document_id = merge("n.pdf", [parts[2], parts[1]])
    assert bench.page(1)["note"] == "tesseract_missing"


# --- text submitted while a run is processing the document (issue #76) --------------------------

SUBMITTED = "Meter reading 41215, typed in by the agent."


class _HookedSession(_StubSession):
    """A stub session that calls ``during_fetch`` while Drive is being asked."""

    def __init__(self, reply: str, during_fetch):
        super().__init__(reply)
        self.during_fetch = during_fetch

    def fetch(self, occurrences):
        self.during_fetch()
        return super().fetch(occurrences)

    def fetch_page(self, pdf):
        if not self.asked:
            self.during_fetch()
        return super().fetch_page(pdf)


class _Race(_Bench):
    """A bench over a file database, with a second connection that submits during the work.

    The second connection never waits for a lock, so a submit fails at once if the run holds one.
    """

    def __init__(self, tmp_path, monkeypatch):
        conn = db.connect(tmp_path / "race.db")
        db.migrate(conn)
        super().__init__(conn, tmp_path, monkeypatch)
        self.other = db.connect(tmp_path / "race.db")
        self.other.execute("PRAGMA busy_timeout=0")
        self.attempts = 0
        self.refused = False

    def add(self, sha: str = "sha-race", pages: int = 1) -> int:
        document_id = super().add(sha, pages)
        self.conn.commit()  # an open transaction would lock the second connection out
        return document_id

    def submit(self, page: int = 1) -> None:
        ocr.submit_vision_text(self.other, self.document_id, page, SUBMITTED)

    def submit_once(self) -> None:
        """One attempt to submit page 1; a refusal by the lock is remembered for `settle`."""
        if self.attempts:
            return
        self.attempts += 1
        try:
            self.submit()
        except sqlite3.OperationalError as exc:
            assert "locked" in str(exc)
            self.refused = True

    def settle(self) -> None:
        """Repeat a refused submit, as the agent would."""
        assert self.attempts == 1
        if self.refused:
            self.submit()

    def race(self, ladder, drive=NO_SESSION, *, reading=None, fetching=None) -> ocr.OcrSummary:
        """One run; the hooks are called once each, at the first page read and Drive fetch."""
        self.hours += 1000
        self.session = _HookedSession(drive, fetching or (lambda: None))
        hooks = [reading] if reading else []

        def extractor(_page):
            if hooks:
                hooks.pop()()
            return "thin"

        summary = ocr.run_ocr(
            self.conn, self.root, config=ocr.OcrConfig(ladder=tuple(ladder), min_confidence=0.75),
            document_ids=[self.document_id], extractor=extractor, runner=self._runner,
            now=_at(self.hours), drive=self.session,
        )
        assert summary.errors == 0
        return summary

    def assert_submitted(self, page: int = 1) -> None:
        row = self.page(page)
        assert (row["text"], row["status"], row["ocr_source"]) == (SUBMITTED, "ok", "vision")
        text, source = self.document()
        assert SUBMITTED in text and source == "vision"


@pytest.fixture()
def race(tmp_path, monkeypatch):
    bench = _Race(tmp_path, monkeypatch)
    yield bench
    bench.other.close()
    bench.conn.close()


@pytest.mark.parametrize("earlier_run", [False, True], ids=["no row", "pending row"])
def test_text_submitted_while_a_page_is_read_is_kept(race, earlier_run):
    race.add()
    if earlier_run:
        race.race(("local", "vision"))
        assert race.page()["status"] == "pending_vision"
    summary = race.race(("local", "vision"), reading=race.submit)
    race.assert_submitted()
    assert race.document()[0] == SUBMITTED
    assert (summary.documents, summary.pages) == (1, 0)
    assert (summary.pending_vision, summary.degraded) == (0, 0)


@pytest.mark.parametrize("reply", [DRIVE_TEXT, "drive_empty", MISSED])
def test_text_submitted_during_the_drive_retry_is_kept(race, reply):
    ladder = ("local", "drive", "vision")
    race.tesseract = "weak"
    document_id = race.add()
    race.race(ladder, MISSED)
    assert race.page()["note"] == MISSED
    summary = race.race(ladder, reply, fetching=race.submit)
    assert race.session.asked == 1
    race.assert_submitted()
    assert race.page()["note"] is None
    assert summary.pages == 0
    # Drive was asked, so the lookup is recorded although its result was discarded.
    assert _lookup(race.conn, document_id) == ((2, _at(race.hours)) if reply == MISSED else None)


def test_drive_text_submitted_during_a_run_is_kept(race):
    document_id = race.add(pages=2)
    race.race(("local", "vision"))
    submitted = []

    def submit():
        result = ocr.submit_drive_text(race.other, document_id, DRIVE_TEXT)
        assert result["pages_marked"] == 2
        submitted.extend(_rows(race.other, document_id))

    summary = race.race(("local", "vision"), reading=submit)
    assert len(submitted) == 2
    assert _rows(race.conn, document_id) == submitted
    assert (race.page()["text"], race.page()["ocr_source"]) == (DRIVE_TEXT, "drive")
    assert DRIVE_TEXT in race.document()[0]
    assert summary.pages == 0


def test_a_submit_cannot_land_inside_the_roll_up(race):
    race.add()

    def trace(statement):
        if statement.lstrip().startswith("UPDATE document SET ocr_text"):
            race.submit_once()

    race.conn.set_trace_callback(trace)
    race.race(("local", "vision"))
    race.conn.set_trace_callback(None)
    race.settle()
    race.assert_submitted()


def test_a_submit_cannot_land_between_the_check_and_the_write(race, monkeypatch):
    race.add()
    original = ocr._keep_earlier_read

    def keep_earlier_read(conn, *args):
        if conn is race.conn:
            race.submit_once()
        return original(conn, *args)

    monkeypatch.setattr(ocr, "_keep_earlier_read", keep_earlier_read)
    race.race(("local", "vision"))
    race.settle()
    race.assert_submitted()


def test_a_vision_submit_is_not_overwritten_by_a_drive_submit(race, monkeypatch):
    document_id = race.add(pages=2)
    race.race(("local", "vision"))
    original = ocr._drive_target_pages

    def drive_target_pages(conn, wanted):
        targets = original(conn, wanted)
        race.submit_once()
        return targets

    monkeypatch.setattr(ocr, "_drive_target_pages", drive_target_pages)
    ocr.submit_drive_text(race.conn, document_id, DRIVE_TEXT)
    race.settle()
    race.assert_submitted()


@pytest.mark.parametrize("earlier_run", [False, True], ids=["first walk", "retry"])
def test_a_submitted_page_drops_only_its_own_drive_text(race, earlier_run):
    ladder = ("local", "drive", "vision")
    race.tesseract = "weak"
    document_id = race.add(pages=3)
    if earlier_run:
        for number in (1, 2, 3):
            _add_page(race.conn, document_id, number, status="pending_vision", rung="vision",
                      text="weak", confidence=0.2, ocr_source="local_tesseract", note=MISSED)
        race.conn.commit()
    texts = {number: f"{DRIVE_TEXT} Sheet {number}." for number in (1, 2, 3)}
    summary = race.race(ladder, texts, fetching=race.submit)
    race.assert_submitted()
    assert race.session.asked_pages == [1, 2, 3]
    assert race.column("text") == [SUBMITTED, texts[2], texts[3]]
    assert race.column("ocr_source") == ["vision", "drive_page", "drive_page"]
    assert (summary.pages, summary.ok) == (2, 2)
    assert race.document()[0] == "\n\n".join([SUBMITTED, texts[2], texts[3]])


# --- Drive text belongs to one page (issue #79) -------------------------------------------------

SHEETS = {number: f"Sheet {number}: {DRIVE_TEXT}" for number in (1, 2, 3)}


def test_a_mixed_document_stores_each_page_s_own_text(bench):
    bench.add(pages=2)
    bench.layers = {1: CLEAN_TEXT}
    assert bench.ask(("local", "drive", "vision"), SHEETS, "weak") == [2]
    assert bench.column("text") == [CLEAN_TEXT, SHEETS[2]]
    assert bench.column("ocr_source") == ["local_text", "drive_page"]
    assert bench.column("status") == ["ok", "ok"]
    assert bench.document() == (f"{CLEAN_TEXT}\n\n{SHEETS[2]}", "drive")


def test_every_page_that_reaches_drive_stores_its_own_text(bench):
    bench.add(pages=3)
    assert bench.ask(("local", "drive", "vision"), SHEETS, "weak") == [1, 2, 3]
    assert bench.column("text") == list(SHEETS.values())
    assert bench.document() == ("\n\n".join(SHEETS.values()), "drive")
    assert bench.ask(("local", "drive", "vision"), SHEETS, "weak") == []


def test_a_drive_answer_is_recorded_on_its_own_page_only(bench):
    ladder = ("local", "drive", "vision")
    bench.add(pages=3)
    replies = {1: SHEETS[1], 2: "drive_empty", 3: "drive_convert_failed"}
    assert bench.ask(ladder, replies, "weak") == [1, 2, 3]
    assert bench.column("note") == [None, "drive_empty", "drive_convert_failed"]
    assert bench.column("text") == [SHEETS[1], "weak", "weak"]
    assert bench.column("status") == ["ok", "pending_vision", "pending_vision"]
    assert bench.ask(ladder, SHEETS) == []


def test_an_outage_leaves_only_the_unanswered_pages_for_the_next_run(bench):
    ladder = ("local", "drive", "vision")
    bench.add(pages=3)
    assert bench.ask(ladder, {**SHEETS, 2: OFFLINE}, "weak") == [1, 2]
    assert bench.column("note") == [None, OFFLINE, OFFLINE]
    assert bench.ask(ladder, SHEETS) == [2, 3]
    assert bench.column("text") == list(SHEETS.values())


@pytest.mark.parametrize("ladder", _drive_ladders(), ids="-".join)
def test_no_sequence_of_runs_repeats_a_page_s_drive_or_tesseract_work(bench, ladder):
    """Random tesseract and per-page Drive states over several runs of a three-page document."""
    rng = random.Random("pages-" + "-".join(ladder))
    numbers = (1, 2, 3)
    replies = (OFFLINE, "drive_empty", "drive_convert_failed", DRIVE_TEXT)
    for sequence in range(40):
        bench.add(f"sha-{sequence}", pages=3)
        answers: dict[int, str] = {}
        streak = dict.fromkeys(numbers, 0)  # reads since tesseract was last missing
        had_text = dict.fromkeys(numbers, False)
        steps = []
        for _ in range(4):
            tesseract = rng.choice(TESSERACT_MODES)
            drive = {number: rng.choice(replies) for number in numbers}
            if rng.random() < 0.2:
                drive = NO_SESSION
            steps.append((tesseract, drive))
            context = f"{ladder} {steps}"
            expected = []
            for number in numbers:
                if drive == NO_SESSION or number in answers:
                    continue
                expected.append(number)
                if drive[number] == OFFLINE:
                    break
                answers[number] = drive[number]
            bench.reads.clear()
            assert bench.ask(ladder, drive, tesseract) == expected, context
            for number in numbers:
                reads = bench.reads.count(number)
                streak[number] = 0 if tesseract == "missing" else streak[number] + reads
                if not _before(ladder, "cloud", "local"):
                    assert streak[number] <= 1, context
                page = bench.page(number)
                assert bool(page["text"]) or not had_text[number], context
                had_text[number] = bool(page["text"])
                answer = answers.get(number)
                if answer == DRIVE_TEXT:
                    assert (page["text"], page["ocr_source"]) == (DRIVE_TEXT, "drive_page"), context
                else:
                    assert ocr._split_note(page["note"])[2] == answer, context


@pytest.mark.parametrize("first", [SHEETS[1], "drive_empty"], ids=["text", "empty"])
@pytest.mark.parametrize("tesseract", TESSERACT_MODES)
@pytest.mark.parametrize("ladder", _drive_ladders(), ids="-".join)
def test_old_misses_are_asked_once_per_page_across_an_outage(bench, ladder, tesseract, first):
    """Pages an older version recorded as not found, with every lookup of the document spent."""
    document_id = bench.add()
    bench.run(ladder, MISSED, tesseract)  # one page: the row an older version wrote for each
    for number in (2, 3):
        bench.conn.execute(
            "INSERT INTO page_ocr (document_id, page_number, text, confidence, rung, ocr_source, "
            "status, note, updated_at) SELECT document_id, ?, text, confidence, rung, ocr_source, "
            "status, note, updated_at FROM page_ocr WHERE document_id = ? AND page_number = 1",
            (number, document_id),
        )
    bench.conn.execute("UPDATE document SET page_count = 3")
    bench.conn.execute("UPDATE drive_lookup SET misses = 6")
    bench.page_count = 3
    spent = _lookup(bench.conn, document_id)

    assert bench.ask(ladder, {1: first, 2: OFFLINE}) == [1, 2]
    assert _lookup(bench.conn, document_id) == spent  # page 3 is still owed its turn
    assert bench.ask(ladder, {2: "drive_convert_failed", 3: SHEETS[3]}) == [2, 3]
    assert _lookup(bench.conn, document_id) is None
    for state in ("missing", "weak", "empty"):
        assert bench.ask(ladder, {}, state) == []
    assert bench.page(3)["text"] == SHEETS[3]
    assert ocr._split_note(bench.page(2)["note"])[2] == "drive_convert_failed"


def test_old_misses_stay_on_record_while_drive_cannot_be_asked(bench):
    document_id = bench.add(pages=2)
    for number in (1, 2):
        _add_page(bench.conn, document_id, number, status="exhausted", rung="drive", note=MISSED)
    bench.conn.execute("INSERT INTO drive_lookup VALUES (?, 6, ?)", (document_id, NOW))
    before = (_rows(bench.conn, document_id), _lookup(bench.conn, document_id))
    assert bench.ask(("local", "drive"), NO_SESSION, "weak") == []
    assert (_rows(bench.conn, document_id), _lookup(bench.conn, document_id)) == before


def test_a_page_that_cannot_be_extracted_fails_alone(bench, monkeypatch):
    def page_pdf(_document, index):
        if index == 0:
            raise RuntimeError("damaged page")
        return b"page"

    monkeypatch.setattr(ocr, "_page_pdf", page_pdf)
    bench.add(pages=2)
    assert bench.ask(("local", "drive", "vision"), SHEETS, "weak") == [2]
    assert bench.column("note") == ["drive_convert_failed", None]
    assert bench.column("text") == ["weak", SHEETS[2]]


def test_the_page_file_is_removed_after_each_page(bench, monkeypatch):
    seen = []

    def fetch_page(session, pdf):
        seen.append(pdf)
        assert [path.name for path in pdf.parent.iterdir()] == [pdf.name]
        assert bench.root not in pdf.parents
        return ocr.drive_mod.DriveText("  ", None)

    monkeypatch.setattr(_StubSession, "fetch_page", fetch_page)
    bench.add(pages=2)
    bench.run(("drive",), SHEETS)
    assert [pdf.name for pdf in seen] == ["page-1.pdf", "page-2.pdf"]
    assert not any(pdf.parent.exists() for pdf in seen)


def _old_mixed_document(bench) -> int:
    """Page 1 read locally, page 2 holding the whole document's text, as stored before #79."""
    document_id = bench.add(pages=2)
    _add_page(bench.conn, document_id, 1, status="ok", rung="local", text=CLEAN_TEXT,
              confidence=1.0, ocr_source="local_text")
    _add_page(bench.conn, document_id, 2, status="ok", rung="drive",
              text=f"{CLEAN_TEXT} {DRIVE_TEXT}", confidence=1.0, ocr_source="drive")
    return document_id


def test_an_old_mixed_document_is_not_fetched_again(bench):
    document_id = _old_mixed_document(bench)
    before = _rows(bench.conn, document_id)
    assert bench.ask(("local", "drive", "vision"), SHEETS, "weak") == []
    assert _rows(bench.conn, document_id) == before


def test_count_of_documents_that_mix_whole_document_drive_text(bench):
    conn = bench.conn
    assert ocr.count_mixed_drive_documents(conn) == 0

    def add(sha, *pages, missing=False):
        document_id = _add_document(conn, sha, page_count=len(pages))
        _add_occurrence(conn, document_id, f"{sha}.pdf", missing=missing)
        for number, (source, text) in enumerate(pages, start=1):
            _add_page(conn, document_id, number, status="ok", text=text, ocr_source=source)

    add("per-page", ("local_text", "a"), ("drive_page", "b"))
    add("single", ("drive", "a"))
    add("blank others", ("drive", "a"), ("drive", None), ("local_tesseract", " \r\n\t"))
    add("gone", ("local_text", "a"), ("drive", "b"), missing=True)
    add("no drive", ("local_text", "a"), ("vision", "b"))
    add("blank drive", ("local_text", "a"), ("vision", "b"), ("drive", " \n"))
    assert ocr.count_mixed_drive_documents(conn) == 0
    _old_mixed_document(bench)
    assert ocr.count_mixed_drive_documents(conn) == 1

    conn.execute("DROP TABLE page_ocr")
    assert ocr.count_mixed_drive_documents(conn) is None


def test_a_merge_keeps_what_a_part_s_drive_text_covers(bench):
    """A one-page part's Drive text is its page's own; a longer part's may be the whole part's."""
    from filingcabinet import apply as apply_mod

    conn = bench.conn
    parts = []
    for name, page_count in (("one", 1), ("two", 2), ("unknown", None)):
        document_id = _add_document(conn, f"sha-{name}", page_count=page_count)
        _add_occurrence(conn, document_id, f"{name}.pdf")
        for number in range(1, (page_count or 1) + 1):
            _add_page(conn, document_id, number, status="ok", rung="drive", confidence=1.0,
                      text=f"{name} {number}", ocr_source="drive" if number == 1 else "local_text")
        parts.append(types.SimpleNamespace(document_id=document_id, home_rel=f"{name}.pdf"))

    def merge(name, pair, runs):
        target = bench.root / name
        target.write_bytes(f"merged {name}".encode())
        sha = hashlib.sha256(target.read_bytes()).hexdigest()
        bench.document_id = apply_mod._index_merge(
            conn, bench.root, 0, pair, target, name, sha, runs, NOW
        )
        return bench.column("ocr_source")

    runs = [(1, 1, 1), (2, 1, 2)]
    assert merge("m.pdf", parts[:2], runs) == ["drive_page", "drive", "local_text"]
    assert bench.document()[1] == "drive"
    assert merge("n.pdf", [parts[2], parts[0]], [(1, 1, 1), (2, 1, 1)]) == ["drive", "drive_page"]


def test_submitted_drive_text_is_still_whole_document_text(bench):
    document_id = bench.add(pages=3)
    bench.layers = {1: CLEAN_TEXT}
    bench.run(("local", "vision"), NO_SESSION, "weak")
    result = ocr.submit_drive_text(bench.conn, document_id, DRIVE_TEXT)
    assert (result["text_page"], result["pages_marked"]) == (2, 2)
    assert bench.column("ocr_source") == ["local_text", "drive", "drive"]
    assert bench.column("text") == [CLEAN_TEXT, DRIVE_TEXT, "weak"]


@requires_pymupdf
def test_page_pdf_holds_exactly_the_wanted_page(tmp_path):
    import fitz

    lines = ["alpha first", "bravo second", "charlie third"]
    _write_pdf(tmp_path / "three.pdf", pages=3, lines=lines)
    with fitz.open(tmp_path / "three.pdf") as source:
        source.save(tmp_path / "owner.pdf", encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="owner")
    (tmp_path / "long.txt").write_text(
        "\n".join(f"line {number}" for number in range(200)), encoding="utf-8"
    )
    for name in ("three.pdf", "owner.pdf", "long.txt"):
        with fitz.open(tmp_path / name) as document:
            assert len(document) > 1
            for index, page in enumerate(document):
                with fitz.open("pdf", ocr._page_pdf(document, index)) as single:
                    assert len(single) == 1
                    assert single[0].get_text().split() == page.get_text().split()


@requires_pymupdf
def test_page_pdf_of_a_multi_page_tiff(tmp_path):
    import fitz

    Image = pytest.importorskip("PIL.Image")
    shades = (0, 255)
    frames = [Image.new("L", (40, 20), shade) for shade in shades]
    frames[0].save(tmp_path / "scan.tif", save_all=True, append_images=frames[1:])
    with fitz.open(tmp_path / "scan.tif") as document:
        assert len(document) == 2
        for index, shade in enumerate(shades):
            with fitz.open("pdf", ocr._page_pdf(document, index)) as single:
                assert len(single) == 1
                assert single[0].get_pixmap().pixel(5, 5) == (shade,) * 3
