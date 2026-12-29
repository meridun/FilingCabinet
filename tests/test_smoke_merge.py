"""End-to-end smoke for merging two partial scans (#49): every step is the real CLI.

ingest, propose-merge, apply, export, locate, find, undo, over synthetic PDFs in ``tmp_path``. The
document tree must not change until `apply`.
"""

import json
import os
import sqlite3
import subprocess
import sys

import pytest
from test_merge import make_pdf, page_texts

from filingcabinet import merge
from filingcabinet.ingest import ARCHIVE_DIRNAME

pytestmark = pytest.mark.skipif(merge._fitz is None, reason="PyMuPDF not installed")


class Cabinet:
    def __init__(self, base):
        self.base, self.root, self.plans = base, base / "docs", base / "plans"
        make_pdf(self.root / "scans/one.pdf", ["alpha one", "alpha two", "alpha three"])
        make_pdf(self.root / "scans/two.pdf", ["bravo one", "bravo two", "bravo three", "bravo 4"])
        os.utime(self.root / "scans/one.pdf", (1000, 1000))
        os.utime(self.root / "scans/two.pdf", (2000, 2000))
        (self.root / "scans/photo.png").write_bytes(b"image")
        self.config = base / "config.toml"
        self.configure()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("FC_")}
        self.run("migrate", "--create")
        self.run("ingest")

    def configure(self, extra=""):
        self.config.write_text(
            f"[paths]\nroot = '{self.root}'\ndata_dir = '{self.base / 'data'}'\n"
            f"plan_dir = '{self.plans}'\n{extra}", encoding="utf-8")

    def cli(self, *args, as_json=True):
        return subprocess.run(
            [sys.executable, "-m", "filingcabinet.cli", "--config", str(self.config),
             *(["--json"] if as_json else []), *map(str, args)],
            capture_output=True, text=True, env=self.env)

    def run(self, *args):
        proc = self.cli(*args)
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)

    def tree(self):
        return {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for path in self.root.rglob("*") if path.is_file()
        }


@pytest.fixture()
def cabinet(tmp_path):
    return Cabinet(tmp_path)


def test_merge_end_to_end(cabinet):
    before = cabinet.tree()
    cabinet.run("ocr", "run")
    proposal = cabinet.run("propose-merge", "scans/two.pdf", "scans/one.pdf")
    entry = proposal["entry"]
    assert [part["current_path"] for part in entry["parts"]] == ["scans/one.pdf", "scans/two.pdf"]
    assert entry["order_evidence"]["source"] == "scan_time"
    assert (entry["expected_pages"], entry["target_path"]) == (7, "scans/one_merged.pdf")
    assert cabinet.tree() == before

    applied = cabinet.run("apply", proposal["plan"])
    assert (applied["merged"], applied["archived"]) == (1, 2)
    assert len(page_texts(cabinet.root / "scans/one_merged.pdf")) == 7
    summary = cabinet.run("ingest")
    assert (summary["missing"], summary["new"]) == (0, 0)

    out = cabinet.base / "manifest.json"
    cabinet.run("export", "--out", out)
    documents = {d["sha256"]: d for d in json.loads(out.read_text("utf-8"))["documents"]}
    part = entry["parts"][0]["sha256"]
    merged = documents[part]["superseded_by"]
    assert documents[merged]["occurrences"] == [
        {"rel_path": "scans/one_merged.pdf", "missing_since": None}
    ]
    assert documents[merged]["doc_type"] is None
    archived = f"{ARCHIVE_DIRNAME}/{proposal['plan_id']}/1_one.pdf"
    assert documents[part]["moves"][-1]["to_path"] == archived
    assert cabinet.run("locate", part)["results"][0]["superseded_by"] == merged
    assert merged in cabinet.cli("locate", part, as_json=False).stdout
    assert [hit["sha256"] for hit in cabinet.run("find", "alpha")["hits"]] == [merged]

    undone = cabinet.run("undo", proposal["plan_id"])
    assert (undone["reversed"], undone["removed"]) == (2, 1)
    assert cabinet.tree() == before
    assert [hit["sha256"] for hit in cabinet.run("find", "alpha")["hits"]] == [part]


