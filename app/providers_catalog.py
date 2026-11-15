"""The free model providers this operator can use, and how to get each key.

One place that answers "which free models work, and where do I sign up?". The
Settings screen renders this list, so the operator sees the real options rather
than having to know which providers exist.

Two deliberate choices:

  * Every entry links to the provider's own key page. A third-party blog's
    instructions go stale and can point somewhere that is not the provider; the
    console URL does not.
  * No rate-limit numbers are hardcoded. Free-tier quotas change without notice
    and a stale figure is worse than none, so `limits_url` points at the page
    that is always current, and `note` says only what is stable about the plan.

`configured` is computed from the live settings, so the screen shows what is
actually usable now rather than what is merely possible.
"""
from __future__ import annotations

from typing import Any

# Ordered best-first: the list is read top-down as "try these in order".
# `quality` matches the gateway's ranking so the two never disagree.
CATALOG: list[dict[str, Any]] = [
    {
        "name": "groq",
        "label": "Groq",
        "model": "openai/gpt-oss-120b",
        "key_env": "GROQ_API_KEY",
        "settings_field": "groq_api_key",
        "quality": 80,
        "signup_url": "https://console.groq.com/keys",
        "limits_url": "https://console.groq.com/docs/rate-limits",
        "note": "Free tier, no card. Very fast open-weight models. The strongest "
                "free option for report writing; the rate limit is per model.",
        "recommended": True,
    },
    {
        "name": "cerebras",
        "label": "Cerebras",
        "model": "llama3.1-8b",
        "key_env": "CEREBRAS_API_KEY",
        "settings_field": "cerebras_api_key",
        "quality": 85,
        "signup_url": "https://cloud.cerebras.ai/",
        "limits_url": "https://inference-docs.cerebras.ai/support/rate-limits",
        "note": "Free tier, no card. Extremely fast inference; daily token quota "
                "rather than a request quota.",
        "recommended": True,
    },
    {
        "name": "gemini",
        "label": "Google Gemini",
        "model": "gemini-2.0-flash",
        "key_env": "GEMINI_API_KEY",
        "settings_field": "gemini_api_key",
        "quality": 90,
        "signup_url": "https://aistudio.google.com/app/apikey",
        "limits_url": "https://ai.google.dev/gemini-api/docs/rate-limits",
        "note": "Free tier from Google AI Studio, no card. Large context, strong "
                "reasoning. Free-tier prompts may be used to improve their models.",
        "recommended": True,
    },
    {
        "name": "github",
        "label": "GitHub Models",
        "model": "gpt-4o-mini",
        "key_env": "GITHUB_MODELS_TOKEN",
        "settings_field": "github_models_token",
        "quality": 82,
        "signup_url": "https://github.com/settings/tokens",
        "limits_url": "https://docs.github.com/en/github-models",
        "note": "Free with any GitHub account. Use a classic token with the "
                "'models:read' scope. Low per-request quota.",
    },
    {
        "name": "mistral",
        "label": "Mistral",
        "model": "mistral-small-latest",
        "key_env": "MISTRAL_API_KEY",
        "settings_field": "mistral_api_key",
        "quality": 75,
        "signup_url": "https://console.mistral.ai/api-keys",
        "limits_url": "https://docs.mistral.ai/deployment/laplateforme/tier/",
        "note": "Free 'experiment' tier that requires phone verification.",
    },
    {
        "name": "openrouter",
        "label": "OpenRouter",
        "model": "meta-llama/llama-3.3-70b-instruct:free",
        "key_env": "OPENROUTER_API_KEY",
        "settings_field": "openrouter_api_key",
        "quality": 70,
        "signup_url": "https://openrouter.ai/keys",
        "limits_url": "https://openrouter.ai/docs/api-reference/limits",
        "note": "Aggregator. Several models are free (their name ends ':free'); "
                "the free pool shares a daily request cap.",
    },
    {
        "name": "pollinations",
        "label": "Pollinations (keyless)",
        "model": "openai-fast",
        "key_env": "POLLINATIONS_TOKEN",
        "settings_field": "pollinations_token",
        "quality": 20,
        "signup_url": "",
        "limits_url": "https://github.com/pollinations/pollinations",
        "note": "Works with no key at all, which is why it is the default. A small "
                "model with a strict per-IP throttle; a token raises the limit. "
                "Treat it as a fallback, not a primary.",
        "keyless": True,
    },
    {
        "name": "openai",
        "label": "OpenAI (paid)",
        "model": "gpt-4o-mini",
        "key_env": "OPENAI_API_KEY",
        "settings_field": "openai_api_key",
        "quality": 100,
        "signup_url": "https://platform.openai.com/api-keys",
        "limits_url": "https://platform.openai.com/docs/guides/rate-limits",
        "note": "PAID. Only used if you add a key, and it outranks every free "
                "provider. Nothing here spends money without your key.",
        "paid": True,
    },
]


def catalog_with_status(provider_status: dict[str, bool]) -> list[dict[str, Any]]:
    """The catalog, each entry marked configured/unconfigured from live settings."""
    out: list[dict[str, Any]] = []
    for entry in CATALOG:
        item = dict(entry)
        item["configured"] = bool(provider_status.get(entry["name"]))
        out.append(item)
    return out
