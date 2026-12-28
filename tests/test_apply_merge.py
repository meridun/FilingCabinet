"""Applying and undoing a merge plan: the one place FilingCabinet creates or deletes a PDF.

Each test compares the whole tree by content, so a stray staging file or folder is a failure too.
"""

import hashlib
import json
import os

import pytest
from test_merge import make_pdf, page_texts

from filingcabinet import apply as apply_mod
from filingcabinet import db, dedup, ingest, merge, organize, search

pytestmark = pytest.mark.skipif(merge._fitz is None, reason="PyMuPDF not installed")

ARCHIVE = ingest.ARCHIVE_DIRNAME
A_TEXTS = ["alpha one", "alpha two", "alpha three"]
B_TEXTS = ["bravo one", "bravo two", "bravo three", "bravo four"]


class Corpus:
    def __init__(self, tmp_path):
        self.root = tmp_path / "root"
        make_pdf(self.root / "in/a.pdf", A_TEXTS)
        make_pdf(self.root / "in/b.pdf", B_TEXTS)
        make_pdf(self.root / "in/c.pdf", ["charlie one"])
        self.conn = db.connect(tmp_path / "index.db")
        db.migrate(self.conn)
        self.ingest()

    def ingest(self, **kwargs):
        return ingest.run_ingest(self.conn, self.root, **kwargs)

    def part(self, rel):
        return merge.resolve_part(self.conn, self.root, rel)

    def ocr(self, rel, texts):
        document_id = self.part(rel).document_id
        for number, text in enumerate(texts, start=1):
            self.conn.execute(
                "INSERT INTO page_ocr (document_id, page_number, text, confidence, rung, "
                "ocr_source, status, updated_at) "
                "VALUES (?, ?, ?, 1.0, 'local', 'local_text', 'ok', 'now')",
                (document_id, number, text),
            )
        from filingcabinet import ocr

        ocr.roll_up_document(self.conn, document_id)
        self.conn.commit()

    def plan(self, first="in/a.pdf", second="in/b.pdf", target="in/m.pdf", runs=None):
        parts = [self.part(first), self.part(second)]
        runs = runs or [(n, 1, part.page_count) for n, part in enumerate(parts, start=1)]
        return merge.build_merge_plan(
            self.conn, self.root, parts, runs, {"source": "filename", "detail": ""}, target
        )

    def apply(self, plan, **kwargs):
        return apply_mod.apply_plan(self.conn, plan, root=self.root, **kwargs)

    def undo(self, plan, **kwargs):
        return apply_mod.undo_plan(self.conn, plan["plan_id"], root=self.root, **kwargs)

    def tree(self):
        """Every path under the root; a file maps to its sha256, a folder to None."""
        return {
            path.relative_to(self.root).as_posix(): (
                hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
            )
            for path in self.root.rglob("*")
        }

    def rows(self):
        return {
            table: [tuple(row) for row in self.conn.execute(f"SELECT * FROM {table}")]
            for table in ("merge_log", "merge_part", "move_log", "document", "occurrence")
        }

    def live(self):
        return {
            row["rel_path"]
            for row in self.conn.execute(
                "SELECT rel_path FROM occurrence WHERE missing_since IS NULL"
            )
        }

    def found(self, query):
        return [hit.rel_path for hit in search.find(self.conn, query)]


@pytest.fixture()
def corpus(tmp_path):
    corpus = Corpus(tmp_path)
    yield corpus
    corpus.conn.close()


def statuses(outcomes):
    return [outcome.status for outcome in outcomes]


def refused(corpus, plan, match, *, verb="apply"):
    """The verb skips with a reason and changes no file and no row."""
    tree, rows = corpus.tree(), corpus.rows()
    outcomes, summary = getattr(corpus, verb)(plan)
    assert statuses(outcomes) == ["skipped"]
    assert match in outcomes[0].reason
    assert summary.skipped == 1
    assert (corpus.tree(), corpus.rows()) == (tree, rows)


# --- apply ---------------------------------------------------------------------------------


