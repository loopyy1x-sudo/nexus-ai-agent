"""Studio render submission — the authenticated HTTP lane into the canonical chain.

The read half of the Studio API (``GET …/jobs/{job_id}/state``) could observe a
job but nothing on the HTTP surface could *create* one: every producer was a
Telegram handler or a CLI. This module is the missing half, and it adds no new
authority of its own:

    signed Studio envelope (HMAC over the raw body)
      + bearer/HttpOnly-session principal  (the deployment dashboard token)
      -> project scope policy              (``NEXUS_STUDIO_PROJECT_IDS``)
      -> typed submission                   (``StudioRenderSubmission``, extra=forbid)
      -> the EXISTING trust translation     (``nagar.creative.build_creative_payload``)
      -> the EXISTING durable queue         (``JobQueuePort.enqueue``)
      -> ``creative_render`` worker: CommandBus -> AttemptStaging -> real media ->
         independent verifier -> fenced publish -> ``register_verified_asset_version``

Three rules keep it honest:

1. **One trust translation.** The payload is built by
   :func:`nexus_ai_agent.nagar.creative.handoff.build_creative_payload` — the same
   function the cognition handoff uses — so the surface cannot drift into a second
   interpretation of "what an admitted job looks like". It validates the trim
   window, derives the idempotency key and mints the canonical intent.
2. **No canonical identity, no job.** Principal and channel binding are
   composition-root facts (deployment configuration), never request fields. When
   they are not configured the service refuses with
   :class:`StudioSubmissionRefused` instead of enqueueing a row the worker's
   authorizer would have to trust blindly.
3. **The worker owns execution.** Nothing here dispatches a command, renders a
   frame or verifies a byte; the returned ``job_id`` is a durable row id from the
   one queue, so the read route observes the same row the worker drains.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from nexus_ai_agent.creative.studio.models import ActorIdentity
from nexus_ai_agent.jobs.creative_passport import CreativeRequestConflictError
from nexus_ai_agent.nagar.creative.handoff import (
    AUDIO_BEATS_SURFACE_OPERATION,
    AUDIO_DENOISE_SURFACE_OPERATION,
    AUDIO_LOCKED_PROFILES,
    AUDIO_NORMALIZE_SURFACE_OPERATION,
    CREATIVE_RENDER_JOB_TYPE,
    DEFAULT_DENOISE_STRENGTH,
    TRIM_OPERATION,
    TRIM_SURFACE_OPERATION,
    AudioBeatsProposal,
    AudioDenoiseProposal,
    AudioNormalizeProposal,
    CanonicalHandoffFacts,
    build_creative_payload,
    derive_intent_idempotency_key,
    normalize_intent,
)

__all__ = [
    "StudioCanonicalFacts",
    "confirmation_digest_for",
    "StudioRenderSubmission",
    "StudioRenderSubmissionService",
    "StudioSubmissionRefused",
    "resolve_studio_facts_from_env",
]

#: The operations this lane can admit. Widening it means widening
#: ``build_creative_payload`` first — never a second code path here.
SUBMISSION_OPERATION: Literal["trim"] = "trim"
AudioOperation = Literal["beats", "normalize", "denoise"]


class StudioSubmissionRefused(ValueError):
    """A typed, caller-facing refusal *before* anything is enqueued.

    ``reason`` is a stable code (it becomes the HTTP detail): ``invalid_request``
    (the submission is malformed), ``identity_unavailable`` (the deployment did
    not configure canonical facts), ``refused`` (the canonical handoff refused).
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}".strip(": "))
        self.reason = reason
        self.detail = detail


