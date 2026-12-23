"""Every application port is a real, checkable seam — or a documented reservation.

A ``Protocol`` that nobody implements and nobody checks is an island that *looks*
like architecture.  This test makes each port pay rent:

* it must be ``runtime_checkable``, so a conformance check is possible at all;
* an in-process adapter that satisfies it must pass ``isinstance``, and one that
  is missing a method must fail — proving the Protocol really constrains;
* where the tree already has an implementation, the **real** class is checked
  (``SQLiteCheckpointLifecycleAdapter``), not a stand-in;
* a port with no implementation must be listed in ``RESERVED_CONTRACTS`` with the
  reason, so "unimplemented" is a recorded decision instead of an accident.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil
from typing import Any, Protocol

import pytest

import nexus_ai_agent.application.ports as ports_package

#: Ports that have no implementation anywhere in the tree today.  Each entry says
#: why, so the reservation is a decision and not a gap nobody noticed.
RESERVED_CONTRACTS: dict[str, str] = {
    "LLMPort": (
        "RESERVED_CONTRACT: no class implements complete(); providers expose their own "
        "call surface and the factory returns them directly. Adopting the port needs a "
        "provider refactor that is out of scope for a wiring wave."
    ),
    "ObjectStoragePort": (
        "RESERVED_CONTRACT: the blob store publishes through WorkspaceFilesystem and has "
        "no key/idempotency-key surface yet; the port is the contract for that adapter."
    ),
    "ConversationStorePort": (
        "RESERVED_CONTRACT: message history is served by the SQL application directory "
        "through a different API; the port defines the seam a future adapter fills."
    ),
    "ChannelPort": (
        "RESERVED_CONTRACT: Telegram is the only transport and stays disabled outside v1; "
        "no adapter declares the port until a second channel exists."
    ),
}

#: Structural *data* views: Protocols with attributes only, never called, so a
#: runtime conformance check is meaningless for them.
DATA_CONTRACTS: dict[str, str] = {
    "EffectIntent": "read-only row view; attributes only, no behaviour to conform to",
}

#: Ports the tree already satisfies, mapped to the implementation or the consumer
#: that types its seam with it.
IMPLEMENTED: dict[str, str] = {
    "CheckpointLifecyclePort": "nexus_ai_agent.storage.checkpoint_lifecycle_adapter",
    "CaptionEnginePort": "nexus_ai_agent.nagar.ibpc.service (injected seam)",
    "JobQueuePort": "nexus_ai_agent.product.studio_submit (canonical queue seam)",
    "OutboxPort": "nexus_ai_agent.adapters.effect.outbox_dispatcher",
    "EffectAdapter": "nexus_ai_agent.adapters.effect.effect_delivery",
}


def _port_modules() -> list[str]:
    return sorted(
        f"{ports_package.__name__}.{info.name}"
        for info in pkgutil.iter_modules(ports_package.__path__)
        if not info.name.startswith("_")
    )


def _protocols(module: Any) -> list[type]:
    return [
        obj
        for _, obj in inspect.getmembers(module, inspect.isclass)
        if issubclass(obj, Protocol)
        and obj is not Protocol
        and getattr(obj, "__module__", "") == module.__name__
    ]


def test_every_port_module_declares_a_runtime_checkable_protocol() -> None:
    modules = _port_modules()
    assert modules, "the ports package disappeared"
    declared: set[str] = set()
    for name in modules:
        module = importlib.import_module(name)
        protocols = _protocols(module)
        if not protocols:
            # Compatibility re-exports (e.g. ``audio_engine``) declare nothing of
            # their own; they must then re-export a protocol that is checked below.
            is_shim = "re-export" in (module.__doc__ or "")
            assert is_shim, f"{name} declares no port and is not a documented shim"
            continue
        for protocol in protocols:
            declared.add(protocol.__name__)
            if protocol.__name__ in DATA_CONTRACTS:
                continue
            assert getattr(protocol, "_is_runtime_protocol", False), (
                f"{protocol.__name__} is not @runtime_checkable; no conformance check is possible"
            )
    assert declared, "no port protocol was found"


def test_every_declared_port_is_either_implemented_or_reserved() -> None:
    known = set(RESERVED_CONTRACTS) | set(IMPLEMENTED) | set(DATA_CONTRACTS)
    unaccounted = []
    for name in _port_modules():
        module = importlib.import_module(name)
        for protocol in _protocols(module):
            if protocol.__name__ not in known:
                unaccounted.append(protocol.__name__)
    assert unaccounted == [], (
        f"ports with no implementation and no recorded reservation: {unaccounted}; "
        "add them to RESERVED_CONTRACTS with the reason or implement them"
    )


def test_the_real_checkpoint_adapter_satisfies_its_port() -> None:
    from nexus_ai_agent.application.ports.checkpoint_lifecycle import CheckpointLifecyclePort
    from nexus_ai_agent.storage.checkpoint_lifecycle_adapter import (
        SQLiteCheckpointLifecycleAdapter,
    )

    assert CheckpointLifecyclePort in SQLiteCheckpointLifecycleAdapter.__mro__, (
        "the adapter must declare the port, not merely satisfy it structurally"
    )
    assert issubclass(SQLiteCheckpointLifecycleAdapter, CheckpointLifecyclePort)
    # The class, not an instance: the adapter needs a live store, and structural
    # conformance is what the port promises.
    for method in ("record_checkpoint", "touch_thread", "inspect", "delete_thread"):
        assert hasattr(SQLiteCheckpointLifecycleAdapter, method), method


@pytest.mark.parametrize("port_name", sorted(RESERVED_CONTRACTS))
def test_reserved_port_contract_is_satisfiable_and_constraining(port_name: str) -> None:
    """An in-process adapter proves the contract is usable and non-vacuous."""
    protocol = None
    for name in _port_modules():
        module = importlib.import_module(name)
        for candidate in _protocols(module):
            if candidate.__name__ == port_name:
                protocol = candidate
    assert protocol is not None, f"{port_name} is reserved but not declared"
    assert RESERVED_CONTRACTS[port_name].startswith("RESERVED_CONTRACT:")

    members = [m for m in dir(protocol) if not m.startswith("_")]

    class Satisfies:
        pass

    for member in members:
        setattr(Satisfies, member, lambda *a, **k: None)

    assert isinstance(Satisfies(), protocol), (
        f"{port_name} rejects a class that implements every member; the contract is unusable"
    )

    class Missing:
        pass

    for member in members[:-1]:
        setattr(Missing, member, lambda *a, **k: None)

    if members:
        assert not isinstance(Missing(), protocol), (
            f"{port_name} accepts a class missing {members[-1]}; the contract does not constrain"
        )
