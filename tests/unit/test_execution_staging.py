"""Attempt-scoped staging isolation tests (NEXUS V1).

The database and the filesystem are not one transaction, so the filesystem
half of publication must be provably contained.  Each test names the property
it proves; the security cases map to the mission's staging requirements:

    * cross-attempt isolation
    * path-traversal protection
    * symlink handling
    * no provider-controlled final path
    * no direct write to the authoritative namespace
    * cleanup / quarantine

Attempt ids are the real ``attempt_<hex>`` form minted by
``jobs.creative_passport.attempt_id``.
"""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from nexus_ai_agent.execution import staging as staging_module
from nexus_ai_agent.execution.staging import (
    AttemptStaging,
    QuarantineRetention,
    QuarantineRetentionPolicy,
    StagingBoundaryError,
    quarantine_retention_policy_from_env,
)
from nexus_ai_agent.tools.filesystem_policy import FilesystemBoundaryError, WorkspaceFilesystem

ATTEMPT_1 = "attempt_1a2b3c"
ATTEMPT_2 = "attempt_9f8e7d"


def _staging(
    tmp_path: Path, *, attempt: str = ATTEMPT_1, final: Path | None = None
) -> AttemptStaging:
    return AttemptStaging(
        tmp_path / "staging_root",
        job_id="job-1",
        attempt_id=attempt,
        final_root=final,
    )


# --------------------------------------------------------------------------- #
# Layout + basic write
# --------------------------------------------------------------------------- #
def test_staging_layout_is_attempt_scoped(tmp_path: Path) -> None:
    staging = _staging(tmp_path)
    directory = staging.prepare()
    assert directory == tmp_path / "staging_root" / "job-1" / ATTEMPT_1 / "staging"
    assert directory.is_dir()


def test_write_then_read_back(tmp_path: Path) -> None:
    staging = _staging(tmp_path)
    path = staging.write("artifact.bin", b"hello")
    assert path.read_bytes() == b"hello"
    assert path.parent == staging.prepare()


# --------------------------------------------------------------------------- #
# Cross-attempt isolation
# --------------------------------------------------------------------------- #
def test_two_attempts_never_share_a_staging_tree(tmp_path: Path) -> None:
    first = _staging(tmp_path, attempt=ATTEMPT_1)
    second = _staging(tmp_path, attempt=ATTEMPT_2)
    first.write("a.bin", b"attempt-1")
    second.write("a.bin", b"attempt-2")
    assert first.stage_path("a.bin").read_bytes() == b"attempt-1"
    assert second.stage_path("a.bin").read_bytes() == b"attempt-2"
    assert first.prepare() != second.prepare()
    assert not first.prepare().is_relative_to(second.prepare())


def test_one_attempt_cannot_address_another_attempts_staging(tmp_path: Path) -> None:
    first = _staging(tmp_path, attempt=ATTEMPT_1)
    first.prepare()
    # A traversal into the sibling attempt is refused before any I/O.
    with pytest.raises(StagingBoundaryError):
        first.stage_path(f"../{ATTEMPT_2}/staging/a.bin")


# --------------------------------------------------------------------------- #
# Path-traversal + absolute-path protection
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("bad", ["../evil", "..", "a/../../b", "/etc/passwd", "a/b", "a\\b", ""])
def test_stage_path_rejects_unsafe_names(tmp_path: Path, bad: str) -> None:
    staging = _staging(tmp_path)
    with pytest.raises(StagingBoundaryError):
        staging.stage_path(bad)


@pytest.mark.parametrize("bad", ["../evil", "/abs", "a/../../b"])
def test_write_rejects_unsafe_names(tmp_path: Path, bad: str) -> None:
    staging = _staging(tmp_path)
    with pytest.raises(StagingBoundaryError):
        staging.write(bad, b"x")


def test_constructor_rejects_unsafe_job_or_attempt_ids(tmp_path: Path) -> None:
    with pytest.raises(StagingBoundaryError):
        AttemptStaging(tmp_path, job_id="../escape", attempt_id="a")
    with pytest.raises(StagingBoundaryError):
        AttemptStaging(tmp_path, job_id="j", attempt_id="a/b")


# --------------------------------------------------------------------------- #
# Symlink handling
# --------------------------------------------------------------------------- #
def test_stage_path_rejects_a_symlinked_leaf(tmp_path: Path) -> None:
    staging = _staging(tmp_path)
    staging.prepare()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret")
    os.symlink(outside, staging.prepare() / "link.bin")
    with pytest.raises(StagingBoundaryError):
        staging.stage_path("link.bin")


def test_write_never_follows_a_swapped_symlink(tmp_path: Path) -> None:
    staging = _staging(tmp_path)
    staging.prepare()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret")
    os.symlink(outside, staging.prepare() / "swap.bin")
    with pytest.raises(StagingBoundaryError):
        staging.write("swap.bin", b"overwrite")
    assert outside.read_bytes() == b"secret", "a symlink swap must not redirect the write"


# --------------------------------------------------------------------------- #
# No provider-controlled final path / no direct authoritative write
# --------------------------------------------------------------------------- #
def test_publish_requires_a_declared_final_root(tmp_path: Path) -> None:
    staging = _staging(tmp_path)
    staged = staging.write("a.bin", b"x")
    with pytest.raises(StagingBoundaryError):
        staging.publish(staged, "final/a.bin")


def test_publish_moves_into_the_declared_final_root(tmp_path: Path) -> None:
    final = tmp_path / "final_root"
    staging = _staging(tmp_path, final=final)
    staged = staging.write("a.bin", b"payload")
    published = staging.publish(staged, "nested/a.bin")
    assert published == final / "nested" / "a.bin"
    assert published.read_bytes() == b"payload"
    assert not staged.exists(), "publish is a move, not a copy"


def test_publish_rejects_a_target_outside_the_final_root(tmp_path: Path) -> None:
    final = tmp_path / "final_root"
    staging = _staging(tmp_path, final=final)
    staged = staging.write("a.bin", b"x")
    with pytest.raises(StagingBoundaryError):
        staging.publish(staged, "../escape/a.bin")


def test_publish_rejects_a_target_inside_the_staging_root(tmp_path: Path) -> None:
    staging = _staging(tmp_path, final=tmp_path / "staging_root")
    staged = staging.write("a.bin", b"x")
    with pytest.raises(StagingBoundaryError):
        staging.publish(staged, f"job-1/{ATTEMPT_1}/staging/again.bin")


def test_publish_rejects_a_source_outside_this_attempts_staging(tmp_path: Path) -> None:
    final = tmp_path / "final_root"
    staging = _staging(tmp_path, final=final)
    stray = tmp_path / "stray.bin"
    stray.write_bytes(b"x")
    with pytest.raises(StagingBoundaryError):
        staging.publish(stray, "a.bin")


# --------------------------------------------------------------------------- #
# Cleanup / quarantine
# --------------------------------------------------------------------------- #
def test_cleanup_removes_the_attempt_tree(tmp_path: Path) -> None:
    staging = _staging(tmp_path)
    staging.write("a.bin", b"x")
    staging.cleanup()
    assert not (tmp_path / "staging_root" / "job-1" / ATTEMPT_1).exists()


