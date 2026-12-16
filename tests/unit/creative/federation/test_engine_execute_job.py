"""The engine-execute job: one typed contract, one bus, one verifier.

Wave 4 of the eight-engine reachability mission.  Three layers are pinned
here:

1. **Contract** — the eight flagship engines are a closed set with a
   bijection to their registered operations, a plan that is byte-stable
   per input, and typed refusals for every out-of-set shape.
2. **Registration** — the eight ``federation.<engine>_execute`` specs are
   reachable through ``build_production_registry`` (the composition root
   binds them; the bare pack engine may not import L4 federation — R31)
   with exactly the properties the job depends on (forbid extras,
   deterministic, opt-in, named handler), the fleet manifest table
   matches ``build_engine_fleet()`` byte-for-byte, and the opt-in set on
   the bus matches the closed set.
3. **Job + verifier** — the handler dispatches real compute for **all
   eight** engines (cribbed from the V2 golden pipeline's own
   parameters), mints and cleans its workspace honestly, and the verifier
   re-measures claims: tampering with any claim field fails closed.
"""

from __future__ import annotations

import hashlib
import inspect
import shutil
import tempfile
from pathlib import Path

import pytest

from nexus_ai_agent.creative.federation import worker_adapter
from nexus_ai_agent.creative.federation.adapters import build_engine_fleet
from nexus_ai_agent.creative.federation.contracts import (
    EngineExecutionRequest,
    EngineExecutionResult,
    EngineOutputClass,
    ExecutionStatus,
    VerificationEpistemicState,
    encode_pcm_wav,
    encode_rgb_png,
    sha256_hex,
)
from nexus_ai_agent.creative.federation.engine_contracts import (
    ENGINE_OPERATION,
    FLAGSHIP_ENGINE_IDS,
    FLEET_MANIFEST_ID,
    OPERATION_ENGINE,
    EngineExecuteInput,
    UnknownEngineError,
    manifest_id_for_engine,
    plan_execution,
    result_summary,
)
from nexus_ai_agent.creative.federation.engine_operations import (
    ENGINE_EXECUTE_OPERATION,
    FEDERATION_DOMAIN,
    register_engine_execute_operations,
)
from nexus_ai_agent.creative.federation.worker_adapter import (
    FEDERATION_ENGINE_EXECUTE_JOB_TYPE,
    federation_engine_execute_job,
    federation_engine_execute_verifier,
)
from nexus_ai_agent.creative.production_runtime import build_production_registry
from nexus_ai_agent.creative.render_jobs import (
    FEDERATION_ENGINE_EXECUTION_OPERATIONS,
    build_job_bus,
)
from nexus_ai_agent.creative.studio.capabilities import CapabilityRegistry
from nexus_ai_agent.creative.studio.models import (
    CommandExecutionError,
    Timeline,
    TypedCommand,
    new_project,
)


def _job_bus(operation: str) -> object:
    """The same bus factory the job handler uses, for direct dispatch."""
    project = new_project(
        "fed-test-project",
        "federation-engine-tests",
        Timeline(timeline_id="fed-test-tl", duration_us=0),
    )
    return build_job_bus(project, operation=operation)


# --------------------------------------------------------------------------- #
# Contracts: closed set + stable plan
# --------------------------------------------------------------------------- #
def test_the_flagship_eight_and_the_operation_bijection() -> None:
    """Two closed maps, one per layer: NEF ops (adapter) and registry keys (bus)."""
    assert len(FLAGSHIP_ENGINE_IDS) == 8
    # The adapter layer: engine <-> NEF operation (manifest supported_operations[0]).
    assert set(ENGINE_OPERATION) == set(FLAGSHIP_ENGINE_IDS)
    assert set(OPERATION_ENGINE) == set(ENGINE_OPERATION.values())
    for engine in FLAGSHIP_ENGINE_IDS:
        assert OPERATION_ENGINE[ENGINE_OPERATION[engine]] == engine
    # The bus layer: engine -> registry key, one per flagship, never a NEF op.
    assert set(ENGINE_EXECUTE_OPERATION) == set(FLAGSHIP_ENGINE_IDS)
    for engine in FLAGSHIP_ENGINE_IDS:
        operation_id = ENGINE_EXECUTE_OPERATION[engine]
        assert operation_id == f"federation.{engine}_execute"
        assert operation_id not in OPERATION_ENGINE


