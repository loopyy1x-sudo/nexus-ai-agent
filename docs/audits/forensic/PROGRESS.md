# Forensic repair tracker — PR #29 federation (handoff)

**Branch:** `trae/forensic-29-repair` · based on `main` `5e9f031c4256f4912cbf0bd847165d018ba8e5c0`
**Purpose:** a resumable, single-source-of-truth tracker so a *different* agent can pick this up
without re-deriving the audit. Read `2026-12-16-pr29-federation-baseline.md` first; it holds the
evidence. This file holds the live state and the exact next steps.

## How to resume (5 minutes)

```bash
git fetch origin main
git checkout -b trae/forensic-29-repair-cont origin/main
python scripts/agent_board.py show            # check leases before touching files
# minimal test venv (all deps are declared in pyproject.toml):
python -m venv .venv && . .venv/bin/activate
pip install cryptography "rfc8785==0.1.4" pillow "av>=14,<19" fastapi python-multipart pytest pytest-asyncio
PYTHONPATH=src python -m nexus_ai_agent.nagar --check        # expect: TRUTH GATE: GREEN
PYTHONPATH=src python -m nexus_ai_agent.nagar --federation   # expect: FEDERATION GATE: GREEN
```

## State of the slices

| Slice | Scope | Status | Evidence |
|---|---|---|---|
| S0 | Baseline forensic audit + handoff | **done (this PR)** | `2026-12-16-pr29-federation-baseline.md` §9 |
| S1 | Offload the inline pipeline call + cancellation-safe lifecycle | **original offload superseded by the authorized continuation** | see historical S1 and continuation addendum below |
| S2 | Convert the diagnostic to a canonical queued job/publication API | **NOT AUTHORIZED in this continuation; deferred** | no production queue or publisher is introduced |
| S3 | Re-audit PR #29's `engine_contracts`/`engine_operations`/`engine_execute` **after** #29 merges | **blocked on PR #29** | baseline §5, §10 |

## S1 — original PR #30 change (historical; superseded on the continuation)

- `src/nexus_ai_agent/api/studio_federation.py`: the original PR's blocking call
  `run_golden_media_pipeline_v1(...)` inside `async def execute_golden_pipeline` is now awaited via
  `asyncio.to_thread(...)`, matching the queue handler `federation_golden_pipeline_job`. Response
  shape, status codes and error mapping are **unchanged**.
- `tests/unit/api/test_studio_federation_inline_offload.py`: regression test asserting the pipeline
  executes on a worker thread, not the event-loop thread.

## S2 — queue/publication conversion proposal (deferred, not part of this continuation)

The following canonical queued path was an audit proposal, not shipped capability and not authorized
by this continuation. Any future owner-approved mission must re-evaluate its authority and API
contract before implementing it. This branch intentionally keeps the route a synthetic diagnostic.

Historical proposal (not an implementation plan for the current task):

```text
POST /execute-golden-pipeline -> validate/auth/tenant -> enqueue(creative.federation.golden_pipeline.params)
   -> 202 {job_id, status_url} -> worker claim/lease -> handler runs run_golden_media_pipeline_v1
   -> durable signed bundle (artifact publication) -> GET status -> verdict/digests
```

Checklist:

1. Add a job handler that runs `run_golden_media_pipeline_v1` with
   `project_id/tenant_id/base_revision_id/target_loudness_lufs/frame_count` (the existing
   `federation_golden_pipeline` handler runs the *self-check*, which is a different execution — do not
   overload it blindly).
2. Register an artifact publication for the signed bundle (mirror
   `build_creative_render_publication` in `creative/render_jobs.py`).
3. Repoint `execute_golden_pipeline` to `get_creative_registry().queue` and return `202 + job_id`.
4. Update the tests that assume a synchronous 200 (`tests/unit/test_nagar_federation_surface.py`
   `test_studio_golden_pipeline_executes_and_seals`, and the error-mapping tests in
   `tests/unit/api/test_studio_federation_validation_branches.py`).
5. Add the end-to-end proof: `API → enqueue → worker → handler → durable result → status`.
6. **Coordinate with PR #29** — it also edits `studio_federation.py`, `worker.py`,
   `in_process_job_queue.py`. Land S2 only after #29 merges, or rebase-on-it, to avoid a same-file
   collision. Run `python scripts/agent_board.py check --files … --branch <you>` before pushing.

Boundary & rollback for S2: additive (new handler + router return shape); revert = restore the sync
handler and drop the new job type. No data migration.

