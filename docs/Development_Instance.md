# The instance directory

FilingCabinet is split in two (see [Architecture.md](Architecture.md) §9):

| Framework repo (this one) | Instance directory (yours, private, optionally a git repo) |
|---|---|
| engine, CLI, migrations, tests, docs | `config.toml` for your machine |
| public-capable | taxonomy and naming rules |
| **never** holds user data | index snapshots (`snapshot_dir` exports) |
| `.gitignore` + `npm run check:docs` enforce that | `exports/`, the place for manifests written by `filingcabinet export` (gitignored; [Architecture_Interop.md](Architecture_Interop.md) §9) |

Documents themselves live in the Drive-synced folder and are never copied into the framework repo or the instance directory —
Drive is their backup. This deliberately diverges from `pemr-data`, which commits a
content-addressed copy of every scan.

The live index database is in neither: it sits at `[paths].data_dir`, which must be a local-only
directory. Cloud sync corrupts SQLite WAL sidecars mid-write; only the `VACUUM INTO` snapshots in
`snapshot_dir` are safe to sync.

## Standing one up

```
filingcabinet instance init C:\filingcabinet-instance
```

Sample output:

```
initialized instance at C:\filingcabinet-instance: 7 created, 0 skipped
```

The verb scaffolds seven files and nothing else — no `git init`, no remote, no network call.
Whether the directory becomes a git repo is your call.

| File | Purpose |
|---|---|
| `config.toml` | seeded from the framework's `config.example.toml`; edit for your machine |
| `taxonomy.toml` | seeded from the framework's `taxonomy.example.toml`; your classification rules (see *Writing taxonomy rules*, below) |
| `README.md` | the "do not grant broad Drive or app access" warning, what lives here, and the scheduling recipes |
| `.gitignore` | backstop blocking document formats, databases, and credential files |
| `CLAUDE.md` | pins the framework version this instance tracks and restates the invariants for agents |
| `arrivals.cmd` | Windows script for a scheduled inbox run (*Running it on a schedule*, below) |
| `arrivals.sh` | the same script for cron |

`instance init` is idempotent and **never overwrites**: re-running it reports existing files as
`skipped` and leaves your edits alone. `--force` rewrites them (it will clobber an edited
`config.toml` — take a copy first). `--json` emits `{"path", "created", "skipped"}`.

## Editing `config.toml`

At minimum set `[paths]`:

- `root` — the Drive-synced document folder. Bytes live here.
- `inbox` — the folder inside `root` where a scanner, a phone, or another tool drops new files.
  `ingest --inbox`, `ocr run --inbox` and `propose --inbox` work on that folder only (*Filing new
  arrivals*, below). Optional: without the key only those three flags fail.
- `data_dir` — **local-only**, never inside Drive/OneDrive/Dropbox. The live index runs in WAL
  mode and cloud sync will corrupt it.
- `snapshot_dir` — cloud-synced; consistent single-file snapshots land here.

`doctor` warns about a `root`, `snapshot_dir` or `data_dir` value that cannot be used as a path.

Then create the index:

```
filingcabinet --config C:\filingcabinet-instance\config.toml migrate --create
filingcabinet --config C:\filingcabinet-instance\config.toml status
```

## Scheduling the ingest sweep

The recurring sweep runs **from the instance, not from the framework checkout**. The framework
checkout is neither the working directory for a scheduled run nor a place user data may land;
point every invocation at the instance's `config.toml` with `--config`.

Windows Task Scheduler (the primary host):

```
schtasks /Create /TN FilingCabinetIngest /SC HOURLY ^
  /TR "python -m filingcabinet --config C:\filingcabinet-instance\config.toml ingest"
```

cron:

```
0 * * * * python -m filingcabinet --config /home/you/filingcabinet-instance/config.toml ingest
```

Use `python -m filingcabinet` rather than the `fc` console script where `pip install -e .` could
not create the shim (Windows). Add `--json` if the schedule feeds a log parser.

`ingest` only reads the document root and writes index rows — it never moves or renames a
document. Reorganization stays behind `propose` / `apply`
([Architecture.md](Architecture.md) §6).

## Filing new arrivals

Plain `ingest` scans `[paths].root` (the inbox included), subject to `[ingest].exclude`, and
plain `ocr run` and plain `propose` cover the whole index. To handle only what has just arrived,
put the file in `[paths].inbox` and run:

