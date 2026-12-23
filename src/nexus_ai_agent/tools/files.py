from __future__ import annotations

import asyncio
import errno
import ntpath
import os
import stat
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from nexus_ai_agent.tools.base import BaseTool, RiskLevel
from nexus_ai_agent.tools.filesystem_policy import (
    ContentLimitExceeded,
    FilesystemBoundaryError,
    FilesystemIntegrityError,
    PostPublishDurabilityError,
    PublicationOutcomeUnknownError,
    WorkspaceFilesystem,
    _open_directory,
)

#: Dedicated relative default workspace path (under the persistent data volume
#: and separate from ``data/*.sqlite``, ``.env``, and repository sources).
DEFAULT_WORKSPACE_ROOT: Final[str] = "data/workspace"

#: Explicit resource bounds for general-purpose file tools.
DEFAULT_MAX_READ_BYTES: Final[int] = 1_048_576
DEFAULT_MAX_WRITE_BYTES: Final[int] = 1_048_576
DEFAULT_MAX_LIST_ENTRIES: Final[int] = 1_000

#: Markers indicating a repository/application root that must never serve as
#: the general-purpose user file workspace.
_APP_ROOT_SENTINELS: Final[tuple[str, ...]] = (".git", ".env", "pyproject.toml")

#: Operation-specific capability names enforced by ``ToolRegistry``.
CAPABILITY_FILE_READ: Final[str] = "file:read"
CAPABILITY_FILE_WRITE: Final[str] = "file:write"
CAPABILITY_FILE_LIST: Final[str] = "file:list"


class WorkspaceConfigurationError(FilesystemBoundaryError):
    """Raised when workspace root configuration is missing, empty, or unsafe."""


def canonical_app_root() -> Path:
    """Return the canonical project/application root for relative workspace defaults.

    Follows the repository convention ``Path(__file__).resolve().parents[3]``
    (e.g. ``/app`` in Docker and the repository root in editable checkouts), so
    relative defaults such as ``data/workspace`` do not drift with transient
    ``Path.cwd()``.  When installed inside ``site-packages`` / ``dist-packages``
    there is no safe writable project root, so fail closed instead of falling
    back silently to ``Path.cwd()``; operators must configure an explicit
    absolute ``NEXUS_WORKSPACE_ROOT``.
    """
    resolved_file = Path(__file__).resolve()
    if "site-packages" in resolved_file.parts or "dist-packages" in resolved_file.parts:
        raise WorkspaceConfigurationError(
            "workspace root must be explicitly configured as an absolute path "
            "for installed packages"
        )
    return resolved_file.parents[3]


def _reject_symlink_ancestors(candidate: Path) -> None:
    """Reject any symlink component along existing ancestors of ``candidate``."""
    anchor = Path(candidate.anchor) if candidate.anchor else Path("/")
    current = anchor
    for idx, part in enumerate(candidate.parts[1:] if candidate.anchor else candidate.parts):
        current = current / part
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            return
        except OSError as exc:
            raise WorkspaceConfigurationError("workspace root cannot be inspected safely") from exc
        if stat.S_ISLNK(mode):
            if sys.platform == "darwin" and idx == 0 and part in ("var", "tmp", "etc"):
                continue
            raise WorkspaceConfigurationError("workspace root must not contain symlink components")


def _validate_root_stat(info: os.stat_result) -> None:
    if stat.S_ISLNK(info.st_mode):
        raise WorkspaceConfigurationError("workspace root must not be a symlink")
    if not stat.S_ISDIR(info.st_mode):
        raise WorkspaceConfigurationError("workspace root is not a directory")
    if os.name == "posix":
        if info.st_uid != os.geteuid():
            raise WorkspaceConfigurationError("workspace root is owned by an unexpected user")
        if (stat.S_IMODE(info.st_mode) & 0o022) != 0:
            raise WorkspaceConfigurationError("workspace root permissions are too permissive")


