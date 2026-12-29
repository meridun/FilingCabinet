"""`export`: the versioned JSON manifest sibling tools read (docs/Architecture_Interop.md §9).

Every manifest here is written under ``tmp_path``; none is ever committed.
"""

import json
import os
import shutil
import time
from datetime import datetime, timedelta, timezone

import pytest

from filingcabinet import cli, db, export, ingest

OLD = "2026-01-01T00:00:00.000000+00:00"
CUT = "2026-06-01T00:00:00.000000+00:00"
NEW = "2026-07-01T00:00:00.000000+00:00"
SHA_A, SHA_B, SHA_C = "a" * 64, "b" * 64, "c" * 64
OCR_TEXT = "seeded ocr words"
TAG = "seeded-tag"

TOP_KEYS = ["manifest_version", "generated_at", "root", "since", "documents"]
DOCUMENT_KEYS = ["sha256", "size_bytes", "mime", "doc_date", "party", "doc_type", "detail",
                 "superseded_by"]
MOVE_KEYS = ["plan_id", "from_path", "to_path", "applied_at", "undone_at"]


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    for name in ("FC_ROOT", "FC_DB", "FC_CONFIG", "FC_PLAN_DIR", "FC_SNAPSHOT_DIR",
                 "FC_TAXONOMY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)


def add_document(conn, sha256, *, first_seen_at=OLD, updated_at=OLD, ocr_text=None, **fields):
    cur = conn.execute(
        "INSERT INTO document (sha256, size_bytes, mime, doc_date, party, doc_type, detail, "
        "ocr_text, first_seen_at, updated_at) VALUES (?, 10, 'application/pdf', ?, ?, ?, ?, ?, "
        "?, ?)",
        (sha256, fields.get("doc_date"), fields.get("party"), fields.get("doc_type"),
         fields.get("detail"), ocr_text, first_seen_at, updated_at),
    )
    return cur.lastrowid


def add_occurrence(conn, document_id, rel_path, missing_since=None):
    conn.execute(
        "INSERT INTO occurrence (document_id, rel_path, mtime, size_bytes, seen_at, "
        "missing_since) VALUES (?, ?, 0, 10, ?, ?)",
        (document_id, rel_path, OLD, missing_since),
    )


def add_move(conn, document_id, plan_id, from_path, to_path, applied_at=OLD, undone_at=None):
    conn.execute(
        "INSERT INTO move_log (document_id, plan_id, from_path, to_path, applied_at, undone_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (document_id, plan_id, from_path, to_path, applied_at, undone_at),
    )


def seed(conn):
    """Two documents, inserted out of sha256 order: B is bare, A has the full history."""
    bare = add_document(conn, SHA_B)
    add_occurrence(conn, bare, "b.pdf")
    full = add_document(
        conn, SHA_A, ocr_text=OCR_TEXT, doc_date="2025-12-31", party="acme",
        doc_type="invoice", detail="widgets",
    )
    add_occurrence(conn, full, "z/new.pdf")
    add_occurrence(conn, full, "a/gone.pdf", missing_since=OLD)
    add_move(conn, full, "plan-1", "in.pdf", "tmp.pdf", undone_at=OLD)
    add_move(conn, full, "plan-2", "in.pdf", "z/new.pdf")
    conn.execute(
        "INSERT INTO classification (document_id, party, tags, provenance, created_at, "
        "updated_at) VALUES (?, 'unapproved', ?, 'agent', ?, ?)",
        (bare, json.dumps([TAG]), OLD, OLD),
    )
    conn.commit()


@pytest.fixture()
def conn(tmp_path):
    connection = db.connect(tmp_path / "unit.db")
    db.migrate(connection)
    yield connection
    connection.close()


class Instance:
    """A seeded index, a config file and a document root, all under ``tmp_path``."""

    def __init__(self, base, *, make_root=True, configured_root=True):
        self.base = base
        self.root = base / "docs"
        self.data = base / "data"
        self.config = base / "config.toml"
        self.db = self.data / cli.DB_FILENAME
        self.out = base / "exports" / "manifest.json"
        self.data.mkdir()
        if make_root:
            self.root.mkdir()
            (self.root / "b.pdf").write_bytes(b"beta")
        lines = ["[paths]", f"data_dir = '{self.data.as_posix()}'"]
        if configured_root:
            lines.append(f"root = '{self.root.as_posix()}'")
        self.config.write_text("\n".join(lines) + "\n", encoding="utf-8")
        connection = db.connect(self.db)
        db.migrate(connection)
        seed(connection)
        connection.close()

    def export(self, *args, out=None):
        return cli.main(["--config", str(self.config), "export",
                         "--out", str(out or self.out), *args])

    def manifest(self, *args):
        assert self.export(*args) == 0
        assert self.out.is_file(), "export wrote no manifest"
        return json.loads(self.out.read_text(encoding="utf-8"))

    def tree(self):
        """Every path below the instance, with file bytes: what a refusal must not change."""
        return {
            path.relative_to(self.base).as_posix(): path.read_bytes() if path.is_file() else None
            for path in self.base.rglob("*")
        }

    def refused(self, *args, out=None):
        """The export is refused with a CLI error and changes nothing; returns the message."""
        before = self.tree()
        with pytest.raises(SystemExit) as caught:
            self.export(*args, out=out)
        message = str(caught.value.code)
        assert message.startswith("error: ")
        assert self.tree() == before
        return message


@pytest.fixture()
def fc(tmp_path):
    return Instance(tmp_path)


# --- the manifest ---------------------------------------------------------------------------


def test_manifest_shape(fc):
    manifest = fc.manifest()
    assert list(manifest) == TOP_KEYS
    assert manifest["manifest_version"] == 1
    assert manifest["root"] == str(fc.root.resolve())
    assert manifest["since"] is None
    assert datetime.fromisoformat(manifest["generated_at"]).utcoffset() == timedelta(0)

    assert [doc["sha256"] for doc in manifest["documents"]] == [SHA_A, SHA_B]
    full, bare = manifest["documents"]
    for doc in (full, bare):
        assert list(doc) == [*DOCUMENT_KEYS, "occurrences", "moves"]
    assert {key: full[key] for key in DOCUMENT_KEYS} == {
        "sha256": SHA_A, "size_bytes": 10, "mime": "application/pdf", "doc_date": "2025-12-31",
        "party": "acme", "doc_type": "invoice", "detail": "widgets", "superseded_by": None,
    }
    assert full["occurrences"] == [
        {"rel_path": "a/gone.pdf", "missing_since": OLD},
        {"rel_path": "z/new.pdf", "missing_since": None},
    ]
    assert all(list(move) == MOVE_KEYS for move in full["moves"])
    assert [(m["plan_id"], m["undone_at"]) for m in full["moves"]] == [
        ("plan-1", OLD), ("plan-2", None),
    ]
    assert bare["party"] is None and bare["moves"] == []

    raw = fc.out.read_text(encoding="utf-8")
    assert "tags" not in raw and TAG not in raw and "unapproved" not in raw


def test_document_record_without_moves(conn):
    seed(conn)
    document = conn.execute("SELECT * FROM document WHERE sha256 = ?", (SHA_A,)).fetchone()
    document_id = document["document_id"]
    occurrences = export.load_occurrences(conn, document_id)
    assert list(occurrences) == [document_id]  # the single-document form loads only that one

    without = export.document_record(document, occurrences[document_id])
    assert list(without) == [*DOCUMENT_KEYS, "occurrences"]
    empty = export.document_record(document, occurrences[document_id], moves=[])
    assert empty == {**without, "moves": []}


def test_query_count_is_constant(conn):
    def selects():
        seen = []
        conn.set_trace_callback(seen.append)
        try:
            manifest = export.build_manifest(conn, "root")
        finally:
            conn.set_trace_callback(None)
        count = sum(statement.lstrip().upper().startswith("SELECT") for statement in seen)
        return count, len(manifest["documents"])

    seed(conn)
    assert selects() == (5, 2)
    for number in range(40):
        document_id = add_document(conn, f"{number:064d}")
        add_occurrence(conn, document_id, f"bulk/{number}.pdf")
        add_move(conn, document_id, "bulk", "x", f"bulk/{number}.pdf")
    conn.commit()
    assert selects() == (5, 42)


def test_no_ocr_text_by_default(fc):
    manifest = fc.manifest()
    assert manifest["documents"]
    assert all("ocr_text" not in doc for doc in manifest["documents"])
    assert OCR_TEXT not in fc.out.read_text(encoding="utf-8")


def test_include_text(fc):
    documents = fc.manifest("--include-text")["documents"]
    assert [doc["ocr_text"] for doc in documents] == [OCR_TEXT, None]


# --- --out refusals -------------------------------------------------------------------------


@pytest.mark.parametrize("force", [(), ("--force",)])
def test_out_under_root_refused(fc, force):
    for out in (fc.root / "m.json", fc.root / "new" / "m.json", "docs/m.json",
                "exports/../docs/m.json"):
        assert "inside the document root" in fc.refused(*force, out=out)


@pytest.mark.parametrize("force", [(), ("--force",)])
def test_out_under_config_root_refused_despite_fc_root(fc, monkeypatch, force):
    other = fc.base / "other"
    other.mkdir()
    monkeypatch.setenv("FC_ROOT", str(other))
    assert "inside the document root" in fc.refused(*force, out=fc.root / "m.json")
    assert "inside the document root" in fc.refused(*force, out=other / "m.json")


@pytest.mark.parametrize("force", [(), ("--force",)])
@pytest.mark.parametrize("name", ["b.pdf", "m.json", "new/m.json"])
def test_out_alias_under_root_refused(fc, alias_of, name, force):
    """Another spelling of a path inside the root never overwrites or adds a file there."""
    assert "inside the document root" in fc.refused(*force, out=alias_of(fc.root / name))


@pytest.mark.parametrize("force", [(), ("--force",)])
@pytest.mark.parametrize("name", ["b.pdf", "m.json", "new/m.json"])
def test_out_under_alias_configured_root_refused(fc, alias_of, name, force):
    text = fc.config.read_text(encoding="utf-8")
    aliased = text.replace(f"'{fc.root.as_posix()}'", f"'{alias_of(fc.root)}'")
    assert aliased != text
    fc.config.write_text(aliased, encoding="utf-8")
    assert "inside the document root" in fc.refused(*force, out=fc.root / name)


@pytest.mark.parametrize("force", [(), ("--force",)])
def test_out_alias_under_absent_root_refused(tmp_path, alias_of, force):
    fc = Instance(tmp_path, make_root=False)
    assert "inside the document root" in fc.refused(*force, out=alias_of(fc.root / "m.json"))
    assert not fc.root.exists()


def test_out_alias_outside_root_is_written(fc, alias_of):
    assert fc.export(out=alias_of(fc.out)) == 0
    assert json.loads(fc.out.read_text(encoding="utf-8"))["manifest_version"] == 1


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm"])
def test_out_alias_of_database_refused(fc, alias_of, suffix):
    """The sidecars are normally absent, so only their names can be compared."""
    out = alias_of(fc.db.with_name(fc.db.name + suffix))
    assert "index database" in fc.refused("--force", out=out)


def test_out_alias_of_absent_config_refused(fc, monkeypatch, alias_of):
    absent = fc.base / "absent.toml"
    monkeypatch.setenv("FC_ROOT", str(fc.root))
    monkeypatch.setenv("FC_DB", str(fc.db))
    before = fc.tree()
    with pytest.raises(SystemExit, match="config file"):
        cli.main(["--config", str(absent), "export", "--out", alias_of(absent), "--force"])
    assert fc.tree() == before


def test_out_through_link_into_root_refused(fc):
    link = fc.base / "looks-outside"
    try:
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(fc.root), str(link))  # needs no privilege
        else:
            link.symlink_to(fc.root, target_is_directory=True)
    except OSError:
        pytest.skip("this host cannot create directory links")
    assert "inside the document root" in fc.refused("--force", out=link / "m.json")


