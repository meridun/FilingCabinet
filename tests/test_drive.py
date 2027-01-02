"""The Drive API seam behind the `drive` OCR rung: identity, temp copies, notes, secrets.

Every test runs on `FakeDriveClient` (tests/conftest.py) or on monkeypatched library calls -
no network, no real credential, and every "secret" is a synthetic marker string built here.
"""

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from filingcabinet import drive

SECRET_MARK = "planted-secret-zz9-plural-z-alpha"


def _credentials(data_dir: Path, *, scopes=drive.SCOPES) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / drive.CLIENT_SECRET_FILENAME).write_text(
        json.dumps({"installed": {"client_secret": SECRET_MARK}}), encoding="utf-8"
    )
    (data_dir / drive.TOKEN_FILENAME).write_text(
        json.dumps({"refresh_token": SECRET_MARK, "token": SECRET_MARK, "scopes": list(scopes)}),
        encoding="utf-8",
    )


# --- config ---------------------------------------------------------------------------------


def test_config_from_mapping_tolerates_bad_input():
    assert drive.DriveConfig.from_mapping(None) == drive.DriveConfig()
    assert drive.DriveConfig.from_mapping("nope") == drive.DriveConfig()
    config = drive.DriveConfig.from_mapping({"root_folder": "/Docs//Scans/", "temp_folder": 7})
    assert config.root_folder == "Docs/Scans" and config.root_parts == ("Docs", "Scans")
    assert config.temp_folder == drive.DEFAULT_TEMP_FOLDER
    assert drive.DriveConfig().root_parts == ()


@pytest.mark.parametrize(
    "name, valid",
    [
        ("filingcabinet-ocr-tmp", True),
        ("", False),
        (".", False),
        ("..", False),
        ("a/b", False),
        ("a\\b", False),
        ("tab\there", False),
        ("x" * 256, False),
    ],
)
def test_temp_folder_names_are_validated(name, valid):
    assert drive.DriveConfig(temp_folder=name).temp_folder_valid() is valid


def test_q_literal_escapes_backslash_then_quote():
    assert drive._q_literal("O'Brien") == "O\\'Brien"
    assert drive._q_literal("a\\b") == "a\\\\b"
    assert drive._q_literal("\\'") == "\\\\\\'"


# --- file identity --------------------------------------------------------------------------


def test_path_walk_resolves_through_root_folder_and_nested_path(fake_drive, drive_session):
    target = fake_drive.add_path("Docs/2026/scans/invoice.pdf", size=42)
    session = drive_session(drive.DriveConfig(root_folder="Docs"))
    assert session._resolve("2026/scans/invoice.pdf", 42) == target
    # Folder ids are memoised for the run: a second lookup walks only the last step.
    before = len(fake_drive.called("children"))
    assert session._resolve("2026/scans/invoice.pdf", 42) == target
    assert len(fake_drive.called("children")) == before + 1


def test_same_title_in_two_folders_resolves_by_folder_and_size(fake_drive, drive_session):
    scans = fake_drive.add_path("scans/invoice.pdf", size=10)
    fake_drive.add_path("archive/invoice.pdf", size=20)
    session = drive_session()
    assert session._resolve("scans/invoice.pdf", 10) == scans
    assert session._resolve("scans/invoice.pdf", 20) is None  # size mismatch is no match


def test_ambiguous_matches_are_refused(fake_drive, drive_session):
    folder = fake_drive.add_folder("root", "scans")
    fake_drive.add_file(folder, "invoice.pdf", size=10)
    fake_drive.add_file(folder, "invoice.pdf", size=10)
    session = drive_session()
    assert session._resolve("scans/invoice.pdf", 10) is None  # two size matches
    fake_drive.add_folder("root", "twins")
    fake_drive.add_folder("root", "twins")
    assert session._resolve("twins/a.pdf", 1) is None  # an ambiguous folder step
    assert session._resolve("../escape.pdf", 1) is None
    assert session._resolve("scans/invoice.pdf", None) is None


def test_fetch_tries_occurrences_in_order_then_not_found(fake_drive, drive_session):
    fake_drive.add_path("second/a.pdf", size=5, text="found it")
    session = drive_session()
    fetched = session.fetch([("first/a.pdf", 5), ("second/a.pdf", 5)])
    assert (fetched.text, fetched.note) == ("found it", None)
    missing = session.fetch([("nowhere/a.pdf", 5)])
    assert (missing.text, missing.note) == (None, drive.NOTE_NOT_FOUND)


def test_fetch_caps_the_occurrences_tried(fake_drive, drive_session):
    session = drive_session()
    many = [(f"d{n}/a.pdf", 1) for n in range(drive.MAX_OCCURRENCES + 3)]
    fake_drive.add_path(f"d{drive.MAX_OCCURRENCES + 1}/a.pdf", size=1, text="late")
    assert session.fetch(many).note == drive.NOTE_NOT_FOUND


# --- temporary copies -----------------------------------------------------------------------


def test_copy_lands_only_in_the_marked_folder_and_is_deleted(fake_drive, drive_session):
    source = fake_drive.add_path("scans/a.pdf", size=3, text="text layer")
    session = drive_session()
    assert session.fetch([("scans/a.pdf", 3)]).text == "text layer"
    assert session.fetch([("scans/a.pdf", 3)]).text == "text layer"

    folders = fake_drive.called("create_marked_folder")
    assert len(folders) == 1  # created once, then reused
    temp_ids = {
        node_id
        for node_id, node in fake_drive.nodes.items()
        if node["mark"] == drive.TEMP_FOLDER_MARK
    }
    assert len(temp_ids) == 1
    for call in fake_drive.called("copy_as_doc"):
        assert call[1] == source and call[2] in temp_ids
    # Every write is the folder, a copy into it, or the permanent delete of that copy.
    copies = [call for call in fake_drive.called("copy_as_doc")]
    deleted = {call[1] for call in fake_drive.called("delete")}
    assert len(deleted) == len(copies) == 2
    assert all(node["mark"] != drive.COPY_MARK for node in fake_drive.nodes.values())
    assert {call[0] for call in fake_drive.writes()} == set(
        ("create_marked_folder", "copy_as_doc", "delete")
    )
    assert source in fake_drive.nodes  # the document itself is never written


