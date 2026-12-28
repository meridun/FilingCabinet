"""Shared path guards. Read-only: nothing here creates, writes, or moves a file."""

from __future__ import annotations

import os
import sys
from pathlib import Path

_MISSING = (FileNotFoundError, NotADirectoryError)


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

    Used only for components that do not exist yet, so folding everywhere can only refuse more.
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


def is_inside(path: str | Path, parent: str | Path) -> bool:
    """True if ``path`` is physically ``parent`` or below it, however either one is spelled.

    For "must be OUTSIDE" guards. Resolved strings alone are not enough on Windows, where an
    extended-length, UNC (``\\\\localhost\\C$\\...``), mapped-drive, or 8.3 spelling can name the
    same directory. So ``path`` is inside when the canonical strings say so, or when one of its
    ancestors is the same file as ``parent``. Neither needs to exist: a missing ``parent`` is
    identified by its nearest existing ancestor plus the names below that.

    Fails closed. The answer is True when either path cannot be resolved, when ``parent`` exists
    but cannot be read, and when an identity needed for the comparison is unknown: the stat was
    refused, or came back with zero ids. An unknown identity is never a match or a mismatch. It is
    passed over only where something else proves that ancestor is not ``parent``:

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
        return True
    if child.is_relative_to(target):
        return True

    for anchor in (target, *target.parents):
        try:
            anchor_stat = os.stat(anchor)
            break
        except _MISSING:
            continue
        except OSError:
            return True
    else:
        return False  # not even the drive or share is there, so nothing is inside it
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
            return True
        if _identified(stat) and _identified(anchor_stat):
            if os.path.samestat(stat, anchor_stat):
                return True
            continue
        if volume and anchor_stat.st_dev and volume != anchor_stat.st_dev:
            continue
        # Every path above a final spelling is final too, so one at or below ``ancestor`` will do.
        if same_drive and _is_final(anchor) and (
            anchor.is_relative_to(ancestor) or any(map(_is_final, chain[: depth + 1]))
        ):
            continue
        return True
    return False
