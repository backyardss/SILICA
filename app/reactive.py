"""The reactive loop: decide the next move from what actually happened.

Plan-then-execute commits to a plan written before any evidence existed. The
reactive loop gives the model one bounded decision after each step, with the
running brief (app/brief.py) as its context, and lets it choose to:

  continue  - the remaining plan is still right; run the next eligible step.
  insert    - add one or more new steps now (e.g. follow a promising source).
  revise    - replace the remaining, un-run plan with a better one.
  stop      - the goal is met, or further work is not worth it; finish.

Safety properties, which are the reason this is a separate, testable module:

  * The model never runs a tool. It returns a decision; the orchestrator
    validates every proposed step against the registry and each tool's own
    argument schema before anything is written to the database, exactly as the
    planner does. An invalid proposal is dropped, not executed.
  * Effects are not granted by this loop. An inserted or revised step that uses
    an effectful tool still goes through the same approval gate as any other
    step, because approval is enforced at execution time in the orchestrator.
  * The loop is bounded twice: by the task's step budget and by a cap on how
    many times it may fire (`MAX_REACT_STEPS`). It cannot run away.
  * It is off unless enabled, so the cheap deterministic path stays the default.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .brief import build_brief
from .gateway import ModelError, ModelGateway
from .store import Store
from .tools import Registry

SYSTEM_REACTOR = """You are the controller inside a business-operations agent.
A step just ran. Decide the single best next move, using the brief.

Available tools:
{tools}

Reply with ONLY a JSON object, one of:
  {{"action": "continue"}}
  {{"action": "insert", "steps": [STEP, ...]}}
  {{"action": "revise", "steps": [STEP, ...], "reason": str}}
  {{"action": "stop", "reason": str}}

STEP is {{"title": str, "tool": str, "args": object, "optional": bool, "criteria": str}}.
Rules:
- Prefer "continue" when the remaining plan still fits what you have learned.
- The brief lists "STILL PLANNED (not yet run)". Those steps WILL run. Never
  propose a step that duplicates one of them, or one already in "DONE SO FAR" -
  that wastes budget and adds nothing. Only "insert" work the plan is genuinely
  missing, or "revise" when the remaining plan is wrong.
- Use "insert" to chase a specific, newly-surfaced lead, or to add one step the
  plan is missing. Keep it to at most 3 steps.
- Use "revise" only when the remaining plan is genuinely wrong; provide the full
  replacement for the steps that have NOT run yet.
- Use "stop" when the goal is met, or when the evidence already answers the goal
  and more work would not change the answer. Say why in "reason".
- Use ONLY the listed tools and their documented arguments.
- Never invent data. Any number must come from calc/business_model.
- Do not propose steps that spend money, publish, send, or sign unless the goal
  explicitly asks for it. Such a step would pause for approval anyway.
"""


@dataclass
class Reaction:
    action: str                     # continue | insert | revise | stop
    steps: list[dict[str, Any]] = field(default_factory=list)
    reason: str = ""
    source: str = "model"           # model | fallback | disabled


def _catalogue(registry: Registry, permissions: dict[str, bool]) -> str:
    lines = []
    for t in registry.all():
        if not permissions.get(t.name, t.default_enabled):
            continue
        args = ", ".join((t.input_schema or {}).get("properties", {}).keys())
        lines.append(f"- {t.name}: {t.description} | args: {args} | effects: {t.effects}")
    return "\n".join(lines) or "- (no tools enabled)"


def _clean_steps(raw: Any, registry: Registry, permissions: dict[str, bool],
                 limit: int = 3) -> list[dict[str, Any]]:
    """Validate proposed steps the same way the planner does.

    A step is kept only if its tool exists, is permitted, and its arguments pass
    that tool's own schema check. Anything else is dropped. Dependencies are
    omitted deliberately: inserted steps run after what has already run, so they
    never need to reference a step index.
    """
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for s in raw:
        if not isinstance(s, dict) or len(out) >= limit:
            continue
        tool_name = str(s.get("tool", ""))
        tool = registry.get(tool_name)
        if tool is None or not permissions.get(tool_name, tool.default_enabled):
            continue
        args = s.get("args") if isinstance(s.get("args"), dict) else {}
        ok, _ = tool.validate_args(args)
        if not ok:
            continue
        out.append({
            "title": str(s.get("title", f"Added step {len(out) + 1}"))[:200],
            "tool": tool.name,
            "args": args,
            "depends_on": [],
            "criteria": str(s.get("criteria", ""))[:300],
            "optional": bool(s.get("optional")),
        })
    return out


async def decide(store: Store, task: dict[str, Any], registry: Registry,
                 permissions: dict[str, bool], gateway: ModelGateway,
                 settings: Any) -> Reaction:
    """Ask the model for the next move, with the brief as context. Never raises."""
    if gateway is None or not getattr(settings, "reactive", False):
        return Reaction("continue", source="disabled")
    catalogue = _catalogue(registry, permissions)
    if catalogue.strip() == "- (no tools enabled)":
        return Reaction("continue", source="fallback")

    brief = build_brief(store, task)
    prompt = SYSTEM_REACTOR.format(tools=catalogue)
    try:
        raw, _comp = await gateway.complete_json(
            [{"role": "system", "content": prompt},
             {"role": "user", "content": brief}],
            max_tokens=1200, temperature=0.1, retries=1)
    except ModelError:
        # No model is a normal state here, not an error: the loop simply does not
        # intervene and the original plan proceeds. Honest, and never fabricated.
        return Reaction("continue", source="fallback")
    except Exception:  # noqa: BLE001
        # This loop is advisory. Whatever the provider raised, it must never break
        # task execution: fall back to letting the existing plan run.
        return Reaction("continue", source="fallback")

    action = str(raw.get("action", "")).strip().lower()
    if action == "continue":
        return Reaction("continue")
    if action == "stop":
        return Reaction("stop", reason=str(raw.get("reason", ""))[:400])
    if action in ("insert", "revise"):
        steps = _clean_steps(raw.get("steps"), registry, permissions)
        if not steps:
            return Reaction("continue", source="fallback")
        return Reaction(action, steps=steps, reason=str(raw.get("reason", ""))[:400])
    # Unknown action: do nothing rather than guess.
    return Reaction("continue", source="fallback")
