# FilingCabinet

Local-first tools an AI assistant uses to **OCR, deduplicate, and organize scanned documents**.
The documents stay in a Google Drive-synced folder on your machine; a **SQLite index is the
source of truth for identity and metadata** (sha256 document IDs, OCR text, classification,
proposed names, applied moves), never for the bytes. Deterministic work lives in a **Python CLI
engine** wrapped by a **thin MCP server**, so agents call typed tools instead of re-inventing
the logic every request.

> ⚠️ **This repository is framework + documentation only. No user documents live here.** The
> index, document root, inbox, snapshots, and plans all reside outside the repo. `.gitignore`
> blocks document formats and databases; `npm run check:docs` fails CI on any tracked offender.
> A user's own collection is a separate private *instance* repo (config, taxonomy, snapshots,
> move-log) and the documents themselves stay in Drive.

## What it does

- **Index without moving anything** — walk the folder, hash every file, track where each
  document lives. Tools never rename or move a file unasked.
- **Dedup in three tiers** — exact hash, near-duplicate rescans (perceptual page hashes + OCR
  similarity), and subset detection (pages of one scan inside another). Uncertain matches go
  to a review queue.
- **OCR ladder** — local tesseract first, then Drive's text layer (opt-in: fetched unattended
  through the Drive API once `ocr auth` has stored a token in `data_dir`, or submitted by an
  agent with `ocr submit --source drive`), agent vision as a last resort. `ocr run` stores Drive's
  text page by page; a submit is one text for the whole document.
  Full-text search over the result.
- **Propose, then apply** — rules classify known vendors, the agent handles the rest, and
  `propose` writes a plan a human reviews. `apply` executes it with a move-log and `undo`.

Full design in [docs/Architecture.md](docs/Architecture.md); setup in
[docs/Development.md](docs/Development.md).

## Design decisions

| Area | Choice |
|---|---|
| Bytes | Drive-synced local folder; Drive client replicates. Drive API only for the opt-in OCR rung. |
| Identity / metadata | SQLite on a non-synced local path; `VACUUM INTO` snapshots sync. |
| Document ID | sha256 of file bytes; filenames are derived labels. |
| Organize | Index + propose; human confirms; `apply` explicit, logged, reversible. |
| Dedup | Exact + near-duplicate + subset, review queue for the uncertain. |
| OCR | local → drive → vision, per-page confidence gate. |
| Classification | Rules first, agent for the remainder; agent verdicts promotable to rules. |
| Interface | Python CLI (`filingcabinet` / `fc`, every verb `--json`) + thin MCP wrapper. |
| pemr | Independent. Shared sha256 IDs make a later bridge a lookup, not a dependency. |

## Status

Design locked 2026-09-07. Phases: **1 skeleton** (this) → 2 scan + hash index → 3 dedup →
4 OCR + FTS → 5 rules + propose → 6 apply + undo → 7 MCP → 8 graphify experiment. Each phase
is a GitHub issue.

## Shared config

Adoption record for [meridun/model-repo](https://github.com/meridun/model-repo) components (see
`.github/skills/fc-upstream-sync/SKILL.md`). Created from the template at model-repo **72ceda9**
(2026-09-07); last synced against **ff7200f** (unreleased `dev`, 2026-12-08; no release tag
exists yet) on 2026-12-08. Declined rows are deliberate and revisitable.

| Component | Status | Pin | Notes |
|---|---|---|---|
| Doc-tier system (L1/L2/L3) | adopted | ff7200f | prefix `fc-`; L1 trimmed per pemr: no `## Tone`, graphify and Token wrappers are pointers (upstream's longer wording declined 2026-12-08); `## Memory vs Documentation` folded into the tiers list 2026-12-08; doc-issue-refs guard adopted 2026-10-12 (`superseded` label created) |
| Config sync + meta-drift guard | adopted | ff7200f | `fc-wt` worktree prefix allowlisted in `check-meta-drift.mjs`; rules 8-10 adopted 2026-12-08, with `PROFILE_EXAMPLE_DOCS` trimmed to the one example profile carried here; `.gitattributes` (`eol=lf`), the `windows-latest` CI leg and `engines.node >=22` adopted 2026-12-08 (CI keeps the `pytest` job; `checks` needs both) |
| Caveman mode hook | adopted | ff7200f | L1 canonical; hook drift-checked |
| graphify nudge hook + vtk notes | adopted | ff7200f | vtk in transparent-wrapper mode |
| Role-based model routing | adopted | ff7200f | pilotfish v1.7.1 selectively (INCONCLUSIVE verdict and P0-P4 priorities, no-detach rule, per-delegation `effort`); pin in `docs/Development_ModelRouting.md` |
| Agentic SDLC pipeline | partial | ff7200f | core + `gh-issue` binding + CLI adopted through the `## Unreleased` changelog at ff7200f: author-trust gate, `sdlc:shipped` / `sdlc:vouched` labels (created 2026-12-08), `release` / `retry` / `trust-park` / `vouch`, held discoveries, `attended.md`, dry-run `git-maint`, worktrees at `../FilingCabinet-wt/<N>`; filled profile moved to `.sdlc/PROFILE.md` with `VERIFY_STANCE` / `AUDIT_STANCE`, the lessons loop (`LESSONS_DIR = docs/lessons`) and budget caps (250000 / 45 min / 750000) bound; `sdlc/tools/` lint ratchet **declined** 2026-12-08 again (no Python lint backlog tracked; `LINT_CMD` unbound); ADO bindings **declined** 2026-12-08 again (no Azure DevOps downstream); `PROD_BRANCH = master` |
| Upstream sync procedure | adopted | ff7200f | `fc-upstream-sync` |
| pemr `check:pii` roster guard | declined | — | replaced by `check:docs` (document/database file guard); no synthetic-identity roster needed here |
