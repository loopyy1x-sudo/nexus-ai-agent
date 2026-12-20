from __future__ import annotations

from collections.abc import Callable, Coroutine
from collections.abc import Set as AbstractSet
from typing import Any, Literal, cast

from langgraph.graph import END, START, StateGraph

from nexus_ai_agent.agents.gemma_agent import GemmaAgent
from nexus_ai_agent.agents.phi_agent import PhiAgent
from nexus_ai_agent.agents.qwen_agent import QwenAgent
from nexus_ai_agent.application.principal import PrincipalId
from nexus_ai_agent.config.settings import get_settings
from nexus_ai_agent.llm.fake_llm import FakeLLMProvider
from nexus_ai_agent.llm.provider import LLMProvider
from nexus_ai_agent.memory.long_term import LongTermMemory, is_private_audience, memory_scope_id
from nexus_ai_agent.orchestration.router import classify_intent, select_persona
from nexus_ai_agent.orchestration.state import NexusState
from nexus_ai_agent.tools.registry import ToolRegistry

#: What the user is told when the deployment has no LLM provider configured.
#:
#: A deployment with no provider key runs on ``FakeLLMProvider``, whose answer
#: (``"[FAKE] Response to: ..."``) cannot be parsed as a JSON safety verdict, so
#: moderation fails closed -- correctly -- and the user used to be told
#: "I cannot respond to that.", a *content* refusal for a *configuration* fault.
#: This message names the real cause and asks for nothing from the user.
CONFIGURATION_MESSAGE = "⚙️ سرویس هوش مصنوعی پیکربندی نشده است. لطفاً بعداً تلاش کنید."

#: The reason string handed to moderation when a deployment is offline.  Not a
#: policy verdict: it records that no model was available to *be* moderated.
OFFLINE_PROVIDER_REASON = "offline provider: FakeLLMProvider is the active model"


async def _router_node(state: NexusState) -> NexusState:
    last_user = state["messages"][-1]["content"] if state.get("messages") else ""
    intent = cast(Literal["chat", "task", "memory", "unknown"], classify_intent(last_user))
    persona = select_persona(last_user)
    return {
        **state,
        "intent": intent,
        "active_persona": persona,
        "turn_count": int(state.get("turn_count", 0)) + 1,
        # Every turn re-derives memory_context from scratch: values supplied by
        # the caller, a checkpoint replay or a resume must never survive into a
        # prompt.  The reader (when it runs) overwrites this explicitly; if it
        # fails or is not authorized, the context stays empty — fail closed.
        "memory_context": "",
    }


async def _memory_reader(long_term_memory: LongTermMemory, state: NexusState) -> NexusState:
    last = state["messages"][-1]["content"] if state.get("messages") else ""
    try:
        # Personal long-term memory is scoped per user — never by the shared
        # conversation key.  A missing identity fails closed (empty context).
        # Disclosure additionally requires a provable private audience: in a
        # group the prompt context is shared by every member, so personal
        # memory is never injected there.
        scope = memory_scope_id(state.get("user_id"))
        if scope is None or not is_private_audience(state.get("chat_id"), state.get("user_id")):
            state["memory_context"] = ""
            return state
        results = await long_term_memory.search(scope, last, top_k=3)
        state["memory_context"] = await long_term_memory.format_context(results)
    except Exception:
        # Store failure, bad identity data, format error — anything — leaves
        # the context empty.  Every branch OVERWRITES the incoming value (never
        # setdefault): a checkpoint-hydrated or caller-supplied context must not
        # survive any failure (CodeRabbit 4236380409).
        state["memory_context"] = ""
    return state


async def _chat_agent(llm: LLMProvider, state: NexusState) -> NexusState:
    # Legacy helper mirroring the deleted ``agents/chat_agent.py`` module.
    # ``compile_graph`` wires the persona nodes instead, but any future caller
    # of this helper must still carry the real principal into the quota seam.
    messages = state.get("messages", [])[-10:]
    memory_context = state.get("memory_context", "")
    prompt = "\n".join([f"{m['role']}: {m['content']}" for m in messages])
    system = f"You are NEXUS, a helpful AI assistant.\nContext from memory: {memory_context}"
    state["response"] = await llm.generate(
        prompt=prompt, system=system, user_id=state.get("user_id") or None
    )
    return state


async def _planner_agent(
    llm: LLMProvider,
    state: NexusState,
    tool_registry: ToolRegistry | None = None,
) -> NexusState:
    existing_task = state.get("current_task")
    if existing_task and existing_task.get("steps"):
        return state

    # Deterministic plan with tool detection
    user_msg = state.get("messages", [])[-1]["content"] if state.get("messages") else ""
    action = user_msg or "No-op"

    selected_tool = None
    if tool_registry:
        for tool_name in tool_registry._tools:
            if tool_name in user_msg.lower():
                selected_tool = tool_name
                break

    steps: list[dict[str, Any]] = [
        {
            "id": 1,
            "action": action,
            "tool": selected_tool,
            "status": "pending",
        }
    ]
    plan: dict[str, Any] = {
        "goal": user_msg,
        "steps": steps,
    }
    state["current_task"] = plan
    state["response"] = f"Plan created with {len(steps)} step(s): {action}"
    return state