def test_existing_marked_folder_is_reused_not_recreated(fake_drive, drive_session):
    existing = fake_drive.add_folder(
        "root", drive.DEFAULT_TEMP_FOLDER, mark=drive.TEMP_FOLDER_MARK
    )
    fake_drive.add_folder("root", drive.DEFAULT_TEMP_FOLDER)  # same name, not ours
    fake_drive.add_path("a.pdf", size=1, text="x")
    session = drive_session()
    session.fetch([("a.pdf", 1)])
    assert fake_drive.called("create_marked_folder") == []
    assert fake_drive.called("copy_as_doc")[0][2] == existing


def test_failed_export_still_deletes_the_copy(fake_drive, drive_session):
    fake_drive.add_path("a.pdf", size=1, text="x")
    fake_drive.errors["export_text"] = drive.NOTE_CONVERT_FAILED
    session = drive_session()
    fetched = session.fetch([("a.pdf", 1)])
    assert fetched.note == drive.NOTE_CONVERT_FAILED
    exported = fake_drive.called("export_text")[0][1]
    # The finally ran: the copy that failed to export got the permanent delete, and is gone.
    assert fake_drive.calls[-1] == ("delete", exported)
    assert exported not in fake_drive.nodes


def test_failed_delete_is_counted_then_swept_next_run(fake_drive, drive_session):
    fake_drive.add_path("a.pdf", size=1, text="x")
    fake_drive.errors["delete"] = drive.NOTE_CONVERT_FAILED
    first = drive_session()
    assert first.fetch([("a.pdf", 1)]).text == "x"  # a stuck copy never fails the fetch
    assert first.delete_failures == 1
    assert sum(node["mark"] == drive.COPY_MARK for node in fake_drive.nodes.values()) == 1

    del fake_drive.errors["delete"]
    second = drive_session()
    later = datetime.now(timezone.utc) + drive.SWEEP_MIN_AGE + timedelta(minutes=1)
    assert second.sweep(later) == 1
    assert second.swept == 1
    assert all(node["mark"] != drive.COPY_MARK for node in fake_drive.nodes.values())


def test_sweep_deletes_only_marked_copies(fake_drive, drive_session):
    folder = fake_drive.add_folder("root", drive.DEFAULT_TEMP_FOLDER, mark=drive.TEMP_FOLDER_MARK)
    stray = fake_drive.add_file(folder, "fc-ocr-old", mark=drive.COPY_MARK)
    human = fake_drive.add_file(folder, "dropped-here-by-a-human.pdf")
    elsewhere = fake_drive.add_file("root", "marked-but-elsewhere", mark=drive.COPY_MARK)
    session = drive_session()
    assert session.sweep() == 1
    assert stray not in fake_drive.nodes
    assert human in fake_drive.nodes and elsewhere in fake_drive.nodes
    assert fake_drive.called("create_marked_folder") == []  # a sweep never creates a folder


def test_sweep_deletes_a_marked_copy_only_once_it_is_old_enough(fake_drive, drive_session):
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    folder = fake_drive.add_folder("root", drive.DEFAULT_TEMP_FOLDER, mark=drive.TEMP_FOLDER_MARK)

    def copy(created):
        return fake_drive.add_file(folder, "fc-ocr", mark=drive.COPY_MARK, created=created)

    recent = copy(now - timedelta(hours=24) + timedelta(seconds=1))
    undated = copy(None)
    future = copy(now + timedelta(hours=1))
    stray = copy(now - timedelta(hours=24))
    human = fake_drive.add_file(folder, "dropped-here-by-a-human.pdf")
    session = drive_session()
    assert session.sweep(now) == 1
    assert fake_drive.called("delete") == [("delete", stray)]
    assert {recent, undated, future, human} <= set(fake_drive.nodes)


def test_overlapping_sweep_leaves_a_copy_another_session_is_exporting(fake_drive, drive_session):
    fake_drive.add_path("a.pdf", size=1, text="text layer")
    first, second = drive_session(), drive_session()
    export = fake_drive.export_text

    def sweep_then_export(doc_id):
        assert second.sweep() == 0
        assert doc_id in fake_drive.nodes
        return export(doc_id)

    fake_drive.export_text = sweep_then_export
    assert first.fetch([("a.pdf", 1)]).text == "text layer"
    assert all(node["mark"] != drive.COPY_MARK for node in fake_drive.nodes.values())


@pytest.mark.parametrize(
    "value, created",
    [
        ("2026-01-02T03:04:05.000Z", datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)),
        (None, None),
        ("not a time", None),
        (20260102, None),
        ("2026-01-02T03:04:05", None),  # no zone: not comparable, so never old enough
    ],
)
def test_entry_reads_the_creation_time(value, created):
    entry = drive.GoogleDriveClient._entry({"id": "x", "createdTime": value})
    assert entry.created == created
    assert drive.GoogleDriveClient._entry({"id": "x"}).created is None


def test_marked_copies_ask_for_the_creation_time(tmp_path):
    asked = []

    class Files:
        def list(self, **kwargs):
            asked.append(kwargs)
            return self

        def execute(self):
            return {"files": [{"id": "copy", "createdTime": "2026-01-02T03:04:05.000Z"}]}

    client = drive.GoogleDriveClient(tmp_path / "token.json")
    client._drive = Files
    entries = client.marked_copies("folder")
    assert "createdTime" in asked[0]["fields"]
    assert [entry.id for entry in entries] == ["copy"]


