"""Declarative registrar for ``nexus.vision.scene`` (catalogue T25/T27/T28).

Fail-closed delegates (the portrait/audio pattern): without a composed native
vision kernel the handler refuses with a typed error — it never simulates the
analysis. Registering the typed contract raises each operation L0 -> L1; L3
(execution proof) needs a real kernel and is not claimed here.
"""

from __future__ import annotations

from collections.abc import Callable

from pydantic import BaseModel

from nexus_ai_agent.creative.packs.vision_scene.models import (
    DOMAIN,
    OPERATION_DETECT_SHOT_BOUNDARIES,
    OPERATION_FIND_SUBJECT_MOMENT,
    OPERATION_TRACK_OBJECT,
    PACKAGE_ID,
    DetectShotBoundariesInput,
    FindSubjectMomentInput,
    TrackObjectInput,
)
from nexus_ai_agent.creative.studio.capabilities import (
    CapabilityRegistry,
    OperationContext,
    OperationOutcome,
    OperationSpec,
)
from nexus_ai_agent.creative.studio.models import (
    PermissionLevel,
    Project,
    UnknownOperationError,
    VisionKernelRequiredError,
)

#: Failure code recorded when no native vision kernel is composed. The handler
#: raises :class:`VisionKernelRequiredError`, which ``error_code_of`` exposes as
#: exactly this code; the message repeats it for human logs only.
CODE_REQUIRES_VISION_KERNEL = "VISION_KERNEL_REQUIRED"

#: Local name (after ``scene.``) -> (input model, description, permission level).
VISION_SCENE_SPECS: dict[str, tuple[type[BaseModel], str, PermissionLevel]] = {
    "detect_shot_boundaries": (
        DetectShotBoundariesInput,
        "Histogram/embedding shot-boundary detection (catalogue T27).",
        PermissionLevel.IMMEDIATE,
    ),
    "find_subject_moment": (
        FindSubjectMomentInput,
        "Face/object/audio fusion to candidate subject moments (catalogue T28).",
        PermissionLevel.IMMEDIATE,
    ),
    "track_object": (
        TrackObjectInput,
        "Detector + optical-flow object tracking seed (catalogue T25).",
        PermissionLevel.IMMEDIATE,
    ),
}


def _delegate(operation_id: str) -> Callable[[Project, OperationContext], OperationOutcome]:
    def handler(project: Project, context: OperationContext) -> OperationOutcome:
        raise VisionKernelRequiredError(
            f"{operation_id} requires the native vision kernel; none was composed into "
            f"this command bus (code {CODE_REQUIRES_VISION_KERNEL}). The operation is not "
            "simulated: inject a vision kernel to execute it."
        )

    handler.__name__ = f"handle_vision_{operation_id.split('.', 1)[1]}"
    handler.__qualname__ = handler.__name__
    return handler


def register_vision_scene_operations(registry: CapabilityRegistry) -> CapabilityRegistry:
    """Register the ``scene.*`` vision operations on ``registry`` (idempotent).

    Race-tolerant without a lock: a duplicate id registered concurrently between
    our ``get_spec`` and ``register_operation`` is benign if it is now present.
    """
    for name, (model, description, permission) in VISION_SCENE_SPECS.items():
        operation_id = f"{DOMAIN}.{name}"
        try:
            registry.get_spec(operation_id)
            continue
        except UnknownOperationError:
            pass
        try:
            registry.register_operation(
                DOMAIN,
                name,
                OperationSpec(
                    operation_id=operation_id,
                    description=description,
                    permission_level=permission,
                    input_model=model,
                    handler=_delegate(operation_id),
                    required_packs=(PACKAGE_ID,),
                    deterministic=True,
                ),
            )
        except ValueError:
            # A concurrent caller may have registered this id already; that is
            # idempotent success. Any other ValueError leaves it absent → re-raise.
            if operation_id in registry.list_operations():
                continue
            raise
    return registry


def build_vision_scene_registry() -> CapabilityRegistry:
    """A base registry pre-loaded with the vision-scene operations (fail-closed)."""
    from nexus_ai_agent.creative.studio.capabilities import build_wave1_registry

    return register_vision_scene_operations(build_wave1_registry())


__all__ = [
    "VISION_SCENE_SPECS",
    "CODE_REQUIRES_VISION_KERNEL",
    "OPERATION_DETECT_SHOT_BOUNDARIES",
    "OPERATION_FIND_SUBJECT_MOMENT",
    "OPERATION_TRACK_OBJECT",
    "register_vision_scene_operations",
    "build_vision_scene_registry",
]
