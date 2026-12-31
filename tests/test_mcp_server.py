"""Phase 7 unit tests: the MCP tool functions (docs/Architecture.md section 7).

These exercise the tool functions directly, not the wire protocol, so the whole file runs with
the optional ``mcp`` SDK absent - which is itself one of the acceptance criteria. The other
invariant under test is section 6: the ``apply`` tool moves nothing without a plan file that
already exists and was built for this root.

Fixtures are synthesized under ``tmp_path``; nothing lands in the repo (section 9).
"""

import hashlib
import json
import subprocess
import sys
import types

import pytest

from filingcabinet import cli, mcp_server


def _corpus(tmp_path):
    """A migrated index plus a one-document root, and the paths the tools need."""
    root = tmp_path / "root"
    root.mkdir()
    (root / "scan-001.pdf").write_bytes(b"%PDF-1.4 northwind invoice")
    db_path = tmp_path / "index.db"
    assert cli.main(["--db", str(db_path), "--json", "migrate", "--create"]) == 0
    return root, db_path


def _plans(tmp_path):
    plan_dir = tmp_path / "plans"  # deliberately outside the document root
    plan_dir.mkdir()
    return plan_dir


def test_status_matches_cli_json(tmp_path, capsys):
    _root, db_path = _corpus(tmp_path)
    capsys.readouterr()

    assert cli.main(["--db", str(db_path), "--json", "status"]) == 0
    from_cli = json.loads(capsys.readouterr().out)

    assert mcp_server.status(db=str(db_path)) == from_cli


def test_ingest_then_find_round_trip(tmp_path):
    root, db_path = _corpus(tmp_path)

    ingested = mcp_server.ingest(root=str(root), db=str(db_path))
    assert ingested["new"] == 1

    hits = mcp_server.find("northwind", db=str(db_path))
    assert hits["count"] == 0  # nothing OCRed yet: a report, not a failure
    assert hits["hits"] == []


def test_missing_database_raises_tool_error(tmp_path):
    with pytest.raises(mcp_server.ToolError) as excinfo:
        mcp_server.status(db=str(tmp_path / "nope.db"))
    assert "no database" in str(excinfo.value)


def test_propose_dry_run_writes_no_plan(tmp_path):
    root, db_path = _corpus(tmp_path)
    plan_dir = _plans(tmp_path)
    mcp_server.ingest(root=str(root), db=str(db_path))

    result = mcp_server.propose(
        root=str(root), plan_dir=str(plan_dir), dry_run=True, db=str(db_path)
    )

    assert result["plan"] is None
    assert result["dry_run"] is True
    assert list(plan_dir.iterdir()) == []


def test_propose_rejects_mutually_exclusive_targets(tmp_path):
    root, db_path = _corpus(tmp_path)
    plan_dir = _plans(tmp_path)

    with pytest.raises(mcp_server.ToolError):
        mcp_server.propose(
            root=str(root),
            plan_dir=str(plan_dir),
            out=str(plan_dir / "p.json"),
            db=str(db_path),
        )


def test_propose_then_apply_then_undo_round_trip(tmp_path):
    root, db_path = _corpus(tmp_path)
    plan_dir = _plans(tmp_path)
    mcp_server.ingest(root=str(root), db=str(db_path))

    # An agent verdict is what makes an entry movable; `classify` is a CLI verb by design
    # (not one of this issue's seven tools), so the test uses the CLI for it.
    assert cli.main([
        "--db", str(db_path), "--json", "classify", "--document", "1",
        "--party", "Northwind", "--doc-type", "invoice", "--doc-date", "2026-02-03",
        "--folder", "Suppliers/Northwind",
    ]) == 0

    planned = mcp_server.propose(root=str(root), plan_dir=str(plan_dir), db=str(db_path))
    assert planned["move"] == 1
    plan_path = planned["plan"]
    assert plan_path is not None

    applied = mcp_server.apply(plan_path, root=str(root), db=str(db_path))
    assert applied["moved"] == 1
    assert not (root / "scan-001.pdf").exists()

    undone = mcp_server.undo(planned["plan_id"], root=str(root), db=str(db_path))
    assert undone["reversed"] == 1
    assert (root / "scan-001.pdf").exists()


