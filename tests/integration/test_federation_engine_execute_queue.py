"""Eight flagship engines complete through the real queue, verified.

The reachability proof for Wave 4: every engine is enqueued as a
``creative.federation.engine_execute`` row, drained by
``InProcessJobQueue`` with the default handler and verifier registries,
and only the queue's own independent verification may let the row become
``COMPLETED``.  One refusal case proves the typed-failure dialect dies
terminal instead of retrying a payload the contract will never accept.

The parameter sets are cribbed from the V2 golden pipeline (the one
place all eight are proven against the adapters); the assets are real
PNG/WAV bytes the engines decode.
"""

from __future__ import annotations

import asyncio
import math
import time
from pathlib import Path

from nexus_ai_agent.adapters.in_process_job_queue import (
    InProcessJobQueue,
    default_artifact_verifiers,
)
from nexus_ai_agent.application.ports.job_queue import JobStatus
from nexus_ai_agent.creative.federation.contracts import (
    encode_pcm_wav,
    encode_rgb_png,
    sha256_hex,
)
from nexus_ai_agent.creative.federation.engine_contracts import (
    FLAGSHIP_ENGINE_IDS,
    FLEET_MANIFEST_ID,
)
from nexus_ai_agent.creative.federation.engine_operations import (
    ENGINE_EXECUTE_OPERATION,
)
from nexus_ai_agent.creative.federation.worker_adapter import (
    FEDERATION_ENGINE_EXECUTE_JOB_TYPE,
)
from nexus_ai_agent.worker import default_job_handlers

_TIMEOUT_S = 180

_SHOT_PLAN = [
    {"shot_id": "1A", "camera": [-1.0, -0.6], "frames": 2, "j_cut": "1/48", "l_cut": "0/1"},
    {"shot_id": "1B", "camera": [0.0, -0.8], "frames": 2, "j_cut": "0/1", "l_cut": "0/1"},
    {"shot_id": "1C", "camera": [1.0, -0.5], "frames": 2, "j_cut": "0/1", "l_cut": "1/48"},
]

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

# Code-verified artifact writers: these must re-measure from disk.
_ARTIFACT_ENGINES = frozenset({"atlas", "chronos", "omega"})


def _payload_for(engine: str, workspace: Path, key: str) -> dict[str, object]:
    assets = workspace / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    (workspace / "staging").mkdir(exist_ok=True)
    frame = encode_rgb_png(8, 8, [bytes([40, 80, 120] * 8) for _ in range(8)])
    wav = encode_pcm_wav(
        [int(30000 * math.sin(2 * math.pi * 440 * n / 48000)) for n in range(2000)],
        sample_rate=48000,
    )
    (assets / "frame.png").write_bytes(frame)
    (assets / "tone.wav").write_bytes(wav)
    refs = {
        "frame": (str(assets / "frame.png"), sha256_hex(frame)),
        "wav": (str(assets / "tone.wav"), sha256_hex(wav)),
    }
    parameters = dict(_ENGINE_PARAMETERS[engine])
    if engine == "titan":
        parameters["passes"] = [
            {**parameters["passes"][0], "input_asset_digests": [refs["frame"][1]]},
        ]
    asset_keys = _ENGINE_ASSETS[engine]
    return {
        "engine": engine,
        "idempotency_key": key,
        "parameters": parameters,
        "input_asset_paths": [refs[k][0] for k in asset_keys],
        "input_asset_digests": [refs[k][1] for k in asset_keys],
        "workspace_root": str(workspace),
        "keep_workspace": True,
    }


async def _drain(
    queue: InProcessJobQueue, job_ids: list[str]
) -> dict[str, tuple[JobStatus, dict[str, object] | None]]:
    deadline = time.monotonic() + _TIMEOUT_S
    out: dict[str, tuple[JobStatus, dict[str, object] | None]] = {}
    pending = list(job_ids)
    while pending:
        for job_id in list(pending):
            status = await queue.get_status(job_id)
            if status in (JobStatus.COMPLETED, JobStatus.FAILED_TERMINAL):
                out[job_id] = (status, await queue.get_result(job_id))
                pending.remove(job_id)
        if not pending:
            break
        if time.monotonic() > deadline:
            raise AssertionError(f"jobs still pending after {_TIMEOUT_S}s: {pending}")
        await asyncio.sleep(0.1)
    return out