def test_quarantine_moves_the_attempt_tree_aside(tmp_path: Path) -> None:
    staging = _staging(tmp_path)
    staging.write("a.bin", b"x")
    destination = staging.quarantine("verification_failed")
    expected = (
        tmp_path / "staging_root" / "_quarantine" / "job-1" / f"{ATTEMPT_1}.verification_failed"
    )
    assert destination == expected
    assert (destination / "staging" / "a.bin").read_bytes() == b"x"
    assert not (tmp_path / "staging_root" / "job-1" / ATTEMPT_1).exists()


def test_quarantine_rejects_an_unsafe_reason(tmp_path: Path) -> None:
    staging = _staging(tmp_path)
    staging.prepare()
    with pytest.raises(StagingBoundaryError):
        staging.quarantine("../escape")


# --------------------------------------------------------------------------- #
# Adversarial symlink / traversal boundary (the mission's staging requirements)
# --------------------------------------------------------------------------- #
def _outside(tmp_path: Path) -> Path:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "marker").write_bytes(b"outside")
    return outside


def test_prepare_rejects_a_symlinked_job_ancestor(tmp_path: Path) -> None:
    outside = _outside(tmp_path)
    root = tmp_path / "staging_root"
    root.mkdir()
    os.symlink(outside, root / "job-1")  # job_id ancestor is a symlink
    staging = _staging(tmp_path)
    with pytest.raises(StagingBoundaryError):
        staging.prepare()
    assert not (outside / ATTEMPT_1).exists(), "no write may escape via a symlinked ancestor"


def test_write_rejects_a_symlinked_attempt_ancestor(tmp_path: Path) -> None:
    outside = _outside(tmp_path)
    root = tmp_path / "staging_root"
    (root / "job-1").mkdir(parents=True)
    os.symlink(outside, root / "job-1" / ATTEMPT_1)  # attempt_id ancestor is a symlink
    staging = _staging(tmp_path)
    with pytest.raises(StagingBoundaryError):
        staging.write("a.bin", b"x")
    assert not (outside / "staging").exists()


def test_prepare_rejects_a_symlinked_staging_directory(tmp_path: Path) -> None:
    outside = _outside(tmp_path)
    root = tmp_path / "staging_root"
    (root / "job-1" / ATTEMPT_1).mkdir(parents=True)
    os.symlink(outside, root / "job-1" / ATTEMPT_1 / "staging")  # leaf dir is a symlink
    staging = _staging(tmp_path)
    with pytest.raises(StagingBoundaryError):
        staging.prepare()


def test_cleanup_never_follows_a_symlinked_attempt_ancestor(tmp_path: Path) -> None:
    outside = _outside(tmp_path)
    root = tmp_path / "staging_root"
    (root / "job-1").mkdir(parents=True)
    os.symlink(outside, root / "job-1" / ATTEMPT_1)
    staging = _staging(tmp_path)
    with pytest.raises(StagingBoundaryError):
        staging.cleanup()
    assert (outside / "marker").exists(), "cleanup must not delete through a symlink"


def test_publish_rejects_a_symlinked_staged_source(tmp_path: Path) -> None:
    final = tmp_path / "final_root"
    outside = _outside(tmp_path)
    staging = _staging(tmp_path, final=final)
    staging.prepare()
    os.symlink(outside / "marker", staging.prepare() / "link.bin")
    with pytest.raises(StagingBoundaryError):
        staging.publish(staging.prepare() / "link.bin", "a.bin")
    assert not (final / "a.bin").exists()
    assert (outside / "marker").exists(), "publish must not move the symlink target"


def test_publish_rejects_a_symlink_substitution_inside_staging(tmp_path: Path) -> None:
    """The exact 3B bug: a symlink inside staging must not substitute its target."""
    final = tmp_path / "final_root"
    staging = _staging(tmp_path, final=final)
    staging.prepare()
    real = staging.prepare() / "real.bin"
    real.write_bytes(b"real-bytes")
    os.symlink(real, staging.prepare() / "link.bin")
    with pytest.raises(StagingBoundaryError):
        staging.publish(staging.prepare() / "link.bin", "a.bin")
    assert real.read_bytes() == b"real-bytes", "the symlink target must not be moved"
    assert not (final / "a.bin").exists()


def test_publish_rejects_a_non_regular_staged_source(tmp_path: Path) -> None:
    final = tmp_path / "final_root"
    staging = _staging(tmp_path, final=final)
    (staging.prepare() / "adir").mkdir(parents=True, exist_ok=True)
    with pytest.raises(StagingBoundaryError):
        staging.publish(staging.prepare() / "adir", "a.bin")


def test_quarantine_rejects_a_symlinked_quarantine_root(tmp_path: Path) -> None:
    outside = _outside(tmp_path)
    staging = _staging(tmp_path)
    staging.write("a.bin", b"x")
    os.symlink(outside, tmp_path / "staging_root" / "_quarantine")
    with pytest.raises(StagingBoundaryError):
        staging.quarantine("failed")
    assert not (outside / "job-1").exists()


def test_quarantine_rejects_a_symlinked_quarantine_job_directory(tmp_path: Path) -> None:
    outside = _outside(tmp_path)
    staging = _staging(tmp_path)
    staging.write("a.bin", b"x")
    quarantine = tmp_path / "staging_root" / "_quarantine"
    quarantine.mkdir()
    os.symlink(outside, quarantine / "job-1")
    with pytest.raises(StagingBoundaryError):
        staging.quarantine("failed")


# --------------------------------------------------------------------------- #
# Outside-the-root preservation proofs: a refused operation must leave every
# external byte untouched (the mission's "prove nothing outside was mutated")
# --------------------------------------------------------------------------- #
def test_quarantine_rejects_a_symlinked_destination_leaf(tmp_path: Path) -> None:
    """A destination leaf pointing outside is *rejected*, not replaced."""
    outside = _outside(tmp_path)
    staging = _staging(tmp_path)
    staging.write("a.bin", b"x")
    destination = tmp_path / "staging_root" / "_quarantine" / "job-1"
    destination.mkdir(parents=True)
    os.symlink(outside, destination / f"{ATTEMPT_1}.failed")
    with pytest.raises(StagingBoundaryError):
        staging.quarantine("failed")
    assert (outside / "marker").read_bytes() == b"outside"
    assert sorted(os.listdir(outside)) == ["marker"]  # nothing landed outside
    assert not (outside / f"{ATTEMPT_1}.failed").exists()


def test_quarantine_source_symlink_never_moves_an_external_tree(tmp_path: Path) -> None:
    outside = _outside(tmp_path)
    (outside / "deep").mkdir()
    (outside / "deep" / "victim.txt").write_bytes(b"victim")
    root = tmp_path / "staging_root"
    (root / "job-1").mkdir(parents=True)
    os.symlink(outside / "deep", root / "job-1" / ATTEMPT_1)
    staging = _staging(tmp_path)
    with pytest.raises(StagingBoundaryError):
        staging.quarantine("failed")
    assert (outside / "deep" / "victim.txt").read_bytes() == b"victim"
    assert not (root / "_quarantine" / "job-1").exists()  # refused before any mutation