def test_apply_requires_a_plan(tmp_path):
    """No plan, no move - the section 6 invariant, enforced at the wrapper's own signature."""
    root, db_path = _corpus(tmp_path)
    mcp_server.ingest(root=str(root), db=str(db_path))
    before = sorted(p.name for p in root.iterdir())

    with pytest.raises(TypeError):
        mcp_server.apply(root=str(root), db=str(db_path))  # `plan` has no default

    with pytest.raises(mcp_server.ToolError):
        mcp_server.apply(str(tmp_path / "absent.json"), root=str(root), db=str(db_path))

    assert sorted(p.name for p in root.iterdir()) == before


def test_apply_rejects_a_plan_built_for_another_root(tmp_path):
    root, db_path = _corpus(tmp_path)
    plan_dir = _plans(tmp_path)
    mcp_server.ingest(root=str(root), db=str(db_path))
    planned = mcp_server.propose(root=str(root), plan_dir=str(plan_dir), db=str(db_path))

    other_root = tmp_path / "elsewhere"
    other_root.mkdir()
    with pytest.raises(mcp_server.ToolError) as excinfo:
        mcp_server.apply(planned["plan"], root=str(other_root), db=str(db_path))
    assert "retarget" in str(excinfo.value)


def test_dupes_report_on_empty_index(tmp_path):
    root, db_path = _corpus(tmp_path)

    report = mcp_server.dupes(root=str(root), db=str(db_path))

    assert report["exact_groups"] == 0
    assert report["near"] == 0
    assert report["subset"] == 0


