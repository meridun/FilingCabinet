"""End-to-end smoke: the real `export` verb over an index with real moves in it.

The repeatable gating real-run for issue #39, the sibling of ``tests/test_smoke_apply.py``: every
step is ``python -m filingcabinet.cli`` in a subprocess. ``tests/test_export.py`` seeds its moves
by SQL; here they come from `ingest`, `ocr submit`, `classify`, `propose`, `apply` and `undo`, so
the manifest is checked against what those verbs really store. The documents are plain bytes, so
no OCR toolchain is needed. Every manifest is written under ``tmp_path``.
"""

import hashlib
import json
import os
import string
import subprocess
import sys

import pytest

OCR_TEXT = "synthetic smoke text about widgets"
TAG = "smoke-unapproved-tag"


class Cabinet:
    def __init__(self, base):
        self.base = base
        self.root = base / "docs"
        self.db = base / "data" / "filingcabinet.db"
        self.config = base / "config.toml"
        self.out = base / "exports" / "manifest.json"
        (self.root / "inbox").mkdir(parents=True)
        (base / "data").mkdir()
        self.write_config(self.root)
        (base / "taxonomy.toml").write_text(
            'version = 1\ndoc_types = ["invoice"]\n', encoding="utf-8")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("FC_")}

    def write_config(self, root):
        self.config.write_text(
            f"[paths]\nroot = '{root}'\ndata_dir = '{self.base / 'data'}'\n"
            f"plan_dir = '{self.base / 'plans'}'\n", encoding="utf-8")

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "filingcabinet.cli", "--config", str(self.config), "--json",
             *map(str, args)],
            capture_output=True, text=True, env=self.env)

    def run(self, *args):
        proc = self.cli(*args)
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)

    def export(self, *args):
        payload = self.run("export", "--out", self.out, *args)
        manifest = json.loads(self.out.read_text(encoding="utf-8"))
        documents = manifest["documents"]
        assert payload == {
            "out": str(self.out.resolve()),
            "documents": len(documents),
            "occurrences": sum(len(d["occurrences"]) for d in documents),
            "moves": sum(len(d["moves"]) for d in documents),
        }
        return manifest

    def refused(self, out, *args):
        proc = self.cli("export", "--out", out, *args)
        assert proc.returncode != 0 and proc.stdout == ""
        assert proc.stderr.startswith("error: "), proc.stderr
        return proc.stderr

    def tree(self):
        return {p.relative_to(self.root).as_posix(): p.read_bytes()
                for p in self.root.rglob("*") if p.is_file()}


@pytest.fixture()
def cabinet(tmp_path):
    fc = Cabinet(tmp_path)
    (fc.root / "inbox" / "scan-1.pdf").write_bytes(b"synthetic one")
    (fc.root / "inbox" / "scan-2.pdf").write_bytes(b"synthetic two")
    fc.run("migrate", "--create")
    assert fc.run("ingest")["new"] == 2
    return fc


def test_export_smoke_follows_real_moves(cabinet):
    fc = cabinet
    sha = hashlib.sha256(b"synthetic one").hexdigest()
    text = fc.base / "text.txt"
    text.write_text(OCR_TEXT, encoding="utf-8")
    fc.run("ocr", "submit", "--sha256", sha, "--page", 1, "--text-file", text)

    first = fc.export()
    assert list(first) == ["manifest_version", "generated_at", "root", "since", "documents"]
    assert first["manifest_version"] == 1 and first["since"] is None
    assert first["root"] == str(fc.root.resolve())
    assert len(first["documents"]) == 2
    assert OCR_TEXT not in fc.out.read_text(encoding="utf-8")
    texts = {d["sha256"]: d["ocr_text"] for d in fc.export("--include-text")["documents"]}
    assert texts[sha].strip() == OCR_TEXT

    proposed = {e["current_path"]: e for e in fc.run("propose")["entries"]}
    document_id = proposed["inbox/scan-1.pdf"]["document_id"]
    fc.run("classify", "--document", document_id, "--party", "Northwind", "--doc-type",
           "invoice", "--doc-date", "2026-02-03", "--folder", "Filed", "--tag", TAG)
    # An unapproved verdict is not metadata: neither its fields nor its tags are exported.
    unapproved = fc.export()
    assert all(d["party"] is None for d in unapproved["documents"])
    assert TAG not in fc.out.read_text(encoding="utf-8")

    plan = fc.run("propose")
    assert fc.run("apply", plan["plan"])["moved"] == 1
    tree = fc.tree()
    moved = fc.export("--since", unapproved["generated_at"])
    assert moved["since"] == unapproved["generated_at"]
    (document,) = moved["documents"]  # the untouched document is filtered out
    assert document["sha256"] == sha
    assert (document["party"], document["doc_type"], document["doc_date"]) == (
        "Northwind", "invoice", "2026-02-03")
    (occurrence,) = document["occurrences"]
    assert occurrence["missing_since"] is None and occurrence["rel_path"] in tree
    (move,) = document["moves"]
    assert (move["plan_id"], move["from_path"], move["to_path"], move["undone_at"]) == (
        plan["plan_id"], "inbox/scan-1.pdf", occurrence["rel_path"], None)
    assert TAG not in fc.out.read_text(encoding="utf-8")
    assert fc.tree() == tree  # export moved nothing

    assert fc.run("undo", plan["plan_id"])["reversed"] == 1
    (undone,) = fc.export("--since", moved["generated_at"])["documents"]
    assert undone["moves"][0]["undone_at"] is not None
    assert [o["rel_path"] for o in undone["occurrences"]] == ["inbox/scan-1.pdf"]


def test_export_smoke_refusals_change_nothing(cabinet):
    fc = cabinet
    tree, config, database = fc.tree(), fc.config.read_bytes(), fc.db.read_bytes()
    token = fc.base / "data" / "drive_token.json"
    token.write_text('{"refresh_token": "synthetic"}', encoding="utf-8")
    for force in ((), ("--force",)):
        assert "inside the document root" in fc.refused(fc.root / "m.json", *force)
        assert "index database" in fc.refused(fc.db, *force)
        assert "index database" in fc.refused(f"{fc.db}-wal", *force)
        assert "config file" in fc.refused(fc.config, *force)
        assert "not a regular file" in fc.refused(fc.base / "data", *force)
    assert "--force" in fc.refused(token)
    assert token.read_text(encoding="utf-8") == '{"refresh_token": "synthetic"}'
    assert "UTC offset" in fc.refused(fc.out, "--since", "2026-06-01")
    assert not fc.out.parent.exists()
    assert (fc.tree(), fc.config.read_bytes(), fc.db.read_bytes()) == (tree, config, database)


def test_export_smoke_works_with_the_root_offline(cabinet):
    fc = cabinet
    fc.root.rename(fc.base / "offline")
    assert len(fc.export()["documents"]) == 2
    assert "inside the document root" in fc.refused(fc.root / "m.json", "--force")
    assert not fc.root.exists()


@pytest.mark.skipif(os.name != "nt", reason="drive letters are Windows-only")
def test_export_smoke_works_with_the_root_on_an_absent_drive(cabinet):
    fc = cabinet
    letter = next((c for c in reversed(string.ascii_uppercase) if not os.path.exists(f"{c}:\\")),
                  None)
    if letter is None:
        pytest.skip("no unused drive letter")
    fc.write_config(f"{letter}:\\Documents")
    assert fc.export()["root"] == f"{letter}:\\Documents"
    assert "inside the document root" in fc.refused(f"{letter}:\\Documents\\m.json", "--force")
