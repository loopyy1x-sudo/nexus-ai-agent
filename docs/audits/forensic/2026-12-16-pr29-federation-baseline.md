# Forensic audit baseline — PR #29 (NAGAR-8E) and the federation execution path

- **Date:** 2026-12-16
- **Branch identity:** `trae/forensic-29-repair`
- **Audited revision:** `main` = `5e9f031c4256f4912cbf0bd847165d018ba8e5c0`
- **Reference PR:** #29 (`NAGAR-8E: eight-engine canonical producer + production registry (G-02/G-03 closed)`),
  head `arena/b66f3795-nexus-ai-agent` @ `ad668550566f9226d616444e5b89821cea5f7909`, base `main`,
  `mergeable_state=blocked`, 34 changed files, **open and unmerged**.
- **Status of this document:** baseline + findings + bounded repair plan. It records what is *provable*
  from the tree and what is *not*. Nothing here is marked "complete", "production-ready" or "L4"
  unless a repeatable command proves it.

## 0. Honesty statement

This audit was produced in a minimal sandbox: a fresh `.venv` with only the light portion of the
declared dependency closure installed. `make test`, `make types` and the heavy `creative.*` suites
(torch / chromadb / llama-cpp / sentence-transformers) **were not run** and are recorded as
*unexecuted*, not as passing. Every command that *was* run, and its raw result, is in §9. Where the
directive's premises could not be reproduced, they are marked **rejected** or **unverified**.

## 1. Verified baseline

| Fact | Value | How verified |
|---|---|---|
| Repository | `loopyy1x-sudo/nexus-ai-agent` | `git remote -v` |
| `main` head | `5e9f031c4256f4912cbf0bd847165d018ba8e5c0` | `/commits/main` |
| `main` head message | `Merge pull request #28 from …/arena/213a8da6-nexus-ai-agent` | `/commits/main` |
| Open PRs | **only** #29 | `GET /pulls?state=open` |
| PR #29 head sha | `ad668550566f9226d616444e5b89821cea5f7909` (directive said `7671b987…` → **stale**) | `GET /pulls/29` |
| Local audited HEAD | `e960f35000bb5e3cb4208fa501496b1d7cd34863` = ancestor of `main`, 0 ahead / 2397 behind | `git rev-list --left-right --count HEAD...FETCH_HEAD` |
| Python | 3.14.8 in `.venv` (`requires-python >= 3.10`) | `python --version` |

The directive's reference SHA `7671b987417183946fa88f92b1e0ec3c99f5b68c` is **not** the current
PR #29 head; the branch has moved to `ad66855056`. Any claim that used `7671b987…` as the reference
is describing a superseded revision.

## 2. Truth projection — reproduced, GREEN, counts confirmed

Command: `PYTHONPATH=src .venv/bin/python -m nexus_ai_agent.nagar --check`

Observed: `TRUTH GATE: GREEN — projection and generated docs match the sources`.

`OPERATION_TRUTH.json` reconciliation (every directive number reproduced exactly):

| Metric | Value |
|---|---|
| `catalog_count` | 70 |
| `runtime_count` | 94 |
| `overlap_count` | 50 |
| `missing_count` | 20 |
| `runtime_only_count` | 44 |
| `universe_count` | 114 |
| `surface_count` | 15 |
| `suite_executed_count` | 85 |
| `declaration_parity` | declared 94 = registered 94 (no drift) |

- `missing_by_category` = {portrait: 10, scene: 10}; the 20 missing ids are catalogue-only
  (`portrait.*`, `scene.*`) — i.e. **declared but not runtime-registered**.
- `missing_set` is a name-by-name list (len 20), and `runtime_only` is category-tagged (len 44),
  so both are traceable, not a bare count.
- `contract_drift` carries only the canonical `ladder_vocabulary_fingerprints` note; there is **no
  unclassified drift**.
- `declaration_parity` is exact (94/94), so the *declared-vs-registered* axis is clean.
- `l4_unavailable_reason` = *"no repository source defines or measures a production-like level;
  recording L4 would be an unsourced claim"*. **L4 is not claimed anywhere in code.**

Caveat (non-deterministic field): the artifact's recorded `source_revision` is
`c5786e52242e88ab49ed621a489b8bfec033194c`, which is **older** than `main` `5e9f031c`. The gate is
nevertheless GREEN because the projection's deterministic fields are recomputed from the live
sources and match — `source_revision` is an explicitly non-deterministic field. The counts above are
therefore current, not stale.

**Verdict:** the truth projection is generated from real sources and verifies. It is **not** a
hand-edited artifact, and it does **not** overclaim reachability.

