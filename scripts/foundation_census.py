#!/usr/bin/env python3
"""Foundation census — a deterministic, read-only inventory of every unit.

The mission this script serves is *census*, not mutation: it counts what exists
and assigns each unit exactly one status from the A.2 vocabulary. It imports no
project code (no dynamic, ambiguous imports): every fact is derived from
``git ls-files``, the Python AST, ``.github/workflows/*.yml`` and the already
generated ``OPERATION_TRUTH.json``. Running it twice must produce a
byte-identical payload (no timestamps, every collection sorted).

Unit categories (A.1)
---------------------
``operations``       Nagar operations from ``OPERATION_TRUTH.json`` (the universe)
``modules``          every ``.py`` source file under ``src/nexus_ai_agent``
``telegram_commands`` ``CommandHandler("...")`` registrations in ``bot/``
``api_routes``       FastAPI/Starlette route decorators under ``src/``
``tables``           SQLModel table classes (``table=True`` / ``__tablename__``)
``migrations``       Alembic revision files under ``migrations/versions``
``scripts``          files under ``scripts/``
``ci_jobs``          jobs declared in ``.github/workflows/*.yml``
``docs``             Markdown under ``docs/`` (architecture + ADR + audits)

Status vocabulary (A.2)
-----------------------
REGISTERED_AND_REACHABLE / REGISTERED_NOT_REACHABLE / TEST_ONLY /
CONTRACT_ONLY / DOCUMENTED_NOT_IMPLEMENTED / IMPLEMENTED_NOT_DOCUMENTED /
ORPHAN_UNKNOWN

Honest limits (recorded in the payload's ``limitations``)
----------------------------------------------------------
Static AST analysis cannot see an import whose target is computed at runtime
(a non-literal ``importlib.import_module(name)``, a plugin discovered by
filesystem scan, a string-keyed registry). For every module that static
analysis finds unreachable we therefore also run a textual search for the
module's dotted path and basename; a hit is surfaced as
``dynamic_ref_suspected`` so a human can confirm it. The unreachable count is a
plausible upper bound, not a proven orphan set.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import subprocess
import sys
import warnings
from collections import deque
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
PKG_ROOT = SRC_ROOT / "nexus_ai_agent"
TESTS_ROOT = REPO_ROOT / "tests"
DOCS_ROOT = REPO_ROOT / "docs"
WORKFLOWS_ROOT = REPO_ROOT / ".github" / "workflows"
MIGRATIONS_ROOT = REPO_ROOT / "migrations" / "versions"
SCRIPTS_ROOT = REPO_ROOT / "scripts"
TRUTH_PATH = REPO_ROOT / "OPERATION_TRUTH.json"

SCHEMA = "foundation.census.v1"

STATUSES = (
    "REGISTERED_AND_REACHABLE",
    "REGISTERED_NOT_REACHABLE",
    "TEST_ONLY",
    "CONTRACT_ONLY",
    "DOCUMENTED_NOT_IMPLEMENTED",
    "IMPLEMENTED_NOT_DOCUMENTED",
    "ORPHAN_UNKNOWN",
)

ROUTE_METHODS = {"get", "post", "put", "delete", "patch", "head", "options", "websocket"}
ENTRYPOINT_MODULES = {
    "nexus_ai_agent.cli",
    "nexus_ai_agent.worker",
    "nexus_ai_agent.__main__",
    "nexus_ai_agent.api.app",
    "nexus_ai_agent.bot.__main__",
    "nexus_ai_agent.bot.app",
}


# --------------------------------------------------------------------------- #
# git / file helpers (deterministic)
# --------------------------------------------------------------------------- #
def git_ls_files(*patterns: str) -> list[str]:
    """Return tracked files matching the patterns, sorted (deterministic)."""
    try:
        out = subprocess.run(
            ["git", "ls-files", *patterns],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        files: list[Path] = []
        for pat in patterns or ["*"]:
            files.extend(REPO_ROOT.glob(pat))
        return sorted(str(p.relative_to(REPO_ROOT)) for p in files if p.is_file())
    return sorted(line for line in out.splitlines() if line.strip())


def _module_dotted(rel_path: str) -> str:
    """Map ``src/nexus_ai_agent/a/b.py`` -> ``nexus_ai_agent.a.b`` (``__init__`` drops)."""
    rel = rel_path
    if rel.startswith("src/"):
        rel = rel[len("src/"):]
    if rel.endswith(".py"):
        rel = rel[:-3]
    parts = rel.split("/")
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


# --------------------------------------------------------------------------- #
# AST helpers
# --------------------------------------------------------------------------- #
def _parse(path: Path) -> ast.Module | None:
    try:
        with warnings.catch_warnings():
            # A source file's own invalid-escape docstring must not spam the census.
            warnings.simplefilter("ignore")
            return ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return None


def _resolve_relative(package_parts: list[str], level: int, module: str | None) -> str:
    """Resolve ``from ..pkg import x`` (level 2) against the current package parts."""
    if level <= 0:
        return module or ""
    base = package_parts[: len(package_parts) - (level - 1)] if level > 1 else list(package_parts)
    if module:
        base = base + module.split(".")
    return ".".join(p for p in base if p)


_PACKAGE_CACHE: dict[str, bool] = {}


def module_imports(tree: ast.Module, module_name: str, known_modules: set[str]) -> set[str]:
    """Return the set of internal ``nexus_ai_agent.*`` modules this AST imports."""
    package_parts = module_name.split(".")
    if not _PACKAGE_CACHE.get(module_name, False):
        package_parts = package_parts[:-1]
    found: set[str] = set()

    def _add(name: str) -> None:
        if not name:
            return
        if name in known_modules:
            found.add(name)
        parent = name.rsplit(".", 1)[0] if "." in name else ""
        if parent in known_modules:
            found.add(parent)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("nexus_ai_agent"):
                    _add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative
                base = _resolve_relative(package_parts, node.level, node.module)
                if base.startswith("nexus_ai_agent"):
                    _add(base)
                for alias in node.names:
                    _add(f"{base}.{alias.name}" if base else alias.name)
            elif node.module and node.module.startswith("nexus_ai_agent"):
                _add(node.module)
                for alias in node.names:
                    _add(f"{node.module}.{alias.name}")
        elif isinstance(node, ast.Call):
            func = node.func
            fname = getattr(func, "attr", None) or getattr(func, "id", None)
            if fname in ("import_module", "__import__") and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    if arg.value.startswith("nexus_ai_agent"):
                        _add(arg.value)
    return found


# --------------------------------------------------------------------------- #
# module graph + classification
# --------------------------------------------------------------------------- #
def classify_modules() -> tuple[list[dict], dict]:
    src_files = git_ls_files("src/nexus_ai_agent/**/*.py", "src/nexus_ai_agent/*.py")
    src_files = [f for f in src_files if ".egg-info" not in f]
    dotted = {f: _module_dotted(f) for f in src_files}
    known = set(dotted.values())

    for f, name in dotted.items():
        _PACKAGE_CACHE[name] = f.endswith("__init__.py")

    graph: dict[str, set[str]] = {}
    for f, name in dotted.items():
        tree = _parse(REPO_ROOT / f)
        graph[name] = module_imports(tree, name, known) if tree else set()

    entrypoints = {m for m in known if m in ENTRYPOINT_MODULES or m.endswith(".__main__")}
    for m in known:
        if m in ("nexus_ai_agent.main", "nexus_ai_agent.app", "nexus_ai_agent.web.app"):
            entrypoints.add(m)

    reachable: set[str] = set()
    queue = deque(sorted(entrypoints))
    while queue:
        cur = queue.popleft()
        if cur in reachable:
            continue
        reachable.add(cur)
        # A package is reachable when one of its sub-modules is (the no_orphan
        # rule): enqueue the ancestor packages so their __init__ imports are seen.
        parts = cur.split(".")
        for end in range(2, len(parts)):
            ancestor = ".".join(parts[:end])
            if ancestor in known and ancestor not in reachable:
                queue.append(ancestor)
        for nxt in sorted(graph.get(cur, ())):
            if nxt not in reachable:
                queue.append(nxt)

    imported_by_tests = _importers(("tests",), known)
    imported_by_scripts = _importers(("scripts",), known)
    imported_by_migrations = _importers(("migrations",), known)
    # Every internal module some *source* module imports (inverted import graph).
    src_importers: set[str] = set()
    for targets in graph.values():
        src_importers |= targets

    units: list[dict] = []
    unreachable_dynamic: list[str] = []
    for f, name in sorted(dotted.items(), key=lambda kv: kv[1]):
        imported_by: list[str] = []
        if name in reachable:
            status = "REGISTERED_AND_REACHABLE"
            dyn = False
        elif name in imported_by_tests:
            status = "TEST_ONLY"
            dyn = False
            imported_by = ["tests"]
        elif name in imported_by_scripts or name in imported_by_migrations:
            status = "REGISTERED_NOT_REACHABLE"
            dyn = False
            imported_by = [
                r
                for r, s in (
                    ("scripts", imported_by_scripts),
                    ("migrations", imported_by_migrations),
                )
                if name in s
            ]
        elif name in src_importers:
            # Imported by another source module, but that chain never reaches a
            # process entrypoint: registered in the tree, not reachable from the app.
            status = "REGISTERED_NOT_REACHABLE"
            dyn = False
            imported_by = ["src_island"]
        else:
            dyn = _has_textual_reference(name, exclude_file=f)
            status = "ORPHAN_UNKNOWN"
            if dyn:
                unreachable_dynamic.append(name)
        units.append(
            {
                "id": name,
                "category": "module",
                "path": f,
                "status": status,
                "dynamic_ref_suspected": dyn,
                "imported_by": imported_by,
            }
        )
    summary = {
        "entrypoints": sorted(entrypoints),
        "reachable_count": len([u for u in units if u["status"] == "REGISTERED_AND_REACHABLE"]),
        "not_reachable_from_entrypoints": len(known) - len(reachable & known),
        "unreachable_count": len([u for u in units if u["status"] == "ORPHAN_UNKNOWN"]),
        "test_only_count": len([u for u in units if u["status"] == "TEST_ONLY"]),
        "tooling_only_count": len(
            [
                u
                for u in units
                if u["status"] == "REGISTERED_NOT_REACHABLE"
                and "src_island" not in u["imported_by"]
            ]
        ),
        "src_island_count": len(
            [
                u
                for u in units
                if u["status"] == "REGISTERED_NOT_REACHABLE"
                and "src_island" in u["imported_by"]
            ]
        ),
        "dynamic_ref_suspected": sorted(unreachable_dynamic),
    }
    return units, summary


def _importers(roots: tuple[str, ...], known: set[str]) -> set[str]:
    """Internal modules imported by the files under ``roots`` (AST, absolute).

    Handles both ``import a.b`` and ``from a.b import sub`` where ``sub`` is a
    module — the case a plain dotted-name regex misses (it stops at ``a.b``).
    """
    refs: set[str] = set()
    for root in roots:
        for f in git_ls_files(f"{root}/**/*.py", f"{root}/*.py"):
            tree = _parse(REPO_ROOT / f)
            if tree is None:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith("nexus_ai_agent"):
                            refs.add(alias.name)
                elif isinstance(node, ast.ImportFrom):
                    if node.level or not node.module:
                        continue
                    if node.module.startswith("nexus_ai_agent"):
                        refs.add(node.module)
                        for alias in node.names:
                            refs.add(f"{node.module}.{alias.name}")
    return {r for r in refs if r in known}


_TEXT_CORPUS: list[tuple[str, str]] | None = None


def _text_corpus() -> list[tuple[str, str]]:
    global _TEXT_CORPUS
    if _TEXT_CORPUS is not None:
        return _TEXT_CORPUS
    corpus: list[tuple[str, str]] = []
    for pat in ("src/**/*.py", "scripts/**/*.py", "docs/**/*.md", "*.md"):
        for f in git_ls_files(pat):
            try:
                corpus.append((f, (REPO_ROOT / f).read_text(encoding="utf-8", errors="replace")))
            except OSError:
                continue
    _TEXT_CORPUS = corpus
    return corpus


def _has_textual_reference(module_name: str, exclude_file: str) -> bool:
    """True if the dotted path or its quoted basename appears outside its own file."""
    basename = module_name.rsplit(".", 1)[-1]
    quoted = f'"{basename}"'
    for f, text in _text_corpus():
        if f == exclude_file:
            continue
        if module_name in text:
            return True
        if basename not in ("__init__", "__main__") and quoted in text:
            return True
    return False


# --------------------------------------------------------------------------- #
# operations (from OPERATION_TRUTH.json — the already-generated projection)
# --------------------------------------------------------------------------- #
def classify_operations() -> tuple[list[dict], dict]:
    if not TRUTH_PATH.exists():
        return [], {"error": "OPERATION_TRUTH.json missing"}
    truth = json.loads(TRUTH_PATH.read_text(encoding="utf-8"))
    units: list[dict] = []
    for op in truth.get("operations", []):
        pipe = op.get("pipeline", {})
        maturity = op.get("maturity", {})
        registry = pipe.get("registry")
        surface = pipe.get("surface")
        # L0 (design) means a contract exists (catalogue row or registered
        # OperationSpec) but the operation is not registered in the runtime.
        if maturity.get("token") == "L0":
            status = "CONTRACT_ONLY"
        elif registry == "PRESENT" and surface == "PRESENT":
            status = "REGISTERED_AND_REACHABLE"
        elif registry == "PRESENT":
            status = "REGISTERED_NOT_REACHABLE"
        else:
            status = "ORPHAN_UNKNOWN"
        units.append(
            {
                "id": op["operation_id"],
                "category": "operation",
                "status": status,
                "maturity": maturity.get("token"),
            }
        )
    reconciliation = truth.get("reconciliation", {})
    summary = {
        "universe_count": reconciliation.get("universe_count"),
        "catalog_count": reconciliation.get("catalog_count"),
        "runtime_count": reconciliation.get("runtime_count"),
        "missing_count": reconciliation.get("missing_count"),
        "runtime_only_count": reconciliation.get("runtime_only_count"),
        "declaration_parity": truth.get("declaration_parity", {}),
    }
    return units, summary


# --------------------------------------------------------------------------- #
# telegram commands (AST: CommandHandler("name", ...))
# --------------------------------------------------------------------------- #
def classify_telegram_commands() -> tuple[list[dict], dict]:
    units: list[dict] = []
    for f in git_ls_files("src/nexus_ai_agent/bot/**/*.py", "src/nexus_ai_agent/bot/*.py"):
        tree = _parse(REPO_ROOT / f)
        if tree is None:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                fname = getattr(func, "id", None) or getattr(func, "attr", None)
                if fname == "CommandHandler" and node.args:
                    arg = node.args[0]
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        units.append(
                            {
                                "id": arg.value,
                                "category": "telegram_command",
                                "status": "REGISTERED_AND_REACHABLE",
                                "path": f,
                                "line": node.lineno,
                            }
                        )
    units.sort(key=lambda u: (u["id"], u["path"], u["line"]))
    return units, {"count": len(units)}


# --------------------------------------------------------------------------- #
# API routes (AST: @<app|router|api>.<method>("..."))
# --------------------------------------------------------------------------- #
def classify_routes() -> tuple[list[dict], dict]:
    units: list[dict] = []
    for f in git_ls_files("src/nexus_ai_agent/**/*.py", "src/nexus_ai_agent/*.py"):
        if ".egg-info" in f:
            continue
        tree = _parse(REPO_ROOT / f)
        if tree is None:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if not isinstance(dec, ast.Call):
                    continue
                func = dec.func
                if not isinstance(func, ast.Attribute) or func.attr not in ROUTE_METHODS:
                    continue
                owner = func.value
                owner_name = getattr(owner, "id", None) or getattr(owner, "attr", None)
                if owner_name not in ("app", "router", "api"):
                    continue
                path = ""
                if dec.args and isinstance(dec.args[0], ast.Constant):
                    path = str(dec.args[0].value)
                units.append(
                    {
                        "id": f"{func.attr.upper()} {path}",
                        "category": "api_route",
                        "status": "REGISTERED_AND_REACHABLE",
                        "path": f,
                        "line": node.lineno,
                    }
                )
    units.sort(key=lambda u: (u["path"], u["line"], u["id"]))
    return units, {"count": len(units)}


# --------------------------------------------------------------------------- #
# SQLModel tables (AST: class X(SQLModel) or a __tablename__ assignment)
# --------------------------------------------------------------------------- #
def classify_tables() -> tuple[list[dict], dict]:
    units: list[dict] = []
    for f in git_ls_files("src/nexus_ai_agent/**/*.py", "src/nexus_ai_agent/*.py"):
        if ".egg-info" in f:
            continue
        tree = _parse(REPO_ROOT / f)
        if tree is None:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            base_names = {getattr(b, "id", None) or getattr(b, "attr", None) for b in node.bases}
            has_tablename = any(
                isinstance(stmt, ast.Assign)
                and any(getattr(t, "id", "") == "__tablename__" for t in stmt.targets)
                for stmt in node.body
            )
            is_sqlmodel = "SQLModel" in base_names or "SQLModelBase" in base_names
            if is_sqlmodel or has_tablename:
                units.append(
                    {
                        "id": node.name,
                        "category": "table",
                        "status": "REGISTERED_AND_REACHABLE",
                        "path": f,
                        "line": node.lineno,
                    }
                )
    units.sort(key=lambda u: (u["path"], u["line"], u["id"]))
    return units, {"count": len(units)}


# --------------------------------------------------------------------------- #
# migrations (Alembic revision files)
# --------------------------------------------------------------------------- #
def classify_migrations() -> tuple[list[dict], dict]:
    units: list[dict] = []
    for f in git_ls_files("migrations/versions/*.py"):
        if f.endswith("__init__.py"):
            continue
        units.append(
            {
                "id": Path(f).stem,
                "category": "migration",
                "status": "REGISTERED_AND_REACHABLE",
                "path": f,
            }
        )
    units.sort(key=lambda u: u["id"])
    return units, {"count": len(units)}


# --------------------------------------------------------------------------- #
# scripts (referenced from CI/Makefile => reachable, else orphan candidate)
# --------------------------------------------------------------------------- #
def classify_scripts() -> tuple[list[dict], dict]:
    reference_text = ""
    for f in git_ls_files(".github/workflows/*.yml", ".github/workflows/*.yaml", "Makefile"):
        try:
            reference_text += (REPO_ROOT / f).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    units: list[dict] = []
    for f in git_ls_files("scripts/*"):
        if not (REPO_ROOT / f).is_file():
            continue
        name = Path(f).name
        referenced = name in reference_text
        units.append(
            {
                "id": f,
                "category": "script",
                "status": "REGISTERED_AND_REACHABLE" if referenced else "ORPHAN_UNKNOWN",
                "referenced_in_ci_or_makefile": referenced,
            }
        )
    units.sort(key=lambda u: u["id"])
    return units, {
        "count": len(units),
        "referenced": sum(1 for u in units if u["referenced_in_ci_or_makefile"]),
        "unreferenced": sum(1 for u in units if not u["referenced_in_ci_or_makefile"]),
    }


# --------------------------------------------------------------------------- #
# CI jobs (light YAML: top-level keys under ``jobs:``)
# --------------------------------------------------------------------------- #
def classify_ci_jobs() -> tuple[list[dict], dict]:
    units: list[dict] = []
    job_re = re.compile(r"^  ([A-Za-z0-9_.-]+):\s*$")
    for f in git_ls_files(".github/workflows/*.yml", ".github/workflows/*.yaml"):
        try:
            lines = (REPO_ROOT / f).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        in_jobs = False
        for line in lines:
            if re.match(r"^jobs:\s*$", line):
                in_jobs = True
                continue
            if in_jobs:
                if line and not line.startswith(" ") and not line.startswith("#"):
                    break
                m = job_re.match(line)
                if m:
                    units.append(
                        {
                            "id": f"{Path(f).stem}:{m.group(1)}",
                            "category": "ci_job",
                            "status": "REGISTERED_AND_REACHABLE",
                            "workflow": f,
                        }
                    )
    units.sort(key=lambda u: u["id"])
    workflows = sorted({u["workflow"] for u in units})
    return units, {"count": len(units), "workflow_count": len(workflows), "workflows": workflows}


# --------------------------------------------------------------------------- #
# docs (indexed in docs/README.md => reachable, else orphan)
# --------------------------------------------------------------------------- #
def classify_docs() -> tuple[list[dict], dict]:
    index_path = DOCS_ROOT / "README.md"
    index_text = (
        index_path.read_text(encoding="utf-8", errors="replace") if index_path.exists() else ""
    )
    units: list[dict] = []
    for f in git_ls_files("docs/**/*.md"):
        if f == "docs/README.md":
            continue
        rel_to_docs = f[len("docs/"):]
        indexed = rel_to_docs in index_text or Path(f).name in index_text
        units.append(
            {
                "id": f,
                "category": "doc",
                "status": "REGISTERED_AND_REACHABLE" if indexed else "ORPHAN_UNKNOWN",
                "indexed": indexed,
            }
        )
    units.sort(key=lambda u: u["id"])
    return units, {"count": len(units), "indexed": sum(1 for u in units if u["indexed"])}


# --------------------------------------------------------------------------- #
# assembly
# --------------------------------------------------------------------------- #
def build_payload() -> dict:
    ops, ops_summary = classify_operations()
    modules, mod_summary = classify_modules()
    cmds, cmd_summary = classify_telegram_commands()
    routes, route_summary = classify_routes()
    tables, table_summary = classify_tables()
    migrations, migration_summary = classify_migrations()
    scripts, script_summary = classify_scripts()
    jobs, job_summary = classify_ci_jobs()
    docs, doc_summary = classify_docs()

    categories = {
        "operations": {"summary": ops_summary, "units": ops},
        "modules": {"summary": mod_summary, "units": modules},
        "telegram_commands": {"summary": cmd_summary, "units": cmds},
        "api_routes": {"summary": route_summary, "units": routes},
        "tables": {"summary": table_summary, "units": tables},
        "migrations": {"summary": migration_summary, "units": migrations},
        "scripts": {"summary": script_summary, "units": scripts},
        "ci_jobs": {"summary": job_summary, "units": jobs},
        "docs": {"summary": doc_summary, "units": docs},
    }

    by_status: dict[str, int] = {s: 0 for s in STATUSES}
    total_units = 0
    for cat in categories.values():
        for unit in cat["units"]:
            by_status[unit["status"]] += 1
            total_units += 1

    payload = {
        "schema": SCHEMA,
        "categories": categories,
        "totals": {"units": total_units, "by_status": by_status},
        "reconciliation": {
            "operations_universe": ops_summary.get("universe_count"),
            "operations_rows": len(ops),
            "match": ops_summary.get("universe_count") == len(ops),
        },
        "limitations": [
            "Static AST analysis cannot see imports computed at runtime "
            "(non-literal importlib.import_module, filesystem plugin discovery, "
            "string-keyed registries); ORPHAN_UNKNOWN is an upper bound.",
            "For every ORPHAN_UNKNOWN module a textual search of the dotted path "
            "and quoted basename is run; a hit is flagged dynamic_ref_suspected.",
            "Documentation units use status REGISTERED_AND_REACHABLE when indexed "
            "in docs/README.md, else ORPHAN_UNKNOWN.",
            "Script units use REGISTERED_AND_REACHABLE when named in a workflow "
            "or the Makefile, else ORPHAN_UNKNOWN.",
        ],
    }
    return payload


def render_markdown(payload: dict) -> str:
    lines: list[str] = []
    lines.append("# Foundation Census (read-only inventory)\n")
    lines.append(
        "Generated by `python scripts/foundation_census.py --markdown`. "
        "This file is derived data; it changes nothing. Regenerate, do not hand-edit.\n"
    )
    totals = payload["totals"]
    lines.append("## Totals\n")
    lines.append(f"- units: **{totals['units']}**")
    for status in STATUSES:
        lines.append(f"- {status}: {totals['by_status'][status]}")
    lines.append("\n## Per-category counts\n")
    lines.append("| category | units |")
    lines.append("|---|---|")
    for name, cat in payload["categories"].items():
        lines.append(f"| {name} | {len(cat['units'])} |")
    lines.append("\n## Operations reconciliation\n")
    rec = payload["reconciliation"]
    lines.append(
        f"- universe in OPERATION_TRUTH.json: {rec['operations_universe']}; "
        f"rows counted: {rec['operations_rows']}; match: {rec['match']}"
    )
    lines.append("\n## Module reachability\n")
    mod = payload["categories"]["modules"]["summary"]
    lines.append(f"- entrypoints: {', '.join(mod['entrypoints']) or '(none)'}")
    lines.append(f"- reachable from an entrypoint: {mod['reachable_count']}")
    lines.append(f"- not reachable from any entrypoint: {mod['not_reachable_from_entrypoints']}")
    lines.append(f"  - test-only: {mod['test_only_count']}")
    lines.append(f"  - tooling-only (scripts/migrations): {mod['tooling_only_count']}")
    lines.append(f"  - src-island (imported by src, no entrypoint path): {mod['src_island_count']}")
    lines.append(f"- truly unimported (ORPHAN_UNKNOWN): {mod['unreachable_count']}")
    lines.append(f"- dynamic_ref_suspected: {len(mod['dynamic_ref_suspected'])}")
    lines.append("\n## Limitations\n")
    for lim in payload["limitations"]:
        lines.append(f"- {lim}")
    lines.append("")
    return "\n".join(lines)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deterministic, read-only foundation census.")
    parser.add_argument(
        "--json", action="store_true", help="emit the machine-readable JSON payload"
    )
    parser.add_argument("--markdown", action="store_true", help="emit the Markdown report")
    parser.add_argument(
        "--out",
        type=str,
        default=None,
        help="write output to this path instead of stdout (JSON when --json, else Markdown)",
    )
    args = parser.parse_args(argv)

    payload = build_payload()
    payload_text = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"

    if args.markdown and not args.json:
        output = render_markdown(payload)
    else:
        output = payload_text

    if args.out:
        Path(args.out).write_text(output, encoding="utf-8")
        print(f"wrote {args.out} sha256={_sha256(output)}")
    else:
        sys.stdout.write(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
