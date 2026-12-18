# PR #31 federation repair — audit, review and merge resolution (2026-12-17)

**Branch:** `arena/16dd1a86-nexus-ai-agent` (base `62da44f0601cabb530041fc66724545f37e15cd1`, the
exact head of PR #31 `arena/c361e00c-nexus-ai-agent`).
**Board task:** `pr31-federation-repair-20261217` (zone `pr-repair-campaign`, claimed
`21fba155`, generation 1, TTL 24 h).
**Scope:** independent audit and review of PR #31, root-cause of its red CI, a deliberate
forward-merge of current `main` (which already carries PR #34's isolated repair), and the
merge vehicle — because the PR head branch is another session's lease and is never pushed to
from this session.

Read order: this file states decisions and evidence; PR #34's body states the defects this
merge inherits; the diff of this branch against `origin/main` is the reviewable artifact.

---

## 1. What PR #31 is, and what the tree looks like after this merge

PR #31 gave the Studio federation diagnostics a bounded, lifespan-owned thread-pool executor
(`FederationDiagnosticExecutor`), settings bounds (`federation_diagnostic_workers`,
`federation_diagnostic_shutdown_grace_seconds`), an event-loop-free status path, error bodies
with fixed machine codes, and the tests that hold that contract (law **R34** in
`docs/architecture/MODULE_MAP.md`).

It went red and `CONFLICTING` because `main` moved twice underneath it:

| event | effect |
|---|---|
| PR #30 merged (`54786348`) | the canonical **queue lane** (`studio_federation_queue.py`, job type `creative.federation.golden_pipeline`) became the durable execution authority for the same command |
| PR #33 merged (`066ca599`) | base of this branch's last forward-merge (`13feb6ce`) |
| PR #34 merged (`01c57b9`) | an *isolated repair* of PR #31's five red jobs: executor-installing test fixture, repeat-shutdown flock release, fresh queue graph per lifespan (`shutdown_complete`), `from_settings` bounds re-check, R34 truth numbering, race-safe lifecycle assertions — carried onto `main` **without touching PR #31's branch** |

**After this merge, this branch's `src/` and `tests/` are byte-identical to `origin/main`**
(`git diff origin/main..HEAD -- src/ tests/` is empty). Everything PR #31 contributed in code
is already on `main` via PR #34; what this branch adds on top of `main` is exactly:

```text
.agents/board.json                                 |  52 +  (the live repair claim)
docs/README.md                                     |   2 +  (index rows for the 83d95dd2 pair)
docs/audits/benchmarks/wave9_..._6de866616d1a.json |   3 +- (supersession)
docs/audits/benchmarks/wave9_..._83d95dd2efd7.*    | 102 +  (this branch's artifact pair)
docs/audits/benchmarks/wave9_..._af767ce772d2.json |   3 +- (supersession)
docs/audits/forensic/2026-12-17-pr31-...md         | this file
docs/audits/benchmarks/wave9_..._c5b51351feb7.*    | the re-measured slice at the merge head
```

The two execution authorities called out by the PR #30/#31 coordination review (in-process
diagnostic executor vs canonical queue lane) are therefore **not** re-introduced by this
merge: the inline `/execute-golden-pipeline` route and the queue lane stand on `main`
exactly as PR #34 left them — an owner design decision that predates this branch, recorded
here rather than re-litigated.

## 2. The three red tests of run `50109393335` — named and root-caused

CI logs live on a blob store unreachable from this sandbox, so the failing test ids were
recovered from the check run's **annotations** (the workflow publishes them by design):

```bash
gh api repos/loopyy1x-sudo/nexus-ai-agent/check-runs/154502362065/annotations
```

```text
7 failing test id(s) in total
FAILED tests/unit/api/test_studio_production_dr_api.py::test_routes_report_503_when_the_dashboard_token_is_unconfigured
       RuntimeError: queue ownership could not be acquired; refusing to start the API
FAILED tests/unit/api/test_studio_production_dr_api.py::test_every_route_requires_the_studio_gate
       RuntimeError: queue ownership could not be acquired; refusing to start the API
FAILED tests/architecture/test_wave9_benchmark_evidence.py::test_committed_artifacts_are_clean_tiered_and_head_bound
       AssertionError: wave9_real_media_slice_07254ab8e03a.json: the supersession chain
       from 07254ab8e03add8800baf7417d1a7baa6e2a1357 never reaches live evidence
```

(4 further `ERROR` lines in the annotation stream are the captured
`api_queue_ownership_acquisition_failed` tracebacks of the same defect, not additional tests.)

### Defect A — a leaked queue lock (tests 1 and 2)

Chain, as proven by PR #34's failing-before/passing-after controls and reproduced by the CI
traceback (`QueueOwnershipError: queue already owned by another live process (lock:
data/app.sqlite.jobs.sqlite3.lock, recorded pid hint: 4260)`):

1. `cc308c24` (on PR #31) changed the `client` fixture of
   `tests/integration/test_error_bodies_carry_no_exception_text.py` to a context manager, so
   every test **enters the ASGI lifespan** — which acquires the process-wide queue lock.
2. The composition root on this branch cached the queue by db path only and
   `InProcessJobQueue.shutdown()` returned early on a repeat call **without releasing the
   flock** (both fixed on `main` by PR #34: `shutdown_complete` fresh-graph rebuild and the
   repeat-shutdown release).
3. Every later lifespan in the same pytest process then failed closed —
   `test_studio_production_dr_api.py` enters the lifespan per test, and its later tests died
   exactly as the annotation shows.

The merge brings both `main` fixes; the file that caused the leak
(`test_error_bodies_carry_no_exception_text.py`) resolves to `main`'s fixture, which
installs the executor directly and never touches the process-wide queue — the pattern PR #34
validated with its controls.

### Defect B — a dead-end supersession chain (test 3)

PR #31's continuation re-measured Wave 9 artifacts on its own line (`4d3d7194 → af767ce7 →
83d95dd2`) while `main`'s repair line ran in parallel (`ac07033b → … → 965ebd03`). At
`62da44f` the chain from `07254ab8` ended at a terminal that CI's shallow checkout could not
prove head-bound, so the walk failed. Two notes, stated honestly:

* Locally (full history) the same test **passed** at the exact CI sha
  (`git worktree add --detach /tmp/at62da 62da44f` → `1 passed`), so the red is a
  shallow-checkout-context failure of the same broken/parallel chain, not a different defect.
* The repair is the one PR #34 proved green in CI: one coherent chain whose every hop is an
  ancestor and which terminates at a **live** (head-bound) artifact.

After the merge both chain terminals were dead (the merge itself is a code change), so the
slice was re-measured at the merge head with the repository's own script and both terminals
were rebound — see §4.

## 3. Merge conflict resolutions (6)

| file | resolution | why |
|---|---|---|
| `.agents/board.json` | this branch's board (base + live claim) | `origin/main`'s board is byte-identical to the merge base; this branch adds only the pushed `pr31-federation-repair-20261217` claim (`21fba155`). AGENTS.md §6 newest-state-wins — the newest state is the claim. |
| `docs/architecture/MODULE_MAP.md` | take `main` | this branch's copy inserted law R34 **between R31 and R32** and pointed the `creative/federation/` row at a non-existent `R36` range; `main`'s table is ordered and its `R32–R35` matches `ENGINE_FEDERATION.md`'s actual laws. |
| `tests/integration/test_error_bodies_carry_no_exception_text.py` | take `main` | `main`'s fixture installs the executor and documents why the lifespan must not be entered (Defect A). This branch's context-manager fixture *is* the leak. |
| `tests/unit/api/test_studio_federation_execution_lifecycle.py` | take `main` | `main`'s copy carries `from_settings` coverage, the `_wait_until` race fix and the `caplog` assertion; this branch's copy predates all three. |
| `docs/audits/benchmarks/wave9_real_media_slice_7671b9874171.json` | take `main` | `superseded_by 4d3d71944891` is PR #34's chain repair of exactly this hop. |
| `docs/README.md` | `main`'s index + this branch's unique `83d95dd2` pair | docs integrity indexes every document; `main` lacks only that pair. |

One auto-merged file needed semantic review anyway: `src/nexus_ai_agent/api/studio_federation.py`
would have logged the same self-check failure **twice** — `main`'s b4d0d53b logs the original
diagnostic through `_self_check_failure_text()` *before* sanitizing the response, and this
branch's `cc308c24` added an inline log that was written before that fix existed. The
duplicate is dropped; the surviving line is the one `test_status_sanitizes_internal_failure_details_without_changing_schema`
asserts.

Auto-merged and verified against both parents: `api/app.py` (keeps `main`'s
`from_settings` construction and the `shutdown_complete` fresh-graph condition),
`config/settings.py` (keeps `main`'s bounds constants), `creative/federation/self_check.py`,
`ENGINE_FEDERATION.md`, `DECISION_LOG.md`.

## 4. Wave 9 evidence rebind

```bash
.venv/bin/python scripts/benchmark_wave9_real_media_slice.py   # at c5b51351, clean tree
```

| benchmark | tier | median |
|---|---|---|
| `container_decode_trim_encode_verify` | REAL_MEDIA_FILE | 118.7 ms |
| `portrait_10_operations` | SYNTHETIC | 192.2 ms |
| `scene_10_operations` | SYNTHETIC | 245.4 ms |
| `full_vertical_slice` | REAL_MEDIA_FILE | 239.3 ms |

* `83d95dd2efd7` (this branch's chain terminal) and `965ebd0309e0` (`main`'s) both
  `superseded_by c5b51351feb7…`; every hop of both chains is an ancestor of the next.
* `docs/README.md`: the new pair is the **single** `**Current**` wave9 entry. Three stale
  `Current` labels were corrected on the way: `b48cf7f8c583` and `61227e2925a9` were marked
  Current while their own JSONs name `965ebd0309e0` as successor (the Greptile P2 finding on
  PR #34 — fixed here), and `965ebd0309e0`/`83d95dd2efd7` are now superseded by `c5b51351`.

## 5. Review findings consumed

* **Greptile security review of PR #31** (last reviewed at `6be07bc1`): safe to merge from a
  security standpoint — both federation routes still require `require_studio_caller`; the
  executor fails fast with 503 when missing/closing; cancellation does not free the worker
  permit early; error bodies carry fixed machine codes; zero open findings. This merge
  changes none of that (the src surface is identical to `main`).
* **Greptile P2 on PR #34** (stale `Current` benchmark index): fixed in §4.
* **CodeRabbit**: not configured for this repository (<10 stars); no automated review exists
  to consume.
* The PR #30/#31 coordination comment (two execution authorities): see §1 — no second
  authority is introduced here.

## 6. Evidence (exact commands, observed results, SHAs)

Run at the merge head `c5b51351` and the evidence head `0fd29428` (unless noted), venv from
`scripts/bootstrap_env.py` (Python 3.11.2, CPU torch constraint from
`constraints/ci-cpu-torch.txt` minus the `+cpu` pin — the PyTorch CPU index is unreachable
from this sandbox, so the identical closure resolved from PyPI; `pip check` clean).

| command | result |
|---|---|
| `.venv/bin/python -m ruff check .` | All checks passed! |
| `.venv/bin/python -m ruff format --check .` | 2059 files already formatted |
| `.venv/bin/python -m mypy src` | Success: no issues found in 755 source files |
| `.venv/bin/python -m nexus_ai_agent.nagar --check` | TRUTH GATE: GREEN |
| `.venv/bin/python scripts/check_board_integrity.py` | board-integrity: OK |
| `.venv/bin/python scripts/check_version_lockstep.py` | version lock-step ok: 3.13.0 |
| `pytest tests/unit/api tests/integration/test_error_bodies… tests/unit/test_api_app_lifespan.py tests/unit/test_nagar_federation_surface.py tests/architecture/test_federation_queue_boundary.py tests/architecture/test_wave9_benchmark_evidence.py` | 295 passed, 1 failed pre-rebind → **135 passed** for `test_wave9_benchmark_evidence.py + test_docs_integrity.py` after the rebind (the single pre-rebind failure is Defect B, §2) |
| `pytest tests/architecture/test_wave9_benchmark_evidence.py tests/unit/test_docs_integrity.py tests/unit/test_agent_board.py` | 259 passed (docs/board, at the merge commit) |
| `pytest -m "not slow"` (full CI selection) | `85 failed, 21778 passed, 94 skipped, 4 deselected, 28 errors in 5070.51s` — decomposed below; **0 code-caused failures** |
| …environmental control: same command on a clean `git worktree /tmp/main-ctl origin/main` (`PYTHONPATH=/tmp/main-ctl/src`, same venv) for the 11 failing files | `48 failed, 18 errors` — **every one also failed on the branch run** (comm diff: 0 only-in-control); plus 10 `storyboard_verifier_refusals` setup errors reporting `ffprobe_unavailable_or_unparseable` → **76 environmental** (this sandbox has no system `ffprobe`; CI installs `apt ffmpeg`/`ffprobe`, and `main` at identical `src/`+`tests/` is green — run `50115334389` at `01c57b9a`) |
| …contamination cleanup: an earlier attempt died at ENOSPC mid-mutation-campaign leaving `src/…/optimal_transport_spd.py` mutated; `git checkout --` restored it, then the 5 affected files were re-run | `280 passed` (the 37 tests that had failed only on the contaminated tree) |
| `pytest tests/unit/api/test_studio_production_dr_api.py tests/architecture/test_wave9_benchmark_evidence.py` at the final head | `66 passed` (PR #31's three original failures) |

Pre-merge reproduction notes, stated as they are: Defect A's two tests pass in isolation on
the pre-merge tree (the leak needs the full-suite ordering that CI exercises; the CI
traceback plus PR #34's controls are the root-cause evidence), and Defect B passes locally
at `62da44f` with full history but failed in CI's shallow checkout (§2).

## 7. What was deliberately NOT done

* The PR #31 head branch `arena/c361e00c-nexus-ai-agent` was **not** pushed to, rewritten or
  closed from this session; it remains another session's lease.
* No gate, threshold, skip or timeout was relaxed; no test was deleted; nothing was
  force-pushed; no branch protection was touched.
* The inline-vs-queue execution-authority question stays where `main` left it (§1).
* The four follow-ups recorded in PR #34's body (board registration of the continuation task,
  third-cycle lifespan parameterisation, loud ffmpeg skips, executor grace from settings)
  remain open — this repair does not silently absorb them.
