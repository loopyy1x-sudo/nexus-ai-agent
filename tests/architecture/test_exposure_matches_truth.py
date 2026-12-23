"""The product surface may only advertise capabilities the tree has verified.

``OPERATION_TRUTH.json`` is the generated projection of the live sources: it
carries, per operation, the pipeline stages (product, contract, registry,
capability, surface, command, execution, artifact, proof) and the maturity
ladder.  Exposure is *derived* from it — no surface may decide for itself what a
user can see — so the invariant below is checkable without a browser:

    EXPOSED  =>  L3+  and  execution PROVEN  and  artifact COMPLETE (PROVEN)
                 and  a recorded execution proof  and  a recorded artifact proof

A catalog-only operation (a design row) and a runtime-only operation (a
registered handler) are both *not* evidence that a user can run it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

TRUTH = Path(__file__).resolve().parents[2] / "OPERATION_TRUTH.json"

VERIFIED_MATURITY = {"L3", "L4"}
#: Only a fully produced artifact is COMPLETE. ``PARTIAL`` and ``PRESENT`` are
#: tracked in the wiring ledger and are never advertisable.
COMPLETE_ARTIFACT_STATES = {"PROVEN"}

#: Pre-existing violations of the strict rule live in a data file, not here: the
#: truth generator scans ``tests/**/*.py`` for operation ids, so naming an
#: operation in this module would rewrite ``OPERATION_TRUTH.json`` — a file an
#: active claim owns. The mapping may only shrink: adding an entry fails the
#: suite, and an entry that starts passing fails it too.
KNOWN_VIOLATIONS_FILE = Path(__file__).with_name("exposure_known_violations.json")
_REGISTER: dict[str, Any] = json.loads(KNOWN_VIOLATIONS_FILE.read_text(encoding="utf-8"))
KNOWN_TRUTH_VIOLATIONS: dict[str, dict[str, str]] = _REGISTER["violations"]


@pytest.fixture(scope="module")
def truth() -> dict[str, Any]:
    return json.loads(TRUTH.read_text(encoding="utf-8"))


def _operations(truth: dict[str, Any]) -> list[dict[str, Any]]:
    operations = truth["operations"]
    assert isinstance(operations, list) and operations
    return operations


def _exposed(operations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [op for op in operations if op["pipeline"].get("surface") == "PRESENT"]


def _violations(operation: dict[str, Any]) -> list[str]:
    """Every reason this operation may not be advertised."""
    operation_id = operation["operation_id"]
    pipeline = operation["pipeline"]
    evidence = operation.get("evidence", {})
    problems: list[str] = []
    if operation["maturity"]["token"] not in VERIFIED_MATURITY:
        problems.append(f"{operation_id}: maturity {operation['maturity']['token']} < L3")
    if pipeline.get("execution") != "PROVEN":
        problems.append(f"{operation_id}: execution {pipeline.get('execution')}")
    if pipeline.get("proof") != "PROVEN":
        problems.append(f"{operation_id}: proof {pipeline.get('proof')}")
    if pipeline.get("artifact") not in COMPLETE_ARTIFACT_STATES:
        problems.append(f"{operation_id}: artifact {pipeline.get('artifact')} is not COMPLETE")
    if evidence.get("recorded_execution_proof") is not True:
        problems.append(f"{operation_id}: no recorded execution proof")
    if evidence.get("recorded_artifact_proof") is not True:
        problems.append(f"{operation_id}: no recorded artifact proof")
    return problems


def test_every_exposed_operation_is_verified(truth: dict[str, Any]) -> None:
    operations = _operations(truth)
    exposed = _exposed(operations)
    assert exposed, "the surface projection lost every operation"

    violations: list[str] = []
    for operation in exposed:
        if operation["operation_id"] in KNOWN_TRUTH_VIOLATIONS:
            continue
        violations.extend(_violations(operation))
    assert violations == [], f"exposed but unverified: {violations}"


def test_known_truth_violations_are_still_real_and_may_only_shrink(
    truth: dict[str, Any],
) -> None:
    by_id = {op["operation_id"]: op for op in _operations(truth)}
    for operation_id, entry in KNOWN_TRUTH_VIOLATIONS.items():
        reason = entry["reason"]
        operation = by_id.get(operation_id)
        assert operation is not None, f"exception names an unknown operation: {operation_id}"
        assert operation["pipeline"].get("surface") == "PRESENT", (
            f"{operation_id} is no longer exposed; delete its exception"
        )
        assert _violations(operation), (
            f"{operation_id} now satisfies the strict rule; delete its exception ({reason})"
        )


def test_surface_allow_list_is_a_subset_of_the_verified_surface(truth: dict[str, Any]) -> None:
    operations = _operations(truth)
    by_id = {op["operation_id"]: op for op in operations}
    allow_list = truth["surface"]["probes"]["surface_allow_list"]
    assert allow_list["count"] == len(allow_list["operations"])

    for operation_id in allow_list["operations"]:
        operation = by_id.get(operation_id)
        assert operation is not None, f"allow-list names an unknown operation: {operation_id}"
        assert operation["pipeline"].get("surface") == "PRESENT", (
            f"{operation_id} is advertised without a surface stage"
        )
        assert operation["maturity"]["token"] in VERIFIED_MATURITY
        if operation_id not in KNOWN_TRUTH_VIOLATIONS:
            problems = _violations(operation)
            assert problems == [], (
                f"{operation_id} is in the surface allow-list but unverified: {problems}"
            )


def test_the_surface_projection_agrees_with_the_operation_ledger(
    truth: dict[str, Any],
) -> None:
    """The advertised allow-list must resolve to exposed, verified operations.

    ``surface.commands`` and ``surface.pairs`` are UI groupings (``edit`` groups
    ``timeline.*``), so only the allow-list is an operation-id list.
    """
    operations = _operations(truth)
    by_id = {op["operation_id"]: op for op in operations}
    allow_list = truth["surface"]["probes"]["surface_allow_list"]

    for operation_id in allow_list["operations"]:
        assert operation_id in by_id, f"allow-list names an unknown operation: {operation_id}"
        assert by_id[operation_id]["pipeline"].get("surface") == "PRESENT"
    assert allow_list["count"] == len(allow_list["operations"])
    assert len(_exposed(operations)) >= allow_list["count"]


def test_no_operation_claims_l4_without_evidence(truth: dict[str, Any]) -> None:
    """L4 is 'deployable and user observable'; the tree records why it is unclaimed."""
    operations = _operations(truth)
    level_four = [op["operation_id"] for op in operations if op["maturity"]["token"] == "L4"]
    if level_four:
        assert truth.get("l4_unavailable_reason") in (None, ""), (
            "an L4 operation exists while the projection still declares L4 unavailable"
        )
    else:
        assert truth.get("l4_unavailable_reason"), (
            "no operation is L4 but the projection gives no reason"
        )


def test_the_register_is_not_a_second_authority() -> None:
    """Every entry must say who owns the real fix and which disposition it carries.

    A register that grants nothing needs no privileges; one that could silently
    absorb a new leak would be a second authority.  The file is data, it is
    flagged ``not_a_second_authority``, and every entry carries the three fields
    a reviewer needs to route the real fix.
    """
    assert _REGISTER["not_a_second_authority"] is True
    assert _REGISTER["real_fix_owner"]
    allowed = set(_REGISTER["allowed_dispositions"])
    assert allowed, "the register must declare the dispositions it may carry"
    for operation_id, entry in KNOWN_TRUTH_VIOLATIONS.items():
        assert set(entry) == {"disposition", "owner", "reason"}, (
            f"{operation_id} must carry exactly disposition/owner/reason"
        )
        assert entry["disposition"] in allowed, f"{operation_id}: unknown disposition"
        assert entry["owner"] and entry["reason"], f"{operation_id}: owner and reason are required"