class StudioRenderSubmission(BaseModel):
    """One authenticated render request (a *request*, never an authorization).

    ``trim`` keeps its historical shape.  The audio operations add typed
    parameters only — the *confirmation* of a Level C normalization is not a
    boolean the caller can assert on its own: ``confirmed`` must be ``true``
    **and** ``confirmation_digest`` must equal
    :func:`confirmation_digest_for` over this exact project, source digest,
    profile and resolved targets.  A mismatch is a 400 before any enqueue.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    operation: Literal["trim", "beats", "normalize", "denoise"] = SUBMISSION_OPERATION
    in_point_us: int | None = Field(default=None, ge=0)
    out_point_us: int | None = Field(default=None, gt=0)
    workspace_dir: str = Field(min_length=1, max_length=4096)
    input_path: str = Field(min_length=1, max_length=4096)
    media_duration_us: int = Field(ge=0)
    input_sha256: str | None = Field(default=None, min_length=64, max_length=71)
    lang: str = Field(default="en", min_length=2, max_length=16)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=256)

    # Audio-only parameters.  Each operation rejects the ones it does not own.
    profile: Literal["nagar_streaming_preset", "ebu_r128_broadcast", "custom"] | None = None
    target_lufs: float | None = None
    true_peak_db: float | None = None
    target_lra_lu: float | None = None
    strength: float | None = Field(default=None, ge=0.0, le=1.0)
    preserve_speech: bool = True
    confirmed: bool = False
    confirmation_digest: str | None = Field(default=None, min_length=64, max_length=71)

    @model_validator(mode="after")
    def _operation_shape(self) -> StudioRenderSubmission:
        targets = (self.target_lufs, self.true_peak_db, self.target_lra_lu)
        if self.operation == "trim":
            if self.in_point_us is None or self.out_point_us is None:
                raise ValueError("trim requires in_point_us and out_point_us")
            if self.profile is not None or any(v is not None for v in targets):
                raise ValueError("trim does not take audio targets")
            if self.strength is not None or self.confirmed or self.confirmation_digest:
                raise ValueError("trim does not take audio confirmation fields")
            return self
        if self.in_point_us is not None or self.out_point_us is not None:
            raise ValueError("audio operations do not take trim points")
        if self.input_sha256 is None:
            raise ValueError("audio operations require input_sha256 (the admitted bytes)")
        if self.operation == "beats":
            if self.profile is not None or any(v is not None for v in targets):
                raise ValueError("beats does not take loudness targets")
            if self.strength is not None or self.confirmed or self.confirmation_digest:
                raise ValueError("beats does not take audio confirmation fields")
            return self
        if self.operation == "denoise":
            if self.profile is not None or any(v is not None for v in targets):
                raise ValueError("denoise does not take loudness targets")
            if self.confirmed or self.confirmation_digest:
                raise ValueError("denoise is Level B; it takes no confirmation")
            return self
        if self.profile is None:
            raise ValueError("normalize requires a profile")
        if not self.confirmed:
            raise ValueError("normalize requires confirmed=true (Level C never auto-confirms)")
        if not self.confirmation_digest:
            raise ValueError("normalize requires confirmation_digest")
        if self.strength is not None:
            raise ValueError("normalize does not take a denoise strength")
        if self.profile == "custom":
            if any(v is None for v in targets):
                raise ValueError("custom profile requires all three targets")
        elif any(v is not None for v in targets):
            raise ValueError(f"{self.profile} has locked targets; do not pass any")
        return self


@dataclass(frozen=True)
class StudioCanonicalFacts:
    """Composition-root identity for the Studio lane (never from the request)."""

    principal_id: str
    channel_binding_id: str
    user_id: int = 0
    chat_id: int = 0


class _SubmissionProposal(BaseModel):
    """The proposal the canonical handoff consumes: the trim window, nothing else.

    Deliberately a *proposal*, not a command: it carries no operation allow-list,
    no identity and no lifecycle claim, so ``build_creative_payload`` remains the
    only thing that decides what an admitted job is.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    operation: str
    input: dict[str, Any]

    @classmethod
    def for_trim(cls, *, in_point_us: int, out_point_us: int) -> _SubmissionProposal:
        return cls(
            operation=TRIM_OPERATION,
            input={
                "clip_asset_id": "src",
                "in_point_us": in_point_us,
                "out_point_us": out_point_us,
            },
        )


def _bare_hex(digest: str) -> str:
    """Accept the repository's ``sha256:`` spelling or bare lowercase hex."""
    value = digest.strip().lower()
    return value[len("sha256:") :] if value.startswith("sha256:") else value