def test_the_manifest_table_covers_the_eight() -> None:
    assert set(FLEET_MANIFEST_ID) == set(FLAGSHIP_ENGINE_IDS)
    for engine in FLAGSHIP_ENGINE_IDS:
        assert FLEET_MANIFEST_ID[engine].startswith(f"nagar.{engine}.")


@pytest.mark.parametrize("engine", sorted(FLAGSHIP_ENGINE_IDS))
def test_plan_execution_is_byte_stable_per_input(engine: str) -> None:
    first = EngineExecuteInput(
        engine=engine,
        idempotency_key="stable-1",
        parameters={"x": 1},
        input_asset_paths=("/ws/assets/frame.png",),
        input_asset_digests=("sha256:" + "ab" * 32,),
    )
    second = EngineExecuteInput.model_validate(first.model_dump(mode="json"))
    plan_a = plan_execution(first, project_id="proj-stable", workspace_root="/ws/stable")
    plan_b = plan_execution(second, project_id="proj-stable", workspace_root="/ws/stable")
    assert plan_a == plan_b
    assert plan_a.request == plan_b.request
    assert dict(plan_a.parameters) == dict(plan_b.parameters)


def test_plan_execution_carries_the_identity_the_job_needs() -> None:
    typed = EngineExecuteInput(engine="atlas", idempotency_key="identity-1")
    plan = plan_execution(
        typed,
        project_id="proj-x",
        tenant_id="tenant-y",
        base_revision_id="rev-9",
        workspace_root="/ws/identity",
    )
    request = plan.request
    assert isinstance(request, EngineExecutionRequest)
    # The request carries the NEF operation the adapter compares against
    # (manifest supported_operations[0]), not the registry key the bus
    # dispatched under — both spellings exist, one per layer.
    assert request.operation_id == ENGINE_OPERATION["atlas"]
    assert OPERATION_ENGINE[request.operation_id] == "atlas"
    assert request.execution_id == "exec-identity-1"
    assert request.idempotency_key == "identity-1"
    assert request.project_id == "proj-x"
    assert request.tenant_id == "tenant-y"
    assert request.base_revision_id == "rev-9"
    assert request.authorized_asset_root and request.staging_output_dir


@pytest.mark.parametrize(
    "payload",
    [
        {"engine": "hyperion", "idempotency_key": "k1"},
        {"engine": "nagar.pack.v1", "idempotency_key": "k2"},
        {"engine": "atlas", "idempotency_key": "k3", "extra": 1},
        {"engine": "atlas"},
        {"engine": "atlas", "idempotency_key": ""},
    ],
)
def test_contracts_refuse_every_out_of_set_shape(payload: dict[str, object]) -> None:
    # Shape errors (missing/blank/extra keys) fail validation; an
    # out-of-set engine id fails the closed-set resolution — both are
    # ValueErrors, and both must refuse before anything is planned.
    with pytest.raises((UnknownEngineError, ValueError)):
        typed = EngineExecuteInput.model_validate(payload)
        typed.resolved_engine()


