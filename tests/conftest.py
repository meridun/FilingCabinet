"""Shared fixtures. `FakeDriveClient` is the in-memory Drive the `drive` rung's tests run on.

No test touches the network or a real credential: the fake holds a tree of synthetic folders
and files built inside each test, records every call, and can be told to fail a method with a
note - the same `DriveError` contract the real client honours.
"""

import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from filingcabinet import drive

# Long past any sweep age, so a planted file is a stray unless the test dates it.
OLD = datetime(2020, 1, 1, tzinfo=timezone.utc)

WRITE_METHODS = ("create_marked_folder", "copy_as_doc", "upload_as_doc", "delete")


class FakeDriveClient:
    def __init__(self):
        self.nodes: dict[str, dict] = {}
        self.calls: list[tuple] = []
        self.errors: dict[str, str] = {}  # method -> note raised on every call
        self.texts: dict[str, object] = {}  # source file id -> exported text (str or bytes)
        self.uploads: list[tuple[Path, bytes]] = []  # every uploaded page file and its content
        self.read_page = lambda path, data: ""  # the text Drive reads on an uploaded page
        self._counter = 0

    # --- building the tree -----------------------------------------------------------------

    def _new_id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}{self._counter}"

    def add_folder(self, parent: str, name: str, *, mark: str | None = None) -> str:
        node_id = self._new_id("folder")
        self.nodes[node_id] = {
            "name": name,
            "mime": drive.FOLDER_MIME,
            "size": None,
            "parent": parent,
            "mark": mark,
        }
        return node_id

    def add_file(
        self,
        parent: str,
        name: str,
        *,
        size: int | None = 1,
        text: object = None,
        mark: str | None = None,
        created: datetime | None = OLD,
    ) -> str:
        node_id = self._new_id("file")
        self.nodes[node_id] = {
            "name": name,
            "mime": "application/pdf",
            "size": size,
            "parent": parent,
            "mark": mark,
            "created": created,
        }
        if text is not None:
            self.texts[node_id] = text
        return node_id

    def add_path(self, rel_path: str, *, size: int | None = 1, text: object = None) -> str:
        """A file at ``rel_path`` below My Drive, creating (or reusing) each folder on the way."""
        *folders, name = rel_path.split("/")
        parent = "root"
        for folder in folders:
            existing = [
                node_id
                for node_id, node in self.nodes.items()
                if node["parent"] == parent
                and node["name"] == folder
                and node["mime"] == drive.FOLDER_MIME
            ]
            parent = existing[0] if existing else self.add_folder(parent, folder)
        return self.add_file(parent, name, size=size, text=text)

    # --- inspection ------------------------------------------------------------------------

    def called(self, method: str) -> list[tuple]:
        return [call for call in self.calls if call[0] == method]

    def writes(self) -> list[tuple]:
        return [call for call in self.calls if call[0] in WRITE_METHODS]

    def _entry(self, node_id: str) -> drive.DriveEntry:
        node = self.nodes[node_id]
        return drive.DriveEntry(
            node_id, node["name"], node["mime"], node["size"], node.get("created")
        )

    def _enter(self, method: str, *args) -> None:
        self.calls.append((method, *args))
        note = self.errors.get(method)
        if note:
            raise drive.DriveError(note)

    # --- the DriveClient protocol ----------------------------------------------------------

    def children(self, parent_id, name):
        self._enter("children", parent_id, name)
        return [
            self._entry(node_id)
            for node_id, node in self.nodes.items()
            if node["parent"] == parent_id and node["name"] == name
        ]

    def marked_folders(self, name):
        self._enter("marked_folders", name)
        return [
            self._entry(node_id)
            for node_id, node in self.nodes.items()
            if node["parent"] == "root"
            and node["name"] == name
            and node["mime"] == drive.FOLDER_MIME
            and node["mark"] == drive.TEMP_FOLDER_MARK
        ]

    def create_marked_folder(self, name):
        self._enter("create_marked_folder", name)
        return self.add_folder("root", name, mark=drive.TEMP_FOLDER_MARK)

    def marked_copies(self, folder_id):
        self._enter("marked_copies", folder_id)
        return [
            self._entry(node_id)
            for node_id, node in self.nodes.items()
            if node["parent"] == folder_id and node["mark"] == drive.COPY_MARK
        ]

    def copy_as_doc(self, file_id, folder_id):
        self._enter("copy_as_doc", file_id, folder_id)
        copy_id = self._new_id("copy")
        self.nodes[copy_id] = {
            "name": f"fc-ocr-{copy_id}",
            "mime": drive.GOOGLE_DOC_MIME,
            "size": None,
            "parent": folder_id,
            "mark": drive.COPY_MARK,
            "source": file_id,
            "created": datetime.now(timezone.utc),
        }
        return copy_id

    def upload_as_doc(self, pdf, folder_id):
        self._enter("upload_as_doc", pdf, folder_id)
        data = pdf.read_bytes()
        self.uploads.append((pdf, data))
        doc_id = self._new_id("upload")
        self.nodes[doc_id] = {
            "name": f"fc-ocr-{doc_id}",
            "mime": drive.GOOGLE_DOC_MIME,
            "size": None,
            "parent": folder_id,
            "mark": drive.COPY_MARK,
            "source": doc_id,
            "created": datetime.now(timezone.utc),
        }
        self.texts[doc_id] = self.read_page(pdf, data)
        return doc_id

    def export_text(self, doc_id):
        self._enter("export_text", doc_id)
        text = self.texts.get(self.nodes[doc_id].get("source"), "")
        return text.encode("utf-8") if isinstance(text, str) else text

    def delete(self, file_id):
        self._enter("delete", file_id)
        self.nodes.pop(file_id, None)


