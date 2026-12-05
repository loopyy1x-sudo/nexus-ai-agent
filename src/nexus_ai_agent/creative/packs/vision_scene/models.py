"""Typed input models for the ``nexus.vision.scene`` pack (catalogue T25/T27/T28).

This pack implements the catalogue's *vision* scene capability — a different
namespace from ``nexus.scene.imaging`` (the AETHEL imaging pack). It holds the
three NEXT-wave operations the machine can honestly start without a model lane
(all reducer/typed-domain per the catalogue).
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

PACKAGE_ID = "nexus.vision.scene"
DOMAIN = "scene"

#: Catalogue T27 — histogram/embedding shot-boundary detection (no model required).
OPERATION_DETECT_SHOT_BOUNDARIES = "scene.detect_shot_boundaries"
#: Catalogue T28 — face/object/audio fusion to candidate subject moments.
OPERATION_FIND_SUBJECT_MOMENT = "scene.find_subject_moment"
#: Catalogue T25 — detector + optical-flow object tracking seed.
OPERATION_TRACK_OBJECT = "scene.track_object"

#: The catalogue vision-scene operations this pack registers today.
VISION_SCENE_OPERATIONS: tuple[str, ...] = (
    OPERATION_DETECT_SHOT_BOUNDARIES,
    OPERATION_FIND_SUBJECT_MOMENT,
    OPERATION_TRACK_OBJECT,
)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DetectShotBoundariesInput(_Strict):
    """Input for ``scene.detect_shot_boundaries`` (catalogue io: ClipRef + threshold)."""

    clip_id: str = Field(min_length=1, max_length=128)
    threshold: float = Field(default=0.35, ge=0.0, le=1.0)


class FindSubjectMomentInput(_Strict):
    """Input for ``scene.find_subject_moment`` (ClipRef + SubjectQuery + event)."""

    clip_id: str = Field(min_length=1, max_length=128)
    subject_query: str = Field(min_length=1, max_length=128)
    event: str = Field(default="any", max_length=64)


class TrackObjectInput(_Strict):
    """Input for ``scene.track_object`` (catalogue io: ClipRef + semantic_seed)."""

    clip_id: str = Field(min_length=1, max_length=128)
    semantic_seed: str = Field(min_length=1, max_length=128)


__all__ = [
    "PACKAGE_ID",
    "DOMAIN",
    "OPERATION_DETECT_SHOT_BOUNDARIES",
    "OPERATION_FIND_SUBJECT_MOMENT",
    "OPERATION_TRACK_OBJECT",
    "VISION_SCENE_OPERATIONS",
    "DetectShotBoundariesInput",
    "FindSubjectMomentInput",
    "TrackObjectInput",
]
