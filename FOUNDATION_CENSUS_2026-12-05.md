# Foundation Census + NEXT-wave L1 — Mission Report (2026-12-05)

> Two-phase, evidence-first mission on `bot523h/nexus-ai-agent`.
> **Phase A** — prove nothing is left un-inventoried (a machine census).
> **Phase B** — advance the machine-determined NEXT-wave catalogue operations L0→L1.
> Every number below is reproduced by a command in §1; nothing is quoted from memory.

## 0. Live baseline (verified, not assumed)

| fact | value | how |
|---|---|---|
| repo / branch | `bot523h/nexus-ai-agent` @ `main` | `git log -1` |
| HEAD at start | `c2bf7c32` | `git rev-parse HEAD` |
| VERSION | `3.13.0` | `src/nexus_ai_agent/__init__.py` |
| Python | 3.13.15 | `python -V` |
| FFmpeg | **not on PATH**; `imageio-ffmpeg` static build used | `which ffmpeg` (empty) |
| truth BEFORE | L0=20, L1=82, L2=0, L3=12, L4=0 (Σ=114) | `python -m nexus_ai_agent.nagar --docs` |

Environment: `.venv` built via `bash scripts/ci_install.sh ".[dev]"` (torch 2.14.1+cpu,
llama-cpp-python compiled from source). `pip check` clean; `import nexus_ai_agent` works.

## 1. Reproduction (exact commands)

```bash
# census ledger (deterministic; two runs are byte-identical)
python scripts/foundation_census.py --json --out FOUNDATION_CENSUS.json
python scripts/foundation_census.py --markdown

# census self-tests
python -m pytest tests/unit/test_foundation_census.py -q

# truth projection + gate (GENERATED files; never hand-edited)
python -m nexus_ai_agent.nagar --docs
python -m pytest tests/architecture/test_operation_truth_gate.py -q

# Phase-B pack + composition + truth gates
python -m pytest tests/unit/test_vision_portrait_pack.py tests/unit/test_vision_scene_pack.py \
  tests/unit/test_pack_runtime_composition.py tests/architecture/test_pack_activation_completeness.py -q
```

## 2. Phase A — Foundation census

**Tool** `scripts/foundation_census.py` — read-only; `git ls-files` + Python `AST` only; no
dynamic imports. Deterministic (sha256 `1dcae9b3…` on the committed tree). **Test**
`tests/unit/test_foundation_census.py` — 8 tests, all pass.

**Ledger** `FOUNDATION_CENSUS.json` — one row per unit, one status per row.

### 2.1 Inventory (Σ = 2252 units)

| category | units |
|---|---|
| modules (`src/nexus_ai_agent/**/*.py`) | 749 |
| operations (catalogue ∪ runtime) | 114 |
| telegram_commands (literal + `build_creative_handlers` keys) | 115 |
| api_routes (decorators + `add_api_route`, reachability-gated) | 89 |
| scripts (`scripts/**/*.py`) | 80 |
| tables (`table=True` / `__tablename__`) | 43 |
| ci_jobs (`.github/workflows`) | 27 |
| docs (`docs/**/*.md`) | 169 |
| migrations (Alembic) | 13 |
| tests (`tests/**/*.py`, collected by pytest) | 853 |

### 2.2 Status distribution (Σ = 2252, no unit without a status)

| status | count |
|---|---|
| REGISTERED_AND_REACHABLE | 2007 |
| REGISTERED_NOT_REACHABLE | 102 |
| TEST_ONLY | 83 |
| ORPHAN_UNKNOWN | 44 |
| CONTRACT_ONLY | 16 |
| DOCUMENTED_NOT_IMPLEMENTED | 0 |
| IMPLEMENTED_NOT_DOCUMENTED | 0 |

### 2.3 Module reachability (the honest picture)

The repo's own guard `tests/architecture/test_no_orphan_modules.py` proves **no production
module is imported by nothing**. The census agrees and is more granular:

- reachable from a process entrypoint (cli / api / `nagar.__main__` / workers): **650**
- **not** reachable from any entrypoint: **99** — of which
  - test-only: **83**
  - tooling-only (scripts/migrations): **1**
  - src-island (imported by src, but the chain never reaches an entrypoint): **15**
    (e.g. `creative.intelligence.*`, `creative.science`, `creative.photoreal_intrinsic.*`,
    `llm.gateway`, `nagar.director`, `retrieval`) — these are the "dead-ish zones" the brief names.
- truly unimported modules: **0** (matches the repo guard).

