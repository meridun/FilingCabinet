# Cross-tool interop contract

FilingCabinet and its sibling tools, [pemr](https://github.com/meridun/pemr) and
PersonalFinance, are independent programs. This page is the contract any of them follows when it
refers to, hands over, or looks up a document another one holds. It is the only interface
between them: anything it does not name, including FilingCabinet's index schema, is internal and
may change without notice. Hub: [Architecture.md](Architecture.md) §9.

## 1. Key

The cross-tool document key is the **lowercase hex sha256 of the raw file bytes**. Path and
filename are never identity: a renamed, moved, or Drive-duplicated file (`foo (1).pdf`,
"conflicted copy") is the same document when its bytes are the same.

The reference implementation is `sha256_file` in `filingcabinet/ingest.py`, which streams the
file in 1 MiB chunks and returns `hexdigest()`. pemr and PersonalFinance are bound by the same
definition; this page states it as the contract they follow, and each tool's own code is the
authority for how it computes it.

## 2. Exchange files, not databases

Tools exchange **versioned files**, never databases. No tool reads or writes another tool's
SQLite index. FilingCabinet's index (`[paths].data_dir`) has forward-only migrations and no
schema-stability promise, so it is not an API; a sibling that read it would break on any
migration.

## 3. Optional in both directions

A consumer that finds no exchange file carries on with no error: the integration is absent, not
broken. A producer never needs a consumer to exist, and writes the same output whether or not
anything reads it.

## 4. No shared runtime

No shared package, interpreter, or virtual environment between tools. Each tool installs and
runs on its own; the exchange files and the documented CLI verbs are the whole surface.

## 5. Privacy defaults

These apply to **exchange files** (manifests, claims files), not to the documents being handed
over (§7 copies a document into `[paths].inbox`, which is inside `[paths].root`):

- An exchange file carries no OCR text unless the caller explicitly asks for it.
- It is written outside `[paths].root`, so Drive does not sync it as if it were a document.
- It never enters a framework repo; the no-user-data rule of [Architecture.md](Architecture.md)
  §9 applies to it like any other user data.

## 6. Versioning

Each exchange format names its own integer version field: `manifest_version` in the export
manifest (§9), `claims_version` in claims files (#42). The rules are the same for all of them.
Adding a field does not bump the version; only a change that would make an existing consumer
misread the file does. A consumer ignores fields it does not know, and refuses (or skips the
file) on a version higher than it supports.

## 7. Inbound hand-off

A sibling tool, or its agent, hands a document to FilingCabinet without any FilingCabinet code:

1. Compute the document's sha256 (§1) and keep it.
2. Copy the file into FilingCabinet's `[paths].inbox` (read it from the instance's
   `config.toml`). Copy; do not move.
3. Run `filingcabinet --config <instance config.toml> ingest --inbox`.
4. Confirm receipt with `filingcabinet --config <instance config.toml> --json locate <sha256>`
   (§8). Read the JSON result, not the exit status, which is 0 for an unknown hash too. A **hit**
   is `found: true` with at least one occurrence whose `missing_since` is `null` and whose
   `rel_path` is under `[paths].inbox`. `rel_path` is relative to `[paths].root` with forward
   slashes, so compare it with the inbox's path relative to that root (both are in the
   `config.toml` of step 2). Match whole folder names, for example by ending the inbox path with
   `/`: a bare prefix test on `_inbox` also accepts `_inboxold/x.pdf`.
5. Only after a hit, remove the sender's own copy if it no longer needs one. On anything else,
   keep the copy and retry from step 3 or report the failure.

A live occurrence outside the inbox is not receipt. It can be the sender's own copy, indexed by an
earlier full `ingest` because the sender's folder is also inside the root, or a stale entry,
because `ingest --inbox` looks for missing files in the inbox only. Removing the sender's copy on
that evidence could remove the only one left.

FilingCabinet never reaches into another tool's folders to fetch a file; it ingests only from
its own document root, which the inbox is part of. Filing the document afterwards follows the
usual rule ([Architecture.md](Architecture.md) §6), a proposal a human approves and never an
unasked move: `ocr run --inbox`, then `propose --inbox`, then `apply`. A document already filed at
its target shows as a `collision` entry in that plan.

## 8. Outbound lookup

A tool that holds a sha256 resolves it to FilingCabinet's current view of the document (its
current path, metadata) through the export manifest (§9) or `locate`, never through the index.

```
filingcabinet [--json] locate <sha256> [<sha256> ...] [--json]
```

`locate` reads the index and writes nothing. Each argument must be a full 64-character
hexadecimal sha256. Uppercase is accepted and lower-cased; a prefix, or anything else that is not
a full hash, is an error that rejects the whole call with a non-zero exit and no results.

The JSON payload is `count` and `results`, with one result per argument in the order given:

| Field | Meaning |
|---|---|
| `sha256` | the hash looked up, in lowercase |
| `found` | whether the index holds a document with those bytes. An unknown hash is `false` with exit status 0, and its result has no further fields |
| `doc_date`, `party`, `doc_type` | as in the manifest (§9) |
| `superseded_by` | as in the manifest (§9) |
| `occurrences[]` | as in the manifest (§9): `rel_path` and `missing_since` |

`found: true` does not promise a file: every occurrence can be missing, and the list is empty when
the document's only path was overwritten with other content. A result never carries OCR text or
tags.

The MCP server exposes the same lookup as the read-only tool `locate`, with the same payload
([Architecture.md](Architecture.md) §7).

## 9. Export manifest

```
filingcabinet export --out <file> [--since <iso-timestamp>] [--include-text] [--force]
```

`export` reads the index and writes one JSON file. It never moves, renames, or ingests a
document and never writes to the index, and it works while the document root is not mounted.
The implementation is `filingcabinet/export.py`.

Top level:

| Field | Meaning |
|---|---|
| `manifest_version` | integer, `1` (§6) |
| `generated_at` | UTC ISO timestamp, taken just before the index is read |
| `root` | absolute path of the document root configured when the export ran (`FC_ROOT`, else `[paths].root`). The index does not record which root it was built from, so this is the configuration's answer, not the index's |
| `since` | the `--since` value applied, normalised to UTC, or `null` for a full export |
| `documents` | one entry per document, ordered by `sha256` |

Each document:

| Field | Meaning |
|---|---|
| `sha256` | the key (§1) |
| `size_bytes`, `mime` | from the file |
| `doc_date`, `party`, `doc_type`, `detail` | human-approved metadata, committed by `apply`; `null` until then |
| `superseded_by` | the sha256 of the merged file that now holds this document's pages, or `null` (see below) |
| `occurrences[]` | every known path, ordered by `rel_path`: `rel_path` (relative to `root`, forward slashes) and `missing_since` (`null` while the file is there, otherwise when a scan first missed it) |
| `moves[]` | every move `apply` made, oldest first: `plan_id`, `from_path`, `to_path`, `applied_at`, `undone_at` (`null` unless undone) |
| `ocr_text` | present only with `--include-text`; `null` when there is no text |

**Merged documents.** Joining two partial scans ([Architecture.md](Architecture.md) §6) creates a
file with a new sha256. A hash a sibling tool stored for a part keeps resolving, and
`superseded_by` names the merged file. That file can be merged again, so follow the chain until
`superseded_by` is `null`. The part's own path reads as missing, its last move names the archived
original, and another live copy of the part can still exist. Undoing the merge sets the field back
to `null`; the merged file's hash then still resolves, with every path missing.

Version 1 carries no tags. The only tags the index stores are an agent's unapproved verdicts, and
every other metadata field here has been approved by a human.

### Filtered exports (`--since`)

`--since` keeps a document when it was first seen, updated, moved, un-moved, or had a path go
missing at or after the timestamp. The timestamp must carry a UTC offset (`Z` counts); a previous
manifest's `generated_at` can be passed as it is. A kept document is exported whole, so a consumer
replaces its record for that sha256.

When `since` is not `null`, a sha256 that is absent from the manifest may still be indexed. Only a
full export can show that a document is not.

`--since` is an optimisation and can miss changes:

- **A file overwritten in place.** The path moves to the new content's document, which is
  exported, but the old document is not marked as changed. A `rel_path` belongs to one document at
  a time, so when it appears under a new sha256, drop it from the old one.
- **A `restore`.** It installs an older index; take a full export afterwards.
- **A run in progress.** `apply` and `undo` stamp every move with the time the run started, and
  `ocr run` and `ingest` stamp each document before finishing it. A change committed just after an
  export can therefore carry a time before that export's `generated_at`, and the next
  `--since <generated_at>` does not select it.

A consumer that uses `--since` must also take a periodic full export, and replace everything it
holds with it.

### Where the file goes

Keep manifests in `<instance>/exports/`, which the instance's `.gitignore` already ignores. This
is a convention, not a default: `--out` is required. A missing parent directory is created.

`--out` is resolved first, links included, and always refused when it is:

- inside the document root (both `FC_ROOT` and `[paths].root`, when both are set);
- the index database or its `-wal` / `-shm` sidecar;
- the config file;
- a directory, or anything else that is not a regular file.

The first three are judged by filesystem identity as well as by resolved path, so an alias
spelling (`\\?\C:\...`, `\\localhost\C$\...`) is refused too, and so is a path whose identity
cannot be read. That last refusal says containment "could not be determined" and is a precaution:
spell both paths as local paths (for example `C:\...`); if they already are, restore permission to
read the unreadable file or list the unreadable directory, and to list the directory above it.

An existing export manifest of any version is overwritten. Any other existing file is refused
unless `--force` is passed; `--force` does not lift the refusals above. A refused run writes
nothing.

The write is atomic (a temporary file in the same directory, then a rename), so a reader never
sees a partial manifest. If the write fails, the previous file is left as it was.