def test_cleanup_never_deletes_outside_root_content(tmp_path: Path) -> None:
    outside = _outside(tmp_path)
    root = tmp_path / "staging_root"
    (root / "job-1").mkdir(parents=True)
    os.symlink(outside, root / "job-1" / ATTEMPT_1)
    staging = _staging(tmp_path)
    with pytest.raises(StagingBoundaryError):
        staging.cleanup()
    assert (outside / "marker").read_bytes() == b"outside"  # outside survived


def test_cleanup_unlinks_leaf_symlinks_without_following_them(tmp_path: Path) -> None:
    outside = _outside(tmp_path)
    staging = _staging(tmp_path)
    staging.write("a.bin", b"x")
    os.symlink(outside / "marker", staging.staging_dir / "link.bin")
    staging.cleanup()
    assert (outside / "marker").read_bytes() == b"outside"  # the target survived
    assert not (tmp_path / "staging_root" / "job-1" / ATTEMPT_1).exists()


def test_publish_never_touches_a_symlinked_source_target(tmp_path: Path) -> None:
    outside = _outside(tmp_path)
    final = tmp_path / "final_root"
    staging = _staging(tmp_path, final=final)
    staging.prepare()
    os.symlink(outside / "marker", staging.staging_dir / "a.bin")
    with pytest.raises(StagingBoundaryError):
        staging.publish(staging.staging_dir / "a.bin", "a.bin")
    assert (outside / "marker").read_bytes() == b"outside"  # secret never moved
    assert not (final / "a.bin").exists()


def test_remove_destination_refuses_a_symlinked_destination(tmp_path: Path) -> None:
    """The pre-removal step itself fails closed on a hostile destination: a
    security boundary error must raise, never be silently swallowed."""
    outside = _outside(tmp_path)
    staging = _staging(tmp_path)
    staging.prepare()
    dest_parent = tmp_path / "staging_root" / "_quarantine" / "job-1"
    dest_parent.mkdir(parents=True)
    os.symlink(outside, dest_parent / "hostile.dest")
    with pytest.raises(StagingBoundaryError):
        staging._remove_destination("_quarantine/job-1/hostile.dest")
    assert (outside / "marker").read_bytes() == b"outside"
    assert sorted(os.listdir(outside)) == ["marker"]


def test_cleanup_malformed_attempt_path_fails_closed(tmp_path: Path) -> None:
    """A directory-valued ``rmtree`` target cannot escape: malformed relative
    paths are refused by the boundary, never interpreted."""
    from nexus_ai_agent.tools.filesystem_policy import FilesystemBoundaryError, WorkspaceFilesystem

    outside = _outside(tmp_path)
    root = tmp_path / "staging_root"
    root.mkdir()
    fs = WorkspaceFilesystem(root)
    with pytest.raises(FilesystemBoundaryError):
        fs.remove_tree("../outside")
    with pytest.raises(FilesystemBoundaryError):
        fs.remove_tree("job-1/../../outside")
    assert (outside / "marker").read_bytes() == b"outside"


@pytest.mark.parametrize("bad", ["a\\..\\b", "..\\evil", "a/../../b", "\\abs", "a\x00b"])
def test_publish_rejects_mixed_separator_and_nul_targets(tmp_path: Path, bad: str) -> None:
    final = tmp_path / "final_root"
    staging = _staging(tmp_path, final=final)
    staged = staging.write("a.bin", b"x")
    with pytest.raises(StagingBoundaryError):
        staging.publish(staged, bad)


def test_publish_rejects_a_provider_absolute_destination(tmp_path: Path) -> None:
    final = tmp_path / "final_root"
    staging = _staging(tmp_path, final=final)
    staged = staging.write("a.bin", b"x")
    with pytest.raises(StagingBoundaryError):
        staging.publish(staged, str(tmp_path / "elsewhere" / "a.bin"))


def test_publish_overwrites_an_existing_final_artifact_atomically(tmp_path: Path) -> None:
    final = tmp_path / "final_root"
    staging = _staging(tmp_path, final=final)
    first = staging.publish(staging.write("a.bin", b"old"), "a.bin")
    assert first.read_bytes() == b"old"
    second = staging.publish(staging.write("b.bin", b"new"), "a.bin")
    assert second.read_bytes() == b"new"


def test_failed_publication_leaves_no_partial_artifact(tmp_path: Path) -> None:
    final = tmp_path / "final_root"
    staging = _staging(tmp_path, final=final)
    staging.prepare()
    with pytest.raises(StagingBoundaryError):
        staging.publish(staging.prepare() / "missing.bin", "a.bin")
    assert not (final / "a.bin").exists()


def test_quarantine_replaces_an_existing_destination(tmp_path: Path) -> None:
    staging = _staging(tmp_path)
    staging.write("a.bin", b"first")
    first = staging.quarantine("failed")
    assert (first / "staging" / "a.bin").read_bytes() == b"first"
    # A second quarantine of the same attempt collides with the destination.
    staging.write("a.bin", b"second")
    second = staging.quarantine("failed")
    assert second == first
    assert (second / "staging" / "a.bin").read_bytes() == b"second"


