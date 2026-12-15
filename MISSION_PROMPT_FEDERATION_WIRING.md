# MISSION — FEDERATION WIRING: CLOSE THE 8×LAYER TRUTH MATRIX IN ONE REVIEWABLE PR

> **Read this whole file before doing anything. It is the authoritative mission brief.**
> Every fact marked **[VERIFIED]** was confirmed against the live repository at the timestamps below.
> Every fact marked **[RE-VERIFY]** MUST be re-checked by you before you rely on it — the tree moves.
> Do not trust any SHA, line number, PR number, or "current state" in this document; treat it as a
> *hypothesis* to be falsified, then proceed from the tree you observe.

---

## 0. GROUND TRUTH (verified at brief-writing time — 2026-12-16, Asia/Shanghai)

| Fact | Status | Evidence / how to re-verify |
|---|---|---|
| Repository | **[VERIFIED]** | `loopyy1x-sudo/nexus-ai-agent` |
| `origin/main` HEAD | **[VERIFIED]** | `bb4a329a70726daa25a298f34f79bb7fb87e8e5c` — `git ls-remote origin main` |
| PR #26 (odd-leaf Merkle promote fix) | **[VERIFIED] MERGED** | merge commit is the current `main` HEAD; **do not re-open or re-litigate it** |
| PR #25 | **[VERIFIED] MERGED** | ancestor of `main` |
| PR #27 (the ONLY other open PR) | **[VERIFIED] OPEN** | head `arena/213a8da6-nexus-ai-agent`, base `main`, `changed_files=18`, `mergeable_state=blocked`, head_sha `75eee324cd9c188feb1a29e027defbb49654b5e2`, merge_commit `1352f0a5…` |
| `reports/` directory | **[VERIFIED] does NOT exist yet** | `ls reports` → "No such file or directory". You must create `reports/wiring/`. |
| Reference Merkle core | **[VERIFIED]** | `src/nexus_ai_agent/creative/federation/contracts.py:704` `def rfc6962_merkle_root(leaves: Sequence[bytes]) -> str` (docstring: "RFC 6962 domain-separated Merkle root (`0x00` leaf, `0x01` interior)") |
| CommandBus | **[VERIFIED] EXISTS** | `src/nexus_ai_agent/creative/studio/bus.py:1011` `class CommandBus`; `def dispatch` at `:1115`; consumed by `src/nexus_ai_agent/creative/spine/execution.py` (`CreativeExecutionSpine` — "the one Nagar write path") |

### 0.1 THE ONE LINE ABOUT PR #27 (the owner asked for this explicitly)

> **#27 rewrites `src/nexus_ai_agent/provenance/{outbox,reconcile,stage2b_closure}.py`, the
> `tests/provenance/*` suites, `scripts/run_w0_w3_l4_closure_mutations.py`, the **Wave-9 benchmark
> evidence chain** (`docs/audits/benchmarks/wave9_real_media_slice_*`), `docs/README.md` and
> `.agents/board.json`. It does NOT touch `src/nexus_ai_agent/creative/federation/*`,
> `creative/composition/verifier.py`, `creative/studio/bus.py`, or any `api/studio_*.py`.**
>
> **Conclusion: Slice A (one Merkle core) does NOT need to wait for #27.** The federation/Merkle core
> is disjoint from #27's zone. BUT the **Wave-9 evidence chain and `docs/README.md` ARE #27's zone** —
> treat them as read-only and coordinate before touching them (see §2).**

### 0.2 KNOWN-FALSE CLAIMS — DO NOT REPEAT THESE

These were asserted in an earlier Phase-0 draft and are **wrong**; carrying them forward corrupts your matrix:

- ✗ "`HEAD = 856a0de`" → **false**; `main = bb4a329a` and it is 26+ commits ahead.
- ✗ "PR #26 is open with merge-gate failing" → **false**; PR #26 is **merged**, gate green.
- ✗ "`federation/contracts.py`" → the path is `creative/federation/contracts.py`.
- ✗ "2,429 tree entries" → the real count is ~2,239 (recount yourself: `git ls-files | wc -l`).
- ✗ "VERITAS L1→L2→L3" as code identifiers → **do not invent these names**. The real tier identifiers
  live in `src/nexus_ai_agent/creative/federation/master_verifier.py` (Integrity / Semantic / Physical).
  Read them from the code; never rename them in the matrix.

---

## 1. IDENTITY, BRANCH, AND COORDINATION (do this first, in this order)

1. `git fetch --prune` and record the live `git ls-remote origin main`. **Re-verify #27**:
   `gh pr view 27 --json number,title,state,headRefName,baseRefName,files,mergeStateStatus,statusCheckRollup`
   and `gh pr diff 27 --name-only`. If #27's file list has grown into `creative/federation/*` or
   `creative/composition/*`, **stop and re-read §0.1** before proceeding.