def test_three_and_four_pages_become_one_seven_page_pdf(corpus):
    before = corpus.tree()
    plan = corpus.plan()
    outcomes, summary = corpus.apply(plan)
    assert statuses(outcomes) == ["merged", "archived", "archived"]
    assert (summary.merged, summary.archived, summary.skipped) == (1, 2, 0)
    assert page_texts(corpus.root / "in/m.pdf") == A_TEXTS + B_TEXTS
    archive = f"{ARCHIVE}/{plan['plan_id']}"
    after = corpus.tree()
    assert after[f"{archive}/1_a.pdf"] == before["in/a.pdf"]
    assert after[f"{archive}/2_b.pdf"] == before["in/b.pdf"]
    assert "in/a.pdf" not in after and "in/b.pdf" not in after
    superseded = {
        tuple(row)
        for row in corpus.conn.execute(
            "SELECT d.sha256, s.superseded_by FROM superseded s JOIN document d USING (document_id)"
        )
    }
    assert superseded == {
        (before["in/a.pdf"], after["in/m.pdf"]),
        (before["in/b.pdf"], after["in/m.pdf"]),
    }
    assert corpus.live() == {"in/m.pdf", "in/c.pdf"}


def test_a_flipped_order_and_an_explicit_order(corpus):
    corpus.apply(corpus.plan("in/b.pdf", "in/a.pdf", "flip.pdf"))
    assert page_texts(corpus.root / "flip.pdf") == B_TEXTS + A_TEXTS


def test_an_explicit_interleaved_order(corpus):
    runs = [(1, 1, 1), (2, 4, 4), (1, 2, 2), (2, 3, 2), (1, 3, 3), (2, 1, 1)]
    corpus.apply(corpus.plan(runs=runs))
    a, b = A_TEXTS, B_TEXTS
    assert page_texts(corpus.root / "in/m.pdf") == [a[0], b[3], a[1], b[2], b[1], a[2], b[0]]


def test_page_text_is_carried_to_the_right_pages(corpus):
    corpus.ocr("in/a.pdf", ["ocr a1", "ocr a2", "ocr a3"])
    corpus.ocr("in/b.pdf", ["ocr b1", "ocr b2", "ocr b3", "ocr b4"])
    corpus.apply(corpus.plan(runs=[(2, 4, 1), (1, 1, 3)]))
    texts = [
        row["text"]
        for row in corpus.conn.execute(
            "SELECT p.text FROM page_ocr p JOIN occurrence o USING (document_id) "
            "WHERE o.rel_path = 'in/m.pdf' ORDER BY p.page_number"
        )
    ]
    assert texts == [
        "ocr b4", "ocr b3", "ocr b2", "ocr b1", "ocr a1", "ocr a2", "ocr a3"
    ]
    assert corpus.found("a2") == ["in/m.pdf"]


def _same_size_and_mtime(corpus, _plan):
    path = corpus.root / "in/a.pdf"
    stat = path.stat()
    data = bytearray(path.read_bytes())
    data[-1] ^= 1
    path.write_bytes(bytes(data))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))


def _entry_set(**values):
    return lambda _corpus, plan: plan["entries"][0].update(values)


@pytest.mark.parametrize(
    ("change", "match"),
    [
        (lambda c, _p: make_pdf(c.root / "in/a.pdf", ["new", "pages"]), "changed since the plan"),
        (_same_size_and_mtime, "content changed"),
        (_entry_set(expected_pages=8), "page count"),
        (_entry_set(page_runs=[[1, 1, 3], [2, 1, 3]]), "left out"),
        (lambda c, _p: (c.root / "in/m.pdf").write_bytes(b"mine"), "already exists"),
        (_entry_set(target_path="../out.pdf"), "outside the document root"),
        (_entry_set(target_path="in/a.txt"), ".pdf"),
        (_entry_set(target_path="in/c.pdf:s.pdf"), "':'"),
        (_entry_set(target_path=f"{ARCHIVE}/x.pdf"), "archive"),
        (_entry_set(target_path=f"{ARCHIVE}./x.pdf"), "archive"),  # Windows drops the dot
        (_entry_set(target_path="in/\ud800.pdf"), "not valid text"),
        (lambda _c, p: p["entries"][0]["parts"][0].update(current_mtime=10**400), "out of range"),
    ],
)
def test_apply_refuses_and_changes_nothing(corpus, change, match):
    plan = corpus.plan()
    change(corpus, plan)
    refused(corpus, plan, match)


