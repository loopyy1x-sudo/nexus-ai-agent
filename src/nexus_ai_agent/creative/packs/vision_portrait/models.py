"""Typed input models for the ``nexus.vision.portrait`` pack (catalogue T19).

This pack implements the catalogue's *vision* portrait capability — a different
namespace from ``nexus.portrait.refine`` (the AETHEL refinement pack). It holds
only the NEXT-wave operation the machine can honestly start without a model lane
(``portrait.background_blur`` is reducer/filtergraph-level per the catalogue).
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

PACKAGE_ID = "nexus.vision.portrait"
DOMAIN = "portrait"

#: Catalogue T19 — mask-selective background blur (no model required).
OPERATION_BACKGROUND_BLUR = "portrait.background_blur"

#: The catalogue vision-portrait operations this pack registers today.
VISION_PORTRAIT_OPERATIONS: tuple[str, ...] = (OPERATION_BACKGROUND_BLUR,)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class BackgroundBlurInput(_Strict):
    """Input for ``portrait.background_blur`` (catalogue io: SubjectMask + blur_profile)."""

    clip_id: str = Field(min_length=1, max_length=128)
    subject_mask_id: str = Field(min_length=1, max_length=128)
    blur_profile: str = Field(default="gaussian", max_length=32)
    blur_radius: float = Field(default=12.0, ge=0.0, le=200.0)


__all__ = [
    "PACKAGE_ID",
    "DOMAIN",
    "OPERATION_BACKGROUND_BLUR",
    "VISION_PORTRAIT_OPERATIONS",
    "BackgroundBlurInput",
]