def test_sweep_swallows_errors(fake_drive, drive_session):
    fake_drive.errors["marked_folders"] = drive.NOTE_OFFLINE
    session = drive_session()
    assert session.sweep() == 0
    assert session.tripped == drive.NOTE_OFFLINE


# --- uploaded pages -------------------------------------------------------------------------


@pytest.fixture()
def page_file(tmp_path):
    path = tmp_path / "page-2.pdf"
    path.write_bytes(b"%PDF-one-page")
    return path


def _marked_copies(fake) -> list[str]:
    return [key for key, node in fake.nodes.items() if node["mark"] == drive.COPY_MARK]


def test_a_page_is_uploaded_only_to_the_marked_folder_and_deleted(
    fake_drive, drive_session, page_file
):
    fake_drive.read_page = lambda path, data: f"read {path.name}"
    session = drive_session()
    for _ in range(2):
        assert session.fetch_page(page_file) == drive.DriveText("read page-2.pdf", None)
    (folder,) = [
        key for key, node in fake_drive.nodes.items() if node["mark"] == drive.TEMP_FOLDER_MARK
    ]
    assert fake_drive.called("upload_as_doc") == [("upload_as_doc", page_file, folder)] * 2
    assert fake_drive.uploads == [(page_file, b"%PDF-one-page")] * 2
    assert [call[0] for call in fake_drive.writes()] == [
        "create_marked_folder", "upload_as_doc", "delete", "upload_as_doc", "delete",
    ]
    assert _marked_copies(fake_drive) == []
    assert fake_drive.called("children") == []  # no lookup: the page is not a file on Drive


def test_a_failed_page_export_still_deletes_the_upload(fake_drive, drive_session, page_file):
    fake_drive.errors["export_text"] = drive.NOTE_CONVERT_FAILED
    session = drive_session()
    assert session.fetch_page(page_file) == drive.DriveText(None, drive.NOTE_CONVERT_FAILED)
    assert len(fake_drive.called("upload_as_doc")) == len(fake_drive.called("delete")) == 1
    assert _marked_copies(fake_drive) == []
    assert session.tripped is None  # an answer about this page; the next one is still asked


def test_a_page_upload_that_is_not_deleted_is_counted_then_swept(
    fake_drive, drive_session, page_file
):
    fake_drive.read_page = lambda path, data: "x"
    fake_drive.errors["delete"] = drive.NOTE_CONVERT_FAILED
    first = drive_session()
    assert first.fetch_page(page_file).text == "x"
    assert first.delete_failures == 1 and len(_marked_copies(fake_drive)) == 1

    del fake_drive.errors["delete"]
    later = datetime.now(timezone.utc) + drive.SWEEP_MIN_AGE + timedelta(minutes=1)
    assert drive_session().sweep(later) == 1
    assert _marked_copies(fake_drive) == []


@pytest.mark.parametrize("method", ["upload_as_doc", "export_text"])
def test_a_404_for_an_uploaded_page_is_an_outage_not_a_miss(
    fake_drive, drive_session, page_file, method
):
    fake_drive.errors[method] = drive.NOTE_NOT_FOUND
    session = drive_session()
    assert session.fetch_page(page_file) == drive.DriveText(None, drive.NOTE_OFFLINE)
    assert session.tripped == drive.NOTE_OFFLINE
    calls = len(fake_drive.calls)
    fake_drive.errors.clear()
    assert session.fetch_page(page_file).note == drive.NOTE_OFFLINE
    assert len(fake_drive.calls) == calls


def test_an_unavailable_session_uploads_nothing(fake_drive, page_file):
    session = drive.DriveSession(
        drive.DriveConfig(), fake_drive, reason=drive.REASON_TOKEN_MISSING
    )
    assert session.fetch_page(page_file) == drive.DriveText(None, "rung_unavailable:drive")
    assert fake_drive.calls == []


class _CreateService:
    """Stands in for `service.files()`: records each create, failing with the planted errors."""

    def __init__(self, *errors):
        self.errors = list(errors)
        self.created: list[dict] = []
        self.sent: list[bytes] = []

    def create(self, **kwargs):
        self.created.append(kwargs)
        return self

    def execute(self):
        self.sent.append(self.created[-1]["media_body"].stream.read())
        if self.errors:
            raise self.errors.pop(0)
        return {"id": "doc-1"}


@pytest.fixture()
def media_upload(google_errors, monkeypatch):
    """A stand-in `MediaIoBaseUpload` keeping its arguments, so the extra can be absent."""
    import types

    def media(stream, mimetype, chunksize, resumable):
        return types.SimpleNamespace(
            stream=stream, mimetype=mimetype, chunksize=chunksize, resumable=resumable
        )

    module = types.ModuleType("googleapiclient.http")
    module.MediaIoBaseUpload = media
    monkeypatch.setitem(sys.modules, "googleapiclient.http", module)


def _upload(tmp_path, service, page_file) -> str:
    client = drive.GoogleDriveClient(tmp_path / "token.json")
    client._drive = lambda: service
    return client.upload_as_doc(page_file, "folder-1")


def test_an_upload_asks_for_a_marked_google_doc(media_upload, tmp_path, page_file):
    service = _CreateService()
    assert _upload(tmp_path, service, page_file) == "doc-1"
    (request,) = service.created
    body = request["body"]
    assert body.pop("name").startswith("fc-ocr-")  # random: no document or page name
    assert body == {
        "parents": ["folder-1"],
        "mimeType": drive.GOOGLE_DOC_MIME,
        "appProperties": {drive.APP_PROPERTY_KEY: drive.COPY_MARK},
    }
    media = request["media_body"]
    assert (media.mimetype, media.chunksize, media.resumable) == ("application/pdf", -1, False)
    assert service.sent == [b"%PDF-one-page"]


