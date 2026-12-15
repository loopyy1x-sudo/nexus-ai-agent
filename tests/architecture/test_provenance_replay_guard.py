"""A3.4 — AST guard: ``mark_reconciled`` only ever runs behind a topology proof.

The pre-fix defect existed because ``reconcile_pending`` could mark a row
reconciled straight after ``_replay`` returned "already materialised" — with
``edge_ids=()`` and no proof that the assets/edges actually existed.  This
guard makes that shape impossible to reintroduce silently:

* every ``mark_reconciled`` call site in ``src/nexus_ai_agent/provenance/``
  must sit inside the body of an ``if`` whose test mentions ``complete``;
* no call may pass a literal empty tuple as ``edge_ids``;
* ``reconcile_pending`` must still obtain ``complete`` from ``_replay`` (the
  proof function) — not from a constant;
* a self-test replays the *exact pre-fix source shape* through the same
  predicate and proves the guard flags it (so the guard itself cannot rot).

The mission's revert-proof (lane A3 gate) additionally ran this file against
the real pre-fix ``stage2b_closure.py`` and observed it fail; that output is
part of the mission report.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).parents[2]
PROVENANCE_DIR = ROOT / "src" / "nexus_ai_agent" / "provenance"


def _parent_map(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def _mark_reconciled_calls(tree: ast.AST) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "mark_reconciled"
    ]


def _contains(node: ast.AST, target: ast.AST) -> bool:
    return any(item is target for item in ast.walk(node))


def _mentions_complete(test: ast.AST) -> bool:
    for item in ast.walk(test):
        if isinstance(item, ast.Name) and "complete" in item.id.lower():
            return True
        if isinstance(item, ast.Attribute) and "complete" in item.attr.lower():
            return True
    return False


def _gating_if(call: ast.Call, parents: dict[ast.AST, ast.AST]) -> ast.If | None:
    """Nearest ancestor ``if`` whose *body* contains ``call`` (never ``orelse``)."""
    node: ast.AST = call
    while node in parents:
        parent = parents[node]
        if isinstance(parent, ast.If):
            if any(_contains(stmt, call) for stmt in parent.body):
                return parent
            # The call lives in the else/elif branch — not a positive gate.
            if any(_contains(stmt, call) for stmt in parent.orelse):
                return None
        node = parent
    return None


def _ungated_mark_calls(source: str, *, filename: str) -> list[str]:
    tree = ast.parse(source, filename=filename)
    parents = _parent_map(tree)
    offenders: list[str] = []
    for call in _mark_reconciled_calls(tree):
        gate = _gating_if(call, parents)
        if gate is None or not _mentions_complete(gate.test):
            offenders.append(
                f"{filename}:{call.lineno} mark_reconciled not gated by a complete-proof if"
            )
        for keyword in call.keywords:
            if (
                keyword.arg == "edge_ids"
                and isinstance(keyword.value, ast.Tuple)
                and not keyword.value.elts
            ):
                offenders.append(
                    f"{filename}:{call.lineno} mark_reconciled called with a literal edge_ids=()"
                )
    return offenders


def test_every_mark_reconciled_call_is_gated_by_a_complete_proof() -> None:
    offenders: list[str] = []
    for path in sorted(PROVENANCE_DIR.glob("*.py")):
        offenders.extend(_ungated_mark_calls(path.read_text(encoding="utf-8"), filename=path.name))
    assert not offenders, (
        "mark_reconciled must only run behind an if <...complete...> gate that is"
        " fed by the topology-proving replay:\n" + "\n".join(offenders)
    )


def test_reconcile_pending_still_obtains_complete_from_replay() -> None:
    """The gate variable must come from ``_replay`` — not be hard-coded True."""
    source = (PROVENANCE_DIR / "stage2b_closure.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    def _names(node: ast.AST) -> list[str]:
        if isinstance(node, ast.Name):
            return [node.id]
        if isinstance(node, (ast.Tuple, ast.List)):
            return [name for element in node.elts for name in _names(element)]
        return []

    replay_assignments = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and node.value.func.attr == "_replay"
        and any("complete" in name.lower() for target in node.targets for name in _names(target))
    ]
    assert replay_assignments, (
        "no `..., complete = ..._replay(...)` assignment found — the completeness"
        " proof must be produced by the replay, not invented at the call site"
    )


def test_guard_flags_the_exact_pre_fix_source_shape() -> None:
    """Self-test: the pre-fix code shape must trip the guard (mutation proof)."""
    pre_fix_shape = """
def reconcile_pending(self, durable_graph, event):
    node_id, edge_ids, created = self._replay(durable_graph, event)
    if not created:
        with self._store.transaction() as connection:
            self._store.mark_reconciled(
                connection,
                key=event.idempotency_key,
                node_id=node_id,
                edge_ids=edge_ids,
                reconciled_at_ns=finished,
            )
        skipped.append(event.idempotency_key)
        return
    with self._store.transaction() as connection:
        self._store.mark_reconciled(
            connection,
            key=event.idempotency_key,
            node_id=node_id,
            edge_ids=edge_ids,
            reconciled_at_ns=finished,
        )
"""
    offenders = _ungated_mark_calls(pre_fix_shape, filename="<pre-fix-shape>")
    assert offenders, "the guard failed to flag the pre-fix code shape"
    assert any("not gated" in offender for offender in offenders)
    # Both call sites of the old shape are caught: the `if not created` branch
    # (gate mentions `created`, not `complete`) and the unguarded fallthrough.
    assert len(offenders) >= 2, offenders
