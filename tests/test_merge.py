"""Unit tests for the read-only half of a merge: naming the parts, their order, the page runs.

Every PDF is synthesized under ``tmp_path``; no document lands in the repo.
"""

import re

import pytest

from filingcabinet import db, ingest, merge

requires_pymupdf = pytest.mark.skipif(merge._fitz is None, reason="PyMuPDF not installed")
pytestmark = requires_pymupdf

NOW = "2026-01-01T00:00:00+00:00"


def make_pdf(path, texts, *, image=False, **save):
    """A PDF with one page per text, in an invisible text layer as a scanner's OCR writes it."""
    import pymupdf

    path.parent.mkdir(parents=True, exist_ok=True)
    with pymupdf.open() as doc:
        for number, text in enumerate(texts):
            page = doc.new_page(width=200, height=200)
            if image:
                pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 8, 8))
                pixmap.clear_with(20 + number)
                page.insert_image(page.rect, stream=pixmap.tobytes("jpeg"))
            page.insert_text((20, 50), text, render_mode=3)
        doc.save(path, **save)
    return path


def page_texts(source):
    import pymupdf

    opened = (
        pymupdf.open(stream=source, filetype="pdf")
        if isinstance(source, bytes)
        else pymupdf.open(source)
    )
    with opened as doc:
        return [page.get_text().strip() for page in doc]


@pytest.fixture()
def corpus(tmp_path):
    root = tmp_path / "root"
    make_pdf(root / "in/a.pdf", ["a1", "a2", "a3"], image=True)
    make_pdf(root / "in/b.pdf", ["b1", "b2", "b3", "b4"], image=True)
    conn = db.connect(":memory:")
    db.migrate(conn)
    ingest.run_ingest(conn, root)
    yield conn, root
    conn.close()


def _pair(conn, root):
    return merge.resolve_part(conn, root, "in/a.pdf"), merge.resolve_part(conn, root, "in/b.pdf")


def _ocr(conn, part, texts):
    for number, text in enumerate(texts, start=1):
        conn.execute(
            "INSERT INTO page_ocr (document_id, page_number, text, confidence, status, "
            "updated_at) VALUES (?, ?, ?, 1.0, 'ok', ?)",
            (part.document_id, number, text, NOW),
        )
    conn.commit()


def test_resolve_part_by_path_and_by_hash(corpus):
    conn, root = corpus
    by_path = merge.resolve_part(conn, root, "in/a.pdf")
    assert (by_path.rel_path, by_path.page_count) == ("in/a.pdf", 3)
    assert merge.resolve_part(conn, root, by_path.sha256.upper()) == by_path
    assert merge.resolve_part(conn, root, str(root / "in/a.pdf")) == by_path


def test_resolve_part_refuses_a_non_pdf(corpus):
    conn, root = corpus
    (root / "in/photo.png").write_bytes(b"\x89PNG not really")
    (root / "in/fake.pdf").write_bytes(b"not a pdf at all")
    ingest.run_ingest(conn, root)
    with pytest.raises(merge.MergeError, match="only PDF"):
        merge.resolve_part(conn, root, "in/photo.png")
    with pytest.raises(merge.MergeError, match="cannot be read as a PDF"):
        merge.resolve_part(conn, root, "in/fake.pdf")


@pytest.mark.parametrize("passwords", [{"user_pw": "u", "owner_pw": "o"}, {"owner_pw": "o"}])
def test_resolve_part_refuses_an_encrypted_pdf(corpus, passwords):
    import pymupdf

    conn, root = corpus
    make_pdf(root / "in/locked.pdf", ["x"], encryption=pymupdf.PDF_ENCRYPT_AES_256, **passwords)
    ingest.run_ingest(conn, root)
    with pytest.raises(merge.MergeError, match="encrypted"):
        merge.resolve_part(conn, root, "in/locked.pdf")


@pytest.mark.parametrize("value", ["in/none.pdf", "../a.pdf", "f" * 64])
def test_resolve_part_refuses_what_the_index_does_not_hold(corpus, value):
    conn, root = corpus
    with pytest.raises(merge.MergeError, match="not in the index"):
        merge.resolve_part(conn, root, value)


def test_resolve_part_refuses_a_path_outside_the_root(corpus, tmp_path):
    conn, root = corpus
    with pytest.raises(merge.MergeError, match="outside the document root"):
        merge.resolve_part(conn, root, str(tmp_path / "elsewhere.pdf"))


def test_a_hash_with_several_copies_asks_for_a_path(corpus):
    conn, root = corpus
    (root / "in/a-copy.pdf").write_bytes((root / "in/a.pdf").read_bytes())
    ingest.run_ingest(conn, root)
    part = merge.resolve_part(conn, root, "in/a.pdf")
    with pytest.raises(merge.MergeError, match=r"in/a-copy\.pdf, in/a\.pdf"):
        merge.resolve_part(conn, root, part.sha256)


def test_resolve_part_refuses_a_file_changed_since_ingest(corpus):
    conn, root = corpus
    make_pdf(root / "in/a.pdf", ["other"])
    with pytest.raises(merge.MergeError, match="changed since"):
        merge.resolve_part(conn, root, "in/a.pdf")


