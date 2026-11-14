"""Continuation: keep a project moving without a new command from the operator.

A task ends when its own steps end. That is not the same as the project's goal
being met. An operator that stops dead at the end of every task leaves the
operator to work out the next step and type it, which is the manual involvement
this system exists to remove.

After a task finishes, this module may queue exactly one follow-up task for the
same project, and only when all of the following hold:

  * continuation is enabled (a setting, off by default: it spends model calls),
  * autonomy is at least `assist`,
  * the task did not end by waiting on the operator (a queued question means the
    next move is theirs, not the agent's),
  * the project is under its continuation budget, so a project cannot loop, and
  * a model, given the project memory, names a concrete next command. No model,
    or no clear next step, means no new task - never a fabricated one.

The decision is recorded in the ledger either way, so the phone can show why the
operator did or did not carry on.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .context import build_project_context
from .gateway import ModelError, ModelGateway
from .store import Store

# A project may chain this many self-directed tasks before it must wait for the
# operator. Bounded so a continuation cannot become an unattended loop.
DEFAULT_BUDGET = 3

SYSTEM_CONTINUER = """You are the operator of a business agent that works a project over time.
A task has just finished. Decide whether there is ONE concrete next command worth
running now, without the operator, to move the project's objective forward.

Reply with ONLY a JSON object:
  {"continue": false, "reason": str}
  {"continue": true, "command": str, "reason": str}

Rules:
- Continue only if the next step is clearly implied by the objective and the work
  already done, and does not require the operator's decision or a missing credential.
- The command must be a single instruction the agent can execute with its tools.
- Never propose spending money, buying, signing, emailing a third party, or publishing
  on the operator's behalf. Those are the operator's calls.
- If the work so far already answers the objective, or the next move needs the
  operator, reply {"continue": false} and say why.
- Do not repeat a command that has already been run.
"""


@dataclass
class Continuation:
    proceed: bool
    command: str = ""
    reason: str = ""
    source: str = "model"   # model | disabled | budget | blocked | no_model


def _already_ran(store: Store, project_id: str) -> set[str]:
    return {(t.get("command") or "").strip().lower()
            for t in store.list_tasks(project_id=project_id, limit=100)}


async def decide_next(store: Store, project_id: str, gateway: ModelGateway,
                      settings: Any, *, budget: int | None = None) -> Continuation:
    """Decide whether to queue a follow-up task. Never raises."""
    if not getattr(settings, "auto_continue", False):
        return Continuation(False, source="disabled")

    autonomy = getattr(settings, "autonomy", "assist")
    if autonomy == "report":
        # At the reporting level the agent does not act on its own at all.
        return Continuation(False, source="disabled")

    if budget is None:
        budget = int(getattr(settings, "continue_budget", DEFAULT_BUDGET) or DEFAULT_BUDGET)
    already = store.list_tasks(project_id=project_id, limit=100)
    chained = [t for t in already if (t.get("origin") or "") == "continuation"]
    if len(chained) >= budget:
        return Continuation(False, source="budget",
                            reason=f"continuation budget of {budget} reached for this project")

    # A queued question for the operator means the next move is theirs.
    open_actions = [a for a in store.list_human_actions(project_id=project_id)
                    if (a.get("status") or "open") == "open"]
    if open_actions:
        return Continuation(False, source="blocked",
                            reason="waiting on the operator's decision")

    if gateway is None:
        return Continuation(False, source="no_model")

    workspace = settings.data_dir / "workspaces" / project_id
    memory = build_project_context(store, project_id, workspace=workspace)
    project = store.get_project(project_id) or {}
    prompt = f"{memory}\n\n---\nPROJECT OBJECTIVE: {project.get('objective') or project.get('name') or ''}"
    try:
        raw, _ = await gateway.complete_json(
            [{"role": "system", "content": SYSTEM_CONTINUER},
             {"role": "user", "content": prompt}],
            max_tokens=500, temperature=0.1, retries=1)
    except ModelError:
        return Continuation(False, source="no_model")
    except Exception:  # noqa: BLE001 - advisory only
        return Continuation(False, source="no_model")

    if not raw.get("continue"):
        return Continuation(False, reason=str(raw.get("reason", ""))[:300])

    command = str(raw.get("command", "")).strip()
    if not command or len(command) > 2000:
        return Continuation(False, source="no_model")
    if command.lower() in _already_ran(store, project_id):
        # The model proposed a repeat. Refuse rather than loop.
        return Continuation(False, source="no_model",
                            reason="proposed command already ran in this project")
    return Continuation(True, command=command, reason=str(raw.get("reason", ""))[:300])
