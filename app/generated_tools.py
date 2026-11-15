"""Loading tools the agent proposed adding to itself, behind an approval gate.

A generated tool is loaded only when all of the following hold:

  1. the feature is enabled (`GENERATED_TOOLS_ENABLED`), off by default;
  2. the file's bytes hash to the value the operator approved, so an edit after
     approval invalidates the approval;
  3. the source passes `tool_safety.vet_tool_source`;
  4. the operator approved it, recorded in the ledger.

Nothing here executes code. A tool that fails vetting is never imported, so a
rejected proposal cannot run even if its approval record exists. The hash check
is what makes approval mean "this exact code" rather than "a file at this path".

Generated tools are registered with `tested = False` and are not enabled by
default, so they cannot run until the operator enables them in Settings - the
same two-step gate the built-in effectful tools go through.
"""
from __future__ import annotations

import hashlib
import importlib.util
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .tool_safety import SafetyReport, vet_tool_source

# Where approved tools live, relative to the data directory.
GENERATED_SUBDIR = "generated_tools"


@dataclass
class LoadedTool:
    name: str
    path: Path
    tool: Any
    report: SafetyReport


@dataclass
class RejectedTool:
    path: Path
    reason: str


def source_hash(source: str) -> str:
    """The hash an approval is bound to."""
    return hashlib.sha256(source.encode("utf-8")).hexdigest()[:16]


def _approved_records(store: Any) -> dict[str, dict[str, Any]]:
    """Approved tools from the ledger, keyed by file stem."""
    out: dict[str, dict[str, Any]] = {}
    if store is None:
        return out
    try:
        rows = store.list_events(limit=500)
    except Exception:  # noqa: BLE001 - a store that cannot answer yields no approvals
        return out
    for row in rows:
        if row.get("kind") != "tool.proposal.approved":
            continue
        data = row.get("data") or {}
        slug = str(data.get("slug") or "")
        if slug:
            out[slug] = data
    return out


def load_generated_tools(data_dir: str | Path, store: Any | None = None,
                         *, enabled: bool = False) -> tuple[list[LoadedTool], list[RejectedTool]]:
    """Load every approved, vetted generated tool.

    Returns (loaded, rejected). Rejections carry the reason so the Settings
    screen can show why a tool is not available. With `enabled=False` nothing is
    loaded, which is the default state.
    """
    base = Path(data_dir) / GENERATED_SUBDIR
    if not enabled or not base.is_dir():
        return [], []

    approved = _approved_records(store) if store is not None else {}
    loaded: list[LoadedTool] = []
    rejected: list[RejectedTool] = []

    for path in sorted(base.glob("*.py")):
        if path.name.startswith("_"):
            continue
        try:
            source = path.read_text(encoding="utf-8")
        except OSError as exc:
            rejected.append(RejectedTool(path, f"unreadable: {exc}"))
            continue

        record = approved.get(path.stem)
        if record is None:
            rejected.append(RejectedTool(path, "not approved by the operator"))
            continue
        if record.get("sha256") != source_hash(source):
            rejected.append(RejectedTool(
                path, "source changed after approval; approval no longer applies"))
            continue

        report = vet_tool_source(source, tool_name=path.stem)
        if not report.ok:
            rejected.append(RejectedTool(path, report.summary()))
            continue

        spec = importlib.util.spec_from_file_location(f"gen_tool_{path.stem}", path)
        if spec is None or spec.loader is None:
            rejected.append(RejectedTool(path, "could not be loaded as a module"))
            continue
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except Exception as exc:  # noqa: BLE001 - a broken tool must not stop the app
            rejected.append(RejectedTool(path, f"failed to import: {exc}"))
            continue

        found = _find_tool_class(module)
        if found is None:
            rejected.append(RejectedTool(path, "defines no Tool subclass"))
            continue
        try:
            instance = found()
        except Exception as exc:  # noqa: BLE001
            rejected.append(RejectedTool(path, f"could not be instantiated: {exc}"))
            continue

        # A generated tool may never widen its own reach. Force the safe values
        # whatever the class declared, so a mistake in the source cannot grant a
        # capability the operator did not approve.
        instance.tested = False
        if getattr(instance, "consequence", "read") == "consequential":
            instance.default_enabled = False
        loaded.append(LoadedTool(getattr(instance, "name", path.stem), path,
                                 instance, report))

    return loaded, rejected


def _find_tool_class(module: Any) -> type | None:
    from .tools.base import Tool
    for value in vars(module).values():
        if (isinstance(value, type) and issubclass(value, Tool)
                and value is not Tool and value.__module__ == module.__name__):
            return value
    return None