def test_result_summary_is_the_claim_fields_plus_the_candidate_path() -> None:
    claim = EngineExecutionResult(
        execution_id="exec-s1",
        engine_id=FLEET_MANIFEST_ID["atlas"],
        engine_version="1.0.0",
        output_class=EngineOutputClass.PREVIEW,
        status=ExecutionStatus.SUCCEEDED,
        execution_key="sha256:" + "ab" * 32,
        fencing_epoch=1,
        candidate_artifact_path="/ws/staging/frame.png",
        candidate_artifact_digest="cd" * 32,
        candidate_size_bytes=64,
        evidence_digest="sha256:" + "ef" * 32,
        epistemic_verdict=VerificationEpistemicState.PASS,
    )
    summary = result_summary(claim)
    # The projection is the contract's own JCS serialization plus the
    # candidate path — exactly the fields the verifier re-measures.
    assert set(summary) == {
        "execution_id",
        "engine_id",
        "engine_version",
        "output_class",
        "status",
        "execution_key",
        "fencing_epoch",
        "candidate_artifact_path",
        "candidate_artifact_digest",
        "candidate_size_bytes",
        "evidence_digest",
        "epistemic_verdict",
        "quality_score",
        "quality_uncertainty",
        "diagnostics",
    }
    assert summary["candidate_artifact_path"] == "/ws/staging/frame.png"


def test_plan_execution_refuses_to_guess_a_workspace() -> None:
    """No workspace in, no plan out: the producer owns the directory."""
    with pytest.raises(ValueError, match="requires a workspace_root"):
        plan_execution(
            EngineExecuteInput(engine="atlas", idempotency_key="no-root"),
            project_id="proj-x",
            workspace_root=None,
        )


# --------------------------------------------------------------------------- #
# Registration: eight reachable specs with the properties the job depends on
# --------------------------------------------------------------------------- #
def _federation_specs(registry: CapabilityRegistry) -> dict[str, object]:
    return {
        operation_id: registry.get_spec(operation_id)
        for operation_id in registry.list_operations(FEDERATION_DOMAIN)
    }


def test_the_registry_exposes_exactly_the_eight_engine_executes() -> None:
    specs = _federation_specs(build_production_registry())
    assert set(specs) == set(ENGINE_EXECUTE_OPERATION.values())


def test_every_spec_is_forbid_extras_deterministic_and_opt_in() -> None:
    from nexus_ai_agent.creative.studio.capabilities import PermissionLevel

    for operation_id, spec in _federation_specs(build_production_registry()).items():
        assert spec.input_model.model_config.get("extra") == "forbid", operation_id
        assert spec.deterministic is True, operation_id
        assert spec.handler.__name__.startswith("_execute_with_"), operation_id
        assert spec.requires_opt_in is True, operation_id
        assert spec.permission_level is PermissionLevel.IMMEDIATE, operation_id
        assert spec.execution_modes == ("local",), operation_id
        assert spec.external_effects is False, operation_id
        assert spec.required_packs == (), operation_id


def test_register_engine_execute_operations_registers_the_eight() -> None:
    registry = CapabilityRegistry()
    assert register_engine_execute_operations(registry) is registry
    assert len(_federation_specs(registry)) == 8
    # Re-registration is a refused duplicate, never a silent overwrite:
    # two specs claiming one operation id would make the bus's answer
    # depend on registration order.
    with pytest.raises(ValueError, match="duplicate operation"):
        register_engine_execute_operations(registry)


def test_the_fleet_manifest_table_matches_the_real_fleet() -> None:
    """The handler's manifest translation is pinned against the adapters.

    ``EngineExecutionResult.engine_id`` carries the *manifest* id
    (``EngineManifest.engine_id``, e.g. ``nagar.atlas.environment.v1``);
    the verifier must map it back through exactly this table.  The tie
    from short id to manifest runs through the NEF operation each
    flagship adapter uniquely serves, so a renamed manifest, a swapped
    operation or a flagship added or dropped fails here rather than in a
    live claim.
    """
    fleet = build_engine_fleet()
    by_operation = {
        member.manifest.supported_operations[0]: member
        for member in fleet
        if member.manifest.supported_operations
    }
    for engine, nef_operation in ENGINE_OPERATION.items():
        assert nef_operation in by_operation, f"{engine}: no fleet member serves {nef_operation}"
        manifest = by_operation[nef_operation].manifest
        assert manifest.engine_id == FLEET_MANIFEST_ID[engine], (
            f"{engine}: FLEET_MANIFEST_ID says {FLEET_MANIFEST_ID[engine]!r}, "
            f"fleet says {manifest.engine_id!r}"
        )
    # Every flagship manifest id in the table is a real fleet member, and
    # the table covers exactly the eight — no ninth entry, no omission.
    fleet_manifest_ids = {
        member.manifest.engine_id
        for member in fleet
        if member.manifest.supported_operations
        and member.manifest.supported_operations[0] in OPERATION_ENGINE
    }
    assert fleet_manifest_ids == set(FLEET_MANIFEST_ID.values())
    for engine in FLAGSHIP_ENGINE_IDS:
        assert manifest_id_for_engine(engine) == FLEET_MANIFEST_ID[engine]


