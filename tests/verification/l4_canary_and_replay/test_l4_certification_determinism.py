"""Deterministic L4 certification: the verdict is a function of the measured evidence.

The 3.10 parity flake (main run 48975371853) was not a product defect: G10's SLO
budget and the GUM trial state read the *measured* trial latency, so one
descheduled trial on a loaded runner widened the interval across the 250 ms budget
and refused a healthy bundle.  These tests pin the observation through the
documented seam (``trial_latency_provider`` + ``clock``), prove the pinned verdict
is identical across repeats, and prove the gate still refuses a genuine SLO
violation — the injection must not become a way to buy a green verdict.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
    DeterministicReplayOracle,
)
from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
    ActorRole,
    L4CertificationBundle,
    L4CertificationLedgerStore,
)

FROZEN_CLOCK = "2026-12-12T00:00:00Z"
REPEATS = 5


def _declared_latencies(base: float, count: int = 32) -> list[float]:
    return [base + float(i % 7) * 0.05 + float(i % 3) * 0.01 for i in range(count)]


def _healthy_trial_latency_ns(trial_index: int) -> int:
    return 5_000_000 + trial_index * 100_000


def _slow_outlier_trial_latency_ns(trial_index: int) -> int:
    # One 400 ms trial is a real SLO violation against a 250 ms p95 budget.
    return 400_000_000 if trial_index == 1 else 5_000_000


def _certify(
    tmp_path: Path,
    *,
    trial_latency_ns: Callable[[int], int],
    idempotency_key: str,
    label: str,
) -> tuple[L4CertificationBundle, list[float]]:
    observed_ms: list[float] = []

    def _recorded_provider(trial_index: int) -> int:
        value = trial_latency_ns(trial_index)
        observed_ms.append(value / 1_000_000.0)
        return value

    store = L4CertificationLedgerStore(
        tmp_path / label / "ledger.sqlite3",
        keyring_path=tmp_path / label / "keyring.json",
        clock=lambda: FROZEN_CLOCK,
        replay_oracle=DeterministicReplayOracle(trial_latency_provider=_recorded_provider),
    )
    with store:
        store.register_actor("cert-det", ActorRole.CERTIFIER)
        store.register_actor("appr-det", ActorRole.APPROVER)
        payload = {"clip_asset_id": "clip-det", "in_point_us": 0, "out_point_us": 1_000_000}
        store.record_approval("timeline.trim", payload, approver_id="appr-det")
        bundle = store.certify_operation(
            actor_id="cert-det",
            operation_id="timeline.trim",
            payload=payload,
            canary_observations=600,
            canary_failures=0,
            long_window_observations=3600,
            baseline_latencies_ms=_declared_latencies(10.0),
            canary_latencies_ms=_declared_latencies(10.1),
            idempotency_key=idempotency_key,
        )
    return bundle, observed_ms


def test_frozen_evidence_produces_an_identical_verdict_on_every_repeat(
    tmp_path: Path,
) -> None:
    verdicts: list[tuple[bool, tuple[tuple[str, bool], ...], tuple[float, ...]]] = []
    for repeat in range(REPEATS):
        bundle, observed_ms = _certify(
            tmp_path,
            trial_latency_ns=_healthy_trial_latency_ns,
            idempotency_key=f"idem-deterministic-{repeat}",
            label=f"repeat-{repeat}",
        )
        assert bundle.certified is True, bundle.gate_verdicts
        verdicts.append(
            (bundle.certified, tuple(sorted(bundle.gate_verdicts.items())), tuple(observed_ms))
        )

    assert len(set(verdicts)) == 1, verdicts
    assert verdicts[0][2] == (5.0, 5.1, 5.2), "the injected observation must be the one judged"


def test_a_measured_slo_violation_still_refuses_and_names_the_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "ci-artifacts" / "l4-certification-diagnostics.json"
    monkeypatch.setenv("NEXUS_L4_CERT_DIAGNOSTICS", "1")
    monkeypatch.setenv("NEXUS_L4_CERT_DIAGNOSTICS_PATH", str(artifact))

    bundle, _ = _certify(
        tmp_path,
        trial_latency_ns=_slow_outlier_trial_latency_ns,
        idempotency_key="idem-slow-outlier",
        label="slow",
    )

    assert bundle.certified is False
    assert bundle.gate_verdicts["G10_DEPLOYABLE_USER_OBSERVABLE"] is False
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    assert payload["certification_id"] == bundle.certification_id
    assert "G10" in payload["refusing_gates"]
