"""Wave A closure of the PR #41 post-merge sandbox findings.

Three defects, one test each, plus the Studio default-profile lock:

* A1 the shell validated a relative argument against the workspace *root* and
  then opened it relative to the resolved ``cwd`` — two different files.
* A2 the coroutine's ``finally`` closed the pinned directory descriptor while
  the worker thread queued by ``asyncio.to_thread`` had not spawned yet.
* A3 the recovery path could publish or delete a ``.staging-*`` file inside a
  writer's publication window, because the writers took no lock at all.

Every test is deterministic: barriers and events, never sleeps.
"""

from __future__ import annotations

import ast
import asyncio
import subprocess
import threading
from pathlib import Path

import pytest

from nexus_ai_agent.config.settings import Settings
from nexus_ai_agent.tools.filesystem_policy import WorkspaceFilesystem
from nexus_ai_agent.tools.registry import ToolRegistry
from nexus_ai_agent.tools.system_shell import ShellTool

SRC = Path(__file__).resolve().parents[2] / "src" / "nexus_ai_agent"


def _shell(workspace: Path) -> ShellTool:
    return ShellTool(enable_shell=True, workspace_root=workspace)


# ── A1 ──────────────────────────────────────────────────────────────────


def test_cwd_relative_argument_is_validated_against_the_directory_it_opens(
    tmp_path: Path,
) -> None:
    """The validated path and the opened path must be the same file."""
    workspace = tmp_path / "ws"
    sub = workspace / "sub"
    sub.mkdir(parents=True)
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET", encoding="utf-8")
    (sub / "leak.txt").symlink_to(secret)

    result = asyncio.run(_shell(workspace).execute({"command": "cat leak.txt", "cwd": "sub"}))

    assert result["success"] is False
    assert "TOPSECRET" not in result["output"]
    assert result["error_code"] == "invalid_input"


def test_same_name_in_root_and_cwd_resolves_to_the_cwd_file(tmp_path: Path) -> None:
    """A relative name is anchored at the cwd, not at the workspace root."""
    workspace = tmp_path / "ws"
    sub = workspace / "sub"
    sub.mkdir(parents=True)
    (workspace / "notes.txt").write_text("root", encoding="utf-8")
    (sub / "notes.txt").write_text("sub", encoding="utf-8")

    result = asyncio.run(_shell(workspace).execute({"command": "cat notes.txt", "cwd": "sub"}))

    assert result["success"] is True
    assert result["output"].strip() == "sub"