def test_all_eight_engines_complete_through_the_queue_with_verified_claims(
    tmp_path: Path,
) -> None:
    async def _drive() -> dict[str, tuple[JobStatus, dict[str, object] | None]]:
        queue = InProcessJobQueue(
            tmp_path / "queue.sqlite3",
            handlers=default_job_handlers(),
            artifact_verifiers=default_artifact_verifiers(),
        )
        await queue.acquire_ownership()
        try:
            job_ids: list[str] = []
            jobs: dict[str, str] = {}  # engine -> job_id
            for engine in FLAGSHIP_ENGINE_IDS:
                workspace = tmp_path / "workspaces" / engine
                payload = _payload_for(engine, workspace, f"queue-{engine}")
                job_id = await queue.enqueue(
                    job_type=FEDERATION_ENGINE_EXECUTE_JOB_TYPE,
                    idempotency_key=f"queue-{engine}",
                    payload=payload,
                )
                job_ids.append(job_id)
                jobs[engine] = job_id
            results = await _drain(queue, job_ids)
            return {engine: results[job_id] for engine, job_id in jobs.items()}
        finally:
            await queue.shutdown()

    outcomes = asyncio.run(_drive())

    for engine in FLAGSHIP_ENGINE_IDS:
        status, result = outcomes[engine]
        assert status is JobStatus.COMPLETED, f"{engine}: {status} {result}"
        assert result is not None, engine
        assert result["success"] is True, engine
        assert result["engine_id"] == FLEET_MANIFEST_ID[engine], engine
        assert result["status"] == "SUCCEEDED", (engine, result.get("diagnostics"))
        assert result["epistemic_verdict"] == "PASS", engine

        # The queue's own verification step (not the handler) produced
        # this block; without it the row could not have completed.
        block = result["artifact_verification"]
        assert block["job_type"] == FEDERATION_ENGINE_EXECUTE_JOB_TYPE, engine
        assert block["engine_id"] == engine, engine  # short id, from the payload
        assert block["status"] == "SUCCEEDED", engine
        assert block["epistemic_verdict"] == "PASS", engine
        assert str(block["execution_key"]).startswith("sha256:"), engine

        # The three code-verified artifact writers must have been
        # re-measured from disk by the verifier, not taken on trust.
        if engine in _ARTIFACT_ENGINES:
            assert block["artifact_remeasured"] is True, engine
            artifact = Path(result["candidate_artifact_path"])
            assert artifact.is_file(), engine

        # One bus, one registry: the registry key is derivable per engine.
        assert ENGINE_EXECUTE_OPERATION[engine].startswith("federation."), engine


def test_a_contract_refusal_dies_terminal_instead_of_retrying(tmp_path: Path) -> None:
    async def _drive() -> tuple[JobStatus, dict[str, object] | None]:
        queue = InProcessJobQueue(
            tmp_path / "queue.sqlite3",
            handlers=default_job_handlers(),
            artifact_verifiers=default_artifact_verifiers(),
        )
        await queue.acquire_ownership()
        try:
            job_id = await queue.enqueue(
                job_type=FEDERATION_ENGINE_EXECUTE_JOB_TYPE,
                idempotency_key="queue-bad-payload",
                payload={"engine": "hyperion", "idempotency_key": "queue-bad-payload"},
            )
            deadline = time.monotonic() + _TIMEOUT_S
            while True:
                status = await queue.get_status(job_id)
                if status in (JobStatus.COMPLETED, JobStatus.FAILED_TERMINAL):
                    return status, await queue.get_result(job_id)
                if time.monotonic() > deadline:
                    raise AssertionError(f"bad-payload job still {status} after {_TIMEOUT_S}s")
                await asyncio.sleep(0.1)
        finally:
            await queue.shutdown()

    status, result = asyncio.run(_drive())
    assert status is JobStatus.FAILED_TERMINAL, status
    # The typed-failure dialect is persisted verbatim: a retry would only
    # repeat the same refusal, so the queue classifies it terminal.
    assert result is not None
    assert result["success"] is False
    assert result["error_code"] == "federation_invalid_payload"