@pytest.mark.parametrize("extra, resumable", [(0, False), (1, True)])
def test_an_upload_is_resumable_only_above_the_multipart_limit(
    media_upload, tmp_path, page_file, extra, resumable
):
    page_file.write_bytes(b"x" * (drive.MULTIPART_MAX_BYTES + extra))
    service = _CreateService()
    assert _upload(tmp_path, service, page_file) == "doc-1"
    assert service.created[0]["media_body"].resumable is resumable


def test_a_retried_upload_starts_from_the_first_byte(
    media_upload, recorded_sleep, tmp_path, page_file
):
    service = _CreateService(_http_error(503))
    assert _upload(tmp_path, service, page_file) == "doc-1"
    assert service.sent == [b"%PDF-one-page"] * 2
    assert len(recorded_sleep) == 1


@pytest.mark.parametrize("size", [1_000, drive.MULTIPART_MAX_BYTES + 1])
def test_an_upload_through_the_real_library(tmp_path, page_file, size):
    """The request the Google library builds, multipart and resumable, over canned HTTP."""
    pytest.importorskip("googleapiclient")
    from googleapiclient.discovery import build
    from googleapiclient.http import HttpMockSequence

    page_file.write_bytes(b"%PDF" + b"x" * (size - 4))
    replies = [({"status": "200"}, '{"id": "doc-1"}')]
    if size > drive.MULTIPART_MAX_BYTES:
        replies.insert(0, ({"status": "200", "location": "https://upload.invalid/1"}, ""))
    http = HttpMockSequence(replies)
    service = build("drive", "v3", http=http, static_discovery=True)
    assert _upload(tmp_path, service.files(), page_file) == "doc-1"
    uri, method, body, _headers = http.request_sequence[0]
    assert method == "POST" and "/upload/drive/v3/files" in uri
    text = body if isinstance(body, str) else bytes(body).decode("latin-1")
    assert drive.GOOGLE_DOC_MIME in text and drive.COPY_MARK in text
    assert ("uploadType=resumable" in uri) is (size > drive.MULTIPART_MAX_BYTES)


# --- notes and the breaker ------------------------------------------------------------------


@pytest.mark.parametrize(
    "method, note",
    [
        ("children", drive.NOTE_OFFLINE),
        ("children", drive.NOTE_UNAUTHENTICATED),
        ("copy_as_doc", drive.NOTE_QUOTA),
        ("copy_as_doc", drive.NOTE_CONVERT_FAILED),
        ("export_text", drive.NOTE_NOT_FOUND),
    ],
)
def test_client_errors_surface_as_their_note(fake_drive, drive_session, method, note):
    fake_drive.add_path("a.pdf", size=1, text="x")
    fake_drive.errors[method] = note
    fetched = drive_session().fetch([("a.pdf", 1)])
    assert (fetched.text, fetched.note) == (None, note)


def test_breaker_stops_calls_after_an_environment_failure(fake_drive, drive_session):
    fake_drive.add_path("a.pdf", size=1, text="x")
    fake_drive.errors["children"] = drive.NOTE_OFFLINE
    session = drive_session()
    assert session.fetch([("a.pdf", 1)]).note == drive.NOTE_OFFLINE
    calls = len(fake_drive.calls)
    del fake_drive.errors["children"]  # even once the network is back, this run stays off
    assert session.fetch([("a.pdf", 1)]).note == drive.NOTE_OFFLINE
    assert session.sweep() == 0
    assert len(fake_drive.calls) == calls
    assert session.status == drive.NOTE_OFFLINE


def test_quality_failures_do_not_trip_the_breaker(fake_drive, drive_session):
    fake_drive.add_path("b.pdf", size=1, text="y")
    session = drive_session()
    assert session.fetch([("a.pdf", 1)]).note == drive.NOTE_NOT_FOUND
    assert session.fetch([("b.pdf", 1)]).text == "y"
    assert session.tripped is None


class _Resp:
    def __init__(self, status):
        self.status = status


class _FakeHttpError(Exception):
    """The shape of googleapiclient's HttpError that `_map_error` reads: resp.status, content."""

    def __init__(self, status, content):
        super().__init__(f"https://example.invalid/{SECRET_MARK}")
        self.resp = _Resp(status)
        self.content = content


class _FakeRefreshError(Exception):
    pass


class _FakeTransportError(Exception):
    pass


@pytest.fixture()
def google_errors(monkeypatch):
    """Stand-in Google exception modules, so the mapping is tested with the extra absent."""
    import types

    modules = {
        "googleapiclient": types.ModuleType("googleapiclient"),
        "googleapiclient.errors": types.ModuleType("googleapiclient.errors"),
        "google": types.ModuleType("google"),
        "google.auth": types.ModuleType("google.auth"),
        "google.auth.exceptions": types.ModuleType("google.auth.exceptions"),
    }
    modules["googleapiclient.errors"].HttpError = _FakeHttpError
    modules["google.auth.exceptions"].RefreshError = _FakeRefreshError
    modules["google.auth.exceptions"].TransportError = _FakeTransportError
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)


def _http_error(status, reason=None):
    content = json.dumps(
        {"error": {"errors": [{"reason": reason}] if reason else [], "message": SECRET_MARK}}
    ).encode()
    return _FakeHttpError(status, content)


@pytest.mark.parametrize(
    "status, reason, note",
    [
        (401, None, drive.NOTE_UNAUTHENTICATED),
        (403, "insufficientPermissions", drive.NOTE_UNAUTHENTICATED),
        (403, "userRateLimitExceeded", drive.NOTE_QUOTA),
        (403, "storageQuotaExceeded", drive.NOTE_QUOTA),
        (429, None, drive.NOTE_QUOTA),
        (404, None, drive.NOTE_NOT_FOUND),
        (400, None, drive.NOTE_CONVERT_FAILED),
        (403, "cannotExportFile", drive.NOTE_CONVERT_FAILED),
        (500, None, drive.NOTE_OFFLINE),
        (503, None, drive.NOTE_OFFLINE),
    ],
)
def test_http_errors_map_to_notes(google_errors, status, reason, note):
    assert drive._map_error(_http_error(status, reason)) == note


