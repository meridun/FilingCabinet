import argparse
import json

import pytest

from filingcabinet import cli, drive

PATH_KEYS = ("root", "snapshot_dir", "data_dir")
NUL = "\\u0000"  # the TOML escape: a raw NUL byte is not valid TOML


@pytest.fixture
def clean_env(monkeypatch):
    for name in ("FC_DB", "FC_ROOT", "FC_SNAPSHOT_DIR", "FC_CONFIG"):
        monkeypatch.delenv(name, raising=False)


def _write_config(tmp_path, **overrides):
    """Usable relative `[paths]` values, with `overrides` given as raw TOML literals."""
    (tmp_path / "docs").mkdir()
    values = {"root": '"docs"', "snapshot_dir": '"snaps"', "data_dir": '"data"', **overrides}
    cfg = tmp_path / "config.toml"
    lines = "".join(f"{key} = {value}\n" for key, value in values.items())
    cfg.write_text(f"[paths]\n{lines}", encoding="utf-8")
    return cfg


def _relative_nul():
    return f'"bad{NUL}dir"'


def _absolute_nul(tmp_path):
    return f'"{tmp_path.as_posix()}/bad{NUL}dir"'


def _unusable(kind, tmp_path):
    return {"relative": _relative_nul(), "absolute": _absolute_nul(tmp_path), "number": "5"}[kind]


def _doctor_json(cfg, capsys, *flags):
    assert cli.main(["--config", str(cfg), "--json", *flags, "doctor"]) == 0
    return json.loads(capsys.readouterr().out)


def _doctor_text(cfg, capsys):
    assert cli.main(["--config", str(cfg), "doctor"]) == 0
    return capsys.readouterr().out


def test_doctor_tolerates_non_table_config_sections(tmp_path, capsys):
    cfg = tmp_path / "config.toml"
    cfg.write_text("paths = 3\ningest = 3\n", encoding="utf-8")

    assert cli.main(["--config", str(cfg), "--json", "doctor"]) == 0

    captured = capsys.readouterr()
    assert "config section [paths] is not a table" in captured.err
    assert "config section [ingest] is not a table" in captured.err
    assert "Traceback" not in captured.err
    report = json.loads(captured.out)
    assert report["tesseract"]["present"] in (True, False)


