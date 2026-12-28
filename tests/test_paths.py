import os
import sys
from pathlib import Path

import pytest

from filingcabinet import paths


@pytest.fixture()
def root(tmp_path):
    root = tmp_path / "docs"
    (root / "sub").mkdir(parents=True)
    return root


@pytest.mark.parametrize("sub", ["", "sub", "sub/not/yet", "no/../such", "../docs/sub"])
def test_plain_paths_inside(root, sub):
    assert paths.is_inside(root / sub, root) is True
    assert paths.is_inside(str(root / sub), str(root)) is True


@pytest.mark.parametrize("sub", ["..", "../plans", "../docs-plans/x", "sub/../../plans"])
def test_plain_paths_outside(root, sub):
    assert paths.is_inside(root / sub, root) is False


@pytest.mark.parametrize("sub", ["", "sub", "not/yet"])
def test_alias_spellings_are_seen_through_on_either_side(root, alias_of, sub):
    assert paths.is_inside(alias_of(root / sub), root) is True
    assert paths.is_inside(root / sub, alias_of(root)) is True
    assert paths.is_inside(alias_of(root / sub), alias_of(root)) is True


def test_alias_spellings_outside_stay_outside(root, tmp_path, alias_of):
    for outside in (tmp_path, tmp_path / "plans", tmp_path / "docs-plans" / "x"):
        assert paths.is_inside(alias_of(outside), root) is False
        assert paths.is_inside(outside, alias_of(root)) is False


def test_relative_path_is_judged_from_the_working_directory(root, tmp_path, monkeypatch):
    monkeypatch.chdir(root)
    assert paths.is_inside("plans", root) is True
    monkeypatch.chdir(tmp_path)
    assert paths.is_inside("plans", root) is False


def test_link_into_the_root_is_inside(root, tmp_path):
    link = tmp_path / "link"
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(root / "sub"), str(link))
    else:
        link.symlink_to(root / "sub", target_is_directory=True)
    assert paths.is_inside(link / "not-yet", root) is True


@pytest.mark.skipif(sys.platform != "win32", reason="drive letters exist only on Windows")
def test_path_on_an_absent_drive_is_outside(root):
    absent = next((c for c in "QRSTUVWXYZ" if not os.path.exists(f"{c}:\\")), None)
    if absent is None:
        pytest.skip("every candidate drive letter is in use")
    assert paths.is_inside(f"{absent}:\\plans", root) is False


@pytest.mark.parametrize("length", [241, 258, 259, 260, 261, 271])
@pytest.mark.parametrize("sub", ["", "n1", "n1/n2", "n1/n2/n3"])
def test_root_near_max_path_behind_a_short_drive(long_root, length, sub):
    root = long_root(length)
    real = root.resolve()
    assert paths.is_inside(root / sub, root) is True
    assert paths.is_inside(root / sub, real) is True
    assert paths.is_inside(real / sub, root) is True
    assert paths.is_inside(root.parent / "plans" / sub, root) is False


def test_short_name_through_unc_near_max_path(long_root):
    import ctypes

    root = long_root(250).resolve()
    buffer = ctypes.create_unicode_buffer(400)
    ctypes.windll.kernel32.GetShortPathNameW(str(root), buffer, 400)
    if not buffer.value or len(buffer.value) >= len(str(root)):
        pytest.skip("8.3 short names are disabled on this volume")
    short = f"\\\\localhost\\{buffer.value[0]}${buffer.value[2:]}"
    if not os.path.isdir(short):
        pytest.skip("the administrative share is unreachable")
    assert paths.is_inside(short + "\\n1\\n2", root) is True


def test_missing_parent_is_identified_by_its_nearest_existing_ancestor(tmp_path):
    absent = tmp_path / "absent" / "deeper"
    assert paths.is_inside(absent, absent) is True
    assert paths.is_inside(absent / "x", absent) is True
    for outside in (tmp_path, tmp_path / "x", tmp_path / "absent", tmp_path / "absent" / "x"):
        assert paths.is_inside(outside, absent) is False


@pytest.mark.parametrize("name", ["absent", "ABSENT", "absent."])
def test_missing_parent_is_seen_through_an_alias(tmp_path, alias_of, name):
    """Windows creates `absent` for all three names, so none of them is outside."""
    absent = tmp_path / "absent"
    assert paths.is_inside(alias_of(tmp_path / name / "x"), absent) is True
    assert paths.is_inside(tmp_path / name / "x", alias_of(absent)) is True
    assert paths.is_inside(alias_of(tmp_path / "absent-too"), absent) is False


REFUSED = "refused"
NO_IDS = {"st_ino": 0, "st_dev": 0}  # what Windows returns for a denied directory over UNC


