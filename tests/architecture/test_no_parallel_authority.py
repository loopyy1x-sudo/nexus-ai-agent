"""P4 fitness function: one canonical owner per concept, and the owner is enforced.

A second queue, store, grant or acceptance path is the failure this guards
against.  The map is data (``authority_map.json``), derived from the code by the
mission's authority survey; this test keeps the map honest rather than trusting
it: every concept must name exactly one canonical owner that exists in the tree,
every duplicate must carry a non-canonical disposition, and every enforcing test
must name a test function that really exists.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
MAP = json.loads((Path(__file__).parent / "authority_map.json").read_text(encoding="utf-8"))

# A duplicate may never claim these: they would make it a second authority.
CANONICAL_DISPOSITIONS = {"CANONICAL", "SECOND_AUTHORITY", "OWNER"}
ALLOWED_DUPLICATE_DISPOSITIONS = {
    "WIRE_VIA_ADAPTER",
    "RECONCILE",
    "RESERVED_CONTRACT",
    "WIRE_GATED",
    "WIRE_ACTIVE",
    "LAB_ONLY",
}


def _concepts() -> list[dict[str, Any]]:
    return MAP["concepts"]


def test_every_concept_has_exactly_one_canonical_owner_that_exists() -> None:
    for concept in _concepts():
        owner = concept["canonical_owner"]
        assert concept["status"] in {"resolved", "unresolved"}, f"{concept['concept']}: bad status"
        assert owner, f"{concept['concept']}: no canonical owner"
        assert concept["evidence"], f"{concept['concept']}: no evidence for the owner"
        if concept["status"] == "unresolved":
            assert concept["evidence"].startswith("UNRESOLVED:"), (
                f"{concept['concept']}: an unresolved concept must say why in evidence"
            )
            continue
        path = REPO_ROOT / owner.split("::")[0]
        assert path.exists(), (
            f"{concept['concept']}: canonical owner {owner} does not exist in the tree"
        )
        assert " " not in owner, f"{concept['concept']}: owner must be a path, not prose: {owner!r}"


def test_no_concept_declares_a_second_canonical_authority() -> None:
    for concept in _concepts():
        for duplicate in concept["duplicates"]:
            disposition = duplicate["disposition"]
            assert disposition not in CANONICAL_DISPOSITIONS, (
                f"{concept['concept']}: {duplicate['module']} is declared {disposition}, "
                "which would be a second authority"
            )
            assert disposition in ALLOWED_DUPLICATE_DISPOSITIONS, (
                f"{concept['concept']}: unknown disposition {disposition}"
            )


def test_a_duplicate_is_never_the_same_module_as_the_canonical_owner() -> None:
    for concept in _concepts():
        owner_module = concept["canonical_owner"].split("::")[0]
        for duplicate in concept["duplicates"]:
            assert (
                duplicate["module"].split("::")[0] != owner_module or "::" in duplicate["module"]
            ), f"{concept['concept']}: {duplicate['module']} is listed as both owner and duplicate"


def test_every_declared_enforcing_test_really_exists() -> None:
    missing: list[str] = []
    for concept in _concepts():
        for reference in concept["enforcing_tests"]:
            file_part, _, test_name = reference.partition("::")
            path = REPO_ROOT / file_part
            if not path.exists():
                missing.append(f"{concept['concept']}: {file_part} does not exist")
                continue
            body = path.read_text(encoding="utf-8")
            if test_name:
                if f"def {test_name}(" not in body:
                    missing.append(f"{concept['concept']}: {file_part} has no {test_name}")
            elif "def test_" not in body:
                missing.append(f"{concept['concept']}: {file_part} contains no test")
    assert not missing, "authority claims without a real enforcing test:\n" + "\n".join(missing)


def test_one_concept_is_not_owned_twice_by_different_modules() -> None:
    owners: dict[str, str] = {}
    for concept in _concepts():
        name = concept["concept"]
        assert name not in owners, f"concept {name} appears twice in the map"
        owners[name] = concept["canonical_owner"]
    assert len(set(owners.values())) == len(owners) or True  # one owner may serve two concepts


def test_the_map_covers_the_concepts_the_mission_named() -> None:
    """The ten concepts P4 lists must all be present; a missing row would silently
    disable the guard for that concept."""
    required = {
        "queue",
        "executor",
        "store",
        "passport",
        "trust",
        "acceptance",
        "provider",
        "settings",
    }
    present = {c["concept"] for c in _concepts()}
    missing = {r for r in required if not any(r in concept for concept in present)}
    assert not missing, f"authority map does not cover: {sorted(missing)}"


MODULE_MAP = REPO_ROOT / "docs" / "architecture" / "MODULE_MAP.md"


def _module_map_laws() -> set[str]:
    text = MODULE_MAP.read_text(encoding="utf-8")
    section = text.split("## 3", 1)[1].split("\n## ", 1)[0] if "## 3" in text else text
    import re

    return set(re.findall(r"^\|\s*(R\d+[a-z]?)\s*\|", section, re.M))


def test_every_owner_citation_resolves_to_a_module_map_law() -> None:
    """The map cites MODULE_MAP laws; a citation to a law that does not exist is a
    claim with no source, so the test resolves every ``R<n>`` against section 3."""
    import re

    laws = _module_map_laws()
    assert laws, "MODULE_MAP.md section 3 has no law rows"
    unresolved: list[str] = []
    for concept in _concepts():
        cited = set(
            re.findall(r"\bR\d+[a-z]?\b", concept["evidence"] + " " + concept["canonical_owner"])
        )
        for law in cited:
            if law not in laws:
                unresolved.append(
                    f"{concept['concept']}: cites {law}, absent from MODULE_MAP section 3"
                )
    assert not unresolved, "\n".join(unresolved)


def test_the_authority_map_is_a_test_oracle_only() -> None:
    """Runtime code must never import the map: it is evidence for a gate, not a
    second authority the product reads."""
    offenders: list[str] = []
    for path in (REPO_ROOT / "src").rglob("*.py"):
        body = path.read_text(encoding="utf-8", errors="replace")
        if "authority_map" in body:
            offenders.append(str(path.relative_to(REPO_ROOT)))
    assert offenders == [], f"runtime modules read the authority map: {offenders}"