def test_the_opt_in_set_is_the_closed_eight() -> None:
    # The literal must match the closed operation set exactly: an engine
    # executing outside this set is an experiment, never this job.
    assert FEDERATION_ENGINE_EXECUTION_OPERATIONS == frozenset(ENGINE_EXECUTE_OPERATION.values())
    for operation_id in FEDERATION_ENGINE_EXECUTION_OPERATIONS:
        assert operation_id.startswith("federation.")
        assert operation_id.endswith("_execute")


# --------------------------------------------------------------------------- #
# The job handler: real compute for all eight, honest workspace lifecycle
# --------------------------------------------------------------------------- #
_SHOT_PLAN = [
    {"shot_id": "1A", "camera": [-1.0, -0.6], "frames": 2, "j_cut": "1/48", "l_cut": "0/1"},
    {"shot_id": "1B", "camera": [0.0, -0.8], "frames": 2, "j_cut": "0/1", "l_cut": "0/1"},
    {"shot_id": "1C", "camera": [1.0, -0.5], "frames": 2, "j_cut": "0/1", "l_cut": "1/48"},
]

# Parameters cribbed from the V2 golden pipeline (golden_pipelines.py), the
# one place all eight parameter sets are proven against the adapters.
_ENGINE_PARAMETERS: dict[str, dict[str, object]] = {
    "aethel": {
        "scene_id": "RETURN-PROTOCOL-SC01",
        "axis_normal": [0.0, 1.0],
        "subject_midpoint": [0.0, 0.0],
        "shots": _SHOT_PLAN,
    },
    "titan": {
        "target_duration": "1/4",
        "passes": [
            {
                "pass_id": "story_layout",
                "status": "PROPOSED",
                "duration": "1/4",
                "input_asset_digests": [],
            },
        ],
    },
    "atlas": {"sigma_t_per_m": [0.2, 0.3, 0.15], "width": 24, "height": 12},
    "morpheus": {
        "reference_landmarks": [[0, 0, 0], [0.9, 0, 0], [0, 0.9, 0], [0, 0, 0.9]],
        "posed_landmarks": [[0, 0, 0], [0.9, 0, 0], [0, 0.9, 0], [0, 0, 0.9]],
        "bones": [[0, 1, "9/10"], [0, 2, "9/10"], [0, 3, "9/10"]],
        "width": 32,
        "height": 32,
    },
    "chronos": {"frame_input_indices": [0], "audio_input_index": 1},
    "omega": {"audio_input_index": 0, "target_lufs": -16.0, "tolerance_lu": 0.1},
    "veritas": {
        "law_id": "shadow_light_azimuth_collinearity",
        "measurement": [0.02],
        "covariance": [[4e-6]],
        "jacobian": [1.0],
        "threshold": 0.05,
        "k": 2.0,
    },
    "prometheus": {"pairs": [{"reference_index": 0, "candidate_index": 0, "min_psnr_db": 30.0}]},
}

# Which engines read which input assets (paths + digests must agree with
# the bytes on disk; chronos additionally locks video/audio duration).
_ENGINE_ASSETS: dict[str, tuple[str, ...]] = {
    "aethel": (),
    "titan": ("frame",),
    "atlas": (),
    "morpheus": (),
    "chronos": ("frame", "wav"),
    "omega": ("wav",),
    "veritas": (),
    "prometheus": ("frame",),
}


