"""End-to-end smoke for text output the stdout encoding cannot represent (#86): the real CLI.

`PYTHONIOENCODING` sets the encoding under test, so the host console does not matter. On cp1252 an
unencodable character is shown as a backslash escape and the verb keeps its exit code; on UTF-8 the
characters are printed as they are. `--json` is the same on both.
"""

import hashlib
import json
import os
import subprocess
import sys

import pytest

from filingcabinet import organize

CJK = "\u65e5\u672c"
ESCAPED = r"\u65e5\u672c"  # also the TOML spelling of CJK
NAME = f"caf\u00e9 {CJK}.pdf"


class Instance:
    def __init__(self, base, root="docs"):
        self.base, self.config, self.root = base, base / "config.toml", base / root
        self.root.mkdir()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("FC_")}

    def configure(self, **overrides):
        values = {"root": "docs", "snapshot_dir": "snaps", "data_dir": "data", **overrides}
        lines = "".join(f'{key} = "{value}"\n' for key, value in values.items())
        self.config.write_text(f"[paths]\n{lines}", encoding="utf-8")

    def cli(self, encoding, *args):
        return subprocess.run(
            [sys.executable, "-m", "filingcabinet.cli", "--config", str(self.config),
             *map(str, args)],
            capture_output=True, encoding=encoding,
            env={**self.env, "PYTHONIOENCODING": encoding})

    def ok(self, encoding, *args):
        proc = self.cli(encoding, *args)
        assert proc.returncode == 0, proc.stderr
        return proc.stdout

    def json(self, *args):
        return json.loads(self.ok("utf-8", "--json", *args))


@pytest.fixture
def instance(tmp_path):
    instance = Instance(tmp_path)
    instance.configure()
    return instance


@pytest.fixture
def searchable(instance):
    """One indexed document whose name has characters cp1252 lacks, and one that it has."""
    body = b"alpha"
    (instance.root / NAME).write_bytes(body)
    instance.json("migrate", "--create")
    assert instance.json("ingest")["new"] == 1
    text = instance.base / "page.txt"
    text.write_text("quarterly boundary hedge", encoding="utf-8")
    instance.json("ocr", "submit", "--document", "1", "--page", "1", "--text-file", text)
    instance.verbs = (("find", "hedge"), ("locate", hashlib.sha256(body).hexdigest()))
    return instance


def _line(output, prefix):
    (line,) = [line for line in output.splitlines() if line.startswith(prefix)]
    return line


def test_doctor_escapes_the_inbox_on_cp1252(instance):
    instance.configure(inbox=f"docs/{ESCAPED}")
    assert ESCAPED in _line(instance.ok("cp1252", "doctor"), "inbox: ")


@pytest.mark.parametrize("key", ["root", "snapshot_dir", "data_dir"])
def test_doctor_escapes_an_unusable_path_on_cp1252(instance, key):
    # `doctor` prints these three only when they are unusable, hence the NUL.
    instance.configure(**{key: f"docs/{ESCAPED}\\u0000"})
    assert ESCAPED in _line(instance.ok("cp1252", "doctor"), f"warning: [paths].{key} ")


def test_find_and_locate_escape_only_what_cp1252_lacks(searchable):
    for verb in searchable.verbs:
        assert f"caf\u00e9 {ESCAPED}.pdf" in searchable.ok("cp1252", *verb)


def test_utf8_output_keeps_the_characters(searchable):
    for verb in searchable.verbs:
        output = searchable.ok("utf-8", *verb)
        assert NAME in output and ESCAPED not in output
    searchable.configure(inbox=f"docs/{ESCAPED}")
    line = _line(searchable.ok("utf-8", "doctor"), "inbox: ")
    assert CJK in line and ESCAPED not in line


def test_apply_and_undo_exit_zero_after_moving_on_cp1252(tmp_path):
    instance = Instance(tmp_path, root=CJK)
    instance.configure(root=ESCAPED)
    source, target = instance.root / "a.pdf", instance.root / "Filed" / "b.pdf"
    source.write_bytes(b"alpha")
    instance.json("migrate", "--create")
    instance.json("ingest")
    stat = source.stat()
    entry = {
        "document_id": 1,
        "sha256": hashlib.sha256(b"alpha").hexdigest(),
        "current_path": "a.pdf",
        "target_path": "Filed/b.pdf",
        "folder": "Filed",
        "target_name": "b.pdf",
        "fields": {"doc_date": "2026-02-03", "party": "Northwind", "doc_type": "invoice",
                   "detail": None},
        "tags": [],
        "provenance": "rule",
        "rule_id": "r",
        "status": organize.STATUS_MOVE,
        "note": None,
        "current_mtime": stat.st_mtime,
        "current_size": stat.st_size,
    }
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({
        "plan_version": organize.PLAN_VERSION,
        "plan_id": "plan-test",
        "created_at": "now",
        "root": str(instance.root),
        "taxonomy": "taxonomy.toml",
        "template": organize.DEFAULT_TEMPLATE,
        "summary": {},
        "entries": [entry],
    }), encoding="utf-8")

    applied = instance.cli("cp1252", "apply", plan)
    assert target.is_file() and not source.exists()
    assert applied.returncode == 0, applied.stderr
    assert ESCAPED in applied.stdout

    undone = instance.cli("cp1252", "undo", "plan-test")
    assert source.is_file() and not target.exists()
    assert undone.returncode == 0, undone.stderr
    assert ESCAPED in undone.stdout


def test_json_output_does_not_depend_on_the_encoding(instance):
    instance.configure(inbox=f"docs/{ESCAPED}")
    output = instance.ok("cp1252", "--json", "doctor")
    assert output == instance.ok("utf-8", "--json", "doctor")
    assert CJK in json.loads(output)["inbox"]["path"]