def test_a_part_path_outside_the_root_is_refused(corpus, tmp_path):
    plan = corpus.plan()
    plan["entries"][0]["parts"][0]["current_path"] = "../a.pdf"
    refused(corpus, plan, "outside the document root")


@pytest.mark.parametrize(
    "plan_id", ["merge-x", "../../x", "merge-20260101T000000Z-abcdef/..", "plan-1", ""]
)
def test_a_malformed_plan_id_is_an_unusable_plan(corpus, tmp_path, plan_id):
    plan = {**corpus.plan(), "plan_id": plan_id}
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    tree = corpus.tree()
    with pytest.raises(apply_mod.PlanError, match="plan_id"):
        apply_mod.read_plan(path)
    with pytest.raises(apply_mod.PlanError, match="plan_id"):
        corpus.apply(plan)
    assert corpus.tree() == tree


def test_an_unknown_kind_is_an_unusable_plan(corpus, tmp_path):
    path = tmp_path / "plan.json"
    path.write_text(json.dumps({**corpus.plan(), "kind": "shred"}), encoding="utf-8")
    with pytest.raises(apply_mod.PlanError, match="shred"):
        apply_mod.read_plan(path)


def test_one_plan_is_applied_once(corpus):
    plan = corpus.plan()
    corpus.apply(plan)
    refused(corpus, plan, "already applied")
    corpus.undo(plan)
    refused(corpus, plan, "undone - re-run `propose-merge`")


def test_a_part_of_a_standing_merge_cannot_be_merged_again(corpus):
    later = corpus.plan("in/a.pdf", "in/c.pdf", "in/n.pdf")
    first = corpus.plan()
    corpus.apply(first)
    # The part is put back by hand, so only the merge log can tell.
    archived = corpus.root / ARCHIVE / first["plan_id"] / "1_a.pdf"
    (corpus.root / "in/a.pdf").write_bytes(archived.read_bytes())
    os.utime(corpus.root / "in/a.pdf", ns=(archived.stat().st_atime_ns, archived.stat().st_mtime_ns))
    corpus.ingest()
    refused(corpus, later, first["plan_id"])


def test_an_index_without_the_merge_tables_names_migrate(corpus):
    plan = corpus.plan()
    corpus.conn.executescript(
        "DROP VIEW merge_hidden; DROP VIEW superseded; DROP TABLE merge_part; DROP TABLE merge_log"
    )
    with pytest.raises(apply_mod.PlanError, match="migrate"):
        corpus.apply(plan)
    assert corpus.undo({"plan_id": "plan-none"})[0] == []


@pytest.mark.parametrize("failing", [1, 2, 3])
def test_a_failed_rename_puts_everything_back(corpus, monkeypatch, failing):
    plan = corpus.plan()
    tree, rows = corpus.tree(), corpus.rows()
    real, calls = apply_mod._move, []

    def flaky(src, dest):
        calls.append(dest)
        if len(calls) == failing:
            raise PermissionError(13, "locked")
        real(src, dest)

    monkeypatch.setattr(apply_mod, "_move", flaky)
    outcomes, summary = corpus.apply(plan)
    assert statuses(outcomes) == ["skipped"] and summary.errors == 1
    assert "locked" in outcomes[0].reason
    assert (corpus.tree(), corpus.rows()) == (tree, rows)


def test_a_failed_index_update_puts_everything_back(corpus, monkeypatch):
    plan = corpus.plan()
    tree, rows = corpus.tree(), corpus.rows()

    def broken(*_args, **_kwargs):
        raise OSError("disk went away")

    monkeypatch.setattr(ingest, "upsert_file", broken)
    outcomes, _summary = corpus.apply(plan)
    assert statuses(outcomes) == ["skipped"]
    assert (corpus.tree(), corpus.rows()) == (tree, rows)


def _move_c_under(corpus, plan_id):
    """An ordinary move whose hand-edited plan carries a merge's plan_id."""
    entry = {
        "document_id": corpus.part("in/c.pdf").document_id, "status": "move",
        "current_path": "in/c.pdf", "target_path": "filed/c.pdf",
    }
    outcomes, _summary = corpus.apply(
        {"plan_version": organize.PLAN_VERSION, "plan_id": plan_id, "entries": [entry]}
    )
    assert statuses(outcomes) == ["moved"]


