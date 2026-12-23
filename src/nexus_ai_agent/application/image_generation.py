"""Composition for the bot and queue: settings stay outside the provider pack.

Offline is the default: no image provider is selected until an operator names one
explicitly (``NEXUS_IMAGE_GEN_PROVIDER``), so a fresh install never reaches the
network by accident.
"""

from functools import lru_cache

from nexus_ai_agent.config.settings import get_settings
from nexus_ai_agent.creative.image_gen import ImageGenProvider
from nexus_ai_agent.creative.image_gen.gemini_adapter import GeminiAdapter
from nexus_ai_agent.creative.image_gen.pollinations_adapter import PollinationsAdapter
from nexus_ai_agent.creative.image_gen.provider import ImageGenerationError


class OnlineProviderNotEnabled(ImageGenerationError):
    """No image provider was selected, or the selected one is not wired yet."""

    error_code = "ONLINE_PROVIDER_NOT_ENABLED"


@lru_cache(maxsize=1)
def get_image_gen_provider() -> ImageGenProvider:
    """One provider/cache for this process; operator changes require a restart."""
    settings = get_settings()
    provider = settings.image_gen_provider
    if provider == "gemini":
        return GeminiAdapter(
            api_key=settings.creative_gemini_api_key or "",
            paid_tier=settings.image_gen_paid_tier,
            model=settings.image_gen_model,
            estimated_cost_usd=settings.image_gen_estimated_cost_usd,
        )
    if provider == "pollinations":
        return PollinationsAdapter()
    raise OnlineProviderNotEnabled(
        f"image provider {provider!r} is not enabled: set NEXUS_IMAGE_GEN_PROVIDER to "
        "'pollinations' or 'gemini' and record the online/data consent"
    )