## 3. API / Studio execution trace — the P0 path

Canonical path the directive requires:

```text
API command -> validation/auth/policy -> enqueue -> canonical queue -> worker claim/lease
            -> CommandBus -> registered OperationSpec -> fleet/engine adapter
            -> durable result/artifact -> status/projection
```

What actually happens today in `src/nexus_ai_agent/api/studio_federation.py`:

| Line | Code | Meaning |
|---|---|---|
| 38 | `router = APIRouter(prefix="/api/studio/v2/federation", …, route_class=AuthFirstRoute)` | auth-first routing |
| 104-110 | `GET /status` → `run_federation_self_check()` | synchronous self-check in-request |
| 113-116 | `POST /execute-golden-pipeline` `async def` | **async signature** |
| 130-131 | `_parse_body` → `_require_tenant_scope` | validation + tenant policy (auth-first) |
| 132 | `workspace = Path(tempfile.mkdtemp(prefix="nef-studio-golden-"))` | throwaway workspace |
| 135-149 | `result = run_golden_media_pipeline_v1(...)` | **fully blocking call inside the `async` handler** |
| 159-160 | `finally: shutil.rmtree(workspace, ignore_errors=True)` | workspace deleted at request end |

**Confirmed P0 (event-loop starvation):** `execute_golden_pipeline` is declared `async` but calls the
synchronous, heavy `run_golden_media_pipeline_v1` **directly on the event-loop thread**. Its own
sibling caller already does the right thing — the queue handler
`federation_golden_pipeline_job` (`creative/federation/worker_adapter.py:78-82`) wraps its heavy call
in `asyncio.to_thread(...)`. The HTTP path does not. Reproduced by an integration test that actually
executes the pipeline (`tests/unit/test_nagar_federation_surface.py::test_studio_golden_pipeline_executes_and_seals`),
which passed in this sandbox (§9).

**Rejected hypothesis — "cleanup destroys a valid durable artifact":** for *this* endpoint the artifact
**is** the signed report (passport digest, DAG digest, merkle root, node digests), returned in the HTTP
response body before `shutil.rmtree` runs. No durable file artifact is expected to survive the request,
so the `rmtree` does not delete a durable output here. The real defect is *unbounded in-request
execution*, not artifact loss. (This does **not** clear `rmtree` for other endpoints; only this one was
traced.)

**Rejected hypothesis — "the HTTP path bypasses the canonical queue":** partially. There is a canonical
federation queue path (see §4), but it is a *different* execution (the self-check), so pointing this
endpoint at it would change semantics. The accurate statement is: *the endpoint performs inline
execution and there is no reachable queue path that carries the parameterised golden-pipeline run.*
See §7 RC-1/RC-2.

## 4. Queue / worker trace

- `worker.default_job_handlers()` (`src/nexus_ai_agent/worker.py:26-55`) registers:
  `storyboard_render`, `pdf_extract`, `story`, `slideshow_render`, `creative_render`,
  `creative.federation.golden_pipeline`.
- **`creative.federation.engine_execute` does NOT exist on `main`.** It is a PR #29 addition.
- `creative.federation.golden_pipeline` is registered end-to-end: handler
  `federation_golden_pipeline_job` (`worker_adapter.py:59`), independent verifier
  `federation_golden_pipeline_verifier` (`worker_adapter.py:89`), and queue wiring
  (`adapters/in_process_job_queue.py:521`).
- **Finding:** grep across `src/` shows **nothing enqueues `creative.federation.golden_pipeline`**.
  The canonical federation queue path is **implemented but unreachable** from any HTTP surface or
  caller — a dead capability. The HTTP endpoint (§3) does not use it.
- `creative_render` is the reference canonical lane that *is* reachable
  (`creative/render_jobs.py:664 build_job_bus`, `:751 _dispatch`, `:998 _canonical_execution`), so the
  queue itself is a working authority; the federation simply did not get wired to it.

## 5. Eight-engine matrix (scope separation is critical)

The directive lists eight engines: AETHEL, TITAN, ATLAS, MORPHEUS, CHRONOS, OMEGA, VERITAS, PROMETHEUS.

**Scope fact:** the engine *contract/operation* modules the directive names —
`creative/federation/engine_contracts.py` and `engine_operations.py` — **do not exist on `main`**.
They are additions in PR #29. So on `main` the auditable surface is the *federation registry*, not a
per-engine contract registry.

The federation self-check reports `registry:engines=15:operations=15` — **15** engines, not 8. The
"eight engines" framing is a PR #29 narrative, not a `main` fact.

Per-engine status on `main` (from `creative/federation/adapters.py`, `engine_ports.py`,
`engine_capabilities.py`):

