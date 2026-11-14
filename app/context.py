"""Project memory: what this project already knows, carried into the next command.

Each command used to be planned in isolation. A follow-up like "now find
suppliers for that" had no referent: the planner saw the new sentence, not the
project it belonged to, so it re-researched from zero or produced something
unrelated. That is the difference between a one-shot report generator and an
operator that works a project over time.

This module compiles the durable record of a project - its objective, the
commands already run, the findings collected, the numbers computed, the reports
written and the items waiting on the human - into a compact block that is handed
to the planner and the reactive loop. It is deterministic and side-effect free:
it reads the store and formats, so it is safe to call on every task.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .store import Store

# The context is prepended to a model call, so its size is a cost decision. These
# caps keep it small enough to be cheap and large enough to carry the thread.
MAX_COMMANDS = 8
MAX_FINDINGS = 10
MAX_REPORTS = 5
MAX_ACTIONS = 6
MAX_CONTEXT_CHARS = 3500

# Files whose contents represent delivered work, in the order a reader would care.
_REPORT_NAMES = ("report.md", "plan.md", "README.md")


def _short(value: Any, limit: int = 160) -> str:
    text = value if isinstance(value, str) else repr(value)
    text = " ".join(text.split())
    return text[:limit] + ("\u2026" if len(text) > limit else "")


def _prior_commands(store: Store, project_id: str, current_task_id: str | None) -> list[str]:
    """Earlier commands in this project, oldest first, excluding the current one."""
    out: list[str] = []
    for t in store.list_tasks(project_id=project_id, limit=60):
        if current_task_id and t["id"] == current_task_id:
            continue
        cmd = (t.get("command") or "").strip()
        if not cmd:
            continue
        state = t.get("state", "?")
        summary = _short(t.get("result_summary") or "", 90)
        line = f"[{state}] {_short(cmd, 200)}"
        if summary:
            line += f" -> {summary}"
        out.append(line)
    # list_tasks returns newest first; the planner reads a story better oldest-first.
    return out[:MAX_COMMANDS][::-1]


def _reports(workspace: Path | None) -> list[str]:
    """Files this project has already produced, read from its workspace."""
    out: list[str] = []
    if workspace is None or not workspace.exists():
        return out
    try:
        entries = sorted((p for p in workspace.rglob("*") if p.is_file()),
                         key=lambda p: p.stat().st_mtime, reverse=True)
    except Exception:  # noqa: BLE001 - memory must never break a task
        return out
    for p in entries:
        if "__pycache__" in p.parts or p.suffix in (".pyc", ".pyo"):
            continue
        try:
            rel = str(p.relative_to(workspace))
            size = p.stat().st_size
        except Exception:  # noqa: BLE001
            continue
        marker = " (report)" if p.name in _REPORT_NAMES else ""
        out.append(f"{rel}{marker} - {size} bytes")
        if len(out) >= MAX_REPORTS:
            break
    return out


def _numbers(store: Store, project_id: str) -> list[str]:
    """The deterministic numbers already computed in this project.

    Re-read from the ledger so a follow-up command reuses earlier figures
    instead of recomputing (or worse, inventing) them.
    """
    out: list[str] = []
    seen: set[str] = set()
    events = store.list_events(project_id=project_id, limit=400)
    for e in events:
        if e.get("kind") != "step.result":
            continue
        tool = e.get("tool") or ""
        if tool not in ("calc", "business_model", "supplier_cost", "compare", "table"):
            continue
        data = e.get("data") or {}
        output = data.get("output") if isinstance(data, dict) else None
        if not isinstance(output, dict):
            continue
        for key in ("gross_margin_pct", "break_even_units_monthly", "landed_cost_total",
                    "monthly_operating_profit", "contribution_per_unit", "initial_cash_requirement",
                    "gross_profit_per_unit", "total"):
            val = output.get(key)
            if val is None:
                continue
            text = f"{tool}.{key} = {_short(val, 60)}"
            if text not in seen:
                seen.add(text)
                out.append(text)
            if len(out) >= 8:
                return out
    return out


def build_project_context(store: Store, project_id: str,
                          current_task_id: str | None = None,
                          workspace: Path | None = None) -> str:
    """Compile the project's durable memory into a compact block for the model.

    Deterministic and side-effect free. Returns "" for a brand-new project so a
    first command is not padded with empty headings.
    """
    project = store.get_project(project_id)
    if not project:
        return ""

    prior = _prior_commands(store, project_id, current_task_id)
    findings = store.list_findings(project_id, limit=MAX_FINDINGS * 3)
    actions = store.list_human_actions(project_id=project_id)
    open_actions = [a for a in actions if (a.get("status") or "open") == "open"]

    lines: list[str] = []
    objective = (project.get("objective") or "").strip()
    if objective:
        lines.append(f"PROJECT OBJECTIVE: {_short(objective, 300)}")

    if prior:
        lines.append("COMMANDS ALREADY RUN IN THIS PROJECT (oldest first):")
        for c in prior:
            lines.append(f"  - {c}")

    seen: set[str] = set()
    if findings:
        lines.append("EVIDENCE ALREADY COLLECTED (do not re-research these):")
        for f in findings:
            url = (f.get("url") or "").strip()
            title = (f.get("title") or "").strip()
            key = url or title
            if not key or key in seen:
                continue
            seen.add(key)
            label = title or url
            line = f"  - {_short(label, 110)}"
            if url and title:
                line += f" - {url}"
            lines.append(line)
            if len(seen) >= MAX_FINDINGS:
                break

    numbers = _numbers(store, project_id)
    if numbers:
        lines.append("NUMBERS ALREADY COMPUTED (reuse these, do not recompute blindly):")
        for n in numbers:
            lines.append(f"  - {n}")

    reports = _reports(workspace)
    if reports:
        lines.append("FILES ALREADY PRODUCED:")
        for r in reports:
            lines.append(f"  - {r}")

    if open_actions:
        lines.append("WAITING ON THE OPERATOR (do not duplicate these):")
        for a in open_actions[:MAX_ACTIONS]:
            lines.append(f"  - {_short(a.get('title') or '', 120)}")

    if not lines:
        return ""
    block = "\n".join(lines)
    if len(block) > MAX_CONTEXT_CHARS:
        block = block[:MAX_CONTEXT_CHARS] + "\n\u2026 (project memory truncated)"
    return block
