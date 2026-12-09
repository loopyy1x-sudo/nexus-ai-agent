"""Attempt-scoped staging isolation for the execution core.

The database and the filesystem are **not** one transaction.  A physical
artifact existing on disk is not the same as an authoritative artifact being
committed: the queue's fenced DB commit is what makes an artifact
authoritative.  This module supplies the filesystem half of that two-phase
publication, isolated per attempt:

    stage (this attempt's own directory)
      -> atomic rename into an immutable, uniquely-addressed final location
      -> (the queue then performs its fenced, atomic DB commit referencing it)

Isolation guarantees (each is tested in
``tests/unit/test_execution_staging.py``):

* **Cross-attempt isolation** — every attempt writes under
  ``<root>/<job_id>/<attempt_id>/staging/``; one attempt can never address
  another attempt's staging tree, so a superseded attempt cannot clobber the
  current owner's bytes.
* **Path-traversal protection** — every component is validated; absolute
  paths, ``..``, separators inside a name, and NUL bytes are rejected.
* **Symlink handling** — no path component may be a symlink, and files are
  opened with ``O_NOFOLLOW`` so a swapped leaf cannot redirect a write.  The
  ancestor (``job_id`` / ``attempt_id`` / ``staging``), the staged source, and
  every quarantine source/destination component are validated too.
* **No provider-controlled final path** — a publish target must be a relative
  path contained in the *declared* ``final_root``; a caller (or provider)
  cannot name an arbitrary absolute destination.
* **No direct write to the authoritative namespace** — staging writes are
  confined to the staging directory; only :meth:`AttemptStaging.publish`
  (an atomic rename) crosses into ``final_root``.
* **Cleanup / quarantine** — a finished or failed attempt is removed or moved
  aside, never left to be mistaken for a published artifact.
* **Bounded retention** — the ``_quarantine`` forensic trees are kept by
  default; an operator may opt into an age/size bound
  (:class:`QuarantineRetentionPolicy`) and :class:`QuarantineRetention` prunes
  them through the same :class:`WorkspaceFilesystem` boundary, journaling every
  decision and refusing a symlinked tree rather than following it.

The mutation primitives (create/rename/remove) are the additive, generic
capabilities of :class:`nexus_ai_agent.tools.filesystem_policy.WorkspaceFilesystem`;
this module adds the attempt-scoped layout and the publish/quarantine
lifecycle on top of that one security boundary rather than defining a second,
competing one.  The path-component validation below is the shared lexical
gate both layers use.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import stat
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from nexus_ai_agent.tools.filesystem_policy import FilesystemBoundaryError, WorkspaceFilesystem

__all__ = [
    "AttemptStaging",
    "QuarantineDecision",
    "QuarantineRetention",
    "QuarantineRetentionPolicy",
    "StagingBoundaryError",
    "quarantine_retention_policy_from_env",
]

#: The single reserved sub-directory name quarantine trees live under.
_QUARANTINE_DIR = "_quarantine"

#: Per-root cross-process lock for the retention read-modify-write transaction.
#: It is deliberately outside ``_quarantine``: it is coordination state, not
#: forensic evidence, and must never be removed by a retention sweep.
_JOURNAL_LOCK_RELPATH = ".retention_journal.lock"

#: Directory of immutable archive segments holding closed retention sweeps.
_JOURNAL_ARCHIVE_DIR = "retention_journal_archive"
_JOURNAL_SEGMENT_RE = re.compile(r"^[0-9]{8}\.jsonl$")

#: Active-journal record count at which closed sweeps move to an archive segment.
#: Every append reads and rewrites the active journal, so this bounds the cost
#: of one append.  Open intents are never archived.
DEFAULT_JOURNAL_COMPACT_THRESHOLD = 256

#: A single path component must be a conservative token: no separators, no
#: traversal, no NUL.  This is deliberately stricter than a filesystem allows.
_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class StagingBoundaryError(ValueError):
    """A staging path cannot be proven to remain inside its boundary."""


def _safe_component(value: str, *, field_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise StagingBoundaryError(f"{field_name} must be a non-empty string")
    if "\x00" in value:
        raise StagingBoundaryError(f"{field_name} contains a NUL byte")
    if value in (".", "..") or "/" in value or "\\" in value:
        raise StagingBoundaryError(f"{field_name} must be a single safe path component")
    if not _SAFE_COMPONENT.match(value):
        raise StagingBoundaryError(
            f"{field_name} must match {_SAFE_COMPONENT.pattern!r}; got {value!r}"
        )
    return value


def _relative_parts(raw: str) -> tuple[str, ...]:
    """Validate a relative path and return its components (no traversal)."""
    if not isinstance(raw, str) or not raw:
        raise StagingBoundaryError("path must be a non-empty string")
    if "\x00" in raw:
        raise StagingBoundaryError("path contains a NUL byte")
    if raw.startswith(("/", "\\")) or Path(raw).is_absolute():
        raise StagingBoundaryError("absolute paths are not allowed")
    normalized = raw.replace("\\", "/")
    parts = tuple(part for part in normalized.split("/") if part not in ("", "."))
    if not parts:
        raise StagingBoundaryError("path must name at least one component")
    for part in parts:
        if part == "..":
            raise StagingBoundaryError("path traversal is not allowed")
        _safe_component(part, field_name="path component")
    return parts


def _assert_no_symlink_components(base: Path, parts: tuple[str, ...]) -> None:
    """Reject any existing path component under ``base`` that is a symlink."""
    current = base
    for part in parts:
        current = current / part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            return
        if stat.S_ISLNK(mode):
            raise StagingBoundaryError(f"symlinks are not allowed in staging paths: {current}")


class AttemptStaging:
    """An attempt-scoped, symlink-resistant staging workspace.

    ``root`` is the staging namespace (operator-declared).  ``final_root`` is
    the *declared* authoritative namespace a publish may target; when omitted,
    publishing is disabled and only staging/cleanup are available.
    """

    def __init__(
        self,
        root: str | Path,
        *,
        job_id: str,
        attempt_id: str,
        final_root: str | Path | None = None,
    ) -> None:
        self.job_id = _safe_component(job_id, field_name="job_id")
        self.attempt_id = _safe_component(attempt_id, field_name="attempt_id")
        self.root = Path(root).expanduser().resolve(strict=False)
        self.final_root = (
            None if final_root is None else Path(final_root).expanduser().resolve(strict=False)
        )
        self.staging_dir = self.root / self.job_id / self.attempt_id / "staging"
        # The one filesystem security boundary (descriptor-relative, no-follow).
        self._fs = WorkspaceFilesystem(self.root)
        self._final_fs = None if self.final_root is None else WorkspaceFilesystem(self.final_root)

    # -- layout helpers --------------------------------------------------- #
    def _attempt_rel(self) -> str:
        return f"{self.job_id}/{self.attempt_id}"

    def _staging_rel(self) -> str:
        return f"{self._attempt_rel()}/staging"

    def _source_relative(self, staged: str | Path) -> str:
        """Return the contained source path relative to this attempt's staging.

        Lexical containment only (no symlink resolution): the physical
        symlink check is done descriptor-relative by ``require_regular_file``.
        """
        candidate = Path(staged)
        if not candidate.is_absolute():
            candidate = self.staging_dir / candidate
        normalized = Path(os.path.normpath(str(candidate)))
        if not normalized.is_relative_to(self.staging_dir):
            raise StagingBoundaryError("staged source must live inside this attempt's staging dir")
        rel_parts = normalized.relative_to(self.staging_dir).parts
        if not rel_parts:
            raise StagingBoundaryError("staged source must name a file")
        for part in rel_parts:
            _safe_component(part, field_name="staged source component")
        return f"{self._staging_rel()}/" + "/".join(rel_parts)

    # -- staging --------------------------------------------------------- #
    def prepare(self) -> Path:
        """Create (idempotently) this attempt's staging directory."""
        # Ancestors before creation: a symlinked job_id/attempt_id/staging
        # must be refused, not followed.  (The root itself is operator-declared.)
        _assert_no_symlink_components(self.root, (self.job_id, self.attempt_id, "staging"))
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            self._fs.ensure_directory(self._attempt_rel())
            self._fs.ensure_directory(self._staging_rel())
        except (FilesystemBoundaryError, OSError) as exc:
            raise StagingBoundaryError(str(exc)) from exc
        # And after creation: the freshly created directories are real.
        _assert_no_symlink_components(self.root, (self.job_id, self.attempt_id, "staging"))
        return self.staging_dir

    def stage_path(self, name: str) -> Path:
        """Return a contained path inside this attempt's staging directory."""
        component = _safe_component(name, field_name="staged file name")
        _assert_no_symlink_components(self.staging_dir, (component,))
        return self.staging_dir / component

    def write(self, name: str, data: bytes) -> Path:
        """Write bytes through a descriptor-relative, no-follow parent chain."""
        component = _safe_component(name, field_name="staged file name")
        self.prepare()
        _assert_no_symlink_components(self.staging_dir, (component,))
        try:
            self._fs.write_bytes(f"{self._staging_rel()}/{component}", data, create_parents=False)
        except (FilesystemBoundaryError, OSError) as exc:
            raise StagingBoundaryError("staged file could not be written safely") from exc
        return self.staging_dir / component

    # -- publication ----------------------------------------------------- #
    def publish(self, staged: str | Path, target_rel: str) -> Path:
        """Atomically move a staged file to a contained final location.

        The target is a *relative* path inside the declared ``final_root``; the
        staged source must be a regular file inside this attempt's staging
        directory (never a symlink, never a directory).  The move is a single
        descriptor-relative ``os.rename`` (atomic on one filesystem) that
        cannot be redirected by a symlinked component on either side.
        """
        if self.final_root is None or self._final_fs is None:
            raise StagingBoundaryError("publishing requires a declared final_root")
        # 3B: validate the source lexically, then prove it is a regular file
        # descriptor-relative (rejects every symlinked ancestor and leaf).
        source_rel = self._source_relative(staged)
        try:
            self._fs.require_regular_file(source_rel)
        except FilesystemBoundaryError as exc:
            raise StagingBoundaryError(str(exc)) from exc
        parts = _relative_parts(target_rel)
        destination = self.final_root.joinpath(*parts)
        resolved_destination = destination.resolve(strict=False)
        if not resolved_destination.is_relative_to(self.final_root):
            raise StagingBoundaryError("publish target escapes the declared final root")
        if resolved_destination.is_relative_to(self.root):
            raise StagingBoundaryError("publish target must not be inside the staging root")
        _assert_no_symlink_components(self.final_root, parts)
        dest_rel = "/".join(parts)
        try:
            self.final_root.mkdir(parents=True, exist_ok=True)
            if len(parts) > 1:
                self._final_fs.ensure_directory("/".join(parts[:-1]))
            self._fs.rename_into(self._final_fs, source_rel, dest_rel)
        except (FilesystemBoundaryError, OSError) as exc:
            raise StagingBoundaryError(str(exc)) from exc
        return resolved_destination

    # -- lifecycle ------------------------------------------------------- #
    def cleanup(self) -> None:
        """Remove this attempt's staging tree (best-effort, symlink-safe)."""
        # 3A cleanup: refuse to follow a symlinked job_id/attempt_id ancestor.
        _assert_no_symlink_components(self.root, (self.job_id, self.attempt_id))
        try:
            self._fs.remove_tree(self._attempt_rel())
        except FilesystemBoundaryError as exc:
            raise StagingBoundaryError(str(exc)) from exc

    def _remove_destination(self, rel: str) -> None:
        """Remove an existing quarantine destination (dir or file), safely.

        Absence is fine (there is nothing to remove); a boundary violation is
        **never** silently swallowed — a malicious destination (symlink leaf or
        ancestor, escaping component) is rejected outright, not quietly worked
        around.  The component check is re-run immediately before the
        destructive step so a swap between the caller's validation and this
        removal is refused too.
        """
        _assert_no_symlink_components(self.root, tuple(rel.split("/")))
        try:
            self._fs.remove_tree(rel)
        except FilesystemBoundaryError as exc:
            raise StagingBoundaryError(str(exc)) from exc
        try:
            self._fs.require_regular_file(rel)
        except FilesystemBoundaryError:
            return  # absent (or already removed above)
        try:
            self._fs.unlink(rel)
        except FilesystemBoundaryError as exc:
            raise StagingBoundaryError(str(exc)) from exc

    def quarantine(self, reason: str) -> Path:
        """Move this attempt's staging tree aside under ``_quarantine``.

        Quarantine keeps failed/incomplete bytes observable for forensics
        without leaving them where a publish could mistake them for an
        authoritative artifact.
        """
        component = _safe_component(reason, field_name="quarantine reason")
        dest_rel = f"_quarantine/{self.job_id}/{self.attempt_id}.{component}"
        # 3C: validate the source components and the complete destination
        # components (including the destination leaf) before creating,
        # removing or replacing anything.
        _assert_no_symlink_components(self.root, (self.job_id, self.attempt_id))
        _assert_no_symlink_components(
            self.root, ("_quarantine", self.job_id, f"{self.attempt_id}.{component}")
        )
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            self._fs.ensure_directory(f"_quarantine/{self.job_id}")
            self._remove_destination(dest_rel)
            self._fs.rename_within(self._attempt_rel(), dest_rel)
        except (FilesystemBoundaryError, OSError) as exc:
            raise StagingBoundaryError(str(exc)) from exc
        return self.root / "_quarantine" / self.job_id / f"{self.attempt_id}.{component}"


