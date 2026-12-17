# NAGAR-8E Wave 1 — Eight-Engine Truth & Reachability Matrix

**Status:** historical snapshot (superseded by §11) · **Date:** 2026-12-15 · **Base commit:** `7a3aea58f2a7891a5f5b37555562836598b0ee1d` (branch `arena/b66f3795-nexus-ai-agent`, on top of `origin/main` = `bb4a329a70726daa25a298f34f79bb7fb87e8e5c`) · **Predecessor:** [`EIGHT_ENGINE_BASELINE.md`](EIGHT_ENGINE_BASELINE.md)

This is Wave 1 of the NAGAR-8E mission. It assigns every (engine, operation) pair a
**W0–W6 connection ladder** (the mission's wave ladder — no level beyond W0…W6 is invented)
and an **honest state** drawn only from evidence. State vocabulary, per mission rule A4:

| State | Meaning |
|---|---|
| `DECLARED` | a typed contract exists (`EngineManifest` with `__post_init__` validation) but nothing executes it in production |
| `IMPLEMENTED` | real compute code exists (`_run` with non-trivial logic) and the test suite executes it |
| `REACHABLE` | `IMPLEMENTED` **and** a named production entrypoint (API route, CLI flag, worker handler) can invoke it |
| `EXECUTED` | `REACHABLE` **and** a recorded artifact proof exists for it on this hardware |
| `UNCONFIGURED` | required hardware/model/key absent on this host ⇒ "تأییدنشده روی این سخت‌افزار" — never pass |

Rule A4 in one line: a state is computed from evidence only; absence of GPU/model/key is
`UNCONFIGURED`, never `EXECUTED`. The truth ladder itself stays `L0…L4` exactly as
`OPERATION_TRUTH.json` defines it (see §4); this document adds no ladder level.

---

## 1. The eight flagship engines (identity, from `build_engine_fleet()`)

Command: `.venv/bin/python` importing `build_engine_fleet`, printing each `EngineManifest`
(2026-12-15, commit `7a3aea58`). Output abbreviated to the identity columns:

| # | engine_id | family | operation | determinism | manifest | `_run` lines |
|---|---|---|---|---|---|---|
| 1 | `nagar.aethel.director.v1` | DIRECTOR_PLANNING | `nef.direct.shot_plan` | BIT_EXACT | `adapters.py:461` | 105 |
| 2 | `nagar.titan.compiler.v1` | DIRECTOR_PLANNING | `nef.direct.pass_compile` | BIT_EXACT | `adapters.py:598` | 70 |
| 3 | `nagar.atlas.environment.v1` | PHYSICAL_VISUAL | `nef.visual.environment_render` | NUMERICAL_BOUNDED | `adapters.py:740` | 66 |
| 4 | `nagar.morpheus.identity.v1` | PHYSICAL_VISUAL | `nef.visual.identity_lock` | NUMERICAL_BOUNDED | `adapters.py:932` | 117 |
| 5 | `nagar.chronos.continuity.v1` | TEMPORAL_CONTINUITY | `nef.temporal.continuity_check` | NUMERICAL_BOUNDED | `adapters.py:1219` | 90 |
| 6 | `nagar.omega.acoustics.v1` | AUDIO_ACOUSTICS | `nef.audio.master` | NUMERICAL_BOUNDED | `adapters.py:1539` | 96 |
| 7 | `nagar.veritas.court.v1` | VERIFICATION_TRUST | `nef.verify.physics_audit` | NUMERICAL_BOUNDED | `adapters.py:1699` | 78 |
| 8 | `nagar.prometheus.governance.v1` | VERIFICATION_TRUST | `nef.verify.governance_seal` | BIT_EXACT | `adapters.py:1834` | 66 |

All eight: `abi_version = "nef-abi-1"` (`contracts.py:39`), `requires_gpu = False`,
`requires_network_egress = False`, `supports_preview = supports_master = True`.
`build_engine_fleet():2240` returns these 8 **plus 7 operational packs**
(`nagar.pack.{edit,caption,delivery,motion,scene,portrait,slideshow}.v1`) = 15 adapters.
`EngineManifest.__post_init__` (`contracts.py:1063–1097`) validates every field —
the typed contract is real, not decorative.

## 2. Production reachability matrix (engine × surface)

Every cell is a grep/execution result at `7a3aea58`, not an estimate.

| Surface | Evidence | AETHEL | TITAN | ATLAS | MORPHEUS | CHRONOS | OMEGA | VERITAS | PROMETHEUS |
|---|---|---|---|---|---|---|---|---|---|
| **V1 golden pipeline** (nodes `master_audio:932`, `continuity:942`; tier-3 `:1252–1254`) | `golden_pipelines.py` | ✗ | ✗ | ✗ | ✗ | ✓ | ✓ | ✓ | ✓ |
| **V2 cinematic pipeline** (nodes `aethel:1412` … `prometheus:1480`) | `golden_pipelines.py:1412–1490` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| **API** `POST /api/studio/v2/federation/execute-golden-pipeline` | `studio_federation.py:36` `SUPPORTED_PIPELINES=(V1,)` | ✗ | ✗ | ✗ | ✗ | ✓ | ✓ | ✓ | ✓ |
| **CLI** `python -m nexus_ai_agent.nagar --federation` → `run_federation_self_check()` (V1) | `nagar/__main__.py:29`, `self_check.py:92` | ✗ | ✗ | ✗ | ✗ | ✓ | ✓ | ✓ | ✓ |
| **Queue** handler `creative.federation.golden_pipeline` | `in_process_job_queue.py:521` — **no producer enqueues it** (grep over `bot/ api/ product/` ⇒ only the API route names the pipeline) | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ |
| **Bot** | `bot/handlers.py`, `bot/creative_surface.py` ⇒ 0 federation references; bot lane enqueues `creative_render` → packs registry, not federation | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ |
| **Web UI** | `web/static/index.html`, `web/studio_surface/index.html` ⇒ 0 federation references | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ |
| **CommandBus / capability registry** | `build_runtime_registry()` ⇒ 94 operations, **0 `nef.*`** | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ |
| **Marketplace bridge** `GET …/federation/verify` | `federation_bridge.py:90` preflight only, no execution | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ |

Row totals: V1/API/CLI reach **4 of 8** (CHRONOS, OMEGA, VERITAS, PROMETHEUS);
V2 reaches all 8 **but from tests and the benchmark script only** — its non-test callers are
`federation/__init__.py` (re-export) and `golden_pipelines.py` (definition). No production
surface names V2 (`grep -rln run_cinematic_production_pipeline_v2 src tests scripts --include="*.py"`
⇒ `__init__.py`, `golden_pipelines.py`, 3 test files, `scripts/benchmark_nef_federation.py`).

## 3. W0–W6 connection ladder, per (engine, operation)

Legend: `✓` done with evidence · `✗` not done · `◐` partial (what is missing is named).

| (engine, operation) | W0 baseline | W1 matrix | W2 typed contract | W3 real implementation | W4 canonical wiring | W5 honest UI | W6 adversarial + real-compute |
|---|---|---|---|---|---|---|---|
| AETHEL · `nef.direct.shot_plan` | ✓ | ✓ | ◐ manifest ✓, registry ✗ | ✓ `_run`:105 + e2e laws | ✗ no production surface (V2 test-only) | ✗ | ◐ e2e artifact ✓, mutation campaign ✗ |
| TITAN · `nef.direct.pass_compile` | ✓ | ✓ | ◐ manifest ✓, registry ✗ | ✓ `_run`:70 + e2e DAG | ✗ no production surface | ✗ | ◐ e2e ✓, mutation ✗ |
| ATLAS · `nef.visual.environment_render` | ✓ | ✓ | ◐ manifest ✓, registry ✗ | ✓ `_run`:66 + e2e PNG 24×12 | ✗ no production surface | ✗ | ◐ e2e ✓, mutation ✗ |
| MORPHEUS · `nef.visual.identity_lock` | ✓ | ✓ | ◐ manifest ✓, registry ✗ | ✓ `_run`:117 + e2e certificate | ✗ no production surface | ✗ | ◐ e2e ✓, mutation ✗ |
| CHRONOS · `nef.temporal.continuity_check` | ✓ | ✓ | ◐ manifest ✓, registry ✗ | ✓ `_run`:90 (CIEDE2000, rolling-shutter) | ◐ V1 node + tier-3 ✓; queue producer ✗; CommandBus ✗ | ✗ | ◐ e2e ✓, mutation ✗ |
| OMEGA · `nef.audio.master` | ✓ | ✓ | ◐ manifest ✓, registry ✗ | ✓ `_run`:96 (BS.1770-4) | ◐ V1 node ✓; queue producer ✗; CommandBus ✗ | ✗ | ◐ e2e ✓, mutation ✗ |
| VERITAS · `nef.verify.physics_audit` | ✓ | ✓ | ◐ manifest ✓, registry ✗ | ✓ `_run`:78 (GUM covariance) | ◐ V1 tier-3 ✓; queue producer ✗; CommandBus ✗ | ✗ | ◐ e2e ✓, mutation ✗ |
| PROMETHEUS · `nef.verify.governance_seal` | ✓ | ✓ | ◐ manifest ✓, registry ✗ | ✓ `_run`:66 (RFC 6962 Merkle) | ◐ V1 tier-3 ✓; queue producer ✗; CommandBus ✗ | ✗ | ◐ e2e ✓, mutation ✗ |

**Aggregate honest state:** all 8 are `IMPLEMENTED`; 4 are additionally `REACHABLE`
(V1/API/CLI); none is `EXECUTED` in production on this host (V1 runs only inside
self-check/tests, which is `IMPLEMENTED`-grade execution, not a production job);
no engine is `UNCONFIGURED` — every `_run` executes on this CPU-only host inside the
e2e suite (§6). GPU-claim columns (ATLAS `vram_mb=1024`, MORPHEUS `vram_mb=2048`
in their resource profiles) are profile *declarations*; `requires_gpu=False` and the
e2e passes without a GPU, so no cell turns `UNCONFIGURED` — but any future
GPU-accelerated path would be `UNCONFIGURED` on this hardware (no CUDA device:
`torch … cuda=False`).

Wave-level reading:

- **W0 ✓ / W1 ✓** for all 8 (this document plus its predecessor).
- **W2 ◐** — `EngineManifest` typed contracts exist and validate; the **registry half is
  missing**: `build_runtime_registry()` exposes 94 operations and **0 `nef.*`**, so the
  flagship operations carry no `OperationSpec`, no `InputModel`, no permission level in the
  canonical registry (gap G-02).
- **W3 ✓** for all 8 — every `_run` contains real compute (line counts in §1; the e2e
  asserts per-engine artifacts, §6).
- **W4 ◐/✗** — only the V1 four are wired into a production entrypoint; the queue handler
  exists with **no producer** (gap G-03); the CommandBus knows none of the eight (gap G-02);
  the bot and the web UI name none of them (gaps G-07, G-08).
- **W5 ✗** for all 8 — no UI surface mentions federation (0 grep hits in either HTML shell).
- **W6 ◐** — real-compute proof exists for all 8 via the V2 e2e; the adversarial half
  (mutation campaign in an isolated worktree, kill-rate 100 %) is **not yet run** in this
  mission (gap G-12: existing mutation scripts run against the main checkout).

## 4. Truth-ladder status (canonical `L0…L4`, from `OPERATION_TRUTH.json`)

The ladder is quoted verbatim from the file (`truth['ladder']`):

- **L0** design: contract exists — catalogue row or registered `OperationSpec`.
- **L1** code: registered in `build_runtime_registry()`, typed input (`extra="forbid"`),
  named non-lambda handler, `determinism=True`.
- **L2** reachable: a live user-facing entrypoint names the operation.
- **L3** operational: L2 and executable proof (test dispatch or recorded proof).
- **L4** production-like: L3 plus recorded artifact proof *and* production-like
  measurement — **"no repository source defines or measures production-like today, so this
  engine never emits L4"** (file's own text).

Applying it to the two operation families:

| Family | Count | Ladder position | Evidence |
|---|---|---|---|
| `nef.*` flagship operations | 8 | **below L0 in this system** — 0 occurrences of `nef.` anywhere in `OPERATION_TRUTH.json` (`text.count("nef.")` ⇒ `0`); not in `docs/NAGAR_70_OPERATIONS_TDD.md` either | they exist only as `EngineManifest.supported_operations` |
| `*_verify_media` capability operations | 6 | **L1** — `registry: PRESENT`, `surface/command/execution: MISSING` for all six | `audio.omega_verify_media`, `cinema.{atlas,chronos,hyperion,morpheus,veritas}_verify_media`, each `maturity.level = 1` |
| runtime registry operations | 94 | L0–L3 as recorded; all 94 present in `OPERATION_TRUTH.json` (`absent ⇒ 0`) | `build_runtime_registry()` |

Note the asymmetry the matrix must not hide: the **capability layer knows six engines**
(`ENGINE_CAPABILITIES = omega, veritas, chronos, atlas, morpheus, hyperion`) while the
**fleet ships eight flagships plus seven packs**. Consequences:

- `aethel`, `titan`, `prometheus` have **no** `*_verify_media` capability (gap G-04);
- `hyperion` has a capability but **no fleet adapter** — `grep -c hyperion adapters.py` ⇒ `0`,
  so its handler can only answer with the honest "engine not composed" refusal;
- the capability set is therefore *not* a view of the fleet, and this matrix treats
  `ENGINE_CAPABILITIES` as a separate, incomplete layer.

## 5. Queue & wiring state (the "one queue" rule)

- Handler: `creative.federation.golden_pipeline` is registered in
  `src/nexus_ai_agent/adapters/in_process_job_queue.py:521`.
- Producer: **none**. `grep -rn "golden_pipeline" bot/ api/ product/` returns only the API
  route (`api/studio_federation.py:114`) which executes V1 **synchronously**, not through
  the queue. The bot lane enqueues `creative_render` (`bot/creative_surface.py:71`),
  consumed by `creative/render_jobs.py` against the **packs** registry — a different lane.
- So the queue path is a road with a handler and no traffic (gap G-03). Wave 4 must add
  producers onto **this** queue; mission rule A2 forbids building a second one.

## 6. Real-compute execution proof on this hardware (W6 half)

Command: `.venv/bin/python -m pytest tests/unit/creative/federation/ tests/architecture/test_nef_federation_conformance.py tests/integration/test_nef_golden_pipelines_e2e.py -q -p no:cacheprovider`
at `7a3aea58` ⇒ **`282 passed in 10.26s`** (raw tail: three dot-runs to 100 %, then the
summary line). The e2e case
`test_cinematic_pipeline_v2_runs_the_eight_engine_sequence`
(`tests/integration/test_nef_golden_pipelines_e2e.py:155`) executes **all eight** engines
and asserts per-engine artifacts: shot-plan laws `line_of_action_180 = PASS`,
`camera_separation_30 = PASS`; ATLAS PNG decodes to 24×12; MORPHEUS certificate carries
`landmark_count = 4`; PROMETHEUS governance report carries a 64-hex `merkle_root` equal to
the report's root. Media decoding is first-party pure Python
(`decode_rgb_png` `contracts.py:807`, `decode_pcm_wav` `contracts.py:957`) — the missing
system `ffmpeg`/`ffprobe` does not touch this path.

Hardware truth (from Wave 0, unchanged): 2 CPU / 3 GB, `torch 2.15.0+cu132 cuda=False`,
`which ffmpeg` ⇒ `None`, `which ffprobe` ⇒ `None`. Nothing in §6 needs them; anything that
would is `UNCONFIGURED`, never pass.

## 7. Gap register carry-over (Wave 0 → what Wave 1 confirms)

Wave 0's gaps G-01…G-15 all still hold at `7a3aea58`; Wave 1 adds precision:

| Gap | Wave-1 confirmation |
|---|---|
| G-01 V2 test-only | confirmed: V2's only callers are 3 test files + `scripts/benchmark_nef_federation.py` |
| G-02 `nef.*` outside registry/truth | confirmed: 0 `nef.` in `OPERATION_TRUTH.json`, 0 in `build_runtime_registry()` |
| G-03 queue without producer | confirmed (§5) |
| G-04 capability set ≠ fleet | confirmed + extended: `hyperion` capability has no adapter (§4) |
| G-07/G-08 bot & UI blind to federation | confirmed: 0 grep hits (§2) |
| G-12 mutation on main checkout | still true; Wave 6 must run it in an isolated worktree |

## 8. Evidence appendix (commands, raw output, commit)

All at commit `7a3aea58f2a7891a5f5b37555562836598b0ee1d`, 2026-12-15:

1. `git rev-parse HEAD` ⇒ `7a3aea58f2a7891a5f5b37555562836598b0ee1d`.
2. `git fetch -q origin main; git rev-parse origin/main` ⇒ `bb4a329a70726daa25a298f34f79bb7fb87e8e5c`.
3. `build_runtime_registry().list_operations()` ⇒ `94`; `absent from OPERATION_TRUTH.json: 0`;
   `nef. mentions in truth: 0`.
4. `ENGINE_CAPABILITIES` ⇒ `['omega', 'veritas', 'chronos', 'atlas', 'morpheus', 'hyperion']`.
5. `grep -c hyperion adapters.py` ⇒ `0`.
6. `grep -rln run_cinematic_production_pipeline_v2 src tests scripts --include="*.py"` ⇒
   `federation/__init__.py`, `federation/golden_pipelines.py`,
   `tests/architecture/test_nef_federation_conformance.py`,
   `tests/integration/test_nef_golden_pipelines_e2e.py`,
   `tests/unit/creative/federation/test_edge_cases.py`,
   `scripts/benchmark_nef_federation.py`.
7. `grep -rn federation web/static/index.html web/studio_surface/index.html | wc -l` ⇒ `0`.
8. pytest federation scope ⇒ `282 passed in 10.26s` (§6).
9. `python -m nexus_ai_agent.nagar engine --help` ⇒ prints the **main** parser
   (`[--docs] [--check] [--federation]`) — there is no `nagar engine` subcommand.

## 9. Limits of this document

- It measures **this checkout on this host**. No claim here transfers to GPU hardware,
  to a host with `ffmpeg`, or to keys/models that do not exist in the sandbox.
- `L4` is unreachable by definition (quoted in §4); no row may ever be reported as L4.
- The 7 operational packs are out of scope for the eight-engine ladder; they are wired
  through the packs registry already and are recorded only where they share a surface
  (V1 nodes `edit`, `caption`, `delivery`).
- Nothing in this document changes runtime behaviour; it is a read-only Wave-1 artifact.

## 10. Historical Wave 3–4 addendum (pre-current-main worktree)

Sections 1–9 are the pinned Wave-1 snapshot and §10 records a later pre-merge worktree. Both are historical; §11 is the current-main revalidation.

| Gap | Wave-1 status (§5, §7) | Status now |
|---|---|---|
| **G-02** flagship ops in the registry | `build_runtime_registry()` = 94 ops, 0 `nef.*`; flagship ops had no `OperationSpec` | **closed in production.** `build_production_registry()` = **102** operations: the eight `federation.{engine}_execute` operations are `PermissionLevel.IMMEDIATE`, typed input (`extra="forbid"`), registered by `register_engine_execute_operations()` (`creative/federation/engine_operations.py`), which the composition root `creative/production_runtime.py` calls. The bare registry stays **94 / 0 federation** — the Wave-1 rows above keep their exact meaning — and `creative/packs/runtime.py` deliberately does not import federation (layering note R31). `nagar --docs && nagar --check` ⇒ **TRUTH GATE: GREEN** (102 in `OPERATION_TRUTH.json`, `nef.` occurrences 0). |
| **G-03** queue without a producer | handler exists, "no traffic" | **closed.** `POST /api/studio/v2/federation/execute-engine` (`creative/../api/studio_federation.py`) executes any of the eight engines through the canonical path: `build_job_bus(project, operation=ENGINE_EXECUTE_OPERATION[engine])` → `TypedCommand` → `bus.dispatch` → `await queue.enqueue(...)`. Evidence: `tests/unit/creative/federation/test_engine_execute_job.py` (49 passed) and `tests/integration/test_federation_engine_execute_queue.py` (2 passed); every request is verified because `default_artifact_verifiers()` carries `creative.federation.engine_execute` (ratchet 6→7). |
| W4 CommandBus row (§5) | "the CommandBus knows none of the eight" | **closed.** The eight `federation.*` operations are visible through the production truth projection (`OPERATION_TRUTH.json` ⇒ 102). The `nef.*` ids remain manifest-only by design (§4 row unchanged — different operation-id layer, see `OPERATION_ENGINE`/`ENGINE_OPERATION`). |

Still open and unchanged by these waves: **G-04** (`aethel`, `titan`, `prometheus` have no
`*_verify_media` capability), **G-07/G-08** (bot/web UI surface), **G-12** (mutation campaign
against an isolated worktree). Re-measured in this worktree: `build_production_registry()`
⇒ 102 (8 federation), `build_runtime_registry()` ⇒ 94 (0 federation), `nef.` in truth ⇒ 0.


## 11. Current-main revalidation (2026-12-16; historical sections above are not current)

This section supersedes the Wave-0/Wave-1 claims above wherever they conflict. It revalidates
the **current repository state**, not the old worktree snapshots.

- Repository: `loopyy1x-sudo/nexus-ai-agent`
- Exact base: fetched `main` / `origin/main` = `54786348c3cf0eadd7638708ceb32ee0b96041e0`. The stored projection's `generated.source_revision` is `856a0debe16c88fbc32e2ebd5065a68e1ebb00cf`, a stale generation-metadata value; `--check` intentionally excludes it as nondeterministic and does not certify that it equals the current base.
- Current branch under review: `arena/7f70017b-nexus-ai-agent`; its exact source/test revisions are listed chronologically in the evidence table below. The earlier `e4822839c70ec6d579627ca5ea733a5f3f83ad19` note is historical only.
- Runtime implementation under test is inherited unchanged from base `54786348c3cf0eadd7638708ceb32ee0b96041e0`: `git diff --quiet 54786348c3cf0eadd7638708ceb32ee0b96041e0..HEAD -- <seven federation/API/worker implementation paths>` returned 0. No runtime changes are in this PR.
- Environment for the exact-head runs below: Python 3.11.2, pytest 9.2.0, documented `scripts/bootstrap_dev.sh` virtual environment; CPU execution.
- Reconciliation read at 2026-12-16T21:49:50Z; canonical sources: `OPERATION_TRUTH.json`, `docs/NAGAR_70_OPERATIONS_TDD.md`, `build_production_registry()`.

### Operation-set reconciliation — do not conflate counters

The current generated projection is **70 catalog / 102 composed-runtime / 50 intersection / 20 catalog-only / 52 runtime-only / 122 union / 15 source-probed user-facing operations / 85 AST suite-reference executions / 15 L3 / 0 L4**. The distinct bare runtime registry is 94 operations; the production composition root adds eight flagship `federation.*_execute` operations, making 102. The number 94 and 102 are two different registries, not a discrepancy to erase.

The user's report also cites 57 runtime-proven, 9 user-facing, 48 without user-facing paths and 9 executable. Its operation-ID membership lists and definitions are not present in the repository snapshot, so exact intersections with those four aggregate-only sets are **UNVERIFIED**; arithmetic similarity is not membership evidence. In particular, the 15 source-probed operations below and the 85 static AST suite references are separate evidence dimensions and must not be substituted for those aggregates. The current 20 alleged gaps do reproduce as the catalog-minus-composed-runtime set.

Exact current sets (IDs sorted from the generated source projection):

- Catalog ∩ composed runtime (50): `audio.align_music`, `audio.beat_sync_cut`, `audio.deess`, `audio.detect_beats`, `audio.duck_music`, `audio.eq_voice`, `audio.normalize_loudness`, `audio.remove_noise`, `audio.remove_vocal`, `audio.time_stretch`, `caption.align_words`, `caption.burn_in`, `caption.diarize`, `caption.generate_ass_rtl`, `caption.generate_srt`, `caption.highlight_words`, `caption.search_transcript`, `caption.style_vazirmatn`, `caption.transcribe`, `caption.translate_local`, `color.adjust_exposure`, `color.apply_lut`, `color.auto_balance`, `color.deband_denoise`, `color.hdr_tonemap`, `color.match_shot`, `color.white_balance`, `delivery.export_otio`, `delivery.make_proxy_480p`, `delivery.render_master_4k`, `motion.add_glow`, `motion.add_motion_blur`, `motion.add_parallax`, `motion.add_particles`, `motion.add_title`, `motion.add_transition`, `motion.apply_mask`, `motion.keyframe_transform`, `motion.stabilize`, `motion.warp`, `timeline.attach_b_roll`, `timeline.freeze_frame`, `timeline.insert_gap`, `timeline.retime_to_music`, `timeline.reverse_segment`, `timeline.ripple_delete`, `timeline.speed_ramp`, `timeline.split_at_playhead`, `timeline.sync_multicam`, `timeline.trim`.
- Catalog − composed runtime (20): `portrait.background_blur`, `portrait.correct_gaze`, `portrait.detect_landmarks`, `portrait.enhance_eyes`, `portrait.mask_hair`, `portrait.relight_face`, `portrait.retouch_blemish`, `portrait.smooth_skin`, `portrait.stabilize_face`, `portrait.whiten_teeth`, `scene.auto_reframe_subject`, `scene.detect_shot_boundaries`, `scene.find_subject_moment`, `scene.remove_background`, `scene.remove_logo`, `scene.remove_object`, `scene.replace_sky`, `scene.segment_subject`, `scene.track_face`, `scene.track_object`.
- Composed runtime − catalog (52): `analysis.assess_loudness`, `analysis.mark_scene_cuts`, `analysis.mark_silences`, `audio.omega_verify_media`, `cinema.atlas_verify_media`, `cinema.chronos_verify_media`, `cinema.hyperion_verify_media`, `cinema.morpheus_verify_media`, `cinema.veritas_verify_media`, `federation.aethel_execute`, `federation.atlas_execute`, `federation.chronos_execute`, `federation.morpheus_execute`, `federation.omega_execute`, `federation.prometheus_execute`, `federation.titan_execute`, `federation.veritas_execute`, `media.pause`, `media.play`, `portrait.aging_deaging_geometry`, `portrait.depth_of_field_bokeh`, `portrait.eyeblink_synthesis`, `portrait.facial_hair_continuity`, `portrait.facial_relighting_gradient`, `portrait.gaze_redirection`, `portrait.head_repose_3d`, `portrait.micro_expression_morph`, `portrait.relight_spherical_harmonics`, `portrait.skintone_harmonization`, `portrait.teeth_whitening`, `scene.add_volumetric_fog_haze`, `scene.chromatic_aberration_control`, `scene.film_emulation`, `scene.harmonize_radiative_transfer`, `scene.insert_object_with_shadow`, `scene.lens_distortion_correct`, `scene.outpaint_canvas_expand`, `scene.perspective_horizon_level`, `scene.reflection_water_glass_synth`, `scene.remove_object_inpaint`, `scene.retime_optical_flow`, `scene.sky_replacement_relit`, `scene.synthesize_depth_of_field`, `scene.tonemap_hdr`, `slideshow.compose`, `slideshow.render`, `slideshow.scan_assets`, `slideshow.score_images`, `slideshow.suggest_tone`, `slideshow.upscale`, `system.undo`, `timeline.mark`.
- Source-probed user-facing set (15): `audio.detect_beats`, `audio.normalize_loudness`, `audio.remove_noise`, `caption.transcribe`, `color.adjust_exposure`, `delivery.export_otio`, `delivery.make_proxy_480p`, `slideshow.compose`, `slideshow.render`, `slideshow.scan_assets`, `slideshow.score_images`, `slideshow.suggest_tone`, `timeline.reverse_segment`, `timeline.speed_ramp`, `timeline.trim`.

`OPERATION_TRUTH.json` records per operation: product/contract/registry/capability/surface/command/execution/artifact/proof stages; maturity; source and handler; static test references; and recorded proof fields. It does **not** establish invocation, real output, independent verification, or production certification for every operation. No such claim is inferred from registry membership.

### Eight-engine status — each axis is separate

Current source paths: `creative/federation/engine_contracts.py` defines the closed eight-engine input/manifest mapping; `engine_operations.py` registers the eight typed `federation.*_execute` specs in the composition-root registry; `api/studio_federation.py::execute_engine` exposes authenticated `POST /api/studio/v2/federation/execute-engine` and enqueues `creative.federation.engine_execute`; `worker.py::default_job_handlers` resolves the worker; `creative/federation/worker_adapter.py` dispatches via `build_job_bus` and defines the independent queue verifier; `adapters/in_process_job_queue.py::default_artifact_verifiers` registers that verifier.

| Engine | Manifest identity | Manifest NEF operation | CommandBus operation | Typed OperationSpec contract | Composition root | Authenticated API | Queue producer | Worker dispatch | Independent verifier | Local queue result | Disk artifact result | Browser/UI | Production durability | L0–L4 projection |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| AETHEL | `nagar.aethel.director.v1` | `nef.direct.shot_plan` | `federation.aethel_execute` | `EngineExecuteInput` (`extra=forbid`, frozen) | `build_production_registry` (102 composed operations; opt-in required) | `POST /api/studio/v2/federation/execute-engine`; `AuthFirstRoute` + `require_studio_caller` | `get_creative_registry().queue.enqueue` → `creative.federation.engine_execute` | `default_job_handlers` → `federation_engine_execute_job` → `CommandBus` → fleet adapter | `default_artifact_verifiers` → `federation_engine_execute_verifier` | `test_all_eight_engines_complete_through_the_queue_with_verified_claims`: `REAL-COMPUTE`; `COMPLETED`; claim `SUCCEEDED`; queue verifier `PASS`; manifest `nagar.aethel.director.v1` | Temporary workspace/SQLite only; no retained engine output artifact claim | Backend Studio API only; no browser UI/Bot/engine-specific CLI proof | `UNVERIFIED`; local SQLite queue is not production durability; no restore/scale-zero proof | `STATIC-ONLY L1`; projection says surface/execution/artifact/proof missing; no L4 |
| TITAN | `nagar.titan.compiler.v1` | `nef.direct.pass_compile` | `federation.titan_execute` | `EngineExecuteInput` (`extra=forbid`, frozen) | `build_production_registry` (102 composed operations; opt-in required) | `POST /api/studio/v2/federation/execute-engine`; `AuthFirstRoute` + `require_studio_caller` | `get_creative_registry().queue.enqueue` → `creative.federation.engine_execute` | `default_job_handlers` → `federation_engine_execute_job` → `CommandBus` → fleet adapter | `default_artifact_verifiers` → `federation_engine_execute_verifier` | `test_all_eight_engines_complete_through_the_queue_with_verified_claims`: `REAL-COMPUTE`; `COMPLETED`; claim `SUCCEEDED`; queue verifier `PASS`; manifest `nagar.titan.compiler.v1` | Temporary workspace/SQLite only; no retained engine output artifact claim | Backend Studio API only; no browser UI/Bot/engine-specific CLI proof | `UNVERIFIED`; local SQLite queue is not production durability; no restore/scale-zero proof | `STATIC-ONLY L1`; projection says surface/execution/artifact/proof missing; no L4 |
| ATLAS | `nagar.atlas.environment.v1` | `nef.visual.environment_render` | `federation.atlas_execute` | `EngineExecuteInput` (`extra=forbid`, frozen) | `build_production_registry` (102 composed operations; opt-in required) | `POST /api/studio/v2/federation/execute-engine`; `AuthFirstRoute` + `require_studio_caller` | `get_creative_registry().queue.enqueue` → `creative.federation.engine_execute` | `default_job_handlers` → `federation_engine_execute_job` → `CommandBus` → fleet adapter | `default_artifact_verifiers` → `federation_engine_execute_verifier` | `test_all_eight_engines_complete_through_the_queue_with_verified_claims`: `REAL-COMPUTE`; `COMPLETED`; claim `SUCCEEDED`; queue verifier `PASS`; manifest `nagar.atlas.environment.v1` | `REAL-DISK`: candidate artifact remeasured in temporary workspace; not retained | Backend Studio API only; no browser UI/Bot/engine-specific CLI proof | `UNVERIFIED`; local SQLite queue is not production durability; no restore/scale-zero proof | `STATIC-ONLY L1`; projection says surface/execution/artifact/proof missing; no L4 |
| MORPHEUS | `nagar.morpheus.identity.v1` | `nef.visual.identity_lock` | `federation.morpheus_execute` | `EngineExecuteInput` (`extra=forbid`, frozen) | `build_production_registry` (102 composed operations; opt-in required) | `POST /api/studio/v2/federation/execute-engine`; `AuthFirstRoute` + `require_studio_caller` | `get_creative_registry().queue.enqueue` → `creative.federation.engine_execute` | `default_job_handlers` → `federation_engine_execute_job` → `CommandBus` → fleet adapter | `default_artifact_verifiers` → `federation_engine_execute_verifier` | `test_all_eight_engines_complete_through_the_queue_with_verified_claims`: `REAL-COMPUTE`; `COMPLETED`; claim `SUCCEEDED`; queue verifier `PASS`; manifest `nagar.morpheus.identity.v1` | Temporary workspace/SQLite only; no retained engine output artifact claim | Backend Studio API only; no browser UI/Bot/engine-specific CLI proof | `UNVERIFIED`; local SQLite queue is not production durability; no restore/scale-zero proof | `STATIC-ONLY L1`; projection says surface/execution/artifact/proof missing; no L4 |
| CHRONOS | `nagar.chronos.continuity.v1` | `nef.temporal.continuity_check` | `federation.chronos_execute` | `EngineExecuteInput` (`extra=forbid`, frozen) | `build_production_registry` (102 composed operations; opt-in required) | `POST /api/studio/v2/federation/execute-engine`; `AuthFirstRoute` + `require_studio_caller` | `get_creative_registry().queue.enqueue` → `creative.federation.engine_execute` | `default_job_handlers` → `federation_engine_execute_job` → `CommandBus` → fleet adapter | `default_artifact_verifiers` → `federation_engine_execute_verifier` | `test_all_eight_engines_complete_through_the_queue_with_verified_claims`: `REAL-COMPUTE`; `COMPLETED`; claim `SUCCEEDED`; queue verifier `PASS`; manifest `nagar.chronos.continuity.v1` | `REAL-DISK`: candidate artifact remeasured in temporary workspace; not retained | Backend Studio API only; no browser UI/Bot/engine-specific CLI proof | `UNVERIFIED`; local SQLite queue is not production durability; no restore/scale-zero proof | `STATIC-ONLY L1`; projection says surface/execution/artifact/proof missing; no L4 |
| OMEGA | `nagar.omega.acoustics.v1` | `nef.audio.master` | `federation.omega_execute` | `EngineExecuteInput` (`extra=forbid`, frozen) | `build_production_registry` (102 composed operations; opt-in required) | `POST /api/studio/v2/federation/execute-engine`; `AuthFirstRoute` + `require_studio_caller` | `get_creative_registry().queue.enqueue` → `creative.federation.engine_execute` | `default_job_handlers` → `federation_engine_execute_job` → `CommandBus` → fleet adapter | `default_artifact_verifiers` → `federation_engine_execute_verifier` | `test_all_eight_engines_complete_through_the_queue_with_verified_claims`: `REAL-COMPUTE`; `COMPLETED`; claim `SUCCEEDED`; queue verifier `PASS`; manifest `nagar.omega.acoustics.v1` | `REAL-DISK`: candidate artifact remeasured in temporary workspace; not retained | Backend Studio API only; no browser UI/Bot/engine-specific CLI proof | `UNVERIFIED`; local SQLite queue is not production durability; no restore/scale-zero proof | `STATIC-ONLY L1`; projection says surface/execution/artifact/proof missing; no L4 |
| VERITAS | `nagar.veritas.court.v1` | `nef.verify.physics_audit` | `federation.veritas_execute` | `EngineExecuteInput` (`extra=forbid`, frozen) | `build_production_registry` (102 composed operations; opt-in required) | `POST /api/studio/v2/federation/execute-engine`; `AuthFirstRoute` + `require_studio_caller` | `get_creative_registry().queue.enqueue` → `creative.federation.engine_execute` | `default_job_handlers` → `federation_engine_execute_job` → `CommandBus` → fleet adapter | `default_artifact_verifiers` → `federation_engine_execute_verifier` | `test_all_eight_engines_complete_through_the_queue_with_verified_claims`: `REAL-COMPUTE`; `COMPLETED`; claim `SUCCEEDED`; queue verifier `PASS`; manifest `nagar.veritas.court.v1` | Temporary workspace/SQLite only; no retained engine output artifact claim | Backend Studio API only; no browser UI/Bot/engine-specific CLI proof | `UNVERIFIED`; local SQLite queue is not production durability; no restore/scale-zero proof | `STATIC-ONLY L1`; projection says surface/execution/artifact/proof missing; no L4 |
| PROMETHEUS | `nagar.prometheus.governance.v1` | `nef.verify.governance_seal` | `federation.prometheus_execute` | `EngineExecuteInput` (`extra=forbid`, frozen) | `build_production_registry` (102 composed operations; opt-in required) | `POST /api/studio/v2/federation/execute-engine`; `AuthFirstRoute` + `require_studio_caller` | `get_creative_registry().queue.enqueue` → `creative.federation.engine_execute` | `default_job_handlers` → `federation_engine_execute_job` → `CommandBus` → fleet adapter | `default_artifact_verifiers` → `federation_engine_execute_verifier` | `test_all_eight_engines_complete_through_the_queue_with_verified_claims`: `REAL-COMPUTE`; `COMPLETED`; claim `SUCCEEDED`; queue verifier `PASS`; manifest `nagar.prometheus.governance.v1` | Temporary workspace/SQLite only; no retained engine output artifact claim | Backend Studio API only; no browser UI/Bot/engine-specific CLI proof | `UNVERIFIED`; local SQLite queue is not production durability; no restore/scale-zero proof | `STATIC-ONLY L1`; projection says surface/execution/artifact/proof missing; no L4 |

**Qualification:** the real-compute integration test uses the existing SQLite-backed `InProcessJobQueue` and temporary workspaces; it is local test infrastructure, not a production-durable queue proof. It directly enqueues the canonical job type and does **not** drive the HTTP route in the same run. The API handler's enqueue contract is separately tested with a stub queue (`MOCK`); the route registration/auth contract is checked against FastAPI runtime objects. The integration output and workspaces are not retained after the test. It explicitly remeasures candidate artifacts for ATLAS, CHRONOS and OMEGA; for other engines it verifies typed claims without asserting a retained engine output file. This is `REAL-COMPUTE` local integration plus temporary `REAL-DISK`, not `REAL-GITHUB` production execution or production certification.

The fresh `build_projection()` result and checked-in `OPERATION_TRUTH.json` both classify these eight operations as L1/runtime-only with no surface entrypoint; per-engine projection evidence also has `execution=MISSING`, `artifact=MISSING`, `proof=MISSING`, no suite reference files and no recorded proofs. The live authenticated Studio API producer and queue path nevertheless exist. This is a **confirmed conservative projection gap**: `nagar.sources.Surface` composes only the Telegram mapper/worker closed set and `/slideshow` service probes, with no Studio federation API probe. A repair to `nagar/sources.py` and regenerated truth outputs is deferred in this PR because those files are under the still-open recovery PR #32's ownership. Do not interpret current L1 as proof the API path is absent, or the observed API path/local integration as proof of L2 product maturity, browser delivery or production durability.

### Reproduction evidence and external limits

| Evidence | Exact command / identifier | Result and classification |
|---|---|---|
| Current operation projection | `PATH="$PWD/.venv/bin:$PATH" make truth-check` | `TRUTH GATE: GREEN` at source/test commit `1ee4fb6a8adc4fe8f92c2dfc5fa724f113485c20`; `STATIC-ONLY` projection, not execution proof |
| Eight-engine local queue run | `.venv/bin/pytest -q tests/integration/test_federation_engine_execute_queue.py` (included in combined slice) | all 8 run through the queue and verifier; `REAL-COMPUTE` + temporary `REAL-DISK`; no retained artifacts claimed |
| Engine/API + architecture slice (historical run 1) | `.venv/bin/pytest -q tests/architecture/test_nagar_truth_revalidation.py tests/integration/test_federation_engine_execute_queue.py tests/unit/creative/federation/test_engine_execute_job.py tests/unit/api/test_studio_federation_queue_api.py tests/unit/test_operation_matrix_reconciliation.py tests/architecture/test_operation_truth_gate.py` | Exit 0; `114 passed in 9.83s`; tested source/test SHA `1ee4fb6a8adc4fe8f92c2dfc5fa724f113485c20` (commit time 22:52:50Z, invocation began 22:52:53Z); window `2026-12-16T22:52:53Z–22:53:05Z`; Python 3.11.2 / pytest 9.2.0; `REAL-COMPUTE` local + temporary `REAL-DISK` |
| Same slice rerun after docs commit | `.venv/bin/python -m pytest -q tests/architecture/test_nagar_truth_revalidation.py tests/integration/test_federation_engine_execute_queue.py tests/unit/creative/federation/test_engine_execute_job.py tests/unit/api/test_studio_federation_queue_api.py tests/unit/test_operation_matrix_reconciliation.py tests/architecture/test_operation_truth_gate.py` | Exit 0; `114 passed in 9.78s`; tested source/test SHA `40006748a197482c6eb67d3ffd45f3034d89d077` (commit time 22:53:20Z, run `22:53:27Z–22:53:38Z`); Python 3.11.2 / pytest 9.2.0; `REAL-COMPUTE` local + temporary `REAL-DISK` + API queue stub `MOCK` |
| Same slice rerun after board/PR bookkeeping commit | `.venv/bin/python -m pytest -q tests/architecture/test_nagar_truth_revalidation.py tests/integration/test_federation_engine_execute_queue.py tests/unit/creative/federation/test_engine_execute_job.py tests/unit/api/test_studio_federation_queue_api.py tests/unit/test_operation_matrix_reconciliation.py tests/architecture/test_operation_truth_gate.py` | Exit 0; `114 passed in 7.55s`; tested source/test SHA `c27434f8ab93c26d595c8bb909b797758e294789` (commit time 22:54:12Z, run `22:54:19Z–22:54:28Z`); Python 3.11.2 / pytest 9.2.0; `REAL-COMPUTE` local + temporary `REAL-DISK` + API queue stub `MOCK` |
| Same slice rerun after board-zone repair | `.venv/bin/python -m pytest -q tests/architecture/test_nagar_truth_revalidation.py tests/integration/test_federation_engine_execute_queue.py tests/unit/creative/federation/test_engine_execute_job.py tests/unit/api/test_studio_federation_queue_api.py tests/unit/test_operation_matrix_reconciliation.py tests/architecture/test_operation_truth_gate.py` | Exit 0; `114 passed in 7.95s`; tested SHA `8e21df6a40db723683afee38ba78a747bf30f7ff` (run `23:27:09Z–23:27:18Z`); Python 3.11.2 / pytest 9.2.0; `REAL-COMPUTE` local + temporary `REAL-DISK` + API queue stub `MOCK` |
| Engine/API + strengthened architecture guard (current source/test SHA) | `.venv/bin/python -m pytest -q tests/architecture/test_nagar_truth_revalidation.py tests/integration/test_federation_engine_execute_queue.py tests/unit/creative/federation/test_engine_execute_job.py tests/unit/api/test_studio_federation_queue_api.py tests/unit/test_operation_matrix_reconciliation.py tests/architecture/test_operation_truth_gate.py` | Exit 0; `117 passed in 7.77s`; tested source/test SHA `c81c31204cdd8e4a9c45479311b159377e1e3246`; run `2026-12-16T23:29:34Z–23:29:44Z`; Python 3.11.2 / pytest 9.2.0; `REAL-COMPUTE` local + temporary `REAL-DISK` |
| Docs integrity historical run | `.venv/bin/pytest -q tests/architecture/test_nagar_truth_revalidation.py tests/unit/test_docs_integrity.py` | Exit 0; `127 passed in 3.94s` at SHA `1ee4fb6a8adc4fe8f92c2dfc5fa724f113485c20`; exact UTC interval was not retained, so historical only; Python 3.11.2 / pytest 9.2.0; local docs/architecture checks |
| Docs integrity (current source/test SHA) | `.venv/bin/python -m pytest -q tests/architecture/test_nagar_truth_revalidation.py tests/unit/test_docs_integrity.py` | Exit 0; `130 passed in 2.84s`; SHA `c81c31204cdd8e4a9c45479311b159377e1e3246`; run `23:29:44Z–23:29:47Z`; Python 3.11.2 / pytest 9.2.0; local docs/architecture contract checks |
| Board schema (current source/test SHA) | `.venv/bin/python -m pytest -q tests/unit/test_agent_board.py` | Exit 0; `134 passed in 4.25s`; SHA `c81c31204cdd8e4a9c45479311b159377e1e3246`; run `23:29:47Z–23:29:53Z`; Python 3.11.2 / pytest 9.2.0; local governance checks |
| `make lint` | `PATH="$PWD/.venv/bin:$PATH" make lint` | Passed on prior exact documented commit; Ruff 0.17.7; refreshed exact-head run will be recorded separately |
| Scoped typing | `.venv/bin/mypy --strict tests/architecture/test_nagar_truth_revalidation.py` | Passed on `c81c31204cdd8e4a9c45479311b159377e1e3246`; Mypy 2.5.0 |

| Repository typing | `PATH="$PWD/.venv/bin:$PATH" make types` | failed with 20 existing errors in six untouched files (storyboard cinematography solver, scene/portrait imaging, computational cinematography, and portrait/scene executors); not caused by this docs/test slice |
| Full suite | `PATH="$PWD/.venv/bin:$PATH" make test` | attempted for 1,794.05s; stopped at 0 bytes free. Pytest printed 8,380 passed / 365 failed / 3,309 errors / 64 skipped / 4 deselected before an internal `OSError: [Errno 28] No space left on device`; these totals are **not** a trustworthy completed-suite result. Temporary pytest output was cleaned afterward |
| Chunked parity | `PATH="$PWD/.venv/bin:$PATH" make test-parity` | collection equivalence proven for 21,926 IDs; partial chunks: architecture 547 passed, creative root 30 passed/7 ffmpeg skips, Atlas mutation-120 124 passed, falsification 190 passed. Titan mutation chunk failed baseline probes because NumPy 1.26.4 lacks `numpy.trapezoid`; later integration chunk reported 20 ffmpeg/ffprobe-dependent failures. Tool timed out at 1,800s; remaining trees were not completed, so this is not a green parity run |
| GitHub main checks | run `49851223250`, SHA `54786348c3cf0eadd7638708ceb32ee0` | required `test` job failed; log download returned EOF, so root cause is `UNVERIFIED` |
| Open PR overlap | live `gh pr list`: #31 and #32 | #31 owns the ongoing federation forensic report and `docs/README.md`; #32 contains recovery truth projections. Those paths were not edited here (`REAL-GITHUB`) |
| Production/backup | no production runtime or secrets accessed | no claim that production backup/restore, scale-to-zero recovery, or Studio artifact delivery ran (`UNVERIFIED`) |

Chronology clarification: `c8e75bbf367cda6057f6bda7b0eaadda902b83be` was committed at `22:51:41Z`; a prior session record reports an `114 passed in 10.72s` run during `22:51:44Z–22:51:57Z`, before the next commit `bc415549` at `22:52:16Z`. The raw command line and raw pytest output for that preliminary run are not retained here, so it is preserved as historical context, not used as reproducible closure evidence. The 1ee/400/c274/8e/c81 results above have command/output records; 400 and c274 were in fact independently rerun after those commits. Source/test SHA, subsequent documentation update SHA, and final PR head SHA are deliberately separate identifiers.

Tool versions for local checks: Python 3.11.2, pytest 9.2.0, Ruff 0.17.7, Mypy 2.5.0. No new queue/render runtime code changed; coverage and mutation campaigns for critical runtime modules are therefore not applicable to this documentation/architecture-guard slice. N=3 queue/render benchmarking is also not relevant because the PR makes no performance or runtime change. A full CI run on the eventual PR head remains required.
