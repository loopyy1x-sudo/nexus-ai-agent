"""The golden media queue lane: payload contract, artifact claim, verification.

``creative.federation.golden_media_execute`` is the parameterised golden media
run.  These tests pin the three properties that make it a job rather than a
request handler:

* an unusable payload answers the typed failure dialect instead of raising;
* a successful run leaves a **durable** artifact set behind (the staging
  candidate is not the claim, the ``assets`` copy is);
* the verifier re-measures that set from disk and refuses every way it can be
  wrong — missing, altered, outside the run workspace, unsealed, incomplete.

The pipeline is executed for real (it is deterministic and sub-second); nothing
here stubs the federation to manufacture a pass.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from nexus_ai_agent.creative.federation.media_jobs import (
    FEDERATION_GOLDEN_MEDIA_JOB_TYPE,
    FEDERATION_MEDIA_INVALID_PAYLOAD,
    GoldenMediaExecutionRequest,
    InvalidGoldenMediaPayload,
    federation_golden_media_execute_job,
    federation_golden_media_execute_verifier,
)
from nexus_ai_agent.jobs.verification import (
    REASON_MISSING,
    REASON_OUTSIDE_ROOT,
    REASON_SHA_MISMATCH,
)

_FINGERPRINT = "a" * 64


def _payload(workspace_root: Path, **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "workspace_root": str(workspace_root),
        "project_id": "project-return-protocol",
        "tenant_id": "tenant-nexus",
        "base_revision_id": "rev-0001",
        "target_loudness_lufs": -16.0,
        "frame_count": 6,
        "request_fingerprint": _FINGERPRINT,
    }
    payload.update(overrides)
    return payload


def _run(payload: dict[str, object]) -> dict[str, object]:
    return asyncio.run(federation_golden_media_execute_job(payload))


@pytest.fixture(scope="module")
def executed(tmp_path_factory: pytest.TempPathFactory) -> tuple[dict[str, object], Path]:
    """One real pipeline run, shared by the read-only verification tests."""
    root = tmp_path_factory.mktemp("media-jobs") / _FINGERPRINT
    payload = _payload(root)
    return _run(payload), root


# --------------------------------------------------------------------------- #
# payload contract
# --------------------------------------------------------------------------- #
def test_request_parse_accepts_the_documented_payload(tmp_path: Path) -> None:
    root = tmp_path / _FINGERPRINT
    request = GoldenMediaExecutionRequest.parse(_payload(root))
    assert request.workspace_root == root
    assert request.frame_count == 6
    assert request.target_loudness_lufs == -16.0
    assert request.request_fingerprint == _FINGERPRINT


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("workspace_root", ""),
        ("workspace_root", "relative/path"),
        ("workspace_root", 7),
        ("request_fingerprint", ""),
        ("request_fingerprint", None),
        ("target_loudness_lufs", True),
        ("target_loudness_lufs", "loud"),
        ("target_loudness_lufs", -3.0),
        ("target_loudness_lufs", -60.0),
        ("frame_count", True),
        ("frame_count", 5),
        ("frame_count", 601),
        ("frame_count", 6.0),
        ("project_id", ""),
        ("tenant_id", " "),
        ("base_revision_id", "r" * 129),
    ],
)
def test_request_parse_refuses_an_unusable_payload(
    tmp_path: Path, field: str, value: object
) -> None:
    payload = _payload(tmp_path / _FINGERPRINT)
    payload[field] = value
    with pytest.raises(InvalidGoldenMediaPayload):
        GoldenMediaExecutionRequest.parse(payload)


def test_request_parse_refuses_a_root_that_is_not_the_request_workspace(
    tmp_path: Path,
) -> None:
    """The producer mints ``<root>/federation/<fingerprint>``; anything else is foreign."""
    with pytest.raises(InvalidGoldenMediaPayload, match="scoped to the request fingerprint"):
        GoldenMediaExecutionRequest.parse(_payload(tmp_path))


def test_handler_answers_a_typed_failure_for_an_unusable_payload(tmp_path: Path) -> None:
    """No exception escapes: the queue persists a classified failure, not a crash."""
    result = _run(_payload(tmp_path / _FINGERPRINT, frame_count=1))
    assert result["success"] is False
    assert result["error_code"] == FEDERATION_MEDIA_INVALID_PAYLOAD
    assert "frame_count" in str(result["reason"])


# --------------------------------------------------------------------------- #
# the durable artifact claim
# --------------------------------------------------------------------------- #
def test_handler_seals_a_pass_verdict(executed: tuple[dict[str, object], Path]) -> None:
    result, _root = executed
    assert result["verdict"] == "PASS"
    assert str(result["dag_digest"]).startswith("sha256:")
    assert str(result["passport_digest"]).startswith("sha256:")
    assert result["pipeline"] == "NAGAR-GOLDEN-MEDIA-PIPELINE-V1"


def test_handler_claims_the_durable_asset_not_the_staging_candidate(
    executed: tuple[dict[str, object], Path],
) -> None:
    """``bundle.artifact_path`` is the staging file a cleanup would delete."""
    result, _root = executed
    claimed = Path(str(result["artifact_path"]))
    assert "staging" not in claimed.parts
    assert claimed.parts[-2] == "assets"
    assert claimed.is_file(), "the verified artifact must outlive the handler"


def test_the_claim_matches_the_digest_the_pipeline_sealed(
    executed: tuple[dict[str, object], Path],
) -> None:
    result, _root = executed
    measured = str(result["sha256"])
    assert measured == f"sha256:{result['sealed_artifact_digest']}"
    assert result["size_bytes"] == Path(str(result["artifact_path"])).stat().st_size


def test_handler_reports_the_whole_delivered_set(
    executed: tuple[dict[str, object], Path],
) -> None:
    result, _root = executed
    claimed_set = result["artifact_set"]
    assert isinstance(claimed_set, list)
    assert {entry["output_asset_id"] for entry in claimed_set} == {"master_audio", "caption"}
    for entry in claimed_set:
        path = Path(str(entry["artifact_path"]))
        assert path.is_file()
        assert entry["size_bytes"] == path.stat().st_size
        assert str(entry["sha256"]).startswith("sha256:")


def test_a_failed_run_leaves_no_run_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only an attempt that produced no sealed artifact may be cleaned up."""
    from nexus_ai_agent.creative.federation import golden_pipelines

    def _refuse(*args: object, **kwargs: object) -> None:
        raise golden_pipelines.GoldenPipelineError("node edit failed")

    monkeypatch.setattr(golden_pipelines, "run_golden_media_pipeline_v1", _refuse)
    root = tmp_path / _FINGERPRINT
    with pytest.raises(golden_pipelines.GoldenPipelineError):
        _run(_payload(root))
    assert not list(root.glob("run-*")), "a refused attempt left its workspace behind"


