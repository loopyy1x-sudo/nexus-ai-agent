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

import asyncio
import concurrent.futures
import json
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
    DeterministicReplayOracle,
)
from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
    ActorRole,
    L4CertificationBundle,
    L4CertificationLedgerStore,
    StaleCertificationAttemptError,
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


# ---------------------------------------------------------------------------
# Deterministic fencing races: explicit handshakes, never wall-clock sleeps.
#
# The concurrent D11 race in test_f7_f8_d1_d12_complete_proof.py used to sleep
# 50 ms and hope the newer attempt committed first — on a loaded runner it did
# not, and `assert any(StaleCertificationAttemptError)` failed with no product
# defect (both attempts committing first is a *legal* interleaving).  These
# tests pin both legal interleavings, the failure paths, and the diagnostics
# with a handshake that fixes the ordering outright.
# ---------------------------------------------------------------------------


class _FencingRace:
    """Ordered two-attempt interleaving controller for ``certify_operation``.

    Both attempts must clear phase 1 (the post-phase-1 hook fires with the
    fencing token committed and the SQLite lock released).  ``block`` selects
    which role waits for the peer's terminal state inside the hook:

    - ``"older"``: the LOWER token waits until the NEWER attempt has committed,
      so phase-3 stale validation must reject the older attempt;
    - ``"newer"``: the NEWER token waits until the OLDER attempt has committed —
      the opposite legal interleaving where both attempts complete;
    - ``"none"``: pairing only; a free-for-all whose outcome must still be one
      of the two legal shapes;
    - ``"fail-older"``: the older attempt raises inside its hook after pairing
      (worker failure before commit).
    """

    def __init__(self, *, block: str) -> None:
        if block not in {"older", "newer", "none", "fail-older"}:
            raise ValueError(f"unknown block mode: {block!r}")
        self._block = block
        self._lock = threading.Lock()
        self._tokens: dict[int, int] = {}
        self._local = threading.local()
        self.both_phase1 = threading.Event()
        self.older_completed = threading.Event()
        self.newer_completed = threading.Event()

    def hook(self, token: int) -> None:
        with self._lock:
            self._tokens[threading.get_ident()] = token
            paired = len(self._tokens) == 2
        if paired:
            self.both_phase1.set()
        elif not self.both_phase1.wait(timeout=10.0):
            raise RuntimeError("the competing fencing attempt never reached phase 1")
        with self._lock:
            peer = [t for tid, t in self._tokens.items() if tid != threading.get_ident()]
        if len(peer) != 1:
            raise RuntimeError(f"expected two competing attempts, saw {dict(self._tokens)}")
        older = token < peer[0]
        self._local.older = older
        if self._block == "fail-older" and older:
            raise RuntimeError("injected worker failure before commit")
        if self._block == "older" and older and not self.newer_completed.wait(timeout=10.0):
            raise RuntimeError("the newer fencing attempt did not complete first")
        if self._block == "newer" and not older and not self.older_completed.wait(timeout=10.0):
            raise RuntimeError("the older fencing attempt did not complete first")

    def mark_worker_done(self) -> None:
        older = getattr(self._local, "older", None)
        if older is True:
            self.older_completed.set()
        elif older is False:
            self.newer_completed.set()


def _race_store(tmp_path: Path, label: str) -> tuple[L4CertificationLedgerStore, dict[str, Any]]:
    store = L4CertificationLedgerStore(
        tmp_path / label / "ledger.sqlite3",
        keyring_path=tmp_path / label / "keyring.json",
        clock=lambda: FROZEN_CLOCK,
        replay_oracle=DeterministicReplayOracle(trial_latency_provider=_healthy_trial_latency_ns),
    )
    store.register_actor("cert-race", ActorRole.CERTIFIER)
    store.register_actor("appr-race", ActorRole.APPROVER)
    payload: dict[str, Any] = {
        "clip_asset_id": "clip-race",
        "in_point_us": 0,
        "out_point_us": 1_000_000,
    }
    store.record_approval("timeline.trim", payload, approver_id="appr-race")
    return store, payload