def test_out_symlink_in_root_writes_target(fc):
    target = fc.base / "outside.json"
    link = fc.root / "link.json"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("this host cannot create symlinks")
    listing = sorted(os.listdir(fc.root))
    assert fc.export(out=link) == 0
    assert link.is_symlink() and sorted(os.listdir(fc.root)) == listing
    assert json.loads(target.read_text(encoding="utf-8"))["manifest_version"] == 1


@pytest.mark.parametrize("force", [(), ("--force",)])
@pytest.mark.parametrize("suffix", ["", "-wal", "-shm"])
def test_out_is_database_refused(fc, suffix, force):
    message = fc.refused(*force, out=fc.db.with_name(fc.db.name + suffix))
    assert "index database" in message
    connection = db.connect(fc.db)
    try:
        assert connection.execute("SELECT COUNT(*) FROM document").fetchone()[0] == 2
    finally:
        connection.close()


@pytest.mark.parametrize("force", [(), ("--force",)])
def test_out_is_config_refused(fc, force):
    assert "config file" in fc.refused(*force, out=fc.config)


def test_out_is_absent_config_refused(fc, monkeypatch):
    """The config path is protected even when no file is there (everything set by env)."""
    absent = fc.base / "absent.toml"
    monkeypatch.setenv("FC_ROOT", str(fc.root))
    monkeypatch.setenv("FC_DB", str(fc.db))
    before = fc.tree()
    with pytest.raises(SystemExit, match="config file"):
        cli.main(["--config", str(absent), "export", "--out", str(absent), "--force"])
    assert fc.tree() == before


