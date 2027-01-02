# Architecture

Hub doc. Decisions here were fixed in the 2026-09-07 design interview; subsystem pages
(`Architecture_<Subsystem>.md`) split off as phases land and this page grows past a map.

## 1. Two truths

| Concern | Source of truth | Notes |
|---|---|---|
| Document bytes | The Drive-synced local folder (`[paths].root`) | Google Drive's client replicates it. FilingCabinet reads it and writes to it only on an approved `apply`. The Drive API is used only by the opt-in `drive` OCR rung (§5): read-only, plus temporary objects in a dedicated, excluded folder: one copy of a one-page document, or one upload for each page of a longer document that needs Drive. |
| Identity and metadata | SQLite index on a non-synced local path (`[paths].data_dir`) | WAL mode. Cloud sync corrupts `-wal`/`-shm` sidecars, so only `VACUUM INTO` snapshots go to `[paths].snapshot_dir`. |

**The document ID is the sha256 of the file bytes.** Filenames are derived, renameable labels.
This is what makes dedup free, makes Drive conflict copies (`foo (1).pdf`, "conflicted copy")
detectable as the same document, and gives sibling tools (pemr, PersonalFinance) a stable key to
reference without depending on paths or on this schema — see
[Architecture_Interop.md](Architecture_Interop.md).

## 2. Schema (migration `001_init.sql`)

- `document` — one row per distinct hash; all metadata (date, party, type, OCR text) attaches
  here, never to a path.
- `occurrence` — one row per path under the root currently holding that content. Several
  occurrences of one document are exact duplicates on disk.
- `move_log` — every applied rename/move with `plan_id`, for undo and audit. Written only by
  `apply`.
- `merge_log`, `merge_part` (migration `007_merge.sql`) — every applied merge and its two parts
  (§6). Retiring a part is an ordinary move, so it is a `move_log` row too. Two views are the only
  definitions of their terms: `superseded` (a part of a merge that stands, and the merged file's
  sha256) and `merge_hidden` (what `find` and dedup leave out).
- `drive_lookup` (migration `008_drive_lookup.sql`) — one row per one-page document Google Drive
  could not find: how many lookups missed and when the last one did (§5). A longer document is not
  looked up; a row an older version left for one is deleted once its pages have been asked.
- `schema_migrations` — forward-only numbered `.sql` files in `migrations/`.

Later phases add: page-level hashes (dedup), FTS5 over `ocr_text` (search), a `classification`
table for agent verdicts (rule matches are recomputed from the taxonomy config, never stored —
§6), a review-queue table (uncertain dupes and proposals).

## 3. Ingest (phase 2)

`filingcabinet ingest` walks the root, hashes new or changed files (skip when `mtime` and size
match the last occurrence row), records page count and mime, and marks vanished paths
`missing_since` rather than deleting rows. Drive conflict-copy filename patterns are flagged.
Incremental and resumable; safe to run on a schedule.
`ingest --inbox` narrows the walk to `[paths].inbox`, and the missing sweep is limited to the same
subtree, so a scoped run never marks a path elsewhere under the root as missing.

Migration `002_ingest.sql` adds the two columns ingest needs: `occurrence.conflict_kind`
(NULL = ordinary path, `drive_numbered` for `foo (1).pdf`, `drive_conflicted_copy` for a
"conflicted copy" filename) and `occurrence.hashed_at` (when the current `document_id` binding
was computed). Migration `003_scan.sql` adds the `scan` table (one AUTOINCREMENT row per
ingest run) and `occurrence.last_scan_id`: the missing sweep orders by that monotonic token
rather than by wall-clock time, which on a coarse system clock can tie between runs.
Candidate extensions and exclude patterns default in `filingcabinet/ingest.py`
and are overridable via `[ingest]` in `config.toml`; an extension the OCR render stack cannot
open is indexed by hash only (§5). The merge archive, `_filingcabinet-archive/` (§6), is always
pruned, whatever `[ingest].exclude` says. `ingest --json` reports scanned / new /
changed / unchanged / missing / error counts.

## 4. Dedup (phase 3)

Three tiers, each feeding a `dupes report`:

1. **Exact** — same sha256, several occurrences. Zero false positives.
2. **Near-duplicate** — the same physical pages scanned twice differ byte-wise. Page-level
   perceptual hash (Hamming distance under `[dedup].phash_max_distance`) plus OCR-text shingle
   similarity once OCR exists. Matches land in a review queue, not an auto-merge.
3. **Subset** — every page hash of A appears in B (a 3-page scan inside a 10-page scan).

Tiers 2 and 3, and the list of pending reviews, leave out the documents in `merge_hidden`: the
parts of a merge that stands (each is a true subset of the merged file), and the merged document
of an undone merge while no live file holds it. Review rows are kept, only not listed.

Thresholds need a labelled sample from the real corpus; `dupes label` builds it.

Migration `004_dedup.sql` adds the three tables this runs on: `page_hash` (per-page perceptual
hash), `dupe_review` (the queue — `status` is `pending`, `dup`, or `not_dup`; nothing is ever
auto-merged), and `dupe_label` (the labelled sample). The perceptual-hash stack is the optional
`dedup` extra: without it `dupes report` still reports the exact tier and says
`phash_available: false`.