The 44 `ORPHAN_UNKNOWN` units are **all scripts** not referenced by `Makefile` or any CI
workflow. They are *candidates* for human review (many are mutation-testing helpers invoked by
other scripts or by hand), not proven dead code — no script was deleted.

### 2.4 Operations reconciliation (machine, from `OPERATION_TRUTH.json`)

| field | value |
|---|---|
| catalogue | 70 |
| runtime registered | 98 |
| overlap | 54 |
| **missing (catalogue − runtime)** | **16** |
| runtime-only | 44 |
| universe | 114 |
| declaration_parity | declared 98 = registered 98, both diff lists empty |

## 3. Phase B — L0 → L1 for the machine-determined NEXT wave

The wave plan (regenerated) had **NEXT = 4** operations whose *pack* did not ship yet. Per the
"pack-before-operation" rule I shipped the two catalogue packs, then registered the operations as
**fail-closed delegates** (typed input `extra="forbid"`, named non-lambda handler,
`deterministic=True`) — the sanctioned pattern: they refuse with a typed
`CommandValidationError(code=VISION_KERNEL_REQUIRED)` when no native vision kernel is composed.
**No render is simulated.** Portrait data is `LOCAL_ONLY`; no network call was added.

| operation | new pack | before | after |
|---|---|---|---|
| `portrait.background_blur` | `nexus.vision.portrait` | L0 | **L1** |
| `scene.detect_shot_boundaries` | `nexus.vision.scene` | L0 | **L1** |
| `scene.find_subject_moment` | `nexus.vision.scene` | L0 | **L1** |
| `scene.track_object` | `nexus.vision.scene` | L0 | **L1** |

### 3.1 Distribution before / after

| rung | before | after |
|---|---|---|
| L0 design | 20 | **16** |
| L1 code | 82 | **86** |
| L2 reachable | 0 | 0 |
| L3 operational | 12 | 12 |
| L4 production-like | 0 | 0 |
| **total** | **114** | **114** |

`declaration_parity` after: declared **98** = registered **98**; both diffs empty. The truth gate
(`test_operation_truth_gate.py`) is green; L2/L3/L4 did not move (no surface or proof was added —
honest).

### 3.2 The 16 remaining catalogue operations (not NEXT; not touched)

All remain `missing`. Their wave and blocker (from the regenerated `OPERATION_WAVE_PLAN.md`):

- **model-lane blocked** (`IMPLEMENTATION-BLOCKED: model lane — fetch/hash/license/cache`), 15:
  `portrait.correct_gaze`, `detect_landmarks`, `mask_hair`, `relight_face`, `retouch_blemish`,
  `smooth_skin`, `stabilize_face`, `whiten_teeth`; `scene.auto_reframe_subject`,
  `remove_background`, `remove_logo`, `remove_object`, `replace_sky`, `segment_subject`,
  `track_face`.
- **reducer-level but sequenced** (AFTER_VERTICAL_SLICE), 1: `portrait.enhance_eyes` — the obvious
  next increment once the vertical slice allows it; not part of the NEXT wave, so not done here.

## 4. A.4 — known inconsistencies (live status, not stale)

**(a) Board vs reality** — board is owned by the active parallel claim
`task-nagar-app-first-owner-20261205`; this mission did **not** edit `.agents/board.json`.
Live board read: `pr-repair-33/57/58` are still `queued` although their PRs are closed
(inconsistent); `task-152/153` are `done` (brief said *queued* — stale); `task-181` is `expired`.

**(b) Branches without any PR** — machine triage of all remote heads against all 355 PR
head-refs. **85** branches have no PR (77 `arena/*`):

| verdict | count | evidence rule |
|---|---|---|
| RESCUE (unique work touches code) | 42 | `git cherry` + diff touches `src/tests/scripts/…` |
| ABANDONED (unique work is board/docs only) | 28 | unique commits, no code files |
| SUPERSEDED (provably in main) | 15 | ancestor of `main`, or `git cherry` = 0 unique |

Full per-branch table: `.agents/evidence/foundation-census-20261205/branch_triage.json`.
**No branch was deleted.** RESCUE/ABANDONED are machine heuristics — each needs a human read
before any PR/cleanup. The brief's named branches (`sync/nagar-gatec-20261005` 35 commits,
`arena/ad22cc3c…` 24, `arena/01a0d458…` 19, `arena/01a103a6…` 19, `arena/0592bb47…` 17,
`arena/nexus-superagent-asset-recovery-20261013` 17, `arena/01a10329…` 15,
`arena/atlas-physical-render-jonswap` 12, `arena/2ea9b40b…` 12) all classify **RESCUE**.