@pytest.fixture()
def undetermined(fc, monkeypatch):
    """Export under a faked stat, expecting the undetermined refusal; returns the message (#57).

    ``Instance.refused`` cannot be used: its snapshots would meet the fake too.
    """

    def refuse(fake, *args, out=None):
        before = fc.tree()
        fake()
        with pytest.raises(SystemExit) as caught:
            fc.export(*args, out=out)
        monkeypatch.undo()
        message = str(caught.value.code)
        assert message.startswith("error: containment could not be determined for --out ")
        assert str(out or fc.out) in message
        assert "spell both paths as local paths" in message and "is inside" not in message
        assert fc.tree() == before
        return message

    return refuse


@pytest.mark.parametrize("force", [(), ("--force",)])
def test_out_beside_an_unreadable_root_is_undetermined(fc, fake_stat, undetermined, force):
    message = undetermined(lambda: fake_stat("docs", fake_stat.REFUSED), *force)
    assert f"against the document root {fc.root}" in message


def test_unreadable_out_does_not_hide_the_undetermined_root(fc, fake_stat, undetermined):
    def fake():
        fake_stat("docs", fake_stat.REFUSED)
        fake_stat(fc.out.name, fake_stat.REFUSED)

    assert "against the document root" in undetermined(fake)


@pytest.mark.parametrize("force", [(), ("--force",)])
def test_out_beside_an_unreadable_sidecar_is_undetermined(fc, fake_stat, undetermined, force):
    wal = f"{cli.DB_FILENAME}-wal"
    message = undetermined(lambda: fake_stat(wal, fake_stat.REFUSED), *force)
    assert f"against the index database or its sidecar {fc.db}-wal" in message


