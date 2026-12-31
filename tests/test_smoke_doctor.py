"""End-to-end smoke for `doctor` on an unusable `[paths]` value (#63): real CLI, real config.

A NUL (written as the TOML escape) in `root`, `snapshot_dir` or `data_dir` is a warning that names
the key, with exit 0; `ocr auth` still refuses the same config and writes no credential.
"""

import json
import os
import subprocess
import sys

import pytest

KEYS = ("root", "snapshot_dir", "data_dir")


class Instance:
    def __init__(self, base):
        self.base, self.config, self.db = base, base / "config.toml", base / "index.db"
        (base / "docs").mkdir()
        (base / "docs" / "file.txt").write_bytes(b"x")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("FC_")}

    def configure(self, **overrides):
        values = {"root": "docs", "snapshot_dir": "snaps", "data_dir": "data", **overrides}
        lines = "".join(f'{key} = "{value}"\n' for key, value in values.items())
        self.config.write_text(f"[paths]\n{lines}", encoding="utf-8")

    def cli(self, *args):
        """Runs beside the instance's files and asserts that the command changed none of them."""
        before = self.files()
        proc = subprocess.run(
            [sys.executable, "-m", "filingcabinet.cli", "--config", str(self.config),
             *map(str, args)],
            capture_output=True, text=True, env=self.env)
        assert self.files() == before
        return proc

    def files(self):
        return {str(p): p.read_bytes() for p in self.base.rglob("*") if p.is_file()}


@pytest.fixture
def instance(tmp_path):
    return Instance(tmp_path)


@pytest.mark.parametrize("with_db", [False, True])
@pytest.mark.parametrize("key", KEYS)
def test_doctor_reports_a_nul_path_and_exits_zero(instance, key, with_db):
    instance.configure(**{key: "bad\\u0000dir"})
    flags = ("--db", instance.db) if with_db else ()

    text = instance.cli(*flags, "doctor")
    assert text.returncode == 0, text.stderr
    assert "Traceback" not in text.stdout + text.stderr
    assert "\x00" not in text.stdout
    assert [f"warning: [paths].{key} " in line for line in text.stdout.splitlines()].count(True) == 1

    as_json = instance.cli(*flags, "--json", "doctor")
    assert as_json.returncode == 0, as_json.stderr
    report = json.loads(as_json.stdout)
    assert [f"[paths].{key} " in warning for warning in report["paths"]["warnings"]] == [True]
    assert ("db" in report) == (with_db or key != "data_dir")


@pytest.mark.parametrize("key", KEYS)
def test_ocr_auth_refuses_a_nul_path_and_writes_nothing(instance, key):
    instance.configure(**{key: "bad\\u0000dir"})
    secret = instance.base / "downloaded.json"
    secret.write_text("{}", encoding="utf-8")

    proc = instance.cli("ocr", "auth", "--client-secret", secret)

    assert proc.returncode == 1  # `cli` has checked that no credential file appeared
