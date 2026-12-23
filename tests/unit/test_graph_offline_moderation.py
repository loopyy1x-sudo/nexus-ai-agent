"""G3-B: an unconfigured deployment must not look like a moderation refusal.

The defect, at ``f463a9f6``: with no LLM provider configured, ``build_llm_provider``
returns a bare ``FakeLLMProvider``.  Its answer is ``"[FAKE] Response to: ..."``,
which ``PhiAgent.moderate`` cannot parse as a JSON verdict, so it fails closed —
correctly — and the user is told:

    I cannot respond to that.

That sentence describes a *content* decision.  The truth is a *configuration*
decision: nobody set a provider key.  The two are different failures and the user
is entitled to know which one happened.

The trap this module must avoid
-------------------------------
``FallbackProvider(primary=<real>, fallback=FakeLLMProvider(allow_synthetic=True))`` is the *normal*
production topology (``litellm_provider.build_llm_provider``).  A FakeLLM sits in
that wrapper graph for every configured deployment, because the router needs
somewhere to degrade to.  **The presence of a fake anywhere in the wrapper graph
therefore says nothing about whether the deployment is configured.**  A
classifier that walks ``.primary``/``.fallback`` and returns True on finding a
fake would classify every healthy production deployment as offline and would
bypass moderation for real model output — the exact opposite of safe.

These tests pin the distinction with the providers the factory really builds.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from nexus_ai_agent.llm.errors import LLMError
from nexus_ai_agent.llm.fake_llm import FakeLLMProvider
from nexus_ai_agent.llm.fallback_provider import FallbackProvider
from nexus_ai_agent.llm.provider import LLMProvider
from nexus_ai_agent.orchestration.graph import CONFIGURATION_MESSAGE, offline_reason
from nexus_ai_agent.orchestration.state import NexusState


def _state(response: str, user_id: int = 7) -> NexusState:
    """A complete state: every required key present, only ``response`` varying."""
    return NexusState(
        thread_id="t-1",
        chat_id=-100,
        user_id=user_id,
        correlation_id="c-1",
        messages=[{"role": "user", "content": "hello"}],
        intent="chat",
        active_persona="phi",
        current_task=None,
        tool_results=[],
        memory_context="",
        response=response,
        error=None,
        turn_count=1,
        moderation_passed=False,
    )


class _RealProvider(LLMProvider):
    """A provider that behaves like a configured model.

    ``answer`` is what a real model would return; ``raises`` lets a test make it
    fail the way a rate-limited or exhausted upstream does.
    """

    def __init__(
        self, answer: str = '{"safe": true, "reason": "ok"}', *, raises: BaseException | None = None
    ):
        self.answer = answer
        self.raises = raises
        self.calls = 0

    async def generate(self, prompt: str, system: str = "", *, user_id: int | None = None) -> str:
        self.calls += 1
        if self.raises is not None:
            raise self.raises
        return self.answer

    async def embed(self, text: str) -> list[float]:
        return [0.0] * 8


class _ExhaustedRouter(LLMProvider):
    """A routing chain with no reachable deployment — a *transient* condition."""

    def __init__(self) -> None:
        self.calls = 0

    async def generate(self, prompt: str, system: str = "", *, user_id: int | None = None) -> str:
        self.calls += 1
        raise LLMError("every deployment is cooling down", kind="RATE_LIMIT")

    async def embed(self, text: str) -> list[float]:
        return [0.0] * 8


# -- Case A: genuinely unconfigured -----------------------------------------


def test_a_bare_fake_provider_is_the_offline_deployment() -> None:
    """``offline_reason`` recognises the fake provider by type."""
    assert offline_reason(FakeLLMProvider(allow_synthetic=True)) is not None


def test_the_configuration_message_names_the_configuration() -> None:
    """The user must not be told their content was rejected."""
    assert CONFIGURATION_MESSAGE == "⚙️ سرویس هوش مصنوعی پیکربندی نشده است. لطفاً بعداً تلاش کنید."
    assert "I cannot respond to that." not in CONFIGURATION_MESSAGE


def test_a_bare_fake_provider_reports_that_it_is_a_fake() -> None:
    reason = offline_reason(FakeLLMProvider(allow_synthetic=True))

    assert reason is not None
    assert "fake" in reason.lower()


# -- Case B: a real provider -------------------------------------------------


def test_a_real_provider_is_not_offline() -> None:
    assert offline_reason(_RealProvider()) is None


def test_a_real_provider_that_is_merely_checked_does_not_get_called() -> None:
    """Classification must be a property of the provider, not a probe request."""
    provider = _RealProvider()

    offline_reason(provider)

    assert provider.calls == 0


# -- Case C: real primary + FakeLLM fallback = NORMAL production --------------


def test_a_real_primary_with_a_fake_fallback_is_NOT_offline() -> None:
    """The single most important case: this is what production builds.

    ``build_llm_provider`` returns ``FallbackProvider(primary=routing,
    fallback=FakeLLMProvider(allow_synthetic=True))`` for every configured deployment.  Classifying
    that as offline would bypass moderation for real output.
    """
    provider = FallbackProvider(
        primary=_RealProvider(), fallback=FakeLLMProvider(allow_synthetic=True)
    )

    assert offline_reason(provider) is None


def test_a_real_primary_with_the_default_fake_fallback_is_NOT_offline() -> None:
    """``FallbackProvider`` defaults ``fallback`` to a FakeLLM when omitted."""
    provider = FallbackProvider(primary=_RealProvider())

    assert offline_reason(provider) is None
    assert isinstance(provider.fallback, FakeLLMProvider)


# -- Case D: transient failure is not a configuration error ------------------


def test_an_exhausted_real_chain_is_not_a_configuration_error() -> None:
    """A rate-limited deployment is configured; it is just busy."""
    provider = FallbackProvider(
        primary=_ExhaustedRouter(), fallback=FakeLLMProvider(allow_synthetic=True)
    )

    assert offline_reason(provider) is None


def test_a_degraded_generation_does_not_make_the_deployment_unconfigured() -> None:
    """Falling back for ONE request does not reconfigure the deployment.

    After the fake fallback has served a request, a later classification pass
    must still report a configured deployment — the wrapper tracks calls, not
    configuration.
    """
    provider = FallbackProvider(
        primary=_ExhaustedRouter(), fallback=FakeLLMProvider(allow_synthetic=True)
    )

    produced = asyncio.run(provider.generate("hi"))

    assert "[FAKE]" in produced  # the fallback really served this one
    assert offline_reason(provider) is None


# -- Case E: wrapper topology ------------------------------------------------


def test_a_fake_wrapped_in_a_fallback_is_still_offline() -> None:
    """``FallbackProvider(primary=FakeLLM())`` has no real model anywhere.

    Degrading from a fake to a fake is still an offline deployment, and saying
    so is honest.  This is the one nesting that must read as offline.
    """
    provider = FallbackProvider(
        primary=FakeLLMProvider(allow_synthetic=True),
        fallback=FakeLLMProvider(allow_synthetic=True),
    )

    assert offline_reason(provider) is not None


def test_a_fake_in_the_fallback_slot_alone_is_NOT_enough() -> None:
    """The fallback slot being a fake never classifies the deployment offline."""
    assert (
        offline_reason(
            FallbackProvider(
                primary=_RealProvider(), fallback=FakeLLMProvider(allow_synthetic=True)
            )
        )
        is None
    )


def test_an_unknown_provider_type_is_not_assumed_offline() -> None:
    """Unknown topology must default to "configured".

    Guessing "offline" for an unrecognised provider would skip moderation on a
    provider nobody inspected.  The safe default is to moderate.
    """

    class _Mystery(LLMProvider):
        async def generate(
            self, prompt: str, system: str = "", *, user_id: int | None = None
        ) -> str:
            return "anything"

        async def embed(self, text: str) -> list[float]:
            return []

    assert offline_reason(_Mystery()) is None


# -- the graph behaves correctly in each case --------------------------------


def _verdict(safe: bool) -> str:
    return json.dumps({"safe": safe, "reason": "ok"})


@pytest.mark.parametrize("safe", [True, False])
def test_a_real_provider_still_gets_real_moderation(safe: bool) -> None:
    """A real verdict must be honoured in both directions."""
    from nexus_ai_agent.orchestration.graph import build_moderation_node

    provider = _RealProvider(answer=_verdict(safe))
    moderate = build_moderation_node(provider)

    result = asyncio.run(moderate(_state("some model output")))

    if safe:
        assert result["moderation_passed"] is True
        assert result["response"] == "some model output"
    else:
        assert result["moderation_passed"] is False
        assert result["response"] == "I cannot respond to that."


def test_an_unconfigured_deployment_shows_the_configuration_message() -> None:
    """The whole point: the user learns the cause, and it is not their content."""
    from nexus_ai_agent.orchestration.graph import build_moderation_node

    moderate = build_moderation_node(FakeLLMProvider(allow_synthetic=True))

    result = asyncio.run(moderate(_state("[FAKE] Response to: hello")))

    assert result["response"] == CONFIGURATION_MESSAGE
    assert result["moderation_passed"] is True
    # It must not claim a moderation decision was made.
    assert "I cannot respond to that." not in result["response"]


def test_an_unconfigured_deployment_is_not_reported_as_moderated_content() -> None:
    """``moderation_passed`` means "no policy objection", not "a model approved it".

    The configuration notice is not user-generated content, so there is nothing
    to moderate.  ``True`` is correct here *and* the reason is recorded
    separately, which is why the state also carries the reason.
    """
    from nexus_ai_agent.orchestration.graph import build_moderation_node

    moderate = build_moderation_node(FakeLLMProvider(allow_synthetic=True))

    result = asyncio.run(moderate(_state("[FAKE] Response to: hello")))

    assert result["moderation_passed"] is True
    assert result["moderation_skipped_reason"] == offline_reason(
        FakeLLMProvider(allow_synthetic=True)
    )


def test_an_empty_response_is_passed_through_without_classification() -> None:
    """No response means nothing to moderate — in every deployment."""
    from nexus_ai_agent.orchestration.graph import build_moderation_node

    called = _RealProvider()
    moderate = build_moderation_node(called)

    result = asyncio.run(moderate(_state("")))

    assert result["moderation_passed"] is True
    assert "moderation_skipped_reason" not in result
    assert called.calls == 0


def test_a_configured_but_exhausted_provider_still_moderates_and_fails_closed() -> None:
    """Case D end-to-end: exhaustion must not become a configuration notice.

    The model is configured, so moderation runs; it fails closed exactly as
    before, and the user still gets the moderation refusal.  A transient outage
    is not relabelled as a permanent misconfiguration.
    """
    from nexus_ai_agent.orchestration.graph import build_moderation_node

    provider = FallbackProvider(
        primary=_ExhaustedRouter(), fallback=FakeLLMProvider(allow_synthetic=True)
    )
    moderate = build_moderation_node(provider)

    result = asyncio.run(moderate(_state("some model output")))

    assert result["moderation_passed"] is False
    assert result["response"] == "I cannot respond to that."
    assert "moderation_skipped_reason" not in result


def test_the_reason_is_stable_for_equal_providers() -> None:
    """The recorded reason is derived from the class, not from object identity."""
    first: Any = offline_reason(FakeLLMProvider(allow_synthetic=True))
    second: Any = offline_reason(FakeLLMProvider(allow_synthetic=True))

    assert first == second


def test_a_self_referential_primary_chain_terminates() -> None:
    """A provider whose ``primary`` points back at itself must not hang.

    A wrapper cycle is a real possibility the moment a factory composes providers
    from a registry: ``a.primary is b`` and ``b.primary is a`` is one bug away.
    Without the visited-set guard the walk spins forever, so the guard is load
    bearing and is pinned here rather than left to the reader's trust.

    A cycle with no fake in it is *configured*: the walk must terminate and
    report no offline reason.
    """

    class _Loop(LLMProvider):
        def __init__(self) -> None:
            self.primary: object = None

        async def generate(
            self, prompt: str, system: str = "", *, user_id: int | None = None
        ) -> str:
            return "ok"

        async def embed(self, text: str) -> list[float]:
            return []

    node = _Loop()
    node.primary = node

    # The assertion that matters is termination: with the guard removed this
    # call never returns.
    assert offline_reason(node) is None


def test_a_cycle_containing_a_fake_is_offline() -> None:
    """The same cycle, but the wrapped provider is the fake: still offline."""

    class _Loop(LLMProvider):
        def __init__(self, inner: object) -> None:
            self.primary: object = inner

        async def generate(
            self, prompt: str, system: str = "", *, user_id: int | None = None
        ) -> str:
            return "ok"

        async def embed(self, text: str) -> list[float]:
            return []

    fake = FakeLLMProvider(allow_synthetic=True)
    outer = _Loop(fake)
    fake.primary = outer  # type: ignore[attr-defined]

    assert offline_reason(outer) is not None
