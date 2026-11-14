"""Provider-agnostic model gateway.

Order of preference:
  1. Deterministic code (never reaches here; the orchestrator uses tools for maths).
  2. Pollinations - keyless, OpenAI-compatible, zero configuration.
  3. Any OpenAI-compatible provider the user configured with a key
     (Groq, Gemini OpenAI-compat, OpenRouter, OpenAI, or a custom base URL).

Guarantees:
  * credentials never leave the server;
  * bounded retries with backoff and jitter;
  * explicit rate-limit (429) handling with Retry-After respect;
  * provider fallback when a provider fails;
  * structured-output validation helper;
  * honest errors - we never fabricate a completion.
"""
from __future__ import annotations

import asyncio
import json
import random
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx

from .config import Settings

# A single keyless provider may be briefly rate limited; wait this long at most.
MAX_RATE_LIMIT_WAIT = 75.0


class ModelError(RuntimeError):
    """Raised when no provider could produce a completion."""

    def __init__(self, message: str, *, provider: str = "", retryable: bool = True):
        super().__init__(message)
        self.provider = provider
        self.retryable = retryable


@dataclass
class Completion:
    text: str
    provider: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    raw: dict[str, Any] | None = None


@dataclass
class ProviderSpec:
    name: str
    base_url: str
    model: str
    api_key: str = ""
    keyless: bool = False
    # Reasoning models (gpt-oss and similar) spend the token budget on hidden
    # reasoning before writing any answer. With a tight max_tokens they return
    # empty content and finish_reason "length". Asking for low effort keeps them
    # inside the budget; see _call_once.
    reasoning: bool = False
    # Higher wins. The order providers are tried in is decided by this, so a
    # stronger free model is used first and a weaker one only as a fallback.
    quality: int = 50


# Reasoning models that must be asked to think briefly, or they return nothing.
_REASONING_MODEL_MARKERS = ("gpt-oss", "o1", "o3", "o4", "deepseek-r1", "reasoning")