@pytest.mark.parametrize("force", [(), ("--force",)])
def test_out_beside_an_unidentified_config_is_undetermined(
    fc, fake_stat, undetermined, unc_alias, force
):
    fc.config = unc_alias(fc.config)
    message = undetermined(lambda: fake_stat("config.toml", fake_stat.NO_IDS), *force)
    assert f"against the config file {fc.config}" in message


@pytest.mark.parametrize("target, expected", [
    ("docs/m.json", "is inside the document root {root}"),
    (f"data/{cli.DB_FILENAME}", "is the index database"),
    ("config.toml", "is the config file"),
])
def test_a_proven_target_wins_over_an_undetermined_root(
    fc, monkeypatch, fake_stat, target, expected
):
    other = fc.base / "other"
    other.mkdir()
    monkeypatch.setenv("FC_ROOT", str(other))
    before = fc.tree()
    fake_stat("other", fake_stat.REFUSED)
    with pytest.raises(SystemExit) as caught:
        fc.export("--force", out=fc.base / target)
    monkeypatch.undo()
    assert expected.format(root=fc.root) in str(caught.value.code)
    assert fc.tree() == before


@pytest.mark.parametrize("force", [(), ("--force",)])
def test_out_is_directory_refused(fc, force):
    directory = fc.base / "somewhere"
    directory.mkdir()
    (directory / "keep.txt").write_text("keep", encoding="utf-8")
    assert "not a regular file" in fc.refused(*force, out=directory)


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("data/drive_token.json", b'{"refresh_token": "synthetic"}'),
        ("plans/plan-1.json", b'{"plan_version": 1, "entries": []}'),
        ("blob.bin", b"\xff\xfe\x00\x01"),
        ("empty.json", b""),
    ],
)
def test_out_existing_non_manifest_refused(fc, monkeypatch, name, content):
    target = fc.base / name
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(content)
    monkeypatch.setattr(db, "connect", lambda *_: pytest.fail("the index was opened"))
    message = fc.refused(out=target)
    assert "not an export manifest" in message and "--force" in message


