# SDLC profile: FilingCabinet

**This repository's filled profile** — its instance layer, kept outside the copied `sdlc/` tree.
Per the resolution rule in `sdlc/README.md`, the profile is `.sdlc/PROFILE.md` when that file
exists, otherwise `sdlc/PROFILE.md`; here it exists, so `sdlc/PROFILE.md` is only the blank
template. Every `<KEY>` a prompt in `sdlc/` names resolves to a row of § Keys; the binding
chosen here says how every abstract operation is performed; the variation points and deviations
make drift audits against `docs/Development_SdlcComposability.md` mechanical.
Worked examples: `docs/Development_SdlcProfileExample.md`.

Spec version: `<SPEC_VERSION>` — the framework pin this profile was written against.

## Keys

Required:

| Key | Value | Meaning |
|---|---|---|
| `BINDING` | `gh-issue` | which `bindings/<name>/BINDING.md` is bound (`gh-issue` here; `ado-feature` · `ado-pbi` live upstream in model-repo and are not carried in this repo) |
| `SDLC_CLI` | `node <REPO_PATH>/sdlc/bindings/gh-issue/sdlc.mjs` | the binding's deterministic core invocation, or `none` (`sdlc …` in any prompt means this). Pinned to the main checkout (`<REPO_PATH>`) so a worker inside an issue worktree never runs its branch's unmerged copy of the CLI. `<REPO_PATH>` is derived, so the dispatcher resolves it to an absolute path once and inlines it in each worker prompt; no tracked file holds a machine-specific path |
| `SPEC_VERSION` | `model-repo ff7200f (unreleased, 2026-12-08)` | the upstream framework pin this profile tracks (no release tag exists yet, so the bare-sha form applies) — see the pin in `docs/Development_AgenticSDLC.md` and `docs/Development_SdlcAdoption.md` §10 |
| `PROJECT` | FilingCabinet | project name (every worker's opening line) |
| `REPO_PATH` | the main checkout: the first entry of `git worktree list` (derived, never a literal path) | local working directory the scheduled agent runs in |
| `WORKER_AGENT` | `sdlc-worker` | the isolated worker agent's `subagent_type` name — `.github/agents/sdlc-worker.agent.md` here |
| `DEFAULT_BRANCH` | `dev` | integration branch — PRs target it, branches cut from it |
| `PROD_BRANCH` | `master` | release branch — **off-limits** to all workers |
| `WORKTREE_ROOT` | `../FilingCabinet-wt` | where issue-scoped worktrees live: issue N's worktree is `<WORKTREE_ROOT>/<N>`. With `gh-issue` it must equal `../<repo>-wt`, `<repo>` being the main checkout's directory name: `sdlc.mjs` derives the root that way and takes no override |
| `BUILD_CMD` | n/a (interpreted Python; `pip install -e .` is the only setup) | build/compile/launch the software for a real run |
| `TEST_CMD` | `pytest <targeted paths>` | targeted test run (build stage) |
| `FULL_SUITE_CMD` | `pytest` and `npm test` | full test suite (verify stage) |
| `LINT_CMD` | **unbound** | lint/format/type gate; on a repo with a lint backlog bind the ratchet (`<LINT_RATCHET_CMD>`) |
| `SMOKE_CMD` | `python -m filingcabinet --db <tmp> migrate --create` then `python -m filingcabinet --db <tmp> status` | repeatable real-run / e2e / smoke spec (verify stage) |
| `LANG_CONVENTIONS` | follow existing patterns; `.github/copilot-instructions.md` | the lint/format/test bar in one line |
| `INVARIANTS` | `docs/Architecture.md` §6 (tools never move files unasked) and §9 (no user documents in repo; `npm run check:docs`) | project rules that are ACs on **every** change — list them; the key that most repays effort |
| `DECISION_RECORD` | in-issue `decision:` one-liner comment | where decisions are logged (a doc section, a registry file) |
| `DOCS_SINKS` | `docs/` (L3), `.github/skills/` (L2), `.github/copilot-instructions.md` (L1) | documentation targets ship fans out to |

Optional — an unbound key means the lane step it gates is **skipped, not improvised** (for the
three cap keys, that cap is not applied; `dispatch.md` per-lane step 5 holds what each does):

| Key | Value | Meaning |
|---|---|---|
| `DESIGN_ARTIFACTS` | | design UX track: the project's conventions for storyboards/mockups — what they are, where they live, how they're authored; unbound → spec track only (the engine is CLI/SQLite) |
| `KNOWN_ENV_LIMITS` | Windows 11 / PowerShell host; tesseract may be absent (OCR degrades, reports skipped pages) | verify: a gate that can't run here, its accepted substitute, and the report wording |
| `LINT_RATCHET_CMD` | | build, verify: the lint ratchet's invocation, read only where `LINT_CMD` is bound to the ratchet; leave unbound otherwise |
| `DEP_AUDIT_CMD` | | dependency-vulnerability scanner (intake's per-pass sweep; audit's lockfile-diff check); unbound here (`pip-audit` not installed) |
| `MIGRATIONS_DIR` | `migrations/` (numbered forward-only `.sql`, tracked in `schema_migrations`) | schema-migrations directory (verify migration checks; audit diff-shape check) |
| `MIGRATE_DOWN_CMD` / `MIGRATE_UP_CMD` | down unbound (forward-only); up `python -m filingcabinet --db <tmp> migrate` (the database must already exist; `SMOKE_CMD`'s first command creates it) | with `MIGRATIONS_DIR`: roll the newest migration back / forward on a disposable DB |
| `SCHEMA_DUMP` | | with `MIGRATIONS_DIR`: the committed schema dump the migration tool regenerates |
| `DOCS_ROOT` | `docs/` | docs-tiers skill: root of the L3 documentation tree |
| `DOC_DOMAINS` | `Architecture`, `Development` | docs-tiers skill: thematic domain prefixes |
| `SDLC_DOCS` | `docs` | directory or URL prefix holding the framework's reference docs (`Development_Sdlc*.md`, `Development_AgenticSDLC.md`), joined as `<SDLC_DOCS>/<file>`. Unbound → the doc pointers in the core and bindings are skipped |
| `DOCS_SKILL` | `fc-doc-tiers` | name of the installed docs-tiers skill whose naming/sizing/placement rules ship applies inline in its docs fan-out. Unbound → that clause is skipped |
| `LESSONS_DIR` | `docs/lessons` | the lessons store: one file per issue, `<LESSONS_DIR>/<issue#>.md`, with the fields **Issue, Paths, Failure class, Lesson** (full format in `lanes/ship.md`). Ship writes an entry when the item bounced or parked on its way through; design reads the entries whose Paths overlap its touched paths. Unbound → both steps are skipped |
| `PASS_TOKEN_CAP` | `250000` | dispatch: one worker pass's token ceiling, judged as it ends |
| `PASS_DURATION_CAP_MIN` | `45` | dispatch: minutes one worker pass may run before it is stopped |
| `CYCLE_TOKEN_CAP` | `750000` | dispatch: token total after which a cycle spawns no worker |
| `TOKEN_TOOL` | `vtk`, transparent-wrapper mode — never prefix it (see `docs/Development_TokenTools.md`); commands run unwrapped where it is absent | shell-output compactor and its mode (explicit-prefix / transparent-wrapper — see `.github/agents/sdlc-worker.agent.md`) |
| `VERIFY_STANCE` | the `verifier` role's adversarial stance, checklist in `.github/agents/verifier.agent.md` (this repo ships the role agents, `docs/Development_ModelRouting.md`) | verify: an extra review stance or checklist the lane applies **inline** — never spawned, never delegated. Unbound → that clause is skipped |
| `AUDIT_STANCE` | the `security-executor` role's checklist in `.github/agents/security-executor.agent.md` | audit: an extra review stance or checklist the lane applies **inline**, adversarially — never spawned, never delegated. Unbound → that clause is skipped |
| `TELEMETRY_ENV` | | dispatch: where the dispatcher's launch environment enables Claude Code telemetry. Unbound → no telemetry, and the digest says `telemetry: off` |
| `GARDEN_FINDINGS` | | dispatch Step 0c: path of a drift detector's findings file. Unbound → Step 0c is skipped and the digest says `garden: off` |

## Variation points (`docs/Development_SdlcComposability.md`)

- **Spine:** `intake → design → queued → build → verify → audit → ship` with the collapsed tail.
- **VP1 tracker:** exactly as `bindings/gh-issue/BINDING.md`; labels per its `labels.md`.
- **VP2 topology:** single repo.
- **VP3 modules:** design UX track **off** (`DESIGN_ARTIFACTS` unbound — spec track only); PSI
  lane **off**; lessons loop **on** (`LESSONS_DIR` bound); gardening generator **off**
  (`GARDEN_FINDINGS` unbound — dispatch Step 0c skipped).
- **VP4 dispatcher:** no scheduled task is registered; runs are interactive (`dispatch.md` on
  request, focused runs with `focus.md`, attended sessions per `attended.md`). Machine lock
  `.git/sdlc-maint.lock` (mkdir + 30-min rename reap); issue-scoped worktrees at
  `<WORKTREE_ROOT>/<issue#>`; lane tiers per `dispatch.md`'s table; shared dependency install
  per-worktree (the Node side is zero-dependency, so Step 0a's `node-modules` refresh is a no-op
  here). Expected main-checkout state: clean.
- **VP5 quality bars:** the commands above; no lint gate (`LINT_CMD` unbound); `KNOWN_ENV_LIMITS`
  declares the OCR substitute.
- **Deterministic core:** `<SDLC_CLI>` owns every operation `BINDING.md` marks **CLI**.

## Known deviations from spec

List each with why. Undeclared divergence is drift; declared divergence is legitimate.

- **Adapted CLI constants.** At the top of `sdlc/bindings/gh-issue/sdlc.mjs`: `PROD_BRANCH` is
  `'master'` (upstream `'main'`); `DEFAULT_BRANCH` (`'dev'`) and `worktreeRootFor` are unchanged.
  Why: house convention (matches IsekaiOnline), and the CLI reads no profile, so the constant is
  edited in the copied tree. A re-sync of `sdlc/bindings/` reverts it: after every re-sync,
  re-apply it and re-check it against this profile's `PROD_BRANCH`.
- `bindings/ado-feature` and `bindings/ado-pbi` are not carried. Why: no Azure DevOps downstream
  yet; copy them from model-repo when one appears.
- `sdlc/tools/` lint ratchet is not bound (`LINT_CMD` unbound). Why: ESLint-only tooling on a
  Python repo.