def test_write_rejects_ancestor_symlink_swap_after_path_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real write remains contained if a checked ancestor is swapped."""
    staging = _staging(tmp_path)
    staging.prepare()
    outside = _outside(tmp_path)
    (outside / ATTEMPT_1 / "staging").mkdir(parents=True)
    original_assert = staging_module._assert_no_symlink_components

    def swap_after_component_check(base: Path, parts: tuple[str, ...]) -> None:
        original_assert(base, parts)
        if base == staging.staging_dir and parts == ("victim.bin",):
            (staging.root / "job-1").rename(staging.root / "job-1.saved")
            os.symlink(outside, staging.root / "job-1")

    # Attack in the precise gap after AttemptStaging's ancestor/leaf check but
    # before its filesystem mutation. A path-based open would write outside.
    monkeypatch.setattr(staging_module, "_assert_no_symlink_components", swap_after_component_check)
    with pytest.raises(StagingBoundaryError):
        staging.write("victim.bin", b"outside-write")
    assert (outside / "marker").read_bytes() == b"outside"
    assert not (outside / ATTEMPT_1 / "staging" / "victim.bin").exists()
    assert (staging.root / "job-1.saved" / ATTEMPT_1 / "staging").is_dir()


def test_publish_after_cleanup_wraps_missing_source_parent_as_staging_error(
    tmp_path: Path,
) -> None:
    """Publishing after cleanup must not leak a raw parent-walk OSError."""
    final = tmp_path / "final_root"
    staging = _staging(tmp_path, final=final)
    staging.prepare()
    staging.cleanup()
    with pytest.raises(StagingBoundaryError):
        staging.publish(staging.staging_dir / "missing.bin", "artifact.bin")
    assert not (final / "artifact.bin").exists()


# --------------------------------------------------------------------------- #
# Bounded retention for the _quarantine trees (task-262)
#
# Keep is the default; an operator opts into an age and/or size bound, and every
# sweep goes through the same WorkspaceFilesystem boundary, refusing a symlinked
# tree rather than following it, and journaling one decision per tree.
# --------------------------------------------------------------------------- #
def _quarantine_tree(root: Path, job_id: str, attempt: str, payload: bytes) -> Path:
    staging = AttemptStaging(root, job_id=job_id, attempt_id=attempt)
    staging.write("a.bin", payload)
    return staging.quarantine("failed")


def _aged_tree(root: Path, job_id: str, attempt: str, *, age_seconds: float) -> Path:
    """Quarantine a tree, then backdate its mtime by ``age_seconds``."""
    tree = _quarantine_tree(root, job_id, attempt, b"forensic-bytes")
    old = time.time() - age_seconds
    for path in [tree, *tree.rglob("*")]:
        os.utime(path, (old, old))
    return tree


def _journal_writer(root: str, worker_id: int, writes: int, barrier, errors) -> None:
    try:
        retention = QuarantineRetention(root)
        barrier.wait(timeout=60)
        for sequence in range(writes):
            retention._append_journal_record({"worker": worker_id, "sequence": sequence})
    except BaseException as exc:  # pragma: no cover - surfaced through the parent
        errors.put(f"{worker_id}: {type(exc).__name__}: {exc}")
        raise


def _sweep_worker(root: str, barrier) -> None:
    barrier.wait(timeout=60)
    QuarantineRetention(root, policy=QuarantineRetentionPolicy(max_age_seconds=0)).prune()


def _hold_retention_lock(root: str, ready, release) -> None:
    retention = QuarantineRetention(root)
    with retention._sweep_lock():
        ready.set()
        release.wait(timeout=60)


def test_retention_defaults_to_keep_everything(tmp_path: Path) -> None:
    """No policy => nothing is removed, and every tree is journaled as retained."""
    root = tmp_path / "staging_root"
    tree = _aged_tree(root, "job-1", ATTEMPT_1, age_seconds=10**7)
    decisions = QuarantineRetention(root).prune()
    assert [(d.job_id, d.tree, d.removed, d.reason) for d in decisions] == [
        ("job-1", f"{ATTEMPT_1}.failed", False, "retained")
    ]
    assert tree.exists(), "the default policy must never delete forensic evidence"


def test_retention_policy_is_inert_without_a_bound() -> None:
    policy = QuarantineRetentionPolicy()
    assert policy.enabled is False
    assert QuarantineRetentionPolicy(max_age_seconds=1).enabled is True
    assert QuarantineRetentionPolicy(max_total_bytes=1).enabled is True
    with pytest.raises(ValueError):
        QuarantineRetentionPolicy(max_age_seconds=-1)
    with pytest.raises(ValueError):
        QuarantineRetentionPolicy(max_total_bytes=-1)


@pytest.mark.parametrize(
    "raw", ["nan", "NaN", "NAN", "inf", "+inf", "-inf", "Infinity", "-Infinity", "1e400", "-1e400"]
)
def test_retention_env_age_rejects_every_non_finite_spelling(raw: str) -> None:
    with pytest.raises(ValueError):
        quarantine_retention_policy_from_env({"NEXUS_QUARANTINE_MAX_AGE_SECONDS": raw})


@pytest.mark.parametrize(
    "value",
    [
        float("nan"),
        float("inf"),
        float("-inf"),
        True,
        "1e400",
        pytest.param(10**1000, id="huge-int"),
    ],
)
def test_retention_policy_rejects_non_finite_or_non_numeric_age(value: object) -> None:
    with pytest.raises(ValueError):
        QuarantineRetentionPolicy(max_age_seconds=value)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), True, 1.0, "1"])
def test_retention_policy_rejects_non_integer_or_non_finite_byte_bound(value: object) -> None:
    with pytest.raises(ValueError):
        QuarantineRetentionPolicy(max_total_bytes=value)  # type: ignore[arg-type]


def test_retention_policy_accepts_zero_and_the_platform_integer_bound() -> None:
    zero = QuarantineRetentionPolicy(max_age_seconds=0, max_total_bytes=0)
    assert zero.enabled is True
    large = QuarantineRetentionPolicy(max_total_bytes=sys.maxsize)
    assert large.max_total_bytes == sys.maxsize
    assert large.enabled is True
    with pytest.raises(ValueError, match="sys.maxsize"):
        QuarantineRetentionPolicy(max_total_bytes=sys.maxsize + 1)


def test_retention_env_rejects_a_byte_bound_above_the_platform_max() -> None:
    with pytest.raises(ValueError, match="sys.maxsize"):
        quarantine_retention_policy_from_env(
            {"NEXUS_QUARANTINE_MAX_TOTAL_BYTES": str(sys.maxsize + 1)}
        )
    policy = quarantine_retention_policy_from_env(
        {"NEXUS_QUARANTINE_MAX_TOTAL_BYTES": str(sys.maxsize)}
    )
    assert policy.max_total_bytes == sys.maxsize


def test_retention_env_preserves_defaults_and_valid_zero() -> None:
    for raw in (None, "", "   "):
        env = {} if raw is None else {"NEXUS_QUARANTINE_MAX_AGE_SECONDS": raw}
        policy = quarantine_retention_policy_from_env(env)
        assert policy.enabled is False
        assert policy.max_age_seconds is None
        assert policy.max_total_bytes is None
    assert quarantine_retention_policy_from_env(
        {"NEXUS_QUARANTINE_MAX_AGE_SECONDS": "0", "NEXUS_QUARANTINE_MAX_TOTAL_BYTES": "0"}
    ) == QuarantineRetentionPolicy(max_age_seconds=0.0, max_total_bytes=0)


def test_retention_env_rejects_malformed_and_float_byte_values() -> None:
    with pytest.raises(ValueError):
        quarantine_retention_policy_from_env({"NEXUS_QUARANTINE_MAX_AGE_SECONDS": "soon"})
    with pytest.raises(ValueError):
        quarantine_retention_policy_from_env({"NEXUS_QUARANTINE_MAX_TOTAL_BYTES": "1.5"})
    with pytest.raises(ValueError):
        quarantine_retention_policy_from_env({"NEXUS_QUARANTINE_MAX_TOTAL_BYTES": "1e400"})


def test_retention_age_bound_removes_only_the_old_tree(tmp_path: Path) -> None:
    root = tmp_path / "staging_root"
    old = _aged_tree(root, "job-old", ATTEMPT_1, age_seconds=10_000)
    fresh = _aged_tree(root, "job-fresh", ATTEMPT_2, age_seconds=1)
    decisions = QuarantineRetention(
        root, policy=QuarantineRetentionPolicy(max_age_seconds=100)
    ).prune()
    by_job = {d.job_id: d for d in decisions}
    assert by_job["job-old"].removed is True
    assert by_job["job-old"].reason == "age_exceeded"
    assert by_job["job-fresh"].removed is False
    assert not old.exists() and fresh.exists()
    # the pruned job directory is cleaned up too (no empty dir accumulates)
    assert not (root / "_quarantine" / "job-old").exists()


def test_retention_size_bound_prunes_oldest_first(tmp_path: Path) -> None:
    root = tmp_path / "staging_root"
    old = _aged_tree(root, "job-old", ATTEMPT_1, age_seconds=10_000)
    fresh = _aged_tree(root, "job-fresh", ATTEMPT_2, age_seconds=1)
    one = sum(p.stat().st_size for p in old.rglob("*") if p.is_file())
    # A budget that fits exactly one tree forces the oldest out and keeps the rest.
    decisions = QuarantineRetention(
        root, policy=QuarantineRetentionPolicy(max_total_bytes=one)
    ).prune()
    removed = {d.job_id for d in decisions if d.removed}
    assert removed == {"job-old"}, "the oldest tree is pruned first"
    assert not old.exists() and fresh.exists()


def test_retention_size_bound_keeps_everything_within_budget(tmp_path: Path) -> None:
    root = tmp_path / "staging_root"
    tree = _aged_tree(root, "job-1", ATTEMPT_1, age_seconds=5)
    size = sum(p.stat().st_size for p in tree.rglob("*") if p.is_file())
    decisions = QuarantineRetention(
        root, policy=QuarantineRetentionPolicy(max_total_bytes=size + 1000)
    ).prune()
    assert [d.removed for d in decisions] == [False]
    assert tree.exists()


def test_retention_journal_records_every_tree_removed_or_kept(tmp_path: Path) -> None:
    root = tmp_path / "staging_root"
    _aged_tree(root, "job-old", ATTEMPT_1, age_seconds=10_000)
    _aged_tree(root, "job-fresh", ATTEMPT_2, age_seconds=1)
    decisions = QuarantineRetention(
        root, policy=QuarantineRetentionPolicy(max_age_seconds=100)
    ).prune()
    assert len(decisions) == 2, "one decision per tree: removal is never silent"
    assert {d.reason for d in decisions} == {"age_exceeded", "retained"}
    assert all(isinstance(d.size_bytes, int) and d.size_bytes > 0 for d in decisions)


def test_retention_on_a_root_without_quarantine_is_a_noop(tmp_path: Path) -> None:
    root = tmp_path / "staging_root"
    root.mkdir()
    assert QuarantineRetention(root).prune() == []
    assert QuarantineRetention(tmp_path / "absent").prune() == []


def test_retention_refuses_a_symlinked_quarantine_root(tmp_path: Path) -> None:
    """A symlinked ``_quarantine`` is refused, never followed (nothing escapes)."""
    outside = _outside(tmp_path)
    root = tmp_path / "staging_root"
    root.mkdir()
    os.symlink(outside, root / "_quarantine")
    retention = QuarantineRetention(root, policy=QuarantineRetentionPolicy(max_age_seconds=0))
    with pytest.raises(StagingBoundaryError):
        retention.prune()
    assert (outside / "marker").read_bytes() == b"outside"


def test_retention_refuses_a_symlinked_quarantine_job_directory(tmp_path: Path) -> None:
    outside = _outside(tmp_path)
    root = tmp_path / "staging_root"
    (root / "_quarantine").mkdir(parents=True)
    os.symlink(outside, root / "_quarantine" / "job-1")
    retention = QuarantineRetention(root, policy=QuarantineRetentionPolicy(max_age_seconds=0))
    with pytest.raises(StagingBoundaryError):
        retention.prune()
    assert (outside / "marker").read_bytes() == b"outside"


def test_retention_never_deletes_through_a_symlinked_tree(tmp_path: Path) -> None:
    """A symlinked tree leaf is skipped by measurement and refused on removal."""
    outside = _outside(tmp_path)
    root = tmp_path / "staging_root"
    tree = _aged_tree(root, "job-1", ATTEMPT_1, age_seconds=10_000)
    os.symlink(outside, tree / "escape")  # a symlink planted inside the tree
    retention = QuarantineRetention(root, policy=QuarantineRetentionPolicy(max_age_seconds=0))
    retention.prune()
    assert (outside / "marker").read_bytes() == b"outside", "the symlink target is untouched"
    assert not tree.exists(), "the real tree is removed"


def _journal_records(root: Path) -> list[dict[str, object]]:
    lines = (root / "retention_journal.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def test_retention_journal_is_durable_and_append_only(tmp_path: Path) -> None:
    root = tmp_path / "staging_root"
    _aged_tree(root, "job-old", ATTEMPT_1, age_seconds=10_000)
    _aged_tree(root, "job-fresh", ATTEMPT_2, age_seconds=1)
    retention = QuarantineRetention(root, policy=QuarantineRetentionPolicy(max_age_seconds=100))
    first = retention.prune()
    second = retention.prune()

    records = _journal_records(root)
    outcomes = [record for record in records if record.get("phase") == "outcome"]
    assert len(outcomes) == 2, "each sweep appends one durable outcome record"
    assert len(records) == 3, "the deleting sweep also appends one intent record"
    assert [record["decisions"] for record in outcomes[0:1]] == [
        [
            {
                "job_id": decision.job_id,
                "tree": decision.tree,
                "size_bytes": decision.size_bytes,
                "age_seconds": decision.age_seconds,
                "removed": decision.removed,
                "reason": decision.reason,
                "held": decision.held,
            }
            for decision in first
        ]
    ]
    assert len(second) == 1
    assert second[0].removed is False and second[0].reason == "retained"


def test_retention_forensic_hold_beats_age_and_size_bounds(tmp_path: Path) -> None:
    root = tmp_path / "staging_root"
    held = _aged_tree(root, "job-held", ATTEMPT_1, age_seconds=10_000)
    doomed = _aged_tree(root, "job-doomed", ATTEMPT_2, age_seconds=10_000)
    policy = QuarantineRetentionPolicy(
        max_age_seconds=0, max_total_bytes=0, forensic_holds=frozenset({"job-held"})
    )
    decisions = QuarantineRetention(root, policy=policy).prune()
    by_job = {decision.job_id: decision for decision in decisions}
    assert held.exists(), "a forensic hold is never evicted"
    assert not doomed.exists()
    assert by_job["job-held"].held is True
    assert by_job["job-held"].removed is False
    assert by_job["job-held"].reason == "forensic_hold"
    assert by_job["job-doomed"].removed is True


def test_retention_policy_from_env_defaults_to_keep_and_fails_closed() -> None:
    default = quarantine_retention_policy_from_env({})
    assert default.enabled is False
    assert default.forensic_holds == frozenset()

    explicit = quarantine_retention_policy_from_env(
        {
            "NEXUS_QUARANTINE_MAX_AGE_SECONDS": "7",
            "NEXUS_QUARANTINE_MAX_TOTAL_BYTES": "1024",
            "NEXUS_QUARANTINE_FORENSIC_HOLDS": "job-a, job-b",
        }
    )
    assert explicit.max_age_seconds == 7
    assert explicit.max_total_bytes == 1024
    assert explicit.forensic_holds == frozenset({"job-a", "job-b"})

    with pytest.raises(ValueError, match="numeric"):
        quarantine_retention_policy_from_env({"NEXUS_QUARANTINE_MAX_AGE_SECONDS": "soon"})
    with pytest.raises(ValueError):
        quarantine_retention_policy_from_env({"NEXUS_QUARANTINE_MAX_TOTAL_BYTES": "-1"})


def test_retention_journal_recovers_an_intent_whose_delete_never_happened(
    tmp_path: Path,
) -> None:
    root = tmp_path / "staging_root"
    tree = _aged_tree(root, "job-1", ATTEMPT_1, age_seconds=10_000)
    intent = {
        "phase": "intent",
        "sweep_id": "crash-1",
        "recorded_at_epoch_s": 1.0,
        "decisions": [
            {
                "job_id": "job-1",
                "tree": f"{ATTEMPT_1}.failed",
                "size_bytes": 1,
                "age_seconds": 10_000.0,
                "removed": True,
                "reason": "age_exceeded",
                "held": False,
            }
        ],
    }
    (root / "retention_journal.jsonl").write_text(json.dumps(intent) + "\n", encoding="utf-8")
    decisions = QuarantineRetention(root).prune()
    assert [decision.removed for decision in decisions] == [False]
    assert tree.exists(), "recovery must not delete a tree it cannot prove was deleted"
    records = _journal_records(root)
    recovered = [r for r in records if r.get("phase") == "outcome" and r.get("recovered")]
    assert recovered, "the interrupted sweep must be closed with an outcome"
    assert recovered[0]["decisions"][0]["reason"] == "crash_before_delete"


def test_retention_journal_recovers_an_intent_whose_delete_completed(
    tmp_path: Path,
) -> None:
    root = tmp_path / "staging_root"
    root.mkdir()
    intent = {
        "phase": "intent",
        "sweep_id": "crash-2",
        "recorded_at_epoch_s": 1.0,
        "decisions": [
            {
                "job_id": "job-gone",
                "tree": f"{ATTEMPT_1}.failed",
                "size_bytes": 1,
                "age_seconds": 10_000.0,
                "removed": True,
                "reason": "age_exceeded",
                "held": False,
            }
        ],
    }
    (root / "retention_journal.jsonl").write_text(json.dumps(intent) + "\n", encoding="utf-8")
    assert QuarantineRetention(root).prune() == []
    records = _journal_records(root)
    recovered = [r for r in records if r.get("phase") == "outcome" and r.get("recovered")]
    assert recovered[0]["decisions"][0]["removed"] is True
    assert recovered[0]["decisions"][0]["reason"] == "recovered_after_crash"


def test_lock_body_oserror_is_not_relabeled_as_a_lock_failure(tmp_path: Path) -> None:
    """A disk or I/O error raised inside the critical section reaches the caller unchanged.

    Only failures to acquire the lock may be reported as "lock file operation
    failed safely"; relabeling the body's error hides the real cause.
    """
    (tmp_path / "root").mkdir()
    filesystem = WorkspaceFilesystem(tmp_path / "root", lock_timeout_seconds=5)
    disk_full = OSError(28, "No space left on device")
    with pytest.raises(OSError) as info:
        with filesystem.exclusive_lock(".body.lock"):
            raise disk_full
    assert info.value is disk_full
    assert not isinstance(info.value, FilesystemBoundaryError)


def test_retention_refuses_a_corrupt_journal(tmp_path: Path) -> None:
    root = tmp_path / "staging_root"
    _aged_tree(root, "job-1", ATTEMPT_1, age_seconds=10_000)
    (root / "retention_journal.jsonl").write_text("{not-json}\n", encoding="utf-8")
    with pytest.raises(StagingBoundaryError, match="corrupt"):
        QuarantineRetention(root).prune()


def test_retention_journal_append_leaves_no_staging_file(tmp_path: Path) -> None:
    root = tmp_path / "staging_root"
    _aged_tree(root, "job-1", ATTEMPT_1, age_seconds=10_000)
    QuarantineRetention(root, policy=QuarantineRetentionPolicy(max_age_seconds=0)).prune()
    assert not list(root.glob(".staging-*")), "atomic replace must not leave a temp file"


def test_retention_lock_file_is_durable_and_outside_quarantine(tmp_path: Path) -> None:
    root = tmp_path / "staging_root"
    _aged_tree(root, "job-1", ATTEMPT_1, age_seconds=10_000)
    QuarantineRetention(root, policy=QuarantineRetentionPolicy(max_age_seconds=0)).prune()
    lock = root / ".retention_journal.lock"
    assert lock.is_file(), "the lock file is coordination state and must not be removed"
    assert not (root / "_quarantine" / ".retention_journal.lock").exists()
    with lock.open("rb"):
        pass


def test_exclusive_lock_fails_explicitly_without_posix_dirfds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    filesystem = WorkspaceFilesystem(tmp_path)
    monkeypatch.setattr(os, "name", "nt")
    with pytest.raises(FilesystemBoundaryError, match="POSIX"):
        with filesystem.exclusive_lock("retention.lock"):
            pass


def test_retention_refuses_a_symlinked_lock_file(tmp_path: Path) -> None:
    outside = _outside(tmp_path)
    root = tmp_path / "staging_root"
    root.mkdir()
    os.symlink(outside / "marker", root / ".retention_journal.lock")
    with pytest.raises(StagingBoundaryError):
        QuarantineRetention(root).prune()
    assert (outside / "marker").read_bytes() == b"outside"


def test_retention_thread_writers_are_serialized(tmp_path: Path) -> None:
    root = tmp_path / "staging_root"
    root.mkdir()
    writers, writes = 8, 50
    barrier = threading.Barrier(writers)
    errors: list[BaseException] = []

    def writer(worker_id: int) -> None:
        try:
            retention = QuarantineRetention(root)
            barrier.wait(timeout=30)
            for sequence in range(writes):
                retention._append_journal_record({"worker": worker_id, "sequence": sequence})
        except BaseException as exc:  # pragma: no cover - assertion below
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(worker_id,)) for worker_id in range(writers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not errors
    records = _journal_records(root)
    ids = [(record["worker"], record["sequence"]) for record in records]
    assert len(records) == writers * writes
    assert len(set(ids)) == writers * writes


@pytest.mark.parametrize("trial", [0, 1, 2])
def test_retention_journal_survives_eight_process_writers(tmp_path: Path, trial: int) -> None:
    ctx = mp.get_context("spawn")
    root = tmp_path / f"staging_root_trial_{trial}"
    root.mkdir()
    processes, writes = 8, 200
    barrier = ctx.Barrier(processes)
    errors = ctx.Queue()
    children = [
        ctx.Process(
            target=_journal_writer,
            args=(str(root), trial * 1000 + worker_id, writes, barrier, errors),
        )
        for worker_id in range(processes)
    ]
    for child in children:
        child.start()
    for child in children:
        child.join(timeout=120)
    assert [child.exitcode for child in children] == [0] * processes
    failures: list[str] = []
    while True:
        try:
            failures.append(errors.get_nowait())
        except queue.Empty:
            break
    assert failures == []

    records = _journal_records(root)
    ids = [(record["worker"], record["sequence"]) for record in records]
    expected = {
        (trial * 1000 + worker_id, sequence)
        for worker_id in range(processes)
        for sequence in range(writes)
    }
    assert len(records) == len(expected)
    assert len(set(ids)) == len(expected)
    assert set(ids) == expected


def test_two_retention_sweeps_do_not_duplicate_deletions(tmp_path: Path) -> None:
    ctx = mp.get_context("spawn")
    root = tmp_path / "staging_root"
    _aged_tree(root, "job-1", ATTEMPT_1, age_seconds=10_000)
    _aged_tree(root, "job-2", ATTEMPT_2, age_seconds=10_000)
    barrier = ctx.Barrier(2)
    children = [ctx.Process(target=_sweep_worker, args=(str(root), barrier)) for _ in range(2)]
    for child in children:
        child.start()
    for child in children:
        child.join(timeout=60)
    assert [child.exitcode for child in children] == [0, 0]
    assert not (root / "_quarantine" / "job-1").exists()
    assert not (root / "_quarantine" / "job-2").exists()
    records = _journal_records(root)
    outcomes = [record for record in records if record.get("phase") == "outcome"]
    assert len({record["sweep_id"] for record in outcomes}) == len(outcomes)
    for outcome in outcomes:
        keys = [(decision["job_id"], decision["tree"]) for decision in outcome["decisions"]]
        assert len(keys) == len(set(keys))


def test_exclusive_locks_are_scoped_per_root(tmp_path: Path) -> None:
    first = WorkspaceFilesystem(tmp_path / "first")
    second = WorkspaceFilesystem(tmp_path / "second")
    first.root.mkdir()
    second.root.mkdir()
    held = threading.Event()
    release = threading.Event()

    def hold_first() -> None:
        with first.exclusive_lock("retention.lock"):
            held.set()
            release.wait(timeout=10)

    thread = threading.Thread(target=hold_first)
    thread.start()
    assert held.wait(timeout=10)
    try:
        with second.exclusive_lock("retention.lock", timeout_seconds=1):
            pass
    finally:
        release.set()
        thread.join(timeout=10)
    assert not thread.is_alive()


def test_prune_waits_for_the_retention_lock(tmp_path: Path) -> None:
    root = tmp_path / "staging_root"
    _aged_tree(root, "job-1", ATTEMPT_1, age_seconds=10_000)
    retention = QuarantineRetention(root, policy=QuarantineRetentionPolicy(max_age_seconds=0))
    started = threading.Event()
    finished = threading.Event()

    def sweep() -> None:
        started.set()
        retention.prune()
        finished.set()

    thread = threading.Thread(target=sweep)
    with retention._sweep_lock():
        thread.start()
        assert started.wait(timeout=5)
        assert not finished.wait(timeout=0.5), "prune must wait for the sweep lock"
    assert finished.wait(timeout=10)
    thread.join(timeout=10)
    assert not thread.is_alive()


def test_retention_lock_is_released_after_an_exception(tmp_path: Path) -> None:
    root = tmp_path / "staging_root"
    root.mkdir()
    retention = QuarantineRetention(root)
    with pytest.raises(RuntimeError):
        with retention._sweep_lock():
            raise RuntimeError("boom")
    with retention._sweep_lock():
        pass


def test_retention_lock_is_released_when_the_holder_process_dies(tmp_path: Path) -> None:
    ctx = mp.get_context("spawn")
    root = tmp_path / "staging_root"
    root.mkdir()
    ready = ctx.Event()
    release = ctx.Event()
    child = ctx.Process(target=_hold_retention_lock, args=(str(root), ready, release))
    child.start()
    try:
        assert ready.wait(timeout=30)
        child.terminate()
        child.join(timeout=30)
        assert not child.is_alive()
        with QuarantineRetention(root)._sweep_lock():
            pass
    finally:
        # Do not set the shared Event after terminating a waiter: the
        # multiprocessing semaphore can deadlock the parent. The child is
        # already dead, so there is nothing to wake.
        if child.is_alive():
            child.terminate()
            child.join(timeout=10)


def test_retention_journal_path_is_boundary_checked(tmp_path: Path) -> None:
    root = tmp_path / "staging_root"
    with pytest.raises(StagingBoundaryError):
        QuarantineRetention(root, journal_relpath="../escape.jsonl")
    with pytest.raises(StagingBoundaryError):
        QuarantineRetention(root, journal_relpath="/tmp/escape.jsonl")
    with pytest.raises(StagingBoundaryError):
        QuarantineRetention(root, journal_relpath="_quarantine/evidence.jsonl")


def test_retention_refuses_a_symlinked_journal(tmp_path: Path) -> None:
    outside = _outside(tmp_path)
    root = tmp_path / "staging_root"
    _aged_tree(root, "job-1", ATTEMPT_1, age_seconds=10_000)
    os.symlink(outside / "marker", root / "retention_journal.jsonl")
    with pytest.raises(StagingBoundaryError):
        QuarantineRetention(root, policy=QuarantineRetentionPolicy(max_age_seconds=0)).prune()
    assert (outside / "marker").read_bytes() == b"outside"


def test_cross_process_lock_timeout_is_reported_as_a_timeout(tmp_path: Path) -> None:
    """F-0033: a lock held by another process times out as ``TimeoutError``.

    The timeout used to be re-wrapped as a generic boundary error, so an operator
    could not tell "another sweep holds the lock" from "the path is unsafe".
    """
    import select
    import subprocess

    root = tmp_path / "staging_root"
    root.mkdir()
    lock_relpath = ".retention_journal.lock"
    holder_script = (
        "import fcntl, os, sys, time\n"
        f"fd = os.open({str(root / lock_relpath)!r}, os.O_CREAT | os.O_RDWR, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "print('held', flush=True)\n"
        "time.sleep(60)\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_script], stdout=subprocess.PIPE, text=True
    )
    try:
        assert holder.stdout is not None
        # Bounded readiness wait: a child that stalls before taking the lock must
        # fail this test, not hang the suite.
        ready, _, _ = select.select([holder.stdout], [], [], 20.0)
        assert ready, "lock holder never reported that it acquired the lock"
        assert holder.stdout.readline().strip() == "held"
        filesystem = WorkspaceFilesystem(root, lock_timeout_seconds=0.2)
        with pytest.raises(TimeoutError):
            with filesystem.exclusive_lock(lock_relpath):
                pass
    finally:
        holder.kill()
        holder.wait()
        if holder.stdout is not None:
            holder.stdout.close()


def _closed_outcome(sweep_id: str) -> dict[str, object]:
    return {"phase": "outcome", "sweep_id": sweep_id, "decisions": [], "recovered": False}


def _all_journal_records(root: Path) -> list[dict[str, object]]:
    """Active journal plus archived closed sweeps, in write order."""
    return QuarantineRetention(root).archived_journal_records() + _journal_records(root)


def test_journal_active_file_stays_bounded_under_many_sweeps(tmp_path: Path) -> None:
    """Growth regression: the active journal must not grow with history.

    Each closed sweep appends one outcome.  After 600 appends the active file must hold
    at most ``DEFAULT_JOURNAL_COMPACT_THRESHOLD`` records, and no record may be
    lost: active plus archive equals every outcome written.
    """
    root = tmp_path / "staging_root"
    root.mkdir()
    retention = QuarantineRetention(root)
    for index in range(600):
        retention._append_journal_record(_closed_outcome(f"sweep-{index:04d}"))

    active = _journal_records(root)
    # 256 is the production default (DEFAULT_JOURNAL_COMPACT_THRESHOLD).
    assert len(active) < 256
    everything = _all_journal_records(root)
    sweep_ids = [record["sweep_id"] for record in everything]
    assert len(sweep_ids) == 600
    assert len(set(sweep_ids)) == 600


def test_open_intent_is_never_archived_and_recovery_still_closes_it(tmp_path: Path) -> None:
    """Invariant guard (passes before and after): an unresolved intent survives compaction."""
    root = tmp_path / "staging_root"
    root.mkdir()
    retention = QuarantineRetention(root)
    intent = {
        "phase": "intent",
        "sweep_id": "open-intent-1",
        "policy": {},
        "decisions": [
            {"job_id": "job-gone", "tree": "tree-gone", "size_bytes": 1, "age_seconds": 1.0}
        ],
    }
    retention._append_journal_record(intent)
    for index in range(300):  # crosses the default threshold, so compaction runs
        retention._append_journal_record(_closed_outcome(f"closed-{index}"))

    active_ids = [(r.get("phase"), r.get("sweep_id")) for r in _journal_records(root)]
    assert ("intent", "open-intent-1") in active_ids

    retention.prune()  # recovery runs first and closes the unresolved intent
    recovered = [
        r
        for r in _all_journal_records(root)
        if r.get("phase") == "outcome" and r.get("sweep_id") == "open-intent-1"
    ]
    assert len(recovered) == 1
    assert recovered[0]["recovered"] is True


def test_compaction_archives_closed_sweeps_byte_for_byte(tmp_path: Path) -> None:
    """A journal written by the previous format is archived without re-encoding its lines."""
    root = tmp_path / "staging_root"
    root.mkdir()
    closed_intent = '{"decisions":[],"phase":"intent","sweep_id":"legacy-closed"}'
    closed_outcome = '{"decisions":[],"phase":"outcome","sweep_id":"legacy-closed"}'
    open_intent = '{"decisions":[],"phase":"intent","sweep_id":"legacy-open"}'
    (root / "retention_journal.jsonl").write_text(
        "\n".join([closed_intent, closed_outcome, open_intent]) + "\n", encoding="utf-8"
    )
    retention = QuarantineRetention(root)
    for index in range(253):  # 3 legacy + 253 = 256 records: the last append compacts
        retention._append_journal_record(_closed_outcome(f"fresh-{index}"))

    archive = root / "retention_journal_archive"
    segments = sorted(archive.glob("*.jsonl"))
    assert len(segments) == 1
    archived_lines = segments[0].read_text(encoding="utf-8").splitlines()
    assert archived_lines[:2] == [closed_intent, closed_outcome]
    active_lines = (root / "retention_journal.jsonl").read_text(encoding="utf-8").splitlines()
    assert open_intent in active_lines
    assert not any("legacy-closed" in line for line in active_lines)


def test_crash_between_archive_and_active_rewrite_loses_no_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Crash after the archive write: records may duplicate, but none may be lost.

    An append that raised may still be durable (it was archived before the
    failure), which is the at-least-once behaviour documented on the method.
    """
    root = tmp_path / "staging_root"
    root.mkdir()
    retention = QuarantineRetention(root)
    for index in range(255):
        retention._append_journal_record(_closed_outcome(f"s{index}"))

    real_write_stream = WorkspaceFilesystem.write_stream
    crashed = {"done": False}

    def crash_on_active_rewrite(self: WorkspaceFilesystem, raw: str, source: Any, **kwargs: Any):
        if raw == "retention_journal.jsonl" and not crashed["done"]:
            crashed["done"] = True
            raise OSError("simulated crash before active rewrite")
        return real_write_stream(self, raw, source, **kwargs)

    monkeypatch.setattr(WorkspaceFilesystem, "write_stream", crash_on_active_rewrite)
    with pytest.raises(StagingBoundaryError, match="unwritable"):
        retention._append_journal_record(_closed_outcome("s255"))
    monkeypatch.setattr(WorkspaceFilesystem, "write_stream", real_write_stream)
    assert crashed["done"]

    # Retry after the crash: the closed sweeps are archived again.
    retention._append_journal_record(_closed_outcome("s256"))
    unique_ids = {r["sweep_id"] for r in retention.archived_journal_records()} | {
        r["sweep_id"] for r in _journal_records(root)
    }
    assert unique_ids == {f"s{i}" for i in range(257)}


