# Provenance outbox crash-atomicity — evidence readiness (2026-12-15)

Scope: what this branch (`arena/213a8da6-nexus-ai-agent`) actually proves, and
what remains honestly unverified. Every number below was produced by a fresh
command in this session; the command is quoted next to the number. Nothing
here is inferred from memory or from another agent's report.

## Verified claims

| Claim | Evidence | Command / source |
|---|---|---|
| `origin/main` at snapshot | `d364305887f7983a6394677522192860af724a6e` | `git rev-parse origin/main` |
| Branch head at this document's writing | `9c2a9f089e8edeb157ae439d827af68a6cbc177f` | `git rev-parse HEAD` (the evidence commit lands on top) |
| Pre-fix suite baseline | 649 passed, 0 failed | `pytest tests/unit/provenance/ tests/integration/test_provenance_production_reconciler.py tests/integration/test_outbox_crash_matrix.py tests/architecture/` on a worktree of the claim commit (pre-A1 code) |
| Baseline set after the fix + new tests | 664 passed, 0 failed (+15 tests, none deleted) | same path set on the fixed tree |
| Crash-boundary suite M1–M10 | **20 failed in 1.84 s on pre-fix code** (raw log `/tmp/red_proof.txt`, 40 `FAILED` lines incl. verbose duplicates), **20 passed in 1.91 s on fixed code** (`/tmp/green_m.txt`) | `pytest tests/integration/test_stage2b_replay_crash.py -v` before/after lane A1 |
| AST replay guard is red on the real pre-fix source | 2 failed (`stage2b_closure.py:675` and `:686` `mark_reconciled not gated by a complete-proof if`; no `complete = …_replay(…)` assignment) | guard run against `git show HEAD:src/…stage2b_closure.py` (raw `/tmp/guard_revert_red.txt`), restored tree then 3 passed |
| Full local battery after the fix | 956 passed, 2 failed — the two failures were the *expected* evidence gate (benchmark supersession, fixed in this evidence commit) and one self-inflicted assertion, both resolved | `pytest tests/unit/provenance/ tests/integration/test_stage2b_replay_crash.py tests/integration/test_provenance_production_reconciler.py tests/integration/test_outbox_crash_matrix.py tests/architecture/ tests/unit/test_agent_board.py tests/unit/test_agent_board_active_in_review.py tests/unit/test_docs_integrity.py` |
| Board suite | 140 passed after the stale-claim transition | `pytest tests/unit/test_agent_board.py tests/unit/test_agent_board_active_in_review.py` |
| Head-bound N=3 benchmark (test-job toolchain) | artifact `docs/audits/benchmarks/wave9_real_media_slice_9c2a9f089e8e.{json,md}` bound to `9c2a9f089e8edeb157ae439d827af68a6cbc177f`; medians: decode+trim+encode+verify 136.6 ms (`REAL_MEDIA_FILE`), portrait-10 184.4 ms, scene-10 295.4 ms (`SYNTHETIC`), full slice 296.4 ms (`REAL_MEDIA_FILE`) | `PYTHONPATH=src python scripts/benchmark_wave9_real_media_slice.py` on a clean tree |
| Supersession chain reaches live evidence | old chain tip `b62b7492` now carries `superseded_by = 9c2a9f08…`; wave9 evidence suite 10 passed | `pytest tests/architecture/test_wave9_benchmark_evidence.py` |
| Stale claim `task-w35-ibpc-security-closure` transitioned **via CLI** | status `done`, generation 1, no lease; successor PR #367 merge recorded from the GitHub API (`cca9e2e566fc0802732bda9374caaba30f394eee`) | `agent_board.py release … --complete --expected-generation 0`; `agent_board.py record-pr-merge …` (both exit 0) |
| Lint | `ruff check .` → all checks passed; `ruff format --check .` → 1994 files formatted | fresh run after the gap-test commit |
| Security scan (scope-limited) | `bandit -q -r src`: 4 High, all B324 (MD5) in `src/nexus_ai_agent/execution/multihost_fencing_and_dr/remote_cas_dr_verifier.py` — a file this branch never touched; **0 High introduced** | fresh run; changed-file list proves non-involvement |
| Type check (scope-limited) | `mypy src`: 29 errors in 19 files, **0 in `src/nexus_ai_agent/provenance/`**; every erroring file is untouched by this branch | fresh run + `grep provenance/ … → NONE` |
| Changed files (this branch vs `origin/main`) | `src/nexus_ai_agent/provenance/{stage2b_closure,outbox,reconcile}.py`, `tests/unit/provenance/{test_stage2b_closure,test_consistency_inspector,test_outbox_health,test_outbox_reconciliation}.py`, `tests/integration/test_stage2b_replay_crash.py`, `tests/architecture/test_provenance_replay_guard.py`, `.agents/board.json` (CLI-only lifecycle), plus this evidence set | `git diff --name-only origin/main…HEAD` |

## Honestly unverified

- **GitHub Actions CI run** for this branch: not started yet by design (one
  PR, one run — mission CI economy). The PR number, run id and check matrix
  are recorded in the session's §8 report, not here, because they do not exist
  while this document is written.
- **Branch protection / merge-gate settings**: `GET` returns 403 from this
  sandbox; no statement is made about them.
- **mypy and bandit on files outside this branch's diff**: reported as
  pre-existing by unchanged-file reasoning, not by re-running them on
  `origin/main` (a second full scan of the pristine tree was not performed).
- **`OPERATION_TRUTH.json`**: untouched unless `python -m nexus_ai_agent.nagar
  --check` fails; a green check means no regeneration was needed.
- Raw proof files live under `/tmp` (volatile in this sandbox): the
  representative assertion lines are quoted in the table above so the claims
  survive even if the files do not.