def _resolve_and_stat_workspace_root(
    workspace_root: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    base_dir: Path | None = None,
) -> tuple[Path, os.stat_result | None]:
    source: str | Path | None
    if workspace_root is not None:
        source = workspace_root
    else:
        mapping = os.environ if env is None else env
        source = mapping.get("NEXUS_WORKSPACE_ROOT")
        if source is None:
            raise WorkspaceConfigurationError("workspace root is not configured")

    if not isinstance(source, (str, Path)):
        raise WorkspaceConfigurationError("workspace root must be a path")

    raw = str(source).strip()
    if not raw:
        raise WorkspaceConfigurationError("workspace root must not be empty")
    if "\x00" in raw:
        raise WorkspaceConfigurationError("workspace root contains a NUL byte")

    drive, _ = ntpath.splitdrive(raw)
    expanded = Path(raw).expanduser()
    app_root: Path | None
    if not expanded.is_absolute() and not drive:
        app_root = (base_dir if base_dir is not None else canonical_app_root()).resolve(
            strict=False
        )
        normalized = raw.replace("\\", "/")
        parts = tuple(part for part in normalized.split("/") if part not in ("", "."))
        if not parts:
            raise WorkspaceConfigurationError("workspace root must not be the current directory")
        if any(part == ".." for part in parts):
            raise WorkspaceConfigurationError("workspace root must not contain traversal")
        candidate = app_root / expanded
    else:
        if base_dir is not None:
            app_root = base_dir.resolve(strict=False)
        else:
            try:
                app_root = canonical_app_root().resolve(strict=False)
            except WorkspaceConfigurationError:
                app_root = None
        if any(part == ".." for part in expanded.parts):
            raise WorkspaceConfigurationError("workspace root must not contain traversal")
        candidate = expanded

    _reject_symlink_ancestors(candidate)

    try:
        info: os.stat_result | None = os.lstat(candidate)
    except FileNotFoundError:
        info = None
    except OSError as exc:
        raise WorkspaceConfigurationError("workspace root cannot be inspected safely") from exc
    if info is not None:
        _validate_root_stat(info)

    resolved = candidate.resolve(strict=False)
    if resolved == Path(resolved.anchor):
        raise WorkspaceConfigurationError("workspace root must not be the filesystem root")

    cwd_resolved = Path.cwd().resolve(strict=False)
    if resolved == cwd_resolved:
        raise WorkspaceConfigurationError(
            "workspace root must not be the current working directory"
        )
    if app_root is not None and resolved == app_root:
        raise WorkspaceConfigurationError("workspace root must be separate from application root")
    if "site-packages" in resolved.parts or "dist-packages" in resolved.parts:
        raise WorkspaceConfigurationError(
            "workspace root must be separate from installed package directories"
        )

    if info is not None and any(
        os.path.lexists(resolved / sentinel) for sentinel in _APP_ROOT_SENTINELS
    ):
        raise WorkspaceConfigurationError("workspace root must be separate from application root")

    return resolved, info


def resolve_configured_workspace_root(
    workspace_root: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    base_dir: Path | None = None,
) -> Path:
    """Validate and return the dedicated workspace root without CWD drift.

    Precedence:
    1. Explicit ``workspace_root`` argument (when not ``None``).
    2. ``NEXUS_WORKSPACE_ROOT`` environment variable.

    Anchors relative paths to :func:`canonical_app_root` (or ``base_dir``),
    never arbitrary transient ``Path.cwd()``.  Refuses missing, empty, ``"."``,
    ``".."``, traversal, filesystem roots, symlinked parents/leaf, wrong owner,
    group/world-writable existing directories, CWD, and application roots.
    Never automatically creates directories.
    """
    resolved, _ = _resolve_and_stat_workspace_root(
        workspace_root,
        env=env,
        base_dir=base_dir,
    )
    return resolved


def provision_workspace_root(
    workspace_root: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    base_dir: Path | None = None,
) -> Path:
    """Explicitly and safely provision the configured workspace directory (``0o700``).

    Intended ONLY for application/CLI bootstrap paths.  Validates configuration
    first, rejects symlink ancestors, wrong ownership, and group/world-writable
    directories, and creates missing directories step-by-step via ``dir_fd``
    with ``O_NOFOLLOW`` and strict ``0o700`` mode.
    """
    resolved, _ = _resolve_and_stat_workspace_root(
        workspace_root,
        env=env,
        base_dir=base_dir,
    )
    if os.name != "posix":
        raise FilesystemBoundaryError(
            "secure directory operations are unavailable on this platform"
        )
    anchor = Path(resolved.anchor)
    try:
        fd = _open_directory(anchor)
    except OSError as exc:
        raise WorkspaceConfigurationError("workspace root cannot be opened safely") from exc
    try:
        created_any = False
        for part in resolved.parts[1:]:
            parent_created = False
            try:
                child = _open_directory(part, dir_fd=fd)
            except FileNotFoundError:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                    parent_created = True
                    created_any = True
                except FileExistsError:
                    pass
                except OSError as exc:
                    # A read-only or otherwise unusable parent (e.g. /proc) must be a
                    # configuration fault, not a raw OSError escaping to the CLI.
                    raise WorkspaceConfigurationError(
                        "workspace root cannot be created safely"
                    ) from exc
                child = _open_directory(part, dir_fd=fd)
                if parent_created:
                    WorkspaceFilesystem._fsync_dir_fd(fd)
            except OSError as exc:
                raise WorkspaceConfigurationError("workspace root cannot be opened safely") from exc
            os.close(fd)
            fd = child
        final_info = os.fstat(fd)
        _validate_root_stat(final_info)
        if created_any:
            WorkspaceFilesystem._fsync_dir_fd(fd)
    finally:
        os.close(fd)
    return resolved


