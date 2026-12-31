"""Instance scaffold (`filingcabinet instance init`) - issue #10."""

import fnmatch
import json
import re
from pathlib import Path

import pytest

from filingcabinet import __version__, cli, instance

REPO_ROOT = Path(__file__).resolve().parents[1]
SCAFFOLD = {
    "README.md", ".gitignore", "CLAUDE.md", "config.toml", "taxonomy.toml",
    "arrivals.cmd", "arrivals.sh",
}
CMD_LABEL = "Command Prompt (cmd.exe), not PowerShell"


def _init(tmp_path, capsys, *extra):
    assert cli.main(["--json", "instance", "init", str(tmp_path), *extra]) == 0
    return json.loads(capsys.readouterr().out)


def test_init_creates_the_whole_scaffold(tmp_path, capsys):
    target = tmp_path / "fc-data"
    out = _init(target, capsys)
    assert set(out["created"]) == SCAFFOLD
    assert out["skipped"] == []
    for name in SCAFFOLD:
        assert (target / name).is_file()


def test_readme_carries_access_warning(tmp_path):
    instance.init_instance(tmp_path)
    readme = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert "Do not grant broad Drive or app access" in readme
    assert "ingest" in readme


def test_claude_md_pins_framework_version(tmp_path):
    instance.init_instance(tmp_path)
    assert __version__ in (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")


def test_config_seeded_from_example(tmp_path):
    instance.init_instance(tmp_path)
    scaffolded = (tmp_path / "config.toml").read_text(encoding="utf-8")
    assert scaffolded == (REPO_ROOT / "config.example.toml").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "name",
    ["scan.pdf", "a.jpg", "x.heic", "filingcabinet.db", "index.sqlite3", "index.db-wal",
     "arrivals.log"],
)
def test_gitignore_blocks_documents_and_databases(tmp_path, name):
    instance.init_instance(tmp_path)
    patterns = [
        line.strip()
        for line in (tmp_path / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert any(fnmatch.fnmatch(name, pat) for pat in patterns), name


@pytest.mark.parametrize("name", ["README.md", "CLAUDE.md", "config.toml"])
def test_gitignore_keeps_instance_files(tmp_path, name):
    instance.init_instance(tmp_path)
    patterns = [
        line.strip()
        for line in (tmp_path / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert not any(fnmatch.fnmatch(name, pat) for pat in patterns), name


def test_init_is_idempotent_and_never_overwrites(tmp_path, capsys):
    _init(tmp_path, capsys)
    (tmp_path / "config.toml").write_text("# edited by the user\n", encoding="utf-8")
    out = _init(tmp_path, capsys)
    assert out["created"] == []
    assert set(out["skipped"]) == SCAFFOLD
    assert (tmp_path / "config.toml").read_text(encoding="utf-8") == "# edited by the user\n"

    out = _init(tmp_path, capsys, "--force")
    assert set(out["created"]) == SCAFFOLD
    assert "[paths]" in (tmp_path / "config.toml").read_text(encoding="utf-8")


def test_init_rejects_a_non_directory_target(tmp_path):
    target = tmp_path / "afile"
    target.write_text("x", encoding="utf-8")
    with pytest.raises(SystemExit):
        cli.main(["instance", "init", str(target)])


def test_docs_instance_page_exists_and_mentions_scheduling():
    page = (REPO_ROOT / "docs" / "Development_Instance.md").read_text(encoding="utf-8")
    assert "ingest" in page
    assert "Task Scheduler" in page or "cron" in page
    assert "instance init" in page


def test_docs_instance_page_matches_the_scaffold():
    page = (REPO_ROOT / "docs" / "Development_Instance.md").read_text(encoding="utf-8")
    rows = page.splitlines()
    for name in instance.TEMPLATES:
        assert any(row.startswith(f"| `{name}` |") for row in rows), name
    assert f"{len(instance.TEMPLATES)} created" in page


def test_scaffolded_taxonomy_is_verbatim_and_loadable(tmp_path):
    """The example carries regex escapes and must not be str.format-ed on the way out."""
    from filingcabinet import taxonomy as taxonomy_mod

    instance.init_instance(tmp_path)
    scaffolded = tmp_path / "taxonomy.toml"
    assert scaffolded.read_text(encoding="utf-8") == instance.read_template(
        "taxonomy.example.toml"
    )
    tax = taxonomy_mod.load_taxonomy(scaffolded)
    assert {r.rule_id for r in tax.rules} >= {"northwind-invoice"}


def test_arrivals_scripts_have_their_platform_line_endings(tmp_path):
    instance.init_instance(tmp_path)
    cmd = (tmp_path / "arrivals.cmd").read_bytes()
    sh = (tmp_path / "arrivals.sh").read_bytes()
    assert cmd.count(b"\n") == cmd.count(b"\r\n") > 0
    assert b"\r" not in sh and sh.startswith(b"#!/bin/sh\n")
    assert cmd.isascii() and sh.isascii()


@pytest.mark.parametrize("name", ["arrivals.cmd", "arrivals.sh"])
def test_arrivals_scripts_run_the_three_steps_and_never_apply(tmp_path, name):
    instance.init_instance(tmp_path)
    script = (tmp_path / name).read_text(encoding="utf-8")
    steps = re.findall(r"-m filingcabinet --config \S+ (.+?) >>", script)
    assert steps == ["ingest --inbox", "ocr run --inbox", "propose --inbox --skip-empty"]
    assert not re.search(r"\b(apply|undo)\b", script)


def test_readme_schedules_both_scripts_by_absolute_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    instance.init_instance(Path("my instance"))
    target = (tmp_path / "my instance").resolve()
    readme = (target / "README.md").read_text(encoding="utf-8")
    assert f'/TR "\\"{target / "arrivals.cmd"}\\""' in readme
    assert f'* * * * sh "{(target / "arrivals.sh").as_posix()}"' in readme
    assert CMD_LABEL in readme
    assert "arrivals.log" in readme and "apply <plan file> --dry-run" in readme


def test_docs_instance_page_documents_the_arrivals_schedule():
    page = (REPO_ROOT / "docs" / "Development_Instance.md").read_text(encoding="utf-8")
    assert "### Running it on a schedule" in page
    section = page.split("### Running it on a schedule", 1)[1].split("\n## ", 1)[0]
    for phrase in (
        "arrivals.cmd", "arrivals.sh", "schtasks /Create", "cron", CMD_LABEL,
        "ingest --inbox", "ocr run --inbox", "propose --inbox", "arrivals.log",
        "plan_dir", "--dry-run", "pending vision", "flock",
    ):
        assert phrase in section, phrase