def _write_assets(workspace: Path) -> dict[str, tuple[str, str]]:
    import math

    assets = workspace / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    frame = encode_rgb_png(8, 8, [bytes([40, 80, 120] * 8) for _ in range(8)])
    # 1/24 s at 48 kHz — chronos requires the video duration to equal the
    # audio duration exactly, and omega refuses silence.
    wav = encode_pcm_wav(
        [int(30000 * math.sin(2 * math.pi * 440 * n / 48000)) for n in range(2000)],
        sample_rate=48000,
    )
    (assets / "frame.png").write_bytes(frame)
    (assets / "tone.wav").write_bytes(wav)
    return {
        "frame": (str(assets / "frame.png"), sha256_hex(frame)),
        "wav": (str(assets / "tone.wav"), sha256_hex(wav)),
    }


def _payload_for(engine: str, workspace: Path, key: str, **overrides: object) -> dict[str, object]:
    refs = _write_assets(workspace)
    parameters = dict(_ENGINE_PARAMETERS[engine])
    if engine == "titan":
        parameters["passes"] = [
            {**parameters["passes"][0], "input_asset_digests": [refs["frame"][1]]},
        ]
    asset_keys = _ENGINE_ASSETS[engine]
    payload: dict[str, object] = {
        "engine": engine,
        "idempotency_key": key,
        "parameters": parameters,
        "input_asset_paths": [refs[k][0] for k in asset_keys],
        "input_asset_digests": [refs[k][1] for k in asset_keys],
        "workspace_root": str(workspace),
        "keep_workspace": True,
    }
    payload.update(overrides)
    return payload


@pytest.mark.parametrize("engine", sorted(FLAGSHIP_ENGINE_IDS))
def test_the_job_executes_real_compute_for_every_flagship(engine: str, tmp_path: Path) -> None:
    import asyncio

    workspace = tmp_path / engine
    (workspace / "staging").mkdir(parents=True)
    result = asyncio.run(
        federation_engine_execute_job(_payload_for(engine, workspace, f"job-{engine}"))
    )

    assert result["success"] is True, result
    assert result["engine_id"] == FLEET_MANIFEST_ID[engine]
    # Identity derives from the submission's key: exec-<key>, byte-stable.
    assert result["execution_id"] == f"exec-job-{engine}"
    assert str(result["execution_key"]).startswith("sha256:")
    assert result["status"] == "SUCCEEDED", result.get("diagnostics")
    assert result["epistemic_verdict"] == "PASS"
    assert result["output_class"] in {"PROPOSAL", "PREVIEW", "EXECUTION"}
    # Claim/artifact consistency for every engine: a named candidate must
    # be real bytes whose digest matches the claim, and an unnamed one
    # must not claim a digest.  (The exact artifact set per engine is
    # engine behaviour; what the job must never do is lie about either.)
    artifact = result["candidate_artifact_path"]
    digest = result["candidate_artifact_digest"]
    if artifact:
        assert str(artifact).startswith(str(workspace))
        assert Path(artifact).is_file()
        assert hashlib.sha256(Path(artifact).read_bytes()).hexdigest() == digest
        assert Path(artifact).stat().st_size == result["candidate_size_bytes"] > 0
    else:
        assert digest in (None, "")
        assert result["candidate_size_bytes"] in (0, None)
    if engine in {"atlas", "chronos", "omega"}:
        # These three are known, code-verified artifact writers (the
        # environment frame, the continuity report, the mastered WAV).
        assert artifact, f"{engine} must write its artifact"


def test_the_job_refuses_unknown_and_malformed_payloads() -> None:
    import asyncio

    refused = asyncio.run(
        federation_engine_execute_job({"engine": "hyperion", "idempotency_key": "k"})
    )
    assert refused["success"] is False
    assert refused["error_code"] == "federation_invalid_payload"

    missing = asyncio.run(federation_engine_execute_job({"engine": "atlas"}))
    assert missing["success"] is False
    assert missing["error_code"] == "federation_invalid_payload"


