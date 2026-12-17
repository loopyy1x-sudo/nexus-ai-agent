"""The Wave 9 benchmark artifacts must be honest, head-bound evidence.

A benchmark number is only evidence when it can be attributed to an exact tree and
when the reader can tell what was measured.  These tests hold the artifact contract
from both sides:

* the validator in ``scripts/benchmark_wave9_real_media_slice.py`` rejects a dirty
  ``source_revision`` (a ``-dirty`` suffix or ``git.dirty`` true), a revision that is
  not the HEAD it is claimed to describe, a row without exactly one execution tier,
  and a report that claims production or L4 truth;
* every committed artifact is re-validated, and its ``source_revision`` must be HEAD
  or an ancestor whose only later commits are evidence files — a committed artifact
  can never name the commit that contains it, so the enforceable form of "matches
  git HEAD_CODE" is "describes a revision after which no code changed".

The tiers are a truth statement, not decoration: ``REAL_MEDIA_FILE`` means the
measured path decoded, transformed and re-encoded a container on disk; ``SYNTHETIC``
means it transformed in-memory arrays only.  A row never mixes the two.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Final

import yaml  # type: ignore[import-untyped]

ROOT: Final[Path] = Path(__file__).resolve().parents[2]
SCRIPT: Final[Path] = ROOT / "scripts" / "benchmark_wave9_real_media_slice.py"
ARTIFACTS: Final[Path] = ROOT / "docs" / "audits" / "benchmarks"
#: Paths a later commit may touch without invalidating an artifact that names an
#: earlier code revision.  The benchmark pair and the regenerated truth projection
#: are themselves evidence, so rebinding them must not look like a code change.
EVIDENCE_ONLY_PATHS: Final[tuple[str, ...]] = (
    # The coordination board is the shared medium between sandboxes, and AGENTS.md
    # rule 1 requires every claim to be committed before the work it covers.  A
    # claim is not a code change, so it must not invalidate a head-bound artifact:
    # without this entry the protocol itself reds python-parity, because the claim
    # commit lands after the newest artifact on every branch.
    ".agents/",
    # The coordination contract itself.  It states the protocol; it does not run.
    "AGENTS.md",
    # These exact architecture-test files validate benchmark/audit claims; neither
    # changes the Wave 9 benchmarked implementation. Keep the exceptions at the
    # file level: other tests and all product/source code remain capable of
    # invalidating head-bound performance evidence.
    "tests/architecture/test_nagar_truth_revalidation.py",
    "tests/architecture/test_wave9_benchmark_evidence.py",
    # docs/audits/ holds dated records, "never sources of truth" (AGENTS.md §7):
    # the benchmark pair, the capability-recovery program, the branch ledger and
    # the branch inventory are all derived evidence, so refreshing any of them is
    # not a code change.
    "docs/audits/",
    # The Wave 8 runner writes its JSON/Markdown pair here (EV-1); those files
    # are evidence, so rebinding them is not a code change.
    "docs/benchmarks/",
    "docs/README.md",
    "docs/engineering/SCRIPT_DISPOSITION_REGISTRY.md",
    "OPERATION_TRUTH.json",
    "OPERATION_CONTRACT_MATRIX.md",
    "L0_L4_MATURITY.md",
    "RECONCILIATION.md",
    "OPERATION_WAVE_PLAN.md",
)
REVISION: Final[str] = "0123456789abcdef0123456789abcdef01234567"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("benchmark_wave9_real_media_slice", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


BENCHMARK: Final[ModuleType] = _load_script()


def _has_commit(revision: str) -> bool:
    """True when *revision* resolves to a commit in this checkout."""
    return (
        subprocess.run(
            ["git", "cat-file", "-e", f"{revision}^{{commit}}"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        ).returncode
        == 0
    )


def _ensure_history(revision: str) -> bool:
    """Make *revision* resolvable, deepening a shallow CI checkout within a bound.

    ``actions/checkout`` clones with ``fetch-depth: 1``, so an ancestor named by a
    committed artifact is absent from the object database even though it really is
    an ancestor.  Deepening a bounded number of times distinguishes "not fetched"
    from "not an ancestor" instead of failing the artifact for a shallow clone.
    """
    if _has_commit(revision):
        return True
    # A pull-request checkout is a synthetic merge commit, and `--deepen` walks
    # only the refs the checkout tracks: a revision that exists solely on the PR
    # branch is then never reached, so the chain of a *correct* artifact fails to
    # resolve.  Asking for the object by SHA keeps the check executable without
    # relaxing it — the commit must still exist on the server and still be an
    # ancestor before the artifact is accepted.
    subprocess.run(
        ["git", "fetch", "--quiet", "origin", revision],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if _has_commit(revision):
        return True
    for depth in (5, 25, 100):
        subprocess.run(
            ["git", "fetch", "--quiet", f"--deepen={depth}", "origin"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if _has_commit(revision):
            return True
    return False


def _is_ancestor(revision: str, descendant: str) -> bool:
    """Whether *revision* really is an ancestor of *descendant*, in a shallow clone.

    A depth-1 checkout grafts the history at the tip, so ``git merge-base
    --is-ancestor`` answers "no" for a genuine ancestor whose linking commits were
    never fetched — even when the object itself was.  The probe is therefore
    retried after bounded deepening, and a *false* ancestor is still refused: if
    no amount of history connects the two commits, this returns False.
    """
    for depth in (0, 5, 25, 100, 400):
        if depth:
            subprocess.run(
                ["git", "fetch", "--quiet", f"--deepen={depth}", "origin"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
        answer = subprocess.run(
            ["git", "merge-base", "--is-ancestor", revision, descendant],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if answer.returncode == 0:
            return True
        if not _has_commit(revision):  # nothing will connect what is not there
            return False
    return False


def _report(
    *,
    revision: str = REVISION,
    dirty: bool = False,
    tiers: tuple[str | None, ...] = ("REAL_MEDIA_FILE", "SYNTHETIC"),
    production: bool = False,
    l4: bool = False,
) -> dict[str, Any]:
    rows = {
        f"bench_{index}": {"execution_tier": tier, "median": 0.1}
        for index, tier in enumerate(tiers)
    }
    return {
        "schema": BENCHMARK.SCHEMA,
        "source_revision": revision,
        "truth": {
            "execution_scope": BENCHMARK.TRUTH_STATEMENT,
            "production": production,
            "l4": l4,
        },
        "git": {"head_sha": revision, "short": revision[:12], "dirty": dirty},
        "benchmarks": rows,
    }


def test_validator_accepts_a_clean_head_bound_artifact() -> None:
    assert BENCHMARK.validate_artifact(_report(), REVISION) == []


def test_validator_rejects_a_dirty_source_revision() -> None:
    dirty_revision = f"{REVISION}-dirty"
    problems = BENCHMARK.validate_artifact(_report(revision=dirty_revision, dirty=True), REVISION)
    assert any("dirty" in problem for problem in problems)
    assert any("40-hex" in problem for problem in problems)


def test_validator_rejects_a_revision_that_differs_from_head() -> None:
    other = "f" * 40
    problems = BENCHMARK.validate_artifact(_report(revision=other), REVISION)
    assert problems == [f"source_revision {other!r} != HEAD {REVISION!r}"]


def test_validator_rejects_a_row_without_exactly_one_tier() -> None:
    problems = BENCHMARK.validate_artifact(_report(tiers=("REAL_MEDIA_FILE", None)), REVISION)
    assert any("execution_tier" in problem for problem in problems)
    problems = BENCHMARK.validate_artifact(_report(tiers=("MIXED",)), REVISION)
    assert any("execution_tier" in problem for problem in problems)


def test_validator_rejects_a_production_or_l4_claim() -> None:
    problems = BENCHMARK.validate_artifact(_report(production=True, l4=True), REVISION)
    assert "truth.production must be false" in problems
    assert "truth.l4 must be false" in problems


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()


def test_history_probe_resolves_local_commits_without_fetching() -> None:
    """The shallow-clone probe answers from the local object database first."""
    head = _git("rev-parse", "HEAD")
    assert _has_commit(head) is True
    assert _has_commit("0" * 40) is False
    assert _ensure_history(head) is True


def test_ci_runs_the_wave9_campaign_in_its_own_isolated_worktree() -> None:
    """The 70-mutant campaign has a dedicated job with its own bounded budget."""
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )
    job = workflow["jobs"]["wave9-real-media-mutations"]
    assert job["timeout-minutes"] <= 25
    runs = [step.get("run", "") for step in job["steps"]]
    assert any("git worktree add --detach" in run for run in runs)
    step = next(
        s for s in job["steps"] if "run_wave9_real_media_slice_mutations.py" in (s.get("run") or "")
    )
    assert "mutation-worktree" in step["working-directory"]
    assert step.get("env", {}).get("PYTHONDONTWRITEBYTECODE") == "1"
    assert any("git diff --exit-code" in run for run in runs)
    assert any("git worktree remove --force" in run for run in runs)

    core = workflow["jobs"]["execution-core-mutations"]
    assert core["timeout-minutes"] <= 30
    assert not any(
        "run_wave9_real_media_slice_mutations.py" in (s.get("run") or "") for s in core["steps"]
    ), "the Wave 9 campaign must not spend the pinned execution-core budget"


def _is_evidence_only(path: str) -> bool:
    """Whether one exact path is outside the measured implementation surface."""
    return any(path == allowed or path.startswith(allowed) for allowed in EVIDENCE_ONLY_PATHS)


def _code_changed_since(revision: str, head: str) -> list[str]:
    """Paths that are not evidence and changed between *revision* and *head*."""
    changed = [
        line for line in _git("diff", "--name-only", f"{revision}..{head}").splitlines() if line
    ]
    return [path for path in changed if not _is_evidence_only(path)]


def test_committed_artifacts_are_clean_tiered_and_head_bound() -> None:
    artifacts = sorted(ARTIFACTS.glob("wave9_real_media_slice_*.json"))
    assert artifacts, f"no Wave 9 benchmark artifact under {ARTIFACTS}"
    head = _git("rev-parse", "HEAD")
    for artifact in artifacts:
        report = json.loads(artifact.read_text(encoding="utf-8"))
        assert BENCHMARK.validate_artifact(report) == [], artifact.name
        revision = report["source_revision"]
        assert _ensure_history(revision), (
            f"{artifact.name}: {revision} is not available in this checkout; "
            "the clone is too shallow to verify the revision it names"
        )
        assert _is_ancestor(revision, head), (
            f"{artifact.name}: {revision} is not an ancestor of HEAD"
        )
        if revision == head:
            continue
        unexpected = _code_changed_since(revision, head)
        if not unexpected:
            continue
        # A code change after an artifact's revision is allowed only when the
        # artifact declares the run that replaced it, that run exists, names a
        # descendant revision, and is itself head-bound with no code change after
        # it.  A historical artifact therefore has to point at live evidence;
        # the last word on the current tree can never be an old number.
        superseded_by = str(report.get("superseded_by") or "")
        assert superseded_by, (
            f"{artifact.name} names {revision}, but code changed afterwards: {unexpected}"
        )
        assert _reaches_head_bound_evidence(artifact, artifacts, head), (
            f"{artifact.name}: the supersession chain from {revision} never reaches live evidence"
        )


def _reaches_head_bound_evidence(
    artifact: Path, artifacts: list[Path], head: str, _depth: int = 0
) -> bool:
    """Follow ``superseded_by`` until an artifact that no code change invalidates.

    Every hop must name a real artifact, a descendant revision and a valid
    report; the chain must terminate in a run that is still head-bound.  A
    historical artifact therefore cannot be the last word on the current tree.
    """
    # The chain cannot be longer than the artifact set; this is a cycle guard,
    # not a policy bound, so it tracks the number of committed artifacts.
    if _depth > len(artifacts):
        return False
    report = json.loads(artifact.read_text(encoding="utf-8"))
    revision = str(report.get("source_revision") or "")
    if revision == head or not _code_changed_since(revision, head):
        return True
    successor_revision = str(report.get("superseded_by") or "")
    if not successor_revision or not _ensure_history(successor_revision):
        return False
    successor = next(
        (
            candidate
            for candidate in artifacts
            if json.loads(candidate.read_text(encoding="utf-8")).get("source_revision")
            == successor_revision
        ),
        None,
    )
    if successor is None:
        return False
    if BENCHMARK.validate_artifact(json.loads(successor.read_text(encoding="utf-8"))) != []:
        return False
    if not _is_ancestor(revision, successor_revision):
        return False
    return _reaches_head_bound_evidence(successor, artifacts, head, _depth + 1)


def test_markdown_report_states_the_truth_level_and_every_tier() -> None:
    artifacts = sorted(ARTIFACTS.glob("wave9_real_media_slice_*.md"))
    assert artifacts, f"no Wave 9 benchmark markdown under {ARTIFACTS}"
    for artifact in artifacts:
        text = artifact.read_text(encoding="utf-8")
        assert "not a production measurement" in text, artifact.name
        assert "not L4 evidence" in text, artifact.name
        assert "| Benchmark | execution_tier |" in text, artifact.name
        for tier in BENCHMARK.EXECUTION_TIERS:
            assert tier in text, f"{artifact.name} never names {tier}"


def test_coordination_board_is_evidence_and_source_is_not() -> None:
    """Only the known non-runtime files are exempt from benchmark rebinding.

    ``EVIDENCE_ONLY_PATHS`` decides what "no code changed after the artifact" means.
    Coordination and these two static audit modules do not change the measured
    implementation. Keep every test exemption at the exact-file level; tests outside
    this pair, product code and scripts must still invalidate stale measurements.
    """
    expected_test_files = {
        "tests/architecture/test_nagar_truth_revalidation.py",
        "tests/architecture/test_wave9_benchmark_evidence.py",
    }
    assert ".agents/" in EVIDENCE_ONLY_PATHS
    assert {
        path for path in EVIDENCE_ONLY_PATHS if path.startswith("tests/")
    } == expected_test_files
    assert _is_evidence_only("tests/architecture/test_nagar_truth_revalidation.py")
    assert _is_evidence_only("tests/architecture/test_wave9_benchmark_evidence.py")
    assert not _is_evidence_only("tests/unit/test_unrelated_behavior.py")
    assert not _is_evidence_only("src/nexus_ai_agent/creative/example.py")
    assert not _is_evidence_only("scripts/example.py")