def test_a_sealed_verdict_with_unusable_bytes_is_a_typed_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verdict whose durable bytes disagree is a stable code, not an unclassified crash."""
    from nexus_ai_agent.creative.federation import media_jobs

    def _unusable(request, result):
        raise media_jobs.GoldenMediaArtifactSetError("sealed digest is not on disk")

    monkeypatch.setattr(media_jobs, "_artifact_claims", _unusable)
    root = tmp_path / _FINGERPRINT
    result = _run(_payload(root))
    assert result["success"] is False
    assert result["error_code"] == media_jobs.FEDERATION_MEDIA_ARTIFACT_SET_UNUSABLE
    # The disagreement is the evidence: the run directory is not deleted.
    assert list(root.glob("run-*"))


# --------------------------------------------------------------------------- #
# independent verification
# --------------------------------------------------------------------------- #
def test_verifier_accepts_the_claimed_set(
    executed: tuple[dict[str, object], Path],
) -> None:
    result, root = executed
    outcome = federation_golden_media_execute_verifier(_payload(root), result)
    assert outcome.ok is True
    assert outcome.reason_code is None
    block = outcome.summary
    assert block["status"] == "verified"
    assert block["job_type"] == FEDERATION_GOLDEN_MEDIA_JOB_TYPE
    assert block["sealed_artifact_digest"] == result["sealed_artifact_digest"]
    assert {entry["output_asset_id"] for entry in block["artifact_set"]} == {
        "master_audio",
        "caption",
    }


def test_verifier_refuses_a_missing_artifact(
    executed: tuple[dict[str, object], Path], tmp_path: Path
) -> None:
    result, _root = executed
    claim = dict(result)
    claim["artifact_path"] = str(tmp_path / "gone.otio.json")
    outcome = federation_golden_media_execute_verifier(_payload(tmp_path), claim)
    assert outcome.ok is False
    assert outcome.reason_code == REASON_MISSING


def test_verifier_refuses_an_altered_artifact(
    executed: tuple[dict[str, object], Path], tmp_path: Path
) -> None:
    """Same size, different bytes: only a recomputed digest can catch this."""
    result, _root = executed
    altered = tmp_path / "altered.otio.json"
    original = Path(str(result["artifact_path"])).read_bytes()
    altered.write_bytes(original[:10] + b"X" + original[11:])
    claim = dict(result)
    claim["artifact_path"] = str(altered)
    outcome = federation_golden_media_execute_verifier(_payload(tmp_path), claim)
    assert outcome.ok is False
    assert outcome.reason_code == REASON_SHA_MISMATCH


def test_verifier_refuses_an_artifact_outside_the_run_workspace(
    executed: tuple[dict[str, object], Path], tmp_path: Path
) -> None:
    """A path that escapes ``workspace_root`` is never an artifact of this run."""
    result, _root = executed
    outside = tmp_path / "elsewhere.json"
    outside.write_bytes(Path(str(result["artifact_path"])).read_bytes())
    claim = dict(result)
    claim["artifact_path"] = str(outside)
    outcome = federation_golden_media_execute_verifier(_payload(tmp_path / "root"), claim)
    assert outcome.ok is False
    assert outcome.reason_code == REASON_OUTSIDE_ROOT


def test_verifier_refuses_a_sealed_digest_that_no_longer_matches(
    executed: tuple[dict[str, object], Path],
) -> None:
    """The handler's own words are not evidence: the queue re-derives the seal."""
    result, root = executed
    claim = dict(result)
    claim["sealed_artifact_digest"] = "b" * 64
    outcome = federation_golden_media_execute_verifier(_payload(root), claim)
    assert outcome.ok is False
    assert outcome.reason_code == "federation_sealed_digest_mismatch"