def test_module_imports_without_mcp_sdk():
    """The optional-dependency AC: importing the wrapper must not pull in the `mcp` package."""
    code = (
        "import sys; import filingcabinet.mcp_server as m; "
        "assert not [n for n in sys.modules if n == 'mcp' or n.startswith('mcp.')], "
        "'mcp imported at module scope'; "
        "assert m.TOOL_NAMES"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, proc.stderr


def test_flags_helper_shapes():
    assert mcp_server._flags(root=None) == []
    assert mcp_server._flags(dry_run=True) == ["--dry-run"]
    assert mcp_server._flags(dry_run=False) == []
    assert mcp_server._flags(max_distance=3) == ["--max-distance", "3"]


def test_ingest_and_propose_take_the_inbox_scope(tmp_path):
    root, db_path = _corpus(tmp_path)
    (root / "_inbox").mkdir()
    (root / "_inbox" / "new.pdf").write_bytes(b"%PDF-1.4 new")
    config = tmp_path / "config.toml"
    config.write_text('[paths]\nroot = "root"\ninbox = "root/_inbox"\n', encoding="utf-8")
    shared = {"db": str(db_path), "config": str(config)}

    assert mcp_server.ingest(inbox=True, **shared)["scanned"] == 1
    assert mcp_server.ingest(**shared)["scanned"] == 2
    planned = mcp_server.propose(inbox=True, dry_run=True, **shared)
    assert [entry["current_path"] for entry in planned["entries"]] == ["_inbox/new.pdf"]


def test_propose_skip_empty_writes_no_plan_on_an_empty_index(tmp_path):
    root, db_path = _corpus(tmp_path)
    plan_dir = _plans(tmp_path)
    planned = mcp_server.propose(
        root=str(root), plan_dir=str(plan_dir), db=str(db_path), skip_empty=True
    )
    assert (planned["documents"], planned["plan"]) == (0, None)
    assert list(plan_dir.iterdir()) == []


def _sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_locate_matches_cli_json(tmp_path, capsys):
    root, db_path = _corpus(tmp_path)
    mcp_server.ingest(root=str(root), db=str(db_path))
    hashes = [_sha256(root / "scan-001.pdf"), "0" * 64]
    capsys.readouterr()

    assert cli.main(["--db", str(db_path), "--json", "locate", *hashes]) == 0
    from_cli = json.loads(capsys.readouterr().out)

    located = mcp_server.locate(hashes, db=str(db_path))
    assert [result["found"] for result in located["results"]] == [True, False]
    assert located == from_cli


def test_locate_missing_occurrence(tmp_path):
    root, db_path = _corpus(tmp_path)
    (root / "kept.pdf").write_bytes(b"%PDF-1.4 kept")
    digest = _sha256(root / "scan-001.pdf")
    mcp_server.ingest(root=str(root), db=str(db_path))
    (root / "scan-001.pdf").unlink()
    mcp_server.ingest(root=str(root), db=str(db_path))

    located = mcp_server.locate([digest], db=str(db_path))

    assert located["count"] == 1
    assert located["results"][0]["found"] is True
    (occurrence,) = located["results"][0]["occurrences"]
    assert occurrence["rel_path"] == "scan-001.pdf"
    assert occurrence["missing_since"] is not None


def test_locate_confirms_an_inbox_hand_off(tmp_path):
    """Interop section 7 end to end: only a live copy under the inbox is receipt."""
    root, db_path = _corpus(tmp_path)
    (root / "_inbox").mkdir()
    config = tmp_path / "config.toml"
    config.write_text('[paths]\nroot = "root"\ninbox = "root/_inbox"\n', encoding="utf-8")
    shared = {"db": str(db_path), "config": str(config)}
    sent = root / "scan-001.pdf"  # the sender's own copy, inside the root
    digest = _sha256(sent)

    def live_paths():
        (result,) = mcp_server.locate([digest], **shared)["results"]
        return [o["rel_path"] for o in result.get("occurrences", []) if o["missing_since"] is None]

    assert live_paths() == []
    mcp_server.ingest(**shared)
    (root / "_inbox" / "handed.pdf").write_bytes(sent.read_bytes())
    assert live_paths() == ["scan-001.pdf"]  # copied, not indexed yet: not receipt

    mcp_server.ingest(inbox=True, **shared)
    assert live_paths() == ["_inbox/handed.pdf", "scan-001.pdf"]


@pytest.mark.parametrize("hashes", [["a" * 12], ["a" * 64, "b" * 63], ["--json"], ["-x"]])
def test_locate_rejects_bad_hashes(tmp_path, hashes):
    _root, db_path = _corpus(tmp_path)
    with pytest.raises(mcp_server.ToolError) as excinfo:
        mcp_server.locate(hashes, db=str(db_path))
    assert "64-character hexadecimal" in str(excinfo.value)
    assert repr(hashes[-1]) in str(excinfo.value)


def test_locate_rejects_an_empty_list(tmp_path):
    _root, db_path = _corpus(tmp_path)
    with pytest.raises(mcp_server.ToolError) as excinfo:
        mcp_server.locate([], db=str(db_path))
    assert "at least one sha256" in str(excinfo.value)


def test_locate_registered_read_only(monkeypatch):
    """The real `build_server`, against a stub of the optional SDK it imports."""
    registered = {}

    class FastMCP:
        def __init__(self, _name):
            self._mcp_server = types.SimpleNamespace(version=None)

        def tool(self, *, name, annotations):
            def register(function):
                registered[name] = annotations
                return function

            return register

    for name in ("mcp", "mcp.server", "mcp.server.fastmcp"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules["mcp.server.fastmcp"].FastMCP = FastMCP

    mcp_server.build_server()

    assert "locate" in registered
    assert registered["locate"] == {"readOnlyHint": True}
    assert sorted(registered) == sorted(mcp_server.TOOL_NAMES)