def test_a_minted_workspace_is_cleaned_unless_explicitly_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import tempfile as tempfile_module

    minted: list[str] = []
    real_mkdtemp = tempfile_module.mkdtemp

    def spy(*args: object, **kwargs: object) -> str:
        path = real_mkdtemp(*args, **kwargs)  # type: ignore[arg-type]
        minted.append(path)
        return path

    monkeypatch.setattr(tempfile_module, "mkdtemp", spy)

    cleaned = asyncio.run(
        federation_engine_execute_job(
            {
                "engine": "atlas",
                "idempotency_key": "mint-clean",
                "parameters": {"sigma_t_per_m": [0.1, 0.1, 0.1]},
                "keep_workspace": False,
            }
        )
    )
    assert cleaned["success"] is True
    assert len(minted) == 1
    assert not Path(minted[0]).exists(), "minted + keep=False must clean up"

    kept = asyncio.run(
        federation_engine_execute_job(
            {
                "engine": "atlas",
                "idempotency_key": "mint-keep",
                "parameters": {"sigma_t_per_m": [0.1, 0.1, 0.1]},
                "keep_workspace": True,
            }
        )
    )
    assert kept["success"] is True
    assert len(minted) == 2
    kept_root = Path(minted[1])
    assert kept_root.exists(), "minted + keep=True must survive for the verifier"
    shutil.rmtree(kept_root, ignore_errors=True)


def test_a_caller_owned_workspace_is_never_deleted_by_the_job(tmp_path: Path) -> None:
    import asyncio

    workspace = tmp_path / "caller-owned"
    (workspace / "staging").mkdir(parents=True)
    payload = _payload_for("atlas", workspace, "caller-ws", keep_workspace=False)
    result = asyncio.run(federation_engine_execute_job(payload))
    assert result["success"] is True
    assert workspace.exists(), "the caller owns the directory; the job never deletes it"


def test_the_operation_field_must_match_the_dispatched_engine() -> None:
    workspace = Path(tempfile.mkdtemp(prefix="mismatch-"))
    try:
        (workspace / "staging").mkdir()
        # The aethel operation receives an input that names atlas: the
        # handler binds exactly one engine and refuses the other with a
        # ValueError, which the bus types as CommandExecutionError.
        bus = _job_bus(ENGINE_EXECUTE_OPERATION["aethel"])
        command = TypedCommand(
            command_id="cmd-mismatch-1",
            operation=ENGINE_EXECUTE_OPERATION["aethel"],
            input={
                "engine": "atlas",
                "idempotency_key": "mismatch-1",
                "workspace_root": str(workspace),
            },
        )
        with pytest.raises(CommandExecutionError, match="names engine"):
            bus.dispatch(command)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def test_a_direct_dispatch_without_a_workspace_is_refused() -> None:
    bus = _job_bus(ENGINE_EXECUTE_OPERATION["atlas"])
    command = TypedCommand(
        command_id="cmd-no-ws-1",
        operation=ENGINE_EXECUTE_OPERATION["atlas"],
        input={"engine": "atlas", "idempotency_key": "no-ws-1"},
    )
    with pytest.raises(CommandExecutionError, match="workspace_root"):
        bus.dispatch(command)


# --------------------------------------------------------------------------- #
# The verifier: re-measure every claim, fail closed on every tamper
# --------------------------------------------------------------------------- #
def _real_success(engine: str = "atlas") -> tuple[dict[str, object], dict[str, object]]:
    import asyncio

    workspace = Path(tempfile.mkdtemp(prefix="verify-"))
    (workspace / "staging").mkdir()
    payload = _payload_for(engine, workspace, f"verify-{engine}")
    result = asyncio.run(federation_engine_execute_job(payload))
    assert result["success"] is True, result
    return payload, dict(result)