## Guardrails for the next agent

- Do **not** edit `.agents/board.json` or `AGENTS.md` unless claiming/releasing per the board rules.
- Any change outside `EVIDENCE_ONLY_PATHS` invalidates the latest Wave 9 benchmark artifact
  (`tests/architecture/test_wave9_benchmark_evidence.py`). Run `make truth-check` before pushing.
- Numbers in any doc must be reproducible from the tree (baseline §9 is the template).
- Do not mark S2/PR-#29 capabilities "complete"/"L4"/"production-ready" without an executable test.

## Open questions / unverified

- Whether the intended production path for the Studio is in-request execution **by design** (a demo
  surface) or the queue. No ADR found asserting either — treat the inline path as a defect until an
  ADR says otherwise.
- Full `make lint`/`make types`/`make test` never run in the audit sandbox (heavy deps, no mypy). The
  next agent must run them on the real toolchain before merge.

## Authorized continuation — 2026-12-16

This continuation carries the original PR #30 audit commit as an actual merge parent on
`arena/c361e00c-nexus-ai-agent`, based on the verified `main` snapshot `8cedb6992a37`;
it does not push to or rewrite `trae/forensic-29-repair`. The initial S1 `asyncio.to_thread`
change is retained as history, then replaced on this continuation by one lifespan-owned,
fail-fast bounded executor shared by POST execution and GET status. The worker creates and
cleans its own throwaway workspace; cancellation retains admission until true worker completion.
Shutdown closes admission, waits for the configured grace, and reports but never claims to kill
remaining Python threads. Success response/status schema remain compatible.

**Scope boundary:** S2's suggested `enqueue → 202 → durable publication` conversion is not
implemented by this continuation. The authorized contract is still a synthetic diagnostic, not a
production user-media path. No second queue, tenant or approval authority, publisher, durable asset,
or invented status URL is added. `X-NEXUS-Tenant`/body equality remains only a consistency check;
`self_check_keyring()` uses reproducible public self-check material, not user approval or a
production signing key; output digests do not establish durable publication.

**R6 independent Wave 9 reproduction.** At the actual open PR #30 head
`2eece394c485b90db751a94a1b44ff30ad429c79`, detached read-only reproduction of
`PYTHONPATH=src python -m pytest -q tests/architecture/test_wave9_benchmark_evidence.py`
returned **9 passed, 1 failed**. The single failure is
`test_committed_artifacts_are_clean_tiered_and_head_bound`: the chain beginning at
`wave9_real_media_slice_07254ab8e03a.json` never reaches head-bound evidence at PR #30's head.
The checked chain is `07254ab8e03a → 237390ecded4 → e44fb40c6fce → 75eee324cd9c →
7671b9874171`; `7671b9874171` is an ancestor of current main but not of PR #30's head.
The failure is correct provenance enforcement; no test or artifact was weakened. The
continuation then ran the canonical generator on the clean code commit
`4d3d7194489194bd43ad7c27f29dacd49185e7c5` with
`PATH="$PWD/.venv/bin:$PATH" PYTHONPATH=src python scripts/benchmark_wave9_real_media_slice.py --require-clean`.
It wrote `wave9_real_media_slice_4d3d71944891.{json,md}` with `git.dirty=false`, 3 trials, two
`REAL_MEDIA_FILE` rows (decode/trim/encode/verify median 0.131388 s; full vertical slice median
0.305843 s) and two `SYNTHETIC` rows (portrait median 0.205501 s; scene median 0.315686 s).
This is single-host diagnostic benchmark evidence, explicitly not production or L4 evidence. The
prior terminal `7671b9874171` artifact now points to `4d3d7194489194bd43ad7c27f29dacd49185e7c5`,
and the new pair is indexed in `docs/README.md`.

A later Wave 9 architecture rerun at continuation head `af767ce772d2bb6e05cd1a8403de9e5f86ea7e00`
correctly failed because the intervening `docs/DECISION_LOG.md` change is not classified as
evidence-only by the architecture policy. To preserve that strict policy, the canonical clean
benchmark was run again at that head: `wave9_real_media_slice_af767ce772d2.{json,md}` records new
genuine N=3 measurements. The `4d3d7194` artifact now supersedes to `af767ce7`; all earlier links
remain intact. Final validation must be rerun after committing these evidence-only changes.

The old-head detached reproduction independently found the original PR #30 failure; the current
branch was never switched. Full CI and repository-wide quality gates remain separate evidence
classes.