def test_transport_and_refresh_errors_map_to_notes(google_errors):
    assert drive._map_error(TimeoutError()) == drive.NOTE_OFFLINE
    assert drive._map_error(ConnectionResetError()) == drive.NOTE_OFFLINE
    assert drive._map_error(RuntimeError(SECRET_MARK)) == drive.NOTE_CONVERT_FAILED
    assert drive._map_error(_FakeRefreshError("invalid_grant")) == drive.NOTE_UNAUTHENTICATED
    assert drive._map_error(_FakeTransportError("down")) == drive.NOTE_OFFLINE


def test_google_client_reduces_library_errors_to_a_bare_note(tmp_path):
    client = drive.GoogleDriveClient(tmp_path / "missing-token.json")

    def boom():
        raise RuntimeError(f"https://www.googleapis.com/drive/v3/files?key={SECRET_MARK}")

    with pytest.raises(drive.DriveError) as caught:
        client._call(boom)
    assert caught.value.note == drive.NOTE_CONVERT_FAILED
    assert SECRET_MARK not in str(caught.value) and caught.value.__cause__ is None


# --- transient-error retry ------------------------------------------------------------------


@pytest.fixture()
def recorded_sleep(monkeypatch):
    """Backoff is recorded, never waited."""
    delays = []
    monkeypatch.setattr(drive, "_sleep", delays.append)
    return delays


class _Flaky:
    """A library call that raises the planted exceptions in order, then returns ``value``."""

    def __init__(self, *exceptions, value="ok"):
        self.pending = list(exceptions)
        self.value = value
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.pending:
            raise self.pending.pop(0)
        return self.value


def test_one_transient_error_is_retried_then_succeeds(google_errors, recorded_sleep, tmp_path):
    client = drive.GoogleDriveClient(tmp_path / "token.json")
    flaky = _Flaky(_http_error(500, "internalError"))
    assert client._call(flaky) == "ok"
    assert flaky.calls == 2
    assert len(recorded_sleep) == 1
    assert drive.RETRY_BASE_S <= recorded_sleep[0] <= 2 * drive.RETRY_BASE_S


@pytest.mark.parametrize(
    "exc, note",
    [
        (_http_error(500, "internalError"), drive.NOTE_OFFLINE),
        (_http_error(502), drive.NOTE_OFFLINE),
        (_http_error(503, "backendError"), drive.NOTE_OFFLINE),
        (_http_error(504), drive.NOTE_OFFLINE),
        (_http_error(429, "rateLimitExceeded"), drive.NOTE_QUOTA),
        (_FakeTransportError(SECRET_MARK), drive.NOTE_OFFLINE),
        (TimeoutError(), drive.NOTE_OFFLINE),
        (ConnectionResetError(), drive.NOTE_OFFLINE),
    ],
)
def test_sustained_transient_errors_exhaust_the_attempts_then_map(
    google_errors, recorded_sleep, tmp_path, exc, note
):
    client = drive.GoogleDriveClient(tmp_path / "token.json")
    flaky = _Flaky(*[exc] * (drive.RETRY_ATTEMPTS + 2))
    with pytest.raises(drive.DriveError) as caught:
        client._call(flaky)
    assert caught.value.note == note
    assert flaky.calls == drive.RETRY_ATTEMPTS  # bounded: never one more
    assert len(recorded_sleep) == drive.RETRY_ATTEMPTS - 1
    assert recorded_sleep == sorted(recorded_sleep)  # exponential: each wait at least the last
    for attempt, delay in enumerate(recorded_sleep):
        base = drive.RETRY_BASE_S * 2**attempt
        assert base <= delay <= base + drive.RETRY_BASE_S  # jitter stays within one base step
    assert SECRET_MARK not in str(caught.value) and caught.value.__cause__ is None


@pytest.mark.parametrize(
    "exc, note",
    [
        (_http_error(401), drive.NOTE_UNAUTHENTICATED),
        (_http_error(403, "userRateLimitExceeded"), drive.NOTE_QUOTA),
        (_http_error(404), drive.NOTE_NOT_FOUND),
        (_http_error(400), drive.NOTE_CONVERT_FAILED),
        (_FakeRefreshError("invalid_grant"), drive.NOTE_UNAUTHENTICATED),
        (RuntimeError(SECRET_MARK), drive.NOTE_CONVERT_FAILED),
    ],
)
def test_non_transient_errors_are_not_retried(google_errors, recorded_sleep, tmp_path, exc, note):
    client = drive.GoogleDriveClient(tmp_path / "token.json")
    flaky = _Flaky(exc)
    with pytest.raises(drive.DriveError) as caught:
        client._call(flaky)
    assert caught.value.note == note
    assert flaky.calls == 1 and recorded_sleep == []


def test_a_drive_error_raised_inside_the_call_is_never_retried(recorded_sleep, tmp_path):
    client = drive.GoogleDriveClient(tmp_path / "token.json")
    flaky = _Flaky(drive.DriveError(drive.NOTE_UNAUTHENTICATED))  # what `_drive()` raises
    with pytest.raises(drive.DriveError) as caught:
        client._call(flaky)
    assert caught.value.note == drive.NOTE_UNAUTHENTICATED
    assert flaky.calls == 1 and recorded_sleep == []


class _FlakyCopyClient:
    """The fake Drive, with `copy_as_doc` going through the real client's retrying `_call`.

    Each planted library exception is raised by one `files.copy` attempt, in order; once the
    list is empty the fake's copy succeeds. Everything else is the plain fake.
    """

    def __init__(self, fake, *exceptions):
        self._fake = fake
        self._google = drive.GoogleDriveClient(Path("unused-token.json"))
        self.pending = list(exceptions)

    def __getattr__(self, name):
        return getattr(self._fake, name)

    def copy_as_doc(self, file_id, folder_id):
        def attempt():
            if self.pending:
                raise self.pending.pop(0)
            return self._fake.copy_as_doc(file_id, folder_id)

        return self._google._call(attempt)