def test_printed_page_numbers_decide_the_order_first(corpus):
    conn, root = corpus
    a, b = _pair(conn, root)
    _ocr(conn, a, ["Page 5 of 7", "page 6", "none"])
    _ocr(conn, b, ["Page 1 of 7", "page 4"])
    order, evidence = merge.propose_order(conn, a, b)
    assert order == [b, a]
    assert evidence["source"] == "printed_pages"


def test_overlapping_page_numbers_fall_through_to_scan_time(corpus):
    from dataclasses import replace

    conn, root = corpus
    a, b = _pair(conn, root)
    _ocr(conn, a, ["page 1", "page 3"])
    _ocr(conn, b, ["page 2"])
    order, evidence = merge.propose_order(conn, replace(a, mtime=200.0), replace(b, mtime=100.0))
    assert [part.rel_path for part in order] == ["in/b.pdf", "in/a.pdf"]
    assert evidence["source"] == "scan_time"


def test_equal_scan_times_fall_through_to_the_filename(corpus):
    from dataclasses import replace

    conn, root = corpus
    a, b = _pair(conn, root)
    order, evidence = merge.propose_order(conn, replace(b, mtime=1.0), replace(a, mtime=1.0))
    assert [part.rel_path for part in order] == ["in/a.pdf", "in/b.pdf"]
    assert evidence["source"] == "filename"


def test_parse_pages(corpus):
    a, b = _pair(*corpus)
    assert merge.parse_pages("A1-3,B1-4", a, b) == [(1, 1, 3), (2, 1, 4)]
    assert merge.parse_pages("b4-1, a1 ,A2-3", a, b) == [(2, 4, 1), (1, 1, 1), (1, 2, 3)]


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("A1-3,B1-3", "page 4"),
        ("A1-3,A3,B1-4", "more than once"),
        ("A1-4,B1-4", "out of range"),
        ("A0-3,B1-4", "out of range"),
        ("C1-3", "cannot read"),
        ("", "cannot read"),
    ],
)
def test_parse_pages_refuses(corpus, spec, message):
    a, b = _pair(*corpus)
    with pytest.raises(merge.MergeError, match=message):
        merge.parse_pages(spec, a, b)


@pytest.mark.parametrize(
    "runs",
    [None, [], [[1, 1]], [[1, 1, 3], [3, 1, 4]], [[1, True, 3], [2, 1, 4]], [["1", 1, 3]],
     [[1, 1, 10**12]], [[1, 1.0, 3], [2, 1, 4]]],
)
def test_check_runs_refuses_untrusted_shapes(runs):
    with pytest.raises(merge.MergeError):
        merge.check_runs(runs, [3, 4])


def test_concatenate_keeps_text_and_image_streams_in_the_given_order(corpus):
    import pymupdf

    _conn, root = corpus
    parts = [(root / "in/a.pdf").read_bytes(), (root / "in/b.pdf").read_bytes()]

    def images(data):
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            return [doc.xref_stream_raw(page.get_images()[0][0]) for page in doc]

    merged = merge.concatenate(parts, [(2, 4, 3), (1, 1, 3), (2, 1, 2)])
    assert page_texts(merged) == ["b4", "b3", "a1", "a2", "a3", "b1", "b2"]
    a, b = images(parts[0]), images(parts[1])
    assert images(merged) == [b[3], b[2], *a, b[0], b[1]]


def test_build_merge_plan_records_the_proposal(corpus):
    conn, root = corpus
    a, b = _pair(conn, root)
    order, evidence = merge.propose_order(conn, a, b)
    plan = merge.build_merge_plan(
        conn, root, order, [(1, 1, 3), (2, 1, 4)], evidence, "in/m.pdf"
    )
    assert (plan["plan_version"], plan["kind"]) == (3, "merge")
    assert re.fullmatch(r"merge-\d{8}T\d{6}Z-[0-9a-f]{6}", plan["plan_id"])
    (entry,) = plan["entries"]
    assert {part["sha256"] for part in entry["parts"]} == {a.sha256, b.sha256}
    assert entry["expected_pages"] == 7
    assert entry["page_runs"] == [[1, 1, 3], [2, 1, 4]]
    assert entry["order_evidence"]["source"] == evidence["source"]
    assert (entry["order_evidence"]["flipped"], entry["order_evidence"]["explicit"]) == (
        False, False
    )
    assert entry["target_path"] == "in/m.pdf"


def test_the_plan_notes_bookmarks_and_other_copies(corpus):
    import pymupdf

    conn, root = corpus
    with pymupdf.open(root / "in/a.pdf") as doc:
        doc.set_toc([[1, "start", 1]])
        doc.save(root / "in/marked.pdf")
    (root / "in/b-copy.pdf").write_bytes((root / "in/b.pdf").read_bytes())
    ingest.run_ingest(conn, root)
    parts = [merge.resolve_part(conn, root, name) for name in ("in/marked.pdf", "in/b.pdf")]
    plan = merge.build_merge_plan(
        conn, root, parts, [(1, 1, 3), (2, 1, 4)], {"source": "filename", "detail": ""}, "m.pdf"
    )
    notes = "\n".join(plan["entries"][0]["notes"])
    assert "bookmarks" in notes
    assert "in/b-copy.pdf" in notes


def test_without_pymupdf_the_error_names_the_extra(corpus, monkeypatch):
    monkeypatch.setattr(merge, "_fitz", None)
    with pytest.raises(merge.MergeError, match=r"\[dedup\]"):
        merge.resolve_part(*corpus, "in/a.pdf")