# --------------------------------------------------------------------------- #
# Bounded retention for the _quarantine forensic trees
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class QuarantineRetentionPolicy:
    """An operator-declared bound on the ``_quarantine`` trees.

    **Keep is the default.**  With no bound declared (``max_age_seconds`` and
    ``max_total_bytes`` both ``None``) nothing is ever removed — quarantine is
    forensic evidence, and silently deleting it would be worse than growth.

    ``max_age_seconds`` bounds a tree by the age of its *newest* entry (so an
    actively-quarantined tree is not pruned mid-write); ``max_total_bytes``
    bounds the aggregate size of the whole quarantine namespace, pruning
    oldest-first until the total is within budget.  A tree is removed when it
    breaches *either* bound.  The policy is inert unless explicitly constructed
    and passed to :class:`QuarantineRetention` — there is no ambient default.

    Bounds are validated in the constructor as well as in the environment
    parser: age must be a finite non-negative number, and bytes must be a
    non-negative integer no larger than :data:`sys.maxsize` (the platform file
    size limit, which also keeps the value journal-serializable).
    """

    max_age_seconds: float | None = None
    max_total_bytes: int | None = None
    #: Job ids whose quarantine trees are forensic evidence and must never be
    #: evicted, even when an age/size bound would otherwise select them.
    forensic_holds: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if self.max_age_seconds is not None:
            if isinstance(self.max_age_seconds, bool) or not isinstance(
                self.max_age_seconds, (int, float)
            ):
                raise ValueError("max_age_seconds must be a finite non-negative number")
            try:
                finite = math.isfinite(self.max_age_seconds)
            except (OverflowError, TypeError, ValueError):
                finite = False
            if not finite:
                raise ValueError("max_age_seconds must be a finite non-negative number")
            if self.max_age_seconds < 0:
                raise ValueError("max_age_seconds must be non-negative")
        if self.max_total_bytes is not None:
            if isinstance(self.max_total_bytes, bool) or not isinstance(self.max_total_bytes, int):
                raise ValueError("max_total_bytes must be a non-negative integer")
            if self.max_total_bytes < 0:
                raise ValueError("max_total_bytes must be non-negative")
            if self.max_total_bytes > sys.maxsize:
                # Also keeps the value JSON-serializable for the durable journal.
                raise ValueError("max_total_bytes must not exceed sys.maxsize")

    @property
    def enabled(self) -> bool:
        return self.max_age_seconds is not None or self.max_total_bytes is not None


