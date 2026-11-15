"""Background watchdog: re-verify generated artifacts on a fixed interval.

The orchestrator verifies an artifact once, right after it is built. This adds
the second half of the user's requirement: keep checking, on a timer, so a
regression is caught by the app rather than by the operator.

On each tick it:

  1. Finds every generated artifact still present on disk.
  2. Skips ones whose source has not changed since the last clean check (a
     fingerprint of the generated Python), so a healthy site is not re-run
     every interval.
  3. Re-runs verification. On failure it applies the same deterministic
     repairs the orchestrator uses, re-verifies, and records the outcome in
     the ledger and (for an unrepaired failure) the human-action queue.

It is deliberately single-threaded and bounded: one artifact at a time, a
maximum number per tick, and a minimum interval, so it cannot starve the
worker it is meant to protect.
"""
from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .verify import (verify_and_repair, verify_and_repair_async, verify_fastapi_shop,
                     repair_fastapi_shop)


@dataclass
class WatchdogState:
    running: bool = False
    interval: float = 300.0
    ticks: int = 0
    checked: int = 0
    repaired: int = 0
    failed: int = 0
    last_tick: float = 0.0
    last_error: str = ""
    fingerprints: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "running": self.running, "interval_seconds": self.interval,
            "ticks": self.ticks, "artifacts_checked": self.checked,
            "artifacts_repaired": self.repaired, "artifacts_failed": self.failed,
            "last_tick": self.last_tick, "last_error": self.last_error,
            "watching": len(self.fingerprints),
        }


def _fingerprint(root: Path) -> str:
    """A cheap content hash of the generated app, to skip unchanged artifacts."""
    main_py = root / "app" / "main.py"
    if not main_py.exists():
        return ""
    h = hashlib.sha256()
    for rel in ("app/main.py", "templates/pay.html", "templates/product.html",
                "templates/base.html", "data/products.json"):
        f = root / rel
        if f.exists():
            h.update(rel.encode())
            h.update(f.read_bytes())
    return h.hexdigest()


def discover_artifacts(data_dir: Path, *, max_items: int = 20) -> list[Path]:
    """Every generated FastAPI shop under the data directory."""
    found: list[Path] = []
    workspaces = data_dir / "workspaces"
    if not workspaces.exists():
        return found
    for main_py in workspaces.glob("*/*/app/main.py"):
        root = main_py.parent.parent
        found.append(root)
        if len(found) >= max_items:
            break
    return found