def test_verifier_refuses_a_verdict_that_is_not_pass(
    executed: tuple[dict[str, object], Path],
) -> None:
    result, root = executed
    claim = dict(result)
    claim["verdict"] = "PARTIAL"
    outcome = federation_golden_media_execute_verifier(_payload(root), claim)
    assert outcome.ok is False
    assert outcome.reason_code == "federation_seal_not_pass"


def test_verifier_refuses_an_incomplete_artifact_set(
    executed: tuple[dict[str, object], Path],
) -> None:
    result, root = executed
    claim = dict(result)
    claim["artifact_set"] = []
    outcome = federation_golden_media_execute_verifier(_payload(root), claim)
    assert outcome.ok is False
    assert outcome.reason_code == "federation_artifact_set_incomplete"


def test_verifier_refuses_a_lost_sibling_artifact(executed: tuple[dict[str, object], Path]) -> None:
    """A passport whose referenced caption track vanished is not a completed job."""
    result, root = executed
    claim = dict(result)
    sibling = dict(claim["artifact_set"][0])
    # Inside the run workspace (so containment passes) but no longer on disk.
    sibling["artifact_path"] = str(root / "run-vanished" / "master.wav")
    claim["artifact_set"] = [sibling]
    outcome = federation_golden_media_execute_verifier(_payload(root), claim)
    assert outcome.ok is False
    assert outcome.reason_code == REASON_MISSING


def test_verifier_refuses_a_typed_failure_result(
    executed: tuple[dict[str, object], Path],
) -> None:
    _result, root = executed
    failure: dict[str, Any] = {
        "success": False,
        "error_code": FEDERATION_MEDIA_INVALID_PAYLOAD,
    }
    outcome = federation_golden_media_execute_verifier(_payload(root), failure)
    assert outcome.ok is False
    assert outcome.reason_code == "typed_user_failure"


def test_verifier_refuses_a_claim_with_no_workspace_root(
    executed: tuple[dict[str, object], Path],
) -> None:
    result, _root = executed
    outcome = federation_golden_media_execute_verifier({}, result)
    assert outcome.ok is False
    assert outcome.reason_code == "success_without_artifact_claim"


def test_the_claimed_manifest_is_a_real_otio_document(
    executed: tuple[dict[str, object], Path],
) -> None:
    result, _root = executed
    document = json.loads(Path(str(result["artifact_path"])).read_text(encoding="utf-8"))
    assert document["OTIO_SCHEMA"] == "Timeline.1"
