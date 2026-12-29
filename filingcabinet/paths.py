"""Shared path guards. Read-only: nothing here creates, writes, or moves a file."""

from __future__ import annotations

import enum
import os
import sys
from collections.abc import Callable, Iterable
from pathlib import Path

_MISSING = (FileNotFoundError, NotADirectoryError)


class Containment(enum.Enum):
    """What `containment` could establish. A must-be-outside guard refuses all but `OUTSIDE`."""

    INSIDE = "inside"
    UNKNOWN = "unknown"
    OUTSIDE = "outside"


def _canonical(path: str | Path, *, strict: bool = False) -> Path:
    """``path`` resolved and, on Windows, always in extended-length (``\\\\?\\``) form.

    ``resolve()`` alone is inconsistent past MAX_PATH: it keeps the prefix on a directory that
    exists but can drop it from a missing path below that directory. The two then compare as
    unrelated, and the unprefixed one reads as missing even at the ancestors that do exist.
    """
    resolved = Path(path).resolve(strict=strict)
    text = str(resolved)
    if sys.platform != "win32" or text.startswith(("\\\\?\\", "\\\\.\\")):
        return resolved
    if text.startswith("\\\\"):
        return Path("\\\\?\\UNC" + text[1:])
    return Path("\\\\?\\" + text)


def _tail(path: Path, ancestor: Path) -> list[str]:
    """The names below ``ancestor``, folded the way Windows folds a name it is about to create.

    Folding everywhere can only refuse more. `containment` applies it to components that do not
    exist yet; `_settle` also to existing ones, where the path is refused whatever the names say.
    """
    return [part.rstrip(". ").casefold() for part in path.parts[len(ancestor.parts):]]


def _is_final(path: Path) -> bool:
    """True if ``path`` exists and is already the filesystem's own spelling of itself.

    Below a directory that denies access ``resolve()`` gives up quietly and leaves an 8.3 name or
    a link in place, so an unequal string proves nothing until this holds.
    """
    try:
        return _canonical(path, strict=True) == path
    except (OSError, ValueError, RuntimeError):
        return False


def _identified(stat: os.stat_result | None) -> bool:
    """True if ``stat`` carries a usable file identity.

    Windows can answer a stat it was denied from the directory listing instead of raising, with
    both ids zero. Both are required: a zero file id names no file, and a file id is unique only
    within a volume, so it means nothing beside a zero volume id.
    """
    return stat is not None and stat.st_ino != 0 and stat.st_dev != 0


def _settle(child: Path, target: Path) -> Containment:
    """`INSIDE` if a shared ancestor plus the names below it prove it, else `UNKNOWN`.

    For the cases `containment` refuses because an identity is unknown. Never `OUTSIDE`, so it can
    only sharpen the reason for a refusal. Every ancestor of ``target`` is tried, not only the
    nearest identified one: a directory that denies listing can have ids under one spelling and
    none under the other, and then the match is found further up.
    """

    def identified(path: Path) -> list[tuple[Path, os.stat_result]]:
        found = []
        for ancestor in (path, *path.parents):
            try:
                stat = os.stat(ancestor)
            except OSError:
                continue
            if _identified(stat):
                found.append((ancestor, stat))
        return found

    above_child = identified(child)
    for anchor, anchor_stat in identified(target):
        names = _tail(target, anchor)
        for ancestor, stat in above_child:
            if os.path.samestat(stat, anchor_stat) and (
                _tail(child, ancestor)[: len(names)] == names
            ):
                return Containment.INSIDE
    return Containment.UNKNOWN