| Engine | Adapter def | Engine port | CommandBus operation | Verdict on `main` |
|---|---|---|---|---|
| AETHEL | `adapters.py:457` | **missing** | — | registered, no port, not CommandBus-reachable |
| TITAN | `adapters.py:585` | **missing** | — | registered, no port |
| ATLAS | `adapters.py:736` | `engine_ports.py:177` | `cinema.atlas_verify_media` | reachable via CommandBus |
| MORPHEUS | `adapters.py:928` | `engine_ports.py:225` | `cinema.morpheus_verify_media` | reachable via CommandBus |
| CHRONOS | `adapters.py:1215` | `engine_ports.py:255` | `cinema.chronos_verify_media` | reachable via CommandBus |
| OMEGA | `adapters.py:1535` | `engine_ports.py:102` | `audio.omega_verify_media` | reachable via CommandBus |
| VERITAS | `adapters.py:1695` | `engine_ports.py:145` | `cinema.veritas_verify_media` | reachable via CommandBus |
| PROMETHEUS | `adapters.py:1830` | **missing** | — | registered, no port |

VERITAS's real tier names are `Integrity` / `Semantic` / `PhysicalPerceptual`
(`creative/federation/master_verifier.py:49-51`), **not** "L1/L2/L3" — any doc using "L1/L2/L3" for
VERITAS is inaccurate.

**Conclusion:** on `main`, **5 of the 8** named engines have a CommandBus operation; **3** (AETHEL,
TITAN, PROMETHEUS) have a registered adapter but **no engine port and no operation**, so they are not
independently reachable. No engine may be called "fully operational" on `main` — at most the five
verification operations are.

## 6. Workspace and Asset lifecycle

- Asset store is **content-addressed** (`creative/assets/blob_store.py`, `service.py`, `ingestion.py`);
  cleanup is gated by a **cleanup marker** and does not delete durable blobs.
- **Asset Library has no HTTP surface.** It is recorded `DEFERRED` in `api/studio_web.py:199-202`.
  So the "Asset Library" is a backend primitive today, **not** a user-reachable surface.
- The federation endpoint's `rmtree` (§3) targets only its own `mkdtemp` workspace — a
  request-owned temporary — so it is correctly scoped; it is not a general cleanup.

## 7. Findings and root causes

| ID | Finding | Root cause | Priority |
|---|---|---|---|
| RC-1 | Federation HTTP endpoint runs the heavy pipeline **inline on the event loop**. | `execute_golden_pipeline` is `async` but calls the sync `run_golden_media_pipeline_v1` directly; never adopted the `to_thread` pattern its queue sibling uses. | **P0** |
| RC-2 | Canonical federation queue path is **unreachable** (dead capability). | `creative.federation.golden_pipeline` handler + verifier exist, but only the self-check is enqueued; the parameterised golden-pipeline run has **no job handler** and **no enqueuing surface**. | **P0** |
| RC-3 | HTTP contract returns the full sealed report synchronously. | No `202 + job_id + status` projection for the federation lane. | P1 |
| RC-4 | Directive's "8 engines operational" is **not provable on `main`**: 3 of 8 have no port, and the engine-contract modules are PR-#29-only. | Narrative ahead of `main`. | P1 (documentation) |
| RC-5 | Asset Library unreachable by HTTP. | `DEFERRED` by design in `studio_web`. | P2 (documented, not a defect) |

**No root cause in this audit is "documentation overclaims reachability" for the truth projection** —
the projection is honest (L4 = UNAVAILABLE, `declaration_parity` exact). The overclaim risk lives in
PR-#29's narrative about "eight engines", which must not be merged onto `main` as a fact without the
missing ports.

## 8. Repair plan (bounded, with rollback)

**This PR (slice 1, safe, contract-preserving):**

- **Fix RC-1** by offloading the blocking call in `execute_golden_pipeline` with
  `asyncio.to_thread(...)`, matching `federation_golden_pipeline_job`. Response shape is unchanged, so
  every existing test and the Studio contract stay green.
- **Regression test** proves the heavy call no longer runs on the event-loop thread.
- **Audit + handoff** documents RC-2/RC-3 as the bounded follow-up (§10, `PROGRESS.md`).
- *Rollback boundary:* revert the single wrapping edit + the new test; no interface changes, no data
  migration.

**Follow-up (slice 2, needs a new job handler — NOT in this PR):**

