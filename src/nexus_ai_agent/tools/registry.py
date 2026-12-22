from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import Any, cast

from nexus_ai_agent.application.principal import PrincipalId
from nexus_ai_agent.tools.base import BaseTool, RiskLevel


class ToolRegistry:
    def __init__(
        self,
        enable_shell: bool = False,
        workspace_root: str | Path | None = None,
        *,
        require_authorization: bool = False,
        authorizer: Callable[[PrincipalId, str, str], bool] | None = None,
    ):
        self.enable_shell = enable_shell
        self._tools: dict[str, BaseTool] = {}
        self._require_authorization = bool(require_authorization)
        self._authorizer = authorizer
        # Configuration is instance-owned.  Do not mutate NEXUS_WORKSPACE_ROOT
        # here: two registries in one process must not silently redirect each
        # other's filesystem operations.  Preserve explicit empty string as an
        # invalid binding rather than silently collapsing it to ``None``.
        if workspace_root is None:
            self.workspace_root: Path | None = None
        elif not str(workspace_root).strip():
            raise ValueError("workspace_root must not be empty")
        else:
            self.workspace_root = Path(workspace_root).expanduser()

    def register(self, tool: BaseTool) -> None:
        if self.workspace_root is not None:
            bind_workspace = getattr(tool, "bind_workspace", None)
            if callable(bind_workspace):
                bind_workspace(self.workspace_root)
        self._tools[tool.name] = tool

    def get(self, name: str) -> BaseTool | None:
        return self._tools.get(name)

    def _check_authorization(
        self,
        tool: BaseTool,
        *,
        principal: PrincipalId | None,
        granted_capabilities: AbstractSet[str] | None,
    ) -> dict[str, Any] | None:
        """Enforce trusted identity and operation-specific capability checks.

        Authorization is strictly independent from user confirmation and never
        reads identity or capability claims from ``inputs``.
        """
        required_capability = getattr(tool, "required_capability", None)
        enforcing = (
            self._require_authorization
            or self._authorizer is not None
            or principal is not None
            or granted_capabilities is not None
        )
        if not enforcing:
            return None

        if principal is None:
            if self._require_authorization or self._authorizer is not None:
                return {
                    "success": False,
                    "output": "",
                    "error": "Authorization required.",
                    "error_code": "authorization_required",
                }
        elif not isinstance(cast(Any, principal), PrincipalId):
            return {
                "success": False,
                "output": "",
                "error": "Invalid authorization principal.",
                "error_code": "authorization_required",
            }

        capability_to_check = (
            str(required_capability) if required_capability is not None else tool.name
        )
        if granted_capabilities is not None:
            if isinstance(
                cast(Any, granted_capabilities), (str, bytes, bytearray)
            ) or not isinstance(cast(Any, granted_capabilities), AbstractSet):
                return {
                    "success": False,
                    "output": "",
                    "error": "Invalid capability grants.",
                    "error_code": "permission_denied",
                }
            if required_capability is not None and required_capability not in granted_capabilities:
                return {
                    "success": False,
                    "output": "",
                    "error": "Operation is not authorized.",
                    "error_code": "permission_denied",
                }
        elif required_capability is not None and self._authorizer is None:
            return {
                "success": False,
                "output": "",
                "error": "Operation is not authorized.",
                "error_code": "permission_denied",
            }
        if self._authorizer is not None:
            assert principal is not None
            try:
                allowed = self._authorizer(principal, tool.name, capability_to_check)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - fail closed without leaking backend details
                return {
                    "success": False,
                    "output": "",
                    "error": "Authorization check failed.",
                    "error_code": "authorization_error",
                }
            if allowed is not True:
                return {
                    "success": False,
                    "output": "",
                    "error": "Operation is not authorized.",
                    "error_code": "permission_denied",
                }
        return None

    async def run(
        self,
        name: str,
        inputs: dict,
        policy: dict[str, Any] | None = None,
        *,
        principal: PrincipalId | None = None,
        granted_capabilities: AbstractSet[str] | None = None,
    ) -> dict:
        if policy is not None and not isinstance(cast(Any, policy), Mapping):
            return {
                "success": False,
                "output": "",
                "error": "Invalid execution policy.",
                "error_code": "invalid_policy",
            }
        effective_policy: Mapping[str, Any] = policy or {}
        tool = self.get(name)
        if tool is None:
            return {"success": False, "output": "", "error": f"Tool not found: {name}"}

        if tool.risk_level == RiskLevel.BLOCKED:
            return {"success": False, "output": "", "error": "Tool is disabled"}

        auth_error = self._check_authorization(
            tool,
            principal=principal,
            granted_capabilities=granted_capabilities,
        )
        if auth_error is not None:
            return auth_error

        if tool.risk_level == RiskLevel.GUARDED and effective_policy.get("confirmed") is not True:
            return {"needs_confirmation": True, "tool": name, "inputs": inputs}

        try:
            result = await tool.execute(inputs)
            return result
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            # Capability-scoped tools (including all S1 file tools) must never
            # disclose raw internal exception text at the registry boundary.
            if getattr(tool, "required_capability", None) is not None:
                return {
                    "success": False,
                    "output": "",
                    "error": "Internal tool error.",
                    "error_code": "internal_error",
                }
            return {"success": False, "output": "", "error": str(e)}