def _workspace_root() -> Path:
    """Resolve and validate the environment-configured workspace root.

    New composition roots should pass ``workspace_root`` explicitly to each
    tool or registry.  Missing, empty, or unsafe configuration fails closed
    instead of falling back to ``"."``.
    """
    return resolve_configured_workspace_root()


def _resolve_sandboxed(path: str, *, workspace_root: str | Path | None = None) -> Path:
    """Resolve a path through the same physical containment policy as I/O."""
    root = resolve_configured_workspace_root(workspace_root)
    return WorkspaceFilesystem(root).resolve(path, allow_root=path in ("", "."))


def _validate_positive_bound(value: int, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _relative_display_path(raw: str) -> str:
    normalized = raw.replace("\\", "/")
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    return "/".join(parts)


def _classify_os_error(exc: OSError) -> tuple[str, str]:
    code = exc.errno
    if code == errno.ENOENT:
        return "not_found", "Requested path was not found."
    if code == errno.EEXIST:
        return "already_exists", "File already exists."
    if code in (errno.EACCES, errno.EPERM):
        return "permission_denied", "Operation denied by filesystem permissions."
    if code == errno.EROFS:
        return "read_only_workspace", "Workspace is read-only."
    if code == errno.ENOSPC:
        return "storage_exhausted", "Insufficient storage space."
    if code == errno.ENOTDIR:
        return "invalid_input", "Path component is not a directory."
    if code == errno.EISDIR:
        return "invalid_input", "Expected a file path, got a directory."
    return "filesystem_error", "Filesystem operation failed."


_TYPED_ERROR_MESSAGES: Final[dict[str, str]] = {
    "already_exists": "File already exists.",
    "unsupported_operation": "Atomic no-replace operation is unsupported on this filesystem.",
    "cross_device_link": "Cross-device atomic publication is not supported.",
    "read_only_filesystem": "Filesystem is read-only.",
    "quota_exceeded": "Filesystem storage quota or space exceeded.",
    "permission_denied": "Permission denied.",
    "invalid_input": "Invalid path or input.",
    "path_outside_workspace": "Path is outside the authorized workspace policy.",
    "unsupported_platform": "Secure filesystem operations are unavailable on this platform.",
    "workspace_unavailable": "Workspace directory is unavailable.",
    "workspace_identity_changed": "Workspace root changed since validation.",
    "workspace_invalid_config": "Workspace root configuration is invalid or unsafe.",
    "filesystem_error": "Filesystem operation failed.",
}


def _format_tool_error(exc: Exception) -> dict[str, object]:
    """Return a typed, privacy-preserving tool failure without absolute paths."""
    if isinstance(exc, WorkspaceConfigurationError):
        msg = str(exc)
        if "not configured" in msg:
            return {
                "success": False,
                "output": "",
                "error": "Workspace root is not configured.",
                "error_code": "workspace_not_configured",
            }
        return {
            "success": False,
            "output": "",
            "error": "Workspace root configuration is invalid or unsafe.",
            "error_code": "workspace_invalid_config",
        }
    if isinstance(exc, PublicationOutcomeUnknownError):
        return {
            "success": False,
            "output": "",
            "error": "Atomic publication outcome is unknown; reconciliation is required.",
            "error_code": "publication_outcome_unknown",
            "published": None,
            "retryable": False,
            "reconcile_required": True,
            "stage": exc.stage,
        }
    if isinstance(exc, PostPublishDurabilityError):
        return {
            "success": False,
            "output": "",
            "error": (
                "File was written and published, but post-publish durability or cleanup failed."
            ),
            "error_code": "post_publish_durability_error",
            "published": True,
            "stage": exc.stage,
        }
    if isinstance(exc, ContentLimitExceeded):
        return {
            "success": False,
            "output": "",
            "error": "Resource limit exceeded.",
            "error_code": "resource_limit_exceeded",
        }
    if isinstance(exc, FilesystemIntegrityError):
        return {
            "success": False,
            "output": "",
            "error": "Filesystem integrity check failed.",
            "error_code": "filesystem_integrity_error",
        }
    if isinstance(exc, FilesystemBoundaryError):
        typed_code = getattr(exc, "error_code", None)
        if isinstance(typed_code, str) and typed_code in _TYPED_ERROR_MESSAGES:
            return {
                "success": False,
                "output": "",
                "error": _TYPED_ERROR_MESSAGES[typed_code],
                "error_code": typed_code,
            }
        cause = exc.__cause__
        if isinstance(cause, OSError):
            code, msg = _classify_os_error(cause)
            return {"success": False, "output": "", "error": msg, "error_code": code}
        detail = str(exc).lower()
        if "unavailable on this platform" in detail:
            return {
                "success": False,
                "output": "",
                "error": "Secure filesystem operations are unavailable on this platform.",
                "error_code": "unsupported_platform",
            }
        if "does not exist" in detail and "workspace root" in detail:
            return {
                "success": False,
                "output": "",
                "error": "Workspace directory is unavailable.",
                "error_code": "workspace_unavailable",
            }
        if "changed since validation" in detail:
            return {
                "success": False,
                "output": "",
                "error": "Workspace root changed since validation.",
                "error_code": "workspace_identity_changed",
            }
        if "owned by an unexpected user" in detail or "permissions are too permissive" in detail:
            return {
                "success": False,
                "output": "",
                "error": "Workspace root configuration is invalid or unsafe.",
                "error_code": "workspace_invalid_config",
            }
        if "could not be opened safely" in detail and "workspace root" in detail:
            return {
                "success": False,
                "output": "",
                "error": "Workspace directory is unavailable.",
                "error_code": "workspace_unavailable",
            }
        if "already exists" in detail:
            return {
                "success": False,
                "output": "",
                "error": "File already exists.",
                "error_code": "already_exists",
            }
        if "not a regular file" in detail:
            return {
                "success": False,
                "output": "",
                "error": "Path is not a regular file.",
                "error_code": "invalid_input",
            }
        if (
            "empty" in detail
            or "must be a string" in detail
            or "nul byte" in detail
            or "file path is required" in detail
            or "overwrite must be" in detail
            or "content must be" in detail
            or "invalid input" in detail
            or "component is not a directory" in detail
        ):
            return {
                "success": False,
                "output": "",
                "error": "Invalid path or input.",
                "error_code": "invalid_input",
            }
        if any(token in detail for token in ("escapes", "traversal", "absolute", "symlink")):
            return {
                "success": False,
                "output": "",
                "error": "Path is outside the authorized workspace policy.",
                "error_code": "path_outside_workspace",
            }
        return {
            "success": False,
            "output": "",
            "error": "Filesystem operation failed.",
            "error_code": "filesystem_error",
        }
    if isinstance(exc, OSError):
        code, msg = _classify_os_error(exc)
        return {"success": False, "output": "", "error": msg, "error_code": code}
    return {
        "success": False,
        "output": "",
        "error": "Internal tool error.",
        "error_code": "internal_error",
    }


def _extract_path(inputs: object, *, allow_empty_as_root: bool = False) -> str:
    if not isinstance(inputs, Mapping):
        raise FilesystemBoundaryError("invalid input mapping")
    if "path" not in inputs:
        if allow_empty_as_root:
            return "."
        raise FilesystemBoundaryError("path must not be empty")
    raw = inputs["path"]
    if not isinstance(raw, str):
        raise FilesystemBoundaryError("path must be a string")
    if allow_empty_as_root and raw == "":
        return "."
    return raw


def _build_workspace(
    workspace_root: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> WorkspaceFilesystem:
    resolved, info = _resolve_and_stat_workspace_root(workspace_root, env=env)
    identity = (info.st_dev, info.st_ino) if info is not None else None
    expected_uid = os.geteuid() if os.name == "posix" else None
    return WorkspaceFilesystem(
        resolved,
        expected_root_identity=identity,
        expected_uid=expected_uid,
        reject_writable_mode=True,
        reject_symlink_ancestors=True,
    )


class _WorkspaceToolBase(BaseTool):
    def __init__(self, workspace_root: str | Path | None = None) -> None:
        self._workspace: WorkspaceFilesystem | None = None
        if workspace_root is not None:
            self.bind_workspace(workspace_root)

    def bind_workspace(self, workspace_root: str | Path) -> None:
        self._workspace = _build_workspace(workspace_root)

    def _require_workspace(self) -> WorkspaceFilesystem:
        if self._workspace is not None:
            return self._workspace
        return _build_workspace()


class ReadFileTool(_WorkspaceToolBase):
    name = "read_file"
    description = "Read a text file from the sandboxed workspace."
    risk_level = RiskLevel.SAFE
    required_capability = CAPABILITY_FILE_READ

    def __init__(
        self,
        workspace_root: str | Path | None = None,
        *,
        max_bytes: int = DEFAULT_MAX_READ_BYTES,
    ) -> None:
        self._max_bytes = _validate_positive_bound(max_bytes, name="max_bytes")
        super().__init__(workspace_root)

    async def execute(self, inputs: dict) -> dict:
        try:
            path = _extract_path(inputs)
            workspace = self._require_workspace()
            output = workspace.read_text(path, max_bytes=self._max_bytes)
            return {"success": True, "output": output, "error": None}
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - tool boundary returns typed sanitized failure
            return _format_tool_error(exc)


class WriteFileTool(_WorkspaceToolBase):
    name = "write_file"
    description = "Write a text file into the sandboxed workspace."
    risk_level = RiskLevel.GUARDED
    required_capability = CAPABILITY_FILE_WRITE

    def __init__(
        self,
        workspace_root: str | Path | None = None,
        *,
        max_bytes: int = DEFAULT_MAX_WRITE_BYTES,
    ) -> None:
        self._max_bytes = _validate_positive_bound(max_bytes, name="max_bytes")
        super().__init__(workspace_root)

    async def execute(self, inputs: dict) -> dict:
        try:
            path = _extract_path(inputs)
            content = inputs.get("content", "")
            if not isinstance(content, str):
                raise FilesystemBoundaryError("content must be a string")
            overwrite = inputs["overwrite"] if "overwrite" in inputs else True
            if not isinstance(overwrite, bool):
                raise FilesystemBoundaryError("overwrite must be a boolean")
            workspace = self._require_workspace()
            workspace.write_text(
                path,
                content,
                max_bytes=self._max_bytes,
                overwrite=overwrite,
            )
            display_path = _relative_display_path(path)
            return {"success": True, "output": f"Wrote {display_path}", "error": None}
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - tool boundary returns typed sanitized failure
            return _format_tool_error(exc)


class ListDirTool(_WorkspaceToolBase):
    name = "list_dir"
    description = "List directory contents in the sandboxed workspace."
    risk_level = RiskLevel.SAFE
    required_capability = CAPABILITY_FILE_LIST

    def __init__(
        self,
        workspace_root: str | Path | None = None,
        *,
        max_entries: int = DEFAULT_MAX_LIST_ENTRIES,
    ) -> None:
        self._max_entries = _validate_positive_bound(max_entries, name="max_entries")
        super().__init__(workspace_root)

    async def execute(self, inputs: dict) -> dict:
        try:
            path = _extract_path(inputs, allow_empty_as_root=True)
            workspace = self._require_workspace()
            items = workspace.list_names(path, max_entries=self._max_entries)
            return {"success": True, "output": "\n".join(items), "error": None}
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - tool boundary returns typed sanitized failure
            return _format_tool_error(exc)


def reconcile_staged_publications(
    workspace_root: str | Path,
    relative_path: str,
    *,
    expected_sha256: str | None = None,
    staging_name: str | None = None,
    cleanup_uncommitted: bool = False,
) -> dict[str, object]:
    """Canonical post-restart reconciliation entry point for unknown publish outcomes.

    Guarantees durable content-addressed filesystem reconciliation only; canonical
    ``AssetVersion`` / ``Passport`` identity remains owned by the provenance layer.
    """
    resolved = resolve_configured_workspace_root(workspace_root)
    return WorkspaceFilesystem(resolved).reconcile_staged_publication(
        relative_path,
        expected_sha256=expected_sha256,
        staging_name=staging_name,
        cleanup_uncommitted=cleanup_uncommitted,
    )