def test_a_failed_merge_keeps_the_log_row_of_a_move_sharing_its_plan_id(corpus, monkeypatch):
    before = corpus.tree()
    plan = corpus.plan()
    _move_c_under(corpus, plan["plan_id"])
    rows = corpus.rows()

    def broken(*_args, **_kwargs):
        raise OSError("disk went away")

    monkeypatch.setattr(ingest, "upsert_file", broken)
    assert statuses(corpus.apply(plan)[0]) == ["skipped"]
    assert corpus.rows() == rows
    assert statuses(corpus.undo(plan)[0]) == ["reversed"]
    assert {path for path in corpus.tree() if path != "filed"} == set(before)


def test_undoing_a_merge_keeps_a_move_sharing_its_plan_id_reversible(corpus):
    before = corpus.tree()
    plan = corpus.plan()
    corpus.apply(plan)
    _move_c_under(corpus, plan["plan_id"])
    assert statuses(corpus.undo(plan)[0]) == ["reversed", "reversed", "removed"]
    standing = corpus.conn.execute("SELECT to_path FROM move_log WHERE undone_at IS NULL")
    assert [row["to_path"] for row in standing] == ["filed/c.pdf"]
    assert statuses(corpus.undo(plan)[0]) == ["reversed"]
    assert {path for path in corpus.tree() if path != "filed"} == set(before)


def test_a_dry_run_writes_nothing(corpus):
    plan = corpus.plan()
    tree, rows = corpus.tree(), corpus.rows()
    outcomes, summary = corpus.apply(plan, dry_run=True)
    assert statuses(outcomes) == ["merged", "archived", "archived"] and summary.dry_run
    assert (corpus.tree(), corpus.rows()) == (tree, rows)
    corpus.apply(plan)
    tree, rows = corpus.tree(), corpus.rows()
    outcomes, _summary = corpus.undo(plan, dry_run=True)
    assert statuses(outcomes) == ["reversed", "reversed", "removed"]
    assert (corpus.tree(), corpus.rows()) == (tree, rows)


def test_an_ordinary_move_may_not_touch_the_archive(corpus):
    plan = corpus.plan()
    corpus.apply(plan)
    archived = f"{ARCHIVE}/{plan['plan_id']}/1_a.pdf"
    entries = [
        {"document_id": 1, "status": "move", "current_path": source, "target_path": target}
        for source, target in ((archived, "x.pdf"), ("in/c.pdf", f"{ARCHIVE}/c.pdf"))
    ]
    tree = corpus.tree()
    outcomes, _summary = corpus.apply(
        {"plan_version": organize.PLAN_VERSION, "plan_id": "plan-x", "entries": entries}
    )
    assert statuses(outcomes) == ["skipped", "skipped"]
    assert all("archive" in outcome.reason for outcome in outcomes)
    assert corpus.tree() == tree


# --- a later ingest and dedup --------------------------------------------------------------


@pytest.mark.parametrize("excludes", [None, ("nothing",)])
def test_a_later_ingest_reports_nothing_missing_or_new(corpus, excludes):
    corpus.apply(corpus.plan())
    summary = corpus.ingest(excludes=excludes)
    assert (summary.missing, summary.new, summary.changed) == (0, 0, 0)


@pytest.mark.skipif(not dedup.phash_available(), reason="the [dedup] extra is not installed")
def test_the_parts_are_not_duplicates_of_the_merged_file(tmp_path):
    corpus = Corpus(tmp_path)
    try:
        _draw_distinct_pages(corpus)
        # Hash the parts while they are live: a retired part is never hashed afterwards.
        assert dedup.run_report(corpus.conn, corpus.root).hashed_documents == 3
        corpus.apply(corpus.plan())
        corpus.ingest()
        report = dedup.run_report(corpus.conn, corpus.root)
        assert report.phash_available is True
        assert (report.near, report.subset, report.exact_groups) == (0, 0, 0)
    finally:
        corpus.conn.close()


