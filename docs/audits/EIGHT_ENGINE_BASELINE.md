# EIGHT-ENGINE BASELINE — Wave 0 Forensic Inventory (read-only)

> **HISTORICAL SNAPSHOT:** sections 1–9 describe the earlier base recorded below and are not current-main truth. See the current-main revalidation in `EIGHT_ENGINE_TRUTH_MATRIX.md` §11.

- Mission: `NAGAR-8E-PRODUCTION-2026-01` (Waves 0–7)
- Branch: `arena/b66f3795-nexus-ai-agent`
- Verified at: `bb4a329a70726daa25a298f34f79bb7fb87e8e5c` (`origin/main`, Merge PR #26, 2026-12-15)
- Method: live commands only; every claim below carries the command that produced it. Wave 0 changed no engine code.

## 1. Repository state (live-verified)

| Fact | Command | Result |
|---|---|---|
| `origin/main` head | `git fetch --unshallow origin && git log -1 origin/main` | `bb4a329a70726daa25a298f34f79bb7fb87e8e5c` — *Merge pull request #26* |
| Clone depth | `cat .git/shallow` → removed by `git fetch --unshallow` | initially shallow (both `856a0de` and `bb4a329` were roots); history restored this session |
| My branch | `git log -1` | `01b4af67` (board claim) on top of `bb4a329` after `--ff-only` |
| Open PRs | `gh pr list` | exactly one: **#27** (`arena/213a8da6`, provenance outbox), CI **red** (`test`, `python-parity` ×3, `merge-gate`) — independent of this mission |
| Truth gate | `python -m nexus_ai_agent.nagar --check` | `TRUTH GATE: GREEN` |
| Federation gate | `python -m nexus_ai_agent.nagar --federation` | `FEDERATION GATE: GREEN` — `engines=15:operations=15`, `pipeline:NAGAR-GOLDEN-MEDIA-PIPELINE-V1`, `verdict:PASS`, `dag=sha256:c0137e284ce3f21711d59b150849bcaf22a12a5a19dc7647acbb85cc2d06a4a7`, `passport=sha256:eb674f5e9e0796a3fdc5743efd1a1d6aebc240a429a2634b2aba6f4937062def` |
| Federation test slice @ `bb4a329` | `pytest tests/unit/creative/federation/ tests/architecture/test_nef_federation_conformance.py tests/unit/test_nagar_federation_surface.py tests/integration/test_nef_golden_pipelines_e2e.py` | **303 passed** in 15.44 s |
| Full-suite baseline (Phase 0, at `856a0de`) | `scripts/ci_parity.py` | **21452 passed, 47 failed, 74 errors, 174 skipped, 4 deselected / 21747** — failures attributed to missing `ffmpeg`/`ffprobe` (see §7); one flake (`test_federation_pipeline_job_completes_with_a_verified_verdict`) proven green 2× in isolation |

## 2. The eight engines — identity table

Source: `src/nexus_ai_agent/creative/federation/adapters.py` (fleet builder `build_engine_fleet()` at `:2240`).

| Engine | `engine_id` | Operation (`supported_operations[0]`) | Adapter class (line) |
|---|---|---|---|
| AETHEL | `nagar.aethel.director.v1` | `nef.direct.shot_plan` | `AethelDirectorAdapter` (`:457`) |
| TITAN | `nagar.titan.compiler.v1` | `nef.direct.pass_compile` | `TitanPassCompilerAdapter` (`:585`) |
| ATLAS | `nagar.atlas.environment.v1` | `nef.visual.environment_render` | `AtlasEnvironmentAdapter` (`:736`) |
| MORPHEUS | `nagar.morpheus.identity.v1` | `nef.visual.identity_lock` | `MorpheusIdentityAdapter` (`:928`) |
| CHRONOS | `nagar.chronos.continuity.v1` | `nef.temporal.continuity_check` | `ChronosContinuityAdapter` (`:1215`) |
| OMEGA | `nagar.omega.acoustics.v1` | `nef.audio.master` | `OmegaAcousticsAdapter` (`:1535`) |
| VERITAS | `nagar.veritas.court.v1` | `nef.verify.physics_audit` | `VeritasPhysicsCourtAdapter` (`:1695`) |
| PROMETHEUS | `nagar.prometheus.governance.v1` | `nef.verify.governance_seal` | `PrometheusGovernanceAdapter` (`:1830`) |

Plus 7 operational packs (`OperationalPackFederationAdapter`, `:1953`) → **15 manifests / 15 operations** in `default_registry()` (`golden_pipelines.py:588`), live-enumerated this session.

Operation ids are namespaced `nef.*` "so they never collide with the studio core's registered creative operation ids" (`adapters.py:62-64`).

## 3. Reachability matrix — every engine × every surface (the core finding)

Surfaces probed live this session:

| Surface | Entry point | What it actually executes |
|---|---|---|
| CLI | `python -m nexus_ai_agent.nagar --federation` → `_verify_federation()` (`nagar/__main__.py:29,104`) | `run_federation_self_check()` (`self_check.py:92`) → **V1 only** |
| Studio API | `POST /api/studio/v2/federation/execute-golden-pipeline` (`api/studio_federation.py:113`, mounted `studio_web.py:311`); `GET …/status` (`:104`) | **V1 only** — `SUPPORTED_PIPELINES = ("NAGAR-GOLDEN-MEDIA-PIPELINE-V1",)` (`studio_federation.py:36`, pinned by `tests/unit/test_nagar_federation_surface.py:118`) |
| Queue | job type `creative.federation.golden_pipeline` in `worker.default_job_handlers()` (`worker.py:53`) + verifier (`adapters/in_process_job_queue.py:521`) | handler → `run_federation_self_check()` → **V1 only**; **no producer enqueues it** (grep over `src/` finds no caller outside tests — gap G-03) |
| Command Bus | `CapabilityRegistry` via `build_production_registry()` → `register_engine_operations()` (`packs/runtime.py:285-287`) | **94 operations**, of which exactly **6** are engine ops: `audio.omega_verify_media`, `cinema.{veritas,chronos,atlas,morpheus,hyperion}_verify_media` (`engine_capabilities.py:83-88`) — read-only verification, `requires_opt_in=True` |
| Bot | `bot/creative_surface.py`, `bot/handlers.py` | **zero** federation/engine commands (grep `federation|nef.` → no hits) |
| UI | `web/studio_surface/studio.js` (428 lines), `web/static/app.js` (189 lines) | **zero** engine/federation references (grep → no hits) |
| Marketplace bridge | `GET /api/playground-marketplace/federation/verify` (`federation_bridge.py:166`) | **preflight only** — explicitly "never executes an engine" (`federation_bridge.py:14-17`) |
| Python (tests + benchmark) | `run_cinematic_production_pipeline_v2()` (`golden_pipelines.py:1258`) | **all eight engines** — called only from `tests/` and `scripts/benchmark_nef_federation.py` (grep over `src/` outside the federation package → no hits) |

Pipeline composition (verified by reading both runners):

- **V1** `NAGAR-GOLDEN-MEDIA-PIPELINE-V1` nodes: `edit`(pack), `caption`(pack), `master_audio`(**OMEGA**), `continuity`(**CHRONOS**), `delivery`(pack) + Tier-3 checks: **CHRONOS**, **PROMETHEUS**, **VERITAS** (`golden_pipelines.py:913-952`, `:1252-1254`).
- **V2** `NAGAR-CINEMATIC-PRODUCTION-V2` nodes: **AETHEL → TITAN → ATLAS → MORPHEUS → CHRONOS → OMEGA → VERITAS → PROMETHEUS → delivery** (`golden_pipelines.py:1412-1491`).

### Per-engine truth table

| Engine | Exec in production surfaces (CLI/API/Queue) | Exec in V2 (tests/benchmark) | Bus verification capability | Other |
|---|---|---|---|---|
| AETHEL | **NO** | yes | **NO** (not in `ENGINE_CAPABILITIES`) | — |
| TITAN | **NO** | yes | **NO** | — |
| ATLAS | **NO** | yes | yes — `cinema.atlas_verify_media` | port exists (`engine_ports.py:330`) |
| MORPHEUS | **NO** | yes | yes — `cinema.morpheus_verify_media` | marketplace **preflight only** (no execution) |
| CHRONOS | **YES** (V1 node + Tier-3) | yes | yes — `cinema.chronos_verify_media` | — |
| OMEGA | **YES** (V1 `master_audio`) | yes | yes — `audio.omega_verify_media` | — |
| VERITAS | **YES** (V1 Tier-3) | yes | yes — `cinema.veritas_verify_media` | — |
| PROMETHEUS | **YES** (V1 Tier-3) | yes | **NO** (not in `ENGINE_CAPABILITIES`) | marketplace preflight only |

**Headline:** the all-eight V2 pipeline exists and passes, but has *no production caller*; every production surface funnels to V1, which executes only **4 of 8** engines (OMEGA, CHRONOS, VERITAS, PROMETHEUS). AETHEL, TITAN, ATLAS and MORPHEUS are unreachable from any user-facing surface. The eight `nef.*` operations are invisible to the Command Bus, the 70-operation product catalog, and `OPERATION_TRUTH.json` (0 occurrences of `nef.` — verified by parsing the JSON this session).

## 4. Gap register

| # | Gap | Evidence (command → result) | Severity |
|---|---|---|---|
| G-01 | No single canonical path executes all eight engines in production; V2 is test-only | grep `run_cinematic_production_pipeline_v2` in `src/` outside federation package → only `__init__.py` re-export | **P0** |
| G-02 | `nef.*` operations absent from Command Bus registry, product catalog and truth projection | `build_production_registry().list_operations()` → 94 ops, 6 engine ops, 0 `nef.*`; `grep -c 'nef\.' OPERATION_TRUTH.json` → `0`; `grep -c 'nef\.' docs/NAGAR_70_OPERATIONS_TDD.md` → `0` | **P0** |
| G-03 | Queue job type has a handler and a verifier but **no producer** (dead queue path) | grep `creative.federation.golden_pipeline\|FEDERATION_GOLDEN_PIPELINE_JOB_TYPE` over `src/` → only `worker.py`, `worker_adapter.py`, `in_process_job_queue.py` (verifier) | **P0** |
| G-04 | Bus verification covers only 6 engines; **AETHEL, TITAN, PROMETHEUS have no capability** (and HYPERION, which is not one of the eight, does) | `engine_capabilities.py:184-214` (`ENGINE_CAPABILITIES` = omega, veritas, chronos, atlas, morpheus, hyperion) | P1 |
| G-05 | Port asymmetry: `ENGINE_PORT_BUILDERS` has 6 builders — no AETHEL/TITAN/PROMETHEUS port | `engine_ports.py:327-334` | P1 |
| G-06 | No engine availability model — `engine_availability.py` does not exist; no `DECLARED/AVAILABLE/BLOCKED/UNCONFIGURED` states anywhere in `creative/` | `ls src/nexus_ai_agent/creative/engine_availability.py` → *No such file*; grep for the four states → no hits | P1 |
| G-07 | UI has zero engine reachability (no status, no execution) | `grep -n 'federation\|engine' web/studio_surface/studio.js` → no hits | P1 |
| G-08 | Bot has zero engine/federation commands | grep over `bot/` → no hits | P1 |
| G-09 | Marketplace bridge is preflight-only by design (honest, but not execution reachability) | `federation_bridge.py:14-17` | P2 (documented) |
| G-10 | API cannot select V2: `SUPPORTED_PIPELINES` pins V1 | `studio_federation.py:36`; test pin `test_nagar_federation_surface.py:118` | P1 |
| G-11 | Merkle duplication vs. A5 "one canonical core": implementations in **13 files** (canonical `federation/contracts.py:704`; `workbench_orchestrator.py:541` is a second `rfc6962_merkle_root`; `composition/verifier.py:233` is keyed; plus atlas/chronos/veritas/storage copies) | grep `def .*merkle_root` over `src/` → 13 files | P1 (consolidation, not invention) |
| G-12 | Mutation campaigns mutate `src/` **in the main checkout** with restore-only-in-`finally` — a kill mid-campaign corrupts the tree (the 15:31 incident this session) | `tests/mutation/test_w11x_mutations.py:702` (`write_text`), `:735` (`write_bytes` restore); ~40 `scripts/*_mutations.py` share the pattern | **P0 safety** (Wave 7 must run in an isolated worktree + adversarial crash test, per mission) |
| G-13 | Environment: no `ffmpeg`/`ffprobe` on PATH → baseline media failures are environmental; no GPU; Python 3.11.2 vs `mypy python_version = 3.12` | `shutil.which('ffmpeg'/'ffprobe')` → `None`; `torch.cuda.is_available()` → `False` | env (never a pass) |
| G-14 | Board: two **live-but-stale** claims fence shared paths although their PRs are merged — `g1-media-delivery-rebase-20261215` (PR #25 merged) fences `federation/adapters.py`, `self_check.py`, `OPERATION_TRUTH.json`, `docs/README.md` until **2026-12-15T21:54Z**; `task-wave10-merkle…` (PR #26 merged) fences `docs/README.md`, `docs/audits/benchmarks/`, `composition/verifier.py` until **2026-12-16T08:05Z** | `agent_board.py check --files docs/README.md` → exit 1 with both owners; `_claim_live` arithmetic | coordination (work around: local commits, push after expiry) |
| G-15 | Truth ladder: `nef.*` sits entirely outside the L0–L4 ladder; ladder = L0 20 / L1 79 / L3 15 / L4 never-emitted; 20 missing (portrait/scene), 44 runtime-only | parse `OPERATION_TRUTH.json` (`ladder`, `reconciliation`) this session | P1 (Wave 1 matrix) |

## 5. Historical branches — recoverable-engine check

`git fetch` + ancestry + `git diff --name-status origin/main origin/<branch>` per branch:

| Branch | Ancestry | Unique content vs `main` | Verdict |
|---|---|---|---|
| `arena/veritas-neuro-physical-cinema` | **ancestor of main** | 0 files | fully merged — nothing to recover |
| `openhands/nef-engine-federation-and-golden-pipeline` | **ancestor of main** | 0 files | fully merged — the federation itself landed from here |
| `arena/atlas-physical-render-jonswap` | not in main (13 ahead of merge-base) | only `.openhands/memory/*` (engine/test files exist in `main` with *more* content — branch is behind) | no unique engine code |
| `arena/morpheus-3dgs-cranial-rig` | not in main (4 ahead) | only `.openhands/memory/*` (main carries `morpheus_real_media_spine.py` + 15 modules the branch lacks) | no unique engine code |
| `arena/hyperion-vault-speech-color` | not in main (1 ahead) | only `.openhands/memory/*` | no unique engine code |
| `arena/atlas-episodic-causality-lab` | not in main (12 ahead) | only `.openhands/memory/*` (subset of the jonswap history) | no unique engine code |
| `arena/nagar-phase1-hyper-compiler` | not in main (1 ahead of `deab2b3e`) | **real code**: `hyper_compiler/{bulletproof_normalizer,differential_filtergraph_compiler,models,optical_spectral_analyzer}.py` + 7 test files (1686 insertions; main diverged with `segment_cas_dag.py`/`shot_orchestrator.py`) | **recovery candidate** — evaluate in Wave 1+ (TITAN-adjacent filtergraph compiler) |

## 6. Tests and mutation coverage (live counts)

| Scope | Evidence |
|---|---|
| Federation unit | `tests/unit/creative/federation/` — `test_contracts_and_portfolio` 53, `test_dag_compiler_and_adapters` 43, `test_edge_cases` 41, `test_master_verifier_and_ledger` 17, `test_numeric_twins` 16, `test_loudness_pair` 5 (`grep -c 'def test'`) |
| Federation conformance / surface / e2e | `tests/architecture/test_nef_federation_conformance.py` 9; `tests/integration/test_nef_golden_pipelines_e2e.py` 10; plus `tests/unit/test_nagar_federation_surface.py` — **aggregate 303 passed** (§1) |
| Per-engine creative suites | atlas 43 files/1430 tests; veritas 21/375; chronos 19/205; morpheus 4/281; director (AETHEL) 4/68; storyboard_compiler (TITAN-adjacent) 4/105; omega `tests/unit/omega_*` ~10 files; prometheus 6 files under `tests/creative/atlas/` |
| Federation mutation campaign | `scripts/run_nef_federation_mutations.py` — 60 mutants (10 × 6 modules: contracts, registry_and_portfolio, dag_compiler, adapters, master_verifier, golden_pipelines), fail-closed runner with byte-for-byte restore |
| Wave-5 mutation campaign | `tests/mutation/test_w11x_mutations.py` — 34 mutants, in-checkout writes (G-12) |
| Mutation inventory | ~40 campaigns under `scripts/*mutation*` + `Makefile mutations` target |
| Benchmark | `scripts/benchmark_nef_federation.py` — N=3, 6 workloads (W1 portfolio+Kahn, W2 AETHEL+ATLAS+MORPHEUS, W3 OMEGA+CHRONOS, W4 VERITAS+PROMETHEUS, W5 V1 e2e, W6 **V2 e2e**); 4 recorded artifacts `docs/audits/benchmarks/nef_federation_benchmark_*.json` (bound to `head_sha`) |

## 7. Missing dependency and hardware information (never a pass)

| Item | Live value | Consequence |
|---|---|---|
| `ffmpeg` on PATH | `None` (imageio-ffmpeg bundles `ffmpeg-linux-x86_64-v9.0.2` only — **no ffprobe**) | Phase-0 baseline: 47 failed / 74 errors attributed to `ffmpeg_unavailable`/`ffprobe` — **"unverified on this hardware"**, never pass |
| `ffprobe` on PATH | `None` | media verification lanes cannot run end-to-end here |
| GPU | `torch.cuda.is_available()` → `False` (torch 2.15.0+cu132, 2 CPUs, 3.8 GiB RAM) | GPU-dependent paths remain unverified |
| Python | 3.11.2 (repo `mypy python_version = 3.12`; CI matrix 3.10/3.11/3.12) | local mypy ≈ 3.11 semantics |
| `faster-whisper` | not installed | speech lanes unverified |
| Disk | 21 G total, ~8 G used after `.venv` rebuild (`.venv` was wiped between sessions and rebuilt with `--no-cache-dir`) | keep `/tmp/pytest-of-user` cleaned before runs |

## 8. Board ownership claims (live)

- **Mine:** `task-nagar-8e-production-20261215` — claimed this session for `arena/b66f3795-nexus-ai-agent`, generation 1, pushed at `01b4af67`.
- **Foreign live claims touching my paths:** see G-14. `agent_board.py check` for the three planned deliverables (`EIGHT_ENGINE_BASELINE.md`, `EIGHT_ENGINE_TRUTH_MATRIX.md`, `adr/0015-…`) → **exit 0, no overlap**. `docs/README.md` indexing must wait for G-14 expiry (or be pushed together after 2026-12-16T08:05Z).
- Claims ledger carried from Phase 0: 11 confirmed, 2 refuted, 2 stale, 2 unverifiable, 3 partial (see `reports/00_baseline.md`).

## 9. What Wave 0 did **not** do

- No engine, contract, registry, worker, API or test file was modified (only `.agents/board.json` claim + this document).
- No mutation campaign was executed (G-12 isolation prerequisite not yet satisfied).
- No benchmark was re-run (existing N=3 artifacts inventoried, not reproduced).
- Failure counts are quoted from the Phase-0 baseline at `856a0de`; the federation slice was re-run at `bb4a329` (§1).


## 10. Current-main revalidation (2026-12-16; historical sections above are not current)

This section supersedes the Wave-0/Wave-1 claims above wherever they conflict. It revalidates
the **current repository state**, not the old worktree snapshots.

- Repository: `loopyy1x-sudo/nexus-ai-agent`
- Exact base: fetched `main` / `origin/main` = `54786348c3cf0eadd7638708ceb32ee0b96041e0`. The stored projection's `generated.source_revision` is `856a0debe16c88fbc32e2ebd5065a68e1ebb00cf`, a stale generation-metadata value; `--check` intentionally excludes it as nondeterministic and does not certify that it equals the current base.
- Current branch under review: `arena/7f70017b-nexus-ai-agent`; current source before this documentation change: `e4822839c70ec6d579627ca5ea733a5f3f83ad19` (board-claim-only descendant of the base; runtime source unchanged).
- Environment: Python 3.11.2, documented `scripts/bootstrap_dev.sh` virtual environment; CPU execution.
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

| Engine | Registered operation | Canonical API → queue → worker → verifier | Local real-compute integration result | Production certification / user surface |
|---|---|---|---|---|
| AETHEL | `federation.aethel_execute` | Yes; authenticated Studio API enqueues the canonical queue job; verifier registered | `test_all_eight_engines_complete_through_the_queue_with_verified_claims`: `COMPLETED`, engine claim `SUCCEEDED`, queue verifier `PASS` | API reachable; no browser UI/Bot/engine-specific CLI proof; no production-like measurement or L4 certification |
| TITAN | `federation.titan_execute` | Yes; authenticated Studio API enqueues the canonical queue job; verifier registered | `test_all_eight_engines_complete_through_the_queue_with_verified_claims`: `COMPLETED`, engine claim `SUCCEEDED`, queue verifier `PASS` | API reachable; no browser UI/Bot/engine-specific CLI proof; no production-like measurement or L4 certification |
| ATLAS | `federation.atlas_execute` | Yes; authenticated Studio API enqueues the canonical queue job; verifier registered | `test_all_eight_engines_complete_through_the_queue_with_verified_claims`: `COMPLETED`, engine claim `SUCCEEDED`, queue verifier `PASS` | API reachable; no browser UI/Bot/engine-specific CLI proof; no production-like measurement or L4 certification |
| MORPHEUS | `federation.morpheus_execute` | Yes; authenticated Studio API enqueues the canonical queue job; verifier registered | `test_all_eight_engines_complete_through_the_queue_with_verified_claims`: `COMPLETED`, engine claim `SUCCEEDED`, queue verifier `PASS` | API reachable; no browser UI/Bot/engine-specific CLI proof; no production-like measurement or L4 certification |
| CHRONOS | `federation.chronos_execute` | Yes; authenticated Studio API enqueues the canonical queue job; verifier registered | `test_all_eight_engines_complete_through_the_queue_with_verified_claims`: `COMPLETED`, engine claim `SUCCEEDED`, queue verifier `PASS` | API reachable; no browser UI/Bot/engine-specific CLI proof; no production-like measurement or L4 certification |
| OMEGA | `federation.omega_execute` | Yes; authenticated Studio API enqueues the canonical queue job; verifier registered | `test_all_eight_engines_complete_through_the_queue_with_verified_claims`: `COMPLETED`, engine claim `SUCCEEDED`, queue verifier `PASS` | API reachable; no browser UI/Bot/engine-specific CLI proof; no production-like measurement or L4 certification |
| VERITAS | `federation.veritas_execute` | Yes; authenticated Studio API enqueues the canonical queue job; verifier registered | `test_all_eight_engines_complete_through_the_queue_with_verified_claims`: `COMPLETED`, engine claim `SUCCEEDED`, queue verifier `PASS` | API reachable; no browser UI/Bot/engine-specific CLI proof; no production-like measurement or L4 certification |
| PROMETHEUS | `federation.prometheus_execute` | Yes; authenticated Studio API enqueues the canonical queue job; verifier registered | `test_all_eight_engines_complete_through_the_queue_with_verified_claims`: `COMPLETED`, engine claim `SUCCEEDED`, queue verifier `PASS` | API reachable; no browser UI/Bot/engine-specific CLI proof; no production-like measurement or L4 certification |

**Qualification:** the test uses the existing SQLite-backed `InProcessJobQueue` and temporary workspaces; it is local test infrastructure, not a production-durable queue proof. Its outputs and workspaces are not retained after the test. The test explicitly remeasures disk artifacts for ATLAS, CHRONOS and OMEGA; for other engines it checks typed claims and independent verifier evidence, not a retained media file. This is `REAL-COMPUTE` local integration evidence, not `REAL-GITHUB` production execution and not production certification.

The existing truth projection currently classifies these eight operations as L1/runtime-only with no surface entrypoint, while the authenticated Studio API producer and queue path exist. That is a **confirmed conservative projection gap**: its source probe only models creative Telegram/slideshow surfaces, not the Studio federation API. A repair to the generated truth source and projections is deferred in this PR because those generated truth files are under the active recovery PR #32's ownership; changing the source without the generated artifacts would fail the repository truth gate. Do not interpret current L1 as proof the API path is absent, or the observed API path as proof of browser delivery or production durability.

### Reproduction evidence and external limits

| Evidence | Exact command / identifier | Result and classification |
|---|---|---|
| Current operation projection | `PATH="$PWD/.venv/bin:$PATH" make truth-check` | `TRUTH GATE: GREEN`; `STATIC-ONLY` source projection, not execution proof |
| Eight-engine local queue run | `.venv/bin/pytest -q tests/integration/test_federation_engine_execute_queue.py` | `2 passed`; test `test_all_eight_engines_complete_through_the_queue_with_verified_claims`; `REAL-COMPUTE` + temporary `REAL-DISK` |
| Engine/API contract tests | `.venv/bin/pytest -q tests/unit/creative/federation/test_engine_execute_job.py tests/unit/api/test_studio_federation_queue_api.py tests/unit/test_operation_matrix_reconciliation.py tests/architecture/test_operation_truth_gate.py` | `110 passed`; `REAL-COMPUTE` test execution; some assertions are contract/static checks |
| Main CI | GitHub run `49851223250`, SHA `54786348c3cf0eadd7638708ceb32ee0` | required `test` job failed; log download returned EOF, so root cause is `UNVERIFIED` |
| Open PR overlap | live `gh pr list`: #31 and #32 | #31 owns the ongoing federation forensic report and `docs/README.md`; #32 contains the recovery truth projections. Those paths were not edited here (`REAL-GITHUB`) |
| Production/backup | no production runtime or secrets accessed | no claim that production backup/restore, scale-to-zero recovery, or Studio artifact delivery ran (`UNVERIFIED`) |

Timestamp for this revalidation: 2026-12-16T21:49:50Z UTC. The full `make test`, mutation, coverage, benchmark N=3, and CI on a final PR SHA have not yet been run for this documentation-only refresh.