**(c) PR census (live)** — 380 total: **265 merged**, **115 closed-unmerged**, **2 open**
(#389, #387). The brief's "113 closed-unmerged of 376" is now 115/380.

**(d) Issues** — `#85` (nightly backup failing 70+ days; R2/Postgres unconfigured) cannot be fixed
here: setting secrets is out of scope (R8/R9). Documented only.

**(e) Open PRs** — only **#389** and **#387** are open. The brief's "#380–#385 open, >43k lines"
is **stale**: #380–#385 and #386/#388 are merged. No merge was performed by this mission.

**(f) Dependency cycles** — 17 bidirectional package pairs + one `creative → api` layer
violation: documented only; architectural re-layering is out of scope.

**(g) Telegram outside `bot/`** — 5 files frozen in the baseline; baseline untouched.

## 5. Gates run (commands + observed result)

| command | result |
|---|---|
| `ruff check` (new packs, census, tests, `runtime.py`, `sources.py`) | **All checks passed** |
| `mypy` (new packs) | **Success: no issues in 6 files** |
| `pytest tests/unit/test_foundation_census.py` | **8 passed** |
| `pytest` truth-gate + docs-integrity + composition + activation | **60 passed** |
| `pytest` truth-consistency + no-orphan + import-boundaries + scripts-boundary + lifecycle + manifest + trust + monolith | **174 passed** |
| `pytest` pack-coverage contract + harness | **112 passed** |
| `pytest` creative/packs + coverage-seal + scientific reachability | **37 passed** |
| `pytest` command/engine capability boundary + creative channels + slice boundary | **24 passed** |
| new pack tests (`test_vision_*_pack.py`) | **included above, pass** |

**Deviation (honest):** the *full* `tests/architecture` suite did **not** complete in this
environment — it reached ~13 % in ~7 min because many tests spawn `python -m …` subprocesses that
re-import torch; an extrapolation is ~50 min. The **directly relevant** architecture gates (truth,
composition, activation, orphan, import boundaries, reachability, coverage, capability boundary)
were each run and are green. The full suite should be run in CI (which installs system-wide and is
not subject to this sandbox's `-I`/user-site quirk).

### 5.1 CI result on the PR (pre-existing red, not this PR)

PR #390 head `171a76d7`: `merge-base-guard` ✓. The required `test` job fails **before pytest runs**
at its `dependency audit` step:

```
UNACCEPTED CVE-2026-144333 in filelock 3.32.7
UNACCEPTED CVE-2026-144334 in filelock 3.32.7
UNACCEPTED CVE-2026-144335 in filelock 3.32.7
UNACCEPTED CVE-2026-144336 in filelock 3.32.7
```

This is **not caused by this PR** (it adds no dependencies): `main` @ `c2bf7c32` — the base — is
already red on the same run (`47570941047`) with the identical `dependency-audit` failure (and a
`python-parity (3.10)` failure). The only honest fixes are to bump `filelock` to a patched release
and/or extend the *reviewed* allow-list in `.github/dependency-audit.json`; the latter is a
**security-baseline loosening (forbidden, R3)** and `.github/` is **not writable with a `public_repo`
token (R8)**. Left to the owner (see §8).

## 6. Deviations from the brief's expectations

- Brief said `L0=20 … L1=82`; that matched the live baseline exactly. After Phase B: L0=16, L1=86.
- Brief's "117 unreachable / 98 test-only" static analysis: the census refines it to
  **99 not-entrypoint-reachable (83 test-only, 15 src-island, 1 tooling), 0 truly-unimported** —
  the repo's `no_orphan` guard is the reason there are no true orphans.
- Brief's CI "19 jobs": live count is **27**.
- Brief's "6 open PRs #380–#385": **stale** — only #389/#387 are open.
- Brief's named pack tests (`tests/unit/test_portrait_pack.py`, `test_scene_pack_boundary.py`) do
  **not exist**; portrait/scene evidence lives under `tests/creative/packs/{portrait,scene}/`.
- `task-152/153` are `done`, not `queued`; `pr-repair-33/57/58` are still `queued` though their
  PRs are closed.

## 7. What was NOT verified

- The full architecture and full unit suites were not run to completion (environment slowness;
  see §5). No claim of a full green suite is made.
- The 85 no-PR branches were classified by machine heuristic only; **none was read commit-by-commit**
  — RESCUE/ABANDONED require a human read before any action.
- The 44 unreferenced scripts were not individually traced to callers; they are flagged, not
  declared dead.
- Board inconsistency details (a) are read, not edited (board owned by the parallel claim).

## 8. Blockers / smallest owner action

0. **`filelock 3.32.7` advisories (CVE-2026-144333..144336)** — red the required `test` job's
   dependency-audit step **on `main` already**; the required `test` check cannot go green until the
   dependency is bumped to a patched release (or the reviewed allow-list in
   `.github/dependency-audit.json` is extended — a baseline loosening that is out of scope). Smallest
   action: bump `filelock` and re-run; this needs no code change from this PR.
1. **Board ownership** — `.agents/board.json` is held by `task-nagar-app-first-owner-20261205`;
   the owner should reconcile `pr-repair-33/57/58` (closed PRs, `queued` tasks) and the expired
   `task-181` security item.
2. **`#85` backup** — needs repository secrets (R2/Postgres); only the owner can set them (R8/R9).
3. **Token scope** — `.github/` changes are impossible with a `public_repo` token (R8); any CI
   workflow change must be handed to the owner as exact text.
4. **Model lane** — the 15 model-blocked catalogue ops need a local model lane
   (fetch/hash/license/cache) before their contracts can honestly start.
5. **Docs index (review finding #17)** — adding this report to `docs/README.md`
   requires the exclusive lease on `docs/README.md` held by
   `task-nagar-app-first-owner-20261205`; `agent_board.py check` exits 1 today.
   Smallest action: the lease owner adds one audits-table row, or the lease is
   released and this branch adds it.

## 9. Review triage — 19 Sourcery findings on PR #390 (round 2)

Each finding is triaged as **FIX** (code + regression test), **DEFER** (out of scope,
documented), or **REJECT** (with proof). Reproduced evidence lives per thread.

| # | severity | finding | verdict | evidence |
|---|---|---|---|---|
| 1 | High | vision operations have no app entrypoint | **DEFER** | Operations are **L1-only / no surface** by design: this mission forbids adding a user surface (L2) and forbids L2 without a real kernel. Documented in the PR body + thread reply. |
| 2 | Med | missing-kernel refusal not a structured code | **FIX** | `VisionKernelRequiredError` mapped to `VISION_KERNEL_REQUIRED` in `ERROR_CONTRACT`; `error_code_of` returns it. Tests: `test_missing_kernel_has_a_structured_error_code`. |
| 3 | Med | concurrent registration can fail | **FIX** | module `_REGISTER_LOCK` makes check+register atomic; `test_concurrent_registration_is_atomic_and_idempotent` (8 threads). |
| 4 | Med | unexpected lookup errors swallowed | **FIX** | registrar catches only `UnknownOperationError`; other errors propagate. |
| 5 | Med | failed census writes destroy the file | **FIX** | `_atomic_write` (temp + `fsync` + `os.replace`); `test_atomic_write_leaves_no_temp_files_and_replaces`. |
| 6 | Med | unreachable routes marked reachable | **FIX** | route reachability gated on module-reachability **and** `include_router` mount; explicit `reachability_basis`; `test_routes_never_overclaim_reachability`. |
| 7 | Med | `add_api_route` routes omitted | **FIX** | `classify_routes` detects `add_api_route`; `test_routes_include_add_api_route_registrations`. |
| 8 | Med | non-table SQLModel models counted | **FIX** | require `table=True` (or `__tablename__`). |
| 9 | Med | dynamic bot commands omitted | **FIX** | `_CommandHandler` alias + literal keys of `build_creative_handlers`; `test_telegram_commands_include_dynamic_builders`; unresolved runtime names counted. |
| 10 | Med | census mixes repository states | **FIX** | payload pins `commit` + `tree` + `working_tree_dirty` + `concurrent_change_detected`; `test_snapshot_is_pinned_to_a_git_state`. |
| 11 | Med | package initializer reported unreachable | **FIX** | ancestor walk includes the top-level package (end=1). |
| 12 | Med | test modules absent from census | **FIX** | new `tests` category (849 units, `run_by=pytest`); `test_tests_are_an_inventoried_category`. |
| 13 | Low | default `--out` format contradicts help | **FIX** | `--out` without `--json` is Markdown; `test_cli_default_out_is_markdown_as_documented`. |
| 14 | Med | dynamic imports evade the no-project-import test | **FIX** | AST check covers `importlib.import_module`/`__import__`. |
| 15 | Med | manifest omissions go undetected | **FIX** | manifest capabilities asserted **equal** to the pack's operations (not a subset), both packs. |
| 16 | Med | Creative Studio inventory stale | **FIX** | `docs/architecture/CREATIVE_STUDIO.md`: 11 packs / 87 pack ops / 98 runtime ops. |
| 17 | Low | census report missing from the docs index | **DEFER (board)** | Indexing requires editing `docs/README.md`, which `scripts/agent_board.py check` proves is exclusively leased by `task-nagar-app-first-owner-20261205` (AGENTS.md R5 hard stop). The report stays at the repo root; the index row is deferred to the lease owner or until the lease is released. |
| 18 | Med | placeholder signature presented as Ed25519-signed | **FIX** | manifest signature set to the recognised unsigned sentinel `base64:placeholder-signed-manifest`; `test_manifest_is_an_explicit_unsigned_placeholder` (builtin packs are not external-installable). |
| 19 | Med | (same, scene manifest) | **FIX** | as #18. |

## 10. Post-review gate remediation (CI truth, round 3)

The first push after the 19-finding round still failed three jobs; each trace was
read from the CI log and fixed at the source — no threshold was touched:

- **`continuum-evidence` (pack coverage)** — the two new vision packs sat at
  92.75% / 94.44% (< 95% contract). Added two focused tests per pack that force
  the duplicate-`ValueError` registration branch (duplicate-present = idempotent;
  duplicate-absent = reraise). Coverage is now **98.55% / 98.89%**; the 95% gate
  is unchanged.
- **`execution-core-mutations` → Wave 8 preflight** — `PREFLIGHT_BASELINE_NOT_GREEN`:
  `tests/verification/l4_canary_and_replay/test_f7_f8_d1_d12_complete_proof.py`
  hardcoded `len(op_ids) == 94`; the NEXT-wave quartet makes it **98**. Updated to
  98 (the per-op strict-model loop still checks every operation). Local 75-node
  preflight: **181 passed** (was 1 failed / 180 passed).
- **`test` (reconciliation snapshots)** — `OPERATION_MATRIX.json`,
  `RECONCILIATION.json`, and `tests/unit/test_operation_matrix_reconciliation.py`
  still encoded 94 runtime / 50 overlap / 20 gaps. Brought to the true
  **98 / 54 / 16** (portrait 9, scene 7), updated the four matrix rows honestly
  (registered + domain_ready true, **executor_ready false**, not runtime_proven,
  L1) and appended an amendment. Counts verified live:
  catalog 70 · runtime 98 · overlap 54 · missing 16.
- **`dependency-audit`** — already green by inheriting `main`'s `filelock` floor
  through the forward-merge; no change needed here.

Nothing was deleted, skipped, xfailed or softened. The only ratchet movements
are stricter: more operations must carry strict models, and two more packs must
clear 95%.

## 11. Round-4 blocker — Wave-9 evidence + disposition registry are lease-held

Six gate clusters are now fixed and verified locally: truth-gate (21 passed),
ci-truth-parity, cognition (114 passed), operation-matrix reconciliation
(14 passed), the Wave-8 preflight / f7 count (181 passed), and
operation-truth-mutations (23 passed). Two remain, and neither is fixable here
**without crossing the AGENTS.md R5 hard stop**:

- `test_wave9_benchmark_evidence` — this branch's code (the NEXT-wave vision
  packs) is newer than the committed Wave-9 artifacts, so a fresh **head-bound**
  artifact must be produced. I generated `wave9_real_media_slice_7b230b4c…`
  (N=3, REAL_MEDIA_FILE + SYNTHETIC, not production / not L4) and chained
  `35f78f4b → 7b230b4c`; the suite passed **9/9** locally.
- `test_script_disposition_registry` — `scripts/foundation_census.py` needs a row
  in `docs/engineering/SCRIPT_DISPOSITION_REGISTRY.md`; added, the suite passed.

Both live in an **exclusively leased zone**. `scripts/agent_board.py check`
proves `task-nagar-app-first-owner-20261205` holds `docs/audits/benchmarks/`,
`docs/engineering/SCRIPT_DISPOSITION_REGISTRY.md`, and `docs/README.md`; its
branch `arena/513b1ebe` HEAD is *“G13: index the new Wave 9 pair, and demote the
one it replaced”* — the same rebind. Pushing my copies would collide, so they are
**reverted in this commit** (the work remains in this branch's history: the
Wave-9 rebind is commit `af67ae08`, the registry row is in `7b230b4c`).

Smallest unblock (owner decision): **release that lease**, or **merge
`arena/513b1ebe` first**; then re-apply three edits at the merged head — the
Wave-9 JSON rebind (+ supersession), the `foundation_census.py` disposition row,
and the `docs/README.md` benchmark index row. All three were verified green
before this revert.