def _run_race(
    store: L4CertificationLedgerStore,
    race: _FencingRace,
    idems: tuple[str, str],
    payload: dict[str, Any],
) -> dict[str, Any]:
    def _worker(idem: str) -> Any:
        try:
            return store.certify_operation(
                actor_id="cert-race",
                operation_id="timeline.trim",
                payload=payload,
                canary_observations=600,
                canary_failures=0,
                long_window_observations=3600,
                baseline_latencies_ms=_declared_latencies(10.0),
                canary_latencies_ms=_declared_latencies(10.1),
                idempotency_key=idem,
                on_after_phase1_hook=race.hook,
            )
        finally:
            race.mark_worker_done()

    outcomes: dict[str, Any] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futures = {pool.submit(_worker, idem): idem for idem in idems}
        try:
            for fut in concurrent.futures.as_completed(futures, timeout=60.0):
                idem = futures[fut]
                try:
                    outcomes[idem] = fut.result(timeout=45.0)
                except Exception as exc:  # noqa: BLE001 - the outcome under test
                    outcomes[idem] = exc
        except (TimeoutError, concurrent.futures.TimeoutError):
            raise AssertionError(f"race workers did not terminate: {outcomes!r}") from None
    assert len(outcomes) == len(idems), outcomes
    return outcomes


def _attempt_statuses(
    store: L4CertificationLedgerStore, idems: tuple[str, ...]
) -> dict[tuple[str, int], str]:
    conn = store._open_connection()
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT idempotency_key, attempt_fencing_token, status "
            "FROM l4_certification_attempts "
            "WHERE idempotency_key IN (?, ?) "
            "ORDER BY attempt_fencing_token",
            idems,
        ).fetchall()
    finally:
        conn.close()
    return {
        (str(row["idempotency_key"]), int(row["attempt_fencing_token"])): str(row["status"])
        for row in rows
    }


def _split_outcomes(
    outcomes: dict[str, Any],
) -> tuple[dict[str, StaleCertificationAttemptError], dict[str, L4CertificationBundle]]:
    stale = {k: v for k, v in outcomes.items() if isinstance(v, StaleCertificationAttemptError)}
    bundles = {k: v for k, v in outcomes.items() if isinstance(v, L4CertificationBundle)}
    unexpected = {k: v for k, v in outcomes.items() if k not in stale and k not in bundles}
    assert not unexpected, unexpected
    return stale, bundles


def test_deterministic_fencing_race_rejects_exactly_the_older_attempt(tmp_path: Path) -> None:
    store, payload = _race_store(tmp_path, "primary")
    race = _FencingRace(block="older")
    outcomes = _run_race(store, race, ("idem-race-a", "idem-race-b"), payload)
    stale, bundles = _split_outcomes(outcomes)
    assert len(stale) == 1, outcomes
    assert len(bundles) == 1, outcomes
    rejected = next(iter(stale))
    committed = next(iter(bundles))
    statuses = _attempt_statuses(store, ("idem-race-a", "idem-race-b"))
    assert {idem: status for (idem, _token), status in statuses.items()} == {
        rejected: "FAILED",
        committed: "COMPLETED",
    }
    # No stale side effect: the rejected attempt owns no certification record.
    assert store.get_bundle_by_idempotency_key(rejected) is None
    bundle = store.get_bundle_by_idempotency_key(committed)
    assert bundle is not None and bundle.certified is True


def test_reverse_interleaving_older_commits_first_and_newer_still_succeeds(
    tmp_path: Path,
) -> None:
    store, payload = _race_store(tmp_path, "reverse")
    race = _FencingRace(block="newer")
    outcomes = _run_race(store, race, ("idem-reverse-a", "idem-reverse-b"), payload)
    stale, bundles = _split_outcomes(outcomes)
    assert not stale, outcomes
    assert len(bundles) == 2, outcomes
    assert all(bundle.certified is True for bundle in bundles.values())
    statuses = _attempt_statuses(store, ("idem-reverse-a", "idem-reverse-b"))
    assert sorted(status for status in statuses.values()) == ["COMPLETED", "COMPLETED"]
    assert store.get_bundle_by_idempotency_key("idem-reverse-a") is not None
    assert store.get_bundle_by_idempotency_key("idem-reverse-b") is not None


