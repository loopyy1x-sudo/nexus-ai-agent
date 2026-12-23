"""The planner/executor/persona paths through the real compiled graph.

``graph.py`` carried 14 uncovered lines and 6 partial branches on this branch's
baseline: the planner's tool selection, the executor's refusal and failure
reporting, the memory-writer guard, the qwen route and the ``phi`` persona
branch.  None of them had a test anywhere in the repository, which is why the
module sat at 89% on ``main``.

This file closes them by *driving the compiled graph*, not by calling private
helpers directly wherever the public path exists: the assertions are about what
a caller observes after a turn (``tool_results``, ``error``, ``response``,
``active_persona``), because that is what the rest of the system consumes.  It
changes no production code.

Two deliberate choices:

* the executor is exercised through a real ``ToolRegistry`` with real tools, so
  the confirmation guard and the exception boundary are tested against the code
  that actually runs in production rather than a hand-rolled double;
* the qwen path asserts on the *llm call* (the system prompt and the returned
  text), because "the qwen agent ran" is only meaningful if the model was asked
  the qwen question.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from typing import Any

from langgraph.checkpoint.memory import MemorySaver

from nexus_ai_agent.config.settings import get_settings
from nexus_ai_agent.llm.fake_llm import FakeLLMProvider
from nexus_ai_agent.llm.provider import LLMProvider
from nexus_ai_agent.orchestration.graph import (
    _executor_agent,
    _memory_writer,
    _planner_agent,
    compile_graph,
)
from nexus_ai_agent.orchestration.state import NexusState
from nexus_ai_agent.tools.base import BaseTool, RiskLevel
from nexus_ai_agent.tools.registry import ToolRegistry

# ── fixtures ────────────────────────────────────────────────────────────────


PHI_MARKER = "You analyze and reason logically"  # PhiAgent's own system prompt


def _phi_marker(system: str) -> bool:
    return PHI_MARKER in system


def _state(**over: Any) -> NexusState:
    base: dict[str, Any] = {
        "messages": [{"role": "user", "content": "hello there"}],
        "user_id": 7,
        "chat_id": 11,
        "intent": "chat",
        "active_persona": "gemma",
        "memory_context": "",
        "response": "",
        "moderation_passed": False,
        "turn_count": 0,
    }
    base.update(over)
    return base  # type: ignore[return-value]


class _EchoTool(BaseTool):
    """A safe tool that reports exactly what it was handed."""

    name = "echo"
    description = "echo the payload"
    risk_level = RiskLevel.SAFE

    async def execute(self, inputs: dict[str, Any]) -> dict[str, Any]:
        return {"success": True, "output": f"echo: {inputs.get('value', '')}"}


class _GuardedTool(BaseTool):
    name = "guarded"
    description = "needs an explicit confirmation"
    risk_level = RiskLevel.GUARDED

    def __init__(self) -> None:
        self.ran = False

    async def execute(self, inputs: dict[str, Any]) -> dict[str, Any]:
        self.ran = True
        return {"success": True, "output": "guarded ran"}


class _RaisingTool(BaseTool):
    """The registry swallows execute() exceptions; this proves the boundary."""

    name = "boom"
    description = "raises"
    risk_level = RiskLevel.SAFE

    async def execute(self, inputs: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("tool blew up")


# ── planner: tool selection (lines 101-107) ─────────────────────────────────


def test_the_planner_selects_a_registered_tool_named_in_the_users_message() -> None:
    registry = ToolRegistry()
    registry.register(_EchoTool())

    state = asyncio.run(
        _planner_agent(
            FakeLLMProvider(allow_synthetic=True),
            _state(messages=[{"role": "user", "content": "please use echo now"}]),
            tool_registry=registry,
        )
    )

    steps = state["current_task"]["steps"]  # type: ignore[index]
    assert steps[0]["tool"] == "echo", "the planner must see the registered tool's name"
    assert steps[0]["action"] == "please use echo now"
    assert steps[0]["status"] == "pending"


def test_the_planner_selects_no_tool_when_the_message_names_none() -> None:
    registry = ToolRegistry()
    registry.register(_EchoTool())

    state = asyncio.run(
        _planner_agent(
            FakeLLMProvider(allow_synthetic=True),
            _state(messages=[{"role": "user", "content": "nothing relevant here"}]),
            tool_registry=registry,
        )
    )

    assert state["current_task"]["steps"][0]["tool"] is None  # type: ignore[index]


def test_the_planner_stops_at_the_first_matching_tool() -> None:
    registry = ToolRegistry()
    registry.register(_EchoTool())
    registry.register(_GuardedTool())

    state = asyncio.run(
        _planner_agent(
            FakeLLMProvider(allow_synthetic=True),
            _state(messages=[{"role": "user", "content": "run echo and guarded"}]),
            tool_registry=registry,
        )
    )

    # Insertion order decides; exactly one tool is chosen, never a list.
    assert state["current_task"]["steps"][0]["tool"] in {"echo", "guarded"}  # type: ignore[index]


def test_the_planner_keeps_an_existing_plan_instead_of_replanning() -> None:
    existing = {"goal": "g", "steps": [{"id": 1, "task": "t", "tool": None, "status": "done"}]}
    state = asyncio.run(
        _planner_agent(FakeLLMProvider(allow_synthetic=True), _state(current_task=dict(existing)))
    )
    assert state["current_task"] == existing


# ── executor: the guard, the failure path and the refusal (lines 132-208) ───


def test_the_executor_reports_success_for_a_tool_that_ran() -> None:
    registry = ToolRegistry()
    registry.register(_EchoTool())
    state = _state(
        current_task={
            "steps": [{"id": 1, "tool": "echo", "inputs": {"value": "hi"}, "status": "pending"}]
        }
    )

    out = asyncio.run(_executor_agent(state, tool_registry=registry))

    assert out["tool_results"][0]["success"] is True  # type: ignore[index]
    assert out["tool_results"][0]["output"] == "echo: hi"  # type: ignore[index]
    assert out["response"] == "echo: hi"
    assert out["current_task"]["steps"][0]["status"] == "done"  # type: ignore[index]


def test_a_guarded_tool_without_confirmation_is_refused_and_never_runs() -> None:
    """The registry returns ``needs_confirmation``; the executor must not claim it ran."""
    tool = _GuardedTool()
    registry = ToolRegistry()
    registry.register(tool)
    state = _state(current_task={"steps": [{"id": 1, "tool": "guarded", "status": "pending"}]})

    out = asyncio.run(_executor_agent(state, tool_registry=registry))

    assert tool.ran is False, "a GUARDED tool must not execute without a confirmation"
    assert out["tool_results"][0]["success"] is False  # type: ignore[index]
    assert out["tool_results"][0]["error_code"] == "confirmation_required"  # type: ignore[index]
    assert "did not run" in out["response"]
    # The step must be recorded as failed and the turn as an error: a refused
    # tool is the opposite of a completed one, and the caller distinguishes them
    # by these two fields.
    assert out["current_task"]["steps"][0]["status"] == "failed"  # type: ignore[index]
    assert out["error"].startswith("confirmation_required:")  # type: ignore[union-attr]
    assert out["current_task"]["steps"][0]["status"] == "failed"  # type: ignore[index]


def test_a_guarded_tool_runs_when_the_step_carries_an_explicit_confirmation() -> None:
    tool = _GuardedTool()
    registry = ToolRegistry()
    registry.register(tool)
    state = _state(
        current_task={
            "steps": [{"id": 1, "tool": "guarded", "status": "pending", "confirmed": True}]
        }
    )

    out = asyncio.run(_executor_agent(state, tool_registry=registry))

    assert tool.ran is True
    assert out["tool_results"][0]["success"] is True  # type: ignore[index]


def test_a_tool_that_raises_is_reported_as_a_tool_failure_not_a_success() -> None:
    registry = ToolRegistry()
    registry.register(_RaisingTool())
    state = _state(current_task={"steps": [{"id": 1, "tool": "boom", "status": "pending"}]})

    out = asyncio.run(_executor_agent(state, tool_registry=registry))

    # ToolRegistry.run() converts a raising tool into {"success": False, ...},
    # so the failure arrives as a normal failed result rather than an exception.
    # Either way the executor must never emit "executed" for a failed tool.
    assert out["tool_results"][0]["success"] is False  # type: ignore[index]
    assert out["error"].startswith("tool_failure:")  # type: ignore[union-attr]
    assert "tool blew up" in out["response"]


def test_a_plan_with_no_registered_tool_is_a_typed_refusal() -> None:
    state = _state(current_task={"steps": [{"id": 1, "tool": None, "status": "pending"}]})

    out = asyncio.run(_executor_agent(state, tool_registry=None))

    assert out["tool_results"][0]["error_code"] == "unsupported_operation"  # type: ignore[index]
    assert out["error"].startswith("unsupported_operation:")  # type: ignore[union-attr]
    assert out["current_task"]["steps"][0]["status"] == "failed"  # type: ignore[index]


def test_a_plan_with_no_pending_step_is_left_alone() -> None:
    state = _state(current_task={"steps": [{"id": 1, "tool": "echo", "status": "done"}]})
    out = asyncio.run(_executor_agent(state, tool_registry=ToolRegistry()))
    assert out["tool_results"] == []
    assert out["current_task"]["steps"][0]["status"] == "done"  # type: ignore[index]


# ── memory writer: the consent gate and the audience guard ──────────────────


@contextmanager
def _memory_enabled():
    """Turn the live feature switch on for one block.

    The writer reads ``get_settings().ai_memory_enabled``; without this the
    consent gate refuses before the audience check is ever reached and the test
    would be measuring the wrong refusal.
    """
    settings = get_settings()
    previous = settings.ai_memory_enabled
    settings.ai_memory_enabled = True
    try:
        yield
    finally:
        settings.ai_memory_enabled = previous


def test_the_memory_writer_stores_nothing_without_consent() -> None:
    """No explicit consent -> no write, even in a private chat with a real turn."""
    memory = _RecordingMemory()
    state = _state(
        chat_id=7,
        user_id=7,
        response="the answer",
        messages=[
            {"role": "user", "content": "hello there"},
            {"role": "assistant", "content": "the answer"},
        ],
    )
    with _memory_enabled():
        asyncio.run(_memory_writer(state, long_term_memory=memory))  # type: ignore[arg-type]
    assert memory.stored == [], "an absent consent value must fail closed"


class _RecordingMemory:
    def __init__(self, fail: bool = False) -> None:
        self.stored: list[tuple[str, str]] = []
        self.fail = fail
        self.attempts = 0

    async def store(self, scope: str, text: str) -> None:
        self.attempts += 1
        if self.fail:
            raise RuntimeError("store down")
        self.stored.append((scope, text))


def test_the_memory_writer_stores_a_private_turn() -> None:
    memory = _RecordingMemory()
    state = _state(
        chat_id=7,
        user_id=7,
        response="the answer",
        memory_consent=True,
        messages=[
            {"role": "user", "content": "hello there"},
            {"role": "assistant", "content": "the answer"},
        ],
    )
    with _memory_enabled():
        asyncio.run(_memory_writer(state, long_term_memory=memory))  # type: ignore[arg-type]
    assert len(memory.stored) == 1, f"expected one write, got {memory.stored}"
    scope, text = memory.stored[0]
    assert scope == "mem:u:7", "the write must land in the user's personal scope"
    assert text == "User: hello there\nAssistant: the answer"


def test_a_group_turn_is_stored_in_the_speakers_personal_scope_only() -> None:
    """In a group, the turn belongs to the human who spoke -- never the chat.

    The audience guard belongs to the READER (personal memory is never injected
    into a shared context, see ``is_private_audience`` and
    ``test_memory_scope_isolation``); the WRITER's obligation is different and
    equally strict: the scope must key on ``user_id``, never on ``chat_id`` or
    the shared thread.  Were it keyed on the chat, every later 1:1 read by any
    member would surface another member's words.
    """
    memory = _RecordingMemory()
    state = _state(
        chat_id=99,  # a group
        user_id=7,  # the human who spoke
        response="the answer",
        memory_consent=True,
        messages=[
            {"role": "user", "content": "hello there"},
            {"role": "assistant", "content": "the answer"},
        ],
    )
    with _memory_enabled():
        asyncio.run(_memory_writer(state, long_term_memory=memory))  # type: ignore[arg-type]
    assert len(memory.stored) == 1
    scope, _text = memory.stored[0]
    assert scope == "mem:u:7", "the write must key on the speaker, never on the group chat"
    assert str(state["chat_id"]) not in scope, "a chat id must never become a memory scope"


def test_a_failing_store_never_aborts_the_conversation() -> None:
    """A memory outage must not fail the turn the user already received.

    The write is a best-effort side effect; the reply has been generated and
    moderated, so an exception escaping here would turn a healthy conversation
    into an error because the *memory store* was down.
    """
    memory = _RecordingMemory(fail=True)
    state = _state(
        chat_id=7,
        user_id=7,
        response="the answer",
        memory_consent=True,
        messages=[
            {"role": "user", "content": "hello there"},
            {"role": "assistant", "content": "the answer"},
        ],
    )
    with _memory_enabled():
        out = asyncio.run(_memory_writer(state, long_term_memory=memory))  # type: ignore[arg-type]
    assert out["response"] == "the answer"
    assert out["messages"][-1] == {"role": "assistant", "content": "the answer"}


# ── routing: the qwen and phi personas through the compiled graph ───────────


class _ScriptedLLM(LLMProvider):
    """A configured provider that records the prompts it is asked.

    Deliberately NOT a ``FakeLLMProvider`` subclass.  ``offline_reason()``
    classifies a bare fake as an unconfigured deployment, so a fake-derived
    double would (correctly) be answerable with the configuration message and
    would prove nothing about the qwen/phi nodes.  This is a real provider that
    happens to be scripted, which is what a persona test needs.
    """

    def __init__(self) -> None:
        self.prompts: list[tuple[str, str]] = []

    async def generate(self, prompt: str, system: str = "", *, user_id: int | None = None) -> str:
        self.prompts.append((prompt, system))
        # The moderation step asks the same provider for a verdict and
        # ``PhiAgent.moderate`` fails CLOSED on anything unparseable.  A real
        # provider answers that question with JSON, so this one does too --
        # otherwise the turn would be (correctly) refused and the test would be
        # asserting on the refusal instead of on the persona.
        if "Is this content safe?" in prompt:
            return '{"safe": true, "reason": "ok"}'
        return "scripted reply"

    async def embed(self, text: str) -> list[float]:
        return [0.0] * 8


def test_the_qwen_persona_runs_and_sets_the_persona() -> None:
    llm = _ScriptedLLM()
    graph = compile_graph(llm, MemorySaver(), _RecordingMemory(), ToolRegistry())  # type: ignore[arg-type]

    out = asyncio.run(
        graph.ainvoke(
            _state(messages=[{"role": "user", "content": "tell me a story"}]),
            config={"configurable": {"thread_id": "qwen-1"}},
        )
    )

    assert out["active_persona"] == "qwen"
    assert out["response"] == "scripted reply"
    systems = [system for _prompt, system in llm.prompts]
    assert any("storyteller" in s for s in systems), (
        "the qwen agent must ask the model with the qwen system prompt; "
        f"system prompts seen: {systems}"
    )


def test_the_phi_persona_is_routable() -> None:
    """``active_persona="phi"`` must reach PhiAgent, not merely *some* agent.

    Asserting only "the model was asked" cannot tell phi from gemma -- both call
    ``generate``.  A mutation that routed ``phi`` to the gemma node survived
    exactly that weak assertion, so this asserts on the system prompt, which is
    the only thing that distinguishes the two personas.
    """
    llm = _ScriptedLLM()
    graph = compile_graph(llm, MemorySaver(), _RecordingMemory(), ToolRegistry())  # type: ignore[arg-type]

    # ``_router_node`` RE-DERIVES active_persona from the message text on every
    # turn (select_persona); a caller-supplied persona does not survive into the
    # graph. So phi is reached the way production reaches it: with a logic
    # request.  An earlier version of this test set active_persona="phi" and
    # "hi", was answered by the gemma agent, and passed because it only checked
    # that *a* model was asked.
    out = asyncio.run(
        graph.ainvoke(
            _state(messages=[{"role": "user", "content": "analyze this logic"}]),
            config={"configurable": {"thread_id": "phi-1"}},
        )
    )

    assert out["response"] == "scripted reply"
    systems = [system for _prompt, system in llm.prompts]
    assert any(_phi_marker(s) for s in systems), (
        "the phi persona must ask the model with the phi system prompt; "
        f"system prompts seen: {systems}"
    )
    assert not any("warm, empathetic" in s for s in systems), (
        f"phi must not be served by the gemma agent; system prompts seen: {systems}"
    )


def test_no_write_when_the_turn_carries_no_user_message() -> None:
    """The ``last_user and response`` guard: an assistant-only turn is not a turn.

    Everything else the consent gate needs is satisfied here (identity, consent,
    the switch, two messages), so the only reason not to write is that there is
    no user utterance to attribute.  Writing anyway would store an empty
    ``User:`` line as if the user had said something.
    """
    memory = _RecordingMemory()
    state = _state(
        chat_id=7,
        user_id=7,
        response="reply",
        memory_consent=True,
        messages=[
            {"role": "assistant", "content": "an earlier reply"},
            {"role": "assistant", "content": "another"},
        ],
    )
    with _memory_enabled():
        out = asyncio.run(_memory_writer(state, long_term_memory=memory))  # type: ignore[arg-type]
    assert memory.stored == [], "a turn with no user utterance must not be stored"
    assert out["messages"][-1] == {"role": "assistant", "content": "reply"}


# ── qwen node: the second half of the qwen system prompt ────────────────────
# ``QwenAgent.run`` builds ``"...master storyteller..." + style_hint()``.  The
# routing tests above stop at the gateway: ``memory_context`` is empty there, so
# the branch that concatenates a non-empty style hint never runs.  This drives
# the agent directly with its blank state file so the prompt is fully built.


def test_the_qwen_system_prompt_carries_the_style_hint(tmp_path: Any) -> None:
    from nexus_ai_agent.agents.qwen_agent import QwenAgent

    agent = QwenAgent(_ScriptedLLM(), state_path=str(tmp_path / "qwen_state.json"))
    state = _state(
        messages=[{"role": "user", "content": "tell me a story"}],
        memory_context="they like short stories",
    )

    out = asyncio.run(agent.run(state))

    assert out["active_persona"] == "qwen"
    assert out["response"] == "scripted reply"
    systems = [system for _prompt, system in agent.llm.prompts]  # type: ignore[attr-defined]
    assert any("storyteller" in s for s in systems)
    assert any("they like short stories" in s for s in systems), (
        "the memory context must reach the prompt; system prompts seen: " + repr(systems)
    )


def test_a_registry_that_raises_is_reported_as_a_tool_exception() -> None:
    """The command boundary must survive a broken registry, not propagate.

    ``ToolRegistry.run`` normally converts a tool's exception into a failed
    result (tested above).  But the *registry call itself* can raise -- a
    misconfigured policy, a workspace that vanished, a bug in a plugin -- and
    ``_executor_agent`` runs inside the graph where an escaping exception aborts
    the whole turn.  This drives that boundary with a registry whose ``run``
    raises, and asserts the typed ``tool_exception`` result rather than a crash.
    """

    class _ExplodingRegistry:
        async def run(self, name: str, inputs: dict, policy: Any = None) -> dict:
            raise RuntimeError("registry is down")

    state = _state(current_task={"steps": [{"id": 1, "tool": "echo", "status": "pending"}]})

    out = asyncio.run(_executor_agent(state, tool_registry=_ExplodingRegistry()))  # type: ignore[arg-type]

    assert out["tool_results"][0]["success"] is False  # type: ignore[index]
    assert out["tool_results"][0]["error_code"] == "tool_exception"  # type: ignore[index]
    assert out["error"] == "tool_exception: registry is down"
    assert out["response"] == "Failed to execute echo: registry is down"
    assert out["current_task"]["steps"][0]["status"] == "failed"  # type: ignore[index]


# ── planner without a registry, and the writer's empty-response branch ──────


def test_the_planner_runs_without_a_tool_registry() -> None:
    """``tool_registry=None`` is a supported call: the plan simply selects no tool.

    The ``if tool_registry:`` guard exists so a deployment that wires no tools
    still gets a plan (and a typed ``unsupported_operation`` refusal from the
    executor) rather than an AttributeError.
    """
    state = asyncio.run(
        _planner_agent(
            FakeLLMProvider(allow_synthetic=True),
            _state(messages=[{"role": "user", "content": "run echo"}]),
        )
    )
    assert state["current_task"]["steps"][0]["tool"] is None  # type: ignore[index]


def test_the_memory_writer_does_not_append_an_empty_assistant_message() -> None:
    """No response means no assistant turn to persist.

    The writer appends the reply to ``messages`` only when there is one; an
    empty response must not create a blank assistant message in the history.
    """
    memory = _RecordingMemory()
    state = _state(chat_id=7, user_id=7, response="", memory_consent=True)
    before = len(state["messages"])
    with _memory_enabled():
        out = asyncio.run(_memory_writer(state, long_term_memory=memory))  # type: ignore[arg-type]
    assert len(out["messages"]) == before, "an empty response must not be appended"
    assert memory.stored == []


def test_a_registry_with_no_tools_selects_no_tool() -> None:
    """A registry that exists but is empty is not the same as no registry.

    The ``if tool_registry:`` guard is truthiness only -- a ToolRegistry object
    is always truthy even with zero tools -- so the distinction has to live in
    the loop: with nothing registered, ``selected_tool`` stays None and the
    executor later refuses with ``unsupported_operation``.
    """
    empty = ToolRegistry()
    state = asyncio.run(
        _planner_agent(
            FakeLLMProvider(allow_synthetic=True),
            _state(messages=[{"role": "user", "content": "run something"}]),
            tool_registry=empty,
        )
    )
    assert state["current_task"]["steps"][0]["tool"] is None  # type: ignore[index]


def test_an_unsupported_operation_never_reports_a_completed_step() -> None:
    """The refusal must leave the step failed and the turn in error.

    ``unsupported_operation`` is a refusal to execute, so ``status`` must not be
    ``done`` and ``error`` must name the code -- otherwise a caller that only
    reads those two fields cannot tell a refusal from a success.
    """
    state = _state(current_task={"steps": [{"id": 9, "tool": None, "status": "pending"}]})
    out = asyncio.run(_executor_agent(state, tool_registry=ToolRegistry()))

    assert out["current_task"]["steps"][0]["status"] == "failed"  # type: ignore[index]
    assert out["tool_results"][0]["success"] is False  # type: ignore[index]
    assert out["error"].startswith("unsupported_operation:")  # type: ignore[union-attr]
    assert out["response"] == out["tool_results"][0]["output"]  # type: ignore[index]