def test_out_existing_manifest_overwritten(fc):
    first = fc.manifest()
    connection = db.connect(fc.db)
    add_document(connection, SHA_C)
    connection.commit()
    connection.close()
    second = fc.manifest()
    assert len(first["documents"]) == 2 and len(second["documents"]) == 3


def test_force_overwrites_non_manifest(fc):
    fc.out.parent.mkdir()
    fc.out.write_text('{"plan_version": 1}', encoding="utf-8")
    assert fc.manifest("--force")["manifest_version"] == 1


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b'{"manifest_version": 1}', True),
        (b'{"manifest_version": 7, "documents": []}', True),
        (b'{"manifest_version": true}', False),
        (b'{"manifest_version": "1"}', False),
        (b'{"manifest_version": 1.0}', False),
        (b'[{"manifest_version": 1}]', False),
        (b'{"documents": []}', False),
        (b'{"manifest_version": 1', False),
        (b'{"manifest_version": 1, "x": "\xff"}', False),
        (b"[" * 200_000, False),
    ],
    ids=["v1", "higher", "bool", "string", "float", "array", "no-key", "bad-json", "bad-utf8",
         "deep-nesting"],
)
def test_is_manifest(tmp_path, content, expected):
    path = tmp_path / "candidate.json"
    path.write_bytes(content)
    assert export.is_manifest(path) is expected


def test_is_manifest_missing_file(tmp_path):
    assert export.is_manifest(tmp_path / "absent.json") is False


# --- the document root ----------------------------------------------------------------------


def test_root_not_mounted(tmp_path):
    fc = Instance(tmp_path, make_root=False)
    assert fc.manifest()["root"] == str(fc.root.resolve())
    assert "inside the document root" in fc.refused(out=fc.root / "sub" / "m.json")
    assert not fc.root.exists()


