# Remediation checkpoint (append-only)

Convention: `.agents/evidence/` (existing directory). Credentials and env values are never recorded here.

## Current state

```
phase/wave:            W0 (takeover, read-only) — exit criteria: met (see W0 re-verification below)
repo path / worktree:  /home/user/nexus-ai-agent (single worktree; no other worktrees created)
branch / local HEAD / remote HEAD:
                       arena/f52c14c9-nexus-ai-agent / 10529dc5792ab239533dc3776a17a223edc1a0c7 / origin branch not yet pushed by me
PR number, head SHA, base SHA:
                       PR #4 head 4dc6e550a13dd80208ef422c3975d88705ab7290, base main 10529dc5792ab239533dc3776a17a223edc1a0c7
git status --porcelain (summary): clean (only the untracked file written in this checkpoint)
last command, exit code, log path:
                       gh api repos/loopyy1x-sudo/nexus-ai-agent/actions/runs/48169323952/jobs ; exit 0 (2026-12-08T23:10Z)
active processes / run ids:
                       none in progress on PR #4 head (see table below)
findings: open / closed / blocked:
                       open: F-0001, F-0002, F-0008, F-0016, F-0018, F-0019, F-0020, F-0022, F-0023, F-0025, F-0026, F-0027, F-0028, F-0029, F-0030
                       amended: F-0017, F-0021, F-0024 (per contract register)
                       blocked: BLOCKED-BY-BRANCH-RULE (see "Blockers")
next deterministic action:
                       await owner decision on branch scope (see "Blockers")
external dependencies needed:
                       owner: decide the branch for W1+ (PR #4 head is owned by a different branch); owner approval gate for merge of PR #4
```

## W0 re-verification of §3 baseline (captured 2026-12-08T23:09–23:10Z)