def test_session_survives_one_transient_copy_failure_without_tripping(
    google_errors, recorded_sleep, fake_drive, drive_session
):
    fake_drive.add_path("scans/a.pdf", size=3, text="text layer")
    client = _FlakyCopyClient(fake_drive, _http_error(500, "internalError"))
    session = drive_session(client=client)
    fetched = session.fetch([("scans/a.pdf", 3)])
    assert (fetched.text, fetched.note) == ("text layer", None)
    assert session.tripped is None and session.status == "ok"
    assert len(recorded_sleep) == 1
    # The one copy that succeeded was exported and permanently deleted; nothing is left over.
    assert len(fake_drive.called("copy_as_doc")) == 1
    assert all(node["mark"] != drive.COPY_MARK for node in fake_drive.nodes.values())
    # The rung keeps working for the rest of the run.
    fake_drive.add_path("scans/b.pdf", size=4, text="more")
    assert session.fetch([("scans/b.pdf", 4)]).text == "more"


def test_session_trips_once_transient_copy_failures_exhaust_the_retries(
    google_errors, recorded_sleep, fake_drive, drive_session
):
    fake_drive.add_path("scans/a.pdf", size=3, text="text layer")
    client = _FlakyCopyClient(fake_drive, *[_http_error(500, "internalError")] * 10)
    session = drive_session(client=client)
    fetched = session.fetch([("scans/a.pdf", 3)])
    assert (fetched.text, fetched.note) == (None, drive.NOTE_OFFLINE)
    assert session.tripped == drive.NOTE_OFFLINE and session.status == drive.NOTE_OFFLINE
    assert len(client.pending) == 10 - drive.RETRY_ATTEMPTS  # exactly the bounded attempts
    assert len(recorded_sleep) == drive.RETRY_ATTEMPTS - 1
    assert fake_drive.called("copy_as_doc") == []  # the fake copy was never reached
    calls = len(fake_drive.calls)
    client.pending.clear()  # even once Drive recovers, this run stays off
    assert session.fetch([("scans/a.pdf", 3)]).note == drive.NOTE_OFFLINE
    assert len(fake_drive.calls) == calls
    assert SECRET_MARK not in json.dumps(session.as_dict())


# --- sessions -------------------------------------------------------------------------------


def test_open_session_reports_each_missing_piece(tmp_path, fake_drive, monkeypatch):
    factory = lambda token_path: fake_drive  # noqa: E731
    config = drive.DriveConfig()

    monkeypatch.setattr(drive, "library_available", lambda: False)
    assert drive.open_session(config, tmp_path).reason == drive.REASON_LIBRARY_MISSING
    assert drive.open_session(config, None, client_factory=factory).reason == (
        drive.REASON_DATA_DIR_UNSET
    )
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    assert drive.open_session(config, data_dir, client_factory=factory).reason == (
        drive.REASON_CLIENT_SECRET_MISSING
    )
    (data_dir / drive.CLIENT_SECRET_FILENAME).write_text("{}", encoding="utf-8")
    missing = drive.open_session(config, data_dir, client_factory=factory)
    assert missing.reason == drive.REASON_TOKEN_MISSING and missing.needs_auth
    assert missing.as_dict()["hint"] == drive.AUTH_COMMAND
    (data_dir / drive.TOKEN_FILENAME).write_text("{}", encoding="utf-8")
    bad_name = drive.open_session(
        drive.DriveConfig(temp_folder="a/b"), data_dir, client_factory=factory
    )
    assert bad_name.reason == drive.REASON_TEMP_FOLDER_INVALID

    usable = drive.open_session(config, data_dir, client_factory=factory)
    assert usable.available and usable.reason is None and usable.status == "ok"
    assert "hint" not in usable.as_dict()


def test_unavailable_session_never_calls_the_client(fake_drive):
    session = drive.DriveSession(drive.DriveConfig(), reason=drive.REASON_TOKEN_MISSING)
    assert session.fetch([("a.pdf", 1)]).note == "rung_unavailable:drive"
    assert session.sweep() == 0 and fake_drive.calls == []


# --- authorize ------------------------------------------------------------------------------


class _FakeCredentials:
    scopes = list(drive.SCOPES)

    def to_json(self):
        return json.dumps({"refresh_token": SECRET_MARK, "scopes": list(drive.SCOPES)})


@pytest.fixture()
def fake_flow(monkeypatch):
    calls = []

    def flow(secret_path, scopes):
        calls.append((Path(secret_path), tuple(scopes)))
        return _FakeCredentials()

    monkeypatch.setattr(drive, "_run_installed_app_flow", flow)
    return calls


def test_authorize_copies_the_secret_and_writes_the_token(tmp_path, fake_flow):
    supplied = tmp_path / "downloaded-client.json"
    supplied.write_text(json.dumps({"installed": {"client_secret": SECRET_MARK}}))
    data_dir = tmp_path / "data"
    result = drive.authorize(data_dir, client_secret=supplied, forbidden=[tmp_path / "root"])
    assert result == {
        "token_path": str(data_dir / drive.TOKEN_FILENAME),
        "scopes": ["drive.file", "drive.readonly"],
    }
    assert (data_dir / drive.CLIENT_SECRET_FILENAME).read_bytes() == supplied.read_bytes()
    assert json.loads((data_dir / drive.TOKEN_FILENAME).read_text())["refresh_token"] == (
        SECRET_MARK
    )
    assert fake_flow == [(data_dir / drive.CLIENT_SECRET_FILENAME, drive.SCOPES)]
    assert SECRET_MARK not in json.dumps(result)
    assert not [p for p in data_dir.iterdir() if p.name.endswith(".tmp")]  # atomic, no debris