def test_a_changed_file_stops_apply_and_undo(cabinet):
    plan = cabinet.run("propose-merge", "scans/one.pdf", "scans/two.pdf")
    second = cabinet.root / "scans/two.pdf"
    original = second.read_bytes()
    second.write_bytes(original[:-1] + b" ")  # same size and mtime, other bytes
    os.utime(second, (2000, 2000))
    before = cabinet.tree()
    refused = cabinet.run("apply", plan["plan"])
    assert (refused["merged"], refused["skipped"]) == (0, 1)
    assert "content changed" in refused["entries"][0]["reason"]
    assert cabinet.tree() == before

    second.write_bytes(original)
    os.utime(second, (2000, 2000))
    assert cabinet.run("apply", plan["plan"])["merged"] == 1
    with (cabinet.root / "scans/one_merged.pdf").open("ab") as stream:
        stream.write(b"annotated")
    before = cabinet.tree()
    refused = cabinet.run("undo", plan["plan_id"])
    assert (refused["reversed"], refused["removed"], refused["skipped"]) == (0, 0, 1)
    assert "changed since the merge" in refused["entries"][0]["reason"]
    assert cabinet.tree() == before


def test_flip_pages_and_dry_run(cabinet):
    flipped = cabinet.run("propose-merge", "scans/one.pdf", "scans/two.pdf", "--flip")["entry"]
    assert [part["current_path"] for part in flipped["parts"]] == [
        "scans/two.pdf", "scans/one.pdf"
    ]
    assert flipped["order_evidence"]["flipped"] is True
    assert flipped["target_path"] == "scans/two_merged.pdf"
    explicit = cabinet.run(
        "propose-merge", "scans/two.pdf", "scans/one.pdf", "--pages", "B1,A4-1,B2-3",
        "--to", "joined/all.pdf", "--dry-run",
    )
    assert explicit["plan"] is None
    entry = explicit["entry"]
    # A and B are the files as typed, whatever order the evidence would have given.
    assert [part["current_path"] for part in entry["parts"]] == ["scans/two.pdf", "scans/one.pdf"]
    assert entry["page_runs"] == [[2, 1, 1], [1, 4, 1], [2, 2, 3]]
    assert entry["order_evidence"]["explicit"] is True
    assert entry["target_path"] == "joined/all.pdf"
    assert len(list(cabinet.plans.glob("*.json"))) == 1


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("scans/photo.png",), "only PDF"),
        (("scans/one.pdf",), "two different documents"),
        (("scans/two.pdf", "--to", ".x/a.pdf"), "'.x'"),
        (("scans/two.pdf", "--to", "private/a.pdf"), "'private'"),
        (("scans/two.pdf", "--to", "a.pdf:s.pdf"), "':'"),
        (("scans/two.pdf", "--to", "scans/one.pdf"), "already exists"),
        (("scans/two.pdf", "--to", "../a.pdf"), "outside the document root"),
        (("scans/two.pdf", "--pages", "A1-3"), "left out"),
    ],
)
def test_propose_merge_refuses_and_writes_nothing(cabinet, args, message):
    cabinet.configure("[ingest]\nexclude = ['.*', 'private']\n")
    before = cabinet.tree()
    proc = cabinet.cli("propose-merge", "scans/one.pdf", *args)
    assert proc.returncode == 1
    assert message in proc.stderr and "Traceback" not in proc.stderr
    assert cabinet.tree() == before and not cabinet.plans.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="alternate data streams exist only on NTFS")