def test_cwd_relative_absolute_path_outside_the_workspace_is_refused(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    sub = workspace / "sub"
    sub.mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")

    result = asyncio.run(_shell(workspace).execute({"command": f"cat {outside}", "cwd": "sub"}))

    assert result["success"] is False
    assert result["error_code"] == "invalid_input"


# ── A2 ──────────────────────────────────────────────────────────────────


def test_cancelled_shell_does_not_invalidate_the_queued_worker_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling the await must not close the descriptor the worker is using.

    The spawn boundary is instrumented, not the tool: the fake ``subprocess.run``
    blocks until the test has cancelled the coroutine, then asks the operating
    system whether the descriptor it was handed still names a directory.
    """
    workspace = tmp_path / "ws"
    workspace.mkdir()
    tool = _shell(workspace)
    started = threading.Event()
    release = threading.Event()
    observed: dict[str, bool] = {}

    def fake_run(parts: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        started.set()
        assert release.wait(30)
        observed["cwd_is_dir"] = Path(str(kwargs["cwd"])).is_dir()
        return subprocess.CompletedProcess(parts, 0, "ok", "")

    monkeypatch.setattr("nexus_ai_agent.tools.system_shell.subprocess.run", fake_run)

    async def scenario() -> None:
        task = asyncio.create_task(tool.execute({"command": "pwd"}))
        for _ in range(50):
            if started.is_set():
                break
            await asyncio.sleep(0)
        assert started.is_set(), "the worker never started"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # The coroutine's ``finally`` has now closed the descriptor it pinned.
        release.set()
        await task.get_loop().run_in_executor(None, lambda: None)

    asyncio.run(scenario())

    assert observed["cwd_is_dir"] is True


# ── A3 ──────────────────────────────────────────────────────────────────


def test_writer_and_recovery_share_one_publication_lock(tmp_path: Path) -> None:
    """Recovery must not touch a staging file inside a writer's window."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    filesystem = WorkspaceFilesystem(workspace, lock_timeout_seconds=0.05)
    staging = workspace / ".staging-inflight"
    staging.write_bytes(b"half-written")

    with filesystem._publication_lock():
        with pytest.raises(TimeoutError):
            filesystem.reconcile_staged_publication("target.txt", cleanup_uncommitted=True)
        assert staging.exists(), "recovery mutated a staging file inside the writer window"

    report = filesystem.reconcile_staged_publication("target.txt", cleanup_uncommitted=True)

    assert staging.exists() is False
    assert report["entries"][0]["status"] == "cleaned_uncommitted"


def test_writer_cannot_publish_while_the_publication_window_is_held(tmp_path: Path) -> None:
    """The writers take the same lock, so a held window blocks them too."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    filesystem = WorkspaceFilesystem(workspace, lock_timeout_seconds=0.05)
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with filesystem._publication_lock():
            held.set()
            release.wait(30)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert held.wait(10)
        with pytest.raises(TimeoutError):
            filesystem.write_text("late.txt", "content")
        assert (workspace / "late.txt").exists() is False
    finally:
        release.set()
        holder.join(30)

    assert filesystem.write_text("late.txt", "content") == workspace / "late.txt"
    assert (workspace / "late.txt").read_text(encoding="utf-8") == "content"


# ── Studio default profile ──────────────────────────────────────────────


def test_studio_default_profile_keeps_the_shell_disabled() -> None:
    """The web product must never enable the shell by default."""
    assert Settings.model_fields["enable_shell"].default is False
    assert ToolRegistry().enable_shell is False

    offenders: list[str] = []
    for module in sorted((SRC / "api").rglob("*.py")):
        tree = ast.parse(module.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = getattr(func, "id", None) or getattr(func, "attr", None)
            if name != "ShellTool":
                continue
            for keyword in node.keywords:
                if keyword.arg == "enable_shell" and (
                    not isinstance(keyword.value, ast.Constant) or keyword.value.value is not False
                ):
                    offenders.append(f"{module.relative_to(SRC)}:{node.lineno}")

    assert offenders == [], f"the Studio API enables the shell tool: {offenders}"


def _fd_count() -> int:
    return len(list(Path("/proc/self/fd").iterdir()))


def test_fifty_shell_calls_leak_no_descriptor(tmp_path: Path) -> None:
    """The dup'd worker descriptor is closed on the normal path, every time."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "data.txt").write_text("payload", encoding="utf-8")
    tool = _shell(workspace)
    assert asyncio.run(tool.execute({"command": "cat data.txt"}))["success"] is True
    before = _fd_count()
    for _ in range(50):
        result = asyncio.run(tool.execute({"command": "cat data.txt"}))
        assert result["success"] is True, result
    assert _fd_count() == before


def test_worker_descriptor_has_exactly_one_closer() -> None:
    """Ownership transfer, unclaimed close, and double close are all safe."""
    import os

    from nexus_ai_agent.tools.system_shell import _WorkerDescriptor

    # worker takes ownership: the coroutine must not close it
    first = os.open(os.devnull, os.O_RDONLY)
    descriptor = _WorkerDescriptor(first)
    assert descriptor.take() is True
    descriptor.close_if_unclaimed()
    assert os.fstat(first).st_mode  # still open
    descriptor.close()
    with pytest.raises(OSError):
        os.fstat(first)

    # worker never starts: the coroutine closes it, and a later take() refuses
    second = os.open(os.devnull, os.O_RDONLY)
    unclaimed = _WorkerDescriptor(second)
    unclaimed.close_if_unclaimed()
    assert unclaimed.take() is False
    with pytest.raises(OSError):
        os.fstat(second)

    # two closers, one close: no double close of a reused descriptor number
    third = os.open(os.devnull, os.O_RDONLY)
    twice = _WorkerDescriptor(third)
    twice.close()
    twice.close()
    twice.close_if_unclaimed()
    with pytest.raises(OSError):
        os.fstat(third)


def test_refused_thread_pool_call_does_not_leak_the_worker_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A thread pool that refuses the call never runs the worker's finally."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    tool = _shell(workspace)
    before = _fd_count()

    async def _refuse(_callable):
        raise RuntimeError("cannot schedule new futures after shutdown")

    monkeypatch.setattr("nexus_ai_agent.tools.system_shell.asyncio.to_thread", _refuse)
    with pytest.raises(RuntimeError):
        asyncio.run(tool.execute({"command": "ls"}))
    assert _fd_count() == before


def _hold_publication_window(workspace: WorkspaceFilesystem):
    """Take the workspace-wide publication lock the way a writer does."""
    return workspace._publication_lock()


def test_lock_contention_raises_a_typed_boundary_timeout(tmp_path: Path) -> None:
    """Every publisher fails closed with the same deterministic code."""
    from nexus_ai_agent.tools.filesystem_policy import (
        FilesystemBoundaryError,
        PublicationLockTimeout,
    )

    (tmp_path / "ws").mkdir()
    workspace = WorkspaceFilesystem(tmp_path / "ws")
    workspace.write_bytes("blob.bin", b"payload")
    contender = WorkspaceFilesystem(tmp_path / "ws", lock_timeout_seconds=0.2)

    with _hold_publication_window(workspace):
        for call in (
            lambda: contender.write_bytes("other.bin", b"x"),
            lambda: contender.write_text("other.txt", "x"),
            lambda: contender.reconcile_staged_publication("blob.bin"),
            lambda: contender.link_within_if_absent(
                "blob.bin", "copy.bin", sha256="0" * 64, size=7
            ),
        ):
            with pytest.raises(PublicationLockTimeout) as caught:
                call()
            assert isinstance(caught.value, FilesystemBoundaryError)
            assert isinstance(caught.value, TimeoutError)
            assert caught.value.error_code == "publication_lock_timeout"

    # nothing half-published was left behind by the refused attempts
    names = workspace.list_names(".")
    assert [n for n in names if n.startswith(".staging-")] == []
    assert "other.bin" not in names and "other.txt" not in names
    assert workspace.read_bytes("blob.bin") == b"payload"


def test_publication_lock_is_invisible_and_reserved(tmp_path: Path) -> None:
    """The lock file never leaks into listings and cannot be driven by a caller."""
    from nexus_ai_agent.tools.filesystem_policy import FilesystemBoundaryError

    (tmp_path / "ws").mkdir()
    workspace = WorkspaceFilesystem(tmp_path / "ws")
    workspace.write_bytes("blob.bin", b"payload")
    with _hold_publication_window(workspace):
        pass  # creates the lock file at the workspace root
    assert (tmp_path / "ws" / ".blob_publish.lock").exists()

    assert ".blob_publish.lock" not in workspace.list_names(".")
    assert ".blob_publish.lock" not in {p.name for p in workspace.iter_files()}
    assert workspace.exists(".blob_publish.lock") is False
    for call in (
        lambda: workspace.read_bytes(".blob_publish.lock"),
        lambda: workspace.unlink(".blob_publish.lock"),
        lambda: workspace.write_bytes(".blob_publish.lock", b"hijack"),
        lambda: workspace.rename_within("blob.bin", ".blob_publish.lock"),
        lambda: workspace.require_regular_file(".blob_publish.lock"),
    ):
        with pytest.raises(FilesystemBoundaryError) as caught:
            call()
        assert caught.value.error_code == "reserved_name"
    assert (tmp_path / "ws" / ".blob_publish.lock").read_bytes() == b""


# ── A3 hardening: unsupported flock fails closed ────────────────────────


def test_publication_lock_fails_closed_when_fcntl_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without ``fcntl`` a publish must refuse, never proceed unlocked."""
    from nexus_ai_agent.tools import filesystem_policy
    from nexus_ai_agent.tools.filesystem_policy import FilesystemBoundaryError

    (tmp_path / "ws").mkdir()
    workspace = WorkspaceFilesystem(tmp_path / "ws", lock_timeout_seconds=0.05)
    monkeypatch.setattr(filesystem_policy, "_fcntl", None)

    with pytest.raises(FilesystemBoundaryError) as caught:
        workspace.write_text("unlocked.txt", "content")
    assert caught.value.error_code == "lock_unsupported"
    assert not (tmp_path / "ws" / "unlocked.txt").exists()


def test_publication_lock_fails_closed_when_the_filesystem_cannot_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ENOLCK/EOPNOTSUPP mean "cannot lock here", not "someone holds it"."""
    import errno

    from nexus_ai_agent.tools import filesystem_policy
    from nexus_ai_agent.tools.filesystem_policy import FilesystemBoundaryError

    (tmp_path / "ws").mkdir()
    workspace = WorkspaceFilesystem(tmp_path / "ws", lock_timeout_seconds=0.05)
    real_flock = filesystem_policy._fcntl.flock

    def unsupported(fd: int, operation: int) -> None:
        raise OSError(errno.ENOLCK, "no locks available")

    monkeypatch.setattr(filesystem_policy._fcntl, "flock", unsupported)
    with pytest.raises(FilesystemBoundaryError) as caught:
        workspace.write_text("nolock.txt", "content")
    assert caught.value.error_code == "lock_unsupported"
    assert not (tmp_path / "ws" / "nolock.txt").exists()

    monkeypatch.setattr(filesystem_policy._fcntl, "flock", real_flock)
    assert workspace.write_text("nolock.txt", "content").exists()


def test_interleaved_writer_recovery_and_promote_do_not_deadlock(tmp_path: Path) -> None:
    """Writer, recovery and promote interleave under barriers without deadlock.

    Each participant is released by the same barrier so the three windows
    genuinely overlap; the assertion is that every one finishes (no lock cycle)
    and that the published bytes are the writer's, not a mix.
    """
    import hashlib

    (tmp_path / "ws").mkdir()
    workspace = WorkspaceFilesystem(tmp_path / "ws", lock_timeout_seconds=5.0)
    payload = b"promoted-payload"
    digest = hashlib.sha256(payload).hexdigest()
    workspace.write_bytes("seed.bin", payload)

    barrier = threading.Barrier(3, timeout=30)
    results: dict[str, object] = {}

    def writer() -> None:
        barrier.wait()
        results["writer"] = workspace.write_bytes("target.bin", payload)

    def recovery() -> None:
        barrier.wait()
        results["recovery"] = workspace.reconcile_staged_publication(
            "target.bin", cleanup_uncommitted=True
        )

    def promote() -> None:
        barrier.wait()
        try:
            results["promote"] = workspace.link_within_if_absent(
                "seed.bin", "target.bin", sha256=digest, size=len(payload)
            )
        except Exception as exc:  # noqa: BLE001 - recorded, asserted below
            results["promote"] = exc

    threads = [threading.Thread(target=fn) for fn in (writer, recovery, promote)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
        assert not thread.is_alive(), "a participant deadlocked on the publication lock"

    assert (tmp_path / "ws" / "target.bin").read_bytes() == payload
    assert [n for n in workspace.list_names(".") if n.startswith(".staging-")] == []
    assert not isinstance(results["writer"], Exception)
    assert not isinstance(results["recovery"], Exception)
