"""Static Import Reachability with dead-branch and TYPE_CHECKING pruning.

The AST reachability census follows runtime-relevant static imports from six
production roots and excludes imports hidden behind dead/type-only branches.
A focused runtime assertion also verifies actual worker registration. Reviewed
orphan ceilings are monotonic: new orphans fail closed while later wiring may only
shrink them.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import numbers
from pathlib import Path

import pytest

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "nexus_ai_agent"


def _executable_modules() -> tuple[str, ...]:
    """Every module a user can run directly with ``python -m``.

    A module with an ``if __name__ == "__main__"`` block is an entry point, so
    treating it as an orphan is a measurement error, not a wiring gap. The list
    is discovered, not hard-coded, so a new CLI entry point is credited on the
    commit that adds it.
    """
    found: list[str] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        text = path.read_text(encoding="utf-8", errors="replace")
        if '__name__ == "__main__"' not in text:
            continue
        relative = path.relative_to(SRC_ROOT).with_suffix("")
        parts = list(relative.parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        found.append("nexus_ai_agent." + ".".join(parts))
    return tuple(found)


PRODUCTION_ROOTS = (
    "nexus_ai_agent.api.app",
    "nexus_ai_agent.worker",
    "nexus_ai_agent.creative.studio_typer",
    "nexus_ai_agent.nagar.__main__",
    "nexus_ai_agent.cli",
    *_executable_modules(),
)

# Current, reviewed orphan ceiling. New modules in these scientific packages
# cannot be added here casually: a module must first become statically reachable
# from a production root. W3-B/W3-C should remove names as they wire them.
ORPHAN_CEILING: dict[str, frozenset[str]] = {
    # Wave 7 (production-DR router): every ``creative/audio_engine`` kernel is
    # statically reachable from ``api/app.py`` through the OMEGA+ATLAS unified
    # dispatcher (and, since Stage 5, also through
    # ``creative/studio_workbench/scientific_engine_bridge.py``), so the reviewed
    # orphan inventory for this package is empty. The ceiling is monotonic: the
    # earlier explicit-orphan allowance from PR #353 can only shrink, never grow.
    "creative/audio_engine": frozenset(),
    "creative/storyboard_compiler": frozenset(),
    "creative/hyper_compiler": frozenset(),
    "storage/personal_cloud_vault": frozenset(),
    # ``nexus_ai_agent.selfhood`` itself is reachable: ``agent/self_vitals.py``
    # imports its submodules, which executes the package ``__init__``.
    "selfhood": frozenset(
        {
            "nexus_ai_agent.selfhood.amend",
            "nexus_ai_agent.selfhood.witness",
        }
    ),
}


def _module_name(path: Path) -> str:
    relative = path.relative_to(SRC_ROOT).with_suffix("")
    name = "nexus_ai_agent." + ".".join(relative.parts)
    return name.removesuffix(".__init__")


class _RuntimeImportVisitor(ast.NodeVisitor):
    """Visit imports that can execute, pruning constant-dead and type-only arms."""

    def __init__(self) -> None:
        self.imports: list[ast.Import | ast.ImportFrom] = []

    @staticmethod
    def _type_checking_test(test: ast.expr) -> bool | None:
        if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
            return True
        if (
            isinstance(test, ast.Attribute)
            and test.attr == "TYPE_CHECKING"
            and isinstance(test.value, ast.Name)
            and test.value.id == "typing"
        ):
            return True
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            inner = _RuntimeImportVisitor._type_checking_test(test.operand)
            return None if inner is None else not inner
        return None

    @staticmethod
    def _constant_truth(test: ast.expr) -> bool | None:
        try:
            value = ast.literal_eval(test)
        except (ValueError, TypeError):
            return None
        if isinstance(value, (bool, numbers.Number)):
            return bool(value)
        return None

    def visit_If(self, node: ast.If) -> None:
        type_checking = self._type_checking_test(node.test)
        if type_checking is not None:
            if type_checking:
                return
            for statement in node.body:
                self.visit(statement)
            return
        constant = self._constant_truth(node.test)
        if constant is True:
            for statement in node.body:
                self.visit(statement)
            return
        if constant is False:
            for statement in node.orelse:
                self.visit(statement)
            return
        for statement in (*node.body, *node.orelse):
            self.visit(statement)

    def visit_Import(self, node: ast.Import) -> None:
        self.imports.append(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self.imports.append(node)


def _import_graph() -> tuple[dict[str, ast.Module], dict[str, set[str]]]:
    """Parse every package module and resolve runtime-relevant in-package imports."""
    modules_by_path: dict[str, ast.Module] = {}
    paths_by_name: dict[str, Path] = {}
    for path in sorted(SRC_ROOT.rglob("*.py")):
        name = _module_name(path)
        modules_by_path[name] = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        paths_by_name[name] = path
    known = set(modules_by_path)
    graph: dict[str, set[str]] = {name: set() for name in known}

    for name, tree in modules_by_path.items():
        path = paths_by_name[name]
        visitor = _RuntimeImportVisitor()
        visitor.visit(tree)
        for node in visitor.imports:
            candidates: list[str] = []
            if isinstance(node, ast.Import):
                candidates.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                package = name if path.name == "__init__.py" else name.rpartition(".")[0]
                base = (
                    importlib.util.resolve_name("." * node.level + (node.module or ""), package)
                    if node.level
                    else (node.module or "")
                )
                candidates.append(base)
                candidates.extend(
                    f"{base}.{alias.name}" for alias in node.names if alias.name != "*"
                )

            for candidate in candidates:
                resolved = candidate
                while resolved and resolved not in known:
                    resolved = resolved.rpartition(".")[0]
                if not resolved:
                    continue
                graph[name].add(resolved)
                # Importing ``pkg.sub`` executes ``pkg/__init__.py`` first, so a
                # package is reachable whenever any of its submodules is. Without
                # this, a package's public surface is invisible to the census and
                # a re-export there can never satisfy a reachability requirement.
                package = resolved.rpartition(".")[0]
                while package and package in known:
                    graph[name].add(package)
                    package = package.rpartition(".")[0]
    return modules_by_path, graph


def _production_reachable(graph: dict[str, set[str]]) -> set[str]:
    reachable: set[str] = set()
    pending = list(PRODUCTION_ROOTS)
    while pending:
        current = pending.pop()
        if current in reachable or current not in graph:
            continue
        reachable.add(current)
        pending.extend(graph[current] - reachable)
    return reachable


def test_production_reachability_ratchet_has_no_new_scientific_orphans() -> None:
    modules, graph = _import_graph()
    reachable = _production_reachable(graph)

    assert set(PRODUCTION_ROOTS) <= set(modules), "a production root disappeared"
    for subsystem, ceiling in ORPHAN_CEILING.items():
        prefix = "nexus_ai_agent." + subsystem.replace("/", ".")
        package_modules = {
            module for module in modules if module == prefix or module.startswith(prefix + ".")
        }
        actual_orphans = package_modules - reachable
        unexpected = actual_orphans - ceiling
        assert not unexpected, (
            f"W3-A reachability ratchet: new unwired module(s) in {subsystem}: "
            f"{sorted(unexpected)}; wire them to a production root or justify and ratchet "
            "the reviewed ceiling explicitly."
        )
        # Exact ratchet: a module that gets wired must also leave the ceiling,
        # otherwise the reviewed inventory silently over-states the orphans.
        assert actual_orphans == ceiling, (
            f"W3-A ratchet inventory mismatch for {subsystem}: "
            f"actual={sorted(actual_orphans)} ceiling={sorted(ceiling)}; "
            "remove wired modules from ORPHAN_CEILING"
        )


def test_critical_render_verification_and_approval_modules_are_production_reachable() -> None:
    modules, graph = _import_graph()
    reachable = _production_reachable(graph)
    required = {
        "nexus_ai_agent.creative.storyboard_jobs",
        "nexus_ai_agent.creative.materializer",
        "nexus_ai_agent.creative.artifact_verifier",
        "nexus_ai_agent.creative.artifact_passport",
        "nexus_ai_agent.creative.artifact_download",
        "nexus_ai_agent.nagar.ibpc.approval",
        # Bounded causal analysis over the canonical CausalGraph: reachable only
        # through the `nexus_ai_agent.memory` package surface, so a dropped
        # re-export must fail here rather than silently orphan the module again.
        "nexus_ai_agent.memory.causal_graph",
    }
    assert required <= set(modules)
    assert required <= reachable, (
        f"critical production modules are unwired: {sorted(required - reachable)}"
    )


class _WorkerFunctionVisitor(ast.NodeVisitor):
    """Find the registration function without traversing arbitrary syntax trees."""

    def __init__(self) -> None:
        self.functions: list[ast.FunctionDef | ast.AsyncFunctionDef] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if node.name == "default_job_handlers":
            self.functions.append(node)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        if node.name == "default_job_handlers":
            self.functions.append(node)
        self.generic_visit(node)


def test_worker_ast_registers_storyboard_render_job() -> None:
    """AST confirms the composition function exists; its runtime mapping proves wiring."""
    modules, _graph = _import_graph()
    worker_ast = modules["nexus_ai_agent.worker"]
    visitor = _WorkerFunctionVisitor()
    visitor.visit(worker_ast)
    assert len(visitor.functions) == 1, "worker must define default_job_handlers exactly once"

    import sys
    from types import ModuleType
    from unittest.mock import patch

    from nexus_ai_agent.creative.storyboard_jobs import storyboard_render_job
    from nexus_ai_agent.worker import default_job_handlers

    # Stub unrelated handlers so this reachability test stays offline and only
    # the storyboard registration under test is imported from its real module.
    render_stub = ModuleType("nexus_ai_agent.creative.render_jobs")
    render_stub.__dict__["creative_render_job"] = object()
    slideshow_stub = ModuleType("nexus_ai_agent.creative.slideshow.worker_adapter")
    slideshow_stub.__dict__["slideshow_render_job"] = object()
    with patch.dict(
        sys.modules,
        {
            "nexus_ai_agent.creative.render_jobs": render_stub,
            "nexus_ai_agent.creative.slideshow.worker_adapter": slideshow_stub,
        },
    ):
        handlers = default_job_handlers()
    assert handlers.get("storyboard_render") is storyboard_render_job, (
        'default_job_handlers() must map "storyboard_render" to the live storyboard handler'
    )


def test_storyboard_registration_ratchet_kills_missing_mapping_mutant() -> None:
    """Deleting the worker mapping makes the same registration invariant fail."""
    import sys
    from types import ModuleType
    from typing import Any
    from unittest.mock import patch

    worker_path = SRC_ROOT / "worker.py"
    mutated = ast.parse(worker_path.read_text(encoding="utf-8"), filename=str(worker_path))
    function = next(
        node
        for node in mutated.body
        if isinstance(node, ast.FunctionDef) and node.name == "default_job_handlers"
    )
    returned = next(
        node.value
        for node in ast.walk(function)
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Dict)
    )
    retained = [
        (key, value)
        for key, value in zip(returned.keys, returned.values, strict=True)
        if not (isinstance(key, ast.Constant) and key.value == "storyboard_render")
    ]
    assert len(retained) + 1 == len(returned.keys), "mutation must remove exactly one mapping"
    returned.keys = [key for key, _value in retained]
    returned.values = [value for _key, value in retained]
    ast.fix_missing_locations(mutated)

    namespace: dict[str, Any] = {"__name__": "nexus_ai_agent.worker_mutant"}
    exec(compile(mutated, str(worker_path), "exec"), namespace)
    render_stub = ModuleType("nexus_ai_agent.creative.render_jobs")
    render_stub.__dict__["creative_render_job"] = object()
    slideshow_stub = ModuleType("nexus_ai_agent.creative.slideshow.worker_adapter")
    slideshow_stub.__dict__["slideshow_render_job"] = object()
    storyboard_stub = ModuleType("nexus_ai_agent.creative.storyboard_jobs")
    storyboard_stub.__dict__["storyboard_render_job"] = object()
    with patch.dict(
        sys.modules,
        {
            "nexus_ai_agent.creative.render_jobs": render_stub,
            "nexus_ai_agent.creative.slideshow.worker_adapter": slideshow_stub,
            "nexus_ai_agent.creative.storyboard_jobs": storyboard_stub,
        },
    ):
        mutant_handlers = namespace["default_job_handlers"]()

    assert isinstance(mutant_handlers, dict)
    assert "storyboard_render" not in mutant_handlers, (
        "the mutation should reproduce the missing production registration"
    )
    # This is exactly the assertion used by the production reachability test:
    # with the mapping deleted it must reject the mutant.
    with pytest.raises(AssertionError, match="must map"):
        assert mutant_handlers.get("storyboard_render") is storyboard_stub.storyboard_render_job, (
            'default_job_handlers() must map "storyboard_render" to the live storyboard handler'
        )


def test_runtime_import_visitor_prunes_unreachable_import_mutant() -> None:
    """A syntactic import in a literal-dead branch must not wire a module into the graph."""
    tree = ast.parse(
        "if False:\n    import nexus_ai_agent.creative.unwired_mutant\n"
        "if True:\n    import nexus_ai_agent.creative.live_handler\n"
    )
    visitor = _RuntimeImportVisitor()
    visitor.visit(tree)
    imported = {
        alias.name
        for node in visitor.imports
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert imported == {"nexus_ai_agent.creative.live_handler"}


# ── Package-wide wiring inventory ───────────────────────────────────────
#
# ``ORPHAN_CEILING`` above only constrains five subsystems.  The gate below
# constrains the *whole* package: a production module that no used import reaches
# from a production root is an island, and every island must be listed in
# ``tests/architecture/wiring_inventory.json`` with a disposition, an owner and a
# reason.  The list is monotonic — wiring a module removes its entry, and adding a
# module that nothing reaches fails here instead of landing silently.
#
# "Reached by an import" is not enough: a bare ``import x`` that never uses ``x``,
# and a ``from a import b`` re-exported through ``__all__``, both make a module
# *look* wired while nothing calls it (the anti-gaming rule).  The reachability
# used here therefore only follows imports whose bound name is actually used.

WIRING_INVENTORY = Path(__file__).with_name("wiring_inventory.json")
ALLOWED_DISPOSITIONS = frozenset(
    {
        "WIRE_ACTIVE",
        "WIRE_GATED",
        "WIRE_VIA_ADAPTER",
        "RECONCILE",
        "RESERVED_CONTRACT",
        "FALSE_POSITIVE_ROOT",
    }
)


def _resolve_module(name: str, graph: dict[str, set[str]]) -> str | None:
    """Longest module prefix of ``name`` that exists in the graph."""
    candidate = name
    while candidate:
        if candidate in graph:
            return candidate
        candidate = candidate.rsplit(".", 1)[0] if "." in candidate else ""
    return None


def _bound_names(node: ast.Import | ast.ImportFrom, current_module: str) -> list[tuple[str, str]]:
    """``(bound_name, absolute_target)`` pairs for one import statement."""
    if isinstance(node, ast.Import):
        return [(alias.asname or alias.name.split(".")[0], alias.name) for alias in node.names]
    if node.level:
        parts = current_module.split(".")
        base = ".".join(parts[: len(parts) - node.level])
        module = f"{base}.{node.module}" if node.module else base
    else:
        module = node.module or ""
    return [
        (alias.asname or alias.name, module if alias.name == "*" else f"{module}.{alias.name}")
        for alias in node.names
    ]


def _used_names(tree: ast.Module) -> set[str]:
    used: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            used.add(node.id)
        elif isinstance(node, ast.Attribute):
            root: ast.expr = node
            while isinstance(root, ast.Attribute):
                root = root.value
            if isinstance(root, ast.Name):
                used.add(root.id)
    return used


def _used_import_graph() -> tuple[dict[str, ast.Module], dict[str, set[str]]]:
    """Import graph that only follows imports whose bound name is actually used."""
    trees, graph = _import_graph()
    pruned: dict[str, set[str]] = {}
    for module, targets in graph.items():
        tree = trees.get(module)
        if tree is None:
            pruned[module] = set(targets)
            continue
        used = _used_names(tree)
        kept: set[str] = set()
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                continue
            for bound, target in _bound_names(node, module):
                if bound == "*" or bound in used:
                    resolved = _resolve_module(target, graph)
                    if resolved is not None:
                        kept.add(resolved)
        pruned[module] = kept
    return trees, pruned


def _reachable(graph: dict[str, set[str]]) -> set[str]:
    reachable: set[str] = set()
    pending = [root for root in PRODUCTION_ROOTS if root in graph]
    while pending:
        current = pending.pop()
        if current in reachable:
            continue
        reachable.add(current)
        pending.extend(t for t in graph.get(current, ()) if t not in reachable)
    return reachable


def _unwired_modules() -> set[str]:
    _, graph = _used_import_graph()
    return set(graph) - _reachable(graph)


def _inventory() -> dict[str, dict[str, object]]:
    return json.loads(WIRING_INVENTORY.read_text(encoding="utf-8"))["modules"]


def test_every_unwired_module_is_in_the_inventory_and_vice_versa() -> None:
    inventory = _inventory()
    measured = _unwired_modules()
    missing = sorted(measured - set(inventory))
    stale = sorted(set(inventory) - measured)
    assert missing == [], (
        "production modules that no used import reaches and that the inventory does not "
        f"record: {missing}; wire them or add them with a disposition and a reason"
    )
    assert stale == [], f"inventory entries that are now wired (delete them): {stale}"


def test_every_inventory_entry_is_a_reviewed_decision() -> None:
    for module, entry in _inventory().items():
        assert entry.get("disposition") in ALLOWED_DISPOSITIONS, (
            f"{module}: disposition {entry.get('disposition')!r} is not allowed"
        )
        for field in ("owner", "reason"):
            assert str(entry.get(field) or "").strip(), f"{module}: missing {field}"
        assert isinstance(entry.get("fake_consumer"), bool), (
            f"{module}: fake_consumer must be stated explicitly"
        )
        relative = Path(*module.split(".")[1:])
        assert (SRC_ROOT / relative).with_suffix(".py").exists() or (
            SRC_ROOT / relative / "__init__.py"
        ).exists(), f"{module}: inventory names a module that does not exist"


def _fake_consumers() -> set[str]:
    """Unwired modules whose only inbound imports from a reachable module are unused."""
    _, naive_graph = _import_graph()
    _, used_graph = _used_import_graph()
    naive_reach = _reachable(naive_graph)
    used_reach = _reachable(used_graph)
    fake: set[str] = set()
    for module in _unwired_modules():
        inbound_naive = {
            source
            for source, targets in naive_graph.items()
            if module in targets and source in naive_reach
        }
        inbound_used = {
            source
            for source, targets in used_graph.items()
            if module in targets and source in used_reach
        }
        if inbound_naive and not inbound_used:
            fake.add(module)
    return fake


def test_no_module_counts_as_wired_through_an_unused_import() -> None:
    """A bare import or an ``__all__`` re-export is not a consumer.

    A module is a *fake consumer* when something reachable imports it but never
    uses the bound name: the module looks wired while nothing calls it.  Such a
    module must be inventoried with ``fake_consumer: true`` so the claim is
    visible instead of implied.
    """
    fake = _fake_consumers()
    inventory = _inventory()
    for module in sorted(fake):
        entry = inventory.get(module)
        assert entry is not None, f"{module} is imported but never used and is not inventoried"
        assert entry.get("fake_consumer") is True, (
            f"{module} is imported but never used; mark fake_consumer: true"
        )
    mislabelled = sorted(
        module
        for module, entry in inventory.items()
        if entry.get("fake_consumer") is True and module not in fake
    )
    assert mislabelled == [], (
        f"inventory claims a fake consumer that is now genuinely used: {mislabelled}"
    )


ISLAND_STATES = {
    "WIRED_AND_PROVEN",
    "WIRE_GATED",
    "RESERVED_CONTRACT",
    "BLOCKED_BY",
    "UNWIRED_OPEN",
}


def _island_rows() -> dict[str, dict[str, str]]:
    import csv

    path = Path(__file__).parent / "island_decision_table.csv"
    with path.open(encoding="utf-8") as fh:
        return {row["module"]: row for row in csv.DictReader(fh)}


def test_every_unwired_module_has_an_island_decision_row() -> None:
    """The ledger and the measurement must name the same modules.

    A module that is measured unwired and has no decision row would be an island
    nobody decided about; a row for a module that is now wired is a stale claim.
    """
    rows = _island_rows()
    measured = _unwired_modules()
    assert sorted(measured - set(rows)) == [], (
        f"unwired modules with no decision row: {sorted(measured - set(rows))}"
    )
    assert sorted(set(rows) - measured) == [], (
        "decision rows for modules that are no longer unwired (delete the row): "
        f"{sorted(set(rows) - measured)}"
    )


def test_every_island_row_lands_in_exactly_one_allowed_state() -> None:
    for module, row in _island_rows().items():
        state = row.get("status") or row["state"]
        assert state in ISLAND_STATES, f"{module}: state {state!r} is not one of the four"
        assert row["mechanism"].strip(), f"{module}: no mechanism"
        assert row["canonical_owner"].strip(), f"{module}: no canonical owner"
        if state == "BLOCKED_BY":
            assert row["blocked_by"].strip(), f"{module}: BLOCKED_BY without a blocker"
        else:
            assert not row["blocked_by"].strip(), f"{module}: a non-blocked row names a blocker"
        assert row["exposure"] in {"GATED_HIDDEN", "LAB_ONLY", "NOT_EXPOSED"}, (
            f"{module}: exposure {row['exposure']!r} would advertise an unwired module"
        )


def test_no_island_row_claims_a_wiring_the_census_cannot_see() -> None:
    """``WIRED_AND_PROVEN`` must be measured, never declared.

    If the census still counts the module as unwired, the row may not claim it is
    wired; the only honest rows for an unwired module are the three gated states.
    """
    rows = _island_rows()
    measured = _unwired_modules()
    liars = [
        m
        for m in measured
        if (rows.get(m, {}).get("status") or rows.get(m, {}).get("state")) == "WIRED_AND_PROVEN"
    ]
    assert liars == [], f"rows claim a wiring the census does not see: {liars}"
