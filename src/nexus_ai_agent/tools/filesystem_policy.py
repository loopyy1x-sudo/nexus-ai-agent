"""Fail-closed filesystem boundary primitives.

The application accepts paths from commands and maintenance configuration. A
string prefix check is not a security boundary: symlinks, alternate spelling,
and a parent-directory swap can redirect an operation after validation. This
module keeps the boundary small and makes the operation use the same physical
path that was validated.

On POSIX, directory file descriptors plus ``O_NOFOLLOW`` are used for every
mutation/read. Platforms without POSIX ``dir_fd`` support fail closed with
:class:`FilesystemBoundaryError` rather than falling back to path-based checks.
"""

from __future__ import annotations

import errno
import hashlib
import math
import ntpath
import os
import secrets
import stat
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX
    _fcntl = None  # type: ignore[assignment]


class FilesystemBoundaryError(ValueError):
    """A path cannot be proven to remain inside the configured root."""

    def __init__(self, message: str = "", *, error_code: str | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code


class PublicationLockTimeout(FilesystemBoundaryError, TimeoutError):
    """The workspace-wide publication lock could not be taken in time.

    Dual inheritance on purpose: callers that fail closed on
    ``FilesystemBoundaryError`` (the module's boundary contract) and callers that
    already handle a lock timeout as ``TimeoutError`` both keep working, and no
    route can turn it into an unhandled 500.
    """

    def __init__(self, message: str = "publication lock timed out") -> None:
        super().__init__(message, error_code="publication_lock_timeout")


class FilesystemIntegrityError(FilesystemBoundaryError):
    """A publication candidate or destination failed integrity checks."""


class ContentLimitExceeded(FilesystemBoundaryError):
    """A bounded stream exceeded the caller's declared maximum size."""


class PostPublishDurabilityError(FilesystemBoundaryError):
    """The target file was already published, but post-publish cleanup/fsync failed.

    Callers must NOT assume the destination remained untouched. Reconcile or
    inspect the target instead of treating this as a pre-publish failure.
    """

    def __init__(
        self,
        message: str,
        *,
        stage: str,
        published_path: Path | None = None,
    ) -> None:
        super().__init__(message, error_code="post_publish_durability_error")
        self.published = True
        self.stage = stage
        self.published_path = published_path


class PublicationOutcomeUnknownError(FilesystemBoundaryError):
    """An atomic publish syscall failed ambiguously; outcome cannot be proven.

    Callers must NOT blindly retry or assume the destination remained untouched.
    """

    def __init__(
        self,
        message: str,
        *,
        stage: str,
        published_path: Path | None = None,
    ) -> None:
        super().__init__(message, error_code="publication_outcome_unknown")
        self.published: bool | None = None
        self.reconcile_required = True
        self.retryable = False
        self.stage = stage
        self.published_path = published_path


_AMBIGUOUS_PUBLISH_ERRNOS = frozenset(
    code for name in ("EIO", "ESTALE", "EINTR") if (code := getattr(errno, name, None)) is not None
)
_UNSUPPORTED_LINK_ERRNOS = frozenset(
    code
    for name in ("EOPNOTSUPP", "ENOTSUP", "ENOSYS")
    if (code := getattr(errno, name, None)) is not None
)


def _classify_publish_errno(err_no: int | None) -> str:
    """Classify non-ambiguous atomic publish errnos without conflating EPERM."""
    if err_no == errno.EEXIST:
        return "already_exists"
    if err_no in _UNSUPPORTED_LINK_ERRNOS:
        return "unsupported_operation"
    if err_no == errno.EXDEV:
        return "cross_device_link"
    if err_no == errno.EROFS:
        return "read_only_filesystem"
    if err_no in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
        return "quota_exceeded"
    if err_no in (errno.EACCES, errno.EPERM):
        return "permission_denied"
    return "filesystem_error"


_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_PUBLICATION_LOCK = threading.RLock()

#: Name of the workspace-wide publication lock file.  It is sandbox
#: infrastructure, never user content, so listings hide it.
_PUBLICATION_LOCK_NAME = ".blob_publish.lock"
#: ``flock`` errnos that mean "this filesystem cannot lock", not "someone holds it".
_LOCK_UNSUPPORTED_ERRNOS = frozenset(
    {errno.ENOLCK, errno.EOPNOTSUPP, errno.EINVAL, getattr(errno, "ENOSYS", errno.EINVAL)}
)
_PROCESS_LOCKS: dict[tuple[str, str], threading.RLock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


def _process_lock_for(root: Path, raw: str) -> threading.RLock:
    """Return the in-process lock for one root/relative-lock-path pair.

    A process-wide lock is needed because POSIX ``flock`` is per open file
    description: two threads in one process that open the same lock file can
    otherwise both acquire it. The lock is keyed by the canonical root so two
    unrelated workspaces do not serialize against each other.
    """
    key = (str(root), raw)
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PROCESS_LOCKS[key] = lock
        return lock


def _open_directory(name: str | Path, *, dir_fd: int | None = None) -> int:
    """Open a directory without allowing a final symlink to be followed.

    Linux follows a symlink to a directory when ``O_DIRECTORY`` is combined
    with ``O_NOFOLLOW``.  Open without ``O_DIRECTORY`` and verify the inode
    after the no-follow open instead.

    ``O_NONBLOCK`` is mandatory: without it, opening a FIFO that has no writer
    blocks forever *before* the ``fstat`` type check can reject it, letting
    anyone who can plant a FIFO in the workspace stall the caller (CWE-400).
    The flag is a no-op for real directories.
    """
    fd = os.open(name, os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _NONBLOCK, dir_fd=dir_fd)
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise NotADirectoryError(errno.ENOTDIR, "not a directory", name)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _validate_relative(raw: str, *, allow_root: bool = False) -> tuple[str, ...]:
    if not isinstance(raw, str):
        raise FilesystemBoundaryError("path must be a string")
    if "\x00" in raw:
        raise FilesystemBoundaryError("path contains a NUL byte")
    if not raw:
        if allow_root:
            return ()
        raise FilesystemBoundaryError("path must not be empty")

    # Check both syntaxes even on POSIX. Inputs can come from a Windows client
    # or a copied archive name and must not acquire different semantics later.
    drive, _ = ntpath.splitdrive(raw)
    if raw.startswith(("/", "\\")) or drive or ntpath.isabs(raw):
        raise FilesystemBoundaryError("absolute paths are not allowed")

    normalized = raw.replace("\\", "/")
    parts = tuple(part for part in normalized.split("/") if part not in ("", "."))
    if not parts and allow_root:
        return ()
    if any(part == ".." for part in parts):
        raise FilesystemBoundaryError("path traversal is not allowed")
    if parts and parts[-1] == _PUBLICATION_LOCK_NAME:
        # The lock is an internal coordination file: a caller that could unlink
        # or rewrite it would let a second publisher create a fresh inode and
        # hold a *different* lock, silently breaking mutual exclusion.
        raise FilesystemBoundaryError(
            "path is reserved for the publication lock", error_code="reserved_name"
        )
    return parts


class WorkspaceFilesystem:
    """A physically contained, symlink-resistant workspace boundary."""

    def __init__(
        self,
        root: str | Path,
        *,
        lock_timeout_seconds: float = 10.0,
        expected_root_identity: tuple[int, int] | None = None,
        expected_uid: int | None = None,
        reject_writable_mode: bool = False,
        reject_symlink_ancestors: bool = False,
    ) -> None:
        if (
            isinstance(lock_timeout_seconds, bool)
            or not isinstance(lock_timeout_seconds, (int, float))
            or not math.isfinite(lock_timeout_seconds)
            or lock_timeout_seconds <= 0
        ):
            raise ValueError("invalid publication lock timeout")
        self._lock_timeout_seconds = float(lock_timeout_seconds)
        self._expected_root_identity = expected_root_identity
        self._expected_uid = expected_uid
        self._reject_writable_mode = bool(reject_writable_mode)
        self._reject_symlink_ancestors = bool(reject_symlink_ancestors)
        configured = Path(root).expanduser()
        if not configured.is_absolute():
            configured = Path.cwd() / configured
        self.root = configured.resolve(strict=False)
        if self.root.exists() and not self.root.is_dir():
            raise FilesystemBoundaryError(f"workspace root is not a directory: {self.root}")

    def resolve(self, raw: str, *, allow_root: bool = False) -> Path:
        """Return the canonical path after lexical and physical containment checks."""
        parts = _validate_relative(raw, allow_root=allow_root)
        candidate = self.root.joinpath(*parts)
        resolved = candidate.resolve(strict=False)
        if not resolved.is_relative_to(self.root):
            raise FilesystemBoundaryError("path escapes the workspace")
        self._reject_existing_symlink_components(parts)
        return resolved

    def resolve_from(self, base: Path, raw: str, *, allow_root: bool = False) -> Path:
        """Resolve ``raw`` relative to an already-contained directory ``base``.

        ``resolve`` anchors a relative path at the workspace root, which is the
        wrong anchor when a caller runs a command with a sub-directory as its
        working directory: the validated path and the opened path would differ.
        """
        parts = _validate_relative(raw, allow_root=allow_root)
        base_resolved = Path(base).resolve(strict=False)
        if not base_resolved.is_relative_to(self.root):
            raise FilesystemBoundaryError("base directory escapes the workspace")
        candidate = base_resolved.joinpath(*parts)
        # Walk the *unresolved* components: ``resolve`` collapses a link, so a
        # check on the resolved path cannot see the link it just followed.
        self._reject_existing_symlink_components(candidate.relative_to(self.root).parts)
        resolved = candidate.resolve(strict=False)
        if not resolved.is_relative_to(self.root):
            raise FilesystemBoundaryError("path escapes the workspace")
        return resolved

    def _reject_existing_symlink_components(self, parts: tuple[str, ...]) -> None:
        current = self.root
        for part in parts:
            current /= part
            try:
                mode = current.lstat().st_mode
            except FileNotFoundError:
                return
            except NotADirectoryError as exc:
                # ``file/child``: an ancestor is not a directory.  Surface the
                # typed boundary error rather than a raw OSError so callers
                # that fail closed on FilesystemBoundaryError cannot miss it.
                raise FilesystemBoundaryError("path component is not a directory") from exc
            if stat.S_ISLNK(mode):
                raise FilesystemBoundaryError("symlinks are not allowed in workspace paths")

    def _open_root_no_symlink_ancestors(self) -> int:
        """Open ``self.root`` step-by-step from ``/`` refusing symlink components."""
        anchor = Path(self.root.anchor)
        fd = _open_directory(anchor)
        try:
            for part in self.root.parts[1:]:
                child = _open_directory(part, dir_fd=fd)
                os.close(fd)
                fd = child
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _validate_opened_root_fd(self, fd: int) -> None:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise FilesystemBoundaryError("workspace root is not a directory")
        if self._expected_uid is not None and info.st_uid != self._expected_uid:
            raise FilesystemBoundaryError("workspace root is owned by an unexpected user")
        if self._reject_writable_mode and (stat.S_IMODE(info.st_mode) & 0o022) != 0:
            raise FilesystemBoundaryError("workspace root permissions are too permissive")
        if self._expected_root_identity is not None and (
            (info.st_dev, info.st_ino) != self._expected_root_identity
        ):
            raise FilesystemBoundaryError("workspace root changed since validation")

    def _root_fd(self) -> int:
        if not self.root.exists():
            raise FilesystemBoundaryError(f"workspace root does not exist: {self.root}")
        if os.name == "posix":
            try:
                fd = (
                    self._open_root_no_symlink_ancestors()
                    if self._reject_symlink_ancestors
                    else _open_directory(self.root)
                )
            except OSError as exc:
                raise FilesystemBoundaryError(
                    f"workspace root could not be opened safely: {self.root}"
                ) from exc
            try:
                self._validate_opened_root_fd(fd)
            except BaseException:
                os.close(fd)
                raise
            return fd
        raise FilesystemBoundaryError(
            "secure directory operations are unavailable on this platform"
        )

    @contextmanager
    def _parent_fd(
        self, parts: tuple[str, ...], *, create: bool = False
    ) -> Iterator[tuple[int, str | None]]:
        if os.name != "posix":
            raise FilesystemBoundaryError(
                "secure directory operations are unavailable on this platform"
            )
        fd = self._root_fd()
        try:
            for part in parts[:-1]:
                try:
                    child = _open_directory(part, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    try:
                        os.mkdir(part, mode=0o700, dir_fd=fd)
                    except FileExistsError:
                        pass  # a concurrent creator won; the no-follow open re-validates
                    child = _open_directory(part, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd, (parts[-1] if parts else None)
        finally:
            os.close(fd)

    @staticmethod
    def _validate_positive_limit(value: int | None, *, name: str) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise FilesystemBoundaryError(f"{name} must be a positive integer")
        return value

    def read_text(
        self,
        raw: str,
        *,
        encoding: str = "utf-8",
        max_bytes: int | None = None,
    ) -> str:
        """Read a contained regular text file without following symlinks.

        Uses ``O_NONBLOCK`` before ``fstat`` so a planted FIFO cannot block
        the caller, rejects non-regular files, and enforces ``max_bytes`` while
        reading rather than after buffering the entire file.
        """
        limit = self._validate_positive_limit(max_bytes, name="max_bytes")
        parts = _validate_relative(raw)
        if not parts:
            raise FilesystemBoundaryError("a file path is required, got the workspace root")
        self.resolve(raw)
        with self._parent_fd(parts) as (parent_fd, name):
            assert name is not None
            flags = os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _NONBLOCK
            try:
                fd = os.open(name, flags, dir_fd=parent_fd)
            except OSError as exc:
                raise FilesystemBoundaryError("file could not be opened safely") from exc
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise FilesystemBoundaryError("path is not a regular file")
                with os.fdopen(fd, "rb", closefd=False) as handle:
                    if limit is None:
                        data = handle.read()
                    else:
                        data = handle.read(limit + 1)
                        if len(data) > limit:
                            raise ContentLimitExceeded(f"file exceeds the {limit}-byte limit")
                return data.decode(encoding)
            except FilesystemBoundaryError:
                raise
            except (OSError, UnicodeError) as exc:
                raise FilesystemBoundaryError("file could not be read") from exc
            finally:
                os.close(fd)

    def write_text(
        self,
        raw: str,
        content: str,
        *,
        encoding: str = "utf-8",
        max_bytes: int | None = None,
        overwrite: bool = True,
    ) -> Path:
        """Write text atomically via a staged sibling file inside the workspace.

        Encodes and enforces ``max_bytes`` before touching the filesystem, so
        an encoding error or oversized payload never creates or truncates the
        destination.  On POSIX, writes to a unique ``O_CREAT|O_EXCL|O_NOFOLLOW``
        staging file, ``fsync``s it, and promotes it via ``os.replace`` (or
        refuses existing destinations when ``overwrite=False``), cleaning up
        the staging file on any failure or cancellation.
        """
        if not isinstance(content, str):
            raise FilesystemBoundaryError("content must be a string")
        if not isinstance(overwrite, bool):
            raise FilesystemBoundaryError("overwrite must be a boolean")
        limit = self._validate_positive_limit(max_bytes, name="max_bytes")
        parts = _validate_relative(raw)
        if not parts:
            raise FilesystemBoundaryError("a file path is required, got the workspace root")
        try:
            data = content.encode(encoding)
        except UnicodeError as exc:
            raise FilesystemBoundaryError("file could not be written") from exc
        if limit is not None and len(data) > limit:
            raise ContentLimitExceeded(f"content exceeds the {limit}-byte limit")
        resolved = self.resolve(raw)
        try:
            # The recovery path (``reconcile_staged_publication``) enumerates
            # ``.staging-*`` entries; writer and recovery must hold the SAME
            # workspace-wide lock across the whole publication window, otherwise
            # a reconciler can publish or delete a half-written staging file.
            with self._publication_lock(), self._parent_fd(parts, create=True) as (parent_fd, name):
                assert name is not None
                staging_name = f".staging-{secrets.token_hex(16)}"
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC
                try:
                    staging_fd = os.open(staging_name, flags, mode=0o600, dir_fd=parent_fd)
                except OSError as exc:
                    raise FilesystemBoundaryError(
                        "file could not be opened for safe writing"
                    ) from exc
                staging_unlinked = False
                published = False
                outcome_unknown = False
                try:
                    with os.fdopen(staging_fd, "wb") as handle:
                        handle.write(data)
                        handle.flush()
                        os.fsync(handle.fileno())
                    if overwrite:
                        try:
                            os.replace(
                                staging_name,
                                name,
                                src_dir_fd=parent_fd,
                                dst_dir_fd=parent_fd,
                            )
                        except OSError as exc:
                            if exc.errno in _AMBIGUOUS_PUBLISH_ERRNOS:
                                outcome_unknown = True
                                raise PublicationOutcomeUnknownError(
                                    "atomic replace outcome is unknown",
                                    stage="replace",
                                    published_path=resolved,
                                ) from exc
                            raise FilesystemBoundaryError(
                                "file could not be written",
                                error_code=_classify_publish_errno(exc.errno),
                            ) from exc
                        published = True
                        staging_unlinked = True
                    else:
                        try:
                            os.link(
                                staging_name,
                                name,
                                src_dir_fd=parent_fd,
                                dst_dir_fd=parent_fd,
                                follow_symlinks=False,
                            )
                        except FileExistsError as exc:
                            raise FilesystemBoundaryError(
                                "file already exists", error_code="already_exists"
                            ) from exc
                        except OSError as exc:
                            if exc.errno in _AMBIGUOUS_PUBLISH_ERRNOS:
                                outcome_unknown = True
                                raise PublicationOutcomeUnknownError(
                                    "atomic no-replace link outcome is unknown",
                                    stage="link",
                                    published_path=resolved,
                                ) from exc
                            raise FilesystemBoundaryError(
                                "atomic no-replace link failed",
                                error_code=_classify_publish_errno(exc.errno),
                            ) from exc
                        published = True
                        try:
                            os.unlink(staging_name, dir_fd=parent_fd)
                        except OSError as exc:
                            raise PostPublishDurabilityError(
                                "file was published but staging cleanup failed",
                                stage="staging_unlink",
                                published_path=resolved,
                            ) from exc
                        staging_unlinked = True
                    try:
                        self._fsync_dir_fd(parent_fd)
                    except OSError as exc:
                        raise PostPublishDurabilityError(
                            "file was published but directory fsync failed",
                            stage="dir_fsync",
                            published_path=resolved,
                        ) from exc
                except (PostPublishDurabilityError, PublicationOutcomeUnknownError):
                    raise
                except BaseException:
                    if not staging_unlinked and not published and not outcome_unknown:
                        try:
                            os.unlink(staging_name, dir_fd=parent_fd)
                        except OSError:
                            pass
                    raise
        except FilesystemBoundaryError:
            # Includes PublicationLockTimeout: a held window is a boundary
            # failure with a deterministic error_code, not a raw TimeoutError.
            raise
        except OSError as exc:
            raise FilesystemBoundaryError("file could not be written") from exc
        return resolved

    def reconcile_staged_publication(
        self,
        raw: str,
        *,
        expected_sha256: str | None = None,
        staging_name: str | None = None,
        cleanup_uncommitted: bool = False,
    ) -> dict[str, object]:
        """Reconcile preserved ``.staging-*`` files left by an unknown publish outcome.

        Scope & identity boundary: guarantees durable content-addressed filesystem
        staging reconciliation (pinned parent ``dir_fd``, ``O_NOFOLLOW``, ``S_ISREG``,
        ``flock(LOCK_EX)``, double-checked SHA-256, and atomic ``link``/``unlink``/
        ``dir_fsync``). Canonical ``AssetVersion`` / ``Passport`` identity remains
        owned by the provenance layer (PR #39).
        """
        parts = _validate_relative(raw)
        if not parts:
            raise FilesystemBoundaryError(
                "a file path is required, got the workspace root",
                error_code="invalid_input",
            )
        if staging_name is not None and (
            not staging_name.startswith(".staging-")
            or "/" in staging_name
            or "\\" in staging_name
            or "\x00" in staging_name
        ):
            raise FilesystemBoundaryError(
                "invalid staging entry name",
                error_code="invalid_input",
            )
        normalized_expected = expected_sha256.lower() if expected_sha256 is not None else None
        read_flags = os.O_RDONLY | _NOFOLLOW | _NONBLOCK | _CLOEXEC

        def _hash_entry_with_stat(
            dir_fd: int, entry_name: str
        ) -> tuple[str, tuple[int, int, int, int]] | None:
            try:
                fd = os.open(entry_name, read_flags, dir_fd=dir_fd)
            except FileNotFoundError:
                return None
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise FilesystemBoundaryError(
                        "path must not be a symlink",
                        error_code="symlink_denied",
                    ) from exc
                raise FilesystemBoundaryError(
                    "staging entry could not be read",
                    error_code=_classify_publish_errno(exc.errno),
                ) from exc
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise FilesystemBoundaryError(
                        "path is not a regular file",
                        error_code="invalid_input",
                    )
                fingerprint = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                digest = hashlib.sha256()
                with os.fdopen(fd, "rb") as handle:
                    fd = -1
                    while True:
                        chunk = handle.read(65_536)
                        if not chunk:
                            break
                        digest.update(chunk)
                return digest.hexdigest(), fingerprint
            finally:
                if fd >= 0:
                    os.close(fd)

        def _safe_unlink(dir_fd: int, entry_name: str) -> bool:
            try:
                os.unlink(entry_name, dir_fd=dir_fd)
                return True
            except FileNotFoundError:
                return False

        results: list[dict[str, object]] = []
        durability_fsynced = False
        # The recovery path (``reconcile_staged_publication``) enumerates
        # ``.staging-*`` entries; writer and recovery must hold the SAME
        # workspace-wide lock across the whole publication window, otherwise
        # a reconciler can publish or delete a half-written staging file.
        with self._publication_lock(), self._parent_fd(parts, create=False) as (parent_fd, name):
            assert name is not None
            locked = False
            if _fcntl is not None:
                _fcntl.flock(parent_fd, _fcntl.LOCK_EX)
                locked = True
            try:
                target_info = _hash_entry_with_stat(parent_fd, name)
                target_sha = target_info[0] if target_info is not None else None
                candidates = sorted(
                    entry
                    for entry in os.listdir(parent_fd)
                    if entry.startswith(".staging-")
                    and (staging_name is None or entry == staging_name)
                )
                mutated = False
                for entry_name in candidates:
                    entry_info = _hash_entry_with_stat(parent_fd, entry_name)
                    if entry_info is None:
                        continue
                    staging_sha, staging_fp = entry_info
                    if target_sha is not None:
                        if (
                            normalized_expected is not None
                            and target_sha == normalized_expected
                            and staging_sha == normalized_expected
                        ):
                            if _safe_unlink(parent_fd, entry_name):
                                mutated = True
                            results.append(
                                {
                                    "staging": entry_name,
                                    "status": "committed_cleaned",
                                    "sha256": target_sha,
                                }
                            )
                        elif normalized_expected is not None and (
                            target_sha != normalized_expected or staging_sha != normalized_expected
                        ):
                            results.append(
                                {
                                    "staging": entry_name,
                                    "status": "conflict_preserved",
                                    "target_sha256": target_sha,
                                    "staging_sha256": staging_sha,
                                }
                            )
                        else:
                            results.append(
                                {
                                    "staging": entry_name,
                                    "status": "pending_reconciliation",
                                    "target_sha256": target_sha,
                                    "staging_sha256": staging_sha,
                                }
                            )
                    elif normalized_expected is not None and staging_sha == normalized_expected:
                        # Re-verify staging fingerprint + digest immediately before link
                        # so concurrent mutation cannot promote unverified bytes.
                        recheck = _hash_entry_with_stat(parent_fd, entry_name)
                        if recheck is None:
                            continue
                        recheck_sha, recheck_fp = recheck
                        if recheck_sha != normalized_expected or recheck_fp != staging_fp:
                            results.append(
                                {
                                    "staging": entry_name,
                                    "status": "conflict_preserved",
                                    "reason": "staging_mutated",
                                    "staging_sha256": recheck_sha,
                                }
                            )
                            continue
                        try:
                            os.link(
                                entry_name,
                                name,
                                src_dir_fd=parent_fd,
                                dst_dir_fd=parent_fd,
                                follow_symlinks=False,
                            )
                        except FileExistsError:
                            # Concurrent publisher committed target first — re-verify
                            # and avoid overwriting or discarding conflicting evidence.
                            raced_target = _hash_entry_with_stat(parent_fd, name)
                            target_sha = raced_target[0] if raced_target is not None else None
                            if target_sha == normalized_expected:
                                if _safe_unlink(parent_fd, entry_name):
                                    mutated = True
                                results.append(
                                    {
                                        "staging": entry_name,
                                        "status": "committed_cleaned",
                                        "sha256": target_sha,
                                    }
                                )
                            else:
                                results.append(
                                    {
                                        "staging": entry_name,
                                        "status": "conflict_preserved",
                                        "target_sha256": target_sha,
                                        "staging_sha256": recheck_sha,
                                    }
                                )
                            continue
                        _safe_unlink(parent_fd, entry_name)
                        target_sha = recheck_sha
                        mutated = True
                        results.append(
                            {
                                "staging": entry_name,
                                "status": "recovered_committed",
                                "sha256": recheck_sha,
                            }
                        )
                    elif cleanup_uncommitted:
                        if _safe_unlink(parent_fd, entry_name):
                            mutated = True
                        results.append(
                            {
                                "staging": entry_name,
                                "status": "cleaned_uncommitted",
                                "sha256": staging_sha,
                            }
                        )
                    else:
                        results.append(
                            {
                                "staging": entry_name,
                                "status": "pending_reconciliation",
                                "staging_sha256": staging_sha,
                            }
                        )
                # Also fsync when a crash occurred after os.unlink but before dir_fsync.
                if mutated or (
                    normalized_expected is not None and target_sha == normalized_expected
                ):
                    self._fsync_dir_fd(parent_fd)
                    durability_fsynced = True
            finally:
                if locked:
                    _fcntl.flock(parent_fd, _fcntl.LOCK_UN)
        return {
            "target_present": target_sha is not None,
            "target_sha256": target_sha,
            "durability_fsynced": durability_fsynced,
            "entries": results,
        }

    def write_bytes(self, raw: str, content: bytes, *, create_parents: bool = True) -> Path:
        """Write bytes via a no-follow leaf open relative to a pinned parent fd.

        The parent chain is opened one component at a time with ``O_NOFOLLOW``
        after the lexical/canonical validation.  A concurrent replacement of
        any ancestor with a symlink therefore fails closed instead of
        redirecting the write outside this workspace.
        """
        parts = _validate_relative(raw)
        resolved = self.resolve(raw)
        try:
            # The recovery path (``reconcile_staged_publication``) enumerates
            # ``.staging-*`` entries; writer and recovery must hold the SAME
            # workspace-wide lock across the whole publication window, otherwise
            # a reconciler can publish or delete a half-written staging file.
            with (
                self._publication_lock(),
                self._parent_fd(parts, create=create_parents) as (parent_fd, name),
            ):
                assert name is not None
                flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _NOFOLLOW | _CLOEXEC
                try:
                    fd = os.open(name, flags, mode=0o600, dir_fd=parent_fd)
                except OSError as exc:
                    raise FilesystemBoundaryError(
                        "file could not be opened for safe writing"
                    ) from exc
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(content)
                except OSError as exc:
                    raise FilesystemBoundaryError("file could not be written safely") from exc
        except TimeoutError:
            raise
        except FilesystemBoundaryError:
            raise
        except OSError as exc:
            # Includes a component swapped to a symlink between resolve() and
            # opening the descriptor-relative parent chain.
            raise FilesystemBoundaryError("parent path could not be opened safely") from exc
        return resolved

    def write_stream(
        self,
        raw: str,
        source: BinaryIO,
        *,
        max_bytes: int,
        create_parents: bool = True,
    ) -> tuple[Path, str, int]:
        """Stream ``source`` into a contained file and return (path, sha256, size).

        Bytes are read in bounded chunks and hashed while writing, so the digest
        is always computed from the *actual* bytes — never a caller-supplied
        value.  ``max_bytes`` is enforced during the read, so a hostile or
        unbounded stream cannot exhaust disk before the limit is noticed.

        The content is first written to a random staging file created inside the
        destination directory with ``O_CREAT|O_EXCL|O_NOFOLLOW`` and then
        ``os.replace``d onto the target, so a reader never observes a partial
        file and a pre-existing symlink leaf can never be followed.

        Raises:
            ContentLimitExceeded: If the stream exceeds ``max_bytes``.
            FilesystemBoundaryError: If the path is uncontained or a component
                is a symlink.
        """
        if max_bytes <= 0:
            raise FilesystemBoundaryError("max_bytes must be positive")
        parts = _validate_relative(raw)
        resolved = self.resolve(raw)
        digest = hashlib.sha256()
        size = 0
        try:
            # The recovery path (``reconcile_staged_publication``) enumerates
            # ``.staging-*`` entries; writer and recovery must hold the SAME
            # workspace-wide lock across the whole publication window, otherwise
            # a reconciler can publish or delete a half-written staging file.
            with (
                self._publication_lock(),
                self._parent_fd(parts, create=create_parents) as (parent_fd, name),
            ):
                assert name is not None
                staging_name = f".staging-{secrets.token_hex(16)}"
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC
                staging_fd = os.open(staging_name, flags, mode=0o600, dir_fd=parent_fd)
                try:
                    with os.fdopen(staging_fd, "wb") as handle:
                        while True:
                            chunk = source.read(1 << 20)
                            if not chunk:
                                break
                            size += len(chunk)
                            if size > max_bytes:
                                raise ContentLimitExceeded(
                                    f"stream exceeds the {max_bytes}-byte limit"
                                )
                            digest.update(chunk)
                            handle.write(chunk)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(
                        staging_name,
                        name,
                        src_dir_fd=parent_fd,
                        dst_dir_fd=parent_fd,
                    )
                    # Persist the directory entry itself: fsync of the file content
                    # does not guarantee the rename survives a power loss.
                    os.fsync(parent_fd)
                except BaseException:
                    try:
                        os.unlink(staging_name, dir_fd=parent_fd)
                    except OSError:
                        pass
                    raise
        except TimeoutError:
            raise
        except FilesystemBoundaryError:
            # Typed boundary failures — including ContentLimitExceeded, a
            # subclass — keep their type so callers can switch on it.
            raise
        except OSError as exc:
            # A parent swapped to a symlink or made inaccessible between
            # ``resolve`` and the descriptor walk, or the staging ``os.open``
            # itself, must not leak a raw OSError across this boundary.
            raise FilesystemBoundaryError("stream could not be written safely") from exc
        return resolved, digest.hexdigest(), size

    def read_bytes(self, raw: str, *, max_bytes: int | None = None) -> bytes:
        """Read a contained regular file without following a symlink leaf."""
        parts = _validate_relative(raw)
        self.resolve(raw)
        with self._parent_fd(parts) as (parent_fd, name):
            assert name is not None
            try:
                fd = os.open(name, os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _NONBLOCK, dir_fd=parent_fd)
            except OSError as exc:
                raise FilesystemBoundaryError("file could not be opened safely") from exc
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise FilesystemBoundaryError("path is not a regular file")
                with os.fdopen(fd, "rb", closefd=False) as handle:
                    return handle.read() if max_bytes is None else handle.read(max_bytes)
            except FilesystemBoundaryError:
                raise
            except OSError as exc:
                raise FilesystemBoundaryError("file could not be read safely") from exc
            finally:
                os.close(fd)

    def iter_bytes(self, raw: str, *, chunk_size: int = 1 << 20) -> Iterator[bytes]:
        """Yield a contained regular file's bytes in bounded chunks.

        Unlike :meth:`read_bytes`, nothing is buffered whole: the caller pays for
        the chunks it actually consumes, so an adapter can enforce a size bound
        *while* reading instead of after materializing the file. The descriptor
        is opened relative to a validated parent directory with ``O_NOFOLLOW``,
        exactly like every whole-file read here — a chunked read is not a weaker
        boundary than a buffered one.

        The digest is deliberately *not* computed here: this layer returns bytes
        and proves containment, while the identity check belongs to the object
        store that knows what the key claims.
        """
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        parts = _validate_relative(raw)
        self.resolve(raw)
        with self._parent_fd(parts) as (parent_fd, name):
            assert name is not None
            try:
                fd = os.open(name, os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _NONBLOCK, dir_fd=parent_fd)
            except OSError as exc:
                raise FilesystemBoundaryError("file could not be opened safely") from exc
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise FilesystemBoundaryError("path is not a regular file")
            except FilesystemBoundaryError:
                os.close(fd)
                raise
            except OSError as exc:
                os.close(fd)
                raise FilesystemBoundaryError("file could not be read safely") from exc
            with os.fdopen(fd, "rb") as handle:
                try:
                    while True:
                        chunk = handle.read(chunk_size)
                        if not chunk:
                            break
                        yield chunk
                except OSError as exc:
                    raise FilesystemBoundaryError("file could not be read safely") from exc

    def hash_file(self, raw: str) -> tuple[str, int]:
        """Return ``(sha256_hex, byte_size)`` for a contained regular file.

        Streams in bounded chunks so a large file is never fully buffered; the
        digest is computed from the bytes actually on disk.
        """
        parts = _validate_relative(raw)
        self.resolve(raw)
        digest = hashlib.sha256()
        size = 0
        with self._parent_fd(parts) as (parent_fd, name):
            assert name is not None
            try:
                fd = os.open(name, os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _NONBLOCK, dir_fd=parent_fd)
            except OSError as exc:
                raise FilesystemBoundaryError("file could not be opened safely") from exc
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise FilesystemBoundaryError("path is not a regular file")
                with os.fdopen(fd, "rb", closefd=False) as handle:
                    while True:
                        chunk = handle.read(1 << 20)
                        if not chunk:
                            break
                        size += len(chunk)
                        digest.update(chunk)
            except FilesystemBoundaryError:
                raise
            except OSError as exc:
                raise FilesystemBoundaryError("file could not be read safely") from exc
            finally:
                os.close(fd)
        return digest.hexdigest(), size

    def exists(self, raw: str) -> bool:
        """True if ``raw`` resolves to a contained regular file.

        Never follows a symlink leaf; any boundary violation reads as ``False``.
        """
        try:
            self.require_regular_file(raw)
        except FilesystemBoundaryError:
            return False
        return True

    def list_names(self, raw: str = ".", *, max_entries: int | None = None) -> list[str]:
        """Return sorted entry names in a contained directory.

        When ``max_entries`` is set, scanning stops as soon as ``max_entries + 1``
        entries are observed so huge directories are never buffered whole.
        """
        limit = self._validate_positive_limit(max_entries, name="max_entries")
        parts = _validate_relative(raw, allow_root=True) if raw != "." else ()
        self.resolve(raw, allow_root=True)

        def _scan(dir_fd: int) -> list[str]:
            names: list[str] = []
            with os.scandir(dir_fd) as entries:
                for entry in entries:
                    if entry.name == _PUBLICATION_LOCK_NAME:
                        continue
                    if limit is not None and len(names) >= limit:
                        raise ContentLimitExceeded(f"directory exceeds the {limit}-entry limit")
                    names.append(entry.name)
            return sorted(names)

        if not parts:
            root_fd = self._root_fd()
            try:
                return _scan(root_fd)
            finally:
                os.close(root_fd)
        with self._parent_fd(parts) as (parent_fd, name):
            assert name is not None
            try:
                directory_fd = _open_directory(name, dir_fd=parent_fd)
            except OSError as exc:
                raise FilesystemBoundaryError("directory could not be opened safely") from exc
            try:
                return _scan(directory_fd)
            finally:
                os.close(directory_fd)

    def iter_files(self) -> Iterator[Path]:
        """Yield regular files without following directory or file symlinks."""
        if not self.root.exists():
            return
        pending = [self.root]
        while pending:
            directory = pending.pop()
            try:
                entries = list(os.scandir(directory))
            except OSError:
                continue
            for entry in entries:
                try:
                    if entry.name == _PUBLICATION_LOCK_NAME:
                        continue
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        yield Path(entry.path)
                except OSError:
                    continue

    def unlink(self, raw: str) -> None:
        """Unlink one contained file without following a swapped parent/leaf."""
        parts = _validate_relative(raw)
        if not parts:
            raise FilesystemBoundaryError("a file path is required, got the workspace root")
        self.resolve(raw)
        with self._parent_fd(parts) as (parent_fd, name):
            assert name is not None
            try:
                os.unlink(name, dir_fd=parent_fd)
            except FileNotFoundError:
                return
            except IsADirectoryError as exc:
                raise FilesystemBoundaryError("refusing to unlink a directory") from exc

    # -- descriptor-relative directory / rename / remove primitives ---------- #
    # These are the additive, generic capabilities an atomic publish and a
    # boundary-safe quarantine need.  They operate relative to an already-open
    # directory fd with ``O_NOFOLLOW``, so a symlink swapped in after a lexical
    # check cannot redirect the operation outside the workspace.
    def _open_dir(self, parts: tuple[str, ...]) -> int:
        """Open a contained directory fd, rejecting every symlink component."""
        if not parts:
            return self._root_fd()
        try:
            with self._parent_fd(parts) as (parent_fd, name):
                assert name is not None
                return _open_directory(name, dir_fd=parent_fd)
        except OSError as exc:
            raise FilesystemBoundaryError("directory could not be opened safely") from exc

    def ensure_directory(self, raw: str, *, create: bool = True) -> Path:
        """Create (idempotently) a contained directory, rejecting symlinks."""
        parts = _validate_relative(raw)
        resolved = self.resolve(raw)
        if not parts:
            return resolved
        try:
            with self._parent_fd(parts, create=create) as (parent_fd, name):
                assert name is not None
                try:
                    fd = _open_directory(name, dir_fd=parent_fd)
                except FileNotFoundError:
                    if not create:
                        raise FilesystemBoundaryError("directory does not exist") from None
                    try:
                        os.mkdir(name, mode=0o700, dir_fd=parent_fd)
                    except FileExistsError:
                        pass  # a concurrent creator won; the no-follow open re-validates
                    fd = _open_directory(name, dir_fd=parent_fd)
                os.close(fd)
        except OSError as exc:
            raise FilesystemBoundaryError("directory could not be created safely") from exc
        return resolved

    def require_regular_file(self, raw: str) -> Path:
        """Prove ``raw`` is a contained *regular* file (never a symlink/dir)."""
        parts = _validate_relative(raw)
        resolved = self.resolve(raw)
        try:
            with self._parent_fd(parts) as (parent_fd, name):
                assert name is not None
                try:
                    info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    raise FilesystemBoundaryError("file does not exist") from None
                except OSError as exc:
                    raise FilesystemBoundaryError("file could not be inspected safely") from exc
        except FilesystemBoundaryError:
            raise
        except OSError as exc:
            # Includes a missing or swapped ancestor while opening parent_fd.
            raise FilesystemBoundaryError("file could not be inspected safely") from exc
        if not stat.S_ISREG(info.st_mode):
            raise FilesystemBoundaryError("path is not a regular file")
        return resolved

    @contextmanager
    def exclusive_lock(self, raw: str, *, timeout_seconds: float | None = None) -> Iterator[None]:
        """Hold a per-root cross-process exclusive lock on ``raw``.

        The lock file is opened descriptor-relative with ``O_NOFOLLOW`` and
        checked to be a regular file, so a symlinked or special lock leaf is
        refused. The in-process lock is keyed by root, so two independent
        workspaces can make progress concurrently while threads sharing one
        root still serialize (POSIX ``flock`` alone cannot provide that).
        The lock file is never unlinked: unlinking it would let a later writer
        lock a different inode than an earlier waiter.
        """
        parts = _validate_relative(raw)
        if not parts:
            raise FilesystemBoundaryError("a lock file path is required")
        if os.name != "posix":
            raise FilesystemBoundaryError("exclusive locks require POSIX dir_fd support")
        timeout = self._lock_timeout_seconds if timeout_seconds is None else timeout_seconds
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("invalid exclusive lock timeout")
        # resolve() rejects a symlinked lock leaf or ancestor before the open.
        self.resolve(raw)
        lock = _process_lock_for(self.root, "/".join(parts))
        if not lock.acquire(timeout=float(timeout)):
            raise TimeoutError("exclusive lock timed out")
        deadline = time.monotonic() + float(timeout)
        entered = False
        try:
            import fcntl

            try:
                with self._parent_fd(parts, create=True) as (parent_fd, name):
                    if name is None:
                        raise FilesystemBoundaryError("lock path has no leaf")
                    flags = os.O_CREAT | os.O_RDWR | _NOFOLLOW | _CLOEXEC | _NONBLOCK
                    try:
                        fd = os.open(name, flags, 0o600, dir_fd=parent_fd)
                    except OSError as exc:
                        raise FilesystemBoundaryError(
                            "lock file could not be opened safely"
                        ) from exc
                    try:
                        if not stat.S_ISREG(os.fstat(fd).st_mode):
                            raise FilesystemBoundaryError("lock file is not regular")
                        while True:
                            try:
                                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                                break
                            except BlockingIOError:
                                remaining = deadline - time.monotonic()
                                if remaining <= 0:
                                    raise TimeoutError("exclusive lock timed out") from None
                                time.sleep(min(remaining, 0.01))
                        entered = True
                        try:
                            yield
                        finally:
                            fcntl.flock(fd, fcntl.LOCK_UN)
                    finally:
                        os.close(fd)
            except (FilesystemBoundaryError, TimeoutError):
                # A lock held by another process is a timeout, not an unsafe path (F-0033).
                raise
            except OSError as exc:
                if entered:
                    # Raised by the caller's critical section, not by the lock: keep it
                    # unchanged so a disk-full or I/O error is not reported as a lock fault.
                    raise
                raise FilesystemBoundaryError("lock file operation failed safely") from exc
        finally:
            lock.release()

    @contextmanager
    def _publication_lock(self) -> Iterator[None]:
        """Serialize cooperating publishers; non-cooperating writers are not fenced.

        Fails closed with a typed boundary error when ``flock`` is unavailable
        (no ``fcntl`` module) or unsupported by the filesystem, so a publish can
        never proceed unlocked.
        """
        if _fcntl is None:
            raise FilesystemBoundaryError(
                "publication lock requires POSIX fcntl", error_code="lock_unsupported"
            )

        deadline = time.monotonic() + self._lock_timeout_seconds
        if not _PUBLICATION_LOCK.acquire(timeout=self._lock_timeout_seconds):
            raise PublicationLockTimeout()
        try:
            root_fd = self._root_fd()
            try:
                fd = os.open(
                    _PUBLICATION_LOCK_NAME,
                    os.O_CREAT | os.O_RDWR | _NOFOLLOW | _CLOEXEC | _NONBLOCK,
                    0o600,
                    dir_fd=root_fd,
                )
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise FilesystemBoundaryError("publication lock is not regular")
                    while True:
                        try:
                            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise PublicationLockTimeout() from None
                            time.sleep(min(remaining, 0.01))
                        except OSError as exc:
                            if exc.errno in _LOCK_UNSUPPORTED_ERRNOS:
                                raise FilesystemBoundaryError(
                                    "publication lock is unsupported on this filesystem",
                                    error_code="lock_unsupported",
                                ) from exc
                            raise
                    try:
                        yield
                    finally:
                        _fcntl.flock(fd, _fcntl.LOCK_UN)
                finally:
                    os.close(fd)
            finally:
                os.close(root_fd)
        finally:
            _PUBLICATION_LOCK.release()

    @staticmethod
    @contextmanager
    def _candidate_directory(parent_fd: int, name: str) -> Iterator[int]:
        fd = _open_directory(name, dir_fd=parent_fd)
        try:
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def _fd_digest(fd: int) -> tuple[str, int]:
        os.lseek(fd, 0, os.SEEK_SET)
        digest = hashlib.sha256()
        size = 0
        while chunk := os.read(fd, 1 << 20):
            digest.update(chunk)
            size += len(chunk)
        return digest.hexdigest(), size

    @staticmethod
    def _fsync_dir_fd(fd: int) -> None:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.EBADF):
                raise

    def _promote_candidate(
        self,
        candidate_fd: int,
        candidate_dir_fd: int,
        dest_dir_fd: int,
        dest_name: str,
        *,
        sha256: str,
        size: int,
    ) -> bool:
        """Verify and publish under a cooperative lock, rolling back our inode only.

        The inode comparison and unlink are separate syscalls; the safety of
        rollback requires all namespace writers to hold the publication lock.
        """
        with self._publication_lock():
            candidate_stat = os.fstat(candidate_fd)
            identity = (candidate_stat.st_dev, candidate_stat.st_ino)
            name_stat = os.stat("candidate", dir_fd=candidate_dir_fd, follow_symlinks=False)
            if (name_stat.st_dev, name_stat.st_ino) != identity or self._fd_digest(
                candidate_fd
            ) != (sha256, size):
                raise FilesystemIntegrityError("publication candidate failed validation")
            try:
                os.link(
                    "candidate",
                    dest_name,
                    src_dir_fd=candidate_dir_fd,
                    dst_dir_fd=dest_dir_fd,
                    follow_symlinks=False,
                )
                published = True
            except FileExistsError:
                published = False
            try:
                if published:
                    self._fsync_dir_fd(dest_dir_fd)
                fd = os.open(
                    dest_name, os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _NONBLOCK, dir_fd=dest_dir_fd
                )
                try:
                    info = os.fstat(fd)
                    valid = stat.S_ISREG(info.st_mode) and self._fd_digest(fd) == (sha256, size)
                    if published:
                        valid = valid and (info.st_dev, info.st_ino) == identity
                finally:
                    os.close(fd)
                if not valid:
                    raise FilesystemIntegrityError("published or existing blob failed validation")
            except (OSError, FilesystemIntegrityError) as exc:
                if published:
                    try:
                        current = os.stat(dest_name, dir_fd=dest_dir_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        if (current.st_dev, current.st_ino) == identity:
                            os.unlink(dest_name, dir_fd=dest_dir_fd)
                            self._fsync_dir_fd(dest_dir_fd)
                raise FilesystemIntegrityError(
                    "published or existing blob failed validation"
                ) from exc
            return published

    def link_within_if_absent(
        self, source: str, destination: str, *, sha256: str, size: int
    ) -> bool:
        """Publish a verified independent candidate without replacing a name.

        The destination workspace must be private to the service identity;
        filesystem permissions do not isolate mutually hostile same-UID processes.
        """
        src_parts = _validate_relative(source)
        dst_parts = _validate_relative(destination)
        self.resolve(source)
        try:
            with self._parent_fd(src_parts) as (src_fd, src_name):
                with self._parent_fd(dst_parts, create=True) as (dst_fd, dst_name):
                    assert src_name is not None and dst_name is not None
                    source_fd = os.open(
                        src_name, os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _NONBLOCK, dir_fd=src_fd
                    )
                    try:
                        info = os.fstat(source_fd)
                        if not stat.S_ISREG(info.st_mode):
                            raise FilesystemBoundaryError("source is not a regular file")
                        candidate_dir = ".pub_" + secrets.token_hex(16)
                        os.mkdir(candidate_dir, 0o700, dir_fd=dst_fd)
                        try:
                            with self._candidate_directory(dst_fd, candidate_dir) as candidate_fd:
                                flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC
                                candidate_file = os.open(
                                    "candidate", flags, 0o600, dir_fd=candidate_fd
                                )
                                try:
                                    length = 0
                                    while chunk := os.read(source_fd, 1 << 20):
                                        length += len(chunk)
                                        if length > size:
                                            raise FilesystemBoundaryError(
                                                "source grew during publication"
                                            )
                                        remaining = memoryview(chunk)
                                        while remaining:
                                            written = os.write(candidate_file, remaining)
                                            if written == 0:
                                                raise FilesystemBoundaryError(
                                                    "candidate write failed"
                                                )
                                            remaining = remaining[written:]
                                    os.fsync(candidate_file)
                                    os.fchmod(candidate_file, 0o400)
                                    return self._promote_candidate(
                                        candidate_file,
                                        candidate_fd,
                                        dst_fd,
                                        dst_name,
                                        sha256=sha256,
                                        size=size,
                                    )
                                finally:
                                    info = os.fstat(candidate_file)
                                    try:
                                        current = os.stat(
                                            "candidate", dir_fd=candidate_fd, follow_symlinks=False
                                        )
                                        if (current.st_dev, current.st_ino) == (
                                            info.st_dev,
                                            info.st_ino,
                                        ):
                                            os.unlink("candidate", dir_fd=candidate_fd)
                                    except FileNotFoundError:
                                        pass
                                    finally:
                                        os.close(candidate_file)
                        finally:
                            os.rmdir(candidate_dir, dir_fd=dst_fd)
                    finally:
                        os.close(source_fd)
        except FilesystemBoundaryError:
            raise
        except OSError as exc:
            raise FilesystemBoundaryError("link failed inside the workspace") from exc

    def rename_within(self, source: str, destination: str, *, create_parents: bool = True) -> Path:
        """Atomically rename one contained path to another inside this workspace.

        Both sides are resolved descriptor-relative, so a symlinked source or
        destination component can never redirect the rename out of the
        workspace.
        """
        src_parts = _validate_relative(source)
        dst_parts = _validate_relative(destination)
        resolved = self.resolve(destination)
        self.resolve(source)
        try:
            with self._parent_fd(src_parts) as (src_fd, src_name):
                with self._parent_fd(dst_parts, create=create_parents) as (dst_fd, dst_name):
                    assert src_name is not None and dst_name is not None
                    os.rename(src_name, dst_name, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
        except OSError as exc:
            raise FilesystemBoundaryError("rename failed inside the workspace") from exc
        return resolved

    def rename_into(
        self,
        destination_workspace: WorkspaceFilesystem,
        source: str,
        destination: str,
        *,
        create_parents: bool = True,
    ) -> Path:
        """Atomically rename a contained path into another workspace boundary.

        ``self`` owns the source; ``destination_workspace`` owns the target.
        Both directories are held open, so neither side can be swapped to a
        symlink between validation and the rename.
        """
        src_parts = _validate_relative(source)
        dst_parts = _validate_relative(destination)
        resolved = destination_workspace.resolve(destination)
        self.resolve(source)
        try:
            with self._parent_fd(src_parts) as (src_fd, src_name):
                with destination_workspace._parent_fd(dst_parts, create=create_parents) as (
                    dst_fd,
                    dst_name,
                ):
                    assert src_name is not None and dst_name is not None
                    os.rename(src_name, dst_name, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
        except OSError as exc:
            raise FilesystemBoundaryError("rename failed across workspaces") from exc
        return resolved

    def remove_tree(self, raw: str) -> None:
        """Recursively remove a contained directory without following symlinks.

        Absence is tolerated (best-effort cleanup); a symlinked target or
        ancestor is refused rather than followed.
        """
        parts = _validate_relative(raw)
        if not parts:
            raise FilesystemBoundaryError("refusing to remove the workspace root")
        self.resolve(raw)
        try:
            fd = self._open_dir(parts)
        except FilesystemBoundaryError:
            return  # absent or symlinked: nothing safe to remove
        try:
            self._remove_tree_fd(fd)
        finally:
            os.close(fd)
        try:
            with self._parent_fd(parts) as (parent_fd, name):
                assert name is not None
                try:
                    os.rmdir(name, dir_fd=parent_fd)
                except FileNotFoundError:
                    pass
        except FilesystemBoundaryError:
            raise
        except OSError as exc:
            # The parent can be swapped after the tree fd is closed; never let
            # that late failure escape as an untyped filesystem exception.
            raise FilesystemBoundaryError("directory could not be removed safely") from exc

    def _remove_tree_fd(self, dir_fd: int) -> None:
        try:
            with os.scandir(dir_fd) as entries:
                names = [entry.name for entry in entries]
        except OSError:
            return
        for name in names:
            try:
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode):
                try:
                    child = _open_directory(name, dir_fd=dir_fd)
                except OSError:
                    # A symlink or an unreadable entry: unlink it, never recurse.
                    try:
                        os.unlink(name, dir_fd=dir_fd)
                    except OSError:
                        pass
                    continue
                try:
                    self._remove_tree_fd(child)
                finally:
                    os.close(child)
                try:
                    os.rmdir(name, dir_fd=dir_fd)
                except OSError:
                    pass
            else:
                try:
                    os.unlink(name, dir_fd=dir_fd)
                except OSError:
                    pass


__all__ = [
    "ContentLimitExceeded",
    "PublicationLockTimeout",
    "FilesystemBoundaryError",
    "WorkspaceFilesystem",
]