async def _executor_agent(
    state: NexusState,
    tool_registry: ToolRegistry | None = None,
    *,
    principal: PrincipalId | None = None,
    granted_capabilities: AbstractSet[str] | None = None,
) -> NexusState:
    task = state.get("current_task") or {}
    steps = task.get("steps", [])
    first_pending = next((s for s in steps if s.get("status") == "pending"), None)
    if not first_pending:
        state["tool_results"] = state.get("tool_results", [])
        return state

    def _confirmation_refusal(tool_name: str) -> NexusState:
        """Typed, truthful refusal for a tool that the registry did not run."""
        error_code = "confirmation_required"
        message = f"Confirmation required before tool '{tool_name}' can run. The tool did not run."
        first_pending["status"] = "failed"
        state["tool_results"] = state.get("tool_results", []) + [
            {
                "step_id": first_pending.get("id"),
                "tool": tool_name,
                "success": False,
                "error_code": error_code,
                "output": message,
                "error": message,
            }
        ]
        state["error"] = f"{error_code}: {message}"
        state["response"] = message
        state["current_task"] = task
        return state

    tool_name = first_pending.get("tool")
    if tool_registry and tool_name:
        tool_inputs = first_pending.get("inputs", {})
        # A confirmation is an explicit, one-shot boolean attached to THIS
        # pending step by a trusted caller; it is never inferred from free text.
        confirmed = first_pending.pop("confirmed", None) is True
        policy = {"confirmed": True} if confirmed else None
        try:
            if principal is not None or granted_capabilities is not None:
                res = await tool_registry.run(
                    tool_name,
                    tool_inputs,
                    policy=policy,
                    principal=principal,
                    granted_capabilities=granted_capabilities,
                )
            else:
                res = await tool_registry.run(tool_name, tool_inputs, policy=policy)
            if res.get("needs_confirmation"):
                # The registry's GUARDED refusal has no "success" key.  The
                # tool body did not run, so never emit an "executed" claim.
                return _confirmation_refusal(tool_name)

            is_success = res.get("success") is True
            first_pending["status"] = "done" if is_success else "failed"
            output_text = res.get("output", "") or res.get("error", "")
            tool_result: dict[str, Any] = {
                "step_id": first_pending.get("id"),
                "tool": tool_name,
                "success": is_success,
                "output": output_text,
            }
            if not is_success:
                error_code = res.get("error_code") or "tool_failure"
                tool_result["error_code"] = error_code
                if res.get("published") is True:
                    tool_result["published"] = True
                    tool_result["retryable"] = False
                    if "stage" in res:
                        tool_result["stage"] = res["stage"]
                elif res.get("reconcile_required") is True:
                    tool_result["published"] = None
                    tool_result["retryable"] = False
                    tool_result["reconcile_required"] = True
                    if "stage" in res:
                        tool_result["stage"] = res["stage"]
            state["tool_results"] = state.get("tool_results", []) + [tool_result]
            if is_success:
                state["response"] = output_text or f"Tool {tool_name} executed."
            else:
                # A failed tool with empty output must not become "executed.".
                state["response"] = (
                    res.get("error")
                    or output_text
                    or f"Tool {tool_name} did not complete successfully."
                )
                state["error"] = f"{tool_result['error_code']}: {state['response']}"
        except Exception as e:  # noqa: BLE001 - command boundary reports failures
            first_pending["status"] = "failed"
            state["tool_results"] = state.get("tool_results", []) + [
                {
                    "step_id": first_pending.get("id"),
                    "tool": tool_name,
                    "success": False,
                    "error_code": "tool_exception",
                    "output": str(e),
                    "error": str(e),
                }
            ]
            state["error"] = f"tool_exception: {e}"
            state["response"] = f"Failed to execute {tool_name}: {e}"
    else:
        # A plan without a registered executable tool is not an execution.
        # Returning success here used to create a fake-success result for
        # unsupported operations. Keep the step failed and expose a stable
        # typed refusal so callers can distinguish it from a successful run.
        error_code = "unsupported_operation"
        message = "No registered executable tool was selected for this task."
        first_pending["status"] = "failed"
        state["tool_results"] = state.get("tool_results", []) + [
            {
                "step_id": first_pending.get("id"),
                "success": False,
                "error_code": error_code,
                "output": message,
                "error": message,
            }
        ]
        state["error"] = f"{error_code}: {message}"
        state["response"] = message

    state["current_task"] = task
    return state


