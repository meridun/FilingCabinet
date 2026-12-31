"""End-to-end smoke: the scaffolded `arrivals` script over a real instance (issue #60).

Runs the platform's own script (`arrivals.cmd` on Windows, `arrivals.sh` elsewhere) by subprocess,
the way a scheduler would, and asserts the document tree is identical before and after
(docs/Architecture.md section 6). Order and stop-on-failure are proven against a stub
`filingcabinet` package that records its arguments. Needs no PyMuPDF, tesseract or Drive: an
unreadable document still yields an `unclassified` plan entry.
"""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from filingcabinet import cli

REPO_ROOT = Path(__file__).resolve().parents[1]
WINDOWS = sys.platform == "win32"
STEPS = [["ingest", "--inbox"], ["ocr", "run", "--inbox"], ["propose", "--inbox", "--skip-empty"]]
STEP_NAMES = {"ingest": "ingest", "ocr": "ocr run", "propose": "propose"}

STUB_MAIN = """\
import json, os, sys

args = sys.argv[1:]
with open(os.environ["STUB_CALLS"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
if os.environ.get("STUB_FAIL") in args:
    sys.exit(int(os.environ["STUB_CODE"]))
"""


@pytest.fixture
def inst(tmp_path, monkeypatch):
    """A migrated instance in a directory with a space in its name, with an empty inbox."""
    for name in list(os.environ):
        if name.startswith("FC_"):
            monkeypatch.delenv(name)
    (tmp_path / "docs" / "_inbox").mkdir(parents=True)
    (tmp_path / "docs" / "filed.pdf").write_bytes(b"filed")
    (tmp_path / "cwd").mkdir()
    target = tmp_path / "my instance"
    assert cli.main(["instance", "init", str(target)]) == 0
    (target / "config.toml").write_text(
        '[paths]\nroot = "../docs"\ninbox = "../docs/_inbox"\ndata_dir = "../data"\n',
        encoding="utf-8",
    )
    assert cli.main(["--config", str(target / "config.toml"), "migrate", "--create"]) == 0
    return target


def _run(inst, *, package_dir=REPO_ROOT, path_first=None, **env):
    """Run the script from an empty directory: `python -m` searches the cwd before PYTHONPATH."""
    first = [str(path_first)] if path_first else []
    path = os.pathsep.join([*first, str(Path(sys.executable).parent), os.environ["PATH"]])
    argv = [str(inst / "arrivals.cmd")] if WINDOWS else ["sh", str(inst / "arrivals.sh")]
    return subprocess.run(
        argv,
        cwd=inst.parent / "cwd",
        env={**os.environ, "PATH": path, "PYTHONPATH": str(package_dir), **env},
        capture_output=True,
        text=True,
        check=False,
    )


def _log(inst):
    path = inst / "arrivals.log"
    return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""


def _plans(inst):
    return sorted((inst.parent / "data").glob("plans/*"))


def _tree_fingerprint(root):
    return {
        p.relative_to(root).as_posix(): (
            p.stat().st_mtime_ns,
            hashlib.sha256(p.read_bytes()).hexdigest(),
        )
        for p in root.rglob("*")
        if p.is_file()
    }


def test_empty_inbox_succeeds_and_writes_no_plan(inst):
    proc = _run(inst)
    assert proc.returncode == 0, _log(inst)
    assert "plan: not written (no documents)" in _log(inst)
    assert _plans(inst) == []


def test_new_document_yields_a_plan_and_an_unchanged_tree(inst):
    docs = inst.parent / "docs"
    (docs / "_inbox" / "n\u00e9w scan.pdf").write_bytes(b"synthetic, not a real PDF")
    before = _tree_fingerprint(docs)

    proc = _run(inst)

    assert proc.returncode == 0, _log(inst)
    assert len(_plans(inst)) == 1
    plan = _plans(inst)[0]
    entries = json.loads(plan.read_text(encoding="utf-8"))["entries"]
    assert [e["current_path"] for e in entries] == ["_inbox/n\u00e9w scan.pdf"]
    assert plan.name in _log(inst)
    assert _tree_fingerprint(docs) == before


def test_missing_inbox_fails_the_run(inst):
    (inst.parent / "docs" / "_inbox").rmdir()
    proc = _run(inst)
    assert proc.returncode == 1
    assert "[paths].inbox" in _log(inst)
    assert "arrivals: ingest failed" in _log(inst)
    assert _plans(inst) == []


@pytest.fixture
def stub(tmp_path):
    package = tmp_path / "stub" / "filingcabinet"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "__main__.py").write_text(STUB_MAIN, encoding="utf-8")
    return package.parent


def _calls(tmp_path):
    path = tmp_path / "calls.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_runs_exactly_the_three_steps_in_order(inst, stub, tmp_path):
    for _ in range(2):
        proc = _run(inst, package_dir=stub, STUB_CALLS=str(tmp_path / "calls.jsonl"))
        assert proc.returncode == 0, _log(inst)
    calls = _calls(tmp_path)
    assert [args[2:] for args in calls] == STEPS * 2
    assert {args[0] for args in calls} == {"--config"}
    assert {Path(args[1]) for args in calls} == {inst / "config.toml"}
    assert _log(inst).count("arrivals: started") == 2  # appended, one start line per run


@pytest.mark.parametrize(
    "verb, code",
    [
        ("ingest", 1),
        ("ocr", 2),
        ("propose", 1),
        pytest.param(
            "ocr",
            -1073741819,
            marks=pytest.mark.skipif(not WINDOWS, reason="negative exit codes are Windows-only"),
        ),
    ],
)
def test_a_failing_step_stops_the_run(inst, stub, tmp_path, verb, code):
    proc = _run(
        inst,
        package_dir=stub,
        STUB_CALLS=str(tmp_path / "calls.jsonl"),
        STUB_FAIL=verb,
        STUB_CODE=str(code),
    )
    assert proc.returncode == 1
    ran = [args[2] for args in _calls(tmp_path)]
    assert ran == list(STEP_NAMES)[: list(STEP_NAMES).index(verb) + 1]
    assert f"arrivals: {STEP_NAMES[verb]} failed" in _log(inst)


@pytest.mark.skipif(not WINDOWS, reason="batch-file interpreter shims are Windows-only")
@pytest.mark.parametrize("fail, code", [("", 0), ("ocr", 1)])
def test_a_batch_file_python_shim_still_runs_every_step(inst, stub, tmp_path, fail, code):
    """A version manager's `python.bat` would otherwise end the script after its first step."""
    shims = tmp_path / "shims"
    shims.mkdir()
    (shims / "python.bat").write_text(
        f'@echo off\n"{sys.executable}" %*\n', encoding="utf-8"
    )
    proc = _run(
        inst,
        package_dir=stub,
        path_first=shims,
        STUB_CALLS=str(tmp_path / "calls.jsonl"),
        STUB_FAIL=fail or "nothing",
        STUB_CODE="1",
    )
    assert proc.returncode == code
    assert len(_calls(tmp_path)) == (2 if fail else 3)