def test_authorize_reuses_a_secret_already_in_data_dir(tmp_path, fake_flow):
    data_dir = tmp_path / "data"
    _credentials(data_dir)
    (data_dir / drive.TOKEN_FILENAME).unlink()
    drive.authorize(data_dir, forbidden=[])
    assert (data_dir / drive.TOKEN_FILENAME).is_file()


def test_authorize_without_a_secret_refuses(tmp_path, fake_flow):
    with pytest.raises(ValueError, match="client secret"):
        drive.authorize(tmp_path / "data", forbidden=[])
    with pytest.raises(ValueError, match="no client secret file"):
        drive.authorize(tmp_path / "data", client_secret=tmp_path / "absent.json", forbidden=[])
    assert fake_flow == []


@pytest.mark.parametrize("under", ["root", "snapshots"])
def test_authorize_refuses_a_data_dir_under_a_synced_dir(tmp_path, fake_flow, under):
    supplied = tmp_path / "client.json"
    supplied.write_text("{}")
    forbidden = [tmp_path / "root", tmp_path / "snapshots"]
    for data_dir in (tmp_path / under / "data", tmp_path / under.upper() / "data"):
        with pytest.raises(ValueError, match="Drive syncs"):
            drive.authorize(data_dir, client_secret=supplied, forbidden=forbidden)
        assert not data_dir.exists()  # refused before anything was written
    assert fake_flow == []


def test_authorize_refuses_an_alias_spelling_of_a_synced_dir(tmp_path, fake_flow, alias_of):
    supplied = tmp_path / "client.json"
    supplied.write_text("{}")
    root = tmp_path / "root"
    root.mkdir()
    for data_dir, parent in (
        (Path(alias_of(root / "data")), root),
        (root / "data", Path(alias_of(root))),
    ):
        with pytest.raises(ValueError, match="Drive syncs"):
            drive.authorize(data_dir, client_secret=supplied, forbidden=[parent])
    assert not (root / "data").exists()
    assert fake_flow == []


def test_authorize_refuses_an_alias_spelling_of_a_synced_dir_not_yet_created(
    tmp_path, fake_flow, alias_of
):
    supplied = tmp_path / "client.json"
    supplied.write_text("{}")
    root, snapshots = tmp_path / "root", tmp_path / "snapshots"
    root.mkdir()
    data_dir = Path(alias_of(snapshots / "data"))
    with pytest.raises(ValueError, match="Drive syncs"):
        drive.authorize(data_dir, client_secret=supplied, forbidden=[root, snapshots])
    assert not snapshots.exists()
    assert fake_flow == []


@pytest.mark.parametrize("length", [241, 259, 260, 271])
def test_authorize_refuses_a_data_dir_in_a_synced_dir_near_max_path(
    tmp_path, fake_flow, long_root, length
):
    supplied = tmp_path / "client.json"
    supplied.write_text("{}")
    root = long_root(length)
    with pytest.raises(ValueError, match="Drive syncs"):
        drive.authorize(root / "a" / "b", client_secret=supplied, forbidden=[root])
    assert list(root.iterdir()) == []
    assert fake_flow == []


@pytest.mark.parametrize("below", ["", "snap-not-yet"])
def test_authorize_refuses_a_data_dir_in_an_aliased_synced_dir_that_denies_listing(
    tmp_path, fake_flow, alias_of, deny_listing, below
):
    supplied = tmp_path / "client.json"
    supplied.write_text("{}")
    denied = tmp_path / "denied"
    denied.mkdir()
    synced = Path(alias_of(denied / below))
    deny_listing(denied)
    with pytest.raises(ValueError, match="Drive syncs"):
        drive.authorize(
            denied / below / "cred", client_secret=supplied, forbidden=[synced]
        )
    assert not (denied / below / "cred").exists()
    assert fake_flow == []


def _refused_authorize(data_dir, supplied, forbidden):
    with pytest.raises(ValueError) as caught:
        drive.authorize(data_dir, client_secret=supplied, forbidden=forbidden)
    assert not data_dir.exists()
    return str(caught.value)


def test_authorize_says_when_containment_cannot_be_determined(tmp_path, fake_flow, fake_stat):
    supplied = tmp_path / "client.json"
    supplied.write_text("{}")
    root, snapshots, data_dir = (tmp_path / name for name in ("root", "snapshots", "data"))
    root.mkdir()
    fake_stat("root", fake_stat.REFUSED)
    message = _refused_authorize(data_dir, supplied, [snapshots, root])
    assert message.startswith("containment could not be determined")
    assert str(data_dir) in message and f"the Drive-synced directory {root}" in message
    assert "spell both paths as local paths" in message
    assert "Drive syncs" not in message and "is inside" not in message

    proven = _refused_authorize(snapshots / "data", supplied, [root, snapshots])
    assert f"is inside {snapshots}, which Drive syncs" in proven
    # Differs only in case from the unreadable directory: the strings still prove it.
    assert "Drive syncs" in _refused_authorize(tmp_path / "ROOT" / "data", supplied, [root])
    assert fake_flow == []


def test_unresolvable_data_dir_is_undetermined(tmp_path, fake_flow, monkeypatch):
    """A symlink loop raises RuntimeError before Python 3.13; it must refuse, not crash."""
    # Load db.py now: it resolves its own path at import, which the patch below would break.
    from filingcabinet import ingest  # noqa: F401

    supplied = tmp_path / "client.json"
    supplied.write_text("{}")

    def resolve(self, strict=False):
        raise RuntimeError("Symlink loop")

    monkeypatch.setattr(Path, "resolve", resolve)
    data_dir, root = tmp_path / "data", tmp_path / "root"
    message = _refused_authorize(data_dir, supplied, [root])
    assert message.startswith("containment could not be determined")
    report = drive.doctor_report(drive.DriveConfig(), data_dir, excludes=(), forbidden=[root])
    assert report["data_dir_synced"] is True
    assert "containment could not be determined" in " ".join(report["warnings"])
    assert fake_flow == []