- **Fix RC-2/RC-3:** add a parameterised federation job handler
  (`run_golden_media_pipeline_v1` with `project_id/tenant_id/base_revision_id/target_loudness_lufs/frame_count`)
  + artifact publication for the signed bundle, register it, and repoint `POST /execute-golden-pipeline`
  to `enqueue → 202 {job_id}` with a status surface. *Boundary:* touches `worker.py`,
  `studio_federation.py`, `in_process_job_queue.py` **and** the existing sync tests; must land after
  PR #29 to avoid a same-file collision. *Evidence to attach:* an end-to-end test
  `API → enqueue → worker → handler → durable result → status`.

## 9. Evidence appendix (exact commands and observed results)

| # | Command | Observed |
|---|---|---|
| E1 | `git rev-parse HEAD` / `git branch --show-current` | `5e9f031c…` on `trae/forensic-29-repair` (after `git checkout -b … FETCH_HEAD`) |
| E2 | `curl /commits/main` | `5e9f031c4256f4912cbf0bd847165d018ba8e5c0` |
| E3 | `curl /pulls?state=open` | only `29 arena/b66f3795… ad66855056 main` |
| E4 | `PYTHONPATH=src .venv/bin/python -m nexus_ai_agent.nagar --check` | `TRUTH GATE: GREEN — projection and generated docs match the sources` |
| E5 | `PYTHONPATH=src .venv/bin/python -m nexus_ai_agent.nagar --federation` (after installing `rfc8785`) | `FEDERATION: verdict:PASS` / `FEDERATION GATE: GREEN — VERIFIED_ARTIFACT sealed` |
| E6 | `pytest tests/unit/api/test_studio_federation_validation_branches.py -q` | `22 passed` |
| E7 | `pytest tests/unit/test_nagar_federation_surface.py tests/integration/test_error_bodies_carry_no_exception_text.py tests/integration/test_auth_before_body_parsing.py -q` | `34 passed, 1 failed` (failure = `/webhook/telegram -> 500 (expected 403)`, unrelated to the federation; environment-dependent) |
| E8 | grep `creative.federation.golden_pipeline` across `src/` | handler + verifier + queue registration only; **no enqueuer** |

Dependencies installed into the throwaway `.venv` to make E4–E7 runnable (all are **declared** in
`pyproject.toml`, none added to the contract): `cryptography>=43,<51`, `rfc8785==0.1.4`,
`pillow>=10.0`, `av>=14,<19`, `fastapi>=0.110`, `python-multipart`, `pytest`, `pytest-asyncio`.

## 10. Blockers and unverified claims

- **Unexecuted:** `make lint`, `make types`, `make test` (full), and every `creative.*` suite needing
  torch/chromadb/llama-cpp/sentence-transformers. Recorded as unexecuted, **not** passing.
- **Environment-only failure:** E7's `/webhook/telegram` case (needs the full app + Telegram deps);
  not caused by federation code.
- **PR-#29-only claims not verifiable on `main`:** `engine_contracts.py`, `engine_operations.py`;
  job type `creative.federation.engine_execute`; the "eight-engine canonical producer". These exist
  only inside PR #29 and must be re-audited **on the merge of #29**, not here.
- **Directive SHA mismatch:** reference `7671b987…` is superseded by `ad66855056`.

Continuation instructions and the next-slice checklist are in `PROGRESS.md` beside this file.

## Continuation addendum — Wave 9 provenance (2026-12-16)

An independent detached-worktree run at the actual open PR #30 head
`2eece394c485b90db751a94a1b44ff30ad429c79` reproduced the Wave 9 architecture failure:
`PYTHONPATH=src python -m pytest -q tests/architecture/test_wave9_benchmark_evidence.py`
reported 9 passed and 1 failed, in
`test_committed_artifacts_are_clean_tiered_and_head_bound`. The earliest committed artifact's
chain terminates at `7671b9874171`, which is on current main but absent from PR #30's ancestry.
This is a valid failure, not a benchmark measurement failure and not grounds to relax the test.
The continuation then ran `PATH="$PWD/.venv/bin:$PATH" PYTHONPATH=src python
scripts/benchmark_wave9_real_media_slice.py --require-clean` on clean code commit
`4d3d7194489194bd43ad7c27f29dacd49185e7c5`. The new N=3 pair records two `REAL_MEDIA_FILE`
measurements and two `SYNTHETIC` measurements with `git.dirty=false`, `truth.production=false`,
and `truth.l4=false`; the former terminal artifact at `7671b9874171` now points to the new source
revision. `PYTHONPATH=src .venv/bin/python -m pytest -q
tests/architecture/test_wave9_benchmark_evidence.py` then returned **10 passed** on that tree plus
evidence-only links. The current evidence is local benchmark provenance, not production throughput
or L4 certification.