def test_the_verifier_accepts_a_real_claim_and_remeasures_it() -> None:
    payload, result = _real_success("omega")
    outcome = federation_engine_execute_verifier(payload, result)
    assert outcome.ok is True, outcome.summary
    assert outcome.reason_code is None
    assert outcome.summary["job_type"] == FEDERATION_ENGINE_EXECUTE_JOB_TYPE
    assert outcome.summary["engine_id"] == "omega"  # short id, from the payload
    assert outcome.summary["artifact_remeasured"] is True
    assert outcome.summary["candidate_artifact_digest"] == result["candidate_artifact_digest"]


def test_the_verifier_fails_closed_on_every_tamper() -> None:
    payload, result = _real_success("atlas")
    claim_invalid = "federation_engine_claim_invalid"

    forged_engine = dict(result, engine_id="nagar.aethel.director.v1")
    outcome = federation_engine_execute_verifier(payload, forged_engine)
    assert outcome.ok is False and outcome.reason_code == claim_invalid

    # A SUCCEEDED claim downgraded to FAILED still publishes its digest.
    forged_status = dict(result, status="FAILED")
    outcome = federation_engine_execute_verifier(payload, forged_status)
    assert outcome.ok is False and outcome.reason_code == claim_invalid

    # SUCCEEDED may only carry PASS/PARTIAL/UNOBSERVED.
    forged_verdict = dict(result, epistemic_verdict="VIOLATED")
    outcome = federation_engine_execute_verifier(payload, forged_verdict)
    assert outcome.ok is False and outcome.reason_code == claim_invalid

    forged_class = dict(result, output_class="VERIFIED_ARTIFACT")
    outcome = federation_engine_execute_verifier(payload, forged_class)
    assert outcome.ok is False and outcome.reason_code == claim_invalid

    forged_key = dict(result, execution_key="")
    outcome = federation_engine_execute_verifier(payload, forged_key)
    assert outcome.ok is False and outcome.reason_code == claim_invalid

    forged_evidence = dict(result, evidence_digest="sha256:zz")
    outcome = federation_engine_execute_verifier(payload, forged_evidence)
    assert outcome.ok is False and outcome.reason_code == claim_invalid

    forged_digest = dict(result, candidate_artifact_digest="0" * 64)
    outcome = federation_engine_execute_verifier(payload, forged_digest)
    assert outcome.ok is False
    assert outcome.reason_code == "federation_engine_artifact_mismatch"


def test_the_verifier_reads_a_vanished_persisted_artifact_as_missing(tmp_path: Path) -> None:
    payload, result = _real_success("atlas")
    artifact = Path(result["candidate_artifact_path"])
    assert artifact.is_file()
    artifact.unlink()
    outcome = federation_engine_execute_verifier(payload, result)
    assert outcome.ok is False
    assert outcome.reason_code == "federation_engine_artifact_missing"


def test_a_cleaned_minted_workspace_is_verified_structurally(tmp_path: Path) -> None:
    import asyncio

    # keep=False ⇒ the job cleaned its minted workspace; the claim is then
    # verified structurally and says so (no file was left to re-measure).
    result = asyncio.run(
        federation_engine_execute_job(
            {
                "engine": "atlas",
                "idempotency_key": "structural-1",
                "parameters": {"sigma_t_per_m": [0.1, 0.1, 0.1]},
                "keep_workspace": False,
            }
        )
    )
    assert result["success"] is True
    # The minted root is never published in the claim (the test above
    # proves the cleanup); what matters here is what the verifier says
    # about a SUCCEEDED claim whose workspace is gone by design.
    payload = {"engine": "atlas", "idempotency_key": "structural-1"}
    outcome = federation_engine_execute_verifier(payload, result)
    assert outcome.ok is True, outcome.summary
    # The structural pass says out loud that no bytes were left to measure.
    assert outcome.summary["artifact_remeasured"] is False
    assert outcome.summary["status"] == "SUCCEEDED"


