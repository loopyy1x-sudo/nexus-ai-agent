"""Queue adapters for the NEF federation (golden pipeline + engine execution).

The federation shipped with a large suite and a CLI self-check but no *queued*
caller, so a drain process could not run it at all. This module is the job-side
edge, carrying both federation job types:

* ``creative.federation.golden_pipeline`` — runs
  ``run_federation_self_check`` off the event loop and returns the report in
  the queue's result dialect;
* ``creative.federation.engine_execute`` — executes one flagship engine
  through the canonical chain (queue row → worker → ``build_job_bus`` →
  ``CommandBus.dispatch`` → registered OperationSpec → fleet adapter), which
  is the eight-engine reachability path.

Three properties matter for both:

* **the heavy import stays inside the handler** — a minimal-dependency drain
  process can import this module (and therefore ``worker.default_job_handlers``)
  without pulling in the DAG compiler, the media lanes or the crypto stack;
* **the verdict is re-checked, not trusted** — each verifier independently
  re-validates what the handler claims, so a lying or truncated result cannot
  complete a job;
* **handler failures are typed, engine outcomes are claims** — a payload the
  contract refuses returns ``success=False`` with an error code, while a
  BLOCKED or FAILED *engine* result is a completed execution whose claim the
  verifier re-measures.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from typing import Any

from nexus_ai_agent.jobs.verification import (
    REASON_NO_CLAIM,
    VerificationOutcome,
)

FEDERATION_GOLDEN_PIPELINE_JOB_TYPE = "creative.federation.golden_pipeline"
FEDERATION_ENGINE_EXECUTE_JOB_TYPE = "creative.federation.engine_execute"

#: Typed failure codes (job-failure dialect, never locale keys).
FEDERATION_INVALID_PAYLOAD = "federation_invalid_payload"
FEDERATION_VERDICT_FAILED = "federation_verdict_failed"

#: Verification reason codes (persisted as ``verification_failed:<code>``).
REASON_FEDERATION_VERDICT = "federation_verdict_not_pass"
REASON_FEDERATION_DIGEST = "federation_digest_malformed"
REASON_ENGINE_CLAIM = "federation_engine_claim_invalid"
REASON_ENGINE_ARTIFACT = "federation_engine_artifact_mismatch"
REASON_ENGINE_VANISHED = "federation_engine_artifact_missing"

_SHA256_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
#: Candidate artifact digests are bare hex (``sha256_hex``), unlike the
#: ``sha256:``-prefixed canonical digests of evidence payloads.
_BARE_SHA256 = re.compile(r"^[0-9a-f]{64}$")

_ENGINE_STATUSES = frozenset({"SUCCEEDED", "FAILED", "CANCELLED", "BLOCKED"})
_ENGINE_VERDICTS = frozenset({"PASS", "PARTIAL", "VIOLATED", "UNOBSERVED", "BLOCKED"})
_OUTPUT_CLASSES = frozenset({"PROPOSAL", "PREVIEW", "EXECUTION"})


_REPORT_KEYS = (
    "ok",
    "verdict",
    "dag_digest",
    "passport_digest",
    "engine_count",
    "operation_count",
    "checks",
    "details",
)


def _as_report_dict(report: Mapping[str, Any]) -> dict[str, Any]:
    return {key: report.get(key) for key in _REPORT_KEYS}


async def federation_golden_pipeline_job(payload: dict[str, object]) -> dict[str, object]:
    """Run the federation golden pipeline and report its sealed verdict."""
    workspace_root = payload.get("workspace_root")
    if workspace_root is not None and not isinstance(workspace_root, str):
        return {
            "success": False,
            "error_code": FEDERATION_INVALID_PAYLOAD,
            "reason": "workspace_root must be a string when given",
        }
    keep_workspace = payload.get("keep_workspace", False)
    if not isinstance(keep_workspace, bool):
        return {
            "success": False,
            "error_code": FEDERATION_INVALID_PAYLOAD,
            "reason": "keep_workspace must be a boolean",
        }

    from nexus_ai_agent.creative.federation.self_check import run_federation_self_check

    report = await asyncio.to_thread(
        run_federation_self_check,
        workspace_root=workspace_root,
        keep_workspace=keep_workspace,
    )
    outcome: dict[str, object] = {"success": report.ok, **_as_report_dict(report.to_jcs_dict())}
    if not report.ok:
        outcome["error_code"] = FEDERATION_VERDICT_FAILED
    return outcome


def federation_golden_pipeline_verifier(
    payload: dict[str, object], result: dict[str, object]
) -> VerificationOutcome:
    """Re-validate the sealed verdict the handler claims (reads, never trusts).

    The federation job publishes no file: its artifact *is* the signed report,
    so the independent check is structural — the verdict must be ``PASS``, both
    digests must be well-formed ``sha256:`` digests, and the inventory counts
    must be positive.
    """
    raw: object = result
    if not isinstance(raw, Mapping):
        return VerificationOutcome(
            ok=False, reason_code=REASON_NO_CLAIM, summary={"reason": "result is not a mapping"}
        )
    verdict = result.get("verdict")
    dag_digest = result.get("dag_digest")
    passport_digest = result.get("passport_digest")
    engine_count = result.get("engine_count")
    operation_count = result.get("operation_count")
    checks = result.get("checks")

    if verdict != "PASS":
        return VerificationOutcome(
            ok=False,
            reason_code=REASON_FEDERATION_VERDICT,
            summary={"verdict": verdict},
        )
    for name, digest in (("dag_digest", dag_digest), ("passport_digest", passport_digest)):
        if not isinstance(digest, str) or _SHA256_DIGEST.fullmatch(digest) is None:
            return VerificationOutcome(
                ok=False,
                reason_code=REASON_FEDERATION_DIGEST,
                summary={name: digest},
            )
    for name, count in (("engine_count", engine_count), ("operation_count", operation_count)):
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            return VerificationOutcome(
                ok=False,
                reason_code=REASON_FEDERATION_DIGEST,
                summary={name: count},
            )
    if not isinstance(checks, (list, tuple)) or not checks:
        return VerificationOutcome(
            ok=False,
            reason_code=REASON_NO_CLAIM,
            summary={"checks": checks},
        )

    return VerificationOutcome(
        ok=True,
        reason_code=None,
        summary={
            "job_type": FEDERATION_GOLDEN_PIPELINE_JOB_TYPE,
            "verdict": verdict,
            "dag_digest": dag_digest,
            "passport_digest": passport_digest,
            "engine_count": engine_count,
            "operation_count": operation_count,
            "checks": list(checks),
            "logical_identity": {
                "project_id": payload.get("project_id"),
                "job_id": payload.get("job_id"),
            },
        },
    )


async def federation_engine_execute_job(payload: dict[str, object]) -> dict[str, object]:
    """Execute one flagship engine through the canonical bus chain.

    The chain is the point: this handler never touches an adapter itself.
    It validates the payload against the typed contract, resolves the
    workspace it will own for the duration of the run, and dispatches the
    registered ``federation.<engine>_execute`` operation through
    ``build_job_bus`` — the same bus factory, registry, opt-in policy and
    ``CommandBus`` every other queued capability runs under.

    Failure dialect: a payload the contract refuses returns
    ``success=False`` with ``federation_invalid_payload`` (a retry repeats
    the refusal, so the queue persists it terminal).  Everything else —
    a bus refusal, an adapter crash — propagates so the queue's own
    exception classifier keeps its retry semantics.
    """
    # Heavy imports stay inside the handler (module import must remain
    # cheap for a minimal drain process); the contract itself is light.
    from nexus_ai_agent.creative.federation.engine_contracts import (
        EngineExecuteInput,
    )

    try:
        typed = EngineExecuteInput.model_validate(payload)
        typed.resolved_engine()
    except Exception as exc:  # noqa: BLE001 - a typed refusal, never a crash
        return {
            "success": False,
            "error_code": FEDERATION_INVALID_PAYLOAD,
            "reason": f"{type(exc).__name__}: {exc}"[:500],
        }

    import shutil
    import tempfile

    minted = typed.workspace_root is None
    workspace = typed.workspace_root or tempfile.mkdtemp(prefix="nef-engine-exec-")
    try:
        import hashlib

        from nexus_ai_agent.creative.federation.engine_operations import (
            ENGINE_EXECUTE_OPERATION,
        )
        from nexus_ai_agent.creative.render_jobs import build_job_bus
        from nexus_ai_agent.creative.studio.models import Timeline, TypedCommand, new_project

        # Project identity derives from the submission's own key: stable
        # across a redelivery, safe by construction (hash hex, never the
        # raw key), and ephemeral by design — the engine claim, not the
        # project, is what the job publishes.
        project_id = (
            "fed-exec-" + hashlib.sha256(typed.idempotency_key.encode("utf-8")).hexdigest()[:32]
        )
        project = new_project(
            project_id,
            "federation-engine-execution",
            Timeline(timeline_id="fed-exec-tl", duration_us=0),
        )
        operation = ENGINE_EXECUTE_OPERATION[typed.engine]
        bus = build_job_bus(project, operation=operation)
        # The resolved workspace wins over the payload's (which may be
        # None): the OperationSpec handler must receive the root this
        # handler actually created and will clean up.
        input_data = typed.model_dump()
        input_data["workspace_root"] = workspace
        result = bus.dispatch(
            TypedCommand(
                command_id=f"cmd-{typed.idempotency_key}",
                operation=operation,
                input=input_data,
            )
        )
        return {"success": True, **result.output}
    finally:
        # Only a workspace this handler minted is a workspace it deletes;
        # a producer-named root belongs to the producer, whatever the
        # payload said about keeping it.
        if minted and not typed.keep_workspace:
            shutil.rmtree(workspace, ignore_errors=True)


def federation_engine_execute_verifier(
    payload: dict[str, object], result: dict[str, object]
) -> VerificationOutcome:
    """Re-measure the engine claim the handler publishes (reads, never trusts).

    The independent check has three layers:

    1. the payload must still validate against the typed contract and the
       claim must name exactly that payload's engine;
    2. the claim's structure must be internally coherent — terminal
       status, verdict pairing, digests in their documented spellings,
       and a ``VERIFIED_ARTIFACT`` output class (which engines may never
       emit) refused outright;
    3. while the artifact still exists on disk its bytes are re-hashed
       against the claimed digest and size.  A claim that says the file
       should persist (a producer-named workspace, or ``keep_workspace``)
       but names no existing file fails as vanished; a minted-and-cleaned
       workspace is the documented exception, where the structural claim
       is all that remains by design.
    """
    from pathlib import Path

    from nexus_ai_agent.creative.federation.engine_contracts import (
        EngineExecuteInput,
        manifest_id_for_engine,
    )

    def refuse(reason: str, summary: dict[str, object]) -> VerificationOutcome:
        return VerificationOutcome(
            ok=False,
            reason_code=reason,
            summary={"job_type": FEDERATION_ENGINE_EXECUTE_JOB_TYPE, **summary},
        )

    try:
        typed = EngineExecuteInput.model_validate(payload)
        expected_engine = typed.resolved_engine()
    except Exception as exc:  # noqa: BLE001 - unverifiable payload, not a crash
        return refuse(
            REASON_NO_CLAIM,
            {"reason": f"payload_invalid: {type(exc).__name__}: {exc}"[:300]},
        )
    if not isinstance(result, Mapping):
        # ArtifactVerifier types result as dict, but the guard stays: an
        # untyped caller can hand the registry anything at runtime.
        return refuse(  # type: ignore[unreachable]
            REASON_NO_CLAIM, {"reason": "result is not a mapping"}
        )
    if result.get("success") is not True:
        return refuse(REASON_NO_CLAIM, {"reason": "handler reported no claim"})

    def bad(reason: str, detail: str) -> VerificationOutcome:
        return refuse(
            reason,
            {
                "engine": expected_engine,
                "status": result.get("status"),
                "detail": detail[:300],
            },
        )

    # The payload selects the short id; every claim carries the fleet
    # manifest id (``nagar.<engine>.…``).  The closed translation table
    # is what makes a claim for the wrong engine detectable at all.
    if result.get("engine_id") != manifest_id_for_engine(expected_engine):
        return bad(
            REASON_ENGINE_CLAIM,
            f"claim names engine {result.get('engine_id')!r}, payload selected "
            f"{expected_engine!r} (manifest {manifest_id_for_engine(expected_engine)!r})",
        )
    status = result.get("status")
    if status not in _ENGINE_STATUSES:
        return bad(REASON_ENGINE_CLAIM, f"unknown terminal status {status!r}")
    if result.get("output_class") not in _OUTPUT_CLASSES:
        return bad(
            REASON_ENGINE_CLAIM,
            f"output class {result.get('output_class')!r} is not an engine-emittable class",
        )
    if not isinstance(result.get("execution_key"), str) or not result.get("execution_key"):
        return bad(REASON_ENGINE_CLAIM, "missing deterministic execution_key")
    if not isinstance(result.get("execution_id"), str) or not result.get("execution_id"):
        return bad(REASON_ENGINE_CLAIM, "missing execution_id")
    evidence_digest = result.get("evidence_digest")
    if not isinstance(evidence_digest, str) or _SHA256_DIGEST.fullmatch(evidence_digest) is None:
        return bad(REASON_ENGINE_CLAIM, f"evidence digest {evidence_digest!r} is malformed")
    verdict = result.get("epistemic_verdict")
    if verdict not in _ENGINE_VERDICTS:
        return bad(REASON_ENGINE_CLAIM, f"unknown epistemic verdict {verdict!r}")

    digest = result.get("candidate_artifact_digest")
    size = result.get("candidate_size_bytes")
    artifact_path = result.get("candidate_artifact_path")
    if status == "SUCCEEDED":
        if not isinstance(digest, str) or _BARE_SHA256.fullmatch(digest) is None:
            return bad(REASON_ENGINE_CLAIM, f"SUCCEEDED claim digest {digest!r} is malformed")
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            return bad(REASON_ENGINE_CLAIM, f"SUCCEEDED claim size {size!r} is not positive")
        if not isinstance(artifact_path, str) or not artifact_path:
            return bad(REASON_ENGINE_CLAIM, "SUCCEEDED claim names no artifact path")
        if verdict not in {"PASS", "PARTIAL", "UNOBSERVED"}:
            return bad(
                REASON_ENGINE_CLAIM,
                f"SUCCEEDED status cannot carry verdict {verdict!r}",
            )
        artifact = Path(artifact_path)
        if artifact.is_file():
            data = artifact.read_bytes()
            if len(data) != size:
                return bad(
                    REASON_ENGINE_ARTIFACT,
                    f"artifact is {len(data)} bytes, claim says {size}",
                )
            import hashlib

            measured = hashlib.sha256(data).hexdigest()
            if measured != digest:
                return bad(
                    REASON_ENGINE_ARTIFACT,
                    f"artifact sha256 {measured} does not match claim {digest}",
                )
        else:
            # No file: legitimate only when this run's workspace was minted
            # and cleaned by design.  A producer-named workspace or an
            # explicit keep_workspace means the bytes must still be there.
            should_persist = typed.workspace_root is not None or typed.keep_workspace
            if should_persist:
                return bad(
                    REASON_ENGINE_VANISHED,
                    f"claimed artifact {artifact_path!r} does not exist although "
                    "the workspace must persist",
                )
    else:
        if digest not in (None, ""):
            return bad(
                REASON_ENGINE_CLAIM,
                f"non-SUCCEEDED status {status!r} must not publish a digest",
            )
        if size not in (0, None):
            return bad(
                REASON_ENGINE_CLAIM,
                f"non-SUCCEEDED status {status!r} must not publish bytes",
            )
        if artifact_path not in (None, ""):
            return bad(
                REASON_ENGINE_CLAIM,
                f"non-SUCCEEDED status {status!r} must not publish a path",
            )
        required_verdict = {
            "FAILED": "VIOLATED",
            "BLOCKED": "BLOCKED",
            "CANCELLED": "UNOBSERVED",
        }[status]
        if verdict != required_verdict:
            return bad(
                REASON_ENGINE_CLAIM,
                f"status {status!r} requires verdict {required_verdict!r}, got {verdict!r}",
            )

    return VerificationOutcome(
        ok=True,
        reason_code=None,
        summary={
            "job_type": FEDERATION_ENGINE_EXECUTE_JOB_TYPE,
            "engine_id": expected_engine,
            "status": status,
            "epistemic_verdict": verdict,
            "execution_key": result.get("execution_key"),
            "evidence_digest": evidence_digest,
            "candidate_artifact_digest": digest,
            "artifact_remeasured": bool(
                status == "SUCCEEDED"
                and isinstance(artifact_path, str)
                and Path(artifact_path).is_file()
            ),
        },
    )


__all__ = [
    "FEDERATION_ENGINE_EXECUTE_JOB_TYPE",
    "FEDERATION_GOLDEN_PIPELINE_JOB_TYPE",
    "FEDERATION_INVALID_PAYLOAD",
    "FEDERATION_VERDICT_FAILED",
    "REASON_ENGINE_ARTIFACT",
    "REASON_ENGINE_CLAIM",
    "REASON_ENGINE_VANISHED",
    "REASON_FEDERATION_DIGEST",
    "REASON_FEDERATION_VERDICT",
    "federation_engine_execute_job",
    "federation_engine_execute_verifier",
    "federation_golden_pipeline_job",
    "federation_golden_pipeline_verifier",
]
