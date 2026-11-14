"""The running brief: what the agent has learned so far, in one small block.

A plan-then-execute agent forgets everything between steps unless it wrote it
down. Findings and events are rows in SQLite, but a step never re-reads them, so
the model plans blind and repeats work. This module compiles the durable record
into a compact, bounded brief that is handed back to the model before it decides
what to do next.

The brief is deliberately small: it is context, not a transcript. It carries the
goal, the plan's progress, the distinct sources found so far, the computed
numbers, and any open questions, so the next decision is made with the same
knowledge a human would have after reading the ledger.
"""
from __future__ import annotations

from typing import Any

from .store import Store

# Hard caps. The brief is prepended to a model call, so its size is a cost and a
# latency decision, not a formatting one.
MAX_SOURCES = 12
MAX_COMPUTED = 10
MAX_EVENTS = 12
MAX_BRIEF_CHARS = 4000

# Tool outputs worth surfacing as "what we learned": the keys a reader would
# scan for. Anything else stays in the ledger and out of the prompt.
_INTERESTING_OUTPUT_KEYS = ("results", "value", "values", "total", "summary",
                            "rows", "recommendation", "verdict", "table")


def _computed_from_events(events: list[dict[str, Any]]) -> list[str]:
    """Pull the deterministic numbers a task computed, newest first."""
    out: list[str] = []
    seen: set[str] = set()
    for e in events:
        if e.get("kind") not in ("step.result",):
            continue
        tool = e.get("tool") or ""
        if tool not in ("calc", "business_model", "supplier_cost", "compare", "table"):
            continue
        data = e.get("data") or {}
        output = data.get("output") if isinstance(data, dict) else None
        if not isinstance(output, dict):
            continue
        for key in _INTERESTING_OUTPUT_KEYS:
            val = output.get(key)
            if val is None:
                continue
            text = f"{tool}.{key} = {_short(val)}"
            if text not in seen:
                seen.add(text)
                out.append(text)
            if len(out) >= MAX_COMPUTED:
                return out
    return out


def _short(value: Any, limit: int = 200) -> str:
    text = value if isinstance(value, str) else repr(value)
    text = " ".join(text.split())
    return text[:limit] + ("…" if len(text) > limit else "")


def _sources(findings: list[dict[str, Any]]) -> list[str]:
    """Distinct sources with the claim they support, newest first."""
    out: list[str] = []
    seen: set[str] = set()
    for f in findings:
        url = (f.get("url") or "").strip()
        title = (f.get("title") or "").strip()
        key = url or title
        if not key or key in seen:
            continue
        seen.add(key)
        label = title or url
        out.append(f"{label[:110]} — {url}" if url and title else label[:160])
        if len(out) >= MAX_SOURCES:
            break
    return out


def _blocked_and_actions(actions: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for a in actions:
        if (a.get("status") or "open") != "open":
            continue
        out.append(f"{_short(a.get('title', ''), 120)} (needs you: "
                   f"{_short(a.get('next_step', ''), 120)})")
        if len(out) >= 5:
            break
    return out


def build_brief(store: Store, task: dict[str, Any], *,
                include_events: bool = True) -> str:
    """Compile the durable record into a compact block for the model.

    Deterministic and side-effect free: it reads the store and formats. It is
    safe to call on every step; the cost is bounded by the caps above.
    """
    project_id = task["project_id"]
    steps = store.list_steps(task["id"])
    findings = store.list_findings(project_id, limit=60)
    actions = store.list_human_actions(project_id=project_id)
    events = (store.list_events(task_id=task["id"], limit=80)
              if include_events else [])

    done = [s for s in steps if s["status"] == "done"]
    pending = [s for s in steps if s["status"] in ("pending", "retrying")]
    failed = [s for s in steps if s["status"] == "failed"]
    blocked = [s for s in steps if s["status"] == "blocked"]

    lines: list[str] = []
    lines.append(f"GOAL: {_short(task.get('command', ''), 400)}")
    lines.append(f"TASK KIND: {task.get('kind', 'general')}")

    if done:
        lines.append("DONE SO FAR:")
        for s in done[-MAX_EVENTS:]:
            lines.append(f"  - {_short(s['title'], 120)}")
    if pending:
        lines.append("STILL PLANNED (not yet run):")
        for s in pending[:MAX_EVENTS]:
            lines.append(f"  - {_short(s['title'], 120)} [{s['tool']}]")
    if failed:
        lines.append("FAILED:")
        for s in failed[:6]:
            lines.append(f"  - {_short(s['title'], 120)}: {_short(s.get('error') or '', 160)}")
    if blocked:
        lines.append("BLOCKED (waiting on the operator):")
        for s in blocked[:6]:
            lines.append(f"  - {_short(s['title'], 120)}: {_short(s.get('error') or '', 120)}")

    src = _sources(findings)
    if src:
        lines.append(f"SOURCES FOUND SO FAR ({len(findings)} findings, showing {len(src)}):")
        for s in src:
            lines.append(f"  - {s}")

    comp = _computed_from_events(events)
    if comp:
        lines.append("COMPUTED NUMBERS (from the calc/model tools, not invented):")
        for c in comp:
            lines.append(f"  - {c}")

    act = _blocked_and_actions(actions)
    if act:
        lines.append("OPEN HUMAN ACTIONS:")
        for a in act:
            lines.append(f"  - {a}")

    brief = "\n".join(lines)
    if len(brief) > MAX_BRIEF_CHARS:
        brief = brief[:MAX_BRIEF_CHARS] + "\n… (brief truncated)"
    return brief
