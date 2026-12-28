"""`locate`: sha256 to current paths and approved metadata (docs/Architecture_Interop.md §8).

Every index here is seeded by SQL under ``tmp_path``; no document is needed or created.
"""

import json

import pytest

from filingcabinet import cli, db, export, locate

STAMP = "2026-01-01T00:00:00.000000+00:00"
SHA_FULL, SHA_GONE, SHA_BARE, SHA_UNKNOWN = "a" * 64, "b" * 64, "c" * 64, "d" * 64
OCR_TEXT = "seeded ocr words"
FOUND_KEYS = ["sha256", "found", "doc_date", "party", "doc_type", "superseded_by", "occurrences"]


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    for name in ("FC_ROOT", "FC_DB", "FC_CONFIG", "FC_PLAN_DIR", "FC_SNAPSHOT_DIR",
                 "FC_TAXONOMY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)


def add_document(conn, sha256, *occurrences, doc_date=None, party=None, doc_type=None):
    """One document plus its ``(rel_path, missing_since)`` occurrences."""
    document_id = conn.execute(
        "INSERT INTO document (sha256, size_bytes, mime, doc_date, party, doc_type, detail, "
        "ocr_text, first_seen_at, updated_at) "
        "VALUES (?, 10, 'application/pdf', ?, ?, ?, 'widgets', ?, ?, ?)",
        (sha256, doc_date, party, doc_type, OCR_TEXT, STAMP, STAMP),
    ).lastrowid
    conn.executemany(
        "INSERT INTO occurrence (document_id, rel_path, mtime, size_bytes, seen_at, "
        "missing_since) VALUES (?, ?, 0, 10, ?, ?)",
        [(document_id, rel_path, STAMP, missing) for rel_path, missing in occurrences],
    )
    return document_id


def seed(conn):
    """FULL has metadata and two paths, GONE only a missing path, BARE no path at all."""
    full = add_document(
        conn, SHA_FULL, ("z/new.pdf", None), ("a/old.pdf", STAMP),
        doc_date="2025-12-31", party="acme", doc_type="invoice",
    )
    add_document(conn, SHA_GONE, ("gone.pdf", STAMP))
    add_document(conn, SHA_BARE)
    conn.commit()
    return full


@pytest.fixture()
def conn(tmp_path):
    connection = db.connect(tmp_path / "unit.db")
    db.migrate(connection)
    yield connection
    connection.close()


@pytest.fixture()
def index(tmp_path):
    path = tmp_path / "index.db"
    connection = db.connect(path)
    db.migrate(connection)
    seed(connection)
    connection.close()
    return path


def table_counts(conn):
    names = [row["name"] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
    )]
    return {name: conn.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0] for name in names}


# --- hashes ---------------------------------------------------------------------------------


def test_normalise_hashes():
    assert locate.normalise_hashes([f"  {'AB' * 32}\n", SHA_BARE]) == ["ab" * 32, SHA_BARE]


@pytest.mark.parametrize("bad", ["a" * 63, "a" * 65, "g" * 64, "", "a" * 12])
def test_normalise_hashes_rejects(bad):
    with pytest.raises(ValueError) as caught:
        locate.normalise_hashes([SHA_FULL, bad, SHA_BARE])
    message = str(caught.value)
    assert "sha256 2 " in message and repr(bad) in message
    assert "64-character hexadecimal" in message and "prefixes are not accepted" in message


# --- lookup ---------------------------------------------------------------------------------


def test_found_shape(conn):
    full = seed(conn)
    conn.execute(
        "INSERT INTO classification (document_id, party, doc_type, tags, provenance, "
        "created_at, updated_at) VALUES (?, 'unapproved', 'letter', '[\"t\"]', 'agent', ?, ?)",
        (full, STAMP, STAMP),
    )
    conn.commit()

    results = locate.locate(conn, [SHA_FULL])

    assert results == [{
        "sha256": SHA_FULL,
        "found": True,
        "doc_date": "2025-12-31",
        "party": "acme",
        "doc_type": "invoice",
        "superseded_by": None,
        "occurrences": [
            {"rel_path": "a/old.pdf", "missing_since": STAMP},
            {"rel_path": "z/new.pdf", "missing_since": None},
        ],
    }]
    assert list(results[0]) == FOUND_KEYS  # so no tags, ocr_text, size_bytes, detail or moves


def test_matches_export_manifest(conn, tmp_path):
    seed(conn)
    documents = export.build_manifest(conn, tmp_path)["documents"]
    results = locate.locate(conn, [document["sha256"] for document in documents])
    assert len(results) == len(documents) == 3
    for result, document in zip(results, documents):
        assert result.pop("found") is True
        assert result == {key: document[key] for key in result}


def test_not_found(conn):
    seed(conn)
    assert locate.locate(conn, [SHA_UNKNOWN]) == [{"sha256": SHA_UNKNOWN, "found": False}]


def test_only_occurrence_missing(conn):
    seed(conn)
    results = locate.locate(conn, [SHA_GONE])
    assert [result["found"] for result in results] == [True]
    assert results[0]["occurrences"] == [{"rel_path": "gone.pdf", "missing_since": STAMP}]


