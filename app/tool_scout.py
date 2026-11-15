"""Tool scout: look for a free tool the operator could add, and propose it.

This is the read-only half of self-improvement. It researches free APIs and
libraries, then writes a proposal into the human-action queue. It never writes a
tool file, never enables anything, and never runs proposed code - approval and
loading are separate steps (`generated_tools`) behind the operator's explicit
decision.

Keeping discovery and execution apart is the whole safety argument: the part
that reads the internet can only produce text, and the part that can run code
only accepts code the operator approved. A prompt-injected page in the research
step cannot reach the loader.

The scout is honest about what it found. It reports the source URL it used, and
when it finds nothing usable it says so rather than inventing a tool.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from .gateway import ModelError, ModelGateway

SCOUT_SYSTEM = """You look for a FREE tool this operator could add to itself.

You are given the tools it already has and, optionally, what its work has needed
recently. Propose AT MOST ONE new tool, and only if it would clearly help.

Reply with ONLY a JSON object:
  {"propose": false, "reason": str}
  {"propose": true, "name": str, "slug": str, "purpose": str, "why": str,
   "source_url": str, "is_free": bool, "needs_credentials": bool,
   "credentials_needed": [str], "consequence": "read"|"reversible"|"consequential",
   "sketch": str, "risks": str}

Rules:
- The tool must be usable from Python with the standard library plus an HTTP call
  the app already makes. Do not propose anything requiring a paid key.
- `source_url` must be a real documentation page you are confident exists. If you
  cannot name one, set propose=false. Never invent a URL.
- `sketch` is a short description of inputs and outputs, NOT code.
- Prefer a tool that fills a gap in the list. Do not propose what already exists.
- If nothing genuinely useful is missing, reply {"propose": false} and say why.
"""


@dataclass
class Proposal:
    propose: bool = False
    name: str = ""
    slug: str = ""
    purpose: str = ""
    why: str = ""
    source_url: str = ""
    is_free: bool = True
    needs_credentials: bool = False
    credentials_needed: list[str] = field(default_factory=list)
    consequence: str = "read"
    sketch: str = ""
    risks: str = ""
    reason: str = ""
    source: str = "model"  # model | no_model | disabled
    # Whether the source URL actually resolved. A model names documentation
    # paths that look right and are not; the operator must know which it is.
    source_verified: bool = False
    source_status: str = "not checked"


async def verify_source_url(url: str, fetch: Any = None) -> tuple[bool, str]:
    """Check that a proposed source URL resolves. Never guesses.

    Returns (verified, status_text). A 401/403 counts as reachable: the page
    exists but needs a key, which is itself useful information about the tool.
    """
    if not url.startswith(("http://", "https://")):
        return False, "not a URL"
    if fetch is None:
        return False, "not checked (no fetcher available)"
    try:
        result = await fetch(url)
    except Exception as exc:  # noqa: BLE001
        return False, f"unreachable: {type(exc).__name__}"
    if getattr(result, "ok", False):
        return True, "reachable"
    err = str(getattr(result, "error", "") or "")
    if "401" in err or "403" in err:
        return True, f"reachable but requires a key ({err})"
    return False, err[:120] or "did not resolve"


def _slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")[:40] or "new_tool"


def _existing_names(registry: Any) -> list[str]:
    try:
        return list(registry.names())
    except Exception:  # noqa: BLE001
        return []


async def scout_for_tool(gateway: ModelGateway | None, registry: Any,
                         recent_commands: list[str] | None = None,
                         fetch: Any = None,
                         ) -> Proposal:
    """Ask the model for one free tool worth adding. Makes no changes.

    `fetch` is an async callable that retrieves a URL and returns an object with
    `.ok` and `.error`; it is used to check the proposed source URL. When it is
    omitted the URL is left unverified and the proposal says so.
    """
    if gateway is None:
        return Proposal(propose=False, reason="no model provider configured",
                        source="no_model")
    existing = _existing_names(registry)
    prompt = [
        {"role": "system", "content": SCOUT_SYSTEM},
        {"role": "user", "content":
         "Tools already available:\n" + ", ".join(existing)
         + ("\n\nWhat the operator has recently asked for:\n"
            + "\n".join(f"- {c[:160]}" for c in (recent_commands or [])[:10])
            if recent_commands else "")
         + "\n\nPropose at most one new free tool, or none."},
    ]
    try:
        comp = await gateway.complete(prompt, max_tokens=900, temperature=0.2,
                                      retries=2, tier="cheap")
    except ModelError as exc:
        return Proposal(propose=False, reason=f"model unavailable: {exc}",
                        source="no_model")

    data = _extract_json(comp.text)
    if not isinstance(data, dict):
        return Proposal(propose=False, reason="model returned no usable JSON",
                        source="no_model")
    if not data.get("propose"):
        return Proposal(propose=False, reason=str(data.get("reason") or "nothing to add"),
                        source=f"model:{comp.provider}")

    name = str(data.get("name") or "").strip()[:80]
    url = str(data.get("source_url") or "").strip()
    # A proposal with no name or no source is not actionable and must not be
    # dressed up as one; the operator cannot check a claim with no source.
    if not name or not url.startswith(("http://", "https://")):
        return Proposal(propose=False,
                        reason="model proposed a tool without a usable name or source URL",
                        source=f"model:{comp.provider}")

    consequence = str(data.get("consequence") or "read").lower()
    if consequence not in ("read", "reversible", "consequential"):
        consequence = "consequential"
    verified, status = await verify_source_url(url, fetch)
    return Proposal(
        propose=True, name=name, slug=_slugify(data.get("slug") or name),
        purpose=str(data.get("purpose") or "")[:500],
        why=str(data.get("why") or "")[:1000],
        source_url=url[:500],
        is_free=bool(data.get("is_free", True)),
        needs_credentials=bool(data.get("needs_credentials", False)),
        credentials_needed=[str(c)[:60] for c in (data.get("credentials_needed") or [])][:10],
        consequence=consequence,
        sketch=str(data.get("sketch") or "")[:1500],
        risks=str(data.get("risks") or "")[:800],
        source=f"model:{comp.provider}",
        source_verified=verified, source_status=status,
    )


def _extract_json(text: str) -> Any:
    """Pull the first JSON object out of a model reply."""
    if not text:
        return None
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-z]*\n?|\n?```$", "", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return None
    return None


def proposal_action_fields(p: Proposal) -> dict[str, str]:
    """The human-action fields for a proposal, ready for the queue."""
    cost = "Free (no key required)" if (p.is_free and not p.needs_credentials) \
        else ("Free, needs a key: " + ", ".join(p.credentials_needed)
              if p.needs_credentials else "Unknown")
    return {
        "title": f"Review proposed tool: {p.name}"[:300],
        "description": p.purpose or p.name,
        "why": p.why or "The scout judged this tool would help with recurring work.",
        "evidence": f"Source: {p.source_url}\n"
                    f"Source check: {p.source_status}"
                    f"{' (verified)' if p.source_verified else ' (NOT verified - treat with caution)'}\n\n"
                    f"Sketch: {p.sketch}\n\n"
                    f"Risks noted by the scout: {p.risks or 'none stated'}",
        "link": p.source_url,
        "next_step": ("Review the source. If you approve, the tool is written to "
                      "generated_tools/ and loaded only after it passes static "
                      "vetting. Approving here does not enable it for use."),
        "est_cost": cost,
        "risk": (p.risks or "")[:400] or ("Source URL could not be verified"
                                          if not p.source_verified else ""),
    }
