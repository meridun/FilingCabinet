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

Each exchange format carries an integer `version`. Adding a field does not bump it; only a
change that would make an existing consumer misread the file does. A consumer ignores fields it
does not know, and refuses (or skips the file) on a `version` higher than it supports.

## 7. Inbound hand-off

**Pending #40 (`locate`) — not yet built.** Step 4 describes the procedure once it ships, and
this status line is removed when it does.

A sibling tool, or its agent, hands a document to FilingCabinet without any FilingCabinet code:

1. Compute the document's sha256 (§1) and keep it.
2. Copy the file into FilingCabinet's `[paths].inbox` (read it from the instance's
   `config.toml`). Copy; do not move.
3. Run `filingcabinet --config <instance config.toml> ingest --inbox`.
4. Confirm receipt with `filingcabinet --config <instance config.toml> locate <sha256>` (#40).
   A hit means FilingCabinet has indexed the bytes.
5. Only after a hit, remove the sender's own copy if it no longer needs one. On a miss, keep the
   copy and retry from step 3 or report the failure.

FilingCabinet never reaches into another tool's folders to fetch a file; it ingests only from
its own document root, which the inbox is part of. Filing the document afterwards follows the
usual rule ([Architecture.md](Architecture.md) §6), a proposal a human approves and never an
unasked move: `ocr run`, then `propose --inbox`, then `apply`. A document already filed at its
target shows as a `collision` entry in that plan.

## 8. Outbound lookup

**Pending #39 (export manifest) and #40 (`locate`) — not yet built.** Neither exists today;
this status line is removed when they ship.

A tool that holds a sha256 resolves it to FilingCabinet's current view of the document (its
current path, metadata) through the export manifest (#39) or `locate` (#40), never through the
index.