2. **Identity is your branch name, not a letter.** Check `git ls-remote origin "arena/*"` and the open
   PRs. State your identity as your branch.
3. Create branch `federation/wire-all-engines` from the **live `main` HEAD**.
   *If the platform forbids branch creation, work on the current branch and say so explicitly in the PR
   body — never skip this silently.*
4. **Claim before you code** (AGENTS.md rule 1): `python scripts/agent_board.py show` →
   `python scripts/agent_board.py next --branch <your-branch>` →
   `python scripts/agent_board.py claim <task> --branch <your-branch>`. **Commit and push the board
   change immediately** (an unpushed claim does not exist). Before every push:
   `python scripts/agent_board.py check --files <changed,files> --branch <you>` — exit `0` is the only
   pass; exit `1` = proven overlap (do not push); exit `2` = a source was unreadable (NOT a pass; retry).
5. Write **`reports/wiring/COORDINATION.md`**: #27's touched files, your planned touched files, their
   intersection, and a UTC timestamp. Re-check #27 before every slice and before opening the PR.

### File-ownership rules
- **Files in #27's list are READ-ONLY.** Do not edit `provenance/*`, `tests/provenance/*`,
  `scripts/run_w0_w3_l4_closure_mutations.py`, any `docs/audits/benchmarks/wave9_real_media_slice_*`,
  or `docs/README.md` without coordinating in the board note and documenting it in the PR as a known overlap.
- **Prefer NEW files / new modules / extension points** (registration functions, new routers, new test
  files) over editing shared hot files.
- **Shared hot files** (`ci.yml`, `OPERATION_TRUTH.json`, `README.md`, `pyproject.toml`,
  `api/studio_web.py`, `creative/federation/adapters.py`, registries, `docs/README.md`, and the
  **Wave-9 evidence artifacts**): minimize edits; keep each hunk small and append in clearly delimited
  sections. **`OPERATION_TRUTH.json` is regenerated by the tool — never hand-merge-resolve it.**
- If a slice unavoidably overlaps #27: do all non-overlapping slices first, defer the overlap to last,
  make the minimal *additive* change, and document it. **Never overwrite #27's semantics.** Resolve any
  rebase conflict by understanding both intents, never by "take mine".
- After #27 merges: `git fetch`, rebase your branch onto `main` (no force-push of shared history; if the
  branch is already pushed, merge `main` in), regenerate `OPERATION_TRUTH`, re-run the affected chunks.
- **Never block waiting on #27.** Continue with independent slices.

---

## 2. PHASE 0 — ALIGN AND RE-BASELINE (read-only; output `reports/wiring/00_rebaseline.md`)

1. Record: live `main` SHA, the merge SHA of #26, your branch, and `git status` cleanliness.
2. **Environment.** Try to install `ffmpeg` + `ffprobe` (apt or equivalent). If it fails, record exactly
   why and mark every dependent test **"UNVERIFIED_ON_THIS_HARDWARE"**.
   Known constraints: **~3.8 GiB RAM, 2 cores, near-full disk, a very large pytest tmp dir.** Therefore:
   - Run tests **ONLY chunked** via `scripts/ci_parity.py`. **Never run an unchunked full pytest.**
   - Clean `/tmp/pytest-of-*` between chunks (`rm -rf /tmp/pytest-of-*`) to stay under the disk budget.
   - `ci_parity.py` refuses to run when free disk is below budget — free space, don't bypass the guard.