def test_compaction_threshold_is_validated(tmp_path: Path) -> None:
    for bad in (0, 1, True, 2.5):
        with pytest.raises(StagingBoundaryError, match="journal_compact_threshold"):
            QuarantineRetention(tmp_path, journal_compact_threshold=bad)  # type: ignore[arg-type]


def test_append_refuses_to_extend_a_corrupt_journal(tmp_path: Path) -> None:
    """Behaviour change: appending to a corrupt journal is refused, not silently extended."""
    root = tmp_path / "staging_root"
    root.mkdir()
    (root / "retention_journal.jsonl").write_text("{not-json}\n", encoding="utf-8")
    with pytest.raises(StagingBoundaryError, match="corrupt"):
        QuarantineRetention(root)._append_journal_record(_closed_outcome("x"))


def _compaction_writer(root: str, worker_id: int, writes: int, barrier: Any, errors: Any) -> None:
    try:
        retention = QuarantineRetention(root)
        barrier.wait(timeout=60)
        for sequence in range(writes):
            retention._append_journal_record(_closed_outcome(f"w{worker_id}-{sequence}"))
    except BaseException as exc:  # pragma: no cover - reported to the parent
        errors.put(repr(exc))


def test_compaction_survives_four_process_writers(tmp_path: Path) -> None:
    ctx = mp.get_context("spawn")
    root = tmp_path / "staging_root"
    root.mkdir()
    processes, writes = 4, 80
    barrier = ctx.Barrier(processes)
    errors = ctx.Queue()
    children = [
        ctx.Process(target=_compaction_writer, args=(str(root), worker, writes, barrier, errors))
        for worker in range(processes)
    ]
    for child in children:
        child.start()
    for child in children:
        child.join(timeout=180)
    assert [child.exitcode for child in children] == [0] * processes
    failures: list[str] = []
    while True:
        try:
            failures.append(errors.get_nowait())
        except queue.Empty:
            break
    assert failures == []
    ids = [r["sweep_id"] for r in _all_journal_records(root)]
    assert len(ids) == processes * writes
    assert len(set(ids)) == processes * writes