class ModelGateway:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._client: httpx.AsyncClient | None = None
        # provider name -> unix time until which the provider should be skipped
        self._cooldown: dict[str, float] = {}
        self._last_call: dict[str, float] = {}
        # Optional callback(provider, model, prompt_tokens, completion_tokens, ok, detail)
        self.usage_sink: Any = None

    def _record(self, comp: Completion, ok: bool = True, detail: str = "") -> None:
        if self.usage_sink is None:
            return
        try:
            self.usage_sink(comp.provider, comp.model, comp.prompt_tokens,
                            comp.completion_tokens, ok, detail)
        except Exception:  # noqa: BLE001
            pass

    def _cooldown_active(self, name: str) -> float:
        until = self._cooldown.get(name, 0.0)
        return max(0.0, until - time.time())

    async def _client_get(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(120.0, connect=15.0),
                headers={"User-Agent": "AIBizOperator/1.0"},
                follow_redirects=True,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    # ---- provider discovery ---------------------------------------------
    def providers(self) -> list[ProviderSpec]:
        s = self.settings
        specs: list[ProviderSpec] = []
        # Quality ranks are the free-tier capability of each model as published by
        # its provider: a 120B open model on Groq's free tier writes better reports
        # than a 20B keyless model, so it is tried first. A key the operator adds
        # outranks everything because a paid model is presumed strongest.
        pool: dict[str, ProviderSpec] = {
            "openai": ProviderSpec(
                "openai", s.openai_base_url.rstrip("/"), s.openai_model, s.openai_api_key,
                quality=100),
            "gemini": ProviderSpec(
                "gemini", "https://generativelanguage.googleapis.com/v1beta/openai",
                s.gemini_model, s.gemini_api_key, quality=90),
            "cerebras": ProviderSpec(
                "cerebras", "https://api.cerebras.ai/v1", s.cerebras_model,
                s.cerebras_api_key, quality=85),
            "github": ProviderSpec(
                "github", "https://models.inference.ai.azure.com", s.github_models_model,
                s.github_models_token, quality=82),
            "groq": ProviderSpec(
                "groq", "https://api.groq.com/openai/v1", s.groq_model, s.groq_api_key,
                reasoning=True, quality=80),
            "mistral": ProviderSpec(
                "mistral", "https://api.mistral.ai/v1", s.mistral_model,
                s.mistral_api_key, quality=75),
            "openrouter": ProviderSpec(
                "openrouter", "https://openrouter.ai/api/v1", s.openrouter_model,
                s.openrouter_api_key, quality=70),
            "pollinations": ProviderSpec(
                "pollinations", "https://text.pollinations.ai/openai", "openai-fast",
                api_key=s.pollinations_token, keyless=not s.pollinations_token,
                reasoning=True, quality=20),
        }
        default = (s.default_provider or "").strip().lower()
        if s.offline_mode:
            return []
        # Only providers that can actually be called: keyless, or holding a key.
        usable = [p for p in pool.values() if p.keyless or p.api_key]
        # A named default is honoured only if it can actually be called; otherwise
        # fall through to quality order rather than silently dropping the choice.
        if default in pool and (pool[default].keyless or pool[default].api_key):
            specs = [pool[default]] + [p for p in usable if p.name != default]
        else:
            # No explicit choice: strongest free/available model first.
            specs = sorted(usable, key=lambda p: p.quality, reverse=True)
        return specs

    async def available_providers(self) -> list[dict[str, Any]]:
        return [
            {"name": p.name, "model": p.model, "keyless": p.keyless,
             "configured": bool(p.api_key) or p.keyless}
            for p in self.providers()
        ]

    # ---- core call -------------------------------------------------------
    @staticmethod
    def _order_for_tier(specs: list[ProviderSpec], tier: str) -> list[ProviderSpec]:
        """Order providers for the requested tier.

        "strong" (default) keeps quality order: the best available model first.
        "cheap" puts keyless providers ahead of keyed ones, so a mechanical call
        does not spend a paid key when a free provider can do the job. The set of
        providers is unchanged in both cases - only the order differs.
        """
        if tier == "cheap" and len(specs) > 1:
            return sorted(specs, key=lambda p: (not p.keyless, -p.quality))
        return specs

    async def complete(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.3,
        max_tokens: int = 2000,
        json_mode: bool = False,
        provider: str | None = None,
        retries: int = 3,
        tier: str = "strong",
    ) -> Completion:
        specs = self.providers()
        if provider:
            specs = [p for p in specs if p.name == provider] or specs
        # Task-tier routing. "strong" is the default: the best available model,
        # for planning, reasoning and report writing. "cheap" puts keyless and
        # free providers first, for mechanical calls (extraction, formatting,
        # classification) that should not spend a paid key. Neither tier changes
        # which providers are reachable, only the order they are tried in.
        specs = self._order_for_tier(specs, tier)
        if not specs:
            raise ModelError(
                "No model provider is configured. Add a key in Settings or enable the "
                "keyless default.", retryable=False)

        errors: list[str] = []
        # One bounded wait-and-retry pass. A keyless provider rate-limits per IP
        # (the free tier allows one reply every 45 s), and a multi-step task makes
        # several calls. Without this, the first 429 would fail the whole task even
        # though waiting a few seconds would have succeeded.
        for pass_no in range(2):
            live = [p for p in specs if self._cooldown_active(p.name) <= 0]
            cooling = [p for p in specs if self._cooldown_active(p.name) > 0]
            ordered = live + cooling

            for spec in ordered:
                wait = self._cooldown_active(spec.name)
                if wait > 0:
                    # Only provider available is rate-limited: wait it out (bounded).
                    if wait <= MAX_RATE_LIMIT_WAIT and len(ordered) == 1:
                        await asyncio.sleep(wait + 0.5)
                    else:
                        errors.append(f"{spec.name}: rate limited, {int(wait)}s cooldown remaining")
                        continue
                try:
                    comp = await self._call_with_retries(
                        spec, messages, temperature=temperature, max_tokens=max_tokens,
                        json_mode=json_mode, retries=retries)
                    self._cooldown.pop(spec.name, None)
                    self._record(comp, ok=True)
                    return comp
                except ModelError as exc:
                    errors.append(f"{spec.name}: {exc}")
                    if self.usage_sink is not None:
                        try:
                            self.usage_sink(spec.name, spec.model, 0, 0, False, str(exc)[:200])
                        except Exception:  # noqa: BLE001
                            pass
                    continue

            # Every provider failed. If a rate limit was the only reason and the
            # shortest cooldown is worth waiting for, sleep and try once more.
            if pass_no == 0:
                waits = [self._cooldown_active(p.name) for p in specs]
                shortest = min((w for w in waits if w > 0), default=0.0)
                if shortest and shortest <= MAX_RATE_LIMIT_WAIT:
                    await asyncio.sleep(shortest + 0.5)
                    continue
            break

        raise ModelError(
            "All model providers failed. " + " | ".join(errors), retryable=True)

    async def _call_with_retries(self, spec: ProviderSpec,
                                 messages: list[dict[str, str]], **kw: Any) -> Completion:
        attempt = 0
        last: ModelError | None = None
        while attempt < max(1, kw.pop("retries", 3)):
            attempt += 1
            try:
                return await self._call_once(spec, messages, **kw)
            except ModelError as exc:
                last = exc
                if not exc.retryable or attempt >= 3:
                    break
                delay = min(2 ** attempt + random.random(), 20.0)
                await asyncio.sleep(delay)
        raise last or ModelError("unknown error", provider=spec.name)

    async def _call_once(self, spec: ProviderSpec, messages: list[dict[str, str]],
                         temperature: float = 0.3, max_tokens: int = 2000,
                         json_mode: bool = False) -> Completion:
        url = f"{spec.base_url.rstrip('/')}/chat/completions"
        body: dict[str, Any] = {
            "model": spec.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        # A reasoning model given a tight budget spends all of it thinking and
        # returns empty content. Asking for low effort leaves room for the answer.
        if spec.reasoning or any(m in spec.model.lower() for m in _REASONING_MODEL_MARKERS):
            body["reasoning_effort"] = "low"
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        headers = {"Content-Type": "application/json"}
        if spec.api_key:
            headers["Authorization"] = f"Bearer {spec.api_key}"
        if spec.name == "openrouter":
            headers["HTTP-Referer"] = "https://localhost/ai-operator"
            headers["X-Title"] = "AI Business Operator"

        client = await self._client_get()
        try:
            resp = await client.post(url, json=body, headers=headers)
        except httpx.TimeoutException as exc:
            raise ModelError(f"timeout after {exc}", provider=spec.name, retryable=True) from exc
        except httpx.HTTPError as exc:
            raise ModelError(f"transport error: {exc}", provider=spec.name,
                             retryable=True) from exc

        if resp.status_code in (402, 429):
            wait = _rate_limit_wait(resp)
            self._cooldown[spec.name] = time.time() + wait
            raise ModelError(f"rate limited; cooling down {int(wait)}s",
                             provider=spec.name, retryable=False)
        if resp.status_code >= 500:
            raise ModelError(f"provider {resp.status_code}", provider=spec.name, retryable=True)
        if resp.status_code >= 400:
            detail = resp.text[:300]
            raise ModelError(f"provider {resp.status_code}: {detail}", provider=spec.name,
                             retryable=False)
        try:
            data = resp.json()
        except json.JSONDecodeError as exc:
            raise ModelError(f"invalid JSON response: {resp.text[:200]}",
                             provider=spec.name, retryable=False) from exc

        # Pollinations sometimes returns a bare string; normalise.
        if isinstance(data, str):
            return Completion(text=data, provider=spec.name, model=spec.model, raw={})
        try:
            text = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise ModelError(f"unexpected response shape: {str(data)[:200]}",
                             provider=spec.name, retryable=False) from exc
        # A reasoning model that ran out of budget returns empty content. Treating
        # that as success would record a blank report, so retry with a bigger budget.
        if not text.strip():
            finish = ""
            try:
                finish = data["choices"][0].get("finish_reason") or ""
            except (KeyError, IndexError, TypeError):
                pass
            if finish == "length" or (data.get("usage") or {}).get("completion_tokens"):
                raise ModelError(
                    f"empty response (finish_reason={finish or 'unknown'}): the model used "
                    f"its {max_tokens}-token budget without producing an answer",
                    provider=spec.name, retryable=True)
            raise ModelError("empty response from provider",
                             provider=spec.name, retryable=True)
        usage = data.get("usage") or {}
        return Completion(
            text=text, provider=spec.name,
            model=data.get("model", spec.model),
            prompt_tokens=int(usage.get("prompt_tokens", 0) or 0),
            completion_tokens=int(usage.get("completion_tokens", 0) or 0),
            raw=data if isinstance(data, dict) else {},
        )

    # ---- structured output ----------------------------------------------
    async def complete_json(self, messages: list[dict[str, str]], **kw: Any) -> tuple[dict[str, Any], Completion]:
        """Ask for JSON, validate it, and repair once if needed."""
        kw.setdefault("json_mode", True)
        comp = await self.complete(messages, **kw)
        parsed = _extract_json(comp.text)
        if parsed is not None:
            return parsed, comp
        repair = messages + [
            {"role": "assistant", "content": comp.text[:4000]},
            {"role": "user", "content":
             "That was not valid JSON. Reply with ONLY a single valid JSON object. "
             "No prose, no markdown fences."},
        ]
        comp2 = await self.complete(repair, **{**kw, "temperature": 0.0})
        parsed2 = _extract_json(comp2.text)
        if parsed2 is None:
            raise ModelError("model did not return valid JSON after a repair attempt",
                             provider=comp2.provider, retryable=False)
        return parsed2, comp2

    async def health(self, provider: str | None = None) -> dict[str, Any]:
        try:
            comp = await self.complete(
                [{"role": "user", "content": "Reply with the single word: ready"}],
                max_tokens=10, temperature=0.0, provider=provider, retries=1)
            return {"ok": True, "provider": comp.provider, "model": comp.model,
                    "sample": comp.text.strip()[:80]}
        except ModelError as exc:
            return {"ok": False, "error": str(exc), "retryable": exc.retryable}


def _rate_limit_wait(resp: httpx.Response) -> float:
    """Best-effort extraction of how long to wait after a 402/429."""
    retry_after = resp.headers.get("Retry-After")
    if retry_after:
        try:
            return min(float(retry_after), MAX_RATE_LIMIT_WAIT)
        except ValueError:
            pass
    # Pollinations reports the seconds inside the JSON body.
    m = re.search(r"[Rr]etry after (\d+)\s*s", resp.text or "")
    if m:
        return min(float(m.group(1)) + 2.0, MAX_RATE_LIMIT_WAIT)
    return 45.0


def _extract_json(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    t = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if fence:
        t = fence.group(1).strip()
    try:
        val = json.loads(t)
        return val if isinstance(val, dict) else None
    except json.JSONDecodeError:
        pass
    start = t.find("{")
    end = t.rfind("}")
    if start != -1 and end > start:
        try:
            val = json.loads(t[start:end + 1])
            return val if isinstance(val, dict) else None
        except json.JSONDecodeError:
            return None
    return None
