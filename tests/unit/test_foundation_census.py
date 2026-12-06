"""Tests for the read-only foundation census (``scripts/foundation_census.py``).

The census is a *measurement* tool: it must be deterministic, must assign every
unit exactly one legal status, must reconcile with ``OPERATION_TRUTH.json``, and
must not mutate the tree. These tests pin those properties so a future edit
cannot quietly turn the inventory into a hand-maintained number.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "foundation_census.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("foundation_census_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def census() -> ModuleType:
    return _load()


@pytest.fixture(scope="module")
def payload(census: ModuleType) -> dict:
    return census.build_payload()


def test_payload_is_deterministic(census: ModuleType) -> None:
    """Two builds over the same tree must be byte-identical (no timestamps)."""
    first = json.dumps(census.build_payload(), indent=2, ensure_ascii=False, sort_keys=True)
    second = json.dumps(census.build_payload(), indent=2, ensure_ascii=False, sort_keys=True)
    assert first == second


def test_every_unit_has_a_legal_status(census: ModuleType, payload: dict) -> None:
    legal = set(census.STATUSES)
    offenders = []
    for category in payload["categories"].values():
        for unit in category["units"]:
            if unit["status"] not in legal:
                offenders.append((unit.get("id"), unit["status"]))
    assert not offenders, f"units with an illegal status: {offenders[:10]}"


def test_totals_reconcile_with_units(census: ModuleType, payload: dict) -> None:
    by_status = payload["totals"]["by_status"]
    assert set(by_status) == set(census.STATUSES)
    assert sum(by_status.values()) == payload["totals"]["units"]

    counted = sum(len(cat["units"]) for cat in payload["categories"].values())
    assert counted == payload["totals"]["units"]


def test_operations_reconcile_with_truth(payload: dict) -> None:
    truth = json.loads((REPO_ROOT / "OPERATION_TRUTH.json").read_text(encoding="utf-8"))
    universe = truth["reconciliation"]["universe_count"]
    ops = payload["categories"]["operations"]["units"]
    assert len(ops) == universe
    assert payload["reconciliation"]["match"] is True
    ids = [u["id"] for u in ops]
    assert len(ids) == len(set(ids))


def test_unreachable_modules_report_dynamic_ref_flag(census: ModuleType, payload: dict) -> None:
    """An ORPHAN_UNKNOWN module must carry an explicit dynamic_ref_suspected bool."""
    for unit in payload["categories"]["modules"]["units"]:
        assert isinstance(unit["dynamic_ref_suspected"], bool)
        if unit["status"] == "ORPHAN_UNKNOWN":
            assert unit["dynamic_ref_suspected"] in (True, False)


def test_census_is_read_only(census: ModuleType) -> None:
    """Building the payload must not change any tracked file."""
    before = subprocess.run(
        ["git", "status", "--porcelain"], cwd=REPO_ROOT, capture_output=True, text=True
    ).stdout
    census.build_payload()
    after = subprocess.run(
        ["git", "status", "--porcelain"], cwd=REPO_ROOT, capture_output=True, text=True
    ).stdout
    assert before == after, "the census mutated the working tree"


def test_cli_json_and_markdown(census: ModuleType, tmp_path: Path) -> None:
    json_out = tmp_path / "census.json"
    assert census.main(["--json", "--out", str(json_out)]) == 0
    data = json.loads(json_out.read_text(encoding="utf-8"))
    assert data["schema"] == census.SCHEMA

    md_out = tmp_path / "census.md"
    assert census.main(["--markdown", "--out", str(md_out)]) == 0
    assert "Foundation Census" in md_out.read_text(encoding="utf-8")


def test_cli_default_out_is_markdown_as_documented(census: ModuleType, tmp_path: Path) -> None:
    """``--out`` with no format flag must be Markdown, exactly as the help says."""
    out = tmp_path / "census_default.md"
    assert census.main(["--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert text.lstrip().startswith("# Foundation Census")


def test_atomic_write_leaves_no_temp_files_and_replaces(census: ModuleType, tmp_path: Path) -> None:
    target = tmp_path / "census.json"
    census._atomic_write(target, "first")
    census._atomic_write(target, "second")
    assert target.read_text(encoding="utf-8") == "second"
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith(".census.json.")]
    assert leftovers == []


def test_snapshot_is_pinned_to_a_git_state(payload: dict) -> None:
    snap = payload["snapshot"]
    assert isinstance(snap["commit"], str) and len(snap["commit"]) == 40
    assert isinstance(snap["tree"], str) and len(snap["tree"]) == 40
    assert isinstance(snap["working_tree_dirty"], bool)
    assert "concurrent_change_detected" in snap


def test_routes_never_overclaim_reachability(payload: dict) -> None:
    """Every route carries a basis; reachable ⇒ module-reachable AND mounted."""
    for unit in payload["categories"]["api_routes"]["units"]:
        assert unit["reachability_basis"] in {
            "module_reachable+router_mounted",
            "unreachable_module",
            "router_mount_unverified",
        }
        if unit["status"] == "REGISTERED_AND_REACHABLE":
            assert unit["reachability_basis"] == "module_reachable+router_mounted"


def test_routes_include_add_api_route_registrations(payload: dict) -> None:
    vias = {u.get("via") for u in payload["categories"]["api_routes"]["units"]}
    assert "add_api_route" in vias


def test_telegram_commands_include_dynamic_builders(payload: dict) -> None:
    ids = {u["id"] for u in payload["categories"]["telegram_commands"]["units"]}
    # Registered via build_creative_handlers' returned dict, not a literal call.
    assert {"edit", "caption", "grade"} <= ids


def test_tests_are_an_inventoried_category(payload: dict) -> None:
    cat = payload["categories"]["tests"]
    assert cat["summary"]["count"] > 0
    assert cat["summary"]["runner"] == "pytest"
    assert all(u["category"] == "test" for u in cat["units"])


def test_script_does_not_import_project_code() -> None:
    """No static AND no dynamic (importlib/__import__) import of the project."""
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("nexus_ai_agent"), alias.name
        elif isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("nexus_ai_agent"), node.module
        elif isinstance(node, ast.Call):
            func = node.func
            fname = getattr(func, "id", None) or getattr(func, "attr", None)
            if fname in ("import_module", "__import__") and node.args:
                arg = node.args[0]
                assert not (
                    isinstance(arg, ast.Constant)
                    and isinstance(arg.value, str)
                    and arg.value.startswith("nexus_ai_agent")
                ), "dynamic project import detected"
