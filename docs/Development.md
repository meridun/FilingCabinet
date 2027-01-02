# Development

## Setup

```bash
python -m venv .venv
.venv/Scripts/activate        # PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[ocr,dedup]" pytest
npm install                   # SDLC and config-sync tooling only
cp config.example.toml config.toml   # then edit paths for this machine
filingcabinet migrate --create
filingcabinet status
```

`fc` is an alias for `filingcabinet`. Every verb accepts `--json`, `--db`, and `--config`;
`FC_DB` and `FC_CONFIG` environment variables override `config.toml`. Verbs: `migrate`,
`status`, `ingest`, `dupes`, `ocr run`, `ocr submit`, `find`, `doctor`, `propose`, `propose-merge`,
`classify`,
`apply`, `undo`, `snapshot`, `restore` (`docs/Architecture.md` §5-6, §8), `locate`
and `export` (`docs/Architecture_Interop.md` §8-9).

Text output shows a character the output encoding cannot represent as a backslash escape
(`\u65e5`); use `--json` for exact values.

`apply <plan>` and `undo <plan_id>` are the only verbs that write to the document tree; both take
`--root` (overrides `FC_ROOT` / config) and `--dry-run` (report, write nothing). `apply` refuses a
plan built for a different root or an out-of-date `plan_version` (now 3) rather than guess —
re-run `propose` or `propose-merge` in either case.

A relative `[paths]` value in `config.toml` (`root`, `data_dir`, `snapshot_dir`, `taxonomy`,
`plan_dir`) resolves against **the config file's directory**, not the shell's working directory;
`--flags` and `FC_*` environment variables stay working-directory-relative
(`docs/Architecture.md` §6).

## System dependencies (phase 4 onward)

Local OCR needs `tesseract` on `PATH`; PDF rasterization goes through PyMuPDF (no Ghostscript
needed unless ocrmypdf is adopted). On Windows:

```bash
winget install UB-Mannheim.TesseractOCR
```

Without it, OCR degrades to embedded text layers only: a rasterized page is left `pending_vision`
with `note='tesseract_missing'` and counted in `ocr run --json`'s `degraded` total, never an
error. With the `drive` rung in use the note may also carry Drive's answer, as in
`tesseract_missing;drive_empty`. `filingcabinet doctor` reports whether tesseract is on `PATH`.
Installing tesseract and re-running `ocr run` picks those pages back up automatically.

## Tests

```bash
pytest                        # full Python suite
pytest tests/test_cli.py      # targeted
npm test                      # SDLC / meta tooling (node --test)
npm run check:docs            # no user documents tracked
npm run check:meta-drift      # L1/L2 drift guard
npm run sync:claude-config:check
```

## Branch model

`{feature} → dev → master`. `dev` is the default and integration branch; `master` is prod and
never receives direct pushes. The SDLC pipeline (`docs/Development_AgenticSDLC.md`,
`.sdlc/PROFILE.md`) runs on GitHub issues with the `stage:*` label taxonomy in
`sdlc/bindings/gh-issue/labels.md`.

## Data locations

Never put the live index inside a cloud-synced folder. `config.example.toml` explains each
path. Nothing under `data/`, `inbox/`, `snapshots/`, `plans/`, or any `*.pdf`/`*.db` is
committable; `.gitignore` and `check:docs` both enforce it.