def test_no_root_flag(tmp_path, capsys):
    fc = Instance(tmp_path, configured_root=False)
    with pytest.raises(SystemExit) as caught:
        fc.export("--root", str(fc.root))
    assert caught.value.code == 2 and "--root" in capsys.readouterr().err
    message = fc.refused()
    assert "FC_ROOT" in message and "[paths].root" in message and "--root" not in message


# --- --since --------------------------------------------------------------------------------


def test_since_filters(conn):
    kept = {
        "first_seen_at": add_document(conn, "1" * 64, first_seen_at=NEW),
        "updated_at": add_document(conn, "2" * 64, updated_at=NEW),
        "missing_since": add_document(conn, "3" * 64),
        "applied_at": add_document(conn, "4" * 64),
        "undone_at": add_document(conn, "5" * 64),
        "boundary": add_document(conn, "6" * 64, updated_at=CUT),
        "unparseable": add_document(conn, "7" * 64, updated_at="not a time"),
        "no offset": add_document(conn, "8" * 64, updated_at="2026-01-01T00:00:00"),
    }
    older = add_document(conn, "9" * 64)
    add_occurrence(conn, kept["missing_since"], "gone.pdf", missing_since=NEW)
    add_occurrence(conn, kept["missing_since"], "still-here.pdf")
    add_move(conn, kept["applied_at"], "p1", "a", "b", applied_at=NEW)
    add_move(conn, kept["undone_at"], "p2", "c", "d", undone_at=NEW)
    add_occurrence(conn, older, "older.pdf", missing_since=OLD)
    add_move(conn, older, "p3", "e", "f", undone_at=OLD)
    conn.commit()

    manifest = export.build_manifest(conn, "root", since=datetime.fromisoformat(CUT))
    documents = {doc["sha256"][0]: doc for doc in manifest["documents"]}
    assert sorted(documents) == list("12345678")
    # A kept document is exported whole, not only the rows that changed.
    assert [o["rel_path"] for o in documents["3"]["occurrences"]] == [
        "gone.pdf", "still-here.pdf",
    ]


def test_since_after_file_vanishes(fc):
    connection = db.connect(fc.db)
    try:
        for name in ("doomed.pdf", "other.pdf"):
            (fc.root / name).write_bytes(name.encode())
        ingest.run_ingest(connection, fc.root)
        doomed = ingest.sha256_file(fc.root / "doomed.pdf")
        time.sleep(0.05)
        between = datetime.now(timezone.utc).isoformat()
        time.sleep(0.05)
        (fc.root / "doomed.pdf").unlink()
        ingest.run_ingest(connection, fc.root)
    finally:
        connection.close()
    documents = {doc["sha256"]: doc for doc in fc.manifest("--since", between)["documents"]}
    assert doomed in documents, "the document whose file vanished was not selected"
    (occurrence,) = documents[doomed]["occurrences"]
    assert occurrence["rel_path"] == "doomed.pdf" and occurrence["missing_since"] is not None


def test_since_field(fc):
    normalised = "2026-06-01T10:00:00.000000+00:00"
    assert fc.manifest("--since", "2026-06-01T10:00:00Z")["since"] == normalised
    assert fc.manifest("--since", "2026-06-01T12:00:00+02:00")["since"] == normalised
    generated_at = fc.manifest()["generated_at"]
    assert fc.manifest("--since", generated_at)["since"] == generated_at


def test_since_malformed(fc):
    for value in ("yesterday", "", "2026-13-01T00:00:00Z", "0001-01-01T00:00:00+05:00"):
        assert "--since" in fc.refused("--since", value)
    for value in ("2026-06-01", "2026-06-01T10:00:00"):
        assert "UTC offset" in fc.refused("--since", value)


# --- writing and side effects ---------------------------------------------------------------