class Watchdog:
    """Runs verify-and-repair on a timer, inside the app's own event loop."""

    def __init__(self, settings: Any, store: Any, gateway: Any = None):
        self.settings = settings
        self.store = store
        self.gateway = gateway
        self.state = WatchdogState(
            interval=float(getattr(settings, "watchdog_interval", 300) or 300))
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        if not getattr(self.settings, "watchdog_enabled", True):
            return
        self._stop.clear()
        self.state.running = True
        self._task = asyncio.create_task(self._loop(), name="watchdog")

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
        self.state.running = False

    async def _loop(self) -> None:
        # A short first delay so startup work is not contended with a sweep.
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=min(30.0, self.state.interval))
        except asyncio.TimeoutError:
            pass
        while not self._stop.is_set():
            try:
                await self.sweep()
            except Exception as exc:  # a watchdog must never take the app down
                self.state.last_error = f"{type(exc).__name__}: {exc}"
            # The scout runs on its own, much longer cadence, checked each tick.
            try:
                await self.maybe_scout()
            except Exception as exc:  # noqa: BLE001 - never take the app down
                self.state.last_error = f"scout: {type(exc).__name__}: {exc}"
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.state.interval)
            except asyncio.TimeoutError:
                continue

    async def maybe_scout(self) -> None:
        """Run the tool scout if it is due.

        Due-ness is stored in the database, not in memory, so a restart does not
        re-run the scout and a missed month is caught on the next tick. Disabled
        by default: it spends model calls, so the operator turns it on.
        """
        if not getattr(self.settings, "tool_scout_enabled", False):
            return
        if self.gateway is None:
            return
        interval_days = int(getattr(self.settings, "tool_scout_interval_days", 30) or 30)
        last = float(self.store.db.get_setting("tool_scout_last_run", 0) or 0)
        now = time.time()
        if now - last < interval_days * 86400:
            return
        # Claim the slot before the work, so a slow scout cannot be started twice
        # by the next tick.
        self.store.db.set_setting("tool_scout_last_run", now)

        from .tool_scout import proposal_action_fields, scout_for_tool
        from .tools.base import ToolContext
        from .tools.research import ToolFetchPage

        # The scout must check the URL it cites, so it gets a real fetcher; an
        # unchecked proposal would put a dead link in the operator's queue.
        fetch_tool = ToolFetchPage()
        ctx = ToolContext(project_id="", task_id="", step_id="scout",
                          data_dir=str(self.settings.data_dir), settings=self.settings)

        async def fetch(url: str):
            return await fetch_tool.execute({"url": url, "max_chars": 400}, ctx)

        recent = [t.get("command", "") for t in self.store.list_tasks(limit=15)]
        proposal = await scout_for_tool(self.gateway, self._registry(), recent, fetch=fetch)
        if not proposal.propose:
            self.store.emit(None, None, None, "tool_scout.no_proposal",
                            summary=f"Scout found nothing to add: {proposal.reason}",
                            data={"source": proposal.source}, verification="verified")
            return

        fields = proposal_action_fields(proposal)
        # The queue's columns are fixed; the proposal metadata rides in `notes`
        # as JSON so the approval flow can find the slug and bind to its hash.
        fields["notes"] = json.dumps({
            "kind": "tool_proposal",
            "slug": proposal.slug,
            "consequence": proposal.consequence,
            "source_url": proposal.source_url,
            "sketch": proposal.sketch,
        })
        self.store.add_human_action("", None, **fields)
        self.store.emit(None, None, None, "tool_scout.proposed",
                        summary=f"Proposed tool '{proposal.name}' for review",
                        data={"slug": proposal.slug, "source_url": proposal.source_url,
                              "consequence": proposal.consequence,
                              "source_verified": proposal.source_verified,
                              "source_status": proposal.source_status},
                        verification="verified")

    def _registry(self) -> Any:
        """The tool registry, if the app exposed one to the watchdog."""
        return getattr(self, "registry", None)

    # -- one sweep ---------------------------------------------------------

    def _candidates(self) -> list[Path]:
        """Artifacts that need checking: present, and changed since last clean."""
        data_dir = Path(self.settings.data_dir)
        pending: list[Path] = []
        for root in discover_artifacts(data_dir):
            fp = _fingerprint(root)
            if not fp:
                continue
            if self.state.fingerprints.get(str(root)) == fp:
                continue  # unchanged since last clean check
            pending.append(root)
        return pending

    def _finish_tick(self, seen: set[str]) -> None:
        for gone in set(self.state.fingerprints) - seen:
            self.state.fingerprints.pop(gone, None)

    async def sweep(self) -> dict[str, Any]:
        """Check every stale artifact once, escalating to the model when needed.

        This is the production path: it runs on the app's event loop so the
        model-assisted repair can be awaited. `tick()` is the synchronous
        equivalent used by tests and callers that cannot await.
        """
        self.state.ticks += 1
        self.state.last_tick = time.time()
        seen: set[str] = set()
        results: list[dict[str, Any]] = []

        for root in self._candidates():
            seen.add(str(root))
            self.state.checked += 1
            outcome = await verify_and_repair_async(root, gateway=self.gateway)
            applied = [x.rule for x in outcome.repairs if x.changed]
            if outcome.ok:
                if applied:
                    self.state.repaired += 1
                self.state.fingerprints[str(root)] = _fingerprint(root)
            else:
                self.state.failed += 1
            self._record(root, outcome.ok, applied, outcome)
            results.append({"root": str(root), "ok": outcome.ok, "repairs": applied})

        self._finish_tick(seen)
        return {"tick": self.state.ticks, "checked": self.state.checked, "results": results}

    def tick(self) -> dict[str, Any]:
        """Synchronous sweep. Safe to call directly (used by tests)."""
        self.state.ticks += 1
        self.state.last_tick = time.time()
        seen: set[str] = set()
        results: list[dict[str, Any]] = []

        for root in self._candidates():
            seen.add(str(root))
            self.state.checked += 1
            outcome = verify_and_repair(
                root,
                verify=lambda r=root: verify_fastapi_shop(r),
                repair=lambda rep, r=root: repair_fastapi_shop(r, rep, gateway=self.gateway),
            )
            applied = [x.rule for x in outcome.repairs if x.changed]
            if outcome.ok:
                if applied:
                    self.state.repaired += 1
                self.state.fingerprints[str(root)] = _fingerprint(root)
            else:
                self.state.failed += 1
            self._record(root, outcome.ok, applied, outcome)
            results.append({"root": str(root), "ok": outcome.ok, "repairs": applied})

        self._finish_tick(seen)
        return {"tick": self.state.ticks, "checked": self.state.checked, "results": results}

    def _record(self, root: Path, ok: bool, applied: list[str], outcome: Any) -> None:
        """Write the sweep outcome to the ledger, and queue an action if broken."""
        project_id = self._project_for(root)
        if ok:
            if applied:
                self.store.emit(project_id, None, None, "watchdog.repaired",
                                summary=(f"Watchdog re-verified {root.name} and repaired it: "
                                         f"{', '.join(applied)}"),
                                data={"root": str(root), "repairs": applied},
                                verification="verified")
            return
        self.store.emit(project_id, None, None, "watchdog.failed", level="error",
                        summary=(f"Watchdog could not verify {root.name}: "
                                 f"{outcome.error or 'checks failed'}"),
                        data=outcome.to_dict(), verification="failed")
        if project_id is None:
            return
        # add_human_action reuses an open item with the same title, so a site
        # that keeps failing produces one action, not one per tick.
        self.store.add_human_action(
            project_id, None,
            title="A generated site is failing its checks",
            description=(f"The watchdog ran {root.name} and it did not pass: "
                         f"{outcome.error or 'one or more checks failed'}."),
            why="The app re-runs generated sites on a timer so a regression is caught early.",
            next_step="Open the activity ledger for the failing checks, then Retry the build.",
            risk="A site left unverified may be broken when a visitor reaches it.",
            est_cost="Free.")

    def _project_for(self, root: Path) -> str | None:
        """Best-effort mapping from an artifact path back to its project id."""
        try:
            return root.parent.name
        except Exception:
            return None
