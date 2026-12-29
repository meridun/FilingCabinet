"""End-to-end smoke for the undetermined containment refusal (#57): real CLI, real denials.

`propose`, `export`, `ocr auth` and `doctor` against a directory that denies listing and is spelled
over UNC, so its identity cannot be read. Windows only: the fixtures skip elsewhere. The
`propose-merge` stream check has its own smoke in ``tests/test_smoke_merge.py``.
"""

import json
import os
import subprocess
import sys

import pytest

UNDETERMINED = "containment could not be determined"


class Instance:
    def __init__(self, base):
        self.base = base
        self.root, self.held, self.data = (base / name for name in ("docs", "held", "data"))
        for directory in (self.root, self.held, self.data):
            directory.mkdir()
            (directory / "file.txt").write_bytes(b"x")
        self.db, self.config = self.data / "filingcabinet.db", base / "config.toml"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("FC_")}
        self.configure()
        for args in (("migrate", "--create"), ("ingest",)):
            assert self.cli(*args).returncode == 0

    def configure(self, root=None, data_dir=None):
        self.config.write_text(
            f"[paths]\nroot = '{root or self.root}'\ndata_dir = '{data_dir or self.data}'\n",
            encoding="utf-8",
        )

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "filingcabinet.cli", "--db", str(self.db),
             "--config", str(self.config), "--json", *map(str, args)],
            capture_output=True, text=True, env=self.env)

    def refused(self, *args):
        before = self.files()
        proc = self.cli(*args)
        assert proc.returncode == 1 and self.files() == before
        return proc.stderr

    def auth(self):
        """Stops at the missing secret when `data_dir` is accepted, so no OAuth flow can start."""
        return self.refused("ocr", "auth", "--client-secret", self.base / "absent.json")

    def drive_report(self):
        proc = self.cli("doctor")
        assert proc.returncode == 0, proc.stderr
        report = json.loads(proc.stdout)["drive"]
        return report["data_dir_synced"], " ".join(report["warnings"])

    def files(self):
        return sorted(str(path) for path in self.base.rglob("*") if path.is_file())


@pytest.fixture()
def instance(tmp_path):
    return Instance(tmp_path)


def _undetermined(message, *named):
    assert UNDETERMINED in message and "spell both paths as local paths" in message
    assert "is inside" not in message and "Drive syncs" not in message
    assert all(str(path) in message for path in named)


def test_a_path_that_denies_listing_is_undetermined_until_spelled_locally(
    instance, unc_alias, deny_listing
):
    held, root = unc_alias(instance.held), instance.root
    deny_listing(instance.held)
    _undetermined(instance.refused("propose", "--plan-dir", held), held, root)
    _undetermined(instance.refused("export", "--out", f"{held}\\new\\m.json"), held, root)
    instance.configure(data_dir=held)
    _undetermined(instance.auth(), held, root)
    synced, warnings = instance.drive_report()
    assert synced is True
    _undetermined(warnings, held, root)

    instance.configure(data_dir=instance.held)
    assert instance.cli("propose", "--dry-run", "--plan-dir", instance.held).returncode == 0
    assert "no client secret file" in instance.auth()
    synced, warnings = instance.drive_report()
    assert synced is False and UNDETERMINED not in warnings


def test_a_root_that_denies_listing_hides_no_proven_match(instance, unc_alias, deny_listing):
    root = unc_alias(instance.root)
    instance.configure(root=root)
    deny_listing(instance.root)
    out = instance.held / "m.json"
    _undetermined(instance.refused("propose", "--plan-dir", instance.held), instance.held, root)
    for force in ((), ("--force",)):
        _undetermined(instance.refused("export", *force, "--out", out), out, root)
    _undetermined(instance.auth(), instance.data, root)

    inside = instance.root / "new"
    assert "is inside the document root" in instance.refused("propose", "--plan-dir", inside)
    assert "is inside the document root" in instance.refused("export", "--out", inside / "m.json")
    assert "is the index database" in instance.refused("export", "--force", "--out", instance.db)
    assert "is the config file" in instance.refused("export", "--force", "--out", instance.config)
    instance.configure(root=root, data_dir=inside)
    assert "which Drive syncs" in instance.auth()
    synced, warnings = instance.drive_report()
    assert synced is True and "Drive syncs" in warnings and UNDETERMINED not in warnings


def test_a_sidecar_that_denies_reading_is_undetermined(instance, unc_alias, deny_listing):
    sidecar = instance.data / f"{instance.db.name}-wal"
    sidecar.touch()
    instance.db = unc_alias(instance.db)
    deny_listing(sidecar)
    for force in ((), ("--force",)):
        message = instance.refused("export", *force, "--out", instance.held / "m.json")
        _undetermined(message, instance.held / "m.json", f"{instance.db}-wal")
