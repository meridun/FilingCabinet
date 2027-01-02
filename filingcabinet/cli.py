"""`filingcabinet` (alias `fc`) command-line entry point.

Verbs: migrate, status, ingest, ocr, find, locate, propose, propose-merge, export, classify,
apply, undo, doctor, dupes, snapshot, restore, instance.

DB path resolution: --db flag > FC_DB env var > config.toml [paths].data_dir + /filingcabinet.db.
Config path resolution: --config flag > FC_CONFIG env var > ./config.toml.
A relative path inside `[paths]` resolves against the directory holding that config file; flags
and environment variables are shell inputs and stay relative to the working directory.
Every verb supports --json so agents (and the phase-7 MCP wrapper) get structured output.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tomllib
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TextIO

from . import (
    __version__,
    apply as apply_mod,
    db,
    dedup as dedup_mod,
    drive as drive_mod,
    export as export_mod,
    ingest as ingest_mod,
    instance as instance_mod,
    locate as locate_mod,
    merge as merge_mod,
    ocr as ocr_mod,
    organize as organize_mod,
    paths as paths_mod,
    search as search_mod,
    snapshot as snapshot_mod,
    taxonomy as taxonomy_mod,
)

_warned_config_sections: set[tuple[str, str]] = set()

DB_FILENAME = "filingcabinet.db"
TAXONOMY_FILENAME = "taxonomy.toml"
DEFAULT_PLAN_DIRNAME = "plans"


def config_file_path(config_arg: str | None) -> Path:
    """Config path resolution: --config flag > FC_CONFIG env var > ./config.toml."""
    return Path(config_arg or os.environ.get("FC_CONFIG") or "config.toml")


def config_relative(value: str, config_arg: str | None) -> Path:
    """Resolve a `[paths]` value against the config file's directory, not the working directory.

    A config file is read from a fixed place, so a relative value inside it means "beside this
    file" - which is what config.example.toml already promises. Flags and environment variables
    are shell inputs and keep their working-directory-relative meaning.
    """
    path = Path(value)
    if path.is_absolute():
        return path
    return (config_file_path(config_arg).parent / path).resolve()


def _config_relative_or_raw(value: str, config_arg: str | None) -> Path:
    """`config_relative`, or the unresolved path beside the config file when it cannot resolve.

    For reports only, never for a command that writes: the caller gets a path it can judge as
    undetermined, so an unusable directory is never silently dropped.
    """
    try:
        return config_relative(value, config_arg)
    except (OSError, ValueError, RuntimeError):  # RuntimeError: a symlink loop before 3.13
        return config_file_path(config_arg).parent / value


def _read_config(config_arg: str | None) -> dict:
    """The config file exactly as parsed; empty when there is none."""
    config_path = config_file_path(config_arg)
    if config_path.is_file():
        with config_path.open("rb") as fh:
            return tomllib.load(fh)
    return {}


def load_config(config_arg: str | None) -> dict:
    """The config, with every top-level value that is not a table warned about and emptied."""
    config_path = config_file_path(config_arg)
    config = _read_config(config_arg)
    for name, value in list(config.items()):
        if not isinstance(value, dict):
            warning_key = (str(config_path), name)
            if warning_key not in _warned_config_sections:
                _warned_config_sections.add(warning_key)
                print(
                    f"warning: config section [{name}] is not a table; ignoring it",
                    file=sys.stderr,
                )
            config[name] = {}
    return config


def resolve_db_path(args: argparse.Namespace) -> Path:
    if args.db:
        return Path(args.db)
    env_db = os.environ.get("FC_DB")
    if env_db:
        return Path(env_db)
    config = load_config(args.config)
    data_dir = config.get("paths", {}).get("data_dir")
    if data_dir:
        return config_relative(data_dir, args.config) / DB_FILENAME
    raise SystemExit(
        "error: no database path - pass --db, set FC_DB, or set [paths].data_dir in "
        "config.toml (see config.example.toml)"
    )


def _configured_root(args: argparse.Namespace) -> Path | None:
    """Document root resolution: --root flag > FC_ROOT env var > config.toml [paths].root.

    A relative `[paths].root` resolves against the config file's directory (`config_relative`).
    None when nothing names a root. Whether the directory exists is the caller's question.
    """
    supplied = getattr(args, "root", None) or os.environ.get("FC_ROOT")
    if supplied:
        return Path(supplied)
    configured = load_config(args.config).get("paths", {}).get("root")
    return config_relative(configured, args.config) if configured else None


def resolve_root(args: argparse.Namespace) -> Path:
    """The configured document root (`_configured_root`), which must be an existing directory."""
    path = _configured_root(args)
    if path is None:
        raise SystemExit(
            "error: no document root - pass --root, set FC_ROOT, or set [paths].root in "
            "config.toml (see config.example.toml)"
        )
    if not path.is_dir():
        raise SystemExit(f"error: document root {path} is not a directory")
    return path


def inbox_state(args: argparse.Namespace, root: Path | None) -> tuple[Path | None, str | None]:
    """``(inbox, problem)`` for `[paths].inbox`: a usable folder inside ``root``, or why it isn't.

    Config-only: no flag or environment variable overrides it, and a relative value resolves
    against the config file's directory. ``inbox`` is None only when the key is unset.
    """
    configured = load_config(args.config).get("paths", {}).get("inbox")
    if configured is None or configured == "":
        return None, "[paths].inbox is not set in config.toml - --inbox scans only that folder"
    if not isinstance(configured, str):
        return Path(str(configured)), f"[paths].inbox must be a path string, got {configured!r}"
    inbox = Path(configured)
    if root is None:
        return inbox, f"[paths].inbox {inbox} cannot be checked: no usable document root"
    try:
        inbox = config_relative(configured, args.config)
        if not inbox.is_dir():
            return inbox, f"[paths].inbox {inbox} does not exist or is not a directory"
        inbox, resolved_root = inbox.resolve(), root.resolve()
    except (OSError, ValueError, RuntimeError) as exc:  # RuntimeError: a symlink loop before 3.13
        return inbox, f"[paths].inbox {str(inbox)!r} cannot be resolved: {exc}"
    # Not `paths.is_inside`: that answers "inside" when unsure, which is safe only for a
    # must-be-outside guard. Here an unrecognised spelling of the root has to be refused.
    if not inbox.is_relative_to(resolved_root):
        return inbox, (
            f"[paths].inbox {inbox} is outside the document root {resolved_root} - it must be a "
            "folder inside the root, spelled the same way"
        )
    # Plain `ingest` never descends into an excluded folder, so its missing sweep would undo
    # every scoped run.
    excludes = _effective_excludes(args)
    for part in inbox.relative_to(resolved_root).parts:
        if ingest_mod._matches_any(part, excludes):
            return inbox, (
                f"[paths].inbox {inbox} is excluded from ingest: {part!r} matches "
                "[ingest].exclude"
            )
    return inbox, None


def resolve_inbox(args: argparse.Namespace, root: Path) -> tuple[Path, str]:
    """The usable inbox and its root-relative prefix, or a CLI error saying what is wrong."""
    inbox, problem = inbox_state(args, root)
    if problem:
        raise SystemExit(f"error: {problem}")
    return inbox, ingest_mod.rel_prefix_of(root.resolve(), inbox)


def resolve_snapshot_dir(args: argparse.Namespace) -> Path:
    """Snapshot dir: --snapshot-dir flag > FC_SNAPSHOT_DIR env > config [paths].snapshot_dir.

    A relative `[paths].snapshot_dir` resolves against the config file's directory.
    """
    supplied = getattr(args, "snapshot_dir", None) or os.environ.get("FC_SNAPSHOT_DIR")
    if supplied:
        return Path(supplied)
    configured = load_config(args.config).get("paths", {}).get("snapshot_dir")
    if not configured:
        raise SystemExit(
            "error: no snapshot directory - pass --snapshot-dir, set FC_SNAPSHOT_DIR, or set "
            "[paths].snapshot_dir in config.toml (see config.example.toml)"
        )
    return config_relative(configured, args.config)


def resolve_taxonomy_path(args: argparse.Namespace) -> Path:
    """Taxonomy: --taxonomy > FC_TAXONOMY > config [paths].taxonomy > taxonomy.toml beside it.

    Always absolute, so `propose` can report exactly which file it read. A relative
    `[paths].taxonomy` resolves against the config file's directory, so the scaffolded
    `taxonomy = 'taxonomy.toml'` finds the instance's own rules from any working directory;
    --taxonomy and FC_TAXONOMY stay working-directory-relative.

    A missing file is not an error - `filingcabinet.taxonomy.load_taxonomy` reads it as an empty
    taxonomy, so every document routes to the agent instead of the run failing - but `propose`
    reports the path and the rule count, so an all-unclassified run is never silent.
    """
    supplied = getattr(args, "taxonomy", None) or os.environ.get("FC_TAXONOMY")
    if supplied:
        return Path(supplied).resolve()
    configured = load_config(args.config).get("paths", {}).get("taxonomy")
    return config_relative(configured or TAXONOMY_FILENAME, args.config)


def resolve_plan_dir(args: argparse.Namespace, root: Path) -> Path:
    """Plan dir: --out's parent > --plan-dir > FC_PLAN_DIR > config [paths].plan_dir > data_dir.

    Never under ``[paths].root``: a plan file is not a document, and writing one into the tree
    would be an unasked write to the corpus (docs/Architecture.md section 6). Any spelling of a
    directory inside the root is refused. So is one `paths.containment` cannot judge, with a
    message that says so rather than "inside". A relative `[paths].plan_dir` resolves against the
    config file's directory.
    """
    out = getattr(args, "out", None)
    supplied = getattr(args, "plan_dir", None) or os.environ.get("FC_PLAN_DIR")
    if out:
        plan_dir = Path(out).parent
    elif supplied:
        plan_dir = Path(supplied)
    else:
        configured = load_config(args.config).get("paths", {}).get("plan_dir")
        plan_dir = (
            config_relative(configured, args.config)
            if configured
            else resolve_db_path(args).parent / DEFAULT_PLAN_DIRNAME
        )
    verdict = paths_mod.containment(plan_dir, root)
    if verdict is paths_mod.Containment.INSIDE:
        raise SystemExit(
            f"error: plan directory {plan_dir} is inside the document root {root} - plans are "
            "proposals, not documents; set [paths].plan_dir outside the root"
        )
    if verdict is not paths_mod.Containment.OUTSIDE:
        raise SystemExit(
            "error: "
            + paths_mod.undetermined("plan directory", plan_dir, "the document root", root)
        )
    return plan_dir


def resolve_export_out(args: argparse.Namespace, root: Path, db_path: Path) -> Path:
    """`export --out`, resolved, or a refusal. The caller must write exactly the returned path.

    Checking one path and writing another would let a link inside the root pass the check while
    the file lands in the root. ``--force`` lifts only the last refusal, the one by content.
    `paths.containment` compares every protected path, whatever its spelling and whether or not
    it exists. For a file, being "inside" it means being that file. A path it cannot judge is
    refused too, but only after every protected path has had the chance to give a definite reason.
    """
    roots = [root]
    configured = load_config(args.config).get("paths", {}).get("root")
    if isinstance(configured, str) and configured.strip():
        roots.append(config_relative(configured, args.config))  # FC_ROOT must not unprotect it
    try:
        out = Path(args.out).resolve()
        index = db_path.resolve()
        for each in roots:
            each.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise SystemExit(
            f"error: cannot resolve --out {args.out}, the document root or the index path: {exc}"
        ) from exc

    inside, outside = paths_mod.Containment.INSIDE, paths_mod.Containment.OUTSIDE
    root_verdict, near_root = paths_mod.strongest_containment(out, roots)
    if root_verdict is inside:
        raise SystemExit(
            f"error: --out {out} is inside the document root {near_root} - an export manifest is "
            "not a document; write it outside the root"
        )
    exists = False
    if root_verdict is outside:  # otherwise refused below, and --out itself may be unreadable
        try:
            exists = out.exists()
            regular = out.is_file()
        except OSError as exc:
            raise SystemExit(f"error: cannot check --out {out}: {exc}") from exc
        if exists and not regular:
            raise SystemExit(f"error: --out {out} exists and is not a regular file")
    index_files = [index.with_name(index.name + end) for end in ("", "-wal", "-shm")]
    index_verdict, near_index = paths_mod.strongest_containment(out, index_files)
    if index_verdict is inside:
        raise SystemExit(f"error: --out {out} is the index database {db_path} or its sidecar")
    config_path = config_file_path(args.config)
    config_verdict = paths_mod.containment(out, config_path)
    if config_verdict is inside:
        raise SystemExit(f"error: --out {out} is the config file")
    for verdict, protected, parent in (
        (root_verdict, "the document root", near_root),
        (index_verdict, "the index database or its sidecar", near_index),
        (config_verdict, "the config file", config_path),
    ):
        if verdict is not outside:
            raise SystemExit("error: " + paths_mod.undetermined("--out", out, protected, parent))
    if exists and not args.force and not export_mod.is_manifest(out):
        raise SystemExit(
            f"error: --out {out} exists and is not an export manifest - pass --force to "
            "overwrite it"
        )
    return out


def _parse_since(value: str | None) -> datetime | None:
    """`export --since` as UTC. A naive value is refused: read as UTC it would shift the filter."""
    if value is None:
        return None
    try:
        moment = datetime.fromisoformat(value)
        if moment.utcoffset() is not None:
            return moment.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise SystemExit(f"error: --since {value!r} is not an ISO timestamp: {exc}") from exc
    raise SystemExit(
        f"error: --since {value!r} has no UTC offset - write it like 2026-01-31T00:00:00+00:00"
    )


def _resolve_naming_template(args: argparse.Namespace) -> str:
    """Naming template: [naming].template > the built-in default."""
    configured = load_config(args.config).get("naming", {}).get("template")
    if configured is None:
        return organize_mod.DEFAULT_TEMPLATE
    if not isinstance(configured, str) or not configured.strip():
        raise SystemExit(
            f"error: [naming].template must be a non-empty string, got {configured!r}"
        )
    return configured


def _mask_control(text: str) -> str:
    """Control characters except the newline as `\\xNN` escapes. For text reports only."""
    return "".join(
        f"\\x{ord(char):02x}" if (char < " " and char != "\n") or char == "\x7f" else char
        for char in text
    )


def _encodable(text: str, stream: TextIO) -> str:
    """Characters ``stream`` would refuse, as backslash escapes. For text reports only."""
    encoding = getattr(stream, "encoding", None)
    if not encoding:
        return text
    try:
        text.encode(encoding, getattr(stream, "errors", None) or "strict")
    except UnicodeEncodeError:
        return text.encode(encoding, "backslashreplace").decode(encoding)
    return text


def _emit(args: argparse.Namespace, payload: dict, text: str) -> None:
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(_encodable(text, sys.stdout))


def cmd_migrate(args: argparse.Namespace) -> int:
    db_path = resolve_db_path(args)
    exists = db.database_exists(db_path)
    if not exists and not args.create:
        raise SystemExit(
            f"error: no database at {db_path} - pass --create to bootstrap a new index "
            "(plain `migrate` never creates one)"
        )
    conn = db.connect(db_path)
    applied = db.migrate(conn)
    conn.close()
    verb = "created" if not exists else "migrated"
    detail = ": " + ", ".join(applied) if applied else ""
    _emit(
        args,
        {"db": str(db_path), "created": not exists, "applied": applied},
        f"{verb} {db_path}: applied {len(applied)} migration(s){detail}",
    )
    return 0


def _count_inbox_documents(args: argparse.Namespace, conn: sqlite3.Connection) -> int | None:
    """Documents with a live occurrence in the inbox; None when there is no usable inbox.

    Never an error: `status --db` worked without a readable config or root before this count
    existed, so anything wrong with either only leaves the count out.
    """
    try:
        _inbox, prefix = resolve_inbox(args, resolve_root(args))
    except (SystemExit, OSError, ValueError, AttributeError, TypeError):
        # AttributeError: `paths = 3`; TypeError: `root = 5`
        return None
    clause, params = ingest_mod.rel_prefix_filter("rel_path", prefix)
    return conn.execute(
        "SELECT COUNT(DISTINCT document_id) AS n FROM occurrence WHERE missing_since IS NULL"
        + clause,
        params,
    ).fetchone()["n"]


def cmd_status(args: argparse.Namespace) -> int:
    db_path = resolve_db_path(args)
    if not db.database_exists(db_path):
        raise SystemExit(f"error: no database at {db_path} - run `filingcabinet migrate --create`")
    conn = db.connect(db_path)
    migrated = db.is_migrated(conn)
    pending = [p.name for p in db.pending_migrations(conn)]
    docs = conn.execute("SELECT COUNT(*) AS n FROM document").fetchone()["n"] if migrated else 0
    inbox_docs = _count_inbox_documents(args, conn) if migrated else None
    conn.close()
    state = "migrated" if migrated else "NOT migrated"
    _emit(
        args,
        {"db": str(db_path), "migrated": migrated, "pending": pending, "documents": docs,
         "inbox_documents": inbox_docs},
        f"{db_path}: {state}, {len(pending)} pending, {docs} document(s)"
        + (f", {inbox_docs} in inbox" if inbox_docs is not None else ""),
    )
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    db_path = resolve_db_path(args)
    if not db.database_exists(db_path):
        raise SystemExit(f"error: no database at {db_path} - run `filingcabinet migrate --create`")
    root = resolve_root(args)
    inbox = resolve_inbox(args, root)[0] if args.inbox else None
    ingest_cfg = load_config(args.config).get("ingest", {})
    extensions = ingest_cfg.get("extensions")
    excludes = ingest_cfg.get("exclude")
    conn = db.connect(db_path)
    try:
        summary = ingest_mod.run_ingest(
            conn,
            root,
            extensions=frozenset(e.lower() for e in extensions) if extensions else None,
            excludes=tuple(excludes) if excludes else None,
            scope=inbox,
        )
    finally:
        conn.close()
    payload = {"db": str(db_path), "root": str(root), **summary.as_dict()}
    if inbox is not None:
        payload["inbox"] = str(inbox)
    _emit(
        args,
        payload,
        f"{inbox or root}: scanned {summary.scanned}, {summary.new} new, {summary.changed} changed, "
        f"{summary.unchanged} unchanged, {summary.missing} missing, {summary.errors} error(s)",
    )
    return 0


def _require_database(args: argparse.Namespace) -> Path:
    db_path = resolve_db_path(args)
    if not db.database_exists(db_path):
        raise SystemExit(f"error: no database at {db_path} - run `filingcabinet migrate --create`")
    return db_path


def _resolve_max_distance(args: argparse.Namespace) -> int:
    """Threshold precedence: --max-distance > [dedup].phash_max_distance > built-in default."""
    if args.max_distance is not None:
        return int(args.max_distance)
    configured = load_config(args.config).get("dedup", {}).get("phash_max_distance")
    if configured is None:
        return dedup_mod.DEFAULT_PHASH_MAX_DISTANCE
    try:  # a bad config value is a CLI error, not a traceback
        return int(configured)
    except (TypeError, ValueError):
        raise SystemExit(
            f"error: [dedup].phash_max_distance must be an integer, got {configured!r}"
        ) from None


def cmd_dupes_report(args: argparse.Namespace) -> int:
    db_path = _require_database(args)
    root = resolve_root(args)
    max_distance = _resolve_max_distance(args)
    conn = db.connect(db_path)
    try:
        summary = dedup_mod.run_report(conn, root, max_distance=max_distance)
    finally:
        conn.close()
    payload = {
        "db": str(db_path),
        "root": str(root),
        "max_distance": max_distance,
        **summary.as_dict(),
    }
    _emit(
        args,
        payload,
        f"{root}: {summary.exact_groups} exact group(s), {summary.near} near, "
        f"{summary.subset} subset, {summary.queued} queued",
    )
    return 0


def cmd_snapshot(args: argparse.Namespace) -> int:
    db_path = _require_database(args)
    snapshot_dir = resolve_snapshot_dir(args)
    target = snapshot_mod.create_snapshot(db_path, snapshot_dir)
    rotated = [] if args.no_rotate else snapshot_mod.rotate(snapshot_dir)
    _emit(
        args,
        {
            "db": str(db_path),
            "snapshot": str(target),
            "snapshot_dir": str(snapshot_dir),
            "rotated": [str(p) for p in rotated],
        },
        f"{target}: snapshot written, {len(rotated)} rotated",
    )
    return 0


def _resolve_restore_source(args: argparse.Namespace) -> Path:
    if args.target == "latest":
        snapshot_dir = resolve_snapshot_dir(args)
        snapshots = snapshot_mod.list_snapshots(snapshot_dir)
        if not snapshots:
            raise SystemExit(
                f"error: no snapshots in {snapshot_dir} - run `filingcabinet snapshot` first"
            )
        return snapshots[0]
    source = Path(args.target)
    if not source.is_file():
        raise SystemExit(f"error: no snapshot file at {source}")
    return source


def cmd_restore(args: argparse.Namespace) -> int:
    """Replace the live index with a snapshot. Destructive to the index only, never to docs."""
    db_path = resolve_db_path(args)
    source = _resolve_restore_source(args)
    if args.dry_run:
        report = snapshot_mod.validate_snapshot(source)
        _emit(
            args,
            {"db": str(db_path), "dry_run": True, **report},
            f"{source}: valid snapshot ({len(report['applied'])} migration(s) applied); "
            f"would replace {db_path}",
        )
        return 0
    result = snapshot_mod.restore_snapshot(db_path, source)
    counts = result["row_counts"]
    detail = ", ".join(f"{name}={n}" for name, n in counts.items()) or "no tables"
    _emit(
        args,
        result,
        f"{db_path}: restored from {source}, applied {len(result['applied'])} migration(s); "
        f"{detail}",
    )
    return 0


def cmd_dupes_label(args: argparse.Namespace) -> int:
    db_path = _require_database(args)
    conn = db.connect(db_path)
    try:
        db.require_migrated(conn)
        if args.export:
            labels = dedup_mod.export_labels(conn)
            payload = {"db": str(db_path), "labels": labels}
            text = "\n".join(
                f"{row['document_a']} {row['document_b']} {row['kind']}: {row['verdict']}"
                for row in labels
            ) or "no labels recorded"
        elif args.pair:
            if not args.kind or not args.verdict:
                raise SystemExit("error: --pair requires --kind and --verdict")
            document_a, document_b = args.pair
            try:
                verdict = dedup_mod.record_label(
                    conn, document_a, document_b, args.kind, args.verdict
                )
            except ValueError as exc:
                raise SystemExit(f"error: {exc}") from exc
            payload = {
                "db": str(db_path),
                "document_a": document_a,
                "document_b": document_b,
                "kind": args.kind,
                "verdict": verdict,
            }
            text = f"labelled {document_a} {document_b} ({args.kind}): {verdict}"
        else:  # --list
            pending = [dict(row) for row in dedup_mod.pending_reviews(conn, limit=args.limit)]
            payload = {"db": str(db_path), "pending": pending}
            text = "\n".join(
                f"#{row['review_id']} {row['kind']} {row['document_a']} {row['document_b']}: "
                f"{row['detail']}"
                for row in pending
            ) or "review queue empty"
    finally:
        conn.close()
    _emit(args, payload, text)
    return 0


def _resolve_ocr_config(args: argparse.Namespace) -> ocr_mod.OcrConfig:
    """Ladder and threshold from `[ocr]`; a missing or malformed table falls back to defaults."""
    return ocr_mod.OcrConfig.from_mapping(load_config(args.config).get("ocr"))


def _resolve_data_dir(
    args: argparse.Namespace, *, resolve: Callable[[str, str | None], Path] = config_relative
) -> Path | None:
    """`[paths].data_dir` only - no --db fallback: Drive secrets live in the configured dir."""
    configured = load_config(args.config).get("paths", {}).get("data_dir")
    if not isinstance(configured, str) or not configured.strip():
        return None
    return resolve(configured, args.config)


def _forbidden_secret_dirs(
    args: argparse.Namespace, *, resolve: Callable[[str, str | None], Path] = config_relative
) -> list[Path]:
    """The Drive-synced directories a credential must never land under.

    These are root, snapshot_dir and the My Drive folder that `[ocr.drive].root_folder` implies
    around each root. Every way each can be named counts (config, environment, flag), so a
    refusal never depends on which one this invocation happened to use. The default `resolve`
    raises on an unusable value; a command that writes a credential must keep it. A wrong-typed
    value is skipped here and reported by `_unjudged_secret_dirs`.
    """
    paths = load_config(args.config).get("paths", {})
    found: list[Path] = []
    roots: list[Path] = []
    for key in ("root", "snapshot_dir"):
        configured = paths.get(key)
        if isinstance(configured, str) and configured.strip():
            found.append(resolve(configured, args.config))
            if key == "root":  # as spelled: `resolve` follows a link, and its name may be the match
                roots.append(config_file_path(args.config).parent / configured)
    for key, supplied in (
        ("root", getattr(args, "root", None)),
        ("root", os.environ.get("FC_ROOT")),
        ("snapshot_dir", getattr(args, "snapshot_dir", None)),
        ("snapshot_dir", os.environ.get("FC_SNAPSHOT_DIR")),
    ):
        if supplied:
            found.append(Path(supplied))
            if key == "root":
                roots.append(found[-1])
    drive_config = _resolve_drive_config(args)
    for root in roots:  # last, so a data_dir under the root itself is reported as that
        found += [path for path in drive_config.my_drive_dirs(root) if path not in found]
    return found


def _unjudged_secret_dirs(args: argparse.Namespace) -> list[str]:
    """Why `_forbidden_secret_dirs` may be missing a Drive-synced directory; empty when it is not.

    `ocr auth` refuses on any reason and `doctor` warns with it. Reads the config as parsed:
    `load_config` empties a section that is not a table, which would hide the mistake. Tests
    types, never truthiness, so `0` or `[]` is not taken for an unset key.
    """
    config = _read_config(args.config)
    paths = config.get("paths")
    if not isinstance(paths, dict):
        paths = {}
    reasons = [
        _unusable_path_reason(key, paths[key], args.config)
        for key in ("root", "snapshot_dir")
        if key in paths and not isinstance(paths[key], str)
    ]
    ocr_table = config.get("ocr", {})
    drive_table = ocr_table.get("drive", {}) if isinstance(ocr_table, dict) else {}
    root_folder = drive_table.get("root_folder", "") if isinstance(drive_table, dict) else ""
    if not isinstance(ocr_table, dict):
        reasons.append(f"[ocr] must be a table, got {ocr_table!r}")
    elif not isinstance(drive_table, dict):
        reasons.append(f"[ocr].drive must be a table, got {drive_table!r}")
    elif not isinstance(root_folder, str):
        reasons.append(f"[ocr.drive].root_folder must be a string, got {root_folder!r}")
    named = (paths.get("root", ""), getattr(args, "root", None), os.environ.get("FC_ROOT"))
    if not any(str(root).strip() for root in named if root is not None):
        reasons.append("no document root - set [paths].root in config.toml, or FC_ROOT")
    return [f"cannot tell which folders Drive syncs: {reason}" for reason in reasons]


def _resolve_drive_config(args: argparse.Namespace) -> drive_mod.DriveConfig:
    """`[ocr.drive]`; a missing or malformed table falls back to defaults."""
    ocr_table = load_config(args.config).get("ocr")
    return drive_mod.DriveConfig.from_mapping(
        ocr_table.get("drive") if isinstance(ocr_table, dict) else None
    )


def _effective_excludes(args: argparse.Namespace) -> tuple[str, ...]:
    """What `ingest` actually excludes: `[ingest].exclude` when set, else the defaults.

    Always with the merge archive, which `iter_candidates` prunes whatever the config says.
    """
    excludes = load_config(args.config).get("ingest", {}).get("exclude")
    if isinstance(excludes, (list, tuple)) and excludes:
        return (*(str(pattern) for pattern in excludes), ingest_mod.ARCHIVE_DIRNAME)
    return (*ingest_mod.DEFAULT_EXCLUDES, ingest_mod.ARCHIVE_DIRNAME)


def cmd_ocr_run(args: argparse.Namespace) -> int:
    db_path = _require_database(args)
    root = resolve_root(args)
    inbox, rel_prefix = resolve_inbox(args, root) if args.inbox else (None, "")
    config = _resolve_ocr_config(args)
    session = None
    if "drive" in config.ladder:
        session = drive_mod.open_session(_resolve_drive_config(args), _resolve_data_dir(args))
    conn = db.connect(db_path)
    try:
        summary = ocr_mod.run_ocr(
            conn, root, config=config, limit=args.limit, drive=session, rel_prefix=rel_prefix
        )
    finally:
        conn.close()
    payload = {
        "db": str(db_path),
        "root": str(root),
        "ladder": list(config.ladder),
        "min_confidence": config.min_confidence,
        **summary.as_dict(),
    }
    text = (
        f"{inbox or root}: {summary.documents} document(s), {summary.pages} page(s) - "
        f"{summary.ok} ok, "
        f"{summary.pending_drive} pending drive, "
        f"{summary.pending_vision} pending vision, {summary.skipped} skipped, "
        f"{summary.exhausted} exhausted, {summary.degraded} degraded (toolchain), "
        f"{summary.errors} error(s)"
    )
    if session is not None:
        payload["drive"] = session.as_dict()
        text += (
            f"\ndrive: {session.status}"
            + (f" ({session.reason})" if session.reason else "")
            + f", {session.fetched} fetched, {session.empty} empty, {session.failed} failed, "
            f"{session.swept} swept, {session.delete_failures} delete failure(s)"
        )
        if session.needs_auth and not args.json:
            print(f"drive: not authorized - run {drive_mod.AUTH_COMMAND}", file=sys.stderr)
    _emit(args, payload, text)
    return 0


def cmd_ocr_auth(args: argparse.Namespace) -> int:
    """One-time interactive Drive authorization; the token lands in `[paths].data_dir` only."""
    data_dir = _resolve_data_dir(args)
    if data_dir is None:
        raise SystemExit(
            "error: no data directory - set [paths].data_dir in config.toml; Drive credentials "
            "live only there (see config.example.toml)"
        )
    unjudged = _unjudged_secret_dirs(args)
    if unjudged:
        raise SystemExit(f"error: Drive credentials refused: {'; '.join(unjudged)}")
    try:
        result = drive_mod.authorize(
            data_dir,
            client_secret=Path(args.client_secret) if args.client_secret else None,
            forbidden=_forbidden_secret_dirs(args),
        )
    except ValueError as exc:
        raise SystemExit(f"error: {exc}") from exc
    except OSError as exc:
        raise SystemExit(f"error: cannot write Drive credentials to {data_dir}: {exc}") from exc
    _emit(
        args,
        result,
        f"authorized: token written to {result['token_path']} "
        f"(scopes: {', '.join(result['scopes'])})",
    )
    return 0


def _read_submitted_text(args: argparse.Namespace) -> str:
    if args.text_file == "-":
        return sys.stdin.read()
    path = Path(args.text_file)
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise SystemExit(f"error: cannot read {path}: {exc}") from exc


def _drive_submit_text(result: dict) -> str:
    if not result["pages_marked"]:
        return f"document {result['document_id']}: no pending page(s); nothing committed"
    if result["empty"]:
        return (
            f"document {result['document_id']}: empty drive result; kept existing text on "
            f"{result['pages_marked']} page(s)"
        )
    return (
        f"document {result['document_id']}: {result['chars']} character(s) committed as drive "
        f"across {result['pages_marked']} page(s)"
    )


def cmd_ocr_submit(args: argparse.Namespace) -> int:
    """Commit agent-supplied text: one page from the vision rung, or a document from drive."""
    db_path = _require_database(args)
    text = _read_submitted_text(args)
    conn = db.connect(db_path)
    try:
        document_id = ocr_mod.resolve_document(
            conn, document_id=args.document, sha256=args.sha256, rel_path=args.rel_path
        )
        if args.source == "drive":
            if args.page is not None:
                raise ValueError(
                    "--page is not valid with --source drive: Drive returns one text blob per "
                    "document, with no page boundaries"
                )
            result = ocr_mod.submit_drive_text(conn, document_id, text)
            text_line = _drive_submit_text(result)
        else:
            if args.page is None:
                raise ValueError("--page is required with --source vision")
            result = ocr_mod.submit_vision_text(conn, document_id, args.page, text)
            text_line = (
                f"document {result['document_id']} page {result['page']}: "
                f"{result['chars']} character(s) committed as vision"
            )
    except ValueError as exc:
        raise SystemExit(f"error: {exc}") from exc
    finally:
        conn.close()
    _emit(args, {"db": str(db_path), **result}, text_line)
    return 0


def cmd_find(args: argparse.Namespace) -> int:
    db_path = _require_database(args)
    conn = db.connect(db_path)
    try:
        hits = search_mod.find(conn, args.query, limit=args.limit or search_mod.DEFAULT_LIMIT)
    except ValueError as exc:
        raise SystemExit(f"error: {exc}") from exc
    finally:
        conn.close()
    payload = {"query": args.query, "count": len(hits), "hits": [hit.as_dict() for hit in hits]}
    text = "\n".join(
        f"{hit.rel_path or hit.sha256[:12]} - {hit.snippet}" for hit in hits
    ) or "no matches"
    _emit(args, payload, text)
    return 0


def _locate_text(result: dict) -> str:
    if not result["found"]:
        return f"{result['sha256']} not found"
    paths = ", ".join(
        occurrence["rel_path"]
        + (f" (missing since {occurrence['missing_since']})" if occurrence["missing_since"] else "")
        for occurrence in result["occurrences"]
    )
    text = f"{result['sha256']} found: {paths or 'no known path'}"
    if result["superseded_by"]:
        text += f", superseded by {result['superseded_by']}"
    return text


def cmd_locate(args: argparse.Namespace) -> int:
    """Resolve sha256 hashes to paths and metadata (docs/Architecture_Interop.md section 8).

    A miss is an answer, not a failure: the exit code stays 0. The hashes are checked before the
    database, because `db.connect` creates parent directories.
    """
    try:
        hashes = locate_mod.normalise_hashes(args.sha256)
    except ValueError as exc:
        raise SystemExit(f"error: {exc}") from exc
    conn = db.connect(_require_database(args))
    try:
        results = locate_mod.locate(conn, hashes)
    finally:
        conn.close()
    payload = {"count": len(results), "results": results}
    _emit(args, payload, "\n".join(_locate_text(result) for result in results))
    return 0


def cmd_propose(args: argparse.Namespace) -> int:
    """Build a rename/move *plan*. Writes at most one file, and never under the document root.

    No file is written for `--dry-run`, or for `--skip-empty` when no document is planned.

    `apply` is phase 6's verb; this one proposes (docs/Architecture.md section 6). An
    all-unclassified corpus is a report, not a failure - the exit code stays 0, `doctor`'s rule.
    """
    db_path = _require_database(args)
    root = resolve_root(args)
    taxonomy_path = resolve_taxonomy_path(args)
    template = _resolve_naming_template(args)
    taxonomy_exists = taxonomy_path.is_file()
    taxonomy = taxonomy_mod.load_taxonomy(taxonomy_path)

    plan_dir = resolve_plan_dir(args, root)  # guards --out and --plan-dir alike, before any work
    inbox, rel_prefix = resolve_inbox(args, root) if args.inbox else (None, None)
    conn = db.connect(db_path)
    try:
        entries, summary = organize_mod.build_plan(
            conn,
            root,
            taxonomy=taxonomy,
            template=template,
            limit=args.limit,
            document_id=args.document,
            rel_prefix=rel_prefix,
        )
    finally:
        conn.close()

    plan_id = organize_mod.new_plan_id()
    plan_path = None
    skip_empty = args.skip_empty and summary.documents == 0
    if not args.dry_run and not skip_empty:
        target = Path(args.out) if args.out else plan_dir / f"{plan_id}.json"
        try:
            plan_path = organize_mod.write_plan(
                entries,
                summary,
                target,
                plan_id=plan_id,
                root=root,
                taxonomy_path=taxonomy_path,
                template=template,
            )
        except OSError as exc:
            raise SystemExit(f"error: cannot write plan to {target}: {exc}") from exc

    payload = {
        "db": str(db_path),
        "root": str(root),
        "taxonomy": str(taxonomy_path),
        "taxonomy_exists": taxonomy_exists,
        "taxonomy_rules": len(taxonomy.rules),
        "template": template,
        "plan_id": plan_id,
        "plan": str(plan_path) if plan_path else None,
        "dry_run": bool(args.dry_run),
        **summary.as_dict(),
        "entries": [entry.as_dict() for entry in entries],
    }
    if inbox is not None:
        payload["inbox"] = str(inbox)
    # Say which rules file was read and whether it was there: an all-unclassified run caused by a
    # taxonomy that is simply absent must be explainable from the output alone (issue #18).
    taxonomy_note = (
        f"{len(taxonomy.rules)} rule(s)" if taxonomy_exists else "missing, 0 rules"
    )
    not_written = "not written (--dry-run)" if args.dry_run else "not written (no documents)"
    _emit(
        args,
        payload,
        f"{inbox or root}: {summary.documents} document(s) - {summary.move} move, {summary.noop} noop, "
        f"{summary.unclassified} unclassified, {summary.collision} collision, "
        f"{summary.errors} error(s); {summary.rule_matched} by rule, "
        f"{summary.agent_matched} by agent\n"
        f"taxonomy: {taxonomy_path} ({taxonomy_note})\n"
        f"plan: {plan_path if plan_path else not_written}",
    )
    return 0


def cmd_propose_merge(args: argparse.Namespace) -> int:
    """Propose joining two partial scans into one PDF. Writes one plan file, outside the root.

    `apply` executes the plan and `undo` reverses it (docs/Architecture.md section 6).
    """
    db_path = _require_database(args)
    root = resolve_root(args)
    plan_dir = resolve_plan_dir(args, root)
    if args.out and os.name == "nt" and ":" in Path(args.out).name:
        # `<root>:plan.json` has a parent outside the root, yet names a stream on the root folder.
        out = Path(args.out)
        holder = out.with_name(out.name.partition(":")[0] or out.name)
        verdict = paths_mod.containment(holder, root)
        if verdict is paths_mod.Containment.INSIDE:
            raise SystemExit(f"error: --out {args.out} is inside the document root {root}")
        if verdict is not paths_mod.Containment.OUTSIDE:
            raise SystemExit(
                "error: "
                + paths_mod.undetermined("--out", args.out, "the document root", root)
            )
    conn = db.connect(db_path)
    try:
        if not db.has_merges(conn):
            raise SystemExit("error: this index has no merge tables - run `filingcabinet migrate`")
        first = merge_mod.resolve_part(conn, root, args.first)
        second = merge_mod.resolve_part(conn, root, args.second)
        parts, evidence = merge_mod.propose_order(conn, first, second)
        if args.pages is not None:
            parts = [first, second]  # A and B are the files as typed
            runs = merge_mod.parse_pages(args.pages, first, second)
        else:
            if args.flip:
                parts.reverse()
            runs = [(number, 1, part.page_count) for number, part in enumerate(parts, start=1)]
        leading = PurePosixPath(parts[runs[0][0] - 1].rel_path)
        wanted = args.to or str(leading.with_name(f"{leading.stem}_merged.pdf"))
        _target, target_rel = apply_mod.merge_target(root, Path(wanted).as_posix())
        # Apply would index the file, and the next `ingest` would then mark it missing.
        excluded = ingest_mod.excluded_part(target_rel, _effective_excludes(args))
        if excluded is not None:
            raise ValueError(
                f"the destination {target_rel} is excluded from ingest: {excluded!r} matches "
                "[ingest].exclude"
            )
        plan = merge_mod.build_merge_plan(
            conn, root, parts, runs, evidence, target_rel,
            flipped=bool(args.flip), explicit=args.pages is not None,
        )
    except (ValueError, OSError) as exc:  # MergeError is a ValueError
        raise SystemExit(f"error: {exc}") from exc
    finally:
        conn.close()

    plan_path = None
    if not args.dry_run:
        wanted_path = Path(args.out) if args.out else plan_dir / f"{plan['plan_id']}.json"
        try:
            plan_path = organize_mod.write_plan_file(plan, wanted_path)
        except OSError as exc:
            raise SystemExit(f"error: cannot write plan to {wanted_path}: {exc}") from exc

    (entry,) = plan["entries"]
    payload = {
        "db": str(db_path),
        "root": str(root),
        "plan_id": plan["plan_id"],
        "plan": str(plan_path) if plan_path else None,
        "dry_run": bool(args.dry_run),
        "entry": entry,
    }
    pages = ", ".join(
        f"{parts[part - 1].rel_path} {start}-{end}" for part, start, end in entry["page_runs"]
    )
    how = "explicit page order" if args.pages is not None else "flipped" if args.flip else "proposed"
    lines = [
        f"{root}: merge into {entry['target_path']}, {entry['expected_pages']} page(s)",
        f"order ({how}): {pages}",
        f"evidence: {evidence['source']} - {evidence['detail']}",
        *(f"note: {note}" for note in entry["notes"]),
        f"plan: {plan_path if plan_path else 'not written (--dry-run)'}",
    ]
    _emit(args, payload, "\n".join(lines))
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    """Write the index as one JSON manifest for sibling tools (docs/Architecture_Interop.md section 9).

    Reads the index only, so the document root need not be mounted. Every refusal comes before
    the index is opened, and nothing is created until the index has been read.
    """
    db_path = _require_database(args)
    root = _configured_root(args)
    if root is None:
        raise SystemExit(
            "error: no document root - set FC_ROOT, or set [paths].root in config.toml "
            "(see config.example.toml)"
        )
    since = _parse_since(args.since)
    out = resolve_export_out(args, root, db_path)
    conn = db.connect(db_path)
    try:
        db.require_migrated(conn)
        manifest = export_mod.build_manifest(
            conn, root, since=since, include_text=args.include_text
        )
    finally:
        conn.close()
    try:
        export_mod.write_manifest(manifest, out)
    except OSError as exc:
        raise SystemExit(f"error: cannot write export to {out}: {exc}") from exc
    counts = export_mod.manifest_counts(manifest)
    _emit(
        args,
        {"out": str(out), **counts},
        f"wrote {out}: {counts['documents']} document(s), {counts['occurrences']} "
        f"occurrence(s), {counts['moves']} move(s)",
    )
    return 0


def cmd_classify(args: argparse.Namespace) -> int:
    """Record one agent verdict for a document the taxonomy rules could not classify."""
    db_path = _require_database(args)
    conn = db.connect(db_path)
    try:
        verdict = organize_mod.record_agent_classification(
            conn,
            args.document,
            party=args.party,
            doc_type=args.doc_type,
            detail=args.detail,
            doc_date=args.doc_date,
            folder=args.folder,
            tags=args.tag or (),
            note=args.note,
        )
    except ValueError as exc:
        raise SystemExit(f"error: {exc}") from exc
    finally:
        conn.close()
    stanza = organize_mod.suggested_rule(verdict)
    _emit(
        args,
        {"db": str(db_path), **verdict, "suggested_rule": stanza},
        f"document {verdict['document_id']}: recorded agent verdict "
        f"({verdict['party'] or '-'} / {verdict['doc_type'] or '-'})\n"
        f"promote it into taxonomy.toml by pasting:\n{stanza}",
    )
    return 0


def _plan_root_matches(plan: dict, root: Path) -> bool:
    """The plan's own root must be the root this run resolved.

    A plan file is human-editable input; without this a plan could retarget the tool at another
    tree (docs/Architecture.md section 6).
    """
    declared = plan.get("root")
    if not isinstance(declared, str) or not declared.strip():
        return False
    try:
        return Path(declared).resolve() == root.resolve()
    except (OSError, ValueError):
        return False


def _emit_apply(args: argparse.Namespace, db_path: Path, root: Path, verb: str,
                outcomes: list, summary) -> None:
    """Shared reporting for `apply` and `undo`: counts, then one line per non-happy outcome."""
    payload = {
        "db": str(db_path),
        "root": str(root),
        **summary.as_dict(),
        "entries": [outcome.as_dict() for outcome in outcomes],
    }
    happy = (
        (apply_mod.STATUS_MOVED, apply_mod.STATUS_MERGED, apply_mod.STATUS_ARCHIVED)
        if verb == "apply"
        else (apply_mod.STATUS_REVERSED, apply_mod.STATUS_REMOVED)
    )
    counts = (
        f"{summary.moved} moved" if verb == "apply" else f"{summary.reversed} reversed"
    )
    for count, label in (
        (summary.merged, "merged"), (summary.archived, "archived"), (summary.removed, "removed")
    ):
        if count:
            counts += f", {count} {label}"
    header = (
        f"{root}: plan {summary.plan_id} - {summary.entries} entr(ies), {counts}, "
        f"{summary.skipped} skipped, {summary.ignored} ignored, {summary.errors} error(s)"
        + (" (--dry-run: nothing written)" if summary.dry_run else "")
    )
    detail = [
        f"  {outcome.status} {outcome.from_path or outcome.to_path}: {outcome.reason}"
        for outcome in outcomes
        if outcome.status not in happy or outcome.reason
    ]
    if not outcomes and verb == "undo":
        detail = ["  nothing left to reverse"]
    _emit(args, payload, "\n".join([header, *detail]))


def cmd_apply(args: argparse.Namespace) -> int:
    """Execute an approved plan file - the only verb that renames a document.

    Acts solely on the plan named on the command line: it never re-runs `propose` and never
    moves a file the plan did not list (docs/Architecture.md section 6). A skipped entry is a
    report, not a failure - the exit code stays 0, `doctor`'s rule - and only an unusable plan
    or an unusable database exits non-zero.
    """
    db_path = _require_database(args)
    root = resolve_root(args)
    plan = apply_mod.read_plan(args.plan)
    if not _plan_root_matches(plan, root):
        raise apply_mod.PlanError(
            f"plan {args.plan} was built for root {plan.get('root')}, but this run resolves "
            f"{root} - a plan may not retarget the tool at another tree"
        )
    conn = db.connect(db_path)
    try:
        outcomes, summary = apply_mod.apply_plan(
            conn, plan, root=root, dry_run=bool(args.dry_run)
        )
    finally:
        conn.close()
    _emit_apply(args, db_path, root, "apply", outcomes, summary)
    return 0


def cmd_undo(args: argparse.Namespace) -> int:
    """Reverse every un-undone move of one plan from the move log.

    Per `plan_id`, never partial and never implicit: `undo` on an already-undone plan reports
    that there is nothing left to reverse and exits 0.
    """
    db_path = _require_database(args)
    root = resolve_root(args)
    conn = db.connect(db_path)
    try:
        outcomes, summary = apply_mod.undo_plan(
            conn, args.plan_id, root=root, dry_run=bool(args.dry_run)
        )
    finally:
        conn.close()
    _emit_apply(args, db_path, root, "undo", outcomes, summary)
    return 0


def _drive_doctor(args: argparse.Namespace, config: ocr_mod.OcrConfig) -> tuple[dict, str]:
    """Drive credential presence, scope names and the temp-folder check - never a value."""
    report = drive_mod.doctor_report(
        _resolve_drive_config(args),
        _resolve_data_dir(args, resolve=_config_relative_or_raw),
        excludes=_effective_excludes(args),
        forbidden=_forbidden_secret_dirs(args, resolve=_config_relative_or_raw),
        unjudged=_unjudged_secret_dirs(args),
    )
    warnings: list[str] = []
    if "drive" in config.ladder and not report["temp_folder_excluded"]:
        warnings.append(
            f"temp folder {report['temp_folder']!r} is not in the effective [ingest].exclude - "
            "add it, or ingest will index Drive's temporary copies"
        )
    warnings += report["warnings"]
    report["warnings"] = warnings

    def presence(flag: bool) -> str:
        return "present" if flag else "missing"

    lines = [
        f"drive: library {'installed' if report['library'] else 'not installed'}, client "
        f"secret {presence(report['client_secret'])}, token {presence(report['token'])}, "
        f"scopes {', '.join(report['scopes']) or 'none'}, temp folder "
        f"{report['temp_folder']!r} "
        f"{'excluded' if report['temp_folder_excluded'] else 'not excluded'}"
    ]
    lines += [f"warning: {warning}" for warning in warnings]
    return report, "\n".join(lines)


def _inbox_doctor(args: argparse.Namespace) -> tuple[dict, str]:
    """`[paths].inbox` as the --inbox flags would judge it. Unset is not a problem."""
    try:
        root = resolve_root(args)
    except (SystemExit, OSError, TypeError, ValueError, RuntimeError):  # TypeError: `root = 5`
        root = None
    inbox, problem = inbox_state(args, root)
    if inbox is None:
        return {"path": None, "warnings": []}, "inbox: not set"
    if problem:
        return (
            {"path": str(inbox), "warnings": [problem]},
            f"inbox: {inbox}\nwarning: {problem}",
        )
    return {"path": str(inbox), "warnings": []}, f"inbox: {inbox} (ok)"


def _unusable_path_reason(key: str, value: object, config_arg: str | None) -> str | None:
    """Why a `[paths]` value cannot be used as a path; None when it is usable or unset."""
    if value is None:
        return None
    if not isinstance(value, str):
        return f"[paths].{key} must be a path string, got {value!r}"
    if not value.strip():
        return None
    if "\0" in value:  # tested directly: an absolute value never reaches `resolve`
        return f"[paths].{key} {value!r} contains a NUL character and cannot be used as a path"
    try:
        config_relative(value, config_arg)
    except (OSError, ValueError, RuntimeError) as exc:
        return f"[paths].{key} {value!r} cannot be resolved: {exc}"
    return None


def _paths_doctor(args: argparse.Namespace) -> tuple[dict, str]:
    """The `[paths]` directories whose configured value cannot be used as a path."""
    paths = load_config(args.config).get("paths", {})
    reasons = (
        _unusable_path_reason(key, paths.get(key), args.config)
        for key in ("root", "snapshot_dir", "data_dir")
    )
    warnings = [reason for reason in reasons if reason]
    return {"warnings": warnings}, "\n".join(f"warning: {warning}" for warning in warnings)


def cmd_doctor(args: argparse.Namespace) -> int:
    """Report the OCR toolchain, Drive setup, inbox and unusable `[paths]` values.

    Absence is a report: always exits 0.
    """
    tesseract = ocr_mod.tesseract_version()
    pymupdf = ocr_mod.pymupdf_version()
    config = _resolve_ocr_config(args)
    drive_report, drive_text = _drive_doctor(args, config)
    inbox_report, inbox_text = _inbox_doctor(args)
    paths_report, paths_text = _paths_doctor(args)
    payload = {
        "tesseract": {"present": tesseract is not None, "version": tesseract},
        "pymupdf": {"present": pymupdf is not None, "version": pymupdf},
        "ladder": list(config.ladder),
        "min_confidence": config.min_confidence,
        "drive": drive_report,
        "inbox": inbox_report,
        "paths": paths_report,
    }
    try:  # the db is optional here - doctor reports the toolchain either way
        db_path = resolve_db_path(args)
    except (SystemExit, OSError, TypeError, ValueError, RuntimeError):  # TypeError: `data_dir = 5`
        db_path = None
    if not args.db and not os.environ.get("FC_DB"):
        data_dir = load_config(args.config).get("paths", {}).get("data_dir")
        if _unusable_path_reason("data_dir", data_dir, args.config):
            db_path = None  # an absolute unusable value resolves, but no database can be there
    if db_path is not None and db.database_exists(db_path):
        conn = db.connect(db_path)
        try:
            payload["db"] = str(db_path)
            payload["migrated"] = db.is_migrated(conn)
        finally:
            conn.close()
    elif db_path is not None:
        payload["db"] = str(db_path)
        payload["migrated"] = False
    text = (
        f"tesseract: {tesseract or 'not found'}\npymupdf: {pymupdf or 'not found'}\n"
        f"ladder: {', '.join(config.ladder)} (min_confidence {config.min_confidence})\n"
        f"{drive_text}\n{inbox_text}"
    )
    if paths_text:
        text += f"\n{paths_text}"
    _emit(args, payload, _mask_control(text))
    return 0


def cmd_instance_init(args: argparse.Namespace) -> int:
    try:
        result = instance_mod.init_instance(Path(args.dir), force=args.force)
    except NotADirectoryError as exc:
        raise SystemExit(f"error: {exc}") from exc
    except OSError as exc:
        raise SystemExit(f"error: cannot scaffold instance at {args.dir}: {exc}") from exc
    _emit(
        args,
        result,
        f"initialized instance at {result['path']}: "
        f"{len(result['created'])} created, {len(result['skipped'])} skipped",
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="filingcabinet", description=__doc__.splitlines()[0])
    parser.add_argument("--version", action="version", version=f"filingcabinet {__version__}")
    parser.add_argument("--db", help="index database path (overrides FC_DB and config)")
    parser.add_argument("--config", help="config.toml path (overrides FC_CONFIG)")
    parser.add_argument(
        "--snapshot-dir", help="snapshot directory (overrides FC_SNAPSHOT_DIR and config)"
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("migrate", help="apply pending migrations")
    p.add_argument("--create", action="store_true", help="bootstrap a new index database")
    p.set_defaults(func=cmd_migrate)

    p = sub.add_parser("status", help="index summary")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("ingest", help="scan the document root and index new or changed files")
    p.add_argument("--root", help="document root (overrides FC_ROOT and config)")
    p.add_argument(
        "--inbox", action="store_true", help="scan only [paths].inbox, inside the root"
    )
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("snapshot", help="write a VACUUM INTO snapshot of the index")
    p.add_argument("--no-rotate", action="store_true", help="keep every existing snapshot")
    p.set_defaults(func=cmd_snapshot)

    p = sub.add_parser("restore", help="replace the live index with a snapshot")
    p.add_argument("target", help="`latest` or the path to a snapshot file")
    p.add_argument("--dry-run", action="store_true", help="validate and report, change nothing")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("ocr", help="run the OCR ladder, or commit agent-supplied text")
    ocr_sub = p.add_subparsers(dest="ocr_command", required=True)
    q = ocr_sub.add_parser("run", help="walk the [ocr].ladder over indexed documents")
    q.add_argument("--root", help="document root (overrides FC_ROOT and config)")
    q.add_argument("--limit", type=int, help="cap the number of documents processed")
    q.add_argument(
        "--inbox",
        action="store_true",
        help="OCR only documents with a live occurrence in [paths].inbox",
    )
    q.set_defaults(func=cmd_ocr_run)
    q = ocr_sub.add_parser(
        "submit", help="commit agent-supplied text (vision page, or drive document)"
    )
    target = q.add_mutually_exclusive_group(required=True)
    target.add_argument("--document", type=int, help="document_id")
    target.add_argument("--sha256", help="document sha256 (64 hex characters)")
    target.add_argument(
        "--rel-path",
        help="occurrence path under [paths].root; needs a parent directory (a bare "
        "filename is ambiguous)",
    )
    q.add_argument(
        "--page", type=int, help="1-based page number (required for --source vision)"
    )
    q.add_argument(
        "--source",
        choices=("vision", "drive"),
        default="vision",
        help="rung the text came from: vision is per page, drive is per document",
    )
    q.add_argument("--text-file", required=True, help="file holding the text, or - for stdin")
    q.set_defaults(func=cmd_ocr_submit)
    q = ocr_sub.add_parser(
        "auth",
        help="authorize the drive rung's Drive API access (token stored in [paths].data_dir)",
    )
    q.add_argument(
        "--client-secret",
        help="OAuth desktop client JSON to copy into [paths].data_dir (needed the first time)",
    )
    q.set_defaults(func=cmd_ocr_auth)

    p = sub.add_parser("find", help="full-text search over OCR text")
    p.add_argument("query", help="search terms (FTS5 syntax is honoured when present)")
    p.add_argument("--limit", type=int, help="maximum hits to return")
    p.set_defaults(func=cmd_find)

    p = sub.add_parser(
        "locate", help="look documents up by sha256: approved metadata and every known path"
    )
    p.add_argument(
        "sha256", nargs="+", help="full 64-character hexadecimal sha256 (prefixes are refused)"
    )
    # Also accepted after the hashes. SUPPRESS, so that leaving it out here does not reset the
    # global flag given before the verb.
    p.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="machine-readable output"
    )
    p.set_defaults(func=cmd_locate)

    p = sub.add_parser(
        "propose", help="plan renames/moves from the taxonomy; writes no file under the root"
    )
    p.add_argument("--root", help="document root (overrides FC_ROOT and config)")
    p.add_argument("--taxonomy", help="taxonomy.toml path (overrides FC_TAXONOMY and config)")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--plan-dir", help="directory for the plan file (never inside the root)")
    group.add_argument("--out", help="exact plan file path (never inside the root)")
    p.add_argument("--limit", type=int, help="cap the number of documents planned")
    p.add_argument("--document", type=int, help="plan a single document_id")
    p.add_argument("--dry-run", action="store_true", help="report the plan, write no file")
    p.add_argument(
        "--inbox",
        action="store_true",
        help="plan only documents with a live occurrence in [paths].inbox",
    )
    p.add_argument(
        "--skip-empty",
        action="store_true",
        help="write no plan file when no document is planned",
    )
    p.set_defaults(func=cmd_propose)

    p = sub.add_parser(
        "propose-merge",
        help="plan joining two partial scans into one PDF; writes no file under the root",
    )
    p.add_argument("first", help="one part: its path in the root, or its full sha256")
    p.add_argument("second", help="the other part")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--flip", action="store_true", help="reverse the proposed order")
    group.add_argument(
        "--pages", metavar="SPEC",
        help="explicit page order, e.g. A1-3,B1-4: A is the first file as typed, B the second",
    )
    p.add_argument("--to", metavar="REL_PATH", help="destination, relative to the root")
    p.add_argument("--root", help="document root (overrides FC_ROOT and config)")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--plan-dir", help="directory for the plan file (never inside the root)")
    group.add_argument("--out", help="exact plan file path (never inside the root)")
    p.add_argument("--dry-run", action="store_true", help="report the plan, write no file")
    p.set_defaults(func=cmd_propose_merge)

    p = sub.add_parser(
        "export", help="write a versioned JSON manifest of the index for sibling tools"
    )
    p.add_argument("--out", required=True, help="manifest file path (never inside the root)")
    p.add_argument(
        "--since",
        help="only documents changed at or after this ISO timestamp (a UTC offset is required)",
    )
    p.add_argument(
        "--include-text", action="store_true", help="include OCR text (left out by default)"
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="overwrite an existing file that is not an export manifest",
    )
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("classify", help="record an agent verdict for one document")
    p.add_argument("--document", type=int, required=True, help="document_id")
    p.add_argument("--party", help="vendor / person / institution")
    p.add_argument("--doc-type", dest="doc_type", help="controlled vocabulary from the taxonomy")
    p.add_argument("--detail", help="free-text detail for the filename")
    p.add_argument("--doc-date", dest="doc_date", help="ISO YYYY-MM-DD")
    p.add_argument("--folder", help="proposed folder, relative to the document root")
    p.add_argument("--tag", action="append", help="tag (repeatable)")
    p.add_argument("--note", help="why the agent decided this")
    p.set_defaults(func=cmd_classify)

    p = sub.add_parser("apply", help="execute an approved plan: move files, write the move log")
    p.add_argument("plan", help="the plan file `propose` wrote (required: never applies "
                                "anything implicitly)")
    p.add_argument("--root", help="document root (overrides FC_ROOT and config)")
    p.add_argument("--dry-run", action="store_true", help="report what would move, move nothing")
    p.set_defaults(func=cmd_apply)

    p = sub.add_parser("undo", help="reverse every un-undone move of one plan from the move log")
    p.add_argument("plan_id", help="the plan_id to reverse (required)")
    p.add_argument("--root", help="document root (overrides FC_ROOT and config)")
    p.add_argument("--dry-run", action="store_true",
                   help="report what would reverse, move nothing")
    p.set_defaults(func=cmd_undo)

    p = sub.add_parser(
        "doctor",
        help="report the OCR toolchain (tesseract, PyMuPDF), Drive credentials and the inbox",
    )
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("dupes", help="duplicate detection: report tiers, label the sample")
    dupes_sub = p.add_subparsers(dest="dupes_command", required=True)
    q = dupes_sub.add_parser("report", help="exact, near-duplicate, and subset tiers")
    q.add_argument("--root", help="document root (overrides FC_ROOT and config)")
    q.add_argument(
        "--max-distance",
        type=int,
        help="perceptual-hash Hamming threshold (overrides [dedup].phash_max_distance)",
    )
    q.set_defaults(func=cmd_dupes_report)
    q = dupes_sub.add_parser("label", help="build the labelled sample used to tune thresholds")
    group = q.add_mutually_exclusive_group(required=True)
    group.add_argument("--list", action="store_true", help="pending review-queue pairs")
    group.add_argument(
        "--pair", nargs=2, type=int, metavar=("A", "B"), help="record a verdict for one pair"
    )
    group.add_argument("--export", action="store_true", help="the labelled sample as records")
    q.add_argument("--kind", choices=dedup_mod.VALID_KINDS, help="tier the pair came from")
    q.add_argument("--verdict", choices=["dup", "not-dup", "not_dup"], help="the human judgment")
    q.add_argument("--limit", type=int, help="cap the number of pending pairs listed")
    q.set_defaults(func=cmd_dupes_label)

    p = sub.add_parser("instance", help="manage the private instance repo")
    instance_sub = p.add_subparsers(dest="instance_command", required=True)
    q = instance_sub.add_parser("init", help="scaffold a new instance directory")
    q.add_argument("dir", help="target directory for the instance")
    q.add_argument("--force", action="store_true", help="overwrite existing scaffold files")
    q.set_defaults(func=cmd_instance_init)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (
        apply_mod.PlanError,
        db.NotMigratedError,
        snapshot_mod.SnapshotError,
        taxonomy_mod.TaxonomyError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
