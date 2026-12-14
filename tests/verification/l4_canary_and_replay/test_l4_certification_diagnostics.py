"""Deterministic refusal diagnostics for L4 certification.

The flaky 3.11 failure in run 47840425453 left only ``certified=False`` in the
log; the gate vector was not retained.  These tests pin the forensic artifact
and one deterministic path into the refusal (zero-variance measured latency).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle as oracle
from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
    ActorRole,
    ActorStatus,
    L4CertificationLedgerStore,
)

ENV_FLAG = "NEXUS_L4_CERT_DIAGNOSTICS"
ENV_PATH = "NEXUS_L4_CERT_DIAGNOSTICS_PATH"


def _latencies(base: float, count: int = 32) -> list[float]:
    return [base + float(i % 5) * 0.15 for i in range(count)]


def _certify(tmp_path: Path):
    db_dir = tmp_path / "db"
    keyring_dir = tmp_path / "keyring"
    db_dir.mkdir()
    keyring_dir.mkdir()
    with L4CertificationLedgerStore(
        db_dir / "diagnostics.sqlite3", keyring_path=keyring_dir / "diagnostics.json"
    ) as store:
        store.upsert_actor("cert-p3", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        store.upsert_actor("app-p3", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
        store.record_approval("color.adjust_exposure", {"clip_asset_id": "asset-1"}, "app-p3")
        return store.certify_operation(
            actor_id="cert-p3",
            operation_id="color.adjust_exposure",
            payload={"clip_asset_id": "asset-1"},
            idempotency_key="idem-p3-diagnostics",
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_latencies(15.0),
            canary_latencies_ms=_latencies(15.1),
        )


def test_zero_variance_certification_emits_complete_gate_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "diagnostics" / "l4-certification-diagnostics.json"
    monkeypatch.setenv(ENV_FLAG, "1")
    monkeypatch.setenv(ENV_PATH, str(artifact))
    # A constant clock makes all three measured trial latencies identical:
    # GUM expanded uncertainty becomes zero, so G6/G10 must refuse.
    monkeypatch.setattr(oracle.time, "perf_counter_ns", lambda: 123456789)

    bundle = _certify(tmp_path)

    assert bundle.certified is False
    assert bundle.proof_verification_ok is False
    assert artifact.is_file(), "a refused certification must leave a forensic artifact"
    payload = json.loads(artifact.read_text(encoding="utf-8"))

    assert payload["schema"] == "l4-certification-diagnostics/v1"
    assert payload["certification_id"] == bundle.certification_id
    assert payload["operation_id"] == "color.adjust_exposure"
    assert payload["actor_id"] == "cert-p3"
    assert payload["idempotency_key"] == "idem-p3-diagnostics"
    assert payload["certified"] is False
    assert payload["prelim_certified"] is False
    assert payload["proof_verification"]["ok"] is False
    assert payload["proof_verification"]["failures"], "proof failures must be named"
    assert payload["gate_map"]["G6"] is False
    assert payload["gate_map"]["G10"] is False
    assert payload["refusing_gates"] == ["G6", "G10"], "the refusal must name its gates"
    assert payload["per_id_path"].endswith(f"{bundle.certification_id}.json")
    assert len(payload["gate_details"]) == 10
    assert any(
        gate["gate_id"] == "G6_INDEPENDENT_VERIFIER_PASS" and gate["passed"] is False
        for gate in payload["gate_details"]
    )
    assert payload["replay"]["trial_count"] == 3
    assert len(payload["measured_trial_latencies_ms"]) == 3
    assert len(set(payload["measured_trial_latencies_ms"])) == 1
    assert len(payload["baseline_latencies_ms"]) == 32
    assert len(payload["canary_latencies_ms"]) == 32
    assert len(payload["canary"]["burn_windows"]) == 2
    assert payload["golden_certificate_summary"]["invoked"] is False
    assert payload["attempt_fencing_token"] > 0


def test_every_refusal_keeps_its_own_artifact_and_an_append_only_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "diagnostics" / "l4-certification-diagnostics.json"
    monkeypatch.setenv(ENV_FLAG, "1")
    monkeypatch.setenv(ENV_PATH, str(artifact))
    monkeypatch.setattr(oracle.time, "perf_counter_ns", lambda: 123456789)

    db_dir = tmp_path / "db"
    keyring_dir = tmp_path / "keyring"
    db_dir.mkdir()
    keyring_dir.mkdir()
    bundles = []
    with L4CertificationLedgerStore(
        db_dir / "diagnostics.sqlite3", keyring_path=keyring_dir / "diagnostics.json"
    ) as store:
        store.upsert_actor("cert-p3", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        store.upsert_actor("app-p3", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
        for index, asset in enumerate(("asset-1", "asset-2"), start=1):
            store.record_approval("color.adjust_exposure", {"clip_asset_id": asset}, "app-p3")
            bundles.append(
                store.certify_operation(
                    actor_id="cert-p3",
                    operation_id="color.adjust_exposure",
                    payload={"clip_asset_id": asset},
                    idempotency_key=f"idem-p3-diagnostics-{index}",
                    canary_observations=600,
                    canary_failures=0,
                    short_window_observations=600,
                    long_window_observations=3600,
                    baseline_latencies_ms=_latencies(15.0),
                    canary_latencies_ms=_latencies(15.1),
                )
            )

    assert [bundle.certified for bundle in bundles] == [False, False]
    per_id_dir = artifact.parent / artifact.stem
    per_id_files = sorted(per_id_dir.glob("*.json"))
    assert len(per_id_files) == 2, "one refusal must never overwrite another's evidence"
    per_id_ids = {
        json.loads(path.read_text(encoding="utf-8"))["certification_id"] for path in per_id_files
    }
    assert per_id_ids == {bundle.certification_id for bundle in bundles}

    aggregate = json.loads(artifact.read_text(encoding="utf-8"))
    assert [entry["certification_id"] for entry in aggregate["refusals"]] == [
        bundle.certification_id for bundle in bundles
    ], "the aggregate must append every refusal, not only the newest"
    assert all(entry["refusing_gates"] for entry in aggregate["refusals"])


def test_diagnostics_are_off_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = tmp_path / "diagnostics" / "must-not-exist.json"
    monkeypatch.delenv(ENV_FLAG, raising=False)
    monkeypatch.setenv(ENV_PATH, str(artifact))
    monkeypatch.setattr(oracle.time, "perf_counter_ns", lambda: 123456789)

    bundle = _certify(tmp_path)

    assert bundle.certified is False
    assert not artifact.exists(), "release default must not write diagnostics"
