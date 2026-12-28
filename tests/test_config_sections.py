import argparse
import json

from filingcabinet import cli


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