def containment(path: str | Path, parent: str | Path) -> Containment:
    """Whether ``path`` is physically ``parent`` or below it, however either one is spelled.

    For "must be OUTSIDE" guards. Resolved strings alone are not enough on Windows, where an
    extended-length, UNC (``\\\\localhost\\C$\\...``), mapped-drive, or 8.3 spelling can name the
    same directory. So ``path`` is inside when the canonical strings say so, or when one of its
    ancestors is the same file as ``parent``. Neither needs to exist: a missing ``parent`` is
    identified by its nearest existing ancestor plus the names below that.

    `UNKNOWN` means "refuse to be safe". It is the answer when either path cannot be resolved,
    and, unless `_settle` still proves the path inside, when ``parent`` exists but cannot be read
    or an identity needed for the comparison is unknown: the stat was refused, or came back with
    zero ids. An unknown identity is never a match or a mismatch. It is passed over only where
    something else proves that ancestor is not ``parent``:

    * both are spelled from the same drive or share and both spellings are final (`_is_final`), so
      the string comparison already settled it; or
    * both volumes are known, and they differ.

    Those two keep a plan directory usable on a share whose top level denies listing.

    Not detectable: a share exported from a directory below ``parent``, because no ancestor of
    such a path is ``parent``.
    """
    try:
        child = _canonical(path)
        target = _canonical(parent)
    except (OSError, ValueError, RuntimeError):  # RuntimeError: a symlink loop before 3.13
        return Containment.UNKNOWN
    if child.is_relative_to(target):
        return Containment.INSIDE

    for anchor in (target, *target.parents):
        try:
            anchor_stat = os.stat(anchor)
            break
        except _MISSING:
            continue
        except OSError:
            return _settle(child, target)
    else:
        return Containment.OUTSIDE  # not even the drive or share is there, so nothing is inside it
    missing = _tail(target, anchor)

    same_drive = child.drive.casefold() == target.drive.casefold()
    volume = 0  # of the deepest ancestor that reports one; zero means unknown
    chain = (child, *child.parents)
    for depth, ancestor in enumerate(chain):
        try:
            stat = os.stat(ancestor)
        except _MISSING:
            continue
        except OSError:
            stat = None
        if stat is not None and not volume:
            volume = stat.st_dev
        if _tail(child, ancestor)[: len(missing)] != missing:
            continue
        if ancestor == anchor:
            return Containment.INSIDE
        if _identified(stat) and _identified(anchor_stat):
            if os.path.samestat(stat, anchor_stat):
                return Containment.INSIDE
            continue
        if volume and anchor_stat.st_dev and volume != anchor_stat.st_dev:
            continue
        # Every path above a final spelling is final too, so one at or below ``ancestor`` will do.
        if same_drive and _is_final(anchor) and (
            anchor.is_relative_to(ancestor) or any(map(_is_final, chain[: depth + 1]))
        ):
            continue
        return _settle(child, target)
    return Containment.OUTSIDE


def is_inside(path: str | Path, parent: str | Path) -> bool:
    """`containment` as a boolean that fails closed: True unless ``path`` is proven outside.

    Kept as the plain form of the rule, which `tests/test_paths.py` pins. A guard that reports
    its refusal should call `containment`, so that it can say which of the two it is.
    """
    return containment(path, parent) is not Containment.OUTSIDE


def strongest_containment(
    path: str | Path,
    parents: Iterable[Path],
    judge: Callable[[Path, Path], Containment] = containment,
) -> tuple[Containment, Path | None]:
    """The verdict over several protected paths, and the parent it is about.

    The first `INSIDE` parent, else the first `UNKNOWN` one, else ``(OUTSIDE, None)``: a proven
    match is the better reason to give, wherever it stands in the list.
    """
    unknown = None
    for parent in parents:
        verdict = judge(path, parent)
        if verdict is Containment.INSIDE:
            return verdict, parent
        if verdict is Containment.UNKNOWN and unknown is None:
            unknown = parent
    if unknown is not None:
        return Containment.UNKNOWN, unknown
    return Containment.OUTSIDE, None


def undetermined(
    what: str,
    path: str | Path,
    protected: str,
    parent: str | Path,
    outcome: str = "refused as a precaution",
) -> str:
    """The message for an `UNKNOWN` verdict: what was compared, and how to get a definite one."""
    return (
        f"containment could not be determined for {what} {path} against {protected} {parent} - "
        "a path could not be resolved or the identity of a file or directory could not be read, "
        f"so this is {outcome}; spell both paths as local paths (for example C:\\...); if they "
        "already are, restore permission to read the unreadable file or list the unreadable "
        "directory, and to list the directory above it"
    )
