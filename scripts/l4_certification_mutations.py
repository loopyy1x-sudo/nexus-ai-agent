#!/usr/bin/env python3
"""Mutation campaign for the L4 certification refusal diagnostics.

Each mutation removes or blanks one forensic field/guard.  The deterministic
zero-variance test must fail (kill) for every mutation; otherwise the artifact
could silently stop explaining a refused certification.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGET = (
    ROOT
    / "src"
    / "nexus_ai_agent"
    / "verification"
    / "l4_canary_and_replay"
    / "l4_certification_orchestrator.py"
)
TEST_TARGET = "tests/verification/l4_canary_and_replay/test_l4_certification_diagnostics.py"
TEST_TIMEOUT_SECONDS = 120


@dataclass(frozen=True)
class Mutation:
    name: str
    old: str
    new: str


MUTATIONS: tuple[Mutation, ...] = (
    Mutation(
        "diagnostics_enabled_flag_inverted",
        "    if not _l4_certification_diagnostics_enabled():\n        return\n",
        "    if _l4_certification_diagnostics_enabled():\n        return\n",
    ),
    Mutation(
        "gate_map_blanked",
        '        "gate_map": dict(gate_map),',
        '        "gate_map": {},',
    ),
    Mutation(
        "proof_failures_blanked",
        '            "failures": list(proof_ver.failures),',
        '            "failures": [],',
    ),
    Mutation(
        "measured_latencies_blanked",
        '        "measured_trial_latencies_ms": measured_trial_latencies_ms,',
        '        "measured_trial_latencies_ms": [],',
    ),
)


def _test_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_tests() -> int:
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", TEST_TARGET],
        cwd=ROOT,
        env=_test_env(),
        check=False,
        timeout=TEST_TIMEOUT_SECONDS,
    )
    return completed.returncode


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    original = TARGET.read_text(encoding="utf-8")
    original_digest = _digest(TARGET)
    baseline = _run_tests()
    if baseline != 0:
        print(f"REFUSED: baseline diagnostics test is red (exit={baseline})")
        return 2

    killed = survived = invalid = 0
    for mutation in MUTATIONS:
        count = original.count(mutation.old)
        if count != 1:
            print(f"NOT_APPLIED {mutation.name}: anchor count={count}")
            invalid += 1
            continue
        TARGET.write_text(original.replace(mutation.old, mutation.new, 1), encoding="utf-8")
        try:
            exit_code = _run_tests()
        finally:
            TARGET.write_text(original, encoding="utf-8")
        if exit_code == 0:
            survived += 1
            print(f"SURVIVED {mutation.name}")
        else:
            killed += 1
            print(f"KILLED   {mutation.name} exit={exit_code}")

    restored = _digest(TARGET) == original_digest
    accepted = killed == len(MUTATIONS) and survived == 0 and invalid == 0 and restored
    print(
        "l4-certification-mutations: "
        f"planned={len(MUTATIONS)} killed={killed} survived={survived} "
        f"invalid={invalid} restored={restored} accepted={accepted}"
    )
    return 0 if accepted else 1


if __name__ == "__main__":
    raise SystemExit(main())