def test_the_plan_may_not_be_a_stream_on_the_root(cabinet):
    proc = cabinet.cli(
        "propose-merge", "scans/one.pdf", "scans/two.pdf", "--out", f"{cabinet.root}:plan.json"
    )
    assert proc.returncode == 1 and "inside the document root" in proc.stderr
    assert not os.path.exists(f"{cabinet.root}:plan.json")


def test_a_stream_on_an_unreadable_folder_is_undetermined(cabinet, unc_alias, deny_listing):
    held = cabinet.base / "held"
    held.mkdir()
    (held / "note.txt").write_bytes(b"x")
    parts = ("propose-merge", "scans/one.pdf", "scans/two.pdf")
    proven = cabinet.cli(*parts, "--out", f"{unc_alias(cabinet.root)}:plan.json")
    assert proven.returncode == 1 and "is inside the document root" in proven.stderr

    deny_listing(held)
    before = cabinet.tree()
    proc = cabinet.cli(*parts, "--out", f"{unc_alias(held)}:plan.json")
    assert proc.returncode == 1
    assert "containment could not be determined" in proc.stderr
    assert "spell both paths as local paths" in proc.stderr
    assert "is inside the document root" not in proc.stderr
    assert not os.path.exists(f"{held}:plan.json") and cabinet.tree() == before
    # Spelled locally it is allowed; a real write would meet the denial itself.
    assert cabinet.run(*parts, "--out", f"{held}:plan.json", "--dry-run")["plan"] is None


def test_an_inbox_inside_the_archive_is_refused(cabinet):
    (cabinet.root / ARCHIVE_DIRNAME).mkdir()
    text = cabinet.config.read_text("utf-8")
    cabinet.config.write_text(
        text + f"inbox = '{cabinet.root / ARCHIVE_DIRNAME}'\n[ingest]\nexclude = ['nothing']\n",
        encoding="utf-8",
    )
    proc = cabinet.cli("ingest", "--inbox")
    assert proc.returncode == 1 and "is excluded from ingest" in proc.stderr


def _move_plan(cabinet, plan_id):
    """An ordinary move of the photo, in a plan edited to carry a merge's plan_id."""
    stat = (cabinet.root / "scans/photo.png").stat()
    plan = cabinet.base / "move.json"
    connection = sqlite3.connect(cabinet.base / "data/filingcabinet.db")
    try:
        (document_id,) = connection.execute(
            "SELECT document_id FROM occurrence WHERE rel_path = 'scans/photo.png'").fetchone()
    finally:
        connection.close()
    plan.write_text(json.dumps({
        "plan_version": 3, "kind": "move", "plan_id": plan_id, "root": str(cabinet.root),
        "entries": [{
            "document_id": document_id, "status": "move", "current_path": "scans/photo.png",
            "target_path": "filed/photo.png", "current_mtime": stat.st_mtime,
            "current_size": stat.st_size,
        }],
    }), encoding="utf-8")
    return plan


def test_a_move_sharing_a_merge_plan_id_stays_reversible(cabinet):
    before = cabinet.tree()
    proposal = cabinet.run("propose-merge", "scans/one.pdf", "scans/two.pdf")
    plan_id = proposal["plan_id"]
    assert cabinet.run("apply", proposal["plan"])["merged"] == 1
    assert cabinet.run("apply", _move_plan(cabinet, plan_id))["moved"] == 1

    first = cabinet.run("undo", plan_id)
    assert (first["reversed"], first["removed"]) == (2, 1)
    assert (cabinet.root / "filed/photo.png").exists()
    assert cabinet.run("undo", plan_id)["reversed"] == 1
    assert cabinet.tree() == before


def test_a_dotted_spelling_of_the_archive_is_refused(cabinet):
    before = cabinet.tree()
    proc = cabinet.cli(
        "propose-merge", "scans/one.pdf", "scans/two.pdf", "--to", f"{ARCHIVE_DIRNAME}./z.pdf"
    )
    assert proc.returncode == 1 and "inside the merge archive" in proc.stderr
    assert cabinet.tree() == before and not cabinet.plans.exists()
