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


UNKNOWN = pytest.mark.parametrize(
    "answer", ["refused", {"st_ino": 0, "st_dev": 0}, {"st_ino": 0}, {"st_dev": 0}],
    ids=["refused", "no-ids", "no-file-id", "no-volume-id"],
)


def test_refused_parent_fails_closed(root, tmp_path, fake_stat):
    fake_stat("docs", fake_stat.REFUSED)
    assert paths.is_inside(tmp_path / "plans", root) is True


@UNKNOWN
@pytest.mark.parametrize("sub", ["", "sub", "new", "new/er"])
def test_unidentified_parent_under_another_spelling_fails_closed(
    root, fake_stat, unc_alias, answer, sub
):
    inside, alias = root / sub, unc_alias(root)
    fake_stat("docs", answer)
    assert paths.is_inside(inside, alias) is True


@UNKNOWN
def test_unidentified_ancestor_of_a_missing_parent_fails_closed(
    root, fake_stat, unc_alias, answer
):
    alias = unc_alias(root / "snap")
    fake_stat("docs", answer)
    assert paths.is_inside(root / "snap" / "cred", alias) is True
    assert paths.is_inside(root / "snap." / "cred", root / "snap") is True


@UNKNOWN
def test_unidentified_ancestor_on_the_same_drive_is_settled_by_the_strings(
    root, tmp_path, fake_stat, answer
):
    (tmp_path / "share" / "plans").mkdir(parents=True)
    fake_stat("share", answer)
    assert paths.is_inside(tmp_path / "share" / "plans" / "new", root) is False


@UNKNOWN
def test_unidentified_ancestor_under_another_spelling_fails_closed(
    root, tmp_path, fake_stat, unc_alias, answer
):
    (tmp_path / "share" / "plans").mkdir(parents=True)
    plans = unc_alias(tmp_path / "share" / "plans")
    fake_stat("share", answer)
    assert paths.is_inside(plans, root) is True


@UNKNOWN
def test_unidentified_ancestor_on_another_volume_is_not_the_parent(
    root, tmp_path, fake_stat, unc_alias, answer
):
    (tmp_path / "share" / "plans").mkdir(parents=True)
    plans = unc_alias(tmp_path / "share" / "plans")
    fake_stat("share", answer, volume=1)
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


# --- the three-way verdict (#57) ------------------------------------------------------------

INSIDE, UNSURE, OUTSIDE = paths.Containment


def test_containment_of_plain_and_alias_spellings(root, tmp_path, alias_of):
    for sub in ("", "sub", "not/yet"):
        assert paths.containment(root / sub, root) is INSIDE
        assert paths.containment(alias_of(root / sub), root) is INSIDE
        assert paths.containment(root / sub, alias_of(root)) is INSIDE
    assert paths.containment(tmp_path / "plans", root) is OUTSIDE
    assert paths.containment(alias_of(tmp_path / "plans"), root) is OUTSIDE


def test_containment_beside_a_refused_parent_is_unknown(root, tmp_path, fake_stat):
    fake_stat("docs", fake_stat.REFUSED)
    assert paths.containment(tmp_path / "plans", root) is UNSURE
    assert paths.containment(root / "new", root) is INSIDE


@pytest.mark.parametrize("error", [OSError, ValueError, RuntimeError])
def test_containment_of_an_unresolvable_path_is_unknown(root, tmp_path, monkeypatch, error):
    def resolve(self, strict=False):
        raise error("cannot resolve")

    monkeypatch.setattr(Path, "resolve", resolve)
    assert paths.containment(tmp_path / "plans", root) is UNSURE


@UNKNOWN
def test_containment_below_an_unidentified_outside_ancestor_is_unknown(
    root, tmp_path, fake_stat, unc_alias, answer
):
    (tmp_path / "share" / "plans").mkdir(parents=True)
    plans = unc_alias(tmp_path / "share" / "plans")
    fake_stat("share", answer)
    assert paths.containment(plans, root) is UNSURE


@UNKNOWN
def test_containment_below_an_unidentified_directory_in_the_root_is_inside(
    root, fake_stat, unc_alias, answer
):
    alias = unc_alias(root / "sub" / "new")
    fake_stat("sub", answer)
    assert paths.containment(alias, root) is INSIDE


def test_containment_in_a_root_that_denies_listing(root, tmp_path, unc_alias, deny_listing):
    """Local root, UNC path: the root has ids one way and none the other, so the match is above."""
    spellings = (str, lambda path: f"\\\\?\\{path}", unc_alias)
    deny_listing(root)
    for spell_root in spellings:
        for spell_path in spellings:
            for sub in ("", "new", "new/er"):
                assert paths.containment(spell_path(root / sub), spell_root(root)) is INSIDE
    assert paths.containment(tmp_path / "plans", unc_alias(root)) is UNSURE
    assert paths.containment(tmp_path / "plans", root) is OUTSIDE


def test_strongest_containment_prefers_a_proven_parent(tmp_path):
    verdicts = {"far": OUTSIDE, "maybe": UNSURE, "maybe-2": UNSURE, "home": INSIDE}

    def strongest(*parents):
        return paths.strongest_containment("x", parents, judge=lambda _path, p: verdicts[p])

    assert strongest("far", "maybe", "home") == (INSIDE, "home")
    assert strongest("far", "maybe", "maybe-2") == (UNSURE, "maybe")
    assert strongest("far") == (OUTSIDE, None)
    assert strongest() == (OUTSIDE, None)
    assert paths.strongest_containment(tmp_path / "a" / "b", [tmp_path / "a"]) == (
        INSIDE, tmp_path / "a"
    )