async def _memory_writer(
    state: NexusState,
    long_term_memory: LongTermMemory | None = None,
) -> NexusState:
    # Persist short turn-level state updates.
    response = state.get("response", "")
    if response:
        state["messages"] = state.get("messages", []) + [{"role": "assistant", "content": response}]

    # Store turn into durable long-term memory for semantic recall across
    # sessions — scoped to the speaking user's personal memory.  The shared
    # conversation key (thread_id) is never a memory scope: in a group chat it
    # would hand one member's turns to every other member.  No valid identity
    # ⇒ fail closed (no write, no shared fallback).
    scope = memory_scope_id(state.get("user_id"))
    messages = state.get("messages", [])
    # P1-E consent gate: the effective per-user decision travels in the state
    # from the message handler (P0-7).  Only an explicit ``True`` with the live
    # feature switch on may store; an absent, denied or malformed value fails
    # closed, and a stale/checkpointed granted value cannot write while
    # ``NEXUS_AI_MEMORY_ENABLED`` is false.
    if (
        long_term_memory
        and scope
        and state.get("memory_consent") is True
        and get_settings().ai_memory_enabled
        and len(messages) >= 2
    ):
        last_user = next((m["content"] for m in reversed(messages) if m.get("role") == "user"), "")
        if last_user and response:
            try:
                turn_text = f"User: {last_user}\nAssistant: {response}"
                await long_term_memory.store(scope, turn_text)
            except Exception:
                pass  # Fail-safe: memory write failures never abort the conversation
    return state


def offline_reason(llm: LLMProvider) -> str | None:
    """Return why ``llm`` can only answer as the offline fake, else ``None``.

    The rule, stated once so no caller re-derives it: **a deployment is offline
    only when no real model exists anywhere in the provider it was built with.**

    ``build_llm_provider`` composes two shapes:

    * ``FakeLLMProvider()`` -- nothing configured, no model at all;
    * ``FallbackProvider(primary=<real chain>, fallback=FakeLLMProvider())`` --
      the *normal* production topology.  Every configured deployment carries a
      fake in its wrapper graph so the router has somewhere to degrade to.

    So a fake in the fallback slot proves nothing.  This function looks through
    ``FallbackProvider`` to its ``primary`` and asks the same question there;
    only a fake in the *primary* seat -- with no real model behind it -- means
    the deployment is unconfigured.  Anything else is reported as configured:

    * a real, possibly busy or rate-limited provider is still a configured one,
      and a transient outage must not be relabelled a permanent misconfiguration;
    * an unrecognised provider type is *not* assumed to be a fake.  Guessing
      "offline" there would skip moderation for a provider nobody inspected, so
      the unknown case takes the moderating path.

    The check is a property of the object graph, never a probe request: asking
    the provider would spend quota and could itself fail.
    """
    seen: set[int] = set()
    current: object | None = llm
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, FakeLLMProvider):
            return OFFLINE_PROVIDER_REASON
        # ``FallbackProvider`` exposes ``primary``; anything else ends the walk.
        current = getattr(current, "primary", None)
    return None


def build_moderation_node(
    llm: LLMProvider,
) -> Callable[[NexusState], Coroutine[Any, Any, NexusState]]:
    """The moderation step for ``llm``, extracted so it is testable on its own.

    Behaviour per provider state:

    * **empty response** -- nothing was generated, nothing to moderate.  The
      state passes through untouched (no ``moderation_skipped_reason``).
    * **offline deployment** -- there is no model output to moderate: the
      ``[FAKE]`` string is not user-generated content, so no policy question is
      being asked.  The user is shown :data:`CONFIGURATION_MESSAGE` and the
      state records *why* moderation did not run.  ``moderation_passed`` is True
      because no policy objection exists -- the separate
      ``moderation_skipped_reason`` field is what distinguishes "nothing to
      moderate" from "moderated and passed".
    * **anything else** -- real moderation runs, unchanged, and fails closed
      exactly as before.
    """

    async def moderation_node(state: NexusState) -> NexusState:
        resp = state.get("response", "")
        if not resp:
            return {**state, "moderation_passed": True}
        reason = offline_reason(llm)
        if reason is not None:
            return {
                **state,
                "response": CONFIGURATION_MESSAGE,
                "moderation_passed": True,
                "moderation_skipped_reason": reason,
            }
        phi = PhiAgent(llm)
        result = await phi.moderate(resp, user_id=state.get("user_id") or None)
        if not result.get("safe", True):
            return {**state, "response": "I cannot respond to that.", "moderation_passed": False}
        return {**state, "moderation_passed": True}

    return moderation_node