On a large corpus the near/subset passes stop at a candidate-pair budget and report
`truncated: true` in `--json` — a truncated run is a partial scan of tiers 2-3, not a clean bill
of health; re-run or narrow the corpus if that matters for a given pass.

## 5. OCR (phase 4)

A ladder, configured in `[ocr].ladder` (default `["local", "vision"]`), walked per page until
confidence clears `[ocr].min_confidence`:

1. **local** — PyMuPDF reads embedded text layers directly; tesseract (invoked directly, no
   ocrmypdf/Ghostscript) runs on rasterized pages, rendered into an OS temp dir. Free, private,
   batchable.
2. **drive** — Google Drive's own text layer, opt-in by adding `"drive"` to `[ocr].ladder`
   (never in the default). `ocr run` walks it unattended through the Drive API
   (`filingcabinet/drive.py`, the optional `drive` extra, imported lazily) once
   `filingcabinet ocr auth [--client-secret FILE]` has run the one-time desktop OAuth flow and
   stored the token in `[paths].data_dir` (§9). Scopes are `drive.readonly` plus `drive.file`,
   never wider. Drive exposes OCR text only through a Google Docs conversion, and returns it as
   one blob with no page boundaries and no confidence. So the rung makes a temporary Google Doc in
   one dedicated folder (`[ocr.drive].temp_folder`, default `filingcabinet-ocr-tmp`, at the top of
   My Drive), exports it as plain text, and **permanently** deletes it — also when the export
   fails. What it converts depends on the page count:
   - **A one-page document:** the rung finds the file on Drive and copies it there, server-side.
   - **A longer document:** each page that reaches the rung is cut out as a one-page PDF and
     uploaded. Pages another rung read are not sent. The file itself is not looked up, so its pages
     are uploaded even when the file has not synced or `root_folder` is wrong.

   The text, without Drive's trailing `Image labels:` annotation, goes on the page it came from at
   a fixed `DRIVE_CONFIDENCE`, so `document.ocr_text` holds each page once. The cost is one
   conversion per page: on a host without tesseract a long scan sends every page. Pages are
   committed one by one, so a run that hits a quota resumes where it stopped.
   The folder and the temporary documents carry an `appProperties` mark and a random name; only
   marked objects are ever written, deleted or swept. Each `ocr run` first sweeps the marked
   copies an earlier crash left behind, but only those Drive reports as created at least 24 hours
   ago (`drive.SWEEP_MIN_AGE`): a younger copy, or one with no creation time, may be in use by
   another run, on this machine or another. After a crash, a copy of the document or page
   therefore stays in Drive for at least 24 hours. Nothing else in Drive is ever written. Where
   `[paths].root` is itself under My Drive, Drive desktop briefly syncs a stub of the copy back
   down, so the folder must be in `[ingest].exclude` (`doctor` warns when the effective excludes
   miss it).
   **File identity**, for a one-page document, is a path walk from My Drive (through
   `[ocr.drive].root_folder`, the Drive path of `[paths].root`, `""` for My Drive itself) along
   the occurrence's `rel_path`, trying up to five live occurrences. Every folder step must be
   unique, and a title hit counts only when exactly one file of that name has the occurrence's
   `size_bytes` — the same title exists in several folders — otherwise the answer is
   `drive_not_found`, never a guess. No Drive id is persisted. `ocr run --inbox` tries the
   document's inbox occurrences only, never a copy outside.
   **Whose text it is.** `page_ocr.ocr_source` is `drive_page` for one page's own text out of
   several, and `drive` for the text of a whole document: a one-page document, an `ocr submit
   --source drive`, or a row from before pages were converted one by one. Those older rows put the
   whole document's text on one page, so it repeats what the other pages hold. `status` counts such
   documents (`drive_mixed_documents`: at least two pages with text, one of them `drive`). No run
   fetches them again by itself. The count can include a document whose text is right: a merge
   made by an older version from one-page parts that Drive had read.
   **Transient errors.** Every API call is retried up to three attempts in all, with exponential
   backoff from about one second plus jitter, on an `HttpError` 429/500/502/503/504 and on
   transport-level failures (httplib2, `TransportError`, socket errors); a 4xx other than 429,
   a `RefreshError`, and any other exception are not retried. Only once the attempts are
   exhausted does the failure become its note and reach the breaker below, so one flaky
   call no longer degrades the rest of the run while a sustained outage still costs one
   failing call. A retried write that landed server-side leaves at most one extra marked object,
   which a later run's sweep absorbs once it is 24 hours old.
   **Notes.** Environment class — `drive_offline`, `drive_unauthenticated` (including the 7-day
   refresh-token expiry of an OAuth app in Testing status; `ocr run` then names `filingcabinet ocr
   auth`), `drive_quota` — counts in `degraded`, trips a per-run breaker (no further API calls
   that run) and resumes at `drive` next run. Quality class — `drive_empty`,
   `drive_convert_failed`, `drive_too_long` — is Drive's final answer for that page: it is
   recorded there only, and the document's other pages are still asked. An environment failure is
   not about a page, so the remaining pages get its note without a call and are asked on the next
   run. `drive_not_found` is for one-page documents only and is retried within a bound (after the
   next paragraph); a 404 for an uploaded page means the temp folder or the new document vanished,
   and counts as `drive_offline`. `drive_convert_failed` is also what a page that cannot be cut
   out gets, and what any error the Drive module does not recognise becomes, so a misread
   transient failure is final too, for that page; the agent fallback below recovers a page that is
   `pending_vision`. Either way the page lands `skipped` at the rung, never raises, and the walk
   continues to `vision`. A blank page in a longer document is therefore `drive_empty` and, with
   `vision` after `drive`, left `pending_vision`: nothing has read it. Without a usable session
   (extra missing, no `data_dir`, no client secret or token, invalid temp-folder name) the rung
   records `rung_unavailable:drive` and resumes there once authorized. When tesseract is missing
   too and `local` comes before `drive`, the page shows `tesseract_missing` instead of either
   note: it resumes at `local` and still reaches `drive` in the same run.
   **One fetch per answer.** Drive's final answer is kept in the page's `note` beside the reason
   another rung could not run (`tesseract_missing;drive_empty`). Once a page records one, the rung
   replays it without a call or a session: no later run fetches that page, or looks up a one-page
   document, whether tesseract is still missing or has been installed since, and an install still
   gives `local` its one attempt. A page an older version stored as plain `tesseract_missing` does
   not say whether Drive answered, so it is fetched at most once more. In the same way, a `local`
   read made while the page waits for Drive is not repeated: an empty or failed one is kept in the
   note (`drive_offline;tesseract_empty`), and a weak one is known by its `ocr_source`. While
   tesseract stays installed a page is therefore read once, or twice if Drive had answered
   `drive_not_found`; an unimplemented rung name before `local` lifts that bound. Both bounds
   assume an unchanged ladder and runs that do not overlap: two runs at the same time can each
   fetch once.
   **Retrying `drive_not_found`** (one-page documents). The file may only be late in uploading, so
   later runs ask again: at most six lookups per document, with at least 0, 1, 6, 24 and 72 hours
   between them (`ocr.DRIVE_RETRY_DELAYS`), counted in `drive_lookup` (§2). Only a
   `drive_not_found` answer counts; an environment failure changes nothing, and any other answer
   deletes the row. A document with no row is due at once, which covers pages recorded before
   migration 008. A retry asks Drive directly and does not walk the ladder again: text is written
   to the page, and a miss leaves the page as it was, still open to `vision`. Once the lookups are
   spent no run asks again; the agent fallback below then recovers a page that is
   `pending_vision`. With no `vision` rung after `drive` there is no such page: add `vision` as
   the last rung, run `ocr run`, then submit. Scoped and plain runs share these lookups. A run
   with `--inbox` that finds no inbox copy on Drive counts a miss even if a copy outside the inbox
   is there. A later plain run can still find that copy, but frequent `--inbox` runs can use up
   the lookups before a plain run looks for it. A page of a longer document that an older version
   recorded as `drive_not_found` was never answered: the next run with a usable session uploads
   it, whatever its lookups.
   **Agent fallback.** `filingcabinet ocr submit --source drive` still commits a Drive blob an
   agent fetched through its own Drive connector, for documents the API path skips, resolved by
   `--document`, `--sha256` or `--rel-path` (never by bare title). It differs from `ocr run`: the
   blob covers the whole document and has no page boundaries, so it lands on the lowest waiting
   page as `drive`, and the document's other waiting pages (`pending_vision` included) are
   resolved at `drive` with their own text kept. In a document with other text it repeats that
   text. A page that is not `pending_vision` (or a legacy `pending_drive`) is left alone (the
   command prints "nothing committed" and exits `0`), so with no `vision` rung after `drive`, a
   page whose lookups are spent needs the steps above first. An empty answer is recorded as
   `drive_empty` and never overwrites what the local rung read. Remote-only and drift listing are
   still deferred (§10).
