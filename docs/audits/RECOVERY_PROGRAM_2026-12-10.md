# Capability recovery program — 2026-12-10

- Audit: `RECOVERY-PROGRAM-001`; base main: `4c7980cf59287a5168fd2cbe28f74be875b9f058`.
- Source review: PR #6, `docs/audits/branch_ledger_2026-12-10.md` (the Ledger; 136 `UNIQUE_VALUABLE` branches out of 336 non-main refs).
- Remote: `loopyy1x-sudo/nexus-ai-agent`.
- Method: **port, never blind-merge**. One fresh branch from current `main` per wave, independent tests, one reviewable PR. A branch classified `UNIQUE_VALUABLE` has content main does not have byte-for-byte; it does **not** mean the content is still desirable or non-duplicative, so every wave re-derives the capability and drops anything a single main authority already owns.

## Why not one merge

The 136 branches share merge-bases up to ~2,000 commits behind `main` and overlap heavily (the Ledger reports up to 231 conflict paths in one group). A single merge would import stale versions of files that have since gained new invariants (`attempt`/`heartbeat_at` fencing, two terminal failure states, the idempotent-inbox DFA). Each wave therefore starts from today's `main` and carries only the capability that is still additive, with its own tests.

## Reproducibility of the numbers

- The **136 `UNIQUE_VALUABLE`** count and the **20 feature groups** are reproducible from `docs/audits/branch_ledger_2026-12-10.md` (PR #6, head `854d7cdd`), the dated summary.
- The **per-wave branch counts** (49 requested + 87 Phase 2) are derived from the machine ledger `branch_ledger_2026-12-10.json` (artifact `nexus-nagar-backup-48447335362`, SHA-256 `dbf5cda0…`), because the Markdown summary has no branch-to-feature column. Re-running the grouping requires that artifact.
- **336 non-main refs** is the Ledger snapshot at `4c7980cf`; the live remote count moves as branches are added or removed (340 at the 2026-12-10 re-audit).

## Wave order (owner-specified)

| # | Wave | Ledger feature | Branches | Conflict paths | Tests | Verdict (2026-12-10) |
|---:|---|---|---:|---:|---|---|
| 1 | Claim / Lease / Inbox | `claim-lease/inbox` | 1 | 12 | Y | **SUPERSEDED** — main already owns claim/lease via `attempt` + `heartbeat_at` + `nexus_attempt_leases` + `takeover_stale_attempt`; a branch adapter would be a second authority |
| 2 | Execution Core V1 | `execution-core-v1 (old#241)` | 1 | 20 | Y | **SUPERSEDED** — main's `cancel()` deliberately does not auto-retry before effect reconciliation |
| 3 | Observability M0 | `observability M0` | 2 | 12 | Y | **ADDITIVE (provisional)** — correlation/readiness/diagnostics/canonical metrics; drop `reliability.py` (duplicates main's claim/inbox authorities) |
| 4 | Access Guard | `access guard` | 1 | 30 | Y | **SUPERSEDED** — every guard is already on main, more evolved |
| 5 | Collision Governance | `collision governance` | 1 | 18 | Y | **ADDITIVE (provisional, small)** — 3 governance test/ADR paths absent; re-derive against current board |
| 6 | Creative Graph Integration | `creative integration` | 1 | 85 | Y | **ADDITIVE (provisional, partial)** — 8 new paths, 3 duplicate-added, 26 modified |
| 7 | Portrait / Scene Packs + OTIO | `portrait/scene packs + OTIO` | 2 | 45 | Y | **ADDITIVE (provisional, partial)** — `creative/otio/` absent; 30 new paths across 2 branches |
| 8 | Reachability | `reachability` | 1 | 22 | Y | **ADDITIVE (provisional)** — 8 new reachability tests + ads feature absent |
| 9 | Stateful Storage / Scale-Zero PG | `stateful scale-zero PG` | 1 | 51 | Y | **ADDITIVE (provisional, high risk)** — new `stateful/` PG queue/presence + migration |
| 10 | Creative Runtime / Packs | `creative runtime/packs` | 38 | 169 | Y | **ADDITIVE (provisional, largest)** — split into capability sub-waves before any port |

Requested waves cover **49** branches. The remaining **87** valuable branches are catalogued in Phase 2 below with the same protocol, so none of the 136 is dropped.

## Triage evidence (2026-12-10)

The verdicts above are checks against current `main`, not the Ledger's content-level class. Three of the first four waves needed no code at all:

- **Wave 2 (Execution Core V1) — superseded.** The branch would `await` a cancelled task and immediately `_schedule(job_id)`. Current `main` deliberately does the opposite: `InProcessJobQueue.cancel()` resets the row to `pending` and does **not** schedule a retry until irreversible effects are reconciled. The invariant is enforced by `tests/integration/test_job_queue_heartbeat.py::test_manual_unknown_recovery_cancel_reconcile_resume_and_repeated_cancel` (`assert gate.calls == 0`), which passes on `main` at `4c7980cf`. The branch's other change (concurrent `mkdir` in `tools/filesystem_policy.py`) is already on `main` at lines 192 and 553.
- **Wave 4 (Access Guard) — superseded.** Every guard is already present on `main`: `core/ssrf_guard.py` unwraps `ipv4_mapped` (lines 70/77), `bot/access_guard.py` raises `ApplicationHandlerStop` (lines 103/112/120), `infrastructure/observability/redaction.py` carries `_BOT_URL_TOKEN` / `_QUERY_KEY` / `_GOOGLE_API_KEY`, and `api/app.py` already calls `validate_url` + `SafeAsyncTransport`.
- **Wave 3 (Observability M0) — additive but not a blind port; provisional.** 15–23 added paths are absent from `main` (`observability/correlation.py`, `readiness.py`, `diagnostics.py`, `metrics.py`, `slo.py`), but `observability/reliability.py` re-implements the claim/lease and inbox contracts that Wave 1 and `domain/idempotent_inbox.py` already own. A port must keep the new observability surface and drop that duplicate. The verdict is provisional: the capability-level audit (does `main` already expose correlation/readiness/diagnostics?) is still required.
- **Waves 5–10 — additive candidates; provisional.** Their key new paths are absent from `main` (for example `creative/otio/`, `stateful/`, `tests/architecture/test_*_reachability.py`, `adapters/creative_render_job.py`), so they need a real port. They are **not** safe to batch: Wave 10 alone spans 38 branches and 169 conflict paths and must be split into capability sub-waves (OTIO, LUTs, artifacts, rendering lifecycle, …) before the first port. None may be ported on path absence alone: each must be re-derived at capability level first.

A path being absent from `main` is a lead, not proof of value: each wave still re-derives the capability and runs its own tests.

## Correction log (2026-12-10, after the Wave 1 self-review)

The first pass of this ledger classified Wave 1 as a port because the branch's files were absent from `main`. A senior review against the *capability* (not the path) showed that `main` had already replaced that design with `attempt` + `heartbeat_at` + `nexus_attempt_leases`. The same test must be applied to every remaining wave: **a path absent from `main` is a lead, not proof of value.** Waves 3 and 5–10 are therefore marked *provisional* until each is re-derived at capability level; none may be ported on path absence alone.

The Wave 9 truth gate also fired during CI: any non-evidence change must be followed by a head-bound benchmark artifact. That is a repository rule, not a defect; this corrected ledger carries the required artifact and no production code.

## Execution protocol (identical for every wave)

1. Verify live `main`; read the Ledger rows and the open PRs.
2. Claim the wave on `.agents/board.json` with `acceptance_criteria` and `evidence_required`; push the claim before writing code.
3. Cut `recovery/wN-<capability>` from current `origin/main` (never from the old branch).
4. Port only the capability that is still additive. Where an old branch duplicates a main authority, keep main's authority and record the deferral.
5. Add independent tests that exercise the real code path (no mocks), including the fail-closed path and the concurrency/fencing boundary where one exists.
6. Run `ruff check`, `ruff format --check`, `mypy`, and the targeted tests; record the command and observed result.
7. Open one PR with: wave number, Ledger branches consumed, what was ported, what was deliberately dropped and why, the exact commands, and the observed results.
8. Release the claim with evidence only after the PR is green.

## Wave 1 — Claim / Lease / Inbox (superseded 2026-12-10)

**Source branch:** `arena/01a0cf30-nexus-ai-agent` (14 files; a pure lease domain, a synchronous `ClaimLeaseStore`, and a second inbox DFA).

**Correction.** An earlier revision of this ledger marked Wave 1 "PORTED — PR #8". That was wrong: it verified that the branch's *paths* were absent from `main`, not that the *capability* was. `main` already implements claim/lease with fencing and TTL takeover:

- `InProcessJobQueue._mark_processing` (`adapters/in_process_job_queue.py:4000`) mints `attempt = attempt + 1`, sets `started_at` and `heartbeat_at`, and accepts **PENDING only** — a `PROCESSING`/`VERIFYING` row is owned and is never re-reserved.
- `_refresh_heartbeat` (`:1593`) CASes on `heartbeat_at` + `attempt`.
- `_reset_unfinished` (`:3858`) reclaims an in-flight row only when `heartbeat_at` parses and `attempt >= 1`; a `NULL` heartbeat is "neither proof of life nor death" and is never taken.
- `takeover_stale_attempt` (`:4685`) supersedes a stale `RUNNING` attempt under `BEGIN IMMEDIATE` against `nexus_attempt_leases`; `fenced_commit_completion` (`:4867`) fences completion.
- `resume_pending` / `recover_job` (`:1257`, `:1334`) are the supported recovery path.

**Why the branch cannot be ported as-is.** The branch's `ClaimLeaseStore` is a *second* lease authority on the same `nexus_job_queue` table:

- its reclaim predicate treats `status='processing' AND lease_expires_at IS NULL` as expired, which would **steal a live canonical job** — canonical rows never write `lease_expires_at`, and `main` explicitly forbids re-reserving `PROCESSING`;
- it never writes `attempt`, `heartbeat_at`, `attempt_history_json`, or `nexus_attempt_leases`, so the canonical audit trail would be incomplete;
- nothing in `src/` imports it (only its own tests do), so it would ship as dead code — the failure R20 exists to prevent;
- its docstring claims multi-worker support on the canonical sidecar and cites `docs/architecture/RESEARCH_V2_P1_P2.md`, which does not exist.

**Disposition.** Retire the port. The working tree is preserved on `recovery/w1-claim-lease-fencing-archive` for reference; PR #8 is narrowed to this corrected ledger. The branch's inbox rewrite is also not ported: `main` already has the single inbox authority (`domain/idempotent_inbox.py` + `adapters/sqlite_update_inbox.py`).

## Waves 2–10 — branch inventory

### Wave 2 — Execution Core V1 (1 branch, 20 conflict paths)

| Branch | Files | Tests | Merge-base |
|---|---:|---|---|
| `arena/execution-core-v1-nexus-ai-agent` | 9 | Y | `08060d5f6c1d` |

### Wave 3 — Observability M0 (2 branches, 12 conflict paths)

| Branch | Files | Tests | Merge-base |
|---|---:|---|---|
| `arena/01a0cf29-nexus-ai-agent` | 18 | Y | `a997aab5c026` |
| `arena/01a0cf50-nexus-ai-agent` | 29 | Y | `a997aab5c026` |

### Wave 4 — Access Guard (1 branch, 30 conflict paths)

| Branch | Files | Tests | Merge-base |
|---|---:|---|---|
| `arena/01a0cf4c-nexus-ai-agent` | 12 | Y | `a997aab5c026` |

### Wave 5 — Collision Governance (1 branch, 18 conflict paths)

| Branch | Files | Tests | Merge-base |
|---|---:|---|---|
| `arena/01a0181931-collision-governance` | 9 | Y | `e5b326b2eaf6` |

### Wave 6 — Creative Graph Integration (1 branch, 85 conflict paths)

| Branch | Files | Tests | Merge-base |
|---|---:|---|---|
| `arena/01a0d2d6-nexus-ai-agent` | 37 | Y | `2cf221373284` |

### Wave 7 — Portrait / Scene Packs + OTIO (2 branches, 45 conflict paths)

| Branch | Files | Tests | Merge-base |
|---|---:|---|---|
| `arena/01a0d244-nexus-ai-agent` | 27 | Y | `2cf221373284` |
| `arena/01a0d2a2-nexus-ai-agent` | 38 | Y | `85c502edf2e7` |

### Wave 8 — Reachability (1 branch, 22 conflict paths)

| Branch | Files | Tests | Merge-base |
|---|---:|---|---|
| `arena/01a0cb3f-nexus-ai-agent` | 16 | Y | `192b227ae3d8` |

### Wave 9 — Stateful Storage / Scale-Zero PG (1 branch, 51 conflict paths)

| Branch | Files | Tests | Merge-base |
|---|---:|---|---|
| `arena/01a0cf98-nexus-ai-agent` | 35 | Y | `a997aab5c026` |

### Wave 10 — Creative Runtime / Packs (38 branches, 169 conflict paths)

| Branch | Files | Tests | Merge-base |
|---|---:|---|---|
| `arena/01a0d2e0-nexus-ai-agent` | 71 | Y | `035a896dd2ed` |
| `arena/01a0d365-nexus-ai-agent` | 17 | Y | `035a896dd2ed` |
| `arena/01a0d37d-nexus-ai-agent` | 34 | Y | `035a896dd2ed` |
| `arena/01a0d3a8-nexus-ai-agent` | 24 | Y | `035a896dd2ed` |
| `arena/01a0d3af-nexus-ai-agent` | 99 | Y | `035a896dd2ed` |
| `arena/01a0d458-nexus-ai-agent` | 122 | Y | `035a896dd2ed` |
| `arena/01a0d567-nexus-ai-agent` | 41 | Y | `16daebcede5f` |
| `arena/01a0da2c-nexus-ai-agent` | 10 | Y | `2351f099e2f7` |
| `arena/01a0da2d-nexus-ai-agent` | 4 | Y | `2351f099e2f7` |
| `arena/01a0da56-nexus-ai-agent` | 23 | Y | `2ed4495e657e` |
| `arena/01a0da5a-nexus-ai-agent` | 10 | Y | `2351f099e2f7` |
| `arena/01a0df78-nexus-ai-agent` | 34 | Y | `6122c9bfa99d` |
| `arena/01a0df86-nexus-ai-agent` | 17 | Y | `9145c5f287e1` |
| `arena/01a0e1cb-nexus-ai-agent` | 33 | Y | `6624a133329a` |
| `arena/01a0e28b-nexus-ai-agent` | 23 | Y | `e6b06e04d1e5` |
| `arena/01a0fc3b-nexus-ai-agent` | 16 | Y | `e5b326b2eaf6` |
| `arena/01a0mission-repair` | 4 | Y | `cf8b7f665d8d` |
| `arena/01a10528-nexus-ai-agent` | 29 | Y | `e5b326b2eaf6` |
| `arena/0592bb47-nexus-ai-agent` | 22 | Y | `847444ca6733` |
| `arena/2ea9b40b-nexus-ai-agent` | 17 | Y | `847444ca6733` |
| `arena/513b1ebe-nexus-ai-agent` | 25 | Y | `b65e57af9334` |
| `arena/5a54ea23-nexus-ai-agent` | 15 | Y | `deab2b3ea024` |
| `arena/5a8952b7-nexus-ai-agent` | 39 | Y | `a24a1bc6e3c5` |
| `arena/5e264428-nexus-ai-agent` | 11 | Y | `deab2b3ea024` |
| `arena/79164857-nexus-ai-agent` | 25 | Y | `48f280c5a1f1` |
| `arena/a74ff8ec-nexus-ai-agent` | 17 | Y | `deab2b3ea024` |
| `arena/foundation-census-l1-20261205` | 37 | Y | `b65e57af9334` |
| `arena/m16-pr189-repair` | 9 | Y | `87744dda90c7` |
| `arena/morpheus-3dgs-cranial-rig` | 3 | N | `c3aa7c85e4b6` |
| `arena/nagar-phase1-hyper-compiler` | 12 | Y | `deab2b3ea024` |
| `arena/skills-suite` | 24 | Y | `5a228ea9a114` |
| `audit/pr-162-7d7b225e-10329053839958200777` | 48 | Y | `5a228ea9a114` |
| `feat/analysis-perception-pack` | 33 | Y | `9145c5f287e1` |
| `feat/nagar-p0-nel-semantic-time-causal-memory` | 19 | Y | `cd7e2e65e366` |
| `openhands/w11x-phase2-forensic-triage-gum-harvest` | 44 | Y | `b8dee44c5f43` |
| `overnight/nagar-20261004` | 45 | Y | `6e41123b40f1` |
| `task221-canonical-substrate-5549960537942764936` | 8 | Y | `e5b326b2eaf6` |
| `trae/agent-CCO4Fr` | 17 | Y | `cf8b7f665d8d` |

## Phase 2 — the remaining valuable branches

Same protocol, lower value/risk or `REVIEW_FIRST` in the Ledger. They stay tracked here so the 136-branch commitment is complete.

### Omni recovery (old#316) (1 branch, 2 conflict paths)

| Branch | Files | Tests | Merge-base |
|---|---:|---|---|
| `openhands/omni-recovery-integration-20261105` | 1 | N | `fa30f72caefc` |

### Debt watchdog (old#296) (1 branch, 0 conflict paths)

| Branch | Files | Tests | Merge-base |
|---|---:|---|---|
| `automation/debt-watchdog` | 11 | N | `d52a2434150d` |

### Maintenance / resilience (2 branches, 9 conflict paths)

| Branch | Files | Tests | Merge-base |
|---|---:|---|---|
| `arena/01a0dc0c-nexus-ai-agent` | 4 | Y | `2351f099e2f7` |
| `arena/01a10ce4-nexus-ai-agent` | 3 | Y | `5a228ea9a114` |

### Observability (general) (5 branches, 175 conflict paths)

| Branch | Files | Tests | Merge-base |
|---|---:|---|---|
| `arena/01a0cb4d-nexus-ai-agent` | 12 | N | `192b227ae3d8` |
| `arena/01a0e4f6-nexus-ai-agent` | 43 | Y | `e5b326b2eaf6` |
| `arena/01a0e907-nexus-ai-agent` | 20 | Y | `e5b326b2eaf6` |
| `arena/26f7d958-nexus-ai-agent` | 311 | Y | `da78666c8112` |
| `arena/task-274-langsmith-tracing` | 15 | Y | `71448c37a596` |

### Other substantive (45 branches, 45 conflict paths)

| Branch | Files | Tests | Merge-base |
|---|---:|---|---|
| `arena/01a0c625-nexus-ai-agent` | 2 | N | `b422512911fd` |
| `arena/01a0d467-nexus-ai-agent` | 20 | Y | `035a896dd2ed` |
| `arena/01a0d6df-nexus-ai-agent` | 2 | N | `52ab7e8fcf00` |
| `arena/01a0d7e3-nexus-ai-agent` | 6 | Y | `cf8b7f665d8d` |
| `arena/01a0d8d1-nexus-ai-agent` | 43 | Y | `cf8b7f665d8d` |
| `arena/01a0da12-nexus-ai-agent` | 4 | Y | `2351f099e2f7` |
| `arena/01a0da13-nexus-ai-agent` | 4 | Y | `d52a2434150d` |
| `arena/01a0da15-nexus-ai-agent` | 15 | Y | `2351f099e2f7` |
| `arena/01a0da85-nexus-ai-agent` | 7 | Y | `2351f099e2f7` |
| `arena/01a0e356-nexus-ai-agent` | 16 | Y | `cd79bfe3b8e4` |
| `arena/01a0e4f5-nexus-ai-agent` | 14 | Y | `6122c9bfa99d` |
| `arena/01a0e9a1-nexus-ai-agent` | 20 | Y | `e5b326b2eaf6` |
| `arena/01a0eade-nexus-ai-agent` | 11 | Y | `cf8b7f665d8d` |
| `arena/01a1052c-nexus-ai-agent` | 15 | Y | `e5b326b2eaf6` |
| `arena/01a10ba1-nexus-ai-agent` | 24 | Y | `5a228ea9a114` |
| `arena/01a10ccd-nexus-ai-agent` | 2 | N | `5a228ea9a114` |
| `arena/01a10d52-nexus-ai-agent` | 5 | Y | `5a228ea9a114` |
| `arena/461a9521-nexus-ai-agent` | 3 | Y | `da78666c8112` |
| `arena/aa451c49-nexus-ai-agent` | 52 | Y | `cf8b7f665d8d` |
| `arena/adr-0008-successor-main` | 3 | Y | `8de0edd7d6bd` |
| `arena/c5efc6a3-nexus-ai-agent` | 30 | Y | `6b94f3d244a4` |
| `arena/c888ae0d-nexus-ai-agent` | 7 | Y | `cf8b7f665d8d` |
| `arena/cognition-boundary-gate-b` | 9 | N | `e5b326b2eaf6` |
| `arena/cognition-boundary-gate-b-r1` | 12 | Y | `e5b326b2eaf6` |
| `arena/d35f5df7-nexus-ai-agent` | 3 | N | `5ed6d4e10be5` |
| `arena/forensic-lockstep-post162` | 2 | N | `8de0edd7d6bd` |
| `arena/forensic-mainline-20261006` | 7 | Y | `5a228ea9a114` |
| `arena/linux-python-foundation-20261008` | 15 | Y | `48f280c5a1f1` |
| `arena/m16-board-reconciliation` | 2 | N | `a28479adf2fd` |
| `arena/m17-open-pr-repair` | 3 | N | `87744dda90c7` |
| `arena/nagar-causal-memory-director-impl-20261029-2208` | 13 | Y | `ecb073129a4f` |
| `arena/nagar-delta-dialogue-vs1` | 20 | Y | `5fe9451228ad` |
| `arena/nexus-night-task261-request-queue-doc` | 4 | Y | `cf8b7f665d8d` |
| `arena/omni-live-closeout-20261104` | 6 | N | `b63a22a86dd3` |
| `arena/omni-live-closeout-release` | 2 | N | `6e6f7e11116f` |
| `arena/shell-p0-failclosed` | 2 | Y | `8de0edd7d6bd` |
| `arena/stop-b-video-edit-410` | 2 | Y | `8de0edd7d6bd` |
| `base44/rescue/base44-setup-64859e65-03267b9` | 4 | N | `acdbcb7c0d02` |
| `circleci-project-setup` | 1 | N | `48aae28a4ef4` |
| `jules-9365954277398354280-a037ccfb` | 4 | Y | `d52a2434150d` |
| `nagar-jcs-rfc8785-foundation-01` | 10 | Y | `5fe9451228ad` |
| `openhands/pr-backlog-convergence-2026-11-27` | 23 | N | `54073d1f4fde` |
| `palette-ux-language-agent-callbacks-3810091352756636228` | 4 | Y | `cf16beaac811` |
| `safe-campaign-worktree` | 3 | N | `4c4590c8ad75` |
| `trae/agent-Ig0p0A` | 4 | N | `cf8b7f665d8d` |

### Docs / contracts (4 branches, 2 conflict paths)

| Branch | Files | Tests | Merge-base |
|---|---:|---|---|
| `arena/01a0d547-nexus-ai-agent` | 1 | N | `566207c6c4fa` |
| `arena/01a0da61-nexus-ai-agent` | 1 | N | `2351f099e2f7` |
| `arena/f6713d82-nexus-ai-agent` | 4 | N | `04469ed0f46f` |
| `openhands/nagar-one-process-artifacts-20261107` | 3 | N | `6838c54378d2` |

### Tests only (3 branches, 0 conflict paths)

| Branch | Files | Tests | Merge-base |
|---|---:|---|---|
| `arena/aram-conversationstore-contract-lock-20261011` | 1 | Y | `eb654fb2afff` |
| `arena/claude-5-5-closure-20261012` | 0 | N | `cf8b7f665d8d` |
| `arena/manus-task-181-service-grants-20261009` | 1 | Y | `c01cbdc1b2ed` |

### Execution / job lifecycle (6 branches, 16 conflict paths)

| Branch | Files | Tests | Merge-base |
|---|---:|---|---|
| `arena/01a0e432-nexus-ai-agent` | 14 | Y | `e5b326b2eaf6` |
| `arena/01a0e442-nexus-ai-agent` | 14 | Y | `e5b326b2eaf6` |
| `arena/01a0e490-nexus-ai-agent` | 3 | Y | `e5b326b2eaf6` |
| `arena/01a1087f-nexus-ai-agent` | 17 | Y | `e5b326b2eaf6` |
| `arena/m16-pr218-extract` | 2 | Y | `87744dda90c7` |
| `integrations/hatchet-execution-fabric` | 18 | Y | `48f280c5a1f1` |

### Security / access (13 branches, 231 conflict paths)

| Branch | Files | Tests | Merge-base |
|---|---:|---|---|
| `arena/01a0fe18-nexus-ai-agent` | 51 | Y | `e5b326b2eaf6` |
| `arena/01a10329-nexus-ai-agent` | 100 | Y | `e5b326b2eaf6` |
| `arena/01a103a6-nexus-ai-agent` | 164 | Y | `e5b326b2eaf6` |
| `arena/337c3bc1-nexus-ai-agent` | 64 | Y | `5ed6d4e10be5` |
| `arena/51c1a4a5-nexus-ai-agent` | 29 | Y | `403cf8346005` |
| `arena/ad22cc3c-nexus-ai-agent` | 148 | Y | `c174523f7b89` |
| `arena/claude-5-5-sqlite-init-serialize-20261012` | 43 | Y | `6b398565cc1c` |
| `arena/da6837a6-nexus-ai-agent` | 73 | Y | `5ed6d4e10be5` |
| `arena/nagar-asset-library-v1` | 43 | Y | `df3c9d16635d` |
| `arena/nexus-superagent-asset-recovery-20261013` | 35 | Y | `df3c9d16635d` |
| `arena/superagent-asset-hardening-20261013` | 42 | Y | `df3c9d16635d` |
| `jules-10569602312876481380-6fb646e8` | 51 | Y | `e5b326b2eaf6` |
| `jules-17280586122182824375-a980d7f3` | 51 | Y | `e5b326b2eaf6` |

### Stateful / storage (7 branches, 82 conflict paths)

| Branch | Files | Tests | Merge-base |
|---|---:|---|---|
| `arena/01a0c3aa-nexus-ai-agent` | 40 | Y | `48f280c5a1f1` |
| `arena/01a0d9f4-nexus-ai-agent` | 10 | Y | `2351f099e2f7` |
| `arena/01a0e6ca-nexus-ai-agent` | 19 | Y | `e5b326b2eaf6` |
| `arena/01a0e742-nexus-ai-agent` | 41 | Y | `e5b326b2eaf6` |
| `arena/795e6ca2-nexus-ai-agent` | 44 | Y | `cf234567d6c9` |
| `fix/remediate-utcnow-deprecations-4176170507876428553` | 15 | Y | `6e41123b40f1` |
| `nagar/connect-foundation-20261111` | 19 | Y | `c3aa7c85e4b6` |

## Reproducibility

The grouping above is not hand-typed. It is the Ledger's own `feature_for` rule applied to each branch's `git diff --name-only <merge-base> <tip>`, with the Ledger's explicit overrides. Reproduce with:

```bash
git fetch origin '+refs/heads/*:refs/remotes/origin/*'
# for each UNIQUE_VALUABLE row in the Ledger:
git merge-base origin/main <branch>
git diff --name-only --no-renames <merge-base> <branch>
# then apply feature_for() from scripts/nagar_integration_audit.py (PR #6)
```

## Owner decisions

- [ ] Accept the 10-wave order as the recovery sequence?
- [ ] Keep the Phase 2 catalogue in scope after the 10 waves?
- [ ] Accept Wave 1's deferral of the duplicate inbox DFA?
- [ ] Authorize each wave's PR independently (no batch merge)?