def test_authorize_flow_failure_hides_library_text(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    _credentials(data_dir)

    def flow(secret_path, scopes):
        raise RuntimeError(f"https://accounts.example.invalid/?code={SECRET_MARK}")

    monkeypatch.setattr(drive, "_run_installed_app_flow", flow)
    with pytest.raises(ValueError) as caught:
        drive.authorize(data_dir, forbidden=[])
    assert SECRET_MARK not in str(caught.value)


# --- my_drive_dirs --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("root_folder", "below"),
    [
        ("Docs", ("Docs",)),
        ("dOCS", ("Docs",)),
        ("Papers/Docs", ("Papers", "Docs")),
        ("papers\\DOCS\\", ("Papers", "Docs")),
    ],
)
def test_my_drive_is_what_remains_above_root_folder(tmp_path, root_folder, below):
    my_drive = tmp_path.resolve() / "My Drive"
    config = drive.DriveConfig.from_mapping({"root_folder": root_folder})
    assert config.my_drive_dirs(my_drive.joinpath(*below)) == [my_drive]


@pytest.mark.parametrize("root_folder", ["", "Docs", "Other", "My Drive", "Other/MyDocs"])
def test_my_drive_is_unknown_when_root_folder_does_not_match(tmp_path, root_folder):
    config = drive.DriveConfig(root_folder=root_folder)
    assert config.my_drive_dirs(tmp_path / "My Drive" / "MyDocs") == []


def test_my_drive_never_counts_the_drive_or_share(tmp_path):
    root = tmp_path.resolve()
    anchor, *parts = root.parts
    assert drive.DriveConfig(root_folder="/".join(parts)).my_drive_dirs(root) == [Path(anchor)]
    longer = drive.DriveConfig(root_folder="/".join(["above", *parts]))
    assert longer.my_drive_dirs(root) == []


def test_my_drive_from_a_relative_or_dotted_root(tmp_path, monkeypatch):
    my_drive = tmp_path.resolve() / "My Drive"
    (my_drive / "Docs").mkdir(parents=True)
    monkeypatch.chdir(my_drive)
    config = drive.DriveConfig(root_folder="Docs")
    assert config.my_drive_dirs(Path("Docs")) == [my_drive]
    assert config.my_drive_dirs(my_drive / "Other" / ".." / "Docs") == [my_drive]


def test_my_drive_of_a_linked_root_covers_both_spellings(tmp_path):
    base = tmp_path.resolve()
    target, link = base / "My Drive" / "Docs", base / "links" / "Docs"
    target.mkdir(parents=True)
    link.parent.mkdir()
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if sys.platform != "win32":
            pytest.skip("this host cannot create symlinks")
        import _winapi

        _winapi.CreateJunction(str(target), str(link))  # needs no privilege
    config = drive.DriveConfig(root_folder="Docs")
    assert config.my_drive_dirs(link) == [link.parent, target.parent]


def test_my_drive_skips_a_spelling_that_cannot_be_resolved(tmp_path, monkeypatch):
    def resolve(self, strict=False):
        raise RuntimeError("Symlink loop")

    monkeypatch.setattr(Path, "resolve", resolve)
    config = drive.DriveConfig(root_folder="Docs")
    assert config.my_drive_dirs(tmp_path / "My Drive" / "Docs") == [tmp_path / "My Drive"]


# --- doctor ---------------------------------------------------------------------------------


def test_doctor_report_carries_presence_and_scope_names_only(tmp_path):
    data_dir = tmp_path / "data"
    _credentials(data_dir)
    report = drive.doctor_report(
        drive.DriveConfig(),
        data_dir,
        excludes=(".*", "FilingCabinet-OCR-TMP"),
        forbidden=[tmp_path / "root"],
    )
    assert report["client_secret"] is True and report["token"] is True
    assert report["scopes"] == ["drive.file", "drive.readonly"]
    assert report["temp_folder_excluded"] is True  # matched case-insensitively
    assert report["data_dir_synced"] is False
    assert SECRET_MARK not in json.dumps(report)


def test_doctor_report_without_data_dir_or_exclusion(tmp_path):
    report = drive.doctor_report(drive.DriveConfig(), None, excludes=(".*",))
    assert (report["client_secret"], report["token"], report["scopes"]) == (False, False, [])
    assert report["temp_folder_excluded"] is False and report["data_dir"] is None
    synced = drive.doctor_report(
        drive.DriveConfig(), tmp_path / "root" / "data", excludes=(), forbidden=[tmp_path / "root"]
    )
    assert synced["data_dir_synced"] is True


def test_doctor_report_treats_an_unjudged_data_dir_as_synced(tmp_path):
    root = tmp_path / "root"

    def report(data_dir):
        return drive.doctor_report(
            drive.DriveConfig(), data_dir, excludes=(), forbidden=[root], unjudged=["why", "how"]
        )

    local = report(tmp_path / "data")
    assert (local["data_dir_synced"], local["warnings"]) == (True, ["why", "how"])
    inside = report(root / "data")
    assert inside["warnings"][1:] == ["why", "how"]
    assert f"data_dir is inside {root}, which Drive syncs" in inside["warnings"][0]
    unset = report(None)
    assert (unset["data_dir_synced"], unset["warnings"]) == (False, [])


def test_module_imports_no_google_library_at_import_time():
    import subprocess

    probe = (
        "import sys, filingcabinet.drive, filingcabinet.ocr, filingcabinet.cli; "
        "print(sorted(m for m in sys.modules if m.startswith(('google', 'googleapiclient'))))"
    )
    out = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
    ).stdout.strip()
    assert out == "[]"
