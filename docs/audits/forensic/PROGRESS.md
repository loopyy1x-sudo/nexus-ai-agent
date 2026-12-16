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
| S1 | Offload the inline pipeline call (`asyncio.to_thread`) + regression test | **done (this PR)** | see "S1" below |
| S2 | Wire the parameterised golden pipeline through the canonical queue (`enqueue → 202 → status`) | **NOT STARTED — the real P0** | plan in baseline §8 |
| S3 | Re-audit PR #29's `engine_contracts`/`engine_operations`/`engine_execute` **after** #29 merges | **blocked on PR #29** | baseline §5, §10 |

## S1 — what changed (safe, contract-preserving)

- `src/nexus_ai_agent/api/studio_federation.py`: the blocking call
  `run_golden_media_pipeline_v1(...)` inside `async def execute_golden_pipeline` is now awaited via
  `asyncio.to_thread(...)`, matching the queue handler `federation_golden_pipeline_job`. Response
  shape, status codes and error mapping are **unchanged**.
- `tests/unit/api/test_studio_federation_inline_offload.py`: regression test asserting the pipeline
  executes on a worker thread, not the event-loop thread.

## S2 — the real P0 (next agent: start here)

Goal: replace inline execution with the canonical path:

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
