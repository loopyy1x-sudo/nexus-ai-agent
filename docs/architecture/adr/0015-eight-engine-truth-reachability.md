---
status: accepted
date: 2026-12-15
deciders: engineering agent, branch arena/b66f3795-nexus-ai-agent, task task-nagar-8e-production-20261215
consulted: docs/audits/EIGHT_ENGINE_BASELINE.md (Wave 0), docs/audits/EIGHT_ENGINE_TRUTH_MATRIX.md (Wave 1)
informed: every future agent that wires, tests, or reports on the eight flagship engines
---

# 0015. Engine truth is a measured reachability ladder, not a declaration

## Context and Problem Statement

The repository ships eight flagship engines (AETHEL, TITAN, ATLAS, MORPHEUS, CHRONOS,
OMEGA, VERITAS, PROMETHEUS) as typed `EngineManifest` adapters inside
`creative/federation/adapters.py`, and a second view of "engines" as six
`*_verify_media` capabilities in `creative/studio/engine_capabilities.py`. Neither view
agrees with what a user can actually run: at `bb4a329a` only four of the eight engines
execute from a production entrypoint (the V1 golden pipeline), the V2 cinematic pipeline
that sequences all eight has no production caller, the in-process queue registers a
`creative.federation.golden_pipeline` handler that no producer enqueues, and
`OPERATION_TRUTH.json` records zero occurrences of `nef.` — the flagship operations are
invisible to the canonical truth ladder. Prior missions reported these engines as
"delivered" from their manifests alone, which is how a declared-but-unreachable engine
survives review.

## Decision Drivers

- Mission rule A4: status is computed from evidence only; absent GPU/model/key yields
  "unverified on this hardware", never a pass.
- Mission rule A2: wire what exists before writing new code; one queue, no second lane.
- A single authority per question: `OPERATION_TRUTH.json` already owns the `L0…L4`
  ladder and must not gain a parallel vocabulary.
- Readers (human or agent) need one document that answers "can this engine run today,
  from where, proven by what" without re-deriving it.

## Considered Options

1. Extend the `*_verify_media` capability set until it mirrors the fleet, and treat
   capability registration as engine truth.
2. Adopt a dedicated eight-engine status enum stored next to the adapters
   (`DECLARED / IMPLEMENTED / REACHABLE / …`), independent of `OPERATION_TRUTH.json`.
3. Keep `OPERATION_TRUTH.json` as the only ladder, and record engine truth as a
   **measured reachability matrix** in `docs/audits/` that maps each (engine, operation)
   onto the mission's fixed W0–W6 wave ladder plus an evidence-derived state, explicitly
   flagging every gap (registry absence, missing queue producer, blind bot/UI surfaces).

## Decision Outcome

Chosen option: **3 — a measured reachability matrix on top of the existing ladder**,
because it is the only option that neither invents a second truth system (option 2)
nor mistakes a registration for a reachable engine (option 1). The matrix lives at
`docs/audits/EIGHT_ENGINE_TRUTH_MATRIX.md`, produced by Wave 1 of NAGAR-8E, and every
cell carries the command, raw output, and commit it came from.

### Consequences

- (+) One ladder stays canonical: `L0…L4` in `OPERATION_TRUTH.json` is untouched; the
  matrix *references* it (including its own statement that L4 is never emitted).
- (+) Declared-but-unreachable engines are structurally visible: W4/W5 columns are
  `✗` until a named production entrypoint exists, so "manifest exists" can no longer
  read as "engine delivered".
- (+) The gaps become a work queue for Waves 2–6: registry absence (`nef.*` = 0 in the
  registry), queue handler without producer, bot/UI with zero federation references,
  capability set ≠ fleet (hyperion capability, no adapter).
- (−) The matrix is a dated snapshot; it must be re-measured after each wiring wave or
  it drifts into a stale claim.
- (~) `ENGINE_CAPABILITIES` remains an incomplete second view; this ADR does not delete
  it, it merely forbids treating it as engine truth.

## Confirmation

- `tests/unit/test_docs_integrity.py::test_every_document_is_indexed_in_docs_readme`
  and `::test_index_points_only_at_existing_files` keep the matrix and this ADR indexed
  and link-clean; `::test_adr_index_lists_exactly_the_existing_records` pins
  `0015-eight-engine-truth-reachability.md` in `docs/architecture/adr/README.md`.
- `tests/architecture/test_nef_federation_conformance.py::test_every_engine_satisfies_the_contract`
  keeps every fleet adapter's manifest valid, so the matrix's §1 identity table cannot
  silently rot.
- The matrix's §6 pytest claim (`282 passed`) is re-runnable verbatim against the base
  commit it names; any future wave that changes the count must restate the command and
  output, per mission rule A10.

## Pros and Cons of the Options

### Option 1 — capability set as truth

- (+) Reuses machinery that already registers handlers.
- (−) The capability set already disagrees with the fleet (no aethel/titan/prometheus;
  hyperion has no adapter), so it would launder an existing defect into "truth".

### Option 2 — parallel status enum

- (+) Fast to write, close to the code.
- (−) Creates a second ladder beside `L0…L4`, exactly the drift
  ADR 0013 (three-layer operation truth) was written to prevent.

### Option 3 — measured reachability matrix (chosen)

- (+) Evidence-only cells, gaps named, one canonical ladder preserved.
- (−) Costs a maintenance beat after every wiring change (accepted; the re-measure
  command is recorded in the matrix itself).

## More Information

- Wave 0 inventory: [`docs/audits/EIGHT_ENGINE_BASELINE.md`](../../audits/EIGHT_ENGINE_BASELINE.md)
- Wave 1 matrix: [`docs/audits/EIGHT_ENGINE_TRUTH_MATRIX.md`](../../audits/EIGHT_ENGINE_TRUTH_MATRIX.md)
- Related ADRs: [0013 — three-layer operation truth](0013-three-layer-operation-truth.md),
  [0005 — canonical command and capability contract](0005-canonical-command-capability-contract.md)
- Mission: NAGAR-8E, board task `task-nagar-8e-production-20261215`