def quarantine_retention_policy_from_env(
    env: Mapping[str, str] | None = None,
) -> QuarantineRetentionPolicy:
    """Build an explicit operator policy; **absence means KEEP**.

    ``NEXUS_QUARANTINE_MAX_AGE_SECONDS`` and
    ``NEXUS_QUARANTINE_MAX_TOTAL_BYTES`` are the only opt-in bounds.
    ``NEXUS_QUARANTINE_FORENSIC_HOLDS`` is a comma-separated list of job ids
    that must never be evicted.  Invalid values fail closed at startup rather
    than silently falling back to a weaker policy.
    """
    source = os.environ if env is None else env
    raw_age = (source.get("NEXUS_QUARANTINE_MAX_AGE_SECONDS") or "").strip()
    raw_bytes = (source.get("NEXUS_QUARANTINE_MAX_TOTAL_BYTES") or "").strip()
    raw_holds = (source.get("NEXUS_QUARANTINE_FORENSIC_HOLDS") or "").strip()
    try:
        max_age = float(raw_age) if raw_age else None
        max_bytes = int(raw_bytes) if raw_bytes else None
    except (OverflowError, ValueError) as exc:
        raise ValueError("quarantine retention bounds must be numeric") from exc
    holds = frozenset(part.strip() for part in raw_holds.split(",") if part.strip())
    return QuarantineRetentionPolicy(
        max_age_seconds=max_age, max_total_bytes=max_bytes, forensic_holds=holds
    )


