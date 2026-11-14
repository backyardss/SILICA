"""Autonomy policy: decide whether a step may run without asking the operator.

An operator that stops for consent before every outward action is a reporter with
extra steps. An operator that never asks is unsafe. This module is the single
place that decides, so the rule is auditable rather than scattered through the
execution path.

Two inputs decide it:

  * the autonomy level (report / assist / operate), which the operator sets, and
  * the tool's own `consequence` (read / reversible / consequential).

The matrix is deliberately simple:

    consequence    report   assist    operate
    ------------   ------   -------   ---------
    read            run      run       run
    reversible      ask      ask       run
    consequential   ask      ask       ask

`read` never leaves the app, so it always runs. `consequential` - spending
money, emailing a third party, a legal commitment - always waits for the
operator, at every level, including `operate`. That is the guarantee that makes
the higher levels safe to offer.

`operate` runs reversible actions on its own, but only when the tool is enabled
and its credentials are present; the tool's own gate still applies. Every
automatic action is recorded with `approval="auto"` so the ledger shows what was
done without a prompt, and the operator can review it after the fact.
"""
from __future__ import annotations

from typing import Any

LEVELS = ("report", "assist", "operate")

# consequence -> set of levels where the step may run without asking.
_AUTO_RUN: dict[str, set[str]] = {
    "read": {"report", "assist", "operate"},
    "reversible": {"operate"},
    "consequential": set(),  # never automatic, at any level
}


def normalise_level(level: str | None) -> str:
    value = (level or "assist").strip().lower()
    return value if value in LEVELS else "assist"


def _consequence(tool: Any) -> str:
    """The tool's consequence, with a safe default.

    A tool that declares `effects = True` but leaves `consequence` unset has an
    external effect by its own admission. It must not be treated as read-only:
    default it to `reversible`, which waits for approval below the `operate`
    level. Silence about an effect is never permission to take it.
    """
    declared = (getattr(tool, "consequence", "read") or "read").strip().lower()
    if declared in ("read", "reversible", "consequential"):
        if declared == "read" and getattr(tool, "effects", False):
            return "reversible"
        return declared
    return "consequential"  # an unknown declaration is treated as the strictest


def may_run_without_approval(consequence: str, autonomy: str) -> bool:
    """True when a step with this consequence may run at this autonomy level."""
    cons = (consequence or "read").strip().lower()
    return normalise_level(autonomy) in _AUTO_RUN.get(cons, set())


def requires_approval(tool: Any, autonomy: str, *, approval_enabled: bool = True) -> bool:
    """Whether executing `tool` must wait for the operator.

    A tool with no external effect never waits. A tool with an effect waits
    unless the autonomy level explicitly permits its consequence class.
    """
    if not getattr(tool, "effects", False):
        return False
    if not approval_enabled:
        # The global approval switch is off. Only a consequential tool still
        # waits, because that guard is not a preference.
        return _consequence(tool) == "consequential"
    return not may_run_without_approval(_consequence(tool), autonomy)


def explain(tool: Any, autonomy: str, *, approval_enabled: bool = True) -> str:
    """A one-line reason for the decision, for the ledger and the phone."""
    level = normalise_level(autonomy)
    cons = _consequence(tool)
    if not getattr(tool, "effects", False):
        return f"{tool.name} has no external effect; runs at any level."
    if requires_approval(tool, level, approval_enabled=approval_enabled):
        if cons == "consequential":
            return (f"{tool.name} is consequential (spends money, contacts a third "
                    f"party, or cannot be undone); it always waits for you.")
        return (f"{tool.name} affects something outside the app; at autonomy "
                f"'{level}' it waits for your approval.")
    return (f"{tool.name} is reversible and autonomy is '{level}'; it runs without "
            f"asking and is recorded in the ledger.")


def level_summary(autonomy: str) -> str:
    """A short description of a level, for the settings screen."""
    level = normalise_level(autonomy)
    return {
        "report": "Research and write reports. Never acts outside the app.",
        "assist": "Reports, plus reversible actions once you approve each one. "
                  "Spending and outreach always wait.",
        "operate": "Runs reversible actions (build, publish, deploy) without "
                   "stopping. Spending, email and legal steps still wait for you.",
    }[level]
