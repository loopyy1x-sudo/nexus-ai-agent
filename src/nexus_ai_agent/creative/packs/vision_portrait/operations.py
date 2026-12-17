"""Declarative registrar for ``nexus.vision.portrait`` (catalogue T19).

The handlers are *fail-closed delegates* (the audio/portrait pattern): the pack
holds typed contracts only and, without a composed native vision kernel, refuses
the operation with a typed error — it never simulates a render. Registering the
contract is what raises the operation from L0 (design) to L1 (registered,
domain-ready); execution proof (L3) requires a real kernel and is not claimed.
"""

from __future__ import annotations

from collections.abc import Callable

from pydantic import BaseModel

from nexus_ai_agent.creative.packs.vision_portrait.models import (
    DOMAIN,
    OPERATION_BACKGROUND_BLUR,
    PACKAGE_ID,
    BackgroundBlurInput,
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

#: Local name (after ``portrait.``) -> (input model, human description).
VISION_PORTRAIT_SPECS: dict[str, tuple[type[BaseModel], str]] = {
    "background_blur": (
        BackgroundBlurInput,
        "Mask-selective background blur behind the subject (catalogue T19).",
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


def register_vision_portrait_operations(registry: CapabilityRegistry) -> CapabilityRegistry:
    """Register the ``portrait.background_blur`` operation on ``registry`` (idempotent).

    Idempotent and race-tolerant without a lock: if a concurrent caller
    registers the same id between our ``get_spec`` and ``register_operation``,
    the duplicate ``ValueError`` is benign as long as the id is now present.
    """
    for name, (model, description) in VISION_PORTRAIT_SPECS.items():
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
                    permission_level=PermissionLevel.REVERSIBLE,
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


def build_vision_portrait_registry() -> CapabilityRegistry:
    """A base registry pre-loaded with the vision-portrait operation (fail-closed)."""
    from nexus_ai_agent.creative.studio.capabilities import build_wave1_registry

    return register_vision_portrait_operations(build_wave1_registry())


__all__ = [
    "VISION_PORTRAIT_SPECS",
    "CODE_REQUIRES_VISION_KERNEL",
    "OPERATION_BACKGROUND_BLUR",
    "register_vision_portrait_operations",
    "build_vision_portrait_registry",
]
