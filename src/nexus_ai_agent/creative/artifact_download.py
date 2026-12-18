"""Authorize a studio artifact download: passport first, bytes second.

The gate returns a verified path, or raises :class:`DownloadRefused` with an
HTTP status that the route can return as-is:

* ``422`` — the requested path is not a well-formed artifact path.
* ``403`` — traversal, a symlink on the path, or a path outside the workspace.
* ``404`` — no artifact at that path.
* ``409`` — the artifact exists but its passport is missing, invalid, not
  ``PASS``, sealed for a different file, or does not match the bytes on disk.

Nothing is read or streamed until every check has passed. The passport check
re-hashes the artifact on disk, so a byte changed after the render is refused.
Two passport dialects are accepted: the legacy version 1/2 storyboard passport
(MP4 only) and the version 3 typed artifact passport, whose sealed
``(artifact_kind, suffix, content type)`` pair must match the file on disk.

Descriptor lifetime is leak-proof by construction: the authorization hands
the verified descriptor to :class:`AuthorizedDownload`, which owns it through
an :class:`_FdLease` closed exactly once — explicitly (``close()``/context
manager), at stream exhaustion, or by ``weakref.finalize`` when an authorized
download or its stream is dropped without ever being iterated. A generator
body never runs before its first ``next()``, so the streaming helper is a
plain function returning a custom iterator, never a ``yield`` in disguise.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import weakref
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from nexus_ai_agent.creative.artifact_passport import (
    ARTIFACT_SUFFIXES,
    PASSPORT_SUFFIX,
    PassportError,
    verify_artifact_passport,
)
from nexus_ai_agent.creative.materializer import MaterializationError, refuse_symlink_chain

#: The closed set of downloadable artifact suffixes.  The *authority* is the
#: sealed passport (kind, suffix, content type); this is the syntactic gate that
#: keeps a request for anything else out before the filesystem is touched.  A
#: legacy (version 1/2) passport still authorizes MP4 only — see
#: :func:`authorize_artifact_download`.
_ARTIFACT_PATH = re.compile(
    r"^[A-Za-z0-9_][A-Za-z0-9_./-]{0,255}(?:" + "|".join(map(re.escape, ARTIFACT_SUFFIXES)) + r")$"
)
MAX_REL_PATH_CHARS = 256


#: Measured artifact ``(kind, operation)`` → download name stem.  The name is
#: derived from the *result*, never a constant: an audio job must not be served
#: as ``storyboard.mp4``.
ARTIFACT_STEMS: dict[tuple[str, str], str] = {
    ("audio", "audio.normalize_loudness"): "normalized",
    ("audio", "audio.remove_noise"): "denoised",
    ("document", "audio.detect_beats"): "beats",
    ("document", "delivery.export_otio"): "timeline",
    ("document", "caption.transcribe"): "captions",
    ("video", "timeline.trim"): "storyboard",
}

#: Verified artifact suffix → (content type, artifact kind).  The type follows the
#: bytes that were actually authorized, so a ``.wav`` engine output is not labelled
#: ``audio/flac`` and a contradiction between the result's kind and the file on disk
#: fails closed instead of guessing.
SUFFIX_MEDIA: dict[str, tuple[str, str]] = {
    ".flac": ("audio/flac", "audio"),
    ".wav": ("audio/wav", "audio"),
    ".mp4": ("video/mp4", "video"),
    ".json": ("application/json", "document"),
    ".otio": ("application/vnd.otio+json", "document"),
    ".srt": ("application/x-subrip", "document"),
}

#: The pre-``artifact_kind`` storyboard render: its queue-owned verification block
#: records this job type, and its historical download name is preserved.
LEGACY_STORYBOARD_JOB_TYPE = "storyboard_render"
LEGACY_STORYBOARD_MEDIA = ("video/mp4", "storyboard.mp4")
DEFAULT_ARTIFACT_MEDIA = ("application/octet-stream", "artifact.bin")


def is_legacy_storyboard_render(result: Mapping[str, object]) -> bool:
    """Whether *result* is a verified storyboard render that predates ``artifact_kind``."""
    verification = result.get("artifact_verification")
    if not isinstance(verification, Mapping):
        return False
    return (
        verification.get("status") == "verified"
        and verification.get("job_type") == LEGACY_STORYBOARD_JOB_TYPE
    )


def artifact_media_for(result: Mapping[str, object], rel_path: str) -> tuple[str, str]:
    """The download's content type and file name for one measured result.

    Both come from server-recorded facts only: the result's ``artifact_kind`` /
    ``operation`` (written by the worker) and the authorized artifact path.  A
    missing, unknown or self-contradictory pair yields ``application/octet-stream``
    so an unrecognised contract is never presented as a playable file.  This is the
    download contract's own rule, so it lives beside the gate rather than in the
    HTTP layer.
    """
    kind = str(result.get("artifact_kind") or "")
    operation = str(result.get("operation") or "")
    suffix = PurePosixPath(rel_path).suffix.lower()
    if kind and operation:
        stem = ARTIFACT_STEMS.get((kind, operation))
        media = SUFFIX_MEDIA.get(suffix)
        if stem is not None and media is not None and media[1] == kind:
            return (media[0], f"{stem}{suffix}")
        return DEFAULT_ARTIFACT_MEDIA
    if not kind and suffix == ".mp4" and is_legacy_storyboard_render(result):
        return LEGACY_STORYBOARD_MEDIA
    return DEFAULT_ARTIFACT_MEDIA


def passport_path_for(artifact_path: Path) -> Path:
    """The passport of ``artifact_path``: the artifact's stem plus the suffix.

    ``storyboard.mp4`` -> ``storyboard.passport.json`` (the legacy layout, byte
    for byte), ``normalized.flac`` -> ``normalized.passport.json``.  The old
    implementation stripped a hard-coded ``.mp4``, so every non-MP4 artifact
    looked for ``normalized..passport.json`` and could never be authorized.
    """
    suffix = artifact_path.suffix
    stem = artifact_path.name[: -len(suffix)] if suffix else artifact_path.name
    return artifact_path.parent / f"{stem}{PASSPORT_SUFFIX}"


class DownloadRefused(Exception):
    """A typed refusal with the HTTP status the route should answer with."""

    def __init__(self, status_code: int, reason: str) -> None:
        super().__init__(f"{status_code} {reason}")
        self.status_code = status_code
        self.reason = reason


def _close_fd_box(box: list[int | None]) -> None:
    """Close the descriptor parked in ``box`` exactly once (finalize target)."""
    fd = box[0]
    box[0] = None
    if fd is not None:
        try:
            os.close(fd)
        except OSError:  # pragma: no cover - an already-closed fd stays closed
            pass


class _FdLease:
    """Atomic ownership of one open descriptor; closed exactly once.

    ``close()`` is idempotent and race-free: the descriptor number is lifted
    out of the box before :func:`os.close` runs, so no fd can ever be closed
    twice. A ``weakref.finalize`` guard closes the descriptor even when the
    owner is simply dropped on the floor without any explicit ``close()``.
    """

    __slots__ = ("_box", "_finalizer", "__weakref__")

    def __init__(self, fd: int) -> None:
        self._box: list[int | None] = [fd]
        self._finalizer = weakref.finalize(self, _close_fd_box, self._box)

    @property
    def fd(self) -> int | None:
        """The owned descriptor, or ``None`` once it has been closed."""
        return self._box[0]

    def close(self) -> None:
        """Close the descriptor (idempotent; safe to call from anywhere)."""
        self._finalizer()


@dataclass(frozen=True)
class AuthorizedDownload:
    path: Path
    size_bytes: int
    sha256: str
    #: The lease of the verified, rewound descriptor the HTTP stream MUST
    #: read from: the exact inode whose bytes were hashed during
    #: authorization. ``None`` only for hand-built objects (tests); the
    #: streaming helper then — and only then — falls back to a single
    #: ``O_NOFOLLOW`` open of ``path``.
    _lease: _FdLease | None = field(default=None, compare=False, repr=False)

    @property
    def fd(self) -> int | None:
        """The verified descriptor (``None`` once closed, or never opened)."""
        return None if self._lease is None else self._lease.fd

    def close(self) -> None:
        """Release the verified descriptor (idempotent)."""
        if self._lease is not None:
            self._lease.close()

    def __enter__(self) -> AuthorizedDownload:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _open_readonly_no_follow(path: Path) -> int:
    """Open a regular file once, never following a final symlink."""
    return os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))


class _AuthorizedChunkIterator:
    """The byte stream of one verified descriptor, closed exactly once.

    Reading stops (and the descriptor closes) at EOF or on any read error;
    dropping the iterator without ever iterating it also closes the
    descriptor, via the lease's ``weakref.finalize`` guard. This is a plain
    iterator class — NOT a generator — precisely so that ownership is taken
    at construction time, before the first ``next()``.
    """

    def __init__(self, lease: _FdLease) -> None:
        self._lease = lease
        self._finalizer = weakref.finalize(self, lease.close)

    def __iter__(self) -> _AuthorizedChunkIterator:
        return self

    def __next__(self) -> bytes:
        fd = self._lease.fd
        if fd is None:
            raise StopIteration
        try:
            chunk = os.read(fd, STREAM_CHUNK_BYTES)
        except OSError:
            self.close()
            raise
        if not chunk:
            self.close()
            raise StopIteration
        return chunk

    def close(self) -> None:
        """Release the descriptor (idempotent)."""
        self._lease.close()

    def __enter__(self) -> _AuthorizedChunkIterator:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _syntactically_valid(rel_path: object) -> str:
    if not isinstance(rel_path, str) or len(rel_path) > MAX_REL_PATH_CHARS:
        raise DownloadRefused(422, "malformed_path")
    if rel_path.startswith("/") or "\\" in rel_path or "\x00" in rel_path:
        raise DownloadRefused(422, "malformed_path")
    if not _ARTIFACT_PATH.fullmatch(rel_path):
        raise DownloadRefused(422, "malformed_path")
    return rel_path


def authorize_artifact_download(
    workspace_root: Path,
    rel_path: str,
    signing_key: str | bytes,
) -> AuthorizedDownload:
    """Return the verified artifact, or raise :class:`DownloadRefused`."""
    rel = _syntactically_valid(rel_path)
    if ".." in rel.split("/"):
        raise DownloadRefused(403, "path_traversal")
    root = Path(workspace_root).resolve()
    joined = root / rel
    # ``rel`` has already been proven relative, separator-free and free of ``..``,
    # so ``root / rel`` cannot escape ``root``: this guard is defence in depth
    # against a future edit of ``_syntactically_valid`` and is unreachable today.
    if not joined.is_relative_to(root):  # pragma: no cover - structurally unreachable
        raise DownloadRefused(403, "path_outside_workspace")
    try:
        refuse_symlink_chain(root, joined)
    except MaterializationError as exc:
        raise DownloadRefused(403, exc.reason) from exc
    resolved = joined.resolve()
    if not resolved.is_relative_to(root):
        raise DownloadRefused(403, "path_outside_workspace")

    try:
        st = os.lstat(resolved)
    except FileNotFoundError:
        raise DownloadRefused(404, "artifact_not_found") from None
    # ``refuse_symlink_chain`` already refused every symlink component (including
    # the artifact itself), so ``resolved`` can only be a regular file, a directory
    # or a special file here; anything but a regular file is reported as missing.
    if not stat.S_ISREG(st.st_mode):
        raise DownloadRefused(404, "artifact_not_found")

    passport_path = passport_path_for(resolved)
    if not passport_path.exists():
        raise DownloadRefused(409, "passport_missing")

    # Open the artifact EXACTLY ONCE. Every check below — regular file, inode
    # continuity against the stat above, and the SHA-256 inside the passport
    # verification — runs against this same descriptor, and the HTTP stream is
    # served FROM it: the bytes that were verified are the bytes that are
    # streamed (BytesVerified == BytesStreamed). The path is never opened a
    # second time, so no symlink swap or in-place edit can slip between the
    # verification and the response body.
    try:
        mp4_fd = _open_readonly_no_follow(resolved)
    except OSError:
        raise DownloadRefused(404, "artifact_not_found") from None
    try:
        opened = os.fstat(mp4_fd)
        if not stat.S_ISREG(opened.st_mode):
            raise DownloadRefused(404, "artifact_not_found")
        if (opened.st_ino, opened.st_dev) != (st.st_ino, st.st_dev):
            # The path resolved to a different inode between the stat and the
            # single open: treat it as the artifact having changed under us.
            raise DownloadRefused(409, "artifact_changed")
        try:
            check = verify_artifact_passport(passport_path, resolved, signing_key, mp4_fd=mp4_fd)
        except PassportError as exc:
            raise DownloadRefused(409, f"passport_{exc.reason}") from exc
        version = check.passport.get("passport_version")
        if version == 3:
            # The typed passport already proved its (kind, suffix, content type)
            # pair; the artifact on disk must be the very suffix it sealed.
            if resolved.suffix != check.passport.get("output_suffix"):
                raise DownloadRefused(409, "passport_artifact_contract")
        elif resolved.suffix != ".mp4":
            # A legacy storyboard passport speaks for MP4 and nothing else.
            raise DownloadRefused(409, "passport_artifact_contract")
        if check.passport.get("output_rel_path") != str(resolved.relative_to(root)):
            raise DownloadRefused(409, "passport_for_other_artifact")
        if int(check.passport["output_size_bytes"]) != opened.st_size:
            raise DownloadRefused(409, "artifact_changed")
        # Rewind the VERIFIED descriptor so the stream starts at byte zero of
        # exactly the inode that was hashed.
        os.lseek(mp4_fd, 0, os.SEEK_SET)
        return AuthorizedDownload(
            path=resolved,
            size_bytes=int(check.passport["output_size_bytes"]),
            sha256=str(check.passport["output_sha256"]),
            _lease=_FdLease(mp4_fd),
        )
    except BaseException:
        os.close(mp4_fd)
        raise


#: Streaming chunk size: the response never holds more than this in memory.
STREAM_CHUNK_BYTES = 64 * 1024


def artifact_rel_path_for_job(row: Mapping[str, object] | None, project_id: str) -> str:
    """Return the relative artifact path a job produced, for the authorized project only.

    A job that is missing, belongs to another project or has no artifact gets
    the same ``404`` so the response never reveals another project's job. A
    job that exists in this project but has not produced an artifact yet is a
    ``409``: the state is real, the bytes are not available.
    """
    if row is None:
        raise DownloadRefused(404, "job_not_found")
    input_data = row.get("input_data")
    if not isinstance(input_data, Mapping) or input_data.get("project_id") != project_id:
        raise DownloadRefused(404, "job_not_found")
    result = row.get("result")
    rel = result.get("output_rel_path") if isinstance(result, Mapping) else None
    if not isinstance(rel, str) or not rel:
        raise DownloadRefused(409, "artifact_not_ready")
    return rel


def iter_authorized_chunks(
    source: AuthorizedDownload | Path | int,
) -> _AuthorizedChunkIterator:
    """Return the byte stream of an already-authorized file.

    This is a plain function — deliberately NOT a generator: a generator body
    (and its ``finally``) never runs before the first ``next()``, so a stream
    that is built and then dropped uniterated would leak its descriptor.
    Ownership of the descriptor is taken AT CALL TIME inside the returned
    :class:`_AuthorizedChunkIterator`, whose lease closes it at EOF, on any
    read error, on ``close()`` — or via ``weakref.finalize`` when the stream
    is dropped without ever being iterated.

    ``source`` is the :class:`AuthorizedDownload` itself (preferred): the
    chunks come from the exact descriptor that was verified — the same inode,
    the same bytes, never a second path-based open. An already-open descriptor
    (``int``) is streamed the same way; a bare path is opened once with
    ``O_NOFOLLOW`` for legacy callers.
    """
    if isinstance(source, AuthorizedDownload):
        lease = (
            source._lease
            if source._lease is not None
            else _FdLease(_open_readonly_no_follow(source.path))
        )
    elif isinstance(source, Path):
        lease = _FdLease(_open_readonly_no_follow(source))
    else:
        lease = _FdLease(source)
    return _AuthorizedChunkIterator(lease)


#: Defensible ceiling on the bytes one inline verification pass will read.
#: Artifacts are produced from sources bounded by ``MediaLimits.max_file_bytes``
#: (256 MiB); 1 GiB leaves headroom for lossless re-encodes while bounding the
#: hashing work a planted or corrupted object can demand before it is refused.
DEFAULT_MAX_VERIFY_BYTES: int = 1 << 30


def authorize_verified_descriptor(
    path: Path | str,
    *,
    workspace_root: Path | str,
    expected_sha256: str,
    expected_size_bytes: int | None = None,
    max_verify_bytes: int | None = None,
) -> AuthorizedDownload:
    """Authorize an artifact whose trust authority is a sealed passport elsewhere.

    The canonical storyboard/queue family seals a ``passport.json`` sidecar next
    to the artifact, which is why :func:`authorize_artifact_download` can read it
    from disk. The real-media vertical slice seals its passport into SQLite and
    keeps only the digest in the row, so the sidecar lookup cannot apply. This
    function keeps every delivery mechanic identical — syntactic validation,
    symlink-chain refusal, workspace containment, one ``O_NOFOLLOW`` open, inode
    continuity against the stat, and a digest recomputed from the descriptor that
    is then handed to the stream — and takes the expected digest as an argument
    instead of reading it from a sidecar.

    It is the same authority, not a second one: the caller must already hold a
    sealed, independently verified passport for this exact digest, and this
    function re-proves the bytes on disk still match it. Bytes verified are the
    bytes streamed.

    ``expected_size_bytes`` (the size the sealed passport binds) and
    ``max_verify_bytes`` are enforced from the ``fstat`` of the opened
    descriptor **before** any hashing: a size mismatch is refused as
    ``artifact_changed`` and an oversized object as ``artifact_too_large``,
    so an unbounded amount of hash work can never be demanded by the state of
    the file on disk.
    """
    if not isinstance(expected_sha256, str) or len(expected_sha256) != 64:
        raise DownloadRefused(409, "passport_digest_malformed")
    if expected_size_bytes is not None and (
        not isinstance(expected_size_bytes, int) or expected_size_bytes < 0
    ):
        raise DownloadRefused(409, "passport_digest_malformed")
    if max_verify_bytes is not None and (
        not isinstance(max_verify_bytes, int) or max_verify_bytes <= 0
    ):
        raise DownloadRefused(409, "passport_digest_malformed")
    name = Path(path).name
    if not name or len(name) > MAX_REL_PATH_CHARS or "\x00" in name or "\\" in name:
        raise DownloadRefused(422, "malformed_path")
    rel = name
    root = Path(workspace_root).resolve()
    candidate = Path(path)
    joined = candidate if candidate.is_absolute() else root / rel
    if not joined.is_relative_to(root):
        raise DownloadRefused(403, "path_outside_workspace")
    try:
        refuse_symlink_chain(root, joined)
    except MaterializationError as exc:
        raise DownloadRefused(403, exc.reason) from exc
    resolved = joined.resolve()
    if not resolved.is_relative_to(root):
        raise DownloadRefused(403, "path_outside_workspace")
    try:
        st = os.lstat(resolved)
    except FileNotFoundError:
        raise DownloadRefused(404, "artifact_not_found") from None
    if not stat.S_ISREG(st.st_mode):
        raise DownloadRefused(404, "artifact_not_found")

    try:
        fd = _open_readonly_no_follow(resolved)
    except OSError:
        raise DownloadRefused(404, "artifact_not_found") from None
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise DownloadRefused(404, "artifact_not_found")
        if (opened.st_ino, opened.st_dev) != (st.st_ino, st.st_dev):
            raise DownloadRefused(409, "artifact_changed")
        if max_verify_bytes is not None and int(opened.st_size) > max_verify_bytes:
            # Enforced before any hashing: the refusal costs O(1), never O(n).
            raise DownloadRefused(413, "artifact_too_large")
        if expected_size_bytes is not None and int(opened.st_size) != expected_size_bytes:
            raise DownloadRefused(409, "artifact_changed")
        digest = hashlib.sha256()
        while True:
            chunk = os.read(fd, STREAM_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
        actual = digest.hexdigest()
        if actual != expected_sha256:
            raise DownloadRefused(409, "artifact_digest_mismatch")
        os.lseek(fd, 0, os.SEEK_SET)
        return AuthorizedDownload(
            path=resolved,
            size_bytes=int(opened.st_size),
            sha256=actual,
            _lease=_FdLease(fd),
        )
    except BaseException:
        os.close(fd)
        raise


__all__ = [
    "STREAM_CHUNK_BYTES",
    "AuthorizedDownload",
    "DownloadRefused",
    "artifact_rel_path_for_job",
    "authorize_artifact_download",
    "authorize_verified_descriptor",
    "iter_authorized_chunks",
]