def test_receipt_distinguishable(conn):
    """The receipt rule (Interop §7) can be applied to the output alone."""
    add_document(conn, SHA_FULL, ("sender/doc.pdf", None), ("_inbox/doc.pdf", STAMP))
    add_document(conn, SHA_GONE, ("sender/two.pdf", None), ("_inbox/two.pdf", None))
    conn.commit()

    def received(result):
        return result["found"] and any(
            occurrence["missing_since"] is None and occurrence["rel_path"].startswith("_inbox/")
            for occurrence in result["occurrences"]
        )

    results = locate.locate(conn, [SHA_FULL, SHA_GONE])
    assert [result["found"] for result in results] == [True, True]
    assert [received(result) for result in results] == [False, True]


def test_no_occurrences(conn):
    seed(conn)
    results = locate.locate(conn, [SHA_BARE])
    assert [(result["found"], result["occurrences"]) for result in results] == [(True, [])]


def test_multiple_in_input_order(conn):
    seed(conn)
    results = locate.locate(conn, [SHA_GONE, SHA_UNKNOWN, SHA_FULL, SHA_GONE])
    assert [(result["sha256"], result["found"]) for result in results] == [
        (SHA_GONE, True), (SHA_UNKNOWN, False), (SHA_FULL, True), (SHA_GONE, True),
    ]
    assert results[0] == results[3]


def test_read_only(conn):
    seed(conn)
    counts, changes = table_counts(conn), conn.total_changes
    results = locate.locate(conn, [SHA_FULL, SHA_UNKNOWN])
    assert [result["found"] for result in results] == [True, False]
    assert conn.total_changes == changes
    assert not conn.in_transaction
    assert table_counts(conn) == counts


def test_partially_migrated_index(tmp_path):
    """Only 001 applied: `locate` answers, and creates nothing the index lacked."""
    connection = db.connect(tmp_path / "old.db")
    try:
        script = db.DEFAULT_MIGRATIONS_DIR / "001_init.sql"
        connection.executescript(script.read_text(encoding="utf-8"))
        add_document(connection, SHA_FULL, ("a.pdf", None))
        connection.commit()
        before = table_counts(connection)
        assert [r["found"] for r in locate.locate(connection, [SHA_FULL])] == [True]
        assert table_counts(connection) == before
    finally:
        connection.close()


# --- the verb -------------------------------------------------------------------------------


def test_unmigrated_refused(tmp_path, capsys):
    path = tmp_path / "bare.db"
    connection = db.connect(path)
    connection.execute("CREATE TABLE unrelated (x)")
    connection.commit()
    connection.close()
    assert cli.main(["--db", str(path), "locate", SHA_FULL]) == 2
    assert "not migrated" in capsys.readouterr().err


@pytest.mark.parametrize("before, after", [(["--json"], []), ([], ["--json"])])
def test_cli_json(index, capsys, before, after):
    hashes = [SHA_FULL.upper(), SHA_UNKNOWN]
    assert cli.main(["--db", str(index), *before, "locate", *hashes, *after]) == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert list(payload) == ["count", "results"]
    assert payload["count"] == 2
    assert [(r["sha256"], r["found"]) for r in payload["results"]] == [
        (SHA_FULL, True), (SHA_UNKNOWN, False),
    ]
    assert list(payload["results"][0]) == FOUND_KEYS
    assert OCR_TEXT not in out


def test_cli_unknown_exits_zero(index, capsys):
    assert cli.main(["--db", str(index), "locate", SHA_UNKNOWN]) == 0
    assert capsys.readouterr().out == f"{SHA_UNKNOWN} not found\n"


@pytest.mark.parametrize("hashes", [
    ["a" * 12], ["a" * 65], ["g" * 64], [""], [SHA_FULL, "a" * 63],
])
def test_cli_malformed(index, tmp_path, capsys, hashes):
    absent = tmp_path / "absent" / "index.db"
    for path in (index, absent):
        with pytest.raises(SystemExit) as caught:
            cli.main(["--db", str(path), "--json", "locate", *hashes])
        message = str(caught.value.code)
        assert message.startswith("error: sha256 ") and "64-character hexadecimal" in message
        assert capsys.readouterr().out == ""
    assert not absent.parent.exists()


def test_cli_text(index, capsys):
    hashes = [SHA_FULL, SHA_UNKNOWN, SHA_BARE]
    assert cli.main(["--db", str(index), "locate", *hashes]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"{SHA_FULL} found: a/old.pdf (missing since {STAMP}), z/new.pdf",
        f"{SHA_UNKNOWN} not found",
        f"{SHA_BARE} found: no known path",
    ]


def test_locate_text_names_what_superseded_a_document():
    result = {"sha256": SHA_FULL, "found": True, "superseded_by": None,
              "occurrences": [{"rel_path": "a.pdf", "missing_since": None}]}
    assert cli._locate_text(result) == f"{SHA_FULL} found: a.pdf"
    result["superseded_by"] = SHA_BARE
    assert cli._locate_text(result) == f"{SHA_FULL} found: a.pdf, superseded by {SHA_BARE}"