def compile_graph(
    llm: LLMProvider,
    checkpointer: Any,
    long_term_memory: LongTermMemory,
    tool_registry: ToolRegistry,
    *,
    authorization_provider: (
        Callable[[NexusState], tuple[PrincipalId | None, AbstractSet[str] | None]] | None
    ) = None,
) -> Any:
    _ = tool_registry  # tool wiring is used by executor/planner in later phases

    # Persona cores
    phi = PhiAgent(llm)
    qwen = QwenAgent(llm)
    gemma = GemmaAgent(llm)

    # Built once per graph: the classifier walks the provider object graph, so
    # the answer cannot change between requests, and no probe call is made.
    _moderation_node = build_moderation_node(llm)

    graph: StateGraph[NexusState] = StateGraph(NexusState)

    async def planner_node(state: NexusState) -> NexusState:
        return await _planner_agent(llm, state, tool_registry=tool_registry)

    async def memory_reader_task_node(state: NexusState) -> NexusState:
        return await _memory_reader(long_term_memory, state)

    async def memory_reader_chat_node(state: NexusState) -> NexusState:
        return await _memory_reader(long_term_memory, state)

    async def phi_node(state: NexusState) -> NexusState:
        return await phi.run(state)

    async def qwen_node(state: NexusState) -> NexusState:
        return await qwen.run(state)

    async def gemma_node(state: NexusState) -> NexusState:
        return await gemma.run(state)

    async def moderation_node(state: NexusState) -> NexusState:
        return await _moderation_node(state)

    def route_intent(state: NexusState) -> str:
        intent = state.get("intent", "chat")
        if intent == "task":
            return "memory_reader_task"
        if intent == "memory":
            return "memory_reader_chat"
        return "route_persona"

    def route_persona(state: NexusState) -> str:
        p = state.get("active_persona", "gemma")
        if p == "qwen":
            return "qwen_agent"
        if p == "phi":
            return "phi_agent"
        return "gemma_agent"

    async def executor_agent_node(state: NexusState) -> NexusState:
        principal: PrincipalId | None = None
        granted_capabilities: AbstractSet[str] | None = None
        if authorization_provider is not None:
            try:
                provided = authorization_provider(state)
                if not isinstance(provided, tuple) or len(provided) != 2:
                    raise TypeError("authorization_provider must return a 2-tuple")
                principal, granted_capabilities = provided
            except Exception:  # noqa: BLE001 - fail closed without leaking backend details
                task = state.get("current_task") or {}
                steps = task.get("steps", [])
                pending = next((s for s in steps if s.get("status") == "pending"), None)
                if pending is not None:
                    pending["status"] = "failed"
                message = "Authorization check failed."
                state["tool_results"] = state.get("tool_results", []) + [
                    {
                        "step_id": pending.get("id") if pending is not None else None,
                        "tool": pending.get("tool") if pending is not None else None,
                        "success": False,
                        "error_code": "authorization_error",
                        "output": message,
                        "error": message,
                    }
                ]
                state["error"] = f"authorization_error: {message}"
                state["response"] = message
                state["current_task"] = task
                return state
        return await _executor_agent(
            state,
            tool_registry=tool_registry,
            principal=principal,
            granted_capabilities=granted_capabilities,
        )

    async def memory_writer_node(state: NexusState) -> NexusState:
        return await _memory_writer(state, long_term_memory=long_term_memory)

    graph.add_node("router", _router_node)
    graph.add_node("memory_reader_task", memory_reader_task_node)
    graph.add_node("memory_reader_chat", memory_reader_chat_node)
    graph.add_node("planner_agent", planner_node)
    graph.add_node("executor_agent", executor_agent_node)
    graph.add_node("route_persona", lambda s: s)
    graph.add_node("phi_agent", phi_node)
    graph.add_node("qwen_agent", qwen_node)
    graph.add_node("gemma_agent", gemma_node)
    graph.add_node("moderation", moderation_node)
    graph.add_node("memory_writer", memory_writer_node)

    graph.add_edge(START, "router")
    graph.add_conditional_edges(
        "router",
        route_intent,
        {
            "memory_reader_task": "memory_reader_task",
            "memory_reader_chat": "memory_reader_chat",
            "route_persona": "route_persona",
        },
    )

    graph.add_edge("memory_reader_chat", "route_persona")
    graph.add_conditional_edges(
        "route_persona",
        route_persona,
        {
            "qwen_agent": "qwen_agent",
            "phi_agent": "phi_agent",
            "gemma_agent": "gemma_agent",
        },
    )

    graph.add_edge("phi_agent", "moderation")
    graph.add_edge("qwen_agent", "moderation")
    graph.add_edge("gemma_agent", "moderation")

    graph.add_edge("moderation", "memory_writer")

    graph.add_edge("memory_reader_task", "planner_agent")
    graph.add_edge("planner_agent", "executor_agent")
    graph.add_edge("executor_agent", "moderation")
    graph.add_edge("memory_writer", END)

    return graph.compile(checkpointer=checkpointer)