def test_primary_fencing_interleaving_is_repeatable(tmp_path: Path) -> None:
    for repeat in range(3):
        store, payload = _race_store(tmp_path, f"repeat-{repeat}")
        race = _FencingRace(block="older")
        outcomes = _run_race(
            store, race, (f"idem-repeat-{repeat}-a", f"idem-repeat-{repeat}-b"), payload
        )
        stale, bundles = _split_outcomes(outcomes)
        assert (len(stale), len(bundles)) == (1, 1), (repeat, outcomes)


def test_worker_failure_before_commit_leaves_no_record_and_peer_commits(
    tmp_path: Path,
) -> None:
    store, payload = _race_store(tmp_path, "fail-before-commit")
    race = _FencingRace(block="fail-older")
    outcomes = _run_race(store, race, ("idem-fail-a", "idem-fail-b"), payload)
    failures = {k: v for k, v in outcomes.items() if isinstance(v, RuntimeError)}
    bundles = {k: v for k, v in outcomes.items() if isinstance(v, L4CertificationBundle)}
    stale = {k: v for k, v in outcomes.items() if isinstance(v, StaleCertificationAttemptError)}
    assert not stale, outcomes
    assert len(failures) == 1 and len(bundles) == 1, outcomes
    assert len(failures) + len(bundles) == len(outcomes), outcomes
    failed_idem = next(iter(failures))
    committed_idem = next(iter(bundles))
    statuses = _attempt_statuses(store, ("idem-fail-a", "idem-fail-b"))
    failed_rows = [status for (idem, _token), status in statuses.items() if idem == failed_idem]
    # The hook raised after phase 1 committed: the row may linger IN_PROGRESS
    # (phase-2 bookkeeping never ran) but it must never read COMPLETED.
    assert failed_rows == ["IN_PROGRESS"], statuses
    assert store.get_bundle_by_idempotency_key(failed_idem) is None
    assert store.get_bundle_by_idempotency_key(committed_idem) is not None
    committed_rows = [
        status for (idem, _token), status in statuses.items() if idem == committed_idem
    ]
    assert committed_rows == ["COMPLETED"], statuses


def test_a_rejected_attempt_never_resurrects_and_its_retry_commits_as_a_new_attempt(
    tmp_path: Path,
) -> None:
    store, payload = _race_store(tmp_path, "resurrect")
    race = _FencingRace(block="older")
    idems = ("idem-resurrect-a", "idem-resurrect-b")
    outcomes = _run_race(store, race, idems, payload)
    stale, bundles = _split_outcomes(outcomes)
    assert (len(stale), len(bundles)) == (1, 1), outcomes
    rejected = next(iter(stale))
    statuses_before = _attempt_statuses(store, idems)
    failed_rows = [
        (token, status) for (idem, token), status in statuses_before.items() if idem == rejected
    ]
    assert len(failed_rows) == 1 and failed_rows[0][1] == "FAILED", statuses_before
    failed_token = failed_rows[0][0]
    assert store.get_bundle_by_idempotency_key(rejected) is None

    # A retry with the SAME idempotency key and identical request is a NEW
    # attempt with a higher token: it commits, and the FAILED row is untouched.
    retry = store.certify_operation(
        actor_id="cert-race",
        operation_id="timeline.trim",
        payload=payload,
        canary_observations=600,
        canary_failures=0,
        long_window_observations=3600,
        baseline_latencies_ms=_declared_latencies(10.0),
        canary_latencies_ms=_declared_latencies(10.1),
        idempotency_key=rejected,
    )
    assert retry.certified is True
    statuses_after = _attempt_statuses(store, idems)
    assert statuses_after[(rejected, failed_token)] == "FAILED", statuses_after
    rejected_rows = sorted(
        (token, status) for (idem, token), status in statuses_after.items() if idem == rejected
    )
    assert len(rejected_rows) == 2, statuses_after
    assert rejected_rows[1][1] == "COMPLETED" and rejected_rows[1][0] > failed_token
    bundle = store.get_bundle_by_idempotency_key(rejected)
    assert bundle is not None
    assert bundle.attempt_fencing_token == rejected_rows[1][0]
    assert bundle.certified is True