def test_atomic_write_failure_leaves_no_partial(fc, monkeypatch):
    fc.manifest()
    before = fc.out.read_bytes()

    def broken(*_):
        raise OSError("target is held open")

    monkeypatch.setattr(os, "replace", broken)
    message = fc.refused()
    assert "cannot write export" in message and "target is held open" in message
    assert fc.out.read_bytes() == before
    assert os.listdir(fc.out.parent) == [fc.out.name]


def test_failed_serialization_leaves_no_file(tmp_path):
    with pytest.raises(TypeError):
        export.write_manifest({"documents": object()}, tmp_path / "out" / "m.json")
    assert os.listdir(tmp_path / "out") == []


def test_export_is_read_only(fc):
    def counts():
        connection = db.connect(fc.db)
        try:
            tables = [row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
            return {t: connection.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    for t in tables}
        finally:
            connection.close()

    rows, listing = counts(), sorted(os.listdir(fc.root))
    assert len(fc.manifest()["documents"]) == 2
    assert counts() == rows and sorted(os.listdir(fc.root)) == listing

    connection = db.connect(fc.db)
    try:
        before = connection.total_changes
        export.build_manifest(connection, fc.root)
        assert connection.total_changes == before
        assert not connection.in_transaction
    finally:
        connection.close()


def test_json_payload(fc, capsys):
    argv = ["--config", str(fc.config), "--json", "export", "--out", str(fc.out)]
    assert cli.main(argv) == 0
    assert json.loads(capsys.readouterr().out) == {
        "out": str(fc.out.resolve()), "documents": 2, "occurrences": 3, "moves": 2,
    }


def test_unmigrated_refused(fc, capsys):
    fc.db.unlink()
    connection = db.connect(fc.db)
    connection.execute("CREATE TABLE unrelated (x)")
    connection.commit()
    connection.close()
    assert fc.export() == 2
    assert "not migrated" in capsys.readouterr().err
    assert not fc.out.parent.exists()


def test_partially_migrated_index_exports(fc):
    older = fc.base / "migrations"
    older.mkdir()
    for path in sorted(db.DEFAULT_MIGRATIONS_DIR.glob("*.sql"))[:5]:
        shutil.copy(path, older)
    fc.db.unlink()
    connection = db.connect(fc.db)
    try:
        assert db.migrate(connection, older)[-1].startswith("005")
        add_document(connection, SHA_A)
        connection.commit()
    finally:
        connection.close()

    assert [doc["sha256"] for doc in fc.manifest()["documents"]] == [SHA_A]
    connection = db.connect(fc.db)
    try:
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'classification'").fetchone() is None
    finally:
        connection.close()


def test_a_superseded_document_names_its_merged_file(conn):
    seed(conn)
    part = conn.execute("SELECT document_id FROM document WHERE sha256 = ?", (SHA_A,)).fetchone()[0]
    move_id = conn.execute(
        "INSERT INTO move_log (document_id, plan_id, from_path, to_path, applied_at) "
        "VALUES (?, 'merge-1', 'a', 'b', 'now')", (part,)).lastrowid
    merge_id = conn.execute(
        "INSERT INTO merge_log (plan_id, merged_sha256, merged_path, page_count, page_runs, "
        "applied_at) VALUES ('merge-1', ?, 'm.pdf', 2, '[]', 'now')", ("f" * 64,)).lastrowid
    conn.execute("INSERT INTO merge_part VALUES (?, 1, ?, 1, ?)", (merge_id, part, move_id))
    conn.commit()

    def superseded():
        documents = export.build_manifest(conn, "root")["documents"]
        return {doc["sha256"]: doc["superseded_by"] for doc in documents}

    assert set(superseded().values()) == {None}  # interrupted: not superseded yet
    conn.execute("UPDATE merge_log SET completed_at = 'now'")
    conn.commit()
    assert {sha: by for sha, by in superseded().items() if by} == {SHA_A: "f" * 64}
    conn.execute("UPDATE merge_log SET undone_at = 'now'")
    conn.commit()
    assert set(superseded().values()) == {None}