@pytest.fixture()
def fake_drive():
    return FakeDriveClient()


@pytest.fixture()
def drive_session(fake_drive):
    """A usable session over ``fake_drive``; pass a DriveConfig to override the defaults."""

    def make(config: drive.DriveConfig | None = None, client=None) -> drive.DriveSession:
        return drive.DriveSession(config or drive.DriveConfig(), client or fake_drive)

    return make


@pytest.fixture()
def unc_alias(tmp_path):
    """Respell an absolute path under ``tmp_path`` as ``\\\\localhost\\C$\\...``."""
    if sys.platform != "win32":
        pytest.skip("UNC spellings exist only on Windows")

    def respell(path: Path) -> str:
        return f"\\\\localhost\\{path.drive[0]}${str(path)[2:]}"

    if not os.path.isdir(respell(tmp_path)):
        pytest.skip(f"{respell(tmp_path)} is unreachable (no administrative share?)")
    return respell


@pytest.fixture(params=["extended-length", "unc-loopback"])
def alias_of(request):
    """Respell an absolute path so its resolved string no longer matches (#51). Windows-only."""
    if sys.platform != "win32":
        pytest.skip("extended-length and UNC spellings exist only on Windows")
    if request.param == "unc-loopback":
        return request.getfixturevalue("unc_alias")
    return lambda path: f"\\\\?\\{path}"


@pytest.fixture()
def long_root(tmp_path):
    """Make a document root whose real path is ``length`` long, reached through a short drive.

    Around MAX_PATH ``resolve()`` treats the root and a missing path below it differently (#51).
    ``subst`` needs no elevation; the mapping is always removed.
    """
    if sys.platform != "win32":
        pytest.skip("MAX_PATH and subst exist only on Windows")
    base_length = 200
    if len(str(tmp_path)) > base_length - 2:
        pytest.skip("the temporary directory is already too long to pad to a known length")
    base = tmp_path / ("d" * (base_length - len(str(tmp_path)) - 1))
    base.mkdir()
    for letter in "RSTUVWXYZ":
        if os.path.exists(f"{letter}:\\"):
            continue
        if subprocess.run(["subst", f"{letter}:", str(base)], capture_output=True).returncode == 0:
            break
    else:
        pytest.skip("no drive letter could be mapped with subst")

    def make(length: int) -> Path:
        root = Path(f"{letter}:\\" + "q" * (length - base_length - 1))
        root.mkdir()
        return root

    try:
        yield make
    finally:
        subprocess.run(["subst", f"{letter}:", "/D"], capture_output=True, check=True)


@pytest.fixture()
def deny_listing():
    """Deny this user listing on a directory (no elevation needed); always restored.

    Over UNC, ``os.stat`` then answers with zero ids instead of raising (#51).
    """
    if sys.platform != "win32":
        pytest.skip("icacls and zero-id stat results exist only on Windows")
    user = os.environ.get("USERNAME", "")
    denied: list[Path] = []

    def deny(path: Path) -> None:
        done = subprocess.run(
            ["icacls", str(path), "/deny", f"{user}:(RX)"], capture_output=True
        )
        if done.returncode != 0:
            pytest.skip(f"icacls could not deny listing on {path}")
        denied.append(path)

    try:
        yield deny
    finally:
        for path in reversed(denied):
            subprocess.run(
                ["icacls", str(path), "/remove:d", user], capture_output=True, check=True
            )


@pytest.fixture()
def fake_stat(monkeypatch):
    """Answer a stat of any path called ``name``, however it is spelled (#51).

    ``answer`` is ``fake_stat.REFUSED`` or the ids to overwrite, such as ``fake_stat.NO_IDS``;
    ``volume`` moves everything below elsewhere. Calls stack; ``monkeypatch.undo()`` ends them.
    """

    def with_ids(result, st_ino=None, st_dev=None):
        fields = list(result)
        fields[1] = result.st_ino if st_ino is None else st_ino
        fields[2] = result.st_dev if st_dev is None else st_dev
        return os.stat_result(fields)

    def fake(name: str, answer, volume: int | None = None) -> None:
        real = os.stat

        def stat(path, *args, **kwargs):
            if isinstance(path, int):
                return real(path, *args, **kwargs)
            parts = Path(path).parts
            if parts and parts[-1] == name:
                if answer == fake.REFUSED:
                    raise PermissionError(13, "denied", str(path))
                return with_ids(real(path, *args, **kwargs), **answer)
            result = real(path, *args, **kwargs)
            return with_ids(result, st_dev=volume) if volume and name in parts else result

        monkeypatch.setattr(os, "stat", stat)

    fake.REFUSED = "refused"
    fake.NO_IDS = {"st_ino": 0, "st_dev": 0}  # what Windows returns for a denied dir over UNC
    return fake
