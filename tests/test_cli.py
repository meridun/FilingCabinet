import argparse
import io
import json
from pathlib import Path

import pytest

from filingcabinet import cli, db, dedup, ocr, organize


def test_migrate_refuses_to_create_without_flag(tmp_path):
    with pytest.raises(SystemExit):
        cli.main(["--db", str(tmp_path / "fc.db"), "migrate"])


def test_migrate_create_then_status_json(tmp_path, capsys):
    dbp = str(tmp_path / "fc.db")
    assert cli.main(["--db", dbp, "--json", "migrate", "--create"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["created"] is True and "001_init.sql" in out["applied"]
    assert cli.main(["--db", dbp, "--json", "status"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["migrated"] is True and st["pending"] == [] and st["documents"] == 0


def test_db_path_from_config(tmp_path, monkeypatch):
    monkeypatch.delenv("FC_DB", raising=False)
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"[paths]\ndata_dir = '{tmp_path.as_posix()}'\n")
    assert cli.main(["--config", str(cfg), "migrate", "--create"]) == 0
    assert (tmp_path / cli.DB_FILENAME).exists()


def _make_root(tmp_path):
    root = tmp_path / "docs"
    root.mkdir()
    (root / "a.pdf").write_bytes(b"alpha")
    return root


def test_ingest_json_summary(tmp_path, capsys):
    dbp = str(tmp_path / "fc.db")
    root = _make_root(tmp_path)
    assert cli.main(["--db", dbp, "migrate", "--create"]) == 0
    capsys.readouterr()
    assert cli.main(["--db", dbp, "--json", "ingest", "--root", str(root)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["new"] == 1 and out["changed"] == 0 and out["missing"] == 0
    assert all(isinstance(out[k], int) for k in ("new", "changed", "missing"))


def test_ingest_requires_migrated_db(tmp_path):
    root = _make_root(tmp_path)
    with pytest.raises(SystemExit):
        cli.main(["--db", str(tmp_path / "fc.db"), "ingest", "--root", str(root)])


def test_ingest_root_from_config(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("FC_ROOT", raising=False)
    monkeypatch.delenv("FC_DB", raising=False)
    root = _make_root(tmp_path)
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"[paths]\ndata_dir = '{tmp_path.as_posix()}'\nroot = '{root.as_posix()}'\n")
    assert cli.main(["--config", str(cfg), "migrate", "--create"]) == 0
    capsys.readouterr()
    assert cli.main(["--config", str(cfg), "--json", "ingest"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["root"] == str(root) and out["new"] == 1


def test_ingest_without_root_errors(tmp_path, monkeypatch):
    monkeypatch.delenv("FC_ROOT", raising=False)
    dbp = str(tmp_path / "fc.db")
    cfg = tmp_path / "config.toml"
    cfg.write_text("[paths]\n")
    assert cli.main(["--db", dbp, "migrate", "--create"]) == 0
    with pytest.raises(SystemExit):
        cli.main(["--db", dbp, "--config", str(cfg), "ingest"])


def test_ingest_extensions_from_config(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("FC_ROOT", raising=False)
    root = _make_root(tmp_path)
    (root / "scan.jp2").write_bytes(b"jp2")
    dbp = str(tmp_path / "fc.db")
    cfg = tmp_path / "config.toml"
    cfg.write_text("[ingest]\nextensions = ['.jp2']\n")
    assert cli.main(["--db", dbp, "migrate", "--create"]) == 0
    capsys.readouterr()
    assert cli.main(
        ["--db", dbp, "--config", str(cfg), "--json", "ingest", "--root", str(root)]
    ) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["scanned"] == 1 and out["new"] == 1


def test_snapshot_verb_json(tmp_path, capsys):
    dbp = str(tmp_path / "fc.db")
    snaps = tmp_path / "snaps"
    assert cli.main(["--db", dbp, "migrate", "--create"]) == 0
    capsys.readouterr()
    assert cli.main(["--db", dbp, "--snapshot-dir", str(snaps), "--json", "snapshot"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert Path(out["snapshot"]).is_file() and out["rotated"] == []
    assert out["snapshot_dir"] == str(snaps)


def test_snapshot_requires_migrated_db(tmp_path):
    with pytest.raises(SystemExit):
        cli.main(["--db", str(tmp_path / "fc.db"), "--snapshot-dir", str(tmp_path), "snapshot"])


def test_snapshot_dir_from_config(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("FC_SNAPSHOT_DIR", raising=False)
    monkeypatch.delenv("FC_DB", raising=False)
    snaps = tmp_path / "snaps"
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f"[paths]\ndata_dir = '{tmp_path.as_posix()}'\nsnapshot_dir = '{snaps.as_posix()}'\n"
    )
    assert cli.main(["--config", str(cfg), "migrate", "--create"]) == 0
    capsys.readouterr()
    assert cli.main(["--config", str(cfg), "--json", "snapshot"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["snapshot_dir"] == str(snaps) and Path(out["snapshot"]).parent == snaps


def test_snapshot_without_snapshot_dir_errors(tmp_path, monkeypatch):
    monkeypatch.delenv("FC_SNAPSHOT_DIR", raising=False)
    dbp = str(tmp_path / "fc.db")
    cfg = tmp_path / "config.toml"
    cfg.write_text("[paths]\n")
    assert cli.main(["--db", dbp, "migrate", "--create"]) == 0
    with pytest.raises(SystemExit):
        cli.main(["--db", dbp, "--config", str(cfg), "snapshot"])


def test_restore_latest_json(tmp_path, capsys):
    dbp = tmp_path / "fc.db"
    snaps = tmp_path / "snaps"
    root = _make_root(tmp_path)
    assert cli.main(["--db", str(dbp), "migrate", "--create"]) == 0
    assert cli.main(["--db", str(dbp), "ingest", "--root", str(root)]) == 0
    assert cli.main(["--db", str(dbp), "--snapshot-dir", str(snaps), "snapshot"]) == 0
    # mutate the live index after the snapshot: the restore must roll it back
    (root / "b.pdf").write_bytes(b"beta")
    assert cli.main(["--db", str(dbp), "ingest", "--root", str(root)]) == 0
    capsys.readouterr()

    assert cli.main(
        ["--db", str(dbp), "--snapshot-dir", str(snaps), "--json", "restore", "latest"]
    ) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["row_counts"]["document"] == 1
    assert Path(out["rescue_copy"]).is_file()
    assert out["restored_from"].startswith(str(snaps))


def test_restore_dry_run_changes_nothing(tmp_path, capsys):
    dbp = tmp_path / "fc.db"
    snaps = tmp_path / "snaps"
    assert cli.main(["--db", str(dbp), "migrate", "--create"]) == 0
    assert cli.main(["--db", str(dbp), "--snapshot-dir", str(snaps), "snapshot"]) == 0
    before = dbp.read_bytes()
    capsys.readouterr()
    assert cli.main(
        ["--db", str(dbp), "--snapshot-dir", str(snaps), "--json", "restore", "latest",
         "--dry-run"]
    ) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True and out["integrity"] == "ok"
    assert dbp.read_bytes() == before
    assert not (tmp_path / "rescue").exists()


def test_restore_without_snapshots_errors(tmp_path):
    dbp = str(tmp_path / "fc.db")
    snaps = tmp_path / "snaps"
    snaps.mkdir()
    assert cli.main([ "--db", dbp, "migrate", "--create"]) == 0
    with pytest.raises(SystemExit):
        cli.main(["--db", dbp, "--snapshot-dir", str(snaps), "restore", "latest"])


def test_restore_invalid_snapshot_exits_two(tmp_path, capsys):
    dbp = tmp_path / "fc.db"
    bad = tmp_path / "filingcabinet-20260101T000000Z.db"
    bad.write_bytes(b"definitely not sqlite" * 20)
    assert cli.main(["--db", str(dbp), "migrate", "--create"]) == 0
    before = dbp.read_bytes()
    capsys.readouterr()
    assert cli.main(["--db", str(dbp), "restore", str(bad)]) == 2
    assert "error:" in capsys.readouterr().err
    assert dbp.read_bytes() == before


def test_restore_with_the_index_held_open_exits_two(tmp_path, capsys):
    """A held index is a routine Windows state; it must report, not raise a traceback."""
    snaps = tmp_path / "snaps"
    dbp = tmp_path / "fc.db"
    assert cli.main(["--db", str(dbp), "migrate", "--create"]) == 0
    assert cli.main(["--db", str(dbp), "--snapshot-dir", str(snaps), "snapshot"]) == 0

    reader = db.connect(dbp)  # stands in for a second `fc` run or a DB browser
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM document").fetchone()  # pins an older snapshot
    conn = db.connect(dbp)
    with conn:
        conn.execute(
            "INSERT INTO document (sha256, size_bytes, first_seen_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            ("c" * 64, 64, "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
        )
    conn.close()
    capsys.readouterr()
    try:
        argv = ["--db", str(dbp), "--snapshot-dir", str(snaps), "restore", "latest"]
        assert cli.main(argv) == 2
    finally:
        reader.close()

    assert "error:" in capsys.readouterr().err
    assert not (tmp_path / "rescue").exists()


def test_restore_from_the_live_db_path_exits_two_and_keeps_the_index(tmp_path, capsys):
    dbp = tmp_path / "fc.db"
    assert cli.main(["--db", str(dbp), "migrate", "--create"]) == 0
    before = dbp.read_bytes()
    capsys.readouterr()

    assert cli.main(["--db", str(dbp), "restore", str(dbp)]) == 2

    err = capsys.readouterr().err
    assert "error:" in err and "itself" in err
    assert dbp.read_bytes() == before
    assert not (tmp_path / "rescue").exists()


def _migrated_db(tmp_path, capsys):
    dbp = str(tmp_path / "fc.db")
    assert cli.main(["--db", dbp, "migrate", "--create"]) == 0
    capsys.readouterr()
    return dbp


def test_dupes_report_json_on_empty_index(tmp_path, capsys):
    dbp = _migrated_db(tmp_path, capsys)
    root = _make_root(tmp_path)
    assert cli.main(["--db", dbp, "--json", "dupes", "report", "--root", str(root)]) == 0
    out = json.loads(capsys.readouterr().out)
    for key in ("exact_groups", "exact_documents", "near", "subset", "queued"):
        assert out[key] == 0
    assert out["max_distance"] == dedup.DEFAULT_PHASH_MAX_DISTANCE
    assert out["root"] == str(root) and isinstance(out["phash_available"], bool)


def test_dupes_report_reports_exact_duplicates(tmp_path, capsys):
    dbp = _migrated_db(tmp_path, capsys)
    root = tmp_path / "docs"
    (root / "copy").mkdir(parents=True)
    (root / "a.pdf").write_bytes(b"alpha")
    (root / "copy" / "a.pdf").write_bytes(b"alpha")
    assert cli.main(["--db", dbp, "ingest", "--root", str(root)]) == 0
    capsys.readouterr()
    assert cli.main(["--db", dbp, "--json", "dupes", "report", "--root", str(root)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["exact_groups"] == 1 and out["exact_documents"] == 2


def test_dupes_report_requires_migrated_db(tmp_path):
    root = _make_root(tmp_path)
    with pytest.raises(SystemExit):
        cli.main(["--db", str(tmp_path / "fc.db"), "dupes", "report", "--root", str(root)])


def test_dupes_report_threshold_precedence(tmp_path, capsys):
    dbp = _migrated_db(tmp_path, capsys)
    root = _make_root(tmp_path)
    cfg = tmp_path / "config.toml"
    cfg.write_text("[dedup]\nphash_max_distance = 3\n")
    empty_cfg = tmp_path / "empty.toml"
    empty_cfg.write_text("[paths]\n")

    def report(*extra):
        argv = ["--db", dbp, "--json", *extra, "dupes", "report", "--root", str(root)]
        assert cli.main(argv) == 0
        return json.loads(capsys.readouterr().out)["max_distance"]

    assert report("--config", str(empty_cfg)) == dedup.DEFAULT_PHASH_MAX_DISTANCE
    assert report("--config", str(cfg)) == 3
    assert cli.main(
        ["--db", dbp, "--json", "--config", str(cfg), "dupes", "report", "--root", str(root),
         "--max-distance", "1"]
    ) == 0
    assert json.loads(capsys.readouterr().out)["max_distance"] == 1


def test_dupes_report_rejects_a_non_numeric_threshold(tmp_path, capsys):
    dbp = _migrated_db(tmp_path, capsys)
    root = _make_root(tmp_path)
    cfg = tmp_path / "config.toml"
    cfg.write_text('[dedup]\nphash_max_distance = "six"\n')
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--db", dbp, "--config", str(cfg), "dupes", "report", "--root", str(root)])
    assert "phash_max_distance" in str(excinfo.value)


def _two_documents(dbp):
    conn = db.connect(dbp)
    try:
        with conn:
            for sha in ("sha-a", "sha-b"):
                conn.execute(
                    "INSERT INTO document (sha256, size_bytes, page_count, first_seen_at, "
                    "updated_at) VALUES (?, 1, 1, '2026-01-01', '2026-01-01')",
                    (sha,),
                )
        return [r["document_id"] for r in conn.execute("SELECT document_id FROM document")]
    finally:
        conn.close()


def test_dupes_label_list_pair_export_round_trip(tmp_path, capsys):
    dbp = _migrated_db(tmp_path, capsys)
    a, b = _two_documents(dbp)

    assert cli.main(["--db", dbp, "--json", "dupes", "label", "--list"]) == 0
    assert json.loads(capsys.readouterr().out)["pending"] == []

    assert cli.main(
        ["--db", dbp, "--json", "dupes", "label", "--pair", str(a), str(b),
         "--kind", "near", "--verdict", "not-dup"]
    ) == 0
    recorded = json.loads(capsys.readouterr().out)
    assert recorded["verdict"] == "not_dup" and recorded["document_a"] == a

    assert cli.main(["--db", dbp, "--json", "dupes", "label", "--export"]) == 0
    labels = json.loads(capsys.readouterr().out)["labels"]
    assert len(labels) == 1 and labels[0]["kind"] == "near"


def test_dupes_label_pair_needs_kind_and_verdict(tmp_path, capsys):
    dbp = _migrated_db(tmp_path, capsys)
    a, b = _two_documents(dbp)
    with pytest.raises(SystemExit):
        cli.main(["--db", dbp, "dupes", "label", "--pair", str(a), str(b)])


@pytest.mark.skipif(ocr.pymupdf_version() is None, reason="optional `ocr` extra (PyMuPDF)")
def test_ocr_run_json_summary(tmp_path, capsys):
    """`a.pdf` is not really a PDF, so this also covers the unopenable-document path.

    Without PyMuPDF the run degrades to `skipped` before any document is opened, so the
    error count is only meaningful with the `ocr` extra installed (CI installs the bare package).
    """
    dbp = _migrated_db(tmp_path, capsys)
    root = _make_root(tmp_path)
    assert cli.main(["--db", dbp, "--json", "ingest", "--root", str(root)]) == 0
    capsys.readouterr()
    assert cli.main(["--db", dbp, "--json", "ocr", "run", "--root", str(root)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ladder"] == ["local", "vision"] and out["min_confidence"] == 0.75
    assert out["errors"] == 1 and out["documents"] == 0
    assert all(
        isinstance(out[key], int)
        for key in ("documents", "pages", "ok", "degraded", "errors")
    )


def test_ocr_ladder_from_config(tmp_path, capsys):
    dbp = _migrated_db(tmp_path, capsys)
    root = _make_root(tmp_path)
    cfg = tmp_path / "config.toml"
    cfg.write_text('[ocr]\nladder = ["local"]\nmin_confidence = 0.4\n')
    assert cli.main(
        ["--db", dbp, "--config", str(cfg), "--json", "ocr", "run", "--root", str(root)]
    ) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ladder"] == ["local"] and out["min_confidence"] == 0.4


def test_ocr_requires_migrated_db(tmp_path):
    root = _make_root(tmp_path)
    with pytest.raises(SystemExit):
        cli.main(["--db", str(tmp_path / "fc.db"), "ocr", "run", "--root", str(root)])


def test_ocr_submit_commits_agent_text(tmp_path, capsys):
    dbp = _migrated_db(tmp_path, capsys)
    document_id = _two_documents(dbp)[0]
    text_file = tmp_path / "page.txt"
    text_file.write_text("handwritten meter reading 41215", encoding="utf-8")
    assert cli.main(
        ["--db", dbp, "--json", "ocr", "submit", "--document", str(document_id),
         "--page", "1", "--text-file", str(text_file)]
    ) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ocr_source"] == "vision" and out["page"] == 1

    assert cli.main(["--db", dbp, "--json", "find", "meter reading"]) == 0
    hits = json.loads(capsys.readouterr().out)["hits"]
    assert [hit["document_id"] for hit in hits] == [document_id]


def test_ocr_submit_rejects_bad_input(tmp_path, capsys):
    dbp = _migrated_db(tmp_path, capsys)
    document_id = _two_documents(dbp)[0]
    text_file = tmp_path / "page.txt"
    text_file.write_text("   ", encoding="utf-8")
    with pytest.raises(SystemExit):
        cli.main(
            ["--db", dbp, "ocr", "submit", "--document", str(document_id),
             "--page", "1", "--text-file", str(text_file)]
        )
    with pytest.raises(SystemExit):
        cli.main(
            ["--db", dbp, "ocr", "submit", "--document", str(document_id),
             "--page", "1", "--text-file", str(tmp_path / "missing.txt")]
        )


def test_find_json_shape(tmp_path, capsys):
    dbp = _migrated_db(tmp_path, capsys)
    document_id = _two_documents(dbp)[0]
    conn = db.connect(dbp)
    try:
        with conn:
            conn.execute(
                "UPDATE document SET ocr_text = ? WHERE document_id = ?",
                ("Northwind invoice for office chairs", document_id),
            )
    finally:
        conn.close()

    assert cli.main(["--db", dbp, "--json", "find", "northwind", "--limit", "5"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["query"] == "northwind" and out["count"] == 1
    hit = out["hits"][0]
    assert set(hit) == {
        "document_id",
        "sha256",
        "rel_path",
        "mime",
        "page_count",
        "snippet",
        "rank",
    }
    assert hit["document_id"] == document_id and "[Northwind]" in hit["snippet"]

    assert cli.main(["--db", dbp, "--json", "find", "nothing-matches-this"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "query": "nothing-matches-this",
        "count": 0,
        "hits": [],
    }


def test_find_requires_migrated_db(tmp_path):
    with pytest.raises(SystemExit):
        cli.main(["--db", str(tmp_path / "fc.db"), "find", "anything"])


def test_doctor_json_reports_tesseract(tmp_path, capsys, monkeypatch):
    dbp = _migrated_db(tmp_path, capsys)
    monkeypatch.setattr(ocr, "tesseract_version", lambda: "tesseract v5.4.0")
    assert cli.main(["--db", dbp, "--json", "doctor"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert set(out) >= {"tesseract", "pymupdf", "ladder", "min_confidence", "db", "migrated"}
    assert out["tesseract"] == {"present": True, "version": "tesseract v5.4.0"}
    assert out["migrated"] is True

    monkeypatch.setattr(ocr, "tesseract_version", lambda: None)
    assert cli.main(["--db", dbp, "--json", "doctor"]) == 0  # absence is a report, not a failure
    out = json.loads(capsys.readouterr().out)
    assert out["tesseract"] == {"present": False, "version": None}


def test_doctor_without_a_database_still_reports(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("FC_DB", raising=False)
    cfg = tmp_path / "config.toml"
    cfg.write_text("[paths]\n")
    assert cli.main(["--config", str(cfg), "--json", "doctor"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert "db" not in out and out["pymupdf"]["present"] in (True, False)


def test_ingest_unaffected_by_fts_triggers(tmp_path, capsys):
    """The FTS update trigger is guarded, so a re-scan neither rewrites nor loses the index."""
    dbp = _migrated_db(tmp_path, capsys)
    root = _make_root(tmp_path)
    assert cli.main(["--db", dbp, "--json", "ingest", "--root", str(root)]) == 0
    capsys.readouterr()
    conn = db.connect(dbp)
    try:
        with conn:
            conn.execute("UPDATE document SET ocr_text = 'northwind invoice'")
    finally:
        conn.close()

    assert cli.main(["--db", dbp, "--json", "ingest", "--root", str(root)]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["unchanged"] == 1 and second["changed"] == 0

    assert cli.main(["--db", dbp, "--json", "find", "northwind"]) == 0
    assert json.loads(capsys.readouterr().out)["count"] == 1


# --- propose / classify (phase 5) --------------------------------------------------------

TAXONOMY_TOML = """
version = 1
doc_types = ["invoice"]

[parties.northwind]
display = "Northwind"
aliases = ["northwind ltd"]

[[rules]]
id = "northwind-invoice"
party = "northwind"
doc_type = "invoice"
any = ["invoice"]
folder = "Suppliers/Northwind"
priority = 100
"""


def _propose_fixture(tmp_path, monkeypatch, text=b"Northwind invoice no 7"):
    """A migrated index over a one-document root, plus a taxonomy file. Returns (db, root, tax)."""
    for name in ("FC_ROOT", "FC_DB", "FC_TAXONOMY", "FC_PLAN_DIR", "FC_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    dbp = str(tmp_path / "fc.db")
    root = tmp_path / "docs"
    root.mkdir()
    (root / "scan.pdf").write_bytes(text)
    tax = tmp_path / "taxonomy.toml"
    tax.write_text(TAXONOMY_TOML, encoding="utf-8")
    assert cli.main(["--db", dbp, "migrate", "--create"]) == 0
    assert cli.main(["--db", dbp, "ingest", "--root", str(root)]) == 0
    # ocr_text is phase 4's job; set it directly so the phase-5 tests do not need PyMuPDF.
    conn = db.connect(dbp)
    conn.execute("UPDATE document SET ocr_text = ?", ("Northwind invoice no 7 dated 2026-02-03",))
    conn.commit()
    conn.close()
    return dbp, root, tax


def test_propose_json_shape_and_plan_file(tmp_path, monkeypatch, capsys):
    dbp, root, tax = _propose_fixture(tmp_path, monkeypatch)
    plan_dir = tmp_path / "plans"
    capsys.readouterr()
    assert cli.main([
        "--db", dbp, "--json", "propose", "--root", str(root),
        "--taxonomy", str(tax), "--plan-dir", str(plan_dir),
    ]) == 0
    out = json.loads(capsys.readouterr().out)
    assert {"db", "root", "taxonomy", "taxonomy_exists", "taxonomy_rules", "template",
            "plan_id", "plan", "dry_run", "documents",
            "move", "noop", "unclassified", "collision", "errors", "rule_matched",
            "agent_matched", "entries"} <= set(out)
    entry = out["entries"][0]
    assert entry["provenance"] == "rule" and entry["rule_id"] == "northwind-invoice"
    assert entry["target_path"] == "Suppliers/Northwind/2026-02-03_Northwind_invoice.pdf"
    assert out["move"] == 1 and out["rule_matched"] == 1
    written = json.loads(Path(out["plan"]).read_text(encoding="utf-8"))
    assert written["plan_version"] == organize.PLAN_VERSION
    assert written["plan_id"] == out["plan_id"]
    assert {"current_mtime", "current_size"} <= set(written["entries"][0])


def test_propose_exits_zero_on_an_all_unclassified_corpus(tmp_path, monkeypatch, capsys):
    dbp, root, _ = _propose_fixture(tmp_path, monkeypatch)
    conn = db.connect(dbp)
    conn.execute("UPDATE document SET ocr_text = 'nothing recognisable'")
    conn.commit()
    conn.close()
    capsys.readouterr()
    assert cli.main([
        "--db", dbp, "--json", "propose", "--root", str(root),
        "--taxonomy", str(tmp_path / "absent.toml"), "--plan-dir", str(tmp_path / "plans"),
    ]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["unclassified"] == 1 and out["move"] == 0


def test_propose_dry_run_writes_no_file(tmp_path, monkeypatch, capsys):
    dbp, root, tax = _propose_fixture(tmp_path, monkeypatch)
    plan_dir = tmp_path / "plans"
    capsys.readouterr()
    assert cli.main([
        "--db", dbp, "--json", "propose", "--root", str(root), "--taxonomy", str(tax),
        "--plan-dir", str(plan_dir), "--dry-run",
    ]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True and out["plan"] is None
    assert not plan_dir.exists()


def test_propose_never_touches_the_document_tree(tmp_path, monkeypatch, capsys):
    dbp, root, tax = _propose_fixture(tmp_path, monkeypatch)
    before = sorted(p.name for p in root.rglob("*"))
    capsys.readouterr()
    assert cli.main([
        "--db", dbp, "--json", "propose", "--root", str(root), "--taxonomy", str(tax),
        "--plan-dir", str(tmp_path / "plans"),
    ]) == 0
    assert sorted(p.name for p in root.rglob("*")) == before


def test_propose_refuses_a_plan_dir_inside_the_document_root(tmp_path, monkeypatch, capsys):
    dbp, root, tax = _propose_fixture(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as exc:
        cli.main([
            "--db", dbp, "propose", "--root", str(root), "--taxonomy", str(tax),
            "--plan-dir", str(root / "plans"),
        ])
    assert "inside the document root" in str(exc.value)


def test_propose_refuses_an_out_path_inside_the_document_root(tmp_path, monkeypatch):
    dbp, root, tax = _propose_fixture(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as exc:
        cli.main([
            "--db", dbp, "propose", "--root", str(root), "--taxonomy", str(tax),
            "--out", str(root / "plan.json"),
        ])
    assert "inside the document root" in str(exc.value)


@pytest.mark.parametrize("sub", ["", "existing", "not/yet/there"])
@pytest.mark.parametrize("flag", ["--plan-dir", "--out"])
def test_propose_refuses_an_alias_spelling_inside_the_document_root(
    tmp_path, monkeypatch, alias_of, flag, sub
):
    r"""`\\?\C:\...` and `\\localhost\C$\...` name the same directory; neither gets in (#51)."""
    dbp, root, tax = _propose_fixture(tmp_path, monkeypatch)
    (root / "existing").mkdir()
    before = sorted(root.rglob("*"))
    target = root / sub / "plan.json" if flag == "--out" else root / sub
    with pytest.raises(SystemExit) as exc:
        cli.main([
            "--db", dbp, "propose", "--root", str(root), "--taxonomy", str(tax),
            flag, alias_of(target),
        ])
    assert "inside the document root" in str(exc.value)
    assert sorted(root.rglob("*")) == before


@pytest.mark.parametrize("flag", ["--plan-dir", "--out"])
def test_propose_refuses_a_plain_plan_path_when_the_root_is_an_alias(
    tmp_path, monkeypatch, alias_of, flag
):
    dbp, root, tax = _propose_fixture(tmp_path, monkeypatch)
    target = root / "plans" / "plan.json" if flag == "--out" else root / "plans"
    with pytest.raises(SystemExit) as exc:
        cli.main([
            "--db", dbp, "propose", "--root", alias_of(root), "--taxonomy", str(tax),
            flag, str(target),
        ])
    assert "inside the document root" in str(exc.value)
    assert not (root / "plans").exists()


@pytest.mark.parametrize("flag", ["--plan-dir", "--out"])
def test_propose_accepts_an_alias_spelling_outside_the_document_root(
    tmp_path, monkeypatch, alias_of, flag
):
    dbp, root, tax = _propose_fixture(tmp_path, monkeypatch)
    plan_dir = tmp_path / "docs-plans"  # shares the root's name as a prefix, and does not exist
    target = plan_dir / "plan.json" if flag == "--out" else plan_dir
    assert cli.main([
        "--db", dbp, "propose", "--root", str(root), "--taxonomy", str(tax),
        flag, alias_of(target),
    ]) == 0
    assert len(list(plan_dir.glob("*.json"))) == 1


@pytest.mark.parametrize("length", [241, 259, 260, 271])
@pytest.mark.parametrize("flag", ["--plan-dir", "--out"])
def test_propose_refuses_a_plan_path_inside_a_root_near_max_path(
    tmp_path, monkeypatch, long_root, flag, length
):
    dbp, _root, tax = _propose_fixture(tmp_path, monkeypatch)
    root = long_root(length)
    plan_dir = root / "plans" / "2026"  # two missing levels: one was already refused
    with pytest.raises(SystemExit) as exc:
        cli.main([
            "--db", dbp, "propose", "--root", str(root), "--taxonomy", str(tax),
            flag, str(plan_dir / "plan.json" if flag == "--out" else plan_dir),
        ])
    assert "inside the document root" in str(exc.value)
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("flag", ["--plan-dir", "--out"])
def test_propose_refuses_a_plan_path_inside_an_aliased_root_that_denies_listing(
    tmp_path, monkeypatch, alias_of, deny_listing, flag
):
    dbp, _root, tax = _propose_fixture(tmp_path, monkeypatch)
    root = tmp_path / "denied"
    root.mkdir()
    alias = alias_of(root)
    target = root / "new" / "plan.json" if flag == "--out" else root / "new"
    deny_listing(root)
    with pytest.raises(SystemExit) as exc:
        cli.main([
            "--db", dbp, "propose", "--root", alias, "--taxonomy", str(tax), flag, str(target),
        ])
    assert "inside the document root" in str(exc.value)
    assert not (root / "new").exists()


def _refused_plan_dir(plan_dir, root):
    """`resolve_plan_dir`'s undetermined refusal, checked for everything it has to say (#57)."""
    with pytest.raises(SystemExit) as caught:
        _plan_dir(plan_dir, root)
    message = str(caught.value.code)
    assert message.startswith("error: containment could not be determined")
    assert str(plan_dir) in message and str(root) in message
    assert "spell both paths as local paths" in message and "restore permission" in message
    assert "is inside" not in message
    return message


def _plan_dir(plan_dir, root):
    args = argparse.Namespace(config=None, db=None, out=None, plan_dir=str(plan_dir))
    return cli.resolve_plan_dir(args, Path(root))


def test_undetermined_plan_dir_says_so_and_the_advice_works(tmp_path, monkeypatch, fake_stat):
    """Both paths are local already, so only restoring the permission can help."""
    root = _make_root(tmp_path)
    fake_stat("docs", fake_stat.REFUSED)
    _refused_plan_dir(tmp_path / "plans", root)
    with pytest.raises(SystemExit, match="is inside the document root"):
        _plan_dir(root / "plans", root)
    monkeypatch.undo()
    assert _plan_dir(tmp_path / "plans", root) == tmp_path / "plans"


def test_unresolvable_plan_dir_is_undetermined(tmp_path, monkeypatch):
    root = _make_root(tmp_path)

    def resolve(self, strict=False):
        raise RuntimeError("Symlink loop")

    monkeypatch.setattr(Path, "resolve", resolve)
    _refused_plan_dir(tmp_path / "plans", root)


@pytest.mark.parametrize("denied", ["docs", "plans", "."])
def test_spelling_both_paths_locally_settles_a_real_denial(
    tmp_path, unc_alias, deny_listing, denied
):
    """One denial at a time: a denied directory below a denied one can defeat this step."""
    base = tmp_path / "shared"
    root, plans = base / "docs", base / "plans"
    for directory in (root, plans):
        directory.mkdir(parents=True)
        (directory / "file.txt").write_bytes(b"x")
    deny_listing(base / denied)
    if denied == "docs":
        _refused_plan_dir(plans, unc_alias(root))
    else:
        _refused_plan_dir(unc_alias(plans), root)
    assert _plan_dir(plans, root) == plans


def test_propose_requires_a_migrated_db(tmp_path, monkeypatch):
    monkeypatch.delenv("FC_DB", raising=False)
    root = tmp_path / "docs"
    root.mkdir()
    with pytest.raises(SystemExit):
        cli.main(["--db", str(tmp_path / "fc.db"), "propose", "--root", str(root)])


def test_taxonomy_path_precedence(tmp_path, monkeypatch, capsys):
    dbp, root, tax = _propose_fixture(tmp_path, monkeypatch)
    env_tax = tmp_path / "env.toml"
    env_tax.write_text(TAXONOMY_TOML, encoding="utf-8")
    cfg_tax = tmp_path / "cfg.toml"
    cfg_tax.write_text(TAXONOMY_TOML, encoding="utf-8")
    plan_dir = (tmp_path / "p").as_posix()
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f"[paths]\ntaxonomy = '{cfg_tax.as_posix()}'\nplan_dir = '{plan_dir}'\n",
        encoding="utf-8",
    )

    def taxonomy_used(*extra):
        capsys.readouterr()
        assert cli.main(["--db", dbp, "--config", str(cfg), "--json", "propose",
                         "--root", str(root), "--dry-run", *extra]) == 0
        return json.loads(capsys.readouterr().out)["taxonomy"]

    assert taxonomy_used("--taxonomy", str(tax)) == str(tax)  # flag wins
    monkeypatch.setenv("FC_TAXONOMY", str(env_tax))
    assert taxonomy_used("--taxonomy", str(tax)) == str(tax)  # flag still wins
    assert taxonomy_used() == str(env_tax)  # env beats config
    monkeypatch.delenv("FC_TAXONOMY")
    assert taxonomy_used() == str(cfg_tax)  # config last


def test_config_relative_paths_resolve_beside_the_config_file(tmp_path, monkeypatch):
    """Relative [paths] values mean "beside config.toml", not "beside the shell's cwd" (#18)."""
    for name in ("FC_ROOT", "FC_DB", "FC_TAXONOMY", "FC_PLAN_DIR", "FC_CONFIG",
                 "FC_SNAPSHOT_DIR"):
        monkeypatch.delenv(name, raising=False)
    instance = tmp_path / "instance"
    (instance / "docs").mkdir(parents=True)
    (instance / "data").mkdir()
    (instance / "taxonomy.toml").write_text(TAXONOMY_TOML, encoding="utf-8")
    cfg = instance / "config.toml"
    cfg.write_text(
        "[paths]\nroot = 'docs'\ndata_dir = 'data'\nsnapshot_dir = 'snapshots'\n"
        "taxonomy = 'taxonomy.toml'\nplan_dir = 'plans'\n",
        encoding="utf-8",
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)  # the failure this covers only shows up away from the config
    args = argparse.Namespace(config=str(cfg), db=None, root=None, snapshot_dir=None,
                              taxonomy=None, plan_dir=None, out=None)

    assert cli.resolve_taxonomy_path(args) == (instance / "taxonomy.toml").resolve()
    assert cli.resolve_db_path(args) == (instance / "data").resolve() / cli.DB_FILENAME
    assert cli.resolve_root(args) == (instance / "docs").resolve()
    assert cli.resolve_snapshot_dir(args) == (instance / "snapshots").resolve()
    assert cli.resolve_plan_dir(args, instance / "docs") == (instance / "plans").resolve()

    # An absent [paths].taxonomy still defaults to taxonomy.toml beside the config file.
    cfg.write_text("[paths]\nroot = 'docs'\n", encoding="utf-8")
    assert cli.resolve_taxonomy_path(args) == (instance / "taxonomy.toml").resolve()

    # A flag is a shell input: it stays relative to the working directory, made absolute.
    (elsewhere / "local.toml").write_text(TAXONOMY_TOML, encoding="utf-8")
    args.taxonomy = "local.toml"
    assert cli.resolve_taxonomy_path(args) == (elsewhere / "local.toml").resolve()


def test_propose_from_another_cwd_loads_the_config_relative_taxonomy(
    tmp_path, monkeypatch, capsys
):
    """The scaffolded `taxonomy = 'taxonomy.toml'` must classify from any cwd (#18)."""
    dbp, root, tax = _propose_fixture(tmp_path, monkeypatch)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f"[paths]\nroot = '{root.name}'\ntaxonomy = 'taxonomy.toml'\nplan_dir = 'plans'\n",
        encoding="utf-8",
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    capsys.readouterr()
    assert cli.main(["--db", dbp, "--config", str(cfg), "--json", "propose", "--dry-run"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["taxonomy"] == str(tax.resolve())
    assert out["taxonomy_exists"] is True and out["taxonomy_rules"] == 1
    assert out["rule_matched"] == 1 and out["unclassified"] == 0
    assert not (elsewhere / "taxonomy.toml").exists()  # nothing was created in the cwd


def test_propose_reports_the_taxonomy_it_loaded(tmp_path, monkeypatch, capsys):
    """An all-unclassified run caused by a missing rules file must be explainable (#18)."""
    dbp, root, tax = _propose_fixture(tmp_path, monkeypatch)
    absent = tmp_path / "absent.toml"
    capsys.readouterr()
    assert cli.main(["--db", dbp, "propose", "--root", str(root), "--taxonomy", str(absent),
                     "--plan-dir", str(tmp_path / "plans")]) == 0
    assert f"taxonomy: {absent.resolve()} (missing, 0 rules)" in capsys.readouterr().out

    assert cli.main(["--db", dbp, "propose", "--root", str(root), "--taxonomy", str(tax),
                     "--plan-dir", str(tmp_path / "plans")]) == 0
    assert f"taxonomy: {tax.resolve()} (1 rule(s))" in capsys.readouterr().out

    capsys.readouterr()
    assert cli.main(["--db", dbp, "--json", "propose", "--root", str(root), "--taxonomy",
                     str(absent), "--dry-run", "--plan-dir", str(tmp_path / "plans")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["taxonomy"] == str(absent.resolve())
    assert out["taxonomy_exists"] is False and out["taxonomy_rules"] == 0
    assert out["unclassified"] == 1


def test_malformed_taxonomy_exits_two_without_a_traceback(tmp_path, monkeypatch, capsys):
    dbp, root, tax = _propose_fixture(tmp_path, monkeypatch)
    tax.write_text('version = 1\n\n[[rules]]\nid = "r"\nregex = "(["\n', encoding="utf-8")
    assert cli.main(["--db", dbp, "propose", "--root", str(root), "--taxonomy", str(tax),
                     "--plan-dir", str(tmp_path / "plans")]) == 2
    captured = capsys.readouterr()
    assert captured.err.startswith("error: ") and "Traceback" not in captured.err


def test_naming_template_from_config_and_a_bad_value(tmp_path, monkeypatch, capsys):
    dbp, root, tax = _propose_fixture(tmp_path, monkeypatch)
    cfg = tmp_path / "config.toml"
    cfg.write_text('[naming]\ntemplate = "{party}-{doc_type}"\n', encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["--db", dbp, "--config", str(cfg), "--json", "propose", "--root", str(root),
                     "--taxonomy", str(tax), "--dry-run", "--plan-dir", str(tmp_path / "p")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["template"] == "{party}-{doc_type}"
    assert out["entries"][0]["target_name"] == "Northwind-invoice.pdf"

    cfg.write_text("[naming]\ntemplate = 5\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        cli.main(["--db", dbp, "--config", str(cfg), "propose", "--root", str(root),
                  "--taxonomy", str(tax), "--dry-run"])
    assert "[naming].template" in str(exc.value)


def test_classify_records_a_verdict_and_prints_a_rule_stanza(tmp_path, monkeypatch, capsys):
    dbp, root, tax = _propose_fixture(tmp_path, monkeypatch)
    conn = db.connect(dbp)
    document_id = conn.execute("SELECT document_id FROM document").fetchone()["document_id"]
    conn.close()
    capsys.readouterr()
    assert cli.main(["--db", dbp, "--json", "classify", "--document", str(document_id),
                     "--party", "Acme Mutual", "--doc-type", "policy", "--tag", "insurance",
                     "--note", "letterhead"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["provenance"] == "agent" and out["tags"] == ["insurance"]
    assert out["suggested_rule"].startswith("[[rules]]")

    # The verdict now outranks the rule that would otherwise have matched.
    assert cli.main(["--db", dbp, "--json", "propose", "--root", str(root), "--taxonomy",
                     str(tax), "--dry-run", "--plan-dir", str(tmp_path / "p")]) == 0
    entry = json.loads(capsys.readouterr().out)["entries"][0]
    assert entry["provenance"] == "agent" and "Acme_Mutual" in entry["target_name"]


def test_classify_rejects_an_unknown_document(tmp_path, monkeypatch):
    dbp, _, _ = _propose_fixture(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--db", dbp, "classify", "--document", "9999", "--party", "Acme"])
    assert "no document" in str(exc.value)


# --- apply / undo (phase 6) ---------------------------------------------------------------


def _planned(tmp_path, monkeypatch, capsys):
    """Propose over the phase-5 fixture and return (db, root, plan path, plan_id)."""
    dbp, root, tax = _propose_fixture(tmp_path, monkeypatch)
    capsys.readouterr()
    assert cli.main(["--db", dbp, "--json", "propose", "--root", str(root),
                     "--taxonomy", str(tax), "--plan-dir", str(tmp_path / "plans")]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["move"] == 1
    return dbp, root, Path(out["plan"]), out["plan_id"]


def test_apply_json_shape_and_exit_zero(tmp_path, monkeypatch, capsys):
    dbp, root, plan, plan_id = _planned(tmp_path, monkeypatch, capsys)
    assert cli.main(["--db", dbp, "--json", "apply", str(plan), "--root", str(root)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert {"db", "root", "plan_id", "entries", "moved", "reversed", "skipped", "ignored",
            "errors", "dry_run"} <= set(out)
    assert out["plan_id"] == plan_id and out["moved"] == 1 and out["errors"] == 0
    moved = out["entries"][0]
    assert moved["status"] == "moved" and moved["to_path"].startswith("Suppliers/Northwind/")
    assert (root / moved["to_path"]).is_file() and not (root / "scan.pdf").exists()


def test_apply_dry_run_moves_nothing(tmp_path, monkeypatch, capsys):
    dbp, root, plan, _ = _planned(tmp_path, monkeypatch, capsys)
    assert cli.main(["--db", dbp, "--json", "apply", str(plan), "--root", str(root),
                     "--dry-run"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True and out["moved"] == 1
    assert (root / "scan.pdf").is_file() and not (root / "Suppliers").exists()


def test_undo_json_shape_and_second_undo_is_a_noop(tmp_path, monkeypatch, capsys):
    dbp, root, plan, plan_id = _planned(tmp_path, monkeypatch, capsys)
    assert cli.main(["--db", dbp, "apply", str(plan), "--root", str(root)]) == 0
    capsys.readouterr()
    assert cli.main(["--db", dbp, "--json", "undo", plan_id, "--root", str(root)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["reversed"] == 1 and out["plan_id"] == plan_id
    assert (root / "scan.pdf").is_file()
    assert cli.main(["--db", dbp, "--json", "undo", plan_id, "--root", str(root)]) == 0
    again = json.loads(capsys.readouterr().out)
    assert again["reversed"] == 0 and again["entries"] == []


def test_apply_refuses_a_plan_built_for_another_root(tmp_path, monkeypatch, capsys):
    dbp, root, plan, _ = _planned(tmp_path, monkeypatch, capsys)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    assert cli.main(["--db", dbp, "apply", str(plan), "--root", str(elsewhere)]) == 2
    assert "may not retarget" in capsys.readouterr().err
    assert (root / "scan.pdf").is_file()


def test_apply_of_an_unusable_plan_exits_two_without_a_traceback(tmp_path, monkeypatch, capsys):
    dbp, root, plan, _ = _planned(tmp_path, monkeypatch, capsys)
    plan.write_text("{ not json", encoding="utf-8")
    assert cli.main(["--db", dbp, "apply", str(plan), "--root", str(root)]) == 2
    assert "not valid JSON" in capsys.readouterr().err


def test_apply_requires_a_migrated_db(tmp_path, monkeypatch, capsys):
    _, root, plan, _ = _planned(tmp_path, monkeypatch, capsys)
    with pytest.raises(SystemExit):
        cli.main(["--db", str(tmp_path / "absent.db"), "apply", str(plan), "--root", str(root)])


@pytest.mark.parametrize("argv", [["apply"], ["undo"]])
def test_apply_and_undo_refuse_to_run_without_their_argument(tmp_path, argv):
    """No implicit 'apply everything pending' - the plan/plan_id positional is required."""
    with pytest.raises(SystemExit) as exc:
        cli.main(["--db", str(tmp_path / "fc.db"), *argv])
    assert exc.value.code == 2


def test_undo_text_report_says_nothing_left_to_reverse(tmp_path, monkeypatch, capsys):
    dbp, root, plan, plan_id = _planned(tmp_path, monkeypatch, capsys)
    assert cli.main(["--db", dbp, "apply", str(plan), "--root", str(root)]) == 0
    assert cli.main(["--db", dbp, "undo", plan_id, "--root", str(root)]) == 0
    capsys.readouterr()
    assert cli.main(["--db", dbp, "undo", plan_id, "--root", str(root)]) == 0
    assert "nothing left to reverse" in capsys.readouterr().out


def _document_with_pending_page(dbp, sha: str, rel_path: str) -> int:
    """One indexed document whose only page is parked waiting for an agent."""
    conn = db.connect(dbp)
    try:
        with conn:
            conn.execute(
                "INSERT INTO document (sha256, size_bytes, page_count, first_seen_at, "
                "updated_at) VALUES (?, 1, 1, '2026-01-01', '2026-01-01')",
                (sha,),
            )
            document_id = int(
                conn.execute(
                    "SELECT document_id FROM document WHERE sha256 = ?", (sha,)
                ).fetchone()["document_id"]
            )
            conn.execute(
                "INSERT INTO occurrence (document_id, rel_path, mtime, size_bytes, seen_at) "
                "VALUES (?, ?, 0.0, 1, '2026-01-01')",
                (document_id, rel_path),
            )
            conn.execute(
                "INSERT INTO page_ocr (document_id, page_number, confidence, rung, status, "
                "updated_at) VALUES (?, 1, 0.0, 'vision', 'pending_vision', '2026-01-01')",
                (document_id,),
            )
        return document_id
    finally:
        conn.close()


def test_ocr_submit_drive_by_sha256_from_stdin(tmp_path, capsys, monkeypatch):
    dbp = _migrated_db(tmp_path, capsys)
    digest = "ab" * 32
    document_id = _document_with_pending_page(dbp, digest, "scans/bill.pdf")
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO("Drive text for the whole document\n\nImage labels: [document]\n"),
    )
    assert cli.main(
        ["--db", dbp, "--json", "ocr", "submit", "--source", "drive",
         "--sha256", digest, "--text-file", "-"]
    ) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["document_id"] == document_id and out["ocr_source"] == "drive"
    assert out["pages_marked"] == 1 and out["text_page"] == 1 and out["empty"] is False

    assert cli.main(["--db", dbp, "--json", "find", "whole document"]) == 0
    hits = json.loads(capsys.readouterr().out)["hits"]
    assert [hit["document_id"] for hit in hits] == [document_id]


def test_ocr_submit_drive_by_rel_path_text_line(tmp_path, capsys):
    dbp = _migrated_db(tmp_path, capsys)
    _document_with_pending_page(dbp, "cd" * 32, "scans/statement.pdf")
    text_file = tmp_path / "drive.txt"
    text_file.write_text("Drive statement text", encoding="utf-8")
    assert cli.main(
        ["--db", dbp, "ocr", "submit", "--source", "drive",
         "--rel-path", "scans/statement.pdf", "--text-file", str(text_file)]
    ) == 0
    assert "committed as drive across 1 page(s)" in capsys.readouterr().out

    # Nothing is pending any more: a re-submit is a reported no-op, not an error.
    assert cli.main(
        ["--db", dbp, "ocr", "submit", "--source", "drive",
         "--rel-path", "scans/statement.pdf", "--text-file", str(text_file)]
    ) == 0
    assert "no pending page(s); nothing committed" in capsys.readouterr().out


def test_ocr_submit_drive_rejects_page_and_ambiguous_title(tmp_path, capsys):
    dbp = _migrated_db(tmp_path, capsys)
    _document_with_pending_page(dbp, "ef" * 32, "scans/bill.pdf")
    text_file = tmp_path / "drive.txt"
    text_file.write_text("Drive text", encoding="utf-8")

    with pytest.raises(SystemExit):  # drive is document-level: --page makes no sense
        cli.main(
            ["--db", dbp, "ocr", "submit", "--source", "drive", "--rel-path",
             "scans/bill.pdf", "--page", "1", "--text-file", str(text_file)]
        )
    with pytest.raises(SystemExit):  # a bare title is ambiguous across Drive copies
        cli.main(
            ["--db", dbp, "ocr", "submit", "--source", "drive", "--rel-path", "bill.pdf",
             "--text-file", str(text_file)]
        )
    with pytest.raises(SystemExit):  # vision is per page
        cli.main(
            ["--db", dbp, "ocr", "submit", "--rel-path", "scans/bill.pdf",
             "--text-file", str(text_file)]
        )
    with pytest.raises(SystemExit):  # exactly one selector
        cli.main(
            ["--db", dbp, "ocr", "submit", "--document", "1", "--sha256", "ef" * 32,
             "--page", "1", "--text-file", str(text_file)]
        )
    with pytest.raises(SystemExit):
        cli.main(["--db", dbp, "ocr", "submit", "--page", "1", "--text-file", str(text_file)])


def test_ocr_submit_drive_empty_result_keeps_existing_text(tmp_path, capsys):
    dbp = _migrated_db(tmp_path, capsys)
    document_id = _document_with_pending_page(dbp, "12" * 32, "scans/faint.pdf")
    conn = db.connect(dbp)
    try:
        with conn:
            conn.execute(
                "UPDATE page_ocr SET text = 'weak local read', confidence = 0.535, "
                "ocr_source = 'local_tesseract' WHERE document_id = ?",
                (document_id,),
            )
    finally:
        conn.close()
    text_file = tmp_path / "empty.txt"
    text_file.write_text("   \n", encoding="utf-8")
    assert cli.main(
        ["--db", dbp, "--json", "ocr", "submit", "--source", "drive",
         "--document", str(document_id), "--text-file", str(text_file)]
    ) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["empty"] is True and out["pages_marked"] == 1 and out["text_page"] is None

    conn = db.connect(dbp)
    try:
        page = conn.execute(
            "SELECT text, confidence, ocr_source, status, note FROM page_ocr "
            "WHERE document_id = ?",
            (document_id,),
        ).fetchone()
    finally:
        conn.close()
    assert page["text"] == "weak local read" and page["confidence"] == 0.535
    assert (page["ocr_source"], page["status"], page["note"]) == (
        "local_tesseract",
        "skipped",
        "drive_empty",
    )


# --- the unattended drive rung: `ocr auth`, `ocr run`'s drive block, `doctor` -----------------

DRIVE_SECRET = "planted-secret-cli-zz9"


def _drive_instance(tmp_path, *, ladder='["local", "drive", "vision"]', extra=""):
    """A config with a local data_dir, a root, and the drive rung in the ladder."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    root = _make_root(tmp_path)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f"[paths]\ndata_dir = '{data_dir.as_posix()}'\nroot = '{root.as_posix()}'\n"
        f"snapshot_dir = '{(tmp_path / 'snapshots').as_posix()}'\n\n"
        f"[ocr]\nladder = {ladder}\n{extra}",
        encoding="utf-8",
    )
    return cfg, data_dir, root


def _plant_credentials(data_dir, *, token=True):
    from filingcabinet import drive

    (data_dir / drive.CLIENT_SECRET_FILENAME).write_text(
        json.dumps({"installed": {"client_secret": DRIVE_SECRET}}), encoding="utf-8"
    )
    if token:
        (data_dir / drive.TOKEN_FILENAME).write_text(
            json.dumps({"refresh_token": DRIVE_SECRET, "scopes": list(drive.SCOPES)}),
            encoding="utf-8",
        )


def test_ocr_auth_writes_the_token_to_data_dir(tmp_path, capsys, monkeypatch):
    from filingcabinet import drive

    monkeypatch.delenv("FC_ROOT", raising=False)
    monkeypatch.delenv("FC_SNAPSHOT_DIR", raising=False)
    cfg, data_dir, _root = _drive_instance(tmp_path)
    supplied = tmp_path / "client.json"
    supplied.write_text(json.dumps({"installed": {"client_secret": DRIVE_SECRET}}))

    class Creds:
        scopes = list(drive.SCOPES)

        def to_json(self):
            return json.dumps({"refresh_token": DRIVE_SECRET})

    monkeypatch.setattr(drive, "_run_installed_app_flow", lambda path, scopes: Creds())
    assert cli.main(
        ["--config", str(cfg), "--json", "ocr", "auth", "--client-secret", str(supplied)]
    ) == 0
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert out == {
        "token_path": str(data_dir / drive.TOKEN_FILENAME),
        "scopes": ["drive.file", "drive.readonly"],
    }
    assert DRIVE_SECRET not in captured.out + captured.err
    assert (data_dir / drive.TOKEN_FILENAME).is_file()


def test_ocr_auth_refuses_without_data_dir_or_under_a_synced_dir(tmp_path, monkeypatch):
    from filingcabinet import drive

    monkeypatch.delenv("FC_ROOT", raising=False)
    monkeypatch.delenv("FC_SNAPSHOT_DIR", raising=False)
    monkeypatch.setattr(
        drive, "_run_installed_app_flow", lambda *a: pytest.fail("the flow must not start")
    )
    bare = tmp_path / "bare.toml"
    bare.write_text("[paths]\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="data_dir"):
        cli.main(["--config", str(bare), "ocr", "auth"])

    root = tmp_path / "Drive"
    root.mkdir()
    synced = tmp_path / "synced.toml"
    synced.write_text(
        f"[paths]\nroot = '{root.as_posix()}'\n"
        f"data_dir = '{(tmp_path / 'drive' / 'fc-data').as_posix()}'\n",  # differs only in case
        encoding="utf-8",
    )
    supplied = tmp_path / "client.json"
    supplied.write_text("{}")
    with pytest.raises(SystemExit, match="Drive syncs"):
        cli.main(["--config", str(synced), "ocr", "auth", "--client-secret", str(supplied)])
    assert not (tmp_path / "drive" / "fc-data").exists()


def test_ocr_run_reports_the_drive_block_and_the_auth_hint(tmp_path, capsys, monkeypatch):
    from filingcabinet import drive

    cfg, data_dir, root = _drive_instance(tmp_path)
    dbp = _migrated_db(tmp_path, capsys)
    _plant_credentials(data_dir, token=False)
    monkeypatch.setattr(drive, "library_available", lambda: True)

    assert cli.main(
        ["--db", dbp, "--config", str(cfg), "--json", "ocr", "run", "--root", str(root)]
    ) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["drive"] == {
        "available": False,
        "reason": "token_missing",
        "status": "unavailable",
        "fetched": 0,
        "empty": 0,
        "failed": 0,
        "swept": 0,
        "delete_failures": 0,
        "hint": "filingcabinet ocr auth",
    }

    assert cli.main(["--db", dbp, "--config", str(cfg), "ocr", "run", "--root", str(root)]) == 0
    captured = capsys.readouterr()
    assert "drive: not authorized - run filingcabinet ocr auth" in captured.err
    assert "drive: unavailable (token_missing)" in captured.out
    assert DRIVE_SECRET not in captured.out + captured.err


def test_ocr_run_without_drive_in_the_ladder_has_no_drive_block(tmp_path, capsys):
    cfg, _data_dir, root = _drive_instance(tmp_path, ladder='["local", "vision"]')
    dbp = _migrated_db(tmp_path, capsys)
    assert cli.main(
        ["--db", dbp, "--config", str(cfg), "--json", "ocr", "run", "--root", str(root)]
    ) == 0
    assert "drive" not in json.loads(capsys.readouterr().out)


def test_doctor_reports_drive_presence_without_secrets(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("FC_DB", raising=False)
    cfg, data_dir, _root = _drive_instance(tmp_path)
    _plant_credentials(data_dir)

    assert cli.main(["--config", str(cfg), "--json", "doctor"]) == 0
    raw = capsys.readouterr().out
    report = json.loads(raw)["drive"]
    assert (report["client_secret"], report["token"]) == (True, True)
    assert report["scopes"] == ["drive.file", "drive.readonly"]
    assert report["temp_folder"] == "filingcabinet-ocr-tmp"
    # The default excludes do not cover the temp folder, and drive is in the ladder: warn.
    assert report["temp_folder_excluded"] is False
    assert any("filingcabinet-ocr-tmp" in warning for warning in report["warnings"])
    assert DRIVE_SECRET not in raw

    assert cli.main(["--config", str(cfg), "doctor"]) == 0
    text = capsys.readouterr().out
    assert "drive: library" in text and "client secret present, token present" in text
    assert "warning: temp folder" in text
    assert DRIVE_SECRET not in text


def test_doctor_temp_folder_check_uses_the_effective_excludes(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("FC_DB", raising=False)
    cfg, _data_dir, _root = _drive_instance(
        tmp_path, extra='\n[ingest]\nexclude = [".*", "FilingCabinet-OCR-*"]\n'
    )
    assert cli.main(["--config", str(cfg), "--json", "doctor"]) == 0
    report = json.loads(capsys.readouterr().out)["drive"]
    assert report["temp_folder_excluded"] is True and report["warnings"] == []
    assert (report["client_secret"], report["token"], report["scopes"]) == (False, False, [])


def test_doctor_warns_when_data_dir_is_synced(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("FC_DB", raising=False)
    root = _make_root(tmp_path)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f"[paths]\nroot = '{root.as_posix()}'\ndata_dir = '{(root / 'fc').as_posix()}'\n",
        encoding="utf-8",
    )
    assert cli.main(["--config", str(cfg), "--json", "doctor"]) == 0
    report = json.loads(capsys.readouterr().out)["drive"]
    assert report["data_dir_synced"] is True
    assert any("Drive syncs" in warning for warning in report["warnings"])


def test_doctor_says_when_data_dir_cannot_be_judged(tmp_path, capsys, monkeypatch, fake_stat):
    for name in ("FC_DB", "FC_ROOT", "FC_SNAPSHOT_DIR"):
        monkeypatch.delenv(name, raising=False)
    cfg, data_dir, root = _drive_instance(tmp_path)
    fake_stat("docs", fake_stat.REFUSED)
    assert cli.main(["--config", str(cfg), "--json", "doctor"]) == 0
    report = json.loads(capsys.readouterr().out)["drive"]
    assert report["data_dir_synced"] is True
    temp_folder, undetermined = report["warnings"]
    assert "temp folder" in temp_folder
    assert "containment could not be determined" in undetermined
    assert "treated as synced as a precaution" in undetermined
    assert str(data_dir) in undetermined and str(root) in undetermined
    assert not any("Drive syncs" in warning for warning in report["warnings"])


# --- [paths].inbox (#43) -----------------------------------------------------------------


def _inbox_instance(tmp_path, monkeypatch, inbox="docs/_inbox", extra=""):
    """A migrated instance: one document filed under the root, one in the inbox, neither indexed.

    ``inbox`` is the raw config value (None leaves the key out). Returns the leading CLI flags.
    """
    for name in ("FC_ROOT", "FC_DB", "FC_TAXONOMY", "FC_PLAN_DIR", "FC_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "docs" / "_inbox").mkdir(parents=True)
    (tmp_path / "docs" / "filed.pdf").write_bytes(b"filed")
    (tmp_path / "docs" / "_inbox" / "new.pdf").write_bytes(b"new")
    (tmp_path / "outside").mkdir()
    line = "" if inbox is None else f"inbox = {json.dumps(inbox)}\n"
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'[paths]\nroot = "docs"\ndata_dir = "data"\n{line}{extra}', encoding="utf-8")
    assert cli.main(["--config", str(cfg), "migrate", "--create"]) == 0
    return ["--config", str(cfg)]


def _json_run(capsys, base, *args):
    capsys.readouterr()
    assert cli.main([*base, "--json", *args]) == 0
    return json.loads(capsys.readouterr().out)


EXCLUDED = '[ingest]\nexclude = ["_IN*"]\n'
BAD_INBOXES = [
    pytest.param(None, "", "is not set", id="unset"),
    pytest.param("docs/nope", "", "not a directory", id="missing"),
    pytest.param("outside", "", "outside the document root", id="outside-root"),
    pytest.param("docs/_inbox", EXCLUDED, "[ingest].exclude", id="excluded"),
    pytest.param("docs/bad\u0000name", "", "", id="unresolvable"),
    pytest.param(5, "", "must be", id="not-a-string"),
]


def test_ingest_inbox_scans_only_the_inbox(tmp_path, monkeypatch, capsys):
    base = _inbox_instance(tmp_path, monkeypatch)
    out = _json_run(capsys, base, "ingest", "--inbox")
    assert (out["scanned"], out["new"]) == (1, 1)
    inbox = (tmp_path / "docs" / "_inbox").resolve()
    assert out["inbox"] == str(inbox)
    assert Path(out["root"]) == (tmp_path / "docs").resolve()

    capsys.readouterr()
    assert cli.main([*base, "ingest", "--inbox"]) == 0
    assert capsys.readouterr().out.startswith(f"{inbox}: scanned 1,")


def test_ingest_and_propose_without_the_flag_ignore_the_inbox(tmp_path, monkeypatch, capsys):
    base = _inbox_instance(tmp_path, monkeypatch, inbox="outside")  # invalid, and irrelevant
    ingested = _json_run(capsys, base, "ingest")
    assert list(ingested) == [
        "db", "root", "scanned", "new", "changed", "unchanged", "missing", "errors"]
    assert ingested["scanned"] == 2
    planned = _json_run(capsys, base, "propose", "--dry-run")
    assert "inbox" not in planned and planned["documents"] == 2


def test_propose_inbox_plans_only_inbox_paths(tmp_path, monkeypatch, capsys):
    base = _inbox_instance(tmp_path, monkeypatch)
    _json_run(capsys, base, "ingest")
    # A second copy of the already-filed document: planned from the inbox, not from its filing.
    (tmp_path / "docs" / "_inbox" / "again.pdf").write_bytes(b"filed")
    _json_run(capsys, base, "ingest", "--inbox")
    out = _json_run(capsys, base, "propose", "--inbox", "--dry-run")
    assert {e["current_path"] for e in out["entries"]} == {"_inbox/new.pdf", "_inbox/again.pdf"}
    assert out["inbox"] == str((tmp_path / "docs" / "_inbox").resolve())


def test_propose_skip_empty_writes_no_plan_without_documents(tmp_path, monkeypatch, capsys):
    base = _inbox_instance(tmp_path, monkeypatch)
    plans = tmp_path / "data" / "plans"
    out = _json_run(capsys, base, "propose", "--inbox", "--skip-empty")
    assert (out["documents"], out["plan"], out["dry_run"]) == (0, None, False)
    assert not list(plans.glob("*"))

    assert cli.main([*base, "propose", "--inbox", "--skip-empty"]) == 0
    assert "plan: not written (no documents)" in capsys.readouterr().out
    assert cli.main([*base, "propose", "--inbox", "--skip-empty", "--dry-run"]) == 0
    assert "plan: not written (--dry-run)" in capsys.readouterr().out

    wanted = tmp_path / "outside" / "plan.json"
    assert _json_run(capsys, base, "propose", "--skip-empty", "--out", str(wanted))["plan"] is None
    assert not wanted.exists()


def test_propose_skip_empty_still_plans_an_unclassified_document(tmp_path, monkeypatch, capsys):
    base = _inbox_instance(tmp_path, monkeypatch)
    _json_run(capsys, base, "ingest", "--inbox")
    out = _json_run(capsys, base, "propose", "--inbox", "--skip-empty")
    assert (out["documents"], out["unclassified"]) == (1, 1)
    assert Path(out["plan"]).is_file()


def test_propose_without_skip_empty_writes_an_empty_plan(tmp_path, monkeypatch, capsys):
    base = _inbox_instance(tmp_path, monkeypatch)
    out = _json_run(capsys, base, "propose", "--inbox")
    assert out["documents"] == 0
    assert Path(out["plan"]).is_file()


@pytest.mark.parametrize("verb", ["ingest", "propose"])
@pytest.mark.parametrize("inbox, extra, reason", BAD_INBOXES)
def test_inbox_flag_refuses_an_unusable_inbox(
    tmp_path, monkeypatch, capsys, verb, inbox, extra, reason
):
    base = _inbox_instance(tmp_path, monkeypatch, inbox=inbox, extra=extra)
    with pytest.raises(SystemExit) as excinfo:
        cli.main([*base, verb, "--inbox"])
    message = str(excinfo.value.code)
    assert message.startswith("error: ") and "[paths].inbox" in message and reason in message
    assert _json_run(capsys, base, "status")["documents"] == 0
    assert not (tmp_path / "data" / "plans").exists()


def test_inbox_is_checked_against_the_root_this_run_resolved(tmp_path, monkeypatch):
    base = _inbox_instance(tmp_path, monkeypatch)
    other = tmp_path / "outside"
    with pytest.raises(SystemExit) as excinfo:
        cli.main([*base, "ingest", "--inbox", "--root", str(other)])
    message = str(excinfo.value.code)
    assert str(other.resolve()) in message
    assert str((tmp_path / "docs" / "_inbox").resolve()) in message


def test_inbox_equal_to_the_root_behaves_like_the_plain_verbs(tmp_path, monkeypatch, capsys):
    base = _inbox_instance(tmp_path, monkeypatch, inbox="docs")
    assert _json_run(capsys, base, "ingest", "--inbox")["scanned"] == 2
    assert _json_run(capsys, base, "propose", "--inbox", "--dry-run")["documents"] == 2


def test_status_counts_documents_in_the_inbox(tmp_path, monkeypatch, capsys):
    base = _inbox_instance(tmp_path, monkeypatch)
    _json_run(capsys, base, "ingest")
    (tmp_path / "docs" / "_inbox" / "new copy.pdf").write_bytes(b"new")  # same document
    _json_run(capsys, base, "ingest")
    status = _json_run(capsys, base, "status")
    assert (status["documents"], status["inbox_documents"]) == (2, 1)
    assert cli.main([*base, "status"]) == 0
    assert capsys.readouterr().out.rstrip().endswith("2 document(s), 1 in inbox")


def test_status_counts_documents_with_whole_document_drive_text(tmp_path, capsys):
    dbp = str(tmp_path / "fc.db")
    assert _json_run(capsys, ["--db", dbp], "migrate", "--create")["created"] is True

    def status():
        count = _json_run(capsys, ["--db", dbp], "status")["drive_mixed_documents"]
        assert cli.main(["--db", dbp, "status"]) == 0
        return count, capsys.readouterr().out

    count, text = status()
    assert count == 0 and "drive text" not in text
    conn = db.connect(dbp)
    with conn:
        conn.execute(
            "INSERT INTO document (document_id, sha256, size_bytes, first_seen_at, updated_at) "
            "VALUES (1, 'x', 1, 'now', 'now')"
        )
        conn.execute(
            "INSERT INTO occurrence (document_id, rel_path, mtime, size_bytes, seen_at) "
            "VALUES (1, 'private name.pdf', 0.0, 1, 'now')"
        )
        for number, source in ((1, "local_text"), (2, "drive")):
            conn.execute(
                "INSERT INTO page_ocr (document_id, page_number, text, confidence, ocr_source, "
                "status, updated_at) VALUES (1, ?, 'words', 1.0, ?, 'ok', 'now')",
                (number, source),
            )
    conn.close()
    count, text = status()
    assert count == 1 and "1 with whole-document drive text beside other pages" in text
    assert "private name" not in text


def test_status_drive_count_is_null_without_the_ocr_tables(tmp_path, capsys):
    dbp = str(tmp_path / "fc.db")
    db.connect(dbp).close()  # a file with no schema at all
    assert _json_run(capsys, ["--db", dbp], "status")["drive_mixed_documents"] is None


@pytest.mark.parametrize("inbox, extra, _reason", BAD_INBOXES)
def test_status_inbox_count_is_null_when_unusable(
    tmp_path, monkeypatch, capsys, inbox, extra, _reason
):
    base = _inbox_instance(tmp_path, monkeypatch, inbox=inbox, extra=extra)
    assert _json_run(capsys, base, "status")["inbox_documents"] is None
    assert cli.main([*base, "status"]) == 0
    assert "in inbox" not in capsys.readouterr().out


def test_status_inbox_count_never_fails_the_verb(tmp_path, monkeypatch, capsys):
    base = _inbox_instance(tmp_path, monkeypatch)
    dbp = str(tmp_path / "data" / cli.DB_FILENAME)
    monkeypatch.setenv("FC_ROOT", str(tmp_path / "no-such-root"))
    assert _json_run(capsys, base, "status")["inbox_documents"] is None
    monkeypatch.delenv("FC_ROOT")
    # With --db, `status` never needed a readable config; it still must not.
    broken = tmp_path / "broken.toml"
    for text in ("[paths\n", "paths = 3\n"):
        broken.write_text(text, encoding="utf-8")
        out = _json_run(capsys, ["--db", dbp, "--config", str(broken)], "status")
        assert out["inbox_documents"] is None


@pytest.mark.parametrize("inbox", [None, "docs/_inbox"], ids=["inbox-unset", "inbox-set"])
@pytest.mark.parametrize("root", ["5", "true", '["docs"]'])
def test_unusable_root_value_never_fails_status_or_doctor(
    tmp_path, monkeypatch, capsys, root, inbox
):
    base = _inbox_instance(tmp_path, monkeypatch, inbox=inbox)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace('root = "docs"', f"root = {root}"),
        encoding="utf-8",
    )
    assert _json_run(capsys, base, "status")["inbox_documents"] is None
    warnings = _json_run(capsys, base, "doctor")["inbox"]["warnings"]
    assert len(warnings) == (0 if inbox is None else 1)
    assert all("no usable document root" in warning for warning in warnings)


@pytest.mark.parametrize("inbox, extra, reason", BAD_INBOXES[1:])
def test_doctor_warns_about_an_unusable_inbox(
    tmp_path, monkeypatch, capsys, inbox, extra, reason
):
    base = _inbox_instance(tmp_path, monkeypatch, inbox=inbox, extra=extra)
    report = _json_run(capsys, base, "doctor")["inbox"]
    assert len(report["warnings"]) == 1
    assert "[paths].inbox" in report["warnings"][0] and reason in report["warnings"][0]
    assert cli.main([*base, "doctor"]) == 0
    assert "warning: [paths].inbox" in capsys.readouterr().out


def test_doctor_reports_a_usable_and_an_unset_inbox(tmp_path, monkeypatch, capsys):
    base = _inbox_instance(tmp_path, monkeypatch)
    inbox = str((tmp_path / "docs" / "_inbox").resolve())
    assert _json_run(capsys, base, "doctor")["inbox"] == {"path": inbox, "warnings": []}
    assert cli.main([*base, "doctor"]) == 0
    assert f"inbox: {inbox} (ok)" in capsys.readouterr().out

    cfg = tmp_path / "config.toml"
    cfg.write_text('[paths]\nroot = "docs"\n', encoding="utf-8")
    assert _json_run(capsys, base, "doctor")["inbox"] == {"path": None, "warnings": []}
    assert cli.main([*base, "doctor"]) == 0
    assert "inbox: not set" in capsys.readouterr().out


# --- `ocr run --inbox` (#69) -------------------------------------------------------------

requires_pymupdf = pytest.mark.skipif(
    ocr.pymupdf_version() is None, reason="optional `ocr` extra (PyMuPDF)"
)


def _real_pdfs(tmp_path):
    """Replace `_inbox_instance`'s placeholder bytes with PDFs that open."""
    import fitz

    for name in ("filed.pdf", "_inbox/new.pdf"):
        doc = fitz.open()
        doc.new_page().insert_text((72, 100), f"Synthetic page for {name}")
        doc.save(tmp_path / "docs" / name)
        doc.close()


def _record_opens(tmp_path, monkeypatch):
    opened = []
    real_open = ocr._fitz.open
    root = (tmp_path / "docs").resolve()

    def record(path):
        opened.append(Path(path).relative_to(root).as_posix())
        return real_open(path)

    monkeypatch.setattr(ocr._fitz, "open", record)
    return opened


def test_ocr_run_inbox_limits_the_candidates(tmp_path, monkeypatch, capsys):
    base = _inbox_instance(tmp_path, monkeypatch)
    _json_run(capsys, base, "ingest")
    monkeypatch.setattr(ocr, "_fitz", None)  # the same answer with and without the `ocr` extra
    scoped = _json_run(capsys, base, "ocr", "run", "--inbox")
    plain = _json_run(capsys, base, "ocr", "run")
    assert (scoped["skipped"], plain["skipped"]) == (1, 2)
    assert list(scoped) == list(plain)  # no `inbox` key, unlike ingest and propose

    assert cli.main([*base, "ocr", "run", "--inbox"]) == 0
    inbox = (tmp_path / "docs" / "_inbox").resolve()
    assert capsys.readouterr().out.startswith(f"{inbox}: 0 document(s),")


@requires_pymupdf
def test_ocr_run_inbox_opens_only_the_inbox_path(tmp_path, monkeypatch, capsys):
    base = _inbox_instance(tmp_path, monkeypatch)
    _real_pdfs(tmp_path)
    _json_run(capsys, base, "ingest")
    opened = _record_opens(tmp_path, monkeypatch)
    out = _json_run(capsys, base, "ocr", "run", "--inbox")
    assert opened == ["_inbox/new.pdf"]
    assert (out["documents"], out["errors"]) == (1, 0)

    opened.clear()
    out = _json_run(capsys, base, "ocr", "run")
    assert sorted(opened) == ["_inbox/new.pdf", "filed.pdf"]
    assert (out["documents"], out["errors"]) == (2, 0)


@requires_pymupdf
def test_ocr_run_inbox_with_an_empty_inbox_opens_nothing(tmp_path, monkeypatch, capsys):
    base = _inbox_instance(tmp_path, monkeypatch)
    _real_pdfs(tmp_path)
    (tmp_path / "docs" / "_inbox" / "new.pdf").unlink()
    assert _json_run(capsys, base, "ingest")["new"] == 1  # filed.pdf, pending and out of scope
    opened = _record_opens(tmp_path, monkeypatch)
    out = _json_run(capsys, base, "ocr", "run", "--inbox")
    assert opened == []
    assert (out["documents"], out["errors"], out["skipped"]) == (0, 0, 0)


def _spy_on_ocr(monkeypatch):
    """Record calls to the engine and to the Drive session, running neither."""
    calls = []
    monkeypatch.setattr(
        ocr, "run_ocr", lambda *args, **kwargs: calls.append("run_ocr") or ocr.OcrSummary()
    )
    monkeypatch.setattr(
        cli.drive_mod, "open_session", lambda *args: calls.append("open_session")
    )
    return calls


DRIVE_IN_LADDER = '[ocr]\nladder = ["local", "drive"]\n'


@pytest.mark.parametrize("inbox, extra, reason", BAD_INBOXES)
def test_ocr_run_inbox_refuses_an_unusable_inbox(
    tmp_path, monkeypatch, capsys, inbox, extra, reason
):
    base = _inbox_instance(tmp_path, monkeypatch, inbox=inbox, extra=extra + DRIVE_IN_LADDER)
    calls = _spy_on_ocr(monkeypatch)
    messages = []
    for verb in (["ocr", "run"], ["propose"]):
        try:
            code = cli.main([*base, *verb, "--inbox"])
        except SystemExit as exc:
            code = exc.code
        messages.append(code)
    assert messages[0] == messages[1]
    assert str(messages[0]).startswith("error: ") and reason in messages[0]
    assert calls == []


def test_ocr_run_with_a_usable_inbox_reaches_drive_and_the_engine(tmp_path, monkeypatch, capsys):
    """The control for the refusals above: the same ladder does call both."""
    base = _inbox_instance(tmp_path, monkeypatch, extra=DRIVE_IN_LADDER)
    calls = _spy_on_ocr(monkeypatch)
    _json_run(capsys, base, "ocr", "run", "--inbox")
    assert calls == ["open_session", "run_ocr"]


@requires_pymupdf
def test_ocr_run_inbox_equal_to_the_root_covers_everything(tmp_path, monkeypatch, capsys):
    base = _inbox_instance(tmp_path, monkeypatch, inbox="docs")
    _real_pdfs(tmp_path)
    _json_run(capsys, base, "ingest")
    opened = _record_opens(tmp_path, monkeypatch)
    out = _json_run(capsys, base, "ocr", "run", "--inbox")
    assert sorted(opened) == ["_inbox/new.pdf", "filed.pdf"]
    assert (out["documents"], out["errors"]) == (2, 0)
