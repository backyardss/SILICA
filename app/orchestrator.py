"""Orchestrator: the durable task state machine and its worker loop.

Design:
  * One asyncio worker loop inside the API process. It claims tasks with a lease
    so a second worker (or a restarted process) cannot run the same task twice.
  * After EVERY step the result is written to SQLite and mirrored into the sync
    outbox. That checkpoint is the unit of recovery.
  * On startup the loop resumes tasks left in `planning`/`running` from their
    last checkpoint. Steps already marked `done` are never re-executed, so a
    consequential action cannot be repeated after a restart.
  * Bounded retries, per-step timeouts, idempotency keys, pause/resume/cancel,
    approval gates for effectful tools, and a hard step cap.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import time
from typing import Any

from .config import Settings
from .db import new_id
from .gateway import ModelError, ModelGateway
from .planner import build_plan, model_plan
from .report import compose_report
from .store import Store
from .tools import Registry
from .tools.base import Tool, ToolContext

LEASE_SECONDS = 120


class Orchestrator:
    def __init__(self, settings: Settings, store: Store, registry: Registry,
                 gateway: ModelGateway):
        self.settings = settings
        self.store = store
        self.registry = registry
        self.gateway = gateway
        self.owner = f"{socket.gethostname()}-{new_id('w')}"
        self._running = False
        self._paused_global = False
        self._task: asyncio.Task | None = None
        self._active: set[str] = set()

    # ---------------- lifecycle ----------------
    async def start(self) -> None:
        self._running = True
        self._paused_global = bool(self.store.db.get_setting("global_paused", False))
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    def set_global_pause(self, paused: bool) -> None:
        self._paused_global = paused
        self.store.db.set_setting("global_paused", paused)

    @property
    def global_paused(self) -> bool:
        return self._paused_global

    # ---------------- worker loop ----------------
    async def _loop(self) -> None:
        while self._running:
            try:
                if not self._paused_global:
                    task = self._claim_next()
                    if task and task["id"] not in self._active:
                        self._active.add(task["id"])
                        asyncio.create_task(self._run_guarded(task["id"]))
                await self._prune()
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001 - the loop must never die
                try:
                    self.store.emit(None, None, None, "worker.error",
                                    summary=f"worker loop error: {exc}", level="error")
                except Exception:  # noqa: BLE001
                    pass
            await asyncio.sleep(1.5)

    async def _prune(self) -> None:
        # periodically drop acknowledged sync rows past retention
        if int(time.time()) % 600 < 2:
            try:
                self.store.prune_acknowledged(self.settings.retention_hours)
            except Exception:  # noqa: BLE001
                pass

    async def _run_guarded(self, task_id: str) -> None:
        try:
            await self.run_task(task_id)
        except Exception as exc:  # noqa: BLE001
            try:
                self.store.set_task_state(task_id, "failed", error=f"worker crash: {exc}")
            except Exception:  # noqa: BLE001
                pass
        finally:
            self._active.discard(task_id)

    def _claim_next(self) -> dict[str, Any] | None:
        """Claim the next runnable task under a short lease."""
        if len(self._active) >= self.settings.max_concurrent_tasks:
            return None
        now = time.time()
        for candidate in self.store.list_tasks(
                states=["queued", "planning", "running"], limit=25):
            lease_ok = (not candidate.get("lease_expires")
                        or candidate["lease_expires"] < now
                        or candidate.get("lease_owner") == self.owner)
            if not lease_ok:
                continue
            if candidate["id"] in self._active:
                continue
            self.store.update_task(candidate["id"], lease_owner=self.owner,
                                   lease_expires=now + LEASE_SECONDS)
            return self.store.get_task(candidate["id"])
        return None

    # ---------------- task execution ----------------
    async def run_task(self, task_id: str) -> None:
        task = self.store.get_task(task_id)
        if not task:
            return
        state = task["state"]
        if state in ("completed", "failed", "cancelled", "paused", "waiting_approval",
                     "waiting_external"):
            return

        # 1) plan if needed
        if not task.get("plan"):
            self.store.set_task_state(task_id, "planning")
            plan, source = await self._make_plan(task)
            self.store.update_task(task_id, plan_json=json.dumps(plan),
                                   current_step=0)
            self.store.create_steps(task_id, plan)
            self.store.emit(task["project_id"], task_id, None, "task.planned",
                            summary=f"Plan created with {len(plan)} steps (source: {source})",
                            data={"source": source, "steps": [
                                {"title": s["title"], "tool": s["tool"]} for s in plan]})
            self.store.set_task_state(task_id, "running")
            task = self.store.get_task(task_id)

        # 2) execute eligible steps
        executed = 0
        stall_guard = 0
        while executed < self.settings.max_steps:
            fresh = self.store.get_task(task_id)
            if not fresh:
                return
            if fresh["state"] in ("paused", "cancelled", "waiting_approval",
                                  "waiting_external", "failed", "completed"):
                return
            step = self.store.next_eligible_step(task_id)
            if step is None:
                if self.store.all_steps_terminal(task_id):
                    break
                # Steps remain but none is eligible: a dependency cycle or a
                # dangling dependency. Do not spin - fail the task with a reason.
                stall_guard += 1
                if stall_guard >= 3:
                    self.store.emit(task["project_id"], task_id, None, "task.stalled",
                                    summary="No eligible step but steps remain pending; "
                                            "failing to avoid a loop", level="error")
                    await self._finish(task_id, failed=True)
                    return
                await asyncio.sleep(0.5)
                continue
            stall_guard = 0
            await self._run_step(fresh, step)
            executed += 1
            self.store.update_task(task_id, lease_expires=time.time() + LEASE_SECONDS)

            # A step may have moved the task into a non-running state (approval,
            # pause, cancel). Respect that before deciding the task failed.
            after = self.store.get_task(task_id)
            if after and after["state"] in ("waiting_approval", "paused", "cancelled",
                                            "waiting_external"):
                return
            if self.store.required_step_failed(task_id):
                await self._finish(task_id, failed=True)
                return

        # 3) finish
        if self.store.all_steps_terminal(task_id):
            await self._finish(task_id, failed=self.store.required_step_failed(task_id))
        else:
            self.store.set_task_state(task_id, "running")

    async def _make_plan(self, task: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
        permissions = self._permissions()
        kind = task.get("kind", "general")
        command = task["command"]
        use_model = bool(self.store.db.get_setting("use_model_planner", True))
        # `web_build` must follow the template: the order build -> push -> deploy is
        # a correctness requirement (a service cannot deploy before its repository
        # exists), so it is not left to the model to reorder or drop.
        if kind in ("business_investigation", "web_build") or not use_model:
            return build_plan(command, kind, self.registry, permissions, self.settings.max_steps)
        plan, source = await model_plan(command, kind, self.registry, permissions,
                                        self.gateway, self.settings.max_steps)
        if source != "model":
            plan2, src2 = build_plan(command, kind, self.registry, permissions,
                                     self.settings.max_steps)
            return plan2, src2
        return plan, source

    def _permissions(self) -> dict[str, bool]:
        perms = self.store.db.get_setting("tool_permissions")
        if not isinstance(perms, dict):
            perms = {}
        return {t.name: perms.get(t.name, t.default_enabled) for t in self.registry.all()}

    async def _run_step(self, task: dict[str, Any], step: dict[str, Any]) -> None:
        tool = self.registry.get(step["tool"])
        if tool is None:
            self.store.update_step(step["id"], status="failed", error="unknown tool")
            self.store.emit(task["project_id"], task["id"], step["id"], "step.failed",
                            tool=step["tool"], summary=f"Unknown tool {step['tool']}",
                            level="error", verification="failed")
            return

        # Enforce permissions at execution time as well as at planning time.
        if not self._permissions().get(tool.name, tool.default_enabled):
            self._record_tool_disabled(task, step, tool)
            return

        # A tool that reaches outside the app is gated on the operator's consent.
        # The gate is not a refusal: once the operator has enabled the tool and
        # approved this specific step, the tool runs for real. We mark the step
        # rather than failing it, so the approval is a state the phone can render
        # and the operator can act on, not a disguised error.
        if tool.effects and self.settings.require_approval_for_effects \
                and step.get("approval_status") != "granted":
            preview = self._approval_preview(tool, step)
            self.store.update_step(
                step["id"], status="pending", approval_status="required",
                approval_preview=json.dumps(preview),
                error="awaiting your approval")
            self.store.set_task_state(
                task["id"], "waiting_approval",
                approval_reason=f"'{step['title']}' uses {tool.name}, which affects "
                                f"something outside this app.")
            self.store.emit(task["project_id"], task["id"], step["id"], "approval.required",
                            tool=tool.name,
                            summary=f"Approval needed: {step['title']}",
                            data=preview, approval="required", level="warning")
            return

        self.store.update_step(step["id"], status="running",
                               started_at=time.time(), attempts=step["attempts"] + 1)
        self.store.emit(task["project_id"], task["id"], step["id"], "step.start",
                        tool=tool.name, summary=f"Running: {step['title']}",
                        approval="granted" if step.get("approval_status") == "granted"
                        else "not_required")

        ctx = ToolContext(project_id=task["project_id"], task_id=task["id"],
                          step_id=step["id"], data_dir=str(self.settings.data_dir),
                          settings=self.settings, gateway=self.gateway, store=self.store)

        args = dict(step["args"])
        # A template step may carry a slug placeholder. Fill it from the project's
        # own name so the generated repository and service have a stable identifier.
        if "{{SLUG}}" in json.dumps(args):
            project = self.store.get_project(task["project_id"]) or {}
            base = project.get("name") or task["command"]
            slug = re.sub(r"[^a-z0-9]+", "-", str(base).lower()).strip("-")[:40] or "site"
            args = json.loads(json.dumps(args).replace("{{SLUG}}", slug))
        if isinstance(args.get("content"), str) and args["content"] == "{{REPORT}}":
            report, sources, generator = await compose_report(
                task["command"], task.get("kind", "general"),
                self.store.list_events(task_id=task["id"], limit=400),
                self.store.list_findings(task["project_id"]), self.gateway,
                human_actions=self.store.list_human_actions(project_id=task["project_id"]))
            args["content"] = report
            self.store.emit(task["project_id"], task["id"], step["id"], "report.composed",
                            summary=f"Report composed ({generator}, {len(sources)} sources)",
                            data={"generator": generator, "sources": sources},
                            verification="verified")

        timeout = min(tool.timeout, self.settings.tool_timeout * 4)
        try:
            result = await asyncio.wait_for(tool.execute(args, ctx), timeout=timeout)
        except asyncio.TimeoutError:
            self._record_step_failure(task, step, tool.name, f"tool timed out after {timeout}s")
            return

        result_dict = result.to_dict()
        # A missing credential is a wait, not a failure. The tool already queued a
        # human-action item naming what to provide; mark the step blocked so the
        # task finishes as "waiting on you" rather than "failed".
        blocked = (not result.ok and isinstance(result.output, dict)
                   and result.output.get("missing_credential"))
        self.store.update_step(
            step["id"], status="blocked" if blocked else ("done" if result.ok else "failed"),
            output_json=json.dumps(result_dict), error=result.error,
            finished_at=time.time())
        self.store.emit(
            task["project_id"], task["id"], step["id"],
            "step.blocked" if blocked else ("step.result" if result.ok else "step.failed"),
            tool=tool.name,
            summary=result.summary or f"{tool.name} {'ok' if result.ok else 'failed'}",
            data={"output": result.output, "sources": result.sources,
                  "error": result.error, "args": args},
            level="warning" if blocked else ("info" if result.ok else "error"),
            verification="verified" if result.verified else "reported",
            files=result.files, retry=step["attempts"])

        # Persist any findings a research step produced so the report can cite them.
        for src in result.sources or []:
            self.store.add_finding(
                task["project_id"], task["id"], title=src.get("title", ""),
                url=src.get("url", ""), publisher=src.get("publisher", ""),
                published_at=str(src.get("published_at", "")),
                excerpt=(src.get("snippet") or "")[:1500],
                claim=f"Source surfaced by {tool.name} for: {step['title']}",
                confidence="medium", kind="source",
                limitations="Snippet only; not independently verified.")

        if not result.ok:
            self._maybe_retry(task, step, tool.name, result.error or "failed")

    def _record_tool_disabled(self, task: dict[str, Any], step: dict[str, Any],
                              tool: Tool) -> None:
        """A tool that is off is held, not skipped silently.

        The step stays in the plan as `blocked` and a human-action item records how
        to switch the tool on, so the operator can see that the step exists and what
        it needs. Retry re-runs it once the tool is enabled.
        """
        creds = ", ".join(tool.requires_credentials) or "no credentials, but the tool is off"
        self.store.update_step(
            step["id"], status="blocked", error=f"{tool.name} is disabled in tool permissions",
            finished_at=time.time())
        self.store.emit(task["project_id"], task["id"], step["id"], "step.blocked",
                        tool=tool.name, level="warning", verification="skipped",
                        summary=f"Held {tool.name}: disabled in tool permissions")
        self.store.add_human_action(
            task["project_id"], task_id=task["id"],
            title=f"Enable the '{tool.name}' tool",
            description=(f"'{step['title']}' is waiting because {tool.name} is switched off. "
                         f"The rest of the task ran; this step will run once the tool is on."),
            why=f"{tool.name} is disabled in Settings → Tool permissions. It {tool.description}",
            next_step=(f"Turn on '{tool.name}' in Settings → Tool permissions"
                       + (f" and provide {creds}" if tool.requires_credentials else "")
                       + ", then press Retry on this task."),
            risk="Review the tool's effects before enabling it; effectful tools act outside this app.",
            est_cost="Free to enable. Any spend the tool itself makes is separate and never automatic.")

    def _record_step_failure(self, task: dict[str, Any], step: dict[str, Any],
                             tool: str, error: str) -> None:
        self.store.update_step(step["id"], status="failed", error=error,
                               finished_at=time.time())
        self.store.emit(task["project_id"], task["id"], step["id"], "step.failed",
                        tool=tool, summary=f"{tool} failed: {error}", level="error",
                        verification="failed", retry=step["attempts"])

    def _maybe_retry(self, task: dict[str, Any], step: dict[str, Any],
                     tool: str, error: str) -> None:
        attempts = step["attempts"]
        if attempts < 2:
            self.store.update_step(step["id"], status="retrying")
            self.store.emit(task["project_id"], task["id"], step["id"], "step.retry",
                            tool=tool, summary=f"Retrying {tool} (attempt {attempts + 2})",
                            level="warning", retry=attempts + 1, verification="pending")
        else:
            self.store.emit(task["project_id"], task["id"], step["id"], "step.gave_up",
                            tool=tool, summary=f"Gave up on {tool} after {attempts + 1} attempts: {error}",
                            level="error", retry=attempts + 1, verification="failed")

    async def _finish(self, task_id: str, failed: bool) -> None:
        task = self.store.get_task(task_id)
        if not task:
            return
        steps = self.store.list_steps(task_id)
        done = [s for s in steps if s["status"] == "done"]
        failed_steps = [s for s in steps if s["status"] == "failed"]
        blocked_steps = [s for s in steps if s["status"] == "blocked"]
        summary = (f"{len(done)}/{len(steps)} steps completed"
                   + (f", {len(failed_steps)} failed" if failed_steps else "")
                   + (f", {len(blocked_steps)} waiting on you" if blocked_steps else ""))
        if failed and not done:
            self.store.set_task_state(task_id, "failed", error=summary,
                                      result_summary=summary)
        elif failed:
            self.store.set_task_state(task_id, "completed", result_summary=summary + " (with errors)")
        elif blocked_steps:
            self.store.set_task_state(
                task_id, "completed",
                result_summary=summary + " — the held steps resume once you provide the credentials")
        else:
            self.store.set_task_state(task_id, "completed", result_summary=summary)
        self.store.emit(task["project_id"], task_id, None, "task.finished",
                        summary=f"Task {'failed' if failed else 'completed'}: {summary}",
                        level="error" if (failed and not done) else "info",
                        verification="verified")

    # ---------------- controls ----------------
    def pause_task(self, task_id: str, reason: str = "") -> None:
        self.store.set_task_state(task_id, "paused", error=reason or None)

    def resume_task(self, task_id: str) -> None:
        task = self.store.get_task(task_id)
        if task and task["state"] in ("paused", "waiting_external", "waiting_approval"):
            self.store.set_task_state(task_id, "running")
            for s in self.store.list_steps(task_id):
                if s["status"] == "retrying":
                    self.store.update_step(s["id"], status="pending")

    def cancel_task(self, task_id: str, reason: str = "") -> None:
        self.store.set_task_state(task_id, "cancelled", error=reason or None)

    def retry_task(self, task_id: str) -> dict[str, Any]:
        """Reset failed steps and re-queue the task."""
        task = self.store.get_task(task_id)
        if not task:
            return {"ok": False, "error": "task not found"}
        if task["state"] not in ("failed", "completed", "cancelled"):
            return {"ok": False, "error": f"cannot retry a task in state {task['state']}"}
        for s in self.store.list_steps(task_id):
            if s["status"] in ("failed", "retrying"):
                self.store.update_step(s["id"], status="pending", error=None, attempts=0)
            elif s["status"] == "blocked":
                # A blocked step is waiting on the operator. Retry is them saying they
                # have done their part, so clear the hold and try again.
                self.store.update_step(s["id"], status="pending", error=None,
                                       approval_status="not_required")
            elif s.get("approval_status") == "rejected":
                # A retry is a fresh decision: the step goes back to needing approval
                # rather than staying refused.
                self.store.update_step(s["id"], approval_status="not_required",
                                       status="pending", error=None)
        self.store.set_task_state(task_id, "running", error=None)
        return {"ok": True}

    def _approval_preview(self, tool: Tool, step: dict[str, Any]) -> dict[str, Any]:
        """Plain description of what the step will do, for the phone to render.

        The operator is consenting to something specific, so the preview names the
        action and its concrete arguments rather than just the tool. Credentials
        the tool still needs are listed so approval is not wasted on a step that
        cannot complete.
        """
        missing = [c for c in (tool.requires_credentials or []) if not os.getenv(c, "").strip()]
        return {
            "tool": tool.name,
            "action": tool.description,
            "title": step["title"],
            "arguments": step.get("args", {}),
            "irreversible": tool.name in ("send_email", "publish_site"),
            "spends_money": tool.name == "purchase_order",
            "missing_credentials": missing,
            "ready": not missing,
            "note": ("Ready to run once you approve." if not missing else
                     "This will prepare everything it can, then report that "
                     + ", ".join(missing) + " is still needed before it can finish."),
        }

    def approve(self, task_id: str, reason: str = "") -> dict[str, Any]:
        """Approve the step gated on consent and let the worker continue."""
        task = self.store.get_task(task_id)
        if not task or task["state"] != "waiting_approval":
            return {"ok": False, "error": "task is not waiting for approval"}
        approved = 0
        for s in self.store.list_steps(task_id):
            if s.get("approval_status") == "required":
                self.store.update_step(s["id"], status="pending", error=None,
                                       approval_status="granted", approved_at=time.time())
                self.store.emit(task["project_id"], task_id, s["id"], "approval.granted",
                                tool=s["tool"], summary=f"Approved: {s['title']}",
                                approval="granted")
                approved += 1
        if not approved:
            return {"ok": False, "error": "no step is awaiting approval"}
        self.store.set_task_state(task_id, "running", approval_reason=None)
        return {"ok": True, "approved": approved}

    def reject(self, task_id: str, reason: str = "") -> dict[str, Any]:
        """Refuse the gated step. The step is skipped, never run."""
        task = self.store.get_task(task_id)
        if not task:
            return {"ok": False, "error": "task not found"}
        for s in self.store.list_steps(task_id):
            if s.get("approval_status") == "required":
                self.store.update_step(s["id"], status="skipped",
                                       approval_status="rejected",
                                       error=f"rejected by operator: {reason}"[:300])
                self.store.emit(task["project_id"], task_id, s["id"], "approval.rejected",
                                tool=s["tool"], summary=f"Rejected: {s['title']}",
                                data={"reason": reason}, approval="rejected",
                                level="warning")
        self.store.set_task_state(task_id, "running", approval_reason=None)
        return {"ok": True}

    def submit(self, project_id: str, command: str, kind: str = "general",
               priority: int = 5, client_task_id: str | None = None) -> dict[str, Any]:
        task = self.store.create_task(project_id, command, kind=kind, priority=priority,
                                      task_id=client_task_id)
        return task