def test_uncontrolled_concurrent_attempts_only_produce_legal_outcomes(
    tmp_path: Path,
) -> None:
    for iteration in range(4):
        store, payload = _race_store(tmp_path, f"free-for-all-{iteration}")
        race = _FencingRace(block="none")
        idems = (f"idem-free-{iteration}-a", f"idem-free-{iteration}-b")
        outcomes = _run_race(store, race, idems, payload)
        stale, bundles = _split_outcomes(outcomes)
        # Legal shapes only: newer-first => (1 stale, 1 bundle);
        # older-first => (0 stale, 2 bundles).  Anything else is a defect.
        assert (len(stale), len(bundles)) in {(1, 1), (0, 2)}, (iteration, outcomes)
        statuses = _attempt_statuses(store, idems)
        for idem, value in outcomes.items():
            row_statuses = [
                status for (row_idem, _token), status in statuses.items() if row_idem == idem
            ]
            expected = "COMPLETED" if isinstance(value, L4CertificationBundle) else "FAILED"
            assert row_statuses == [expected], (iteration, idem, statuses)
            has_record = store.get_bundle_by_idempotency_key(idem) is not None
            assert has_record == isinstance(value, L4CertificationBundle), (iteration, idem)


def test_certification_from_asyncio_leaves_no_event_loop_residue(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store, payload = _race_store(tmp_path, "asyncio")

    async def _certify_once(index: int) -> L4CertificationBundle:
        return await asyncio.to_thread(
            store.certify_operation,
            actor_id="cert-race",
            operation_id="timeline.trim",
            payload=payload,
            canary_observations=600,
            canary_failures=0,
            long_window_observations=3600,
            baseline_latencies_ms=_declared_latencies(10.0),
            canary_latencies_ms=_declared_latencies(10.1),
            idempotency_key=f"idem-async-{index}",
        )

    first = asyncio.run(_certify_once(0))
    second = asyncio.run(_certify_once(1))
    assert first.certified is True and second.certified is True
    captured = capsys.readouterr()
    assert "Event loop is closed" not in captured.err
    assert "Event loop is closed" not in captured.out


def test_stale_rejection_emits_a_structured_diagnostics_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    artifact = tmp_path / "ci-artifacts" / "l4-certification-diagnostics.json"
    monkeypatch.setenv("NEXUS_L4_CERT_DIAGNOSTICS", "1")
    monkeypatch.setenv("NEXUS_L4_CERT_DIAGNOSTICS_PATH", str(artifact))
    store, payload = _race_store(tmp_path, "stale-diagnostics")
    race = _FencingRace(block="older")
    outcomes = _run_race(store, race, ("idem-diag-a", "idem-diag-b"), payload)
    stale, bundles = _split_outcomes(outcomes)
    assert (len(stale), len(bundles)) == (1, 1), outcomes
    rejected = next(iter(stale))

    data = json.loads(artifact.read_text(encoding="utf-8"))
    events = data.get("stale_rejections")
    assert isinstance(events, list) and len(events) == 1, data
    event = events[0]
    assert event["schema"] == "l4-certification-diagnostics/v1"
    assert event["event"] == "stale_fencing_rejection"
    assert event["outcome"] == "StaleCertificationAttemptError"
    assert event["phase"] == "phase_3_stale_validation"
    assert event["transaction_outcome"] == "rolled_back"
    assert event["attempt_status_at_validation"] == "IN_PROGRESS"
    assert event["attempt_id"] == event["fencing_token"]
    assert isinstance(event["fencing_token"], int) and event["fencing_token"] > 0
    # The conflicting token is the newer, COMPLETED attempt that superseded it.
    assert event["conflicting_token"] > event["fencing_token"]
    assert event["operation_id"] == "timeline.trim"
    assert event["idempotency_key"] == rejected
    assert isinstance(event["worker"], str) and event["worker"]
    assert event["recorded_at"] == FROZEN_CLOCK
    # Diagnostics must never leak the request payload or key material.
    assert "payload" not in event
    assert "baseline_latencies_ms" not in event
