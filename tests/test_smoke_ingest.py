"""End-to-end smoke: the real CLI, in a real subprocess, over a real tree.

This is the repeatable gating real-run for the phase-2 `ingest` verb (`SMOKE_CMD` in
`sdlc/PROFILE.md`): it invokes `python -m filingcabinet.cli` exactly as a scheduled run would,
rather than calling `cli.main` in-process like `tests/test_cli.py`. It walks the acceptance
criteria in order -- first index, no-op re-run, change, delete, restore -- and asserts the
document tree itself is untouched (`docs/Architecture.md` section 6).
"""

import contextlib
import hashlib
import json
import sqlite3
import subprocess
import sys

import pytest

PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<</Type/Catalog>>\nendobj\ntrailer\n"


def _run(db, *args):
    proc = subprocess.run(
        [sys.executable, "-m", "filingcabinet.cli", "--db", str(db), "--json", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def _tree_fingerprint(root):
    return {
        p.relative_to(root).as_posix(): (
            p.stat().st_size,
            p.stat().st_mtime_ns,
            hashlib.sha256(p.read_bytes()).hexdigest(),
        )
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_ingest_smoke_end_to_end(tmp_path):
    db = tmp_path / "fc.db"
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "invoice.pdf").write_bytes(PDF_BYTES)
    (root / "sub" / "invoice copy.pdf").write_bytes(PDF_BYTES)  # same bytes, second occurrence
    (root / "scan (1).png").write_bytes(b"PNGDATA-A")
    (root / "Report - conflicted copy 2024.pdf").write_bytes(b"conflicted")
    (root / "notes.txt").write_bytes(b"not a document")

    created = _run(db, "migrate", "--create")
    assert created["created"] is True
    assert _run(db, "status")["migrated"] is True

    fingerprint = _tree_fingerprint(root)

    first = _run(db, "ingest", "--root", str(root))
    assert (first["scanned"], first["new"], first["errors"]) == (4, 4, 0)  # notes.txt skipped

    second = _run(db, "ingest", "--root", str(root))
    assert (second["new"], second["changed"], second["missing"]) == (0, 0, 0)
    assert second["unchanged"] == 4

    (root / "scan (1).png").write_bytes(b"PNGDATA-B-longer")
    (root / "sub" / "invoice copy.pdf").unlink()
    third = _run(db, "ingest", "--root", str(root))
    assert (third["changed"], third["missing"]) == (1, 1)

    (root / "sub" / "invoice copy.pdf").write_bytes(PDF_BYTES)
    fourth = _run(db, "ingest", "--root", str(root))
    assert fourth["missing"] == 0
    assert fourth["unchanged"] == 3  # the returned file is un-missed, not re-reported missing

    after = _tree_fingerprint(root)
    del fingerprint["scan (1).png"], after["scan (1).png"]  # rewritten by the test itself
    del fingerprint["sub/invoice copy.pdf"], after["sub/invoice copy.pdf"]
    assert after == fingerprint  # ingest renamed, moved, or rewrote nothing


def test_ingest_inbox_smoke_end_to_end(tmp_path):
    root = tmp_path / "root"
    (root / "_inbox").mkdir(parents=True)
    (root / "filed.pdf").write_bytes(PDF_BYTES)
    (root / "deleted.pdf").write_bytes(b"deleted")
    config = tmp_path / "config.toml"
    config.write_text(
        '[paths]\nroot = "root"\ninbox = "root/_inbox"\ndata_dir = "data"\n', encoding="utf-8"
    )
    db = tmp_path / "data" / "filingcabinet.db"
    flags = ("--config", str(config))
    _run(db, *flags, "migrate", "--create")
    assert _run(db, *flags, "ingest")["new"] == 2

    (root / "deleted.pdf").unlink()  # a scoped run must not notice this
    (root / "_inbox" / "handoff.pdf").write_bytes(b"handoff")
    fingerprint = _tree_fingerprint(root)
    scoped = _run(db, *flags, "ingest", "--inbox")
    assert (scoped["scanned"], scoped["new"], scoped["missing"]) == (1, 1, 0)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        missing = conn.execute(
            "SELECT COUNT(*) FROM occurrence WHERE missing_since IS NOT NULL"
        ).fetchone()[0]
    assert missing == 0
    assert _run(db, *flags, "status")["inbox_documents"] == 1

    planned = _run(db, *flags, "propose", "--inbox", "--dry-run")
    assert [entry["current_path"] for entry in planned["entries"]] == ["_inbox/handoff.pdf"]
    assert _tree_fingerprint(root) == fingerprint
    assert _run(db, *flags, "ingest")["missing"] == 1


@pytest.mark.parametrize("flags", [(), ("--inbox",)], ids=["plain", "inbox"])
@pytest.mark.parametrize("rel", ["a\udcff.pdf", "b\udcff/plain.pdf"], ids=["file", "folder"])
def test_unstorable_name_smoke(tmp_path, rel, flags):
    """A real name that is not valid UTF-8 is counted, not fatal (#90)."""
    inbox = tmp_path / "root" / "_inbox"
    inbox.mkdir(parents=True)
    (inbox / "ordinary.pdf").write_bytes(PDF_BYTES)
    config = tmp_path / "config.toml"
    config.write_text('[paths]\nroot = "root"\ninbox = "root/_inbox"\n', encoding="utf-8")
    db = tmp_path / "fc.db"
    _run(db, "migrate", "--create")
    gone = inbox / "gone.pdf"
    gone.write_bytes(b"gone")
    _run(db, "--config", str(config), "ingest", *flags)
    gone.unlink()
    odd = inbox / rel
    try:
        odd.parent.mkdir(exist_ok=True)
        odd.write_bytes(b"odd")
    except (OSError, UnicodeEncodeError):
        pytest.skip("this filesystem cannot hold a name that is not valid UTF-8")
    (inbox / "zz.pdf").write_bytes(b"zz")

    fingerprint = _tree_fingerprint(tmp_path / "root")
    proc = subprocess.run(
        [sys.executable, "-m", "filingcabinet.cli", "--db", str(db), "--config", str(config),
         "--json", "ingest", *flags],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0 and "Traceback" not in proc.stderr, proc.stderr
    out = json.loads(proc.stdout)
    assert (out["scanned"], out["new"], out["errors"], out["missing"]) == (3, 1, 1, 1)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        assert conn.execute(
            "SELECT rel_path, missing_since IS NOT NULL FROM occurrence ORDER BY rel_path"
        ).fetchall() == [("_inbox/gone.pdf", 1), ("_inbox/ordinary.pdf", 0), ("_inbox/zz.pdf", 0)]
        assert conn.execute("SELECT COUNT(*) FROM document").fetchone()[0] == 3
    assert _tree_fingerprint(tmp_path / "root") == fingerprint


def test_unusable_inbox_smoke(tmp_path):
    """Each bad `[paths].inbox`: both flags refuse, `doctor` warns, `status` still answers."""
    (tmp_path / "root" / "_inbox").mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    db = tmp_path / "fc.db"
    config = tmp_path / "config.toml"
    _run(db, "migrate", "--create")
    excluded = 'inbox = "root/_inbox"\n[ingest]\nexclude = ["_inbox"]\n'
    for line, reason, warnings in (
        ("", "is not set", 0),
        ('inbox = "root/nope"\n', "does not exist", 1),
        ('inbox = "outside"\n', "outside the document root", 1),
        (excluded, "[ingest].exclude", 1),
    ):
        config.write_text(f'[paths]\nroot = "root"\n{line}', encoding="utf-8")
        flags = ("--db", str(db), "--config", str(config))
        for verb in ("ingest", "propose"):
            proc = subprocess.run(
                [sys.executable, "-m", "filingcabinet.cli", *flags, verb, "--inbox"],
                capture_output=True,
                text=True,
            )
            assert proc.returncode == 1 and "[paths].inbox" in proc.stderr
            assert reason in proc.stderr and "Traceback" not in proc.stderr
        assert len(_run(db, *flags[2:], "doctor")["inbox"]["warnings"]) == warnings
        assert _run(db, *flags[2:], "status")["inbox_documents"] is None