def test_config_reader_ignores_non_table_sections(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text("paths = 3\n", encoding="utf-8")

    args = argparse.Namespace(config=str(cfg))
    assert cli._resolve_data_dir(args) is None
    assert cli._effective_excludes(args)


@pytest.mark.parametrize("with_db", [False, True])
@pytest.mark.parametrize("key", PATH_KEYS)
def test_doctor_warns_about_a_nul_in_a_paths_value(tmp_path, capsys, clean_env, key, with_db):
    cfg = _write_config(tmp_path, **{key: _relative_nul()})
    flags = ("--db", str(tmp_path / "x.db")) if with_db else ()

    report = _doctor_json(cfg, capsys, *flags)

    assert len(report["paths"]["warnings"]) == 1
    assert f"[paths].{key} " in report["paths"]["warnings"][0]
    assert report["drive"]["data_dir_synced"] is True


@pytest.mark.parametrize("key", PATH_KEYS)
def test_doctor_text_warns_about_a_nul_in_a_paths_value(tmp_path, capsys, clean_env, key):
    cfg = _write_config(tmp_path, **{key: _relative_nul()})

    lines = _doctor_text(cfg, capsys).splitlines()

    assert any(line.startswith(f"warning: [paths].{key} ") for line in lines)


@pytest.mark.parametrize("key", PATH_KEYS)
def test_doctor_warns_about_an_absolute_nul_value(tmp_path, capsys, clean_env, key):
    cfg = _write_config(tmp_path, **{key: _absolute_nul(tmp_path)})

    warnings = _doctor_json(cfg, capsys).get("paths", {}).get("warnings", [])

    assert [f"[paths].{key} " in warning for warning in warnings] == [True]


@pytest.mark.parametrize("key", PATH_KEYS)
def test_doctor_warns_about_a_non_string_paths_value(tmp_path, capsys, clean_env, key):
    cfg = _write_config(tmp_path, **{key: "5"})

    warnings = _doctor_json(cfg, capsys).get("paths", {}).get("warnings", [])

    assert warnings == [f"[paths].{key} must be a path string, got 5"]


def test_doctor_has_no_paths_warnings_for_usable_values(tmp_path, capsys, clean_env):
    cfg = _write_config(tmp_path)

    assert _doctor_json(cfg, capsys).get("paths") == {"warnings": []}
    assert "warning: [paths]." not in _doctor_text(cfg, capsys)


@pytest.mark.parametrize(
    ("key", "kind"),
    [(key, kind) for key in PATH_KEYS for kind in ("relative", "absolute")]
    + [("inbox", "relative")],
)
def test_doctor_text_has_no_raw_control_characters(tmp_path, capsys, clean_env, key, kind):
    cfg = _write_config(tmp_path, **{key: _unusable(kind, tmp_path)})

    out = _doctor_text(cfg, capsys)

    assert "\x00" not in out
    if (key, kind) == ("data_dir", "absolute"):
        line = next(
            line for line in out.splitlines() if "containment could not be determined" in line
        )
        assert "bad\\x00dir" in line


@pytest.mark.parametrize("kind", ["relative", "absolute", "number"])
def test_doctor_omits_db_for_an_unusable_data_dir(tmp_path, capsys, clean_env, kind):
    cfg = _write_config(tmp_path, data_dir=_unusable(kind, tmp_path))

    report = _doctor_json(cfg, capsys)

    assert "db" not in report
    assert "migrated" not in report


@pytest.mark.parametrize("source", ["flag", "env"])
@pytest.mark.parametrize("kind", ["relative", "absolute", "number"])
def test_doctor_reports_db_from_the_flag_despite_an_unusable_data_dir(
    tmp_path, capsys, clean_env, monkeypatch, kind, source
):
    cfg = _write_config(tmp_path, data_dir=_unusable(kind, tmp_path))
    db_path = str(tmp_path / "missing.db")
    if source == "env":
        monkeypatch.setenv("FC_DB", db_path)

    report = _doctor_json(cfg, capsys, *(("--db", db_path) if source == "flag" else ()))

    assert report["db"] == db_path
    assert report["migrated"] is False


def test_doctor_json_keeps_the_true_value(tmp_path, capsys, clean_env):
    cfg = _write_config(tmp_path, data_dir=_absolute_nul(tmp_path))

    assert "bad\x00dir" in _doctor_json(cfg, capsys)["drive"]["data_dir"]


@pytest.mark.parametrize("key", PATH_KEYS)
def test_ocr_auth_still_refuses_a_nul_paths_value(tmp_path, clean_env, monkeypatch, key):
    class Creds:
        granted_scopes = list(drive.SCOPES)

        def to_json(self):
            return "{}"

    monkeypatch.setattr(drive, "_run_installed_app_flow", lambda path, scopes: Creds())
    cfg = _write_config(tmp_path, **{key: _relative_nul()})
    source = tmp_path / "downloaded.json"
    source.write_text("{}", encoding="utf-8")

    with pytest.raises((SystemExit, ValueError)):
        cli.main(["--config", str(cfg), "ocr", "auth", "--client-secret", str(source)])

    assert not list(tmp_path.rglob("drive_token.json"))
    assert not list(tmp_path.rglob("drive_client_secret.json"))


def test_path_helpers_are_strict_by_default(tmp_path, clean_env):
    cfg = _write_config(tmp_path, root=_relative_nul(), data_dir=_relative_nul())
    args = argparse.Namespace(config=str(cfg))

    with pytest.raises(ValueError):
        cli._resolve_data_dir(args)
    with pytest.raises(ValueError):
        cli._forbidden_secret_dirs(args)