```
filingcabinet --config C:\filingcabinet-instance\config.toml ingest --inbox
filingcabinet --config C:\filingcabinet-instance\config.toml ocr run --inbox
filingcabinet --config C:\filingcabinet-instance\config.toml propose --inbox
filingcabinet --config C:\filingcabinet-instance\config.toml apply <plan file>
```

- `ocr run --inbox` comes before `propose`: rules match on the extracted text. It opens only files
  in the inbox, including for a document that also has a copy elsewhere. A finished document still
  in the inbox is opened again, but its finished pages are not read again.
- With the opt-in `drive` rung, `ocr run --inbox` looks on Drive for the inbox copy of a one-page
  document only; a longer document is not looked up, because its pages are uploaded. If that copy
  has not reached Drive yet, the answer is `drive_not_found`, even when a copy outside the inbox
  is on Drive. Later runs ask again, at most six times in all per document with growing waits
  between them. Runs with and without `--inbox` share those lookups, so frequent `--inbox` runs
  can use them up before a plain `ocr run` looks for the copy outside. Once they are used up,
  recover the page with `filingcabinet ocr submit --source drive` as described under *Enabling the
  Drive OCR rung*, below.
- `propose --inbox` plans the copy in the inbox. A document already filed at its target shows as
  a `collision` entry, and nothing is proposed for the filed copy.
- The inbox must exist, be inside `root`, and not match `[ingest].exclude`; otherwise all three
  flags stop with an error and `doctor` prints a warning. Spell it the way `root` is spelled: a
  mapped drive or UNC alias of the same folder is refused.
- `status` adds the number of documents currently in the inbox.

### Running it on a schedule

`instance init` scaffolds `arrivals.cmd` and `arrivals.sh`. Each runs these steps against the
`config.toml` beside it, in order, and stops at the first one that fails:

1. `ingest --inbox`
2. `ocr run --inbox`
3. `propose --inbox --skip-empty`, which writes no plan when the inbox holds no document

They never call `apply`: a person reviews the plan and applies it.

Windows Task Scheduler. Run this in Command Prompt (cmd.exe), not PowerShell, because Windows
PowerShell breaks the nested quotes into separate arguments:

```
schtasks /Create /TN FilingCabinetArrivals /SC HOURLY /ST 00:30 /TR "\"C:\filingcabinet-instance\arrivals.cmd\""
```

cron:

```
30 * * * * sh "/home/you/filingcabinet-instance/arrivals.sh"
```

Setting it up:

- **Virtual environment:** set `PYTHON` at the top of the script to that environment's
  interpreter. The default is the `python` on the scheduled job's `PATH`.
- **Instance path:** avoid `&`, `^`, `%`, `$` and backticks in it. The schedule commands above
  and `arrivals.cmd` can misread them.
- **Existing instance:** re-run `instance init` without `--force` to add the scripts, and add
  `arrivals.log` to `.gitignore` by hand.
- **Keep the plain `ingest` task** for the rest of the root. Half past the hour avoids starting
  together with it, but an ingest that takes longer than half an hour can still overlap.
- **Do not let two OCR runs overlap**, including a manual `ocr run` during a scheduled one: with
  the `drive` rung each can fetch the same document once. Task Scheduler does not start a second
  copy of a running task by default. cron does, so wrap the command in `flock -n <lock file>`
  where `flock` is available.
- `ocr run --inbox` covers the inbox only. Documents elsewhere under the root still need a plain
  `ocr run`, which opens every indexed document each time.

Finding and applying the plan:

- Each run appends its output to `arrivals.log` in the instance, including the path of the plan it
  wrote. Plans land in `[paths].plan_dir`, or in `plans` under `data_dir` when that is unset.
  `status` shows how many documents are in the inbox.
- While a document waits in the inbox, every run writes a new plan. Start from the newest (names
  sort by UTC time), review it, then apply that same file by name, with
  `apply <plan file> --dry-run` first. Do not look up "the newest" again when you apply: a run may
  have written another plan since your review.
- Older plans are superseded. `apply` skips an entry whose source file has gone.

Checking for problems:

- A failed step gives exit status 1 (Task Scheduler's *Last Run Result*) and an
  `arrivals: <step> failed` line in the log. A single unreadable file is not a failed step: the
  verbs count it under `error(s)` and exit 0.
- OCR problems are not failed steps either. `ocr run` exits 0 when PyMuPDF, tesseract or the
  `drive` rung's library is missing, and when Drive authorization has expired; `propose` may then
  leave the document `unclassified`. Check the `ocr run` lines in the log for a non-zero
  `pending vision`, `skipped`, `exhausted`, `degraded` or `error(s)`, or a `drive:` line that
  gives a reason or asks for `ocr auth`, and run `doctor`.
- `pending vision` means that no local rung could read the page, so it waits for an agent to
  supply its text with `ocr submit --source vision`. Only the run that first read the page counts
  it; later runs show 0. For an `unclassified` document in the newest plan, look back to the run
  that first saw it. Once the text is submitted, the next run plans the document with it.
- With the `drive` rung, a one-page file that has not reached Drive yet (`drive_not_found`) is
  looked up a limited number of times, and an hourly schedule uses each lookup as soon as it is
  due. After the last one, scheduled runs never ask again; recover the page as described under
  *Enabling the Drive OCR rung*, below.
- `arrivals.log` grows by a few lines per run and is never rotated. It is safe to delete between
  runs.

## Writing taxonomy rules

`propose` (`docs/Architecture.md` §6) classifies against `taxonomy.toml`, which lives beside
`config.toml` in your instance directory by default (`[paths].taxonomy`, or `--taxonomy` /
`FC_TAXONOMY` to point elsewhere) — never in the framework repo. `instance init` scaffolds a
starting file; `filingcabinet/templates/taxonomy.example.toml` in the framework repo documents
the format with synthetic vendors.

- **Matching order.** Rules run in `(priority descending, id ascending)` order; the first match
  wins. A document no rule matches is `unclassified` in the plan and waits for an agent verdict.
- **Recording a verdict:** `filingcabinet classify --document <id> --party P --doc-type T
  [--detail D] [--doc-date YYYY-MM-DD] [--folder F] [--tag T ...]`. This persists one row per
  document (`classification` table, `provenance='agent'`) and **outranks** a competing rule on
  the next `propose`.
- **Promoting a verdict into a rule.** `classify` prints a paste-ready `[[rules]]` stanza in its
  output. Paste it into `taxonomy.toml` yourself and adjust `all`/`any`/`none`/`regex` as needed
  — `classify` never edits the rules file; that is your call, the same posture as `apply` never
  moving a file unasked.
- **A missing or empty `taxonomy.toml` is not an error** — every document just routes to the
  agent. `propose`'s text and `--json` output report the exact file path it read and its rule
  count, so an all-unclassified run because the wrong file was read is never silent.
- Rule text is matched case-insensitively against whitespace-normalized OCR text; a party's
  `aliases` widen the `any` terms of every rule naming that party. Keep `regex` patterns small —
  matching is capped at the first 200k characters of a document's text.

## Applying and undoing a plan

`apply <plan>` (`docs/Architecture.md` §6) is the one command that renames files in your document
root, and the plan file it reads is the only thing that steers it — review a plan before applying
it, the same as reviewing a diff before merging. Skipped entries (a file that changed since
`propose`, a locked file, a stale `plan_version`) are reported, not silently dropped; re-run
`propose` and `apply` the fresh plan for anything skipped.

- **Dry-run first:** `filingcabinet apply plan-<...>.json --dry-run` reports every move it would
  make without touching the tree or the index.
- **Undo by plan, not by move:** `filingcabinet undo <plan_id>` reverses every un-undone move that
  plan made. Pass `--root` explicitly if you ever run `undo` from an instance directory other than
  the one that produced the plan — `undo` re-resolves the log's relative paths against whatever
  root the run points at, and the log itself does not record which root a plan was built for, so
  pointing `undo` at the wrong instance's root can reverse-move a same-named file in that tree.
- A move is logged (`move_log`, written before the file is touched) before it happens, so an
  interrupted `apply` never leaves an unlogged, hence unreversible, move — the next `ingest`
  reconciles anything left inconsistent.

## Joining two partial scans

When one document was scanned in two sittings (`docs/Architecture.md` §6):

1. After upgrading, run `filingcabinet migrate` once. Outstanding plans must be re-proposed.
2. `filingcabinet propose-merge scans/first.pdf scans/second.pdf` prints the order, the evidence
   for it and the destination. Add `--flip`, or `--pages A1-3,B1-4`, if the order is wrong.
3. `filingcabinet apply merge-<...>.json` creates the joined PDF and moves the two originals to
   `_filingcabinet-archive/` in the document root. Do not edit or delete files there: `undo` needs
   them.
4. `filingcabinet undo <plan_id>` puts both originals back and deletes the joined PDF, unless it
   changed in the meantime. OCR text added to the joined PDF after the merge is not copied back to
   the originals; run OCR on them again if they need it.

## Enabling the Drive OCR rung (opt-in)

The `drive` rung reads Google Drive's own text layer through the Drive API. It is off unless
`drive` is in `[ocr].ladder`; the design is in [Architecture.md](Architecture.md) §5.

1. `pip install filingcabinet[drive]`.
2. Create a desktop OAuth client in your own Google Cloud project and download its client secret
   JSON.
3. Set `[ocr.drive].root_folder` to where `root` sits below My Drive (`"Documents"` for
   `C:\Users\you\My Drive\Documents`) **before** running `ocr auth`. My Drive is found by removing
   it from the end of `root`; without a match only `root` and `snapshot_dir` are protected, and a
   `data_dir` elsewhere in My Drive is not refused.

   Then run `filingcabinet ocr auth --client-secret <file>`. It stores `drive_client_secret.json`
   and `drive_token.json` in `[paths].data_dir` and refuses a `data_dir` under `root`,
   `snapshot_dir` or that My Drive folder (all Drive-synced). It also refuses when no root is set,
   when `root`, `snapshot_dir` or `root_folder` is not text, and when `[ocr]` or `[ocr].drive` is
   not a table; `doctor` warns in the same cases. If `root` is a link and a local `data_dir` is
   refused, spell `root` (and `FC_ROOT`, if used) by its real path.

   A refusal (or a `doctor` warning) that containment "could
   not be determined" is a precaution: spell both paths as local paths (for example `C:\...`); if
   they already are, restore permission to list the unreadable directory and the one above it.
   On NTFS the owner-only file mode is not enforced: keep `data_dir` under your user profile.
4. Add the temp folder (`[ocr.drive].temp_folder`, default `filingcabinet-ocr-tmp`) to
   `[ingest].exclude`. `doctor` warns when it is missing.
5. Add `"drive"` to `[ocr].ladder`. While the OAuth app is in Testing status the token expires
   after 7 days: `ocr run` then reports `drive_unauthenticated` and a re-auth hint; run
   `ocr auth` again.

After upgrading an existing index, run `filingcabinet migrate` once. Until then `ocr run` works as
before but never asks Drive again about a file it could not find, and does not say so; `status`
lists the pending migration.

In a document with more than one page, each page the local rung cannot read is uploaded to the temp
folder as a one-page PDF, converted, and deleted. This happens even when the file itself is not on
Drive. It costs one conversion per page, so a long scan without tesseract can take several runs to
get through a quota. A blank page that Drive finds no text on waits for `vision`.

The first time you use the rung, and after an upgrade that changes it, try it on a **copy** of the
index: run `filingcabinet --db <copy> ocr run --limit <n>`, with `<n>` large enough to reach a
scanned document with several pages, and check its text with `find`. "No text" is a final answer
for a page.

`filingcabinet status` reports `drive_mixed_documents`: documents where an older version stored the
whole document's Drive text on one page beside other pages' text (`ocr submit --source drive` still
does). Search finds them, but their text holds some pages twice. It is a count only, and no run
fetches those documents again by itself.

A one-page file Drive does not have yet (`drive_not_found`) is looked up again by later runs, at
most six times in all over at least four days. If it arrives after that, fetch its text yourself
and commit it with `filingcabinet ocr submit --source drive`. That works only on a page waiting
for `vision`: if `vision` is not in `[ocr].ladder` after `drive`, add it as the last rung and run
`filingcabinet ocr run` first.

## Privacy rules

- Never grant an agent, script, or third-party app broad Drive or account access; scope every
  credential to the single indexed document folder. The one exception is the opt-in `drive` OCR
  rung's OAuth token (`drive.readonly` plus `drive.file`), which lives only in `data_dir`.
- Never commit Drive credentials, OAuth tokens, or service-account keys — the instance
  `.gitignore` blocks the common filenames, but that is a backstop, not permission.
- No document bytes in the framework repo or the instance directory. `npm run check:docs` fails CI here on any tracked offender.

See also [Development.md](Development.md) for local setup and test commands.