@dataclass(frozen=True)
class QuarantineDecision:
    """One journaled retention decision for a single quarantine tree."""

    job_id: str
    tree: str
    size_bytes: int
    age_seconds: float
    removed: bool
    reason: str
    held: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "job_id": self.job_id,
            "tree": self.tree,
            "size_bytes": self.size_bytes,
            "age_seconds": self.age_seconds,
            "removed": self.removed,
            "reason": self.reason,
            "held": self.held,
        }


def _default_clock() -> float:
    return time.time()


class QuarantineRetention:
    """Prune the ``_quarantine`` trees under a staging root, boundary-safely.

    Every deletion goes through the ONE filesystem security boundary
    (:class:`WorkspaceFilesystem`): a symlinked quarantine root, job directory,
    or tree is *refused* (``StagingBoundaryError``), never followed, so a
    retention sweep can never delete a byte outside the declared staging root.
    Each visited tree yields exactly one :class:`QuarantineDecision`, so a
    removal is never silent.
    """

    def __init__(
        self,
        root: str | Path,
        *,
        policy: QuarantineRetentionPolicy | None = None,
        clock: Callable[[], float] | None = None,
        journal_relpath: str | None = "retention_journal.jsonl",
        journal_compact_threshold: int = DEFAULT_JOURNAL_COMPACT_THRESHOLD,
    ) -> None:
        self.root = Path(root).expanduser().resolve(strict=False)
        self.policy = policy if policy is not None else QuarantineRetentionPolicy()
        self._clock = clock if clock is not None else _default_clock
        self._fs = WorkspaceFilesystem(self.root)
        self.journal_relpath = journal_relpath
        if (
            isinstance(journal_compact_threshold, bool)
            or not isinstance(journal_compact_threshold, int)
            or journal_compact_threshold < 2
        ):
            raise StagingBoundaryError("journal_compact_threshold must be an integer of at least 2")
        self.journal_compact_threshold = journal_compact_threshold
        if journal_relpath is not None:
            parts = Path(journal_relpath).parts
            if Path(journal_relpath).is_absolute() or any(p in {"..", ""} for p in parts):
                raise StagingBoundaryError("retention journal must be a relative path inside root")
            if parts and parts[0] == _QUARANTINE_DIR:
                raise StagingBoundaryError("retention journal must not live inside _quarantine")

    def _tree_entries(self) -> list[tuple[str, str, int, float]]:
        """Return ``(job_id, tree_name, size_bytes, newest_mtime)`` per tree.

        Absence of the quarantine root is not an error (nothing to prune); a
        symlinked component anywhere in the path is refused.
        """
        if not self.root.exists():
            return []
        if not (self.root / _QUARANTINE_DIR).exists():
            return []
        # The quarantine root itself must not be a symlink.
        _assert_no_symlink_components(self.root, (_QUARANTINE_DIR,))
        try:
            job_ids = self._fs.list_names(_QUARANTINE_DIR)
        except FilesystemBoundaryError as exc:
            raise StagingBoundaryError(str(exc)) from exc
        trees: list[tuple[str, str, int, float]] = []
        for job_id in job_ids:
            _safe_component(job_id, field_name="quarantine job_id")
            job_rel = f"{_QUARANTINE_DIR}/{job_id}"
            _assert_no_symlink_components(self.root, (_QUARANTINE_DIR, job_id))
            try:
                tree_names = self._fs.list_names(job_rel)
            except FilesystemBoundaryError as exc:
                raise StagingBoundaryError(str(exc)) from exc
            for name in tree_names:
                _safe_component(name, field_name="quarantine tree")
                tree_rel = f"{job_rel}/{name}"
                _assert_no_symlink_components(self.root, (_QUARANTINE_DIR, job_id, name))
                size, newest = self._measure(tree_rel)
                trees.append((job_id, name, size, newest))
        return trees

    def _measure(self, tree_rel: str) -> tuple[int, float]:
        """Sum sizes and find the newest mtime of a tree, without following symlinks."""
        total = 0
        newest = 0.0
        base = self.root / tree_rel
        pending = [base]
        while pending:
            directory = pending.pop()
            try:
                entries = list(os.scandir(directory))
            except OSError:
                continue
            for entry in entries:
                try:
                    if entry.is_symlink():
                        continue
                    info = entry.stat(follow_symlinks=False)
                    newest = max(newest, info.st_mtime)
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        total += info.st_size
                except OSError:
                    continue
        if newest == 0.0 and base.exists():
            newest = base.stat().st_mtime
        return total, newest

    @contextmanager
    def _sweep_lock(self) -> Iterator[None]:
        try:
            with self._fs.exclusive_lock(_JOURNAL_LOCK_RELPATH):
                yield
        except FilesystemBoundaryError as exc:
            raise StagingBoundaryError(str(exc)) from exc

    def prune(self) -> list[QuarantineDecision]:
        """Apply the policy, journal every decision, and return them.

        A forensic hold is absolute: a held tree is never selected by either
        bound, and its decision says so.  Deletion is preceded by a durable
        intent record and followed by a durable outcome record.  A crash after
        the intent but before the outcome is reconciled on the next sweep by
        checking whether the named tree still exists; a crash after deletion
        but before the outcome is therefore recoverable rather than silent.

        The journal is written through the same :class:`WorkspaceFilesystem`
        boundary as the deletions, so a symlinked journal path cannot redirect
        evidence outside the root.  A corrupt journal is refused, not ignored.

        The entire read-recover-plan-intent-delete-outcome transaction is
        serialized by a per-root cross-process lock.  Locking only the final
        replace would still lose a concurrent writer's read-modify-write
        snapshot.
        """
        if not self.root.exists():
            return []
        with self._sweep_lock():
            return self._prune_locked()

    def _prune_locked(self) -> list[QuarantineDecision]:
        self._recover_interrupted_sweeps_locked()
        trees = self._tree_entries()
        if not trees:
            return []
        now = self._clock()
        planned: dict[tuple[str, str], QuarantineDecision] = {}
        survivors: list[tuple[str, str, int, float]] = []
        held: dict[tuple[str, str], QuarantineDecision] = {}
        for job_id, name, size, newest in trees:
            age = max(0.0, now - newest)
            if job_id in self.policy.forensic_holds:
                held[(job_id, name)] = QuarantineDecision(
                    job_id, name, size, age, False, "forensic_hold", True
                )
                survivors.append((job_id, name, size, newest))
                continue
            if self.policy.max_age_seconds is not None and age > self.policy.max_age_seconds:
                planned[(job_id, name)] = QuarantineDecision(
                    job_id, name, size, age, True, "age_exceeded"
                )
            else:
                survivors.append((job_id, name, size, newest))
        if self.policy.max_total_bytes is not None:
            total = sum(size for _job, _name, size, _newest in survivors)
            for job_id, name, size, newest in sorted(survivors, key=lambda t: t[3]):
                if total <= self.policy.max_total_bytes:
                    break
                if job_id in self.policy.forensic_holds:
                    continue
                age = max(0.0, now - newest)
                planned[(job_id, name)] = QuarantineDecision(
                    job_id, name, size, age, True, "size_budget_exceeded"
                )
                total -= size
        sweep_id = self._sweep_id(now, planned)
        if planned:
            self._append_journal_record_locked(
                {
                    "phase": "intent",
                    "sweep_id": sweep_id,
                    "recorded_at_epoch_s": now,
                    "policy": self._policy_dict(),
                    "decisions": [decision.to_dict() for decision in planned.values()],
                }
            )
        outcomes: dict[tuple[str, str], QuarantineDecision] = {}
        try:
            for key, decision in planned.items():
                self._remove(*key)
                outcomes[key] = decision
        except BaseException as exc:
            for key, decision in planned.items():
                if key not in outcomes:
                    outcomes[key] = QuarantineDecision(
                        decision.job_id,
                        decision.tree,
                        decision.size_bytes,
                        decision.age_seconds,
                        False,
                        f"delete_failed:{type(exc).__name__}",
                    )
            self._append_outcome_locked(sweep_id, now, outcomes, held, trees, recovered=False)
            raise
        decisions: list[QuarantineDecision] = []
        for job_id, name, size, newest in trees:
            key = (job_id, name)
            if key in planned:
                decisions.append(planned[key])
            elif key in held:
                decisions.append(held[key])
            else:
                decisions.append(
                    QuarantineDecision(
                        job_id, name, size, max(0.0, now - newest), False, "retained"
                    )
                )
        self._append_outcome_locked(sweep_id, now, planned, held, trees, recovered=False)
        return decisions

    def _policy_dict(self) -> dict[str, object]:
        return {
            "max_age_seconds": self.policy.max_age_seconds,
            "max_total_bytes": self.policy.max_total_bytes,
            "forensic_holds": sorted(self.policy.forensic_holds),
        }

    @staticmethod
    def _sweep_id(now: float, planned: dict[tuple[str, str], QuarantineDecision]) -> str:
        material = f"{now!r}:{sorted(planned)}".encode()
        return hashlib.sha256(material).hexdigest()[:16]

    def _append_outcome_locked(
        self,
        sweep_id: str,
        now: float,
        planned: dict[tuple[str, str], QuarantineDecision],
        held: dict[tuple[str, str], QuarantineDecision],
        trees: list[tuple[str, str, int, float]],
        *,
        recovered: bool,
    ) -> None:
        decisions: list[QuarantineDecision] = []
        for job_id, name, size, newest in trees:
            key = (job_id, name)
            if key in planned:
                decisions.append(planned[key])
            elif key in held:
                decisions.append(held[key])
            else:
                decisions.append(
                    QuarantineDecision(
                        job_id, name, size, max(0.0, now - newest), False, "retained"
                    )
                )
        self._append_journal_record_locked(
            {
                "phase": "outcome",
                "sweep_id": sweep_id,
                "recorded_at_epoch_s": now,
                "recovered": recovered,
                "policy": self._policy_dict(),
                "decisions": [decision.to_dict() for decision in decisions],
            }
        )

    def _read_journal_text(self) -> str:
        if self.journal_relpath is None:
            return ""
        path = self.root / self.journal_relpath
        if not os.path.lexists(path):
            return ""
        _assert_no_symlink_components(self.root, tuple(Path(self.journal_relpath).parts))
        try:
            return self._fs.read_text(self.journal_relpath)
        except (FilesystemBoundaryError, OSError) as exc:
            raise StagingBoundaryError(f"retention journal is unreadable: {exc}") from exc

    @staticmethod
    def _parse_journal_text(raw: str) -> list[tuple[str, dict[str, object]]]:
        """Parse JSONL text into ``(original_line, record)`` pairs; refuse corruption."""
        entries: list[tuple[str, dict[str, object]]] = []
        for line_number, line in enumerate(raw.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise StagingBoundaryError(
                    f"retention journal is corrupt at line {line_number}"
                ) from exc
            if not isinstance(record, dict):
                raise StagingBoundaryError(
                    f"retention journal record at line {line_number} is not an object"
                )
            entries.append((line, record))
        return entries

    def _read_journal_records(self) -> list[dict[str, object]]:
        """Return the active journal's records (open intents and recent sweeps)."""
        return [record for _, record in self._parse_journal_text(self._read_journal_text())]

    def archived_journal_records(self) -> list[dict[str, object]]:
        """Return archived closed-sweep records in segment order.

        Archive segments are write-once.  A crash between writing a segment and
        rewriting the active journal can leave an identical line in two segments;
        exact duplicate lines are dropped here.  Nothing in this class deletes an
        archive segment: removing one is an explicit operator action.
        """
        records: list[dict[str, object]] = []
        seen: set[str] = set()
        for name in self._archive_segment_names():
            raw = self._fs.read_text(f"{_JOURNAL_ARCHIVE_DIR}/{name}")
            for line, record in self._parse_journal_text(raw):
                if line in seen:
                    continue
                seen.add(line)
                records.append(record)
        return records

    def _archive_segment_names(self) -> list[str]:
        # ``WorkspaceFilesystem.exists`` is for regular files only, so a directory
        # must be checked here.  Treating it as absent would make the next
        # compaction reuse segment 00000001 and overwrite the archive.
        _assert_no_symlink_components(self.root, (_JOURNAL_ARCHIVE_DIR,))
        if not os.path.isdir(self.root / _JOURNAL_ARCHIVE_DIR):
            return []
        try:
            names = self._fs.list_names(_JOURNAL_ARCHIVE_DIR)
        except FilesystemBoundaryError as exc:
            raise StagingBoundaryError(f"retention journal archive is unreadable: {exc}") from exc
        return [name for name in names if _JOURNAL_SEGMENT_RE.match(name)]

    def _recover_interrupted_sweeps_locked(self) -> None:
        """Close intents that have no outcome by inspecting the filesystem."""
        records = self._read_journal_records()
        outcomes = {
            str(record.get("sweep_id")) for record in records if record.get("phase") == "outcome"
        }
        for record in records:
            if record.get("phase") != "intent":
                continue
            sweep_id = str(record.get("sweep_id") or "")
            if not sweep_id or sweep_id in outcomes:
                continue
            raw_decisions = record.get("decisions")
            if not isinstance(raw_decisions, list):
                raise StagingBoundaryError("retention intent has no decisions list")
            recovered: list[dict[str, object]] = []
            for raw in raw_decisions:
                if not isinstance(raw, dict):
                    raise StagingBoundaryError("retention intent decision is not an object")
                job_id = str(raw.get("job_id") or "")
                tree = str(raw.get("tree") or "")
                _safe_component(job_id, field_name="quarantine job_id")
                _safe_component(tree, field_name="quarantine tree")
                path = self.root / _QUARANTINE_DIR / job_id / tree
                if path.is_symlink():
                    removed = False
                    reason = "recovery_symlink_refused"
                elif os.path.lexists(path):
                    removed = False
                    reason = "crash_before_delete"
                else:
                    removed = True
                    reason = "recovered_after_crash"
                recovered.append(
                    {
                        **raw,
                        "removed": removed,
                        "reason": reason,
                    }
                )
            now = self._clock()
            self._append_journal_record_locked(
                {
                    "phase": "outcome",
                    "sweep_id": sweep_id,
                    "recorded_at_epoch_s": now,
                    "recovered": True,
                    "policy": record.get("policy", self._policy_dict()),
                    "decisions": recovered,
                }
            )
            outcomes.add(sweep_id)

    def _append_journal_record(self, record: dict[str, object]) -> None:
        """Append one record under the per-root retention transaction lock.

        This entry point is safe for callers outside a sweep.  ``prune`` and
        recovery already hold the same lock, so they call
        :meth:`_append_journal_record_locked` directly to avoid re-entering the
        cross-process lock.
        """
        if self.journal_relpath is None:
            return
        with self._sweep_lock():
            self._append_journal_record_locked(record)

    def _append_journal_record_locked(self, record: dict[str, object]) -> None:
        """Atomically append one JSONL record; caller holds ``_sweep_lock``.

        Each append rewrites the *active* journal through ``write_stream`` (temp
        file, fsync, atomic replace), so a partial record never becomes visible.
        The active journal is bounded: once it reaches
        ``journal_compact_threshold`` records, every closed sweep (an intent
        together with its outcome) moves to a new immutable archive segment
        *before* the active file is rewritten.  Open intents are never moved, so
        recovery reads only the active journal.  A crash between the two writes
        can duplicate closed records in the archive but can never lose one.
        The read-modify-write is serialized by the per-root cross-process lock.
        """
        if self.journal_relpath is None:
            return
        raw = self._read_journal_text()
        entries = self._parse_journal_text(raw)
        line = json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        entries.append((line, record))
        if len(entries) < self.journal_compact_threshold:
            prefix = raw if (not raw or raw.endswith("\n")) else raw + "\n"
            self._write_active_journal(prefix + line + "\n")
            return
        self._compact_journal_locked(entries)

    def _compact_journal_locked(self, entries: list[tuple[str, dict[str, object]]]) -> None:
        """Move closed sweeps to an archive segment; keep everything still open."""
        sweep_phases = {"intent", "outcome"}
        closed = {
            str(record.get("sweep_id"))
            for _, record in entries
            if record.get("phase") == "outcome" and record.get("sweep_id")
        }

        def is_closed_sweep(record: dict[str, object]) -> bool:
            return (
                record.get("phase") in sweep_phases
                and bool(record.get("sweep_id"))
                and str(record.get("sweep_id")) in closed
            )

        moved = [line for line, record in entries if is_closed_sweep(record)]
        kept = [line for line, record in entries if not is_closed_sweep(record)]
        if moved:
            self._write_archive_segment(moved)
        self._write_active_journal("".join(f"{line}\n" for line in kept))

    def _write_archive_segment(self, lines: list[str]) -> None:
        """Write ``lines`` as the next immutable, numbered archive segment."""
        _assert_no_symlink_components(self.root, (_JOURNAL_ARCHIVE_DIR,))
        existing = self._archive_segment_names()
        next_index = int(max(existing)[:8]) + 1 if existing else 1
        payload = "".join(f"{line}\n" for line in lines).encode("utf-8")
        try:
            self._fs.write_stream(
                f"{_JOURNAL_ARCHIVE_DIR}/{next_index:08d}.jsonl",
                io.BytesIO(payload),
                max_bytes=max(len(payload), 1),
            )
        except (FilesystemBoundaryError, OSError) as exc:
            raise StagingBoundaryError(f"retention journal archive is unwritable: {exc}") from exc

    def _write_active_journal(self, text: str) -> None:
        assert self.journal_relpath is not None
        _assert_no_symlink_components(self.root, tuple(Path(self.journal_relpath).parts))
        payload = text.encode("utf-8")
        try:
            self._fs.write_stream(
                self.journal_relpath,
                io.BytesIO(payload),
                max_bytes=max(len(payload), 1),
            )
        except (FilesystemBoundaryError, OSError) as exc:
            raise StagingBoundaryError(f"retention journal is unwritable: {exc}") from exc

    def _remove(self, job_id: str, name: str) -> None:
        tree_rel = f"{_QUARANTINE_DIR}/{job_id}/{name}"
        _assert_no_symlink_components(self.root, (_QUARANTINE_DIR, job_id, name))
        try:
            self._fs.remove_tree(tree_rel)
        except FilesystemBoundaryError as exc:
            raise StagingBoundaryError(str(exc)) from exc
        # A removed tree leaves an empty job directory behind; prune it too so
        # the namespace does not accumulate empty directories.
        try:
            if not self._fs.list_names(f"{_QUARANTINE_DIR}/{job_id}"):
                self._fs.remove_tree(f"{_QUARANTINE_DIR}/{job_id}")
        except FilesystemBoundaryError:
            pass