| Baseline claim (§3) | Re-verified value | Status | Proof |
|---|---|---|---|
| Repo public, default `main` | default `main` (`origin/HEAD -> origin/main`) | re-verified | `git remote show`/`git branch -r` at 23:09Z; REAL-DISK + REAL-GITHUB |
| `main` HEAD = 10529dc… | `origin/main` = 10529dc5792ab239533dc3776a17a223edc1a0c7 | re-verified | `git rev-parse origin/main` after `git fetch --all --prune` |
| `main` protection enabled, required checks, `non_admins` | enabled; contexts `lint (ruff + mypy + version lockstep)`, `merge-base-guard (base == main)`, `test (pytest -m "not slow")`; app 15368; `enforcement_level: non_admins` | re-verified | `gh api repos/…/branches/main` (REAL-GITHUB, 2026-12-08T23:10Z) |
| `/branches/main/protection` 403 → reviews UNKNOWN | still 403 "Resource not accessible by integration" | re-verified (UNKNOWN persists) | `gh api repos/…/branches/main/protection` |
| Rulesets empty | `[]` | re-verified | `gh api repos/…/rulesets` |
| Branch count | 336 branches (`gh api --paginate repos/…/branches`) | new fact (not in baseline) | REAL-GITHUB |
| Run 48010285926 (#67) on main FAILED | conclusion `failure`, head 10529dc… | re-verified | `gh api repos/…/actions/runs/48010285926` |
| Failed jobs of run 48010285926 | `python-parity (3.12)` 147286272457; `test (pytest -m "not slow")` 147286272476; `lint (ruff + mypy + version lockstep)` 147286272483; `lint-fast` 147286272530; `python-parity (3.10)` 147286272541; `python-parity (3.11)` 147286272642 | CHANGED vs baseline list (baseline said C1–C3 clusters; cluster split NOT re-verified — requires log reads, deferred to W1) | `gh api …/runs/48010285926/jobs` |
| PR #4 open | open, base `main`, head 4dc6e55… | re-verified | `gh pr view 4` / `gh pr list --state all` |
| PR #4 `mergeable: true` | `mergeable: MERGEABLE` | re-verified | `gh pr view 4 --json mergeable` |
| PR #4 `mergeable_state: unstable` | **`mergeStateStatus: CLEAN`** | **CHANGED** | `gh pr view 4 --json mergeStateStatus` |
| PR #4 20 commits, 33 files | 20 commits, 33 files | re-verified | `gh pr view 4 --json commits,files` |
| PR #4 0 reviews / 0 comments / 0 review comments | reviews 0, issue comments 0, review comments 0; `reviewDecision: ""` | re-verified | `gh api …/pulls/4/reviews`, `…/pulls/4/comments`, `…/issues/4/comments` |
| PR #4 head author/committer `openhands` | committer `openhands`, author `openhands`, 2026-12-08T21:48:16Z | re-verified | `gh api repos/…/commits/4dc6e55…` |
| PR #4 head last moved | 2026-12-08T21:48:16Z (≈81 min before this checkpoint; > 30 min threshold) | new fact | `gh api repos/…/branches/openhands/nagar-truth-reconciliation-20261208` |
| Run 48169323952 (#74) stalled since 21:54:02Z | **CHANGED: `completed` / `success`** (CI workflow, updatedAt 2026-12-08T22:53:29Z); all 30 jobs on the run completed with `success` | **CHANGED** | `gh pr checks 4`; `gh api …/runs/48169323952/jobs` |
| Completed success list: migrate-postgres, trust-mutations, dependency-audit, wave9-real-media-mutations, extras-matrix (speech) | all of these succeeded; additionally python-parity 3.10/3.11/3.12 and continuum-evidence 3.10/3.11/3.12, execution-core-mutations also succeeded | CHANGED (more complete than baseline) | `gh pr checks 4` |
| `ci.yml` sets `FORCE_JAVASCRIPT_ACTIONS_TO_NODE24: true` | present at lines 37, 116, 213, 298, 369, 462, 541, 575, 598, 639 (on main) | re-verified | `.github/workflows/ci.yml` on 10529dc (REAL-DISK) |
| PR #4 full `pytest -n 2 --dist loadscope -m "not slow"` not re-run | PR body not re-read in W0; no evidence in this checkpoint | USER-CLAIM (unchanged) | PR #4 body (not verified here) |

## Other on-disk anchors (REAL-DISK @ 10529dc)

| Anchor | Observed | Status |
|---|---|---|
| `Dockerfile:39` `CMD ["sh", "-c", …]` | present | re-verified |
| Dockerfile `USER` / `HEALTHCHECK` | none found by grep | re-verified (F-0019 still applies) |
| `src/nexus_ai_agent/creative/rendering/executor.py` | exists | re-verified |
| `src/nexus_ai_agent/creative/ffmpeg_executor.py` | exists | re-verified (F-0008) |
| `DEPLOY_RUNBOOK.md:45-55`, `:214-221` | file not located at repo root in this W0 pass | UNVERIFIED (to verify in W5) |

## PR #4 check table at head 4dc6e550a13dd80208ef422c3975d88705ab7290 (REAL-GITHUB, 2026-12-08T23:10Z)

All 30 check runs reported `pass` (`gh pr checks 4`). Required checks on `main` (`lint (ruff + mypy + version lockstep)`, `merge-base-guard (base == main)`, `test (pytest -m "not slow")`) are among them and passed (test job 1h1m53s, run 48169323952).

Note: these are GitHub check conclusions only. They do not satisfy G1–G5 of the contract, which require local, reproducible evidence bound to the head SHA (W2).

## Blockers (recorded, not worked around)

1. **BLOCKED-BY-BRANCH-RULE.** The operating contract directs W1 to push fixes to the PR #4 head branch `openhands/nagar-truth-reconciliation-20261208` (via `git worktree add ../nexus-pr4 <branch>`), and W3 to create `openhands/nagar-audit-remediation-pr5`. The session is bound to `arena/f52c14c9-nexus-ai-agent`; switching to, creating, or pushing to any other branch is prohibited for this session. W1+ writes therefore cannot follow the contract's branch layout as written. Owner decision needed (see the question put to the user).
2. **BLOCKED-EXTERNAL (F-0026).** Required checks enforced for `non_admins` only; branch protection readable only as 403 for the integration token. Any protection/ruleset change must be done by the repository owner. Not changed by me.
3. **HUMAN GATE (W2 step 4).** Merge of PR #4 requires the owner's explicit `approve merge 4 at 4dc6e550a13dd80208ef422c3975d88705ab7290`. Not received.

## Pre-write writer check (§2)

- PR #4 head last moved 2026-12-08T21:48:16Z (no pushes since). No in-progress runs on PR #4 head as of 23:10Z. No evidence of another writer for `openhands/nagar-truth-reconciliation-20261208`.
- This session has made no writes to any branch other than the working tree file `.agents/evidence/remediation-checkpoint.md` (untracked; not committed).

## Append log

- 2026-12-08T23:10Z — W0 read-only takeover completed on local HEAD 10529dc. Re-verified baseline; CHANGED: PR #4 mergeStateStatus unstable→CLEAN; run #74 stalled→completed success. Blocked on branch-scope decision before any W1+ writes.
- 2026-12-08T23:12Z — Owner answered the branch question with free text that does not select an option ("whichever of them is engineered and correct"). Session remains bound to arena/f52c14c9-nexus-ai-agent; no re-bind performed. Treated as stay-on-branch only for read-only work; W1+ writes to PR #4 head still blocked.
- 2026-12-08T23:12Z — Owner approved posting the evidence summary. Posted PR #4 issue comment https://github.com/loopyy1x-sudo/nexus-ai-agent/pull/4#issuecomment-7541912596 (not an approval; no merge requested). Human-gate approval for merge NOT received.
- 2026-12-09T06:26Z — CORRECTION (owner D3). The PR #4 comment 7541912596 was created 2026-12-09T05:56:06Z but its body says "Captured 2026-12-08T23:10Z". The facts in that comment are stale as of their posting time and must not be cited as current. Fresh writer check at 06:26Z: PR #4 head 4dc6e550a13dd80208ef422c3975d88705ab7290 unchanged since 2026-12-08T21:48:16Z (branch push 21:48:18Z); no in-progress runs on the head branch; no other writer detected.

## Update 2026-12-09T22:37Z (session recovery, W1/W2 continuation)

Times are sandbox UTC. Remote SHAs were re-read with `git ls-remote` immediately before each write.

### Environment and repair (REAL-DISK)
- The sandbox was re-provisioned. The local branch ref was `10529dc` (index and HEAD), while the working tree held the `674e1d95` content minus 9 files. Before any repair, the state was saved to `/home/user/recovery/` (outside the repo, session-local): `status-before.txt`, `worktree-vs-10529dc.patch`, `worktree-vs-674e1d95.patch`, `untracked.txt`, `reflog.txt`.
- Repair: `git reset --mixed 674e1d95` (no `--hard`). After it, `git status` was empty. Rollback: `git reset --mixed 10529dc5792ab239533dc3776a17a223edc1a0c7`.
- `.git/shallow` was removed with `git fetch --unshallow` (history complete). The old pr4-logs and venv were lost in the re-provisioning. Session-local paths are not evidence.

### Commit counts (REAL-GITHUB, REAL-DISK)
- PR #4 unique commits: 20 (`compare/10529dc...4dc6e55` `ahead_by=20`). Local full-history `rev-list --count 10529dc..4dc6e55` = 20. The earlier 2227 figure was a shallow-clone over-count and is retracted.
- `10529dc..674e1d95` = 25 (20 + merge `a6272dd`, checkpoint `2288a29`, F-0031 `78bce543`, F-0032 `25bda85f`, F-0033 `674e1d95`).

### Fix placement (REAL-DISK, verified by content)
- F-0031 fix and test: present at `674e1d95` (`78bce543`). Absent at `4dc6e55`.
- F-0032 test: present at `674e1d95` (`25bda85f`). Absent at `4dc6e55`.
- F-0033 fix and test: present at `674e1d95` (`674e1d95`). Absent at `4dc6e55`.

### PR state (REAL-GITHUB, read 2026-12-09T22:02Z)
- main: `10529dc5792ab239533dc3776a17a223edc1a0c7`
- PR #4: OPEN, not draft, base `main`, head `openhands/nagar-truth-reconciliation-20261208` @ `4dc6e550a13dd80208ef422c3975d88705ab7290`, CLEAN, updated 2026-12-09T05:56:07Z. All 30 checks on `4dc6e55` succeeded.
- PR #5 (stacked fix PR, opened by this agent): OPEN, draft, base `openhands/nagar-truth-reconciliation-20261208`, head `arena/f52c14c9-nexus-ai-agent`. The number 5 collides with the planned post-merge PR; renumbering is an owner decision.

### CI on the stacked head (REAL-GITHUB)
- `674e1d95`: 5 failures. `merge-base-guard` failed by policy (`scripts/merge_base_guard.py` fails closed on any PR base other than `main`). `python-parity` (3.10, 3.11, 3.12) and `test (pytest -m "not slow")` failed on `tests/architecture/test_wave9_benchmark_evidence.py::test_committed_artifacts_are_clean_tiered_and_head_bound`. Reproduced locally: fails on `674e1d95`, passes on `4dc6e55` (same test file).
- Mechanism: artifact `1367febb0c7b` → `dbf352362c0f` → `750f9b9f199e`. `750f9b9f` was head-bound to `4dc6e55`. Five code files changed after it (`git diff --stat 750f9b9f 674e1d95 -- src tests scripts constraints pyproject.toml`), so the chain no longer reaches live evidence. The fix is a fresh wave9 real-media run at the new head. The test allows no rebinding.
- Job logs are not readable from this sandbox (`results-receiver.actions.githubusercontent.com` is not on the egress allowlist). The step-level and annotation data come from the API.

### New commits on the branch (REAL-COMPUTE, local)
- `bfba9c8c` `fix(pr4): report a critical-section OSError unchanged, not as a lock fault [F-0035]`. Defect present at `4dc6e55` (`filesystem_policy.py:650`). Regression test `test_lock_body_oserror_is_not_relabeled_as_a_lock_failure` fails on `674e1d95` and passes after the fix.
- `8945274b` `fix(pr4): bound the retention journal by archiving closed sweeps [F-0034]`. Growth measured before the change (N=5000: 1,031,390 B, 5000 lines, last-10% 5.95 ms, CV 1.4%). After: 28,084 B, 136 lines, 1.62 ms (CV 6.2%). Evidence: `.agents/evidence/runs/bench-*.json`, script `journal_append_bench.py`. Nine new tests: 9/9 pass after the change. On `674e1d95`, behaviour tests fail (`600 < 256`, no archive, corrupt journal accepted) and API tests fail on missing names.
- Pushed; remote verified at `8945274b8fb204f8cca177a6b281cfd5a7a227c1`.

### Blocked or not run
- ffmpeg-gated titan items (3) and the wave9 real-media run need `ffprobe`. `objects.githubusercontent.com`, `archive.ubuntu.com`, and `deb.debian.org` are unreachable. BLOCKED-ENV.
- `download.pytorch.org` is not on the egress allowlist (HTTP 000). The CI-equivalent CPU torch install is BLOCKED-ENV. Local torch is PyPI cu130, a deviation.
- Python 3.12 is not available here (only 3.11.2). Gates are local-only, not CI-equivalent.
- Titan 13-failure run (earlier, disk full): not reproduced. Full titan file on `4dc6e55`: 81 passed, 3 skipped (ffprobe), 0 failed. The original cause was not isolated.

### Next steps
1. Finish G2 on `8945274b` (`/home/user/pr4-logs2/G2-8945.log`, worktree `/home/user/wt-8945`). Record EXIT.
2. G1 static and G5 execution-core mutations on `8945274b`.
3. Update the PR #5 body with the finding table (no rebinding of artifacts).
4. Record the merge-path constraint: a stacked PR cannot pass `merge-base-guard`, so the owner decides between integrating the fixes into the PR #4 branch and re-validating that head, or an alternative path. This agent does not merge or retarget.

### Session update 2026-12-09T22:55Z: candidate and gates
Code candidate: `4f665b56` (local). Targeted acceptance on that exact SHA: `242 passed` (staging, spine, spine mutations, startup lifecycle, render jobs, queue, reconciler, mutation anchors). Ruff (`src tests scripts`), format and mypy (changed modules) are clean. REAL-COMPUTE, local, not CI-equivalent.

- Architecture on `4f665b56` (`/home/user/wt-final`): 535 passed, 1 failed. The failure is `test_wave9_benchmark_evidence.py::test_committed_artifacts_are_clean_tiered_and_head_bound`, the wave9 binding blocker. Same failure as CI.
- G5 execution-core mutations on `4f665b56` (`/home/user/wt-final`): 34/34 CAUGHT, EXIT 0, worktree byte-identical afterwards. M34 is re-anchored (`bfba9c8c`→`4f665b56`) and reports `CAUGHT (exit 1)`.
- G2 `pytest -m "not slow"` (serial, local) on `8945274b`: stopped by the agent at 483 passed, 0 failed, 0 errors. No EXIT line, so this is INCOMPLETE. The full run was not feasible on 2 CPUs in this session (about 14 tests per minute at that point). CI runs the same command on Python 3.12 with apt ffmpeg, so the authoritative full-suite evidence is CI on the pushed head.
- F-0031 interleaving test (`6c75d47f`): the rollback never rewinds a foreign edit committed during durable sync. Fails on `4dc6e55` (SpineDurableSyncError, bus step left committed). Passes on the candidate.
- F-0033 hardening (`023c8171`): the readiness wait is bounded (20 s). 10/10 isolated passes.
- Bugs found and fixed before commit (in this session's own code, no finding ID): the archive directory check used `WorkspaceFilesystem.exists`, which returns False for directories, so segments were overwritten (caught by the four-process test). Fixed in `8945274b`.
- Merge-path constraint (REAL-GITHUB): `merge-base-guard` fails closed for every PR whose base is not `main`. PR #5 cannot pass it. The owner must choose: integrate the fixes into the PR #4 branch and re-validate that head, or another path. This agent does not merge or retarget.

### Blockers that remain
1. Wave9 artifact binding: the test requires a fresh real-media run at the final head. The real-media run needs `ffprobe`, which cannot be obtained here (BLOCKED-ENV). Rebinding without a run is forbidden.
2. CI-equivalent torch install and Python 3.12: BLOCKED-ENV (sandbox egress).
3. Full serial G2 on the final head: NOT RUN locally (time), CI is the source.