def _draw_distinct_pages(corpus):
    """Pages that look different: the invisible text layer renders as blank paper."""
    import pymupdf

    corners = [(x, y) for x in (0, 100) for y in (0, 100)]
    shapes = [[c] for c in corners] + [[corners[0], corners[3]], [corners[1], corners[2]],
                                       corners[:3], corners[1:]]
    for rel, own in (("in/a.pdf", shapes[:3]), ("in/b.pdf", shapes[3:7]), ("in/c.pdf", shapes[7:])):
        with pymupdf.open() as doc:
            for squares in own:
                page = doc.new_page(width=200, height=200)
                for x, y in squares:
                    page.draw_rect(pymupdf.Rect(x, y, x + 90, y + 90), fill=(0, 0, 0))
            doc.save(corpus.root / rel)
    corpus.ingest()


# --- undo ----------------------------------------------------------------------------------


def test_undo_restores_files_index_and_log(corpus):
    before = corpus.tree()
    plan = corpus.plan()
    corpus.apply(plan)
    outcomes, summary = corpus.undo(plan)
    assert statuses(outcomes) == ["reversed", "reversed", "removed"]
    assert (summary.reversed, summary.removed) == (2, 1)
    assert corpus.tree() == before
    assert corpus.live() == {"in/a.pdf", "in/b.pdf", "in/c.pdf"}
    for table in ("merge_log", "move_log"):
        assert corpus.conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE undone_at IS NULL"
        ).fetchone()[0] == 0
    summary = corpus.ingest()
    assert (summary.missing, summary.new, summary.changed) == (0, 0, 0)
    assert corpus.undo(plan)[0] == []


def test_undo_leaves_a_merged_file_that_changed(corpus):
    plan = corpus.plan()
    corpus.apply(plan)
    with (corpus.root / "in/m.pdf").open("ab") as stream:
        stream.write(b"% annotated")
    refused(corpus, plan, "changed since", verb="undo")


def test_undo_asks_for_a_later_move_to_be_undone_first(corpus):
    plan = corpus.plan()
    corpus.apply(plan)
    os.rename(corpus.root / "in/m.pdf", corpus.root / "filed.pdf")
    corpus.ingest()
    refused(corpus, plan, "filed.pdf", verb="undo")


def test_undo_restores_the_parts_when_the_merged_file_is_already_gone(corpus):
    before = corpus.tree()
    plan = corpus.plan()
    corpus.apply(plan)
    (corpus.root / "in/m.pdf").unlink()
    outcomes, _summary = corpus.undo(plan)
    assert statuses(outcomes) == ["reversed", "reversed", "ignored"]
    assert "already gone" in outcomes[-1].reason
    assert corpus.tree() == before


def test_undo_names_where_a_lost_original_should_be(corpus):
    plan = corpus.plan()
    corpus.apply(plan)
    archived = f"{ARCHIVE}/{plan['plan_id']}/1_a.pdf"
    (corpus.root / archived).unlink()
    refused(corpus, plan, archived, verb="undo")


def test_undo_does_not_overwrite_an_occupied_original_path(corpus):
    plan = corpus.plan()
    corpus.apply(plan)
    make_pdf(corpus.root / "in/b.pdf", ["someone else's"])
    refused(corpus, plan, "occupied", verb="undo")


class Crash(BaseException):
    """Stands in for the process dying: nothing in `apply` may catch it."""


def _crash_on_move(monkeypatch, at):
    real, calls = apply_mod._move, []

    def dying(src, dest):
        calls.append(dest)
        if len(calls) == at:
            raise Crash
        real(src, dest)

    monkeypatch.setattr(apply_mod, "_move", dying)
    return lambda: monkeypatch.setattr(apply_mod, "_move", real)


@pytest.mark.parametrize("at", [1, 2, 3])
def test_undo_recovers_an_interrupted_apply(corpus, monkeypatch, at):
    before = corpus.tree()
    plan = corpus.plan()
    revive = _crash_on_move(monkeypatch, at)
    with pytest.raises(Crash):
        corpus.apply(plan)
    revive()
    refused(corpus, plan, f"undo {plan['plan_id']}")
    corpus.undo(plan)
    assert corpus.tree() == before
    assert corpus.live() == {"in/a.pdf", "in/b.pdf", "in/c.pdf"}
    # The merged document never got a row: `merge_hidden` must not turn that into a NULL.
    corpus.ocr("in/a.pdf", ["alpha words"])
    assert corpus.found("alpha") == ["in/a.pdf"]