3. **Mutation isolation (P0 hygiene bug).** `tests/mutation/test_w11x_mutations.py` rewrites files under
   `src/` in place and restores them **only in a `finally` in the same process**. A killed process left
   `src/nexus_ai_agent/creative/verification/{adapters,uncertainty_gum}.py` corrupted (mid-identifier
   truncation). **[VERIFIED as the most likely cause — reproduce it, don't assume it.]**
   - Reproduce on a **worktree or copy** (prove or refute the hypothesis).
   - **Refactor** the mutation tests to operate **only on a temp copy**; never touch real `src/`.
   - Add a **guard test** asserting `git diff --quiet -- src/` (and a clean `git status`) after the
     mutation suite completes.
4. **New baseline.** Full `ci_parity.py` on the new HEAD. Record passed/failed/error/skipped.
   Classify **every** failure by real root cause. "All ffmpeg" is acceptable **only** after a rerun with
   ffmpeg+ffprobe installed.
5. **Known flake (P1).** `test_federation_golden_pipeline_queue::…verified_verdict` failed in its chunk
   (`FAILED_TERMINAL`) but passed 3× in isolation. Find the **root cause** (test order, shared
   state/singletons, seed, async race, undrained queue) and **fix it**. Reproduce **before and after**
   with the **identical chunk order**. Accept "flaky" only with evidence.
6. Timestamps: record the UTC time for every PR/CI status you quote.

---

## 3. PHASE 1 — TRUTH MATRIX FROM CODE (output `reports/wiring/01_matrix.md` + `docs/adr/NNNN-*.md`)

Engines: **AETHEL, TITAN, ATLAS, MORPHEUS, CHRONOS, OMEGA, VERITAS, PROMETHEUS.**
Earlier findings: **HYPERION** has a port but is not in this list; **AETHEL/TITAN/PROMETHEUS have no port**
in `src/nexus_ai_agent/creative/engine_ports.py`. **Decide HYPERION in/out of scope with an ADR.**

For each engine, extract **from code, with `path:line`**, the state (present / partial / missing) of:
Port/Protocol · Adapter · Registry/Portfolio · DAG node · CommandBus command · Studio API endpoint ·
Web/PWA surface · Bot · CLI · persistence (only what exists today) · tests · `OPERATION_TRUTH` entry · docs.

**CommandBus question is already answered:** it **exists** at `creative/studio/bus.py:1011`. **Extend it**
(register typed per-engine commands). **Do NOT create a parallel bus subsystem** without a justifying ADR.

**VERITAS layers:** read the real identifiers from `creative/federation/master_verifier.py`
(Integrity / Semantic / Physical). **Never invent names** and never relabel them as "L1/L2/L3" in code.

**Merkle:** the reference is `creative/federation/contracts.py:704 rfc6962_merkle_root`. Verified copies
(**enumerate all with grep before writing the ADR — there are more than these five**):
- `creative/studio_workbench/workbench_orchestrator.py:541 rfc6962_merkle_root`
- `creative/composition/verifier.py:233 _merkle_root` (already patched by #26 for promote-odd)
- `creative/atlas/holographic_equation_vault.py:367 _merkle_root`
- `creative/morpheus/morpheus_real_media_spine.py:316 compute_rfc6962_merkle_root` (recursive midpoint-split
  — structurally different; a genuine twin variant, not a trivial copy)

Note the existing twin test `tests/unit/creative/federation/test_numeric_twins.py` already asserts the
federation ↔ workbench copies agree — reuse/extend it as the golden-vector harness.

ADRs must state: **context, options, decision, consequences** — and go to `docs/architecture/adr/` for
**documentation/board-layer** decisions, or `docs/DECISION_LOG.md` for **system-behavior** decisions.

---

## 4. PHASE 2 — IMPLEMENTATION (one PR; each slice its own commit, green tests, a `reports/wiring/PROGRESS.md` entry)

Each slice: independent, informative commit message, green tests, and a `PROGRESS.md` row
(`slice | SHA | remaining work`). Keep `PROGRESS.md` current so the work survives a session cut.

- **A — One Merkle core.** `creative/federation/contracts.py:704 rfc6962_merkle_root` is the single
  reference. **Delegate** the copies to it. Prove with **golden vectors** that existing digests did **not
  silently change**; any unavoidable change is **versioned and documented**. **(Does NOT wait on #27.)**
- **B — Missing ports + a uniform Port/Adapter contract**, enforced by a **shared contract test** across
  all engines.
- **C — CommandBus per engine:** typed, **idempotent** commands with **correlation id**, input
  validation, explicit error mapping. **No circular dependencies.**
- **D — DAG & orchestration:** node/edge per engine in `creative/federation/dag_compiler.py`, topological
  order, **stable `dag_digest`**, per-node verdict recorded.
- **E — Persistence:** use **only the existing mechanism**. If run/verdict/passport/`merkle_root` records
  need durable storage, extend it **via ADR** with idempotency keys, tested migrations, and backward
  compatibility. **Do not add a new ORM/tool without an ADR.**
- **F — Studio API:** status & run endpoints per engine and per pipeline — authz, size limits,
  path-traversal-safe file handling, rate limiting, standard error responses, job **state machine**,
  polling/SSE. **OpenAPI must match the code** (add a test that checks this).
- **G — Web app / PWA** (`/studio/` and `/studio/app`): federation console with run start, DAG view,
  per-engine status, verdict/passport/`merkle_root`, upload/download, loading/error/empty states,
  **Persian + RTL**, accessibility (keyboard, labels, contrast), a **service worker that never caches
  authenticated or sensitive responses**, documented offline behavior. Use existing E2E tooling if
  present; otherwise decide by ADR.
- **H — Bot & CLI:** per-engine commands that **delegate to CommandBus** with **no duplicated logic**.
- **I — Tests:** unit + contract + integration + a **"wiring matrix" test that FAILS if any engine lacks
  any required layer** (regression guard). New mutation tests run **only in isolated mode**.
- **J — Security review:** input validation, injection, SSRF, CSRF on web surfaces, error disclosure,
  secret handling. Record findings in the report and **fix them**.
- **K — README & docs:** update `README.md` (capabilities, honest status, quickstart, architecture,
  run/troubleshoot, PWA usage, and an explicit **"what is NOT verified on which hardware"** section).
  Update docs and CHANGELOG/VERSION per project convention. **Coordinate with #27 on `README.md`/**
  **`docs/README.md`** — both are in its zone.

---

## 5. MERGE-READINESS CHECKLIST (every item needs evidence in the PR body)

1. **Correctness:** requirements traced to tests; edge cases; failure modes.
2. **Backward compatibility:** public APIs, digests, CLI flags, bot commands, stored data. Document any
   breaking change; bump versions properly. **Wave-9 evidence is head-bound** — any change outside
   `EVIDENCE_ONLY_PATHS` invalidates the latest
   `docs/audits/benchmarks/wave9_real_media_slice_*.json` (run
   `python scripts/benchmark_wave9_real_media_slice.py` at the new head, rebind `superseded_by`, commit as
   evidence-only). **This zone belongs to #27 — coordinate.**
3. **Safe rollout:** new surfaces behind a flag or capability gate where risky, safe default; the system
   must start and behave **unchanged** with the flag off.
4. **Rollback plan:** a single-revert path, with data/migration implications stated.
5. **Security:** authz on every new endpoint, rate limiting, upload validation, **no secrets in
   code/tests/reports**, dependency audit for anything newly added.
6. **Performance/resources:** no import-time heavy work, bounded memory/queue sizes, timeouts on every
   external/engine call, behavior under the **3.8 GiB / 2-core** constraint, no unbounded growth in tmp dirs.
7. **Observability without noise:** structured logger for errors and audit events only, correlation ids
   across layers, no debug leftovers. Verify with grep for `print(` and debug statements in the diff.
8. **Concurrency & idempotency:** re-running a command with the same idempotency key is safe; no shared
   mutable global state (a likely cause of the known P1 flake).
9. **Test quality:** no new skip/xfail, deterministic seeds, no order dependence (verify by running
   affected modules in shuffled/reversed order), **no test writing to `src/`**.
10. **Supply chain:** no new dependency without an ADR; respect `constraints/`; license check.
11. **CI:** all jobs and the merge-gate green, no relaxed gate. Report CI-time/disk delta.
12. **Truth-gate honesty:** `OPERATION_TRUTH` regenerated **by the tool**, levels only as evidenced,
    unverifiable-on-this-hardware items labeled as such.
13. **Docs:** README, ADRs, runbook, and an up-to-date ERD/architecture diagram **only if persistence changed**.
14. **Repo hygiene:** clean worktree, no stray files, no large binaries, conventional commits, no
    unrelated reformatting.
15. **Reviewability:** slices independently understandable; the PR description maps slices → commits.

---

## 6. QUALITY GATES (all must pass)

- `python -m nexus_ai_agent.nagar --check` ⇒ **GREEN** (after regenerating with the tool).
- Full **chunked** `scripts/ci_parity.py`: **zero new failures vs the Phase-0 baseline**; any remaining
  ffmpeg-related failures exist only if the environment truly lacks it, and are labeled.
- All linters/type checkers from `ci.yml` plus the merge-gate green in CI.
  (`make lint` = `ruff check . && ruff format --check .`; `make types` = `mypy src`; run
  `make truth-check` before pushing.)
- **New-line coverage ≥ 90%**; migration tests if persistence changed.
- Wiring-matrix test green. **Working tree clean.**

---

## 7. CONTINUITY AND STOPPING

- Keep `reports/wiring/PROGRESS.md` current so the work can resume after a session cut.
- **Stop and report ONLY for:** need for secrets/access beyond your authority; an architectural conflict
  an ADR cannot resolve; or risk of data loss. Otherwise **continue with documented best judgment.**

---

## 8. DELIVERY

- **One PR against `main`.** Description must include: summary; links to ADRs; **before/after matrix**,
  **before/after test numbers**; risks; rollback plan; the **`UNVERIFIED_ON_THIS_HARDWARE`** list; known
  overlaps with #27; open findings. Include **timestamps for any PR/CI status quoted**.
- **Wait for CI and fix every failure at its root cause.** Do **NOT** merge the PR yourself.
- Write `reports/wiring/99_final.md`.
- In chat, reply with a summary of **at most 15 lines**.

---

## DEFINITION OF DONE

The 8×layer matrix is complete and guarded by a passing test; **one Merkle core**; UI/PWA/Bot/CLI all go
**through CommandBus**; `README` and docs are honest and current; `nagar` is **GREEN**; all CI is green;
**no collision with #27**; and **no claim in the PR lacks evidence**.