3. **vision** — the agent reads the page image and supplies text via `filingcabinet ocr submit`;
   the tool validates and commits with `ocr_source = 'vision'` at confidence `1.0`. Last resort,
   costs tokens; never run automatically by `ocr run` — a page needing it is left `pending_vision`
   for the agent to close out. `--page` is required for `--source vision` (omitting it, or any
   other invalid `ocr submit` combination, now exits `1` from `cmd_ocr_submit`'s own validation
   rather than argparse's exit `2`).

Migration `005_ocr.sql` adds `page_ocr` (one row per page: `confidence`, `rung`, `ocr_source`,
`status` — `ok | pending_drive | pending_vision | skipped | exhausted`, `note` for the
machine-readable reason, joined as `<reason>;<local answer>;<drive answer>` when more than one
part applies; `ocr run` no longer produces `pending_drive`, which survives only on
rows an older index parked for the agent)
and `document_fts`, an external-content FTS5 index over `document.ocr_text` kept in sync by three
triggers (insert/delete/update-of-`ocr_text`) that are its only writers. Those columns are plain
`TEXT` with no `CHECK`, so a new rung adds vocabulary without a migration. Migration
`008_drive_lookup.sql` adds `drive_lookup`; until it is applied `ocr run` works but never retries
`drive_not_found`.
`document.ocr_source`
keeps the coarse `local | drive | vision` vocabulary from §2; `page_ocr.ocr_source` is the finer
`local_text | local_tesseract | drive | drive_page | vision`, where both Drive values roll up to
`drive`.
`filingcabinet find <query> [--json]` queries the index;
`filingcabinet doctor` reports tesseract presence/version (and PyMuPDF's), and for the drive rung
the extra's presence, client-secret and token presence, granted scope names and the temp-folder
exclusion check — never a credential value — without raising when anything is absent.

**Candidates.** `ocr run` attempts every document with a live occurrence, opening it with
PyMuPDF; when identical bytes are indexed under several names it prefers one whose extension is
in `ocr.OCR_EXTENSIONS`. That set — PDF, XPS, EPUB, CBZ, FB2, MOBI, SVG, plain text, HTML and
the raster formats MuPDF decodes (PNG, JPEG, TIFF, BMP, GIF, JPEG 2000, PNM family, PSD) — is
independent of the `[ingest].extensions` defaults and is not a filter: it names the types the
render stack is expected to open, so a failure to open one is a corrupt or unreadable file and
is counted in `errors`. Any other type that does not open — a `.qfx` / `.ofx` export an instance
adds to `[ingest].extensions`, or the default `.webp` and `.heic`, for which MuPDF has no
decoder — stays indexed by hash only: no `page_ocr` rows, no `ocr_text`, not findable by
content, and not an error, since it would otherwise be counted again on every run. A file that is
missing, locked or encrypted, or that fails part-way through OCR, is an error for any type. A type
outside the set that the installed MuPDF does open is OCR'd like any other.
`ocr run --inbox` narrows the candidates to live occurrences under `[paths].inbox`, matched on
whole folder names as `propose --inbox` does. A document that also has a copy outside is opened by
its inbox path, the extension preference applies among the inbox names only, `--limit` counts
inbox documents, and with nothing in the inbox no file is opened. The ladder, the output keys and
the exit status are those of a plain run.

Per-page confidence is persisted so a re-run is resumable: a page already at or above
`min_confidence` is skipped. A page below threshold normally resumes at the rung *after* the one
last recorded (strictly advancing, terminating in `exhausted`) — except a rung that was
*unavailable* in the environment (tesseract missing, an unimplemented rung name, no usable Drive
session, or a Drive environment note) resumes *at* that rung, so installing tesseract or
authorizing Drive and re-running actually picks the page back up. When two rungs are unavailable
and `drive` is in the ladder, the page keeps the reason of the first in ladder order (an
unimplemented rung gives way to a later one); a `local` read already made is not repeated while
the page waits for Drive. With `drive` in the ladder,
pages that never got an answer from it also resume there once: a legacy `pending_drive` row,
and a `pending_vision` row recorded past `drive` with no `drive_*` note (the backlog from before
the rung). A page whose note records a drive answer is never fetched again; a page past `drive`
whose only answer was `drive_not_found` gets the bounded, Drive-only retry described above
instead, even when a later rung's note has replaced it. Either way, a
page carrying text is never blanked by a later pass that reads less (a re-escalation preserves the
prior text/confidence/source until something better replaces it), so raising `min_confidence`
cannot silently drop a document out of `find`. `ocr run --json` reports a `degraded` count —
pages currently deferred for an environment reason — alongside the status counts, and, with
`drive` in the ladder, a `drive` block (`available`, `reason`, `status`, `fetched`, `empty`,
`failed`, `swept`, `delete_failures`, plus `hint` when re-authorization is needed). `fetched`,
`empty` and `failed` count answers: one for a one-page document, one per page of a longer one.
`failed` includes answers that took no conversion: a page reached after the breaker tripped, or one
that could not be cut out of its document.

`ocr submit` can run while `ocr run` is working on the same document: no write lock is held while
a page is read or fetched from Drive. A page that another command changed after the run read the
document's rows is left as it is, and the run's own result for it is discarded and not counted in
`pages`. That includes Drive's text for the page; the document's other pages get their own.

## 6. Organize (phases 5-6)

**Rules first, agent for the remainder.** An instance-side `taxonomy.toml` (never committed to
this repo — §9) holds doc types, parties (`display` name plus `aliases`), and rules. A rule names
an `id`, optional `party` / `doc_type` / `folder` / `tags`, and match terms (`all` — every term
must appear; `any` — at least one must appear, when non-empty; `none` — none may appear;
`regex` — optional, searched case-insensitively). Rules are tried in `(priority descending, id
ascending)` order — a total order, so a plan is reproducible — and the first match wins. A rule
with none of `all` / `any` / `regex` matches nothing on purpose: a catch-all would silently claim
every document. A document no rule matches is `unclassified` and waits for an agent verdict,
submitted through `filingcabinet classify` and persisted in the `classification` table
(migration `006_organize.sql`, one row per document, `provenance='agent'`). **Rule matches are
never persisted** — they are a pure function of `taxonomy.toml` recomputed on every `propose`, so
an edited rule takes effect immediately without a stale stored copy; a stored agent verdict
outranks a competing rule. `classify` also prints a paste-ready `[[rules]]` stanza so a good
verdict can be promoted into a rule — the tool never edits `taxonomy.toml` itself, the same
never-act-unasked posture as document moves.

`propose` writes a **plan file** (JSON, one per run, named `plan-<timestamp>-<hex>.json`; none
with `--skip-empty` when no document is planned) to
`[paths].plan_dir`, which must resolve outside `[paths].root` — a plan is a proposal, not a
document, and `propose` refuses to start if the configured or `--out` path would land inside the
root. Containment is judged by filesystem identity as well as by resolved path, so an alias
spelling (`\\?\C:\...`, `\\localhost\C$\...`) of a directory inside the root is refused too. When
`propose` or `propose-merge` says containment "could not be determined", a path could not be
resolved or an identity could not be read, and the refusal is a precaution: spell both paths as
local paths (for example `C:\...`); if they already are, restore permission to list the unreadable
directory and the one above it.

The plan is `{plan_version, plan_id, created_at, root, taxonomy, template, summary,
entries[]}`. Each entry carries, per document: `current_path`, `target_path`, `folder`,
`target_name`, `fields` (the raw classification values — `party`, `doc_type`, `detail`,
`doc_date`), `tags`, `provenance` (`rule` or `agent`), `rule_id`, `date_source` (`agent`,
`rule-regex`, `first`, `last`, or `null` for an unclassified entry — where `doc_date` came from,
so a wrong date is diagnosable from the plan alone), `detail_source` (`agent`, `rule-regex`,
`rule`, or `null` — the same for `detail`), and `status` — `move` (rename
and/or folder change), `noop` (target equals current path), `unclassified`, `collision` (the
target already exists on disk and isn't this document's own path, or no suffix could be
derived), or `error` (e.g. a folder that would resolve outside the root).

Two *in-plan* documents rendering one target is **not** a collision: the first claimer keeps the
plain name and each later one is retargeted to `<stem>_<sha256[:6]><ext>`, a `move` entry whose
`note` reads `suffixed: collision with document <id>`, so both documents stay in the plan and
both are visible to the reviewer. The suffix is content-derived — taken only from the
index-computed `document.sha256`, never from OCR text, the current filename, or the document id —
so it is stable across runs; *which* twin keeps the plain name follows the plan's
`ORDER BY document_id` and can change if a re-ingest renumbers documents, which is acceptable
because both entries are proposals a human reviews. A document whose `sha256` yields fewer than
six hex characters keeps the `collision` status rather than taking a junk suffix.

> **Security-critical: `target_path` vs. `fields`.** `entries[].target_path` is the only
> sanitized, root-verified value in a plan file, and the only one `apply` (phase 6) may act on.
> `entries[].fields` holds the raw, pre-sanitization classification values for display and
> debugging — `party`/`detail`/`doc_date` come from OCR text (attacker-influenceable content
> inside a scanned document) and can contain path separators, `..`, or other characters that are
> stripped from a filename. `apply` must never re-render a name from `fields`, and must re-run
> the containment check on `target_path` (`resolved.is_relative_to(root.resolve())`) immediately
> before touching the filesystem — `propose`'s own containment check is time-of-check, and
> `apply` runs later, against a filesystem that may have changed underneath it.

Rendering a target name is layered defense, because phase 6 executes these paths: (1) a
`folder` that is absolute, drive-qualified, or contains `..` is rejected at taxonomy-load time
(and identically for an agent-supplied `--folder`); (2) `sanitize_component` NFKC-normalizes
each rendered field, replaces every path separator and anything outside `[A-Za-z0-9._-]` with
`_`, strips leading/trailing separators, and guards Windows-reserved device names
(`CON`, `PRN`, `NUL`, `COM1-9`, `LPT1-9`); (3) the final target is resolved against the root and
must be `is_relative_to` it, or the entry becomes `status='error'` instead of a move. The
template (`[naming].template`, default `{doc_date}_{party}_{doc_type}_{detail}`) is tokenized,
never passed to `str.format`, so a document whose OCR text literally contains `{party}` cannot
influence rendering; an unresolved field drops together with its preceding separator (no
`detail` renders `2026-02-03_Northwind_invoice`, not a trailing underscore).

`propose` is **read-only on both the document tree and the index**: it opens nothing under
`[paths].root` for writing (the plan file is the only output, and it is forced outside the root)
and writes nothing to `document` — `doc_date`/`party`/`doc_type`/`detail` stay `NULL` until
`apply` commits an approved plan. The only index write in this phase is the explicit `classify`
verdict.

> **Single write path.** `filingcabinet/apply.py` is the only module in the package permitted to
> rename, create or delete a file under `[paths].root` — `organize.py`'s `propose` contract ("nothing here renames,
> moves, or opens a file under the root for writing") stays literally true. `apply` acts only on
> an explicit plan file passed on the command line; it never calls `organize.build_plan` and never
> re-derives or re-runs `propose` itself. The plan file is treated as **untrusted, human-editable
> input**, not a trusted artifact of its own `propose` run: containment (`target_path` and
> `current_path` both `is_relative_to(root.resolve())`) is re-checked immediately before every
> write rather than trusted from the plan, the rendered name is never re-derived from `fields`,
> and the plan's own `root` must match the root this run resolves from flags/env/config — a plan
> file cannot retarget the tool at another tree.

`apply <plan>` (phase 6) executes an approved plan against `target_path`: per entry it re-stats
`current_path` and compares `(mtime, size)` against the pair recorded **into the plan itself**
(`PLAN_VERSION` 3) — not re-read from `occurrence`, because an `ingest` run between `propose` and
`apply` would otherwise refresh the index and silently mask a file that changed underneath the
plan. A stability mismatch or a locked/unopenable file (the sync client mid-write) is skipped and
named in the run's report, never fatal to the rest of the batch; `apply` refuses a plan built
under an older `plan_version` outright ("re-run propose") rather than guess at its shape.

> **Write-ahead move-log.** Per move, the `move_log` row is committed *before* the irreversible
> rename — unlogged means unreversible, which the invariant below forbids. If the rename itself
> then fails, the row is deleted (an in-process failure leaves no orphan); a crash between the two
> leaves a row `undo` reports as "target no longer on disk" and skips, reconciled by the next
> `ingest`. `apply` is also the one place `doc_date` / `party` / `doc_type` / `detail` are
> committed to `document` from the plan's `fields` — `propose` never writes them.

`undo <plan_id>` reverses every un-undone `move_log` row for that plan back to `from_path`, with
the same stability/lock checks before each reverse move; a row already undone, or whose
`to_path` no longer matches the tree, is skipped and reported rather than erroring the batch.
Both verbs are `--dry-run`-able (report, write nothing — no move, no `move_log` row, no
`occurrence` update) and neither ever acts without an explicit plan file / `plan_id` argument.

### Merging two partial scans

A document scanned in two sittings is two files. `propose-merge <first> <second>` proposes
joining them: a human names the pair, by path or sha256, and the verb writes one plan file outside
the root with `kind: "merge"` (a plan without a `kind` is a move plan). The plan holds both source
hashes, the order and the evidence for it (printed page numbers, else scan time, else filename),
the page runs, the expected page count and the destination. `--flip` reverses the order and
`--pages A1-3,B1-4` sets it page by page. Only unencrypted PDFs are accepted, and PyMuPDF (the
`dedup` or `ocr` extra) is required.

The same `apply` and `undo` execute and reverse it. A merge is one unit, unlike a batch of moves:

- **Apply** checks everything before the first write: both parts by `(mtime, size)` and by
  content hash, every page used exactly once, the page count, a free destination. It stages the
  merged PDF in `_filingcabinet-archive/<plan_id>/`, commits the log rows, renames the staged file
  into place, moves the parts into that folder as `1_<name>` and `2_<name>`, then updates the
  index. Pages are copied, never re-rendered; bookmarks, form fields and attachments are not
  carried, and the plan notes them.
- **The originals are never deleted.** The archive is inside the root, so Drive still backs it up.
- **The merged document is a new document**, unfiled until `propose` and `apply` file it. The
  parts' OCR text is copied to its pages (Drive text of a one-page part becomes `drive_page`), but
  not Drive's answers for the parts (§5): Drive was never asked about the merged file. Merging the
  same parts again after an undo makes another new document: the new PDF has a different sha256.
- **A failure is put back** and leaves no log row. A crash leaves the rows on purpose, with
  `merge_log.completed_at` null, and `undo <plan_id>` finishes the recovery.
- **Undo** moves the parts back, then deletes the merged PDF, the only document this tool ever
  deletes. It does so only while the file still hashes to the logged sha256 and both parts are
  back. If the file changed, or was moved since, undo changes nothing and says so.
- **Newest first.** While a merged file is itself a part of a later merge, undoing the earlier one
  is refused and names the later `plan_id`.
- **What stays in the index.** After an undo the merged document's row and text remain, hidden
  from `find` and dedup. OCR text added to it after the merge stays on that row: it is not copied
  to the restored parts, and a later re-merge does not get it, so those pages need OCR again.
  `find` hides a part of a standing merge even when another live copy of it exists, because the
  merged document already holds its text. `status` and `scripts/export_ocr_text.py` still count
  and export hidden documents.

The date in a filename is the date the document pertains to, extracted from OCR text. The
accepted formats are ISO, `D Month YYYY`, `Month D, YYYY`, compact `DD-Mon-YYYY` / `DD-Mon-YY`
(`29-sep-2025`, separators `-` and `.` only), and numeric `D/M/YYYY` or `D/M/YY`.
`[taxonomy].date_order` (default `dmy`) breaks a numeric day/month ambiguity, and does so before
the year is widened, so it means the same thing at either year width. A 2-digit year `YY` resolves
to `20YY` unless that would put the date more than one year in the future, in which case it
resolves to `19YY` — a future document date is more likely a misread than a real one, so the rule
leans to the past. The pivot reads the current year, so it moves with the calendar: the same
`YY` can resolve to a different century depending on when `propose` runs, not on anything in the
document. An invalid calendar date such as `31/02/2026` yields no date rather than a
guess. Selection is **positional**: the first (or, per rule, last) date *on the page* wins,
whichever format matched it — format order breaks a tie only between two formats matching at the
same offset, so a garbled month-name date further down cannot outrank a good date on the first
line. Scan date stays in the index.

**Per-rule date selection.** A document's front page often carries several dates, and the one a
document is filed by is not always the first one on the page — a bank statement, for example,
usually shows an issue date plus both ends of the statement period. A `[[rules]]` entry can name
which date it means: an optional `date_regex` (case-insensitive, searched, exactly one capture
group) captures the date directly; an optional `date = "first" | "last"` selects among every
parseable date in the text when no regex is given, or as the fallback when the regex is absent or
finds nothing parseable. A rule with neither key keeps the plain first-date-in-the-document
behaviour — first by position, per the paragraph above — so adding these keys to one rule never
changes what any other rule does. Precedence is
**agent verdict › `date_regex` › `date` selector › first-date default** — an explicit `classify`
verdict always outranks a rule. The winning source is recorded per entry as `date_source` (above),
never silently. **Security-relevant:** a `date_regex` capture is only ever *parsed*, never
interpolated — it is handed to the same calendar parser as every other date source, so `doc_date`
is structurally either `None` or an `_iso`-validated `YYYY-MM-DD`; an operator regex cannot smuggle
path separators or other characters into a proposed name through this route, and `sanitize_component`
still runs on every rendered field regardless. `date_regex` shares `regex`'s trust posture — it is
operator-authored config compiled once at load and run over a length-capped window — so keep it
small, and note that it is deliberately single-line scoped (`.` does not cross a newline): a
period line an OCR pass breaks mid-way falls through to a `date = "last"` companion instead of
matching garbage, which is why the shipped example rule ships both keys together.

**Per-rule detail selection.** `{detail}` is the only template field that can tell two documents
apart once date, party, and doc_type agree — two prescriptions filled the same day, two policy
documents issued together. A `[[rules]]` entry can carry an optional `detail_regex`
(case-insensitive, searched, exactly one capture group) whose capture becomes `{detail}` for that
document; the rule's static `detail` is the fallback when the key is absent or the regex finds
nothing. Precedence is **agent verdict › `detail_regex` capture › static `detail` › none**, the
date chain with the static key in the selector's slot, and the winner is recorded per entry as
`detail_source`. A capture holding no alphanumeric character is refused in favour of the fallback,
because `sanitize_component` would reduce it to nothing and silently erase the field.
**Security-relevant:** unlike a `date_regex` capture — which is *parsed* into an `_iso`-validated
date and so cannot carry arbitrary characters — a `detail_regex` capture is **text** taken
straight out of OCR content. It is therefore exactly as trusted as a static `detail` or an agent
`--detail` is today: it lands raw in `fields` (the pre-sanitization record) and
`sanitize_component` at render time is what keeps separators, `..`, control characters, and
reserved device names out of `target_path`. Template rendering is tokenized, so a capture
containing `{party}` cannot be interpreted as a template.

**Config-relative path resolution.** A relative value under `[paths]` in `config.toml` (`root`,
`data_dir`, `snapshot_dir`, `taxonomy`, `plan_dir`) resolves against **the config file's own
directory**, not the process's working directory — so a scheduled task or an agent invoked from
an unrelated `cwd` still finds the right instance. `--flags` and `FC_*` environment variables are
shell inputs and keep their working-directory-relative meaning; an absolute `[paths]` value
passes through unchanged either way. `propose`'s text and `--json` output report the taxonomy
path it resolved and its rule count (or `missing, 0 rules`), so an all-unclassified run is never
a silent miss of the wrong file.

**Tools never move or rename files unasked.** This is the invariant every change is measured
against.

## 7. Agent surface (phase 7)

Every CLI verb takes `--json`. `filingcabinet/mcp_server.py` is a thin MCP server wrapping eight
of them as typed tools:

| Tool | CLI verb | Mode |
|---|---|---|
| `status` | `status` | read |
| `find` | `find` | read |
| `locate` | `locate` | read |
| `dupes` | `dupes report` | read |
| `ingest` | `ingest` | write (index only) |
| `propose` | `propose` | write (a plan file, never a document) |
| `apply` | `apply` | write |
| `undo` | `undo` | write |

Each tool's parameters mirror that verb's flags (plus `db` / `config`), and the result is the
verb's `--json` payload verbatim: the wrapper builds the argv it would have typed, parses it with
the CLI's own parser, dispatches in-process with stdout captured, and returns the parsed JSON.
Config and DB resolution are therefore identical to the CLI's, flag for flag - there is no
business logic in the wrapper and no subprocess. An expected failure (missing database, unusable
plan, bad taxonomy) surfaces as an MCP tool error carrying the CLI's own message.

The wrapper adds **no** mutation path of its own (section 6): `apply` requires the path of a plan
file that already exists and `undo` a `plan_id`, both forwarded verbatim - there is no combined
propose-then-apply tool and no default plan discovery, so an agent must name a plan a human can
read first. A merge plan goes through the same two tools. `propose-merge`, `classify`, `dupes label`, `ocr`, `migrate`, `snapshot`/`restore`, `export`, `doctor`
and `instance init` stay CLI-only.

Run it over stdio with `filingcabinet-mcp` (or `python -m filingcabinet.mcp_server`). The engine
and CLI need none of the MCP dependency - only the server entry point imports it, lazily;
`pip install filingcabinet[mcp]` adds it.

## 8. Snapshot and restore (index only)

Independent of the phase chain above — the index needs backup/recovery regardless of which
phases have landed.

`filingcabinet snapshot` writes a timestamped, consistent copy of the live index to
`[paths].snapshot_dir` via `VACUUM INTO` (never a raw file copy — WAL mode makes that unsafe).
Repeated runs rotate: every snapshot from the last 14 days is kept, then the newest per ISO week
for 12 weeks beyond that; the newest snapshot is never deleted.

`filingcabinet restore latest` (or an explicit snapshot path) validates the chosen file first
(`PRAGMA integrity_check`, `schema_migrations` present) and aborts before touching anything if
validation fails. On success it banks a rescue copy of the index it's about to replace under
`[paths].data_dir/rescue/` (so a restore is itself undoable), clears stale `-wal`/`-shm`
sidecars left by the replaced index, runs forward migrations so an older snapshot lands on the
current schema, and reports row counts per table. Neither verb reads or writes anything under
`[paths].root` — both operate on the index only.

`[paths].snapshot_dir` is trusted storage, not just a backup location: `restore latest` installs
whatever file parses as the newest snapshot there, so keep it on a synced folder only you write
to.

## 9. Instance model and privacy

- **Framework repo (this one):** public-capable. `.gitignore` blocks document formats and
  databases; `npm run check:docs` fails CI on any tracked offender.
- **Instance directory (per user, private, optionally a git repo):** `config.toml`, taxonomy
  and rules, index snapshots. `move_log` lives only in the index; the `export` verb writes a
  view of it to a manifest file ([Architecture_Interop.md](Architecture_Interop.md) §9). The
  instance is a plain local directory; `instance init`
  runs no `git init`, and nothing in it is committed anywhere unless the user chooses to.
  Documents stay in the Drive folder; Drive is their backup. That includes the originals a merge
  retired, which is why the archive (§6) is inside the root. This deliberately diverges from
  pemr-data, which commits a content-addressed copy of every scan. Scaffold one with
  `filingcabinet instance init <dir>` - see [Development_Instance.md](Development_Instance.md).
- **Secrets (the drive rung's OAuth client secret and token):** live only in
  `[paths].data_dir` (`drive_client_secret.json`, `drive_token.json`), never in the framework
  repo, never in a folder Drive syncs, and never in `--json` output, logs or errors —
  reports carry presence and scope names only. The synced folders are `[paths].root`,
  `[paths].snapshot_dir` and My Drive, which is found by removing `[ocr.drive].root_folder` from
  the end of the root, and only when it matches there. `ocr auth` refuses a `data_dir` anywhere
  in them. It also refuses when it cannot tell which folders they are: no root is set, `root`,
  `snapshot_dir` or `root_folder` is not text, or `[ocr]` or `[ocr].drive` is not a table.
  `doctor` warns in the same cases. The token is written owner-only where the OS
  honours mode bits; NTFS does not, so on Windows keep `data_dir` under your user profile or
  restrict its ACL to your account (a `C:\filingcabinet-data` inherits ACLs other local users
  can read).
- **Sibling tools (pemr, PersonalFinance):** independent. All three use the sha256 of the file
  bytes as the document key, so a sibling referencing a FilingCabinet document is a lookup, not a
  dependency. No shared code, runtime, or DB; the contract is
  [Architecture_Interop.md](Architecture_Interop.md).

Security-relevant rule the OCR path (§5) upholds and any later rung (`drive`, or a toolchain
installer) must preserve: document content never reaches a shell (tesseract runs as an argv list,
never `shell=True`, on a code-constructed path, with a timeout) and OCR never writes under
`[paths].root` (rasterization lands in an OS temp dir) — the same read-only-on-the-tree posture
as ingest and dedup. The drive rung keeps it: it calls a library, never a CLI, and the one file it
writes locally is the one-page PDF it uploads, in the same OS temp dir and removed after the page.
It makes two kinds of Drive-side write, both marked, in the dedicated, excluded folder and
permanently deleted after export: a server-side copy of a one-page document, and an upload of one
page of a longer document. An upload sends page content to the account even when the file itself
is not on Drive. Drive-returned text is untrusted like agent text:
length-capped, bound as a SQL parameter, never a path.

## 10. Open questions

- Local-to-Drive drift that has not synced down as a file needs the Drive API. The credential
  and file-identity groundwork now exists (the drive rung, §5); drift listing itself is still
  deferred.
- Windows OCR toolchain (tesseract) install remains manual (`doctor` reports presence/version,
  landed in phase 4; an installer or `doctor --fix` is still open). See
  [Development.md](Development.md).
- graphify over OCR text exports for cross-document entity linking: **answered, no-go**
  (provisional, synthetic corpus) — see
  [Development_GraphifyExperiment.md](Development_GraphifyExperiment.md).