def _fake_stat(monkeypatch, name: str, answer, volume: int | None = None):
    """Answer a stat of any directory called ``name``, however it is spelled.

    ``answer`` is `REFUSED` or the ids to overwrite; ``volume`` moves everything below elsewhere.
    """
    real = os.stat

    def with_ids(result, st_ino=None, st_dev=None):
        fields = list(result)
        fields[1] = result.st_ino if st_ino is None else st_ino
        fields[2] = result.st_dev if st_dev is None else st_dev
        return os.stat_result(fields)

    def stat(path, *args, **kwargs):
        if isinstance(path, int):
            return real(path, *args, **kwargs)
        parts = Path(path).parts
        if parts[-1] == name:
            if answer == REFUSED:
                raise PermissionError(13, "denied", str(path))
            return with_ids(real(path, *args, **kwargs), **answer)
        result = real(path, *args, **kwargs)
        return with_ids(result, st_dev=volume) if volume and name in parts else result

    monkeypatch.setattr(os, "stat", stat)


UNKNOWN = pytest.mark.parametrize(
    "answer", [REFUSED, NO_IDS, {"st_ino": 0}, {"st_dev": 0}],
    ids=["refused", "no-ids", "no-file-id", "no-volume-id"],
)


def test_refused_parent_fails_closed(root, tmp_path, monkeypatch):
    _fake_stat(monkeypatch, "docs", REFUSED)
    assert paths.is_inside(tmp_path / "plans", root) is True


@UNKNOWN
@pytest.mark.parametrize("sub", ["", "sub", "new", "new/er"])
def test_unidentified_parent_under_another_spelling_fails_closed(
    root, monkeypatch, unc_alias, answer, sub
):
    inside, alias = root / sub, unc_alias(root)
    _fake_stat(monkeypatch, "docs", answer)
    assert paths.is_inside(inside, alias) is True


@UNKNOWN
def test_unidentified_ancestor_of_a_missing_parent_fails_closed(
    root, monkeypatch, unc_alias, answer
):
    alias = unc_alias(root / "snap")
    _fake_stat(monkeypatch, "docs", answer)
    assert paths.is_inside(root / "snap" / "cred", alias) is True
    assert paths.is_inside(root / "snap." / "cred", root / "snap") is True


@UNKNOWN
def test_unidentified_ancestor_on_the_same_drive_is_settled_by_the_strings(
    root, tmp_path, monkeypatch, answer
):
    (tmp_path / "share" / "plans").mkdir(parents=True)
    _fake_stat(monkeypatch, "share", answer)
    assert paths.is_inside(tmp_path / "share" / "plans" / "new", root) is False


@UNKNOWN
def test_unidentified_ancestor_under_another_spelling_fails_closed(
    root, tmp_path, monkeypatch, unc_alias, answer
):
    (tmp_path / "share" / "plans").mkdir(parents=True)
    plans = unc_alias(tmp_path / "share" / "plans")
    _fake_stat(monkeypatch, "share", answer)
    assert paths.is_inside(plans, root) is True


@UNKNOWN
def test_unidentified_ancestor_on_another_volume_is_not_the_parent(
    root, tmp_path, monkeypatch, unc_alias, answer
):
    (tmp_path / "share" / "plans").mkdir(parents=True)
    plans = unc_alias(tmp_path / "share" / "plans")
    _fake_stat(monkeypatch, "share", answer, volume=1)
    assert paths.is_inside(plans, root) is False


def test_zero_ids_on_both_sides_are_not_a_match(root, tmp_path, monkeypatch):
    """A filesystem that reports no ids: the strings decide, not 0 == 0."""
    (tmp_path / "plans").mkdir()
    real = os.stat

    def stat(path, *args, **kwargs):
        fields = list(real(path, *args, **kwargs))
        fields[1] = fields[2] = 0
        return os.stat_result(fields)

    monkeypatch.setattr(os, "stat", stat)
    assert paths.is_inside(tmp_path / "plans", root) is False
    assert paths.is_inside(root / "sub", root) is True


@pytest.mark.parametrize("sub", ["", "new", "new/er"])
def test_root_that_denies_listing_is_seen_through_an_alias(root, alias_of, deny_listing, sub):
    alias = alias_of(root)
    deny_listing(root)
    assert paths.is_inside(root / sub, alias) is True
    assert paths.is_inside(alias_of(root / sub), root) is True


def test_unexpandable_short_name_on_the_same_share_fails_closed(tmp_path, unc_alias, deny_listing):
    """`resolve()` cannot expand an 8.3 name it is denied, so unequal strings prove nothing."""
    import ctypes

    root = tmp_path / "documents long name"
    root.mkdir()
    buffer = ctypes.create_unicode_buffer(400)
    ctypes.windll.kernel32.GetShortPathNameW(str(root), buffer, 400)
    short = Path(buffer.value).name
    if not short or short == root.name:
        pytest.skip("8.3 short names are disabled on this volume")
    deny_listing(root)
    assert paths.is_inside(unc_alias(tmp_path / short / "new"), unc_alias(root)) is True
    assert paths.is_inside(unc_alias(root / "new"), unc_alias(tmp_path / short)) is True


@pytest.mark.parametrize("error", [OSError, ValueError, RuntimeError])
def test_unresolvable_path_fails_closed(root, tmp_path, monkeypatch, error):
    def resolve(self, strict=False):
        raise error("cannot resolve")

    monkeypatch.setattr(Path, "resolve", resolve)
    assert paths.is_inside(tmp_path / "plans", root) is True