def test_undo_recovers_an_interrupted_apply_after_a_part_was_edited(corpus, monkeypatch):
    plan = corpus.plan()
    revive = _crash_on_move(monkeypatch, 3)  # part 1 is archived, part 2 never moved
    with pytest.raises(Crash):
        corpus.apply(plan)
    revive()
    make_pdf(corpus.root / "in/b.pdf", ["edited"])
    outcomes, _summary = corpus.undo(plan)
    assert statuses(outcomes) == ["reversed", "reversed", "removed"]
    assert page_texts(corpus.root / "in/a.pdf") == A_TEXTS
    assert page_texts(corpus.root / "in/b.pdf") == ["edited"]
    corpus.plan()  # both parts are free to be proposed again


def test_undo_recovers_an_interrupted_undo(corpus, monkeypatch):
    before = corpus.tree()
    plan = corpus.plan()
    corpus.apply(plan)
    revive = _crash_on_move(monkeypatch, 2)
    with pytest.raises(Crash):
        corpus.undo(plan)
    revive()
    corpus.undo(plan)
    assert corpus.tree() == before
    assert corpus.live() == {"in/a.pdf", "in/b.pdf", "in/c.pdf"}


def test_a_failed_undo_returns_the_parts_to_the_archive(corpus, monkeypatch):
    plan = corpus.plan()
    corpus.apply(plan)
    tree, rows = corpus.tree(), corpus.rows()
    real, calls = apply_mod._move, []

    def flaky(src, dest):
        calls.append(dest)
        if len(calls) == 2:
            raise PermissionError(13, "locked")
        real(src, dest)

    monkeypatch.setattr(apply_mod, "_move", flaky)
    outcomes, summary = corpus.undo(plan)
    assert statuses(outcomes) == ["skipped"] and summary.errors == 1
    assert (corpus.tree(), corpus.rows()) == (tree, rows)


# --- after undo, and chained merges --------------------------------------------------------


def test_after_undo_search_and_dedup_forget_the_merged_file(corpus, monkeypatch):
    monkeypatch.setattr(dedup, "phash_available", lambda: True)
    corpus.ocr("in/a.pdf", ["alpha words"])
    ids = [corpus.part(rel).document_id for rel in ("in/a.pdf", "in/b.pdf")]
    plan = corpus.plan()
    corpus.apply(plan)
    assert corpus.found("alpha") == ["in/m.pdf"]
    hashes = [f"{0xFF << (8 * n):016x}" for n in range(7)]
    pages = {ids[0]: hashes[:3], ids[1]: hashes[3:], corpus.part("in/m.pdf").document_id: hashes}
    corpus.conn.executemany(
        "INSERT INTO page_hash (document_id, page_no, phash, algo, computed_at) "
        "VALUES (?, ?, ?, ?, 'now')",
        [(doc, n, h, dedup.PHASH_ALGO) for doc, own in pages.items() for n, h in enumerate(own)],
    )
    corpus.conn.commit()
    assert set(dedup._page_hashes_by_document(corpus.conn)) == {max(pages)}
    corpus.undo(plan)
    assert corpus.found("alpha") == ["in/a.pdf"]
    assert set(dedup._page_hashes_by_document(corpus.conn)) == set(ids)
    corpus.apply(corpus.plan())
    assert corpus.found("alpha") == ["in/m.pdf"]


def _chain(corpus):
    first = corpus.plan(target="in/m1.pdf")
    corpus.apply(first)
    return first, corpus.plan("in/m1.pdf", "in/c.pdf", "in/m2.pdf")


def test_chained_merges_are_undone_newest_first(corpus):
    before = corpus.tree()
    first, second = _chain(corpus)
    corpus.apply(second)
    refused(corpus, first, second["plan_id"], verb="undo")
    corpus.undo(second)
    corpus.undo(first)
    assert corpus.tree() == before
    assert corpus.live() == {"in/a.pdf", "in/b.pdf", "in/c.pdf"}


def test_an_interrupted_later_merge_also_blocks_the_undo(corpus, monkeypatch):
    first, second = _chain(corpus)
    revive = _crash_on_move(monkeypatch, 3)
    with pytest.raises(Crash):
        corpus.apply(second)
    revive()
    refused(corpus, first, second["plan_id"], verb="undo")