def confirmation_digest_for(
    *,
    project_id: str,
    input_sha256: str,
    profile: str,
    targets: tuple[float, float, float],
) -> str:
    """The Level C confirmation binding for one normalization request.

    ``sha256`` (bare hex) over the RFC 8785-style canonical JSON of exactly
    ``{project_id, input_sha256, profile, targets{target_lufs, true_peak_db,
    target_lra_lu}}`` with sorted keys and no whitespace.  ``targets`` are the
    *resolved* numbers: the locked profile's table values, or the custom triple
    the caller stated.  A client that confirms a different project, source,
    profile or target set produces a different digest and is refused (400).
    """

    lufs, peak, lra = targets
    material = {
        "project_id": project_id,
        "input_sha256": _bare_hex(input_sha256),
        "profile": profile,
        "targets": {
            "target_lufs": float(lufs),
            "true_peak_db": float(peak),
            "target_lra_lu": float(lra),
        },
    }
    encoded = json.dumps(
        material,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _resolved_targets(submission: StudioRenderSubmission) -> tuple[float, float, float]:
    """The loudness targets a normalization is confirming."""
    if submission.profile == "custom":
        assert submission.target_lufs is not None
        assert submission.true_peak_db is not None
        assert submission.target_lra_lu is not None
        return (
            float(submission.target_lufs),
            float(submission.true_peak_db),
            float(submission.target_lra_lu),
        )
    from nexus_ai_agent.creative.packs.audio.models import LOUDNESS_PROFILES

    profile = str(submission.profile)
    if profile not in AUDIO_LOCKED_PROFILES or profile not in LOUDNESS_PROFILES:
        raise StudioSubmissionRefused("invalid_request", f"unknown loudness profile {profile!r}")
    return LOUDNESS_PROFILES[profile]


class _RevisionStorePort(Protocol):
    async def load_head(self, project_id: str) -> Any: ...


class _QueuePort(Protocol):
    #: The queue sidecar path — input lineage binds its content-addressed
    #: blobs to the same artifact root the publication confirm uses.
    db_path: Path

    async def enqueue(
        self, *, job_type: str, idempotency_key: str, payload: dict[str, Any]
    ) -> str: ...

    async def get_job_facts_async(self, job_id: str) -> Any: ...


class StudioRenderSubmissionService:
    """Admit one Studio render into the existing durable queue."""

    def __init__(
        self,
        queue: _QueuePort,
        facts: StudioCanonicalFacts | None,
        revision_store: _RevisionStorePort | None = None,
    ) -> None:
        self._queue = queue
        self._facts = facts
        self._revision_store = revision_store

    @property
    def facts(self) -> StudioCanonicalFacts | None:
        return self._facts

    async def submit(
        self, *, project_id: str, submission: StudioRenderSubmission
    ) -> dict[str, Any]:
        """Validate, translate and enqueue; return the durable job identity."""
        if not project_id.strip():
            raise StudioSubmissionRefused("invalid_request", "project_id must not be empty")
        facts = self._facts
        if facts is None:
            raise StudioSubmissionRefused(
                "identity_unavailable",
                "the deployment has no Studio canonical identity configured",
            )
        if facts.principal_id == "" or facts.channel_binding_id == "":
            raise StudioSubmissionRefused(
                "identity_unavailable", "Studio canonical identity is incomplete"
            )

        # Admit against the *committed* head, never "whatever is current when the
        # worker runs": the pin is what makes the executed state auditable. A
        # project with no committed revision is refused (there is nothing to pin).
        revision_store = self._revision_store
        revision_pin: tuple[str, str] | None = None
        head: Any = None
        if revision_store is not None:
            try:
                head = await revision_store.load_head(project_id)
            except Exception as exc:  # noqa: BLE001 - a store failure is a refusal
                raise StudioSubmissionRefused(
                    "revision_unavailable", f"{type(exc).__name__}: {exc}"
                ) from exc
            if head is None:
                raise StudioSubmissionRefused(
                    "revision_unavailable", "the project has no committed revision to pin"
                )
            revision_pin = (str(head.revision_id), str(head.state_hash))

        source_text = normalize_intent(
            f"studio render {submission.operation} of {submission.input_path}"
        )
        proposal, fingerprint, surface_operation, canonical_operation = self._proposal(
            project_id=project_id, submission=submission
        )
        idempotency_key = submission.idempotency_key or derive_intent_idempotency_key(
            project_id,
            ActorIdentity(kind="user", actor_id=facts.principal_id),
            f"{source_text}:{fingerprint}",
        )
        try:
            payload = build_creative_payload(
                proposal,
                workspace_dir=submission.workspace_dir,
                input_path=submission.input_path,
                media_duration_us=submission.media_duration_us,
                user_id=facts.user_id,
                chat_id=facts.chat_id,
                lang=submission.lang,
                idempotency_key=idempotency_key,
                input_sha256=submission.input_sha256,
                canonical=CanonicalHandoffFacts(
                    principal_id=facts.principal_id,
                    channel_binding_id=facts.channel_binding_id,
                    project_id=project_id,
                ),
                source_text=source_text,
                revision_pin=revision_pin,
            )
        except Exception as exc:  # noqa: BLE001 - a refusal is a typed answer, never a 500
            raise StudioSubmissionRefused("refused", f"{type(exc).__name__}: {exc}") from exc

        payload = await self._bind_input_lineage(
            project_id=project_id,
            head=head,
            proposal=proposal,
            payload=payload,
            canonical_operation=canonical_operation,
        )

        try:
            job_id = await self._queue.enqueue(
                job_type=CREATIVE_RENDER_JOB_TYPE,
                idempotency_key=str(payload["idempotency_key"]),
                payload=payload,
            )
        except CreativeRequestConflictError:
            raise StudioSubmissionRefused("idempotency_conflict") from None
        except Exception as exc:  # noqa: BLE001 - a queue outage is a typed refusal
            # F44 contract: the input AssetVersion above is ALREADY committed
            # (registration precedes enqueue by design).  An enqueue failure
            # leaves that registration as recoverable residue with NO job —
            # never a half-admitted row.  Retrying the identical submission is
            # idempotent: register_input_asset_version returns the same
            # content-addressed ids and enqueue admits exactly one job, so the
            # window cannot split-brain.  The caller gets the stable reason
            # code ONLY — storage internals never reach the response body.
            raise StudioSubmissionRefused("queue_unavailable") from exc
        facts_row = await self._queue.get_job_facts_async(job_id)
        attempt = int(getattr(facts_row, "attempt", 0) or 0)
        status = str(getattr(facts_row, "status", "pending") or "pending")
        return {
            "job_id": job_id,
            "attempt": attempt,
            "status": status,
            "operation": surface_operation,
            "canonical_operation": canonical_operation,
            "command": str(payload["command"]),
            "idempotency_key": payload["idempotency_key"],
            "revision_id": payload.get("revision_id"),
            "state_url": f"/api/studio/projects/{project_id}/jobs/{job_id}/state",
        }

    async def _bind_input_lineage(
        self,
        *,
        project_id: str,
        head: Any,
        proposal: Any,
        payload: dict[str, Any],
        canonical_operation: str,
    ) -> dict[str, Any]:
        """Register the admitted input's durable AssetVersion and declare it.

        Scope: the canonical trim lane (the only proposal that names a clip
        asset) against a committed revision that declares that asset.  The
        source bytes are measured here — a caller digest is only a claim.  An
        unreadable file, a revision that declares no such asset, or bytes that
        differ from the revision's declaration admit WITHOUT an input lineage
        claim (exactly as they did before this binding existed), while a
        measured file whose bytes disagree with the admitted digest is a typed
        refusal: a stale or corrupt claim never becomes durable state.

        F43 crash/GC contract (blob publish BEFORE SQL commit):
        ``register_input_asset_version`` publishes the content-addressed blob
        first and commits the AssetVersion/link rows second.  A failure in
        between (crash, storage error, revision load failure) leaves exactly
        the published blob and ZERO SQL rows — an orphan blob, which is safe
        by construction: blobs are keyed by their own digest, every failure
        path removes only *staging* keys (never a published blob), and a
        published blob may already be referenced by another project's
        committed AssetVersion, so no failure path may delete or rewrite it.
        Retry re-runs the same idempotent registration: ``store`` of identical
        bytes under the same key is a no-op, the readback re-verifies, and the
        SQL transaction commits — converging to one AssetVersion without ever
        touching shared content.
        """
        if canonical_operation != TRIM_OPERATION or head is None:
            return payload
        inputs = dict(getattr(proposal, "input", None) or {})
        clip_asset_id = inputs.get("clip_asset_id")
        if not isinstance(clip_asset_id, str) or not clip_asset_id:
            return payload
        try:
            project = head.to_project()
        except Exception:  # noqa: BLE001 - an unreadable state admits without lineage
            return payload
        declared = next(
            (asset for asset in project.assets if asset.asset_id == clip_asset_id), None
        )
        if declared is None:
            return payload
        from nexus_ai_agent.creative.assets.blob_store import LocalContentAddressedBlobStore
        from nexus_ai_agent.creative.project_state.store import (
            SqlArtifactBindingStore,
            content_address_of_file,
        )

        input_path = Path(str(payload.get("input_path") or ""))
        try:
            measured = content_address_of_file(input_path)
            size = input_path.stat().st_size
        except OSError:
            return payload
        claimed = str(payload.get("input_sha256") or "")
        if claimed and _bare_hex(claimed) != measured.removeprefix("sha256:"):
            raise StudioSubmissionRefused(
                "invalid_request", "input_sha256 does not match the measured input bytes"
            )
        if _bare_hex(str(declared.content_sha256)) != measured.removeprefix("sha256:"):
            # The revision declares different bytes than the file on disk: the
            # submission still admits (as it always did) but claims no input
            # lineage it cannot honestly bind.
            return payload
        media_type = mimetypes.guess_type(str(input_path))[0] or "application/octet-stream"
        binding_store = SqlArtifactBindingStore(
            blob_store=LocalContentAddressedBlobStore(
                Path(f"{self._queue.db_path}.artifacts") / "asset-library"
            )
        )
        try:
            registration = await binding_store.register_input_asset_version(
                project_id=project_id,
                revision_id=str(head.revision_id),
                declared_media_kind=str(declared.media_kind),
                content_sha256=measured,
                size_bytes=size,
                media_type=media_type,
                storage_uri=str(input_path),
            )
        except Exception as exc:  # noqa: BLE001 - registration failure is a typed refusal
            message = f"input lineage registration refused: {type(exc).__name__}: {exc}"
            raise StudioSubmissionRefused("invalid_request", message) from exc
        payload["input_asset_version_ids"] = [registration.asset_version_id]
        return payload

    @staticmethod
    def _proposal(
        *, project_id: str, submission: StudioRenderSubmission
    ) -> tuple[Any, str, str, str]:
        """The typed proposal + the fingerprint that makes its job key unique.

        Level C is enforced *here*, before any payload exists: a normalization
        is admitted only when the caller's confirmation digest matches this
        exact project, source digest, profile and resolved targets.
        """
        if submission.operation == "trim":
            assert submission.in_point_us is not None and submission.out_point_us is not None
            return (
                _SubmissionProposal.for_trim(
                    in_point_us=submission.in_point_us,
                    out_point_us=submission.out_point_us,
                ),
                f"{submission.in_point_us}:{submission.out_point_us}",
                TRIM_SURFACE_OPERATION,
                TRIM_OPERATION,
            )
        if submission.operation == AUDIO_BEATS_SURFACE_OPERATION:
            return (
                AudioBeatsProposal(),
                "beats",
                AUDIO_BEATS_SURFACE_OPERATION,
                "audio.detect_beats",
            )
        if submission.operation == AUDIO_DENOISE_SURFACE_OPERATION:
            denoise = AudioDenoiseProposal(
                strength=(
                    submission.strength
                    if submission.strength is not None
                    else DEFAULT_DENOISE_STRENGTH
                ),
                preserve_speech=submission.preserve_speech,
            )
            return (
                denoise,
                f"denoise:{denoise.strength:g}:{int(denoise.preserve_speech)}",
                AUDIO_DENOISE_SURFACE_OPERATION,
                "audio.remove_noise",
            )
        if submission.operation != AUDIO_NORMALIZE_SURFACE_OPERATION:  # pragma: no cover
            raise StudioSubmissionRefused(
                "invalid_request", f"unsupported operation {submission.operation!r}"
            )
        assert submission.profile is not None
        assert submission.input_sha256 is not None
        assert submission.confirmation_digest is not None
        targets = _resolved_targets(submission)
        expected = confirmation_digest_for(
            project_id=project_id,
            input_sha256=submission.input_sha256,
            profile=submission.profile,
            targets=targets,
        )
        if not hmac.compare_digest(_bare_hex(submission.confirmation_digest), expected):
            raise StudioSubmissionRefused(
                "invalid_request",
                "confirmation_digest does not match this project, source, profile and targets",
            )
        custom = submission.profile == "custom"
        normalize = AudioNormalizeProposal(
            profile=submission.profile,
            confirmed=True,
            target_lufs=targets[0] if custom else None,
            true_peak_db=targets[1] if custom else None,
            target_lra_lu=targets[2] if custom else None,
        )
        return (
            normalize,
            f"normalize:{submission.profile}:{targets[0]}:{targets[1]}:{targets[2]}:confirm",
            AUDIO_NORMALIZE_SURFACE_OPERATION,
            "audio.normalize_loudness",
        )


#: Domain tag for the request-envelope metadata digest (F42).  The digest is
#: deliberately NOT a bare hash of the request fields: without this tag its
#: ``sha256:<hex>`` spelling is indistinguishable from an artifact byte
#: SHA-256 (or any other bare-hex digest in the pipeline) and could be
#: presented as, or substituted for, one.  The tag makes the two domains
#: disjoint by construction: an envelope digest is sha256 over
#: ``TAG|fields`` and can never equal sha256 over the untagged fields, nor
#: sha256 over any artifact bytes.
ENVELOPE_DIGEST_DOMAIN = "NAGAR/STUDIO/SUBMISSION_ENVELOPE/v1"


def _envelope_digest(submission: StudioRenderSubmission) -> str:
    """A domain-separated digest of the admitted request (audit/debug aid).

    Never authority: it identifies *this request's metadata* under the
    ``ENVELOPE_DIGEST_DOMAIN`` tag only.  Byte digests of inputs/artifacts,
    revision content addresses, verification proofs and passport payload
    digests each live in their own construction (canonical state bytes,
    blob content addressing, verifier-fact JSON, JCS with the provenance
    passport domain tag) — this function can neither collide with them nor
    stand in for them.
    """
    material = "|".join(
        [
            ENVELOPE_DIGEST_DOMAIN,
            submission.operation,
            str(submission.in_point_us),
            str(submission.out_point_us),
            submission.workspace_dir,
            submission.input_path,
            str(submission.media_duration_us),
        ]
    )
    return "sha256:" + hashlib.sha256(material.encode("utf-8")).hexdigest()


def resolve_studio_facts_from_env() -> StudioCanonicalFacts | None:
    """Read the deployment's Studio canonical identity, or ``None`` when unset.

    ``NEXUS_STUDIO_PRINCIPAL_ID`` and ``NEXUS_STUDIO_CHANNEL_BINDING_ID`` must name
    rows that exist in the application directory; this function only transports
    them. An unset deployment refuses submissions rather than inventing identity.
    """
    principal_id = os.getenv("NEXUS_STUDIO_PRINCIPAL_ID", "").strip()
    binding_id = os.getenv("NEXUS_STUDIO_CHANNEL_BINDING_ID", "").strip()
    if not principal_id or not binding_id:
        return None
    return StudioCanonicalFacts(principal_id=principal_id, channel_binding_id=binding_id)
