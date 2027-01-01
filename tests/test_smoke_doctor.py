"""End-to-end smoke for `doctor` on an unusable `[paths]` value (#63): real CLI, real config.

A NUL (written as the TOML escape) in `root`, `snapshot_dir` or `data_dir` is a warning that names
the key, with exit 0; `ocr auth` still refuses the same config and writes no credential. The same
holds when the folders Drive syncs cannot be told, or `data_dir` is beside the root in My Drive (#88).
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


@pytest.mark.parametrize(
    ("root", "ocr", "data_dir", "cause"),
    [
        ("root = []", "", "local", "[paths].root must be a path string, got []"),
        (
            "root = 'My Drive/Docs'",
            "[ocr.drive]\nroot_folder = ['Docs']",
            "My Drive/data",
            "[ocr.drive].root_folder must be a string, got ['Docs']",
        ),
        ("", "", "local", "no document root"),
        (
            "root = 'My Drive/Docs'",
            "[ocr.drive]\nroot_folder = 'Docs'",
            "My Drive/data",
            "My Drive, which Drive syncs",
        ),
    ],
    ids=["path-type", "ocr-type", "no-root", "beside-root"],
)
def test_drive_credentials_are_refused_unless_data_dir_is_known_local(
    instance, root, ocr, data_dir, cause
):
    (instance.base / "My Drive" / "Docs").mkdir(parents=True)
    instance.config.write_text(f"[paths]\n{root}\ndata_dir = '{data_dir}'\n{ocr}\n", "utf-8")
    secret = instance.base / "downloaded.json"
    secret.write_text("{}", encoding="utf-8")

    doctor = instance.cli("doctor")
    assert doctor.returncode == 0, doctor.stderr
    assert "Traceback" not in doctor.stdout + doctor.stderr
    assert any(
        line.startswith("warning: ") and cause in line for line in doctor.stdout.splitlines()
    )

    auth = instance.cli("ocr", "auth", "--client-secret", secret)
    assert auth.returncode == 1
    assert cause in auth.stderr and "Traceback" not in auth.stderr
    assert not (instance.base / data_dir).exists()


def test_a_local_data_dir_passes_the_synced_folder_checks(instance):
    (instance.base / "My Drive" / "Docs").mkdir(parents=True)
    instance.config.write_text(
        "[paths]\nroot = 'My Drive/Docs'\ndata_dir = 'local'\n"
        "[ocr.drive]\nroot_folder = 'Docs'\n", "utf-8")

    doctor = instance.cli("--json", "doctor")
    assert json.loads(doctor.stdout)["drive"]["data_dir_synced"] is False

    auth = instance.cli("ocr", "auth", "--client-secret", instance.base / "absent.json")
    assert auth.returncode == 1 and "no client secret file" in auth.stderr


def test_drive_credentials_are_refused_beside_a_relative_linked_root(instance):
    """The root is a link in My Drive to a folder outside it, named relative to the config."""
    link, target = instance.base / "My Drive" / "Docs", instance.base / "elsewhere"
    link.parent.mkdir()
    target.mkdir()
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if sys.platform != "win32":
            pytest.skip("this host cannot create symlinks")
        import _winapi

        _winapi.CreateJunction(str(target), str(link))  # needs no privilege
    instance.config.write_text(
        "[paths]\nroot = 'My Drive/Docs'\ndata_dir = 'My Drive/data'\n"
        "[ocr.drive]\nroot_folder = 'Docs'\n", "utf-8")
    secret = instance.base / "downloaded.json"
    secret.write_text("{}", encoding="utf-8")

    doctor = instance.cli("--json", "doctor")
    assert doctor.returncode == 0, doctor.stderr
    report = json.loads(doctor.stdout)["drive"]
    assert report["data_dir_synced"] is True
    assert any("My Drive, which Drive syncs" in warning for warning in report["warnings"])

    auth = instance.cli("ocr", "auth", "--client-secret", secret)
    assert auth.returncode == 1
    assert "My Drive, which Drive syncs" in auth.stderr
    assert not (instance.base / "My Drive" / "data").exists()