@pytest.mark.parametrize(
    "result",
    [
        {"success": False, "error_code": "x"},
        {"nonsense": True},
        "not-a-mapping",
        None,
    ],
)
def test_the_verifier_refuses_results_that_are_not_claims(result: object) -> None:
    outcome = federation_engine_execute_verifier(
        {"engine": "atlas", "idempotency_key": "k"}, result
    )
    assert outcome.ok is False
    assert outcome.reason_code == "success_without_artifact_claim"


def test_the_verifier_refuses_an_invalid_payload() -> None:
    payload, result = _real_success("atlas")
    outcome = federation_engine_execute_verifier(
        {"engine": "hyperion", "idempotency_key": "k"}, result
    )
    assert outcome.ok is False
    assert outcome.reason_code == "success_without_artifact_claim"


# --------------------------------------------------------------------------- #
# Producer: the endpoint validates at the edge and enqueues on the one queue
# --------------------------------------------------------------------------- #
class _StubQueue:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, object]]] = []

    async def enqueue(
        self, *, job_type: str, idempotency_key: str, payload: dict[str, object]
    ) -> str:
        self.calls.append((job_type, idempotency_key, payload))
        return "job-stub-1"


def _stub_registry(monkeypatch: pytest.MonkeyPatch) -> _StubQueue:
    from types import SimpleNamespace

    from nexus_ai_agent.api import app as app_module

    queue = _StubQueue()
    registry = SimpleNamespace(queue=queue)
    monkeypatch.setattr(app_module, "get_creative_registry", lambda: registry)
    return queue


def test_the_endpoint_refuses_a_caller_supplied_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    from nexus_ai_agent.api.studio_federation import execute_engine

    queue = _stub_registry(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        asyncio_run(execute_engine({"engine": "atlas", "workspace_root": "/etc"}))
    assert exc.value.status_code == 400
    assert exc.value.detail == "server_owned_workspace"
    assert queue.calls == []


def test_the_endpoint_rejects_an_unknown_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    from nexus_ai_agent.api.studio_federation import execute_engine

    queue = _stub_registry(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        asyncio_run(execute_engine({"engine": "hyperion"}))
    assert exc.value.status_code == 400
    assert exc.value.detail == "invalid_engine_payload"
    assert queue.calls == []


def test_the_endpoint_enqueues_on_the_canonical_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    from nexus_ai_agent.api.studio_federation import execute_engine

    queue = _stub_registry(monkeypatch)
    response = asyncio_run(
        execute_engine({"engine": "atlas", "parameters": {"sigma_t_per_m": [0.1] * 3}})
    )

    assert response["job_id"] == "job-stub-1"
    assert response["engine"] == "atlas"
    assert response["operation"] == ENGINE_EXECUTE_OPERATION["atlas"]
    assert Path(response["workspace_root"]).name.startswith("nef-engine-exec-")
    assert len(queue.calls) == 1
    job_type, idempotency_key, payload = queue.calls[0]
    assert job_type == FEDERATION_ENGINE_EXECUTE_JOB_TYPE
    assert idempotency_key == response["idempotency_key"]
    assert payload["workspace_root"] == response["workspace_root"]
    # The payload is exactly the typed contract plus the minted root.
    EngineExecuteInput.model_validate(
        {key: value for key, value in payload.items() if key != "workspace_root"}
    )


def asyncio_run(coro: object) -> object:
    import asyncio

    return asyncio.run(coro)  # type: ignore[arg-type]


def test_the_job_and_verifier_exports_are_complete() -> None:
    assert worker_adapter.FEDERATION_ENGINE_EXECUTE_JOB_TYPE == FEDERATION_ENGINE_EXECUTE_JOB_TYPE
    assert "federation_engine_execute_job" in worker_adapter.__all__
    assert "federation_engine_execute_verifier" in worker_adapter.__all__
    assert len(worker_adapter.__all__) == 13  # new exports are deliberate
    # The queue's two-input verifier contract (ratchet-checked elsewhere)
    # is visible here too: payload then result.
    params = list(inspect.signature(federation_engine_execute_verifier).parameters)
    assert params == ["payload", "result"]
