"""Self-repair for a failed task step.

The artifact loop in `verify.py` fixes generated code. This module handles the
other half: a step that failed for a reason that is not the artifact - a tool
called with bad arguments, a step naming a tool that does not exist, or a
transient provider error. Left alone, the orchestrator used to retry blindly
and then give up. Instead it now classifies the failure and tries to solve it:

  * **transient** (timeout, rate limit, 5xx, connection reset) - retry with a
    backoff, because the same call may simply succeed.
  * **bad-args** - ask the model for corrected arguments, validate them against
    the tool's own schema, and retry with those.
  * **unknown-tool** / **tool-error** - ask the model to choose a valid tool
    from the registry and produce arguments for it, validate, and substitute.

Only when every repair fails does the step end up failed, and then the queued
human-action item carries the diagnosis: what was tried and why it did not
work. The model never runs a tool directly; it proposes arguments and a tool
name, and the orchestrator validates them against the registry and each tool's
schema before anything executes.

Bounded throughout: at most `max_attempts` self-repairs per step, and the model
is only asked when one is reachable.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

TRANSIENT_MARKERS = (
    "timeout", "timed out", "rate limit", "rate-limit", "429", "502", "503", "504",
    "temporarily unavailable", "connection reset", "connection aborted",
    "read timed out", "try again", "too many requests", "cooldown",
)

# Tool errors that mean "the request was malformed", so corrected arguments can help.
BAD_ARG_MARKERS = (
    "invalid", "required", "must be", "missing", "not a valid", "schema",
    "unsupported value", "expected", "malformed", "could not parse",
)


@dataclass
class Diagnosis:
    """What a failed step looks like, and what to try about it."""
    category: str                     # transient | bad-args | unknown-tool | tool-error | unknown
    reason: str
    retryable: bool = False
    repairable: bool = False
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"category": self.category, "reason": self.reason,
                "retryable": self.retryable, "repairable": self.repairable,
                "notes": self.notes}


def classify_failure(*, tool: str, error: str, known_tools: list[str]) -> Diagnosis:
    """Categorise a failed step so the right repair can be chosen.

    Pure and deterministic: the same failure always lands in the same category,
    so the ledger and the tests agree on what happened.
    """
    err = (error or "").strip()
    low = err.lower()

    if tool not in known_tools:
        return Diagnosis("unknown-tool", err or f"no such tool: {tool}",
                         repairable=True,
                         notes=[f"registry has: {', '.join(sorted(known_tools))}"])

    if any(m in low for m in TRANSIENT_MARKERS):
        return Diagnosis("transient", err or "transient provider error", retryable=True)

    if any(m in low for m in BAD_ARG_MARKERS):
        return Diagnosis("bad-args", err or "the arguments were rejected", repairable=True)

    return Diagnosis("tool-error", err or "the tool failed", repairable=True)


# --------------------------------------------------------------------------
# Model-assisted step repair
# --------------------------------------------------------------------------

def _extract_json_object(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    body = text.strip()
    m = re.search(r"```(?:json)?\s*\n(.*?)```", body, re.S)
    if m:
        body = m.group(1)
    try:
        parsed = json.loads(body)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    start, end = body.find("{"), body.rfind("}")
    if 0 <= start < end:
        try:
            parsed = json.loads(body[start:end + 1])
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None
    return None


def build_repair_prompt(step: dict[str, Any], diagnosis: Diagnosis,
                        registry: Any) -> str:
    """Ask for corrected arguments, and a tool name when the current one is wrong."""
    descriptors = []
    for t in registry.all():
        descriptors.append({"name": t.name, "description": t.description,
                            "schema": t.input_schema})
    want_tool = diagnosis.category in ("unknown-tool", "tool-error")
    return (
        "A task step failed. Fix it so it can run.\n\n"
        f"Step title: {step.get('title')}\n"
        f"Tool: {step.get('tool')}\n"
        f"Arguments: {json.dumps(step.get('args') or {}, indent=2)}\n"
        f"Error: {diagnosis.reason}\n"
        f"Diagnosis: {diagnosis.category}\n\n"
        "Reply with ONLY a JSON object of this exact shape:\n"
        '{"tool": "<tool name>", "args": {...}, "reason": "<one line>"}\n\n'
        + ("You may change the tool name. Choose from the registry below.\n\n"
           if want_tool else
           "Keep the same tool. Return corrected arguments only.\n\n")
        + f"Registry:\n{json.dumps(descriptors, indent=2)}"
    )


def validate_repair(proposal: dict[str, Any], registry: Any) -> tuple[str, dict[str, Any], str]:
    """Check a proposed (tool, args) pair against the registry and schema.

    Returns (tool, args, error). A non-empty error means the proposal must be
    rejected. Nothing here executes anything - the orchestrator does that only
    after this returns a clean result.
    """
    if not isinstance(proposal, dict):
        return "", {}, "model did not return an object"
    tool_name = str(proposal.get("tool") or "").strip()
    args = proposal.get("args")
    if not isinstance(args, dict):
        return "", {}, "model did not return an 'args' object"
    tool = registry.get(tool_name)
    if tool is None:
        return "", {}, f"model chose an unknown tool: {tool_name!r}"
    ok, why = tool.validate_args(args)
    if not ok:
        return "", {}, f"model arguments failed validation: {why}"
    return tool_name, args, ""


async def repair_step(step: dict[str, Any], diagnosis: Diagnosis, registry: Any,
                      gateway: Any) -> tuple[str, dict[str, Any], str]:
    """Ask the model for a repaired (tool, args) pair and validate it.

    Returns (tool, args, error). A non-empty error means no usable repair was
    found; the caller must not execute anything in that case.
    """
    if gateway is None:
        return "", {}, "no model provider available to repair the step"
    prompt = build_repair_prompt(step, diagnosis, registry)
    try:
        comp = await gateway.complete(
            [{"role": "user", "content": prompt}], temperature=0.0, max_tokens=1500)
    except Exception as exc:
        return "", {}, f"repair model call failed: {type(exc).__name__}: {exc}"
    proposal = _extract_json_object(comp.text)
    if proposal is None:
        return "", {}, "model did not return a JSON object"
    return validate_repair(proposal, registry)


# --------------------------------------------------------------------------
# Retry backoff
# --------------------------------------------------------------------------

def backoff_seconds(attempt: int) -> float:
    """A bounded, predictable wait before a transient retry.

    Deterministic (no jitter) so tests and logs are reproducible; capped so a
    worker never sleeps for long enough to look hung.
    """
    return min(2.0 * (2 ** max(0, attempt - 1)), 8.0)
