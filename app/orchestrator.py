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
from pathlib import Path
from typing import Any

from .config import Settings
from .db import new_id
from .gateway import ModelError, ModelGateway
from .planner import build_plan, model_plan
from .report import compose_report
from .store import Store
from .tools import Registry
from .tools.base import Tool, ToolContext

def _is_placeholder_content(content: str) -> bool:
    """True when a model wrote an instruction to itself instead of an answer.

    A planner sometimes emits a `write_file` step whose "content" is the task
    restated plus a bracketed directive ("[Write a concise definition...]"). The
    file is then a template, not a report, but the step reports success and the
    task looks complete. Treat that as unfilled so `compose_report` runs instead.
    """
    text = content.strip()
    if not text:
        return True
    if len(text) > 600:
        return False
    bracketed = re.findall(r"\[[^\]]{15,}\]", text)
    if bracketed:
        return True
    directive = re.search(
        r"\b(write|include|insert|fill in|replace|add|provide|summari[sz]e|cite)\b"
        r"[^.\n]{0,60}\b(here|below|this section)\b", text, re.I)
    if directive and text.count("\n") >= 1 and not re.search(r"https?://", text):
        return True
    return False


class Orchestrator:
    def __init__(self, settings: Settings, store: Store, registry: Registry,
                 gateway: ModelGateway, credentials: Any = None):
        self.settings = settings
        self.store = store
        self.registry = registry
        self.gateway = gateway
        self.credentials = credentials
        self.owner = f"{socket.gethostname()}-{new_id('w')}"
        self._running = False
        self._paused_global = False
        self._task: asyncio.Task | None = None
        self._active: set[str] = set()
        # Per-step log of what self-repair tried, so the human-action item can
        # report exactly what happened rather than a bare "it failed".
        self._repair_log: dict[str, list[str]] = {}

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

    def _lease(self) -> int:
        """How long this worker's claim stays valid, in seconds."""
        try:
            return max(60, int(getattr(self.settings, "lease_seconds", 600) or 600))
        except (TypeError, ValueError):
            return 600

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
                                   lease_expires=now + self._lease())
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
            # Planning is a model call and can be slow; hold the claim across it.
            self.store.update_task(task_id, lease_owner=self.owner,
                                   lease_expires=time.time() + self._lease())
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
        reactions = 0
        max_reactions = int(getattr(self.settings, "max_react_steps", 8) or 8)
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
            # Renew the claim right before the step, so the time a long step
            # spends running does not eat into the lease and let another worker
            # pick the task up and repeat the step.
            self.store.update_task(task_id, lease_owner=self.owner,
                                   lease_expires=time.time() + self._lease())
            await self._run_step(fresh, step)
            executed += 1
            self.store.update_task(task_id, lease_expires=time.time() + self._lease())

            # A step may have moved the task into a non-running state (approval,
            # pause, cancel). Respect that before deciding the task failed.
            after = self.store.get_task(task_id)
            if after and after["state"] in ("waiting_approval", "paused", "cancelled",
                                            "waiting_external"):
                return
            if self.store.required_step_failed(task_id):
                await self._finish(task_id, failed=True)
                return

            # The reactive loop: after a real result, let the model look at the
            # brief and decide whether the remaining plan is still right. Bounded
            # by max_reactions so it can never run away, and skipped entirely when
            # the task is already finished or the setting is off.
            if (getattr(self.settings, "reactive", False) and reactions < max_reactions
                    and not self.store.all_steps_terminal(task_id)):
                stop = await self._react(after or fresh, task_id)
                reactions += 1
                if stop:
                    # The model judged the goal met (or not worth more work). Skip
                    # the steps that never ran so the task can finish cleanly,
                    # rather than leaving it "running" and being picked up again.
                    self._skip_pending(task_id, reason="reactive stop")
                    break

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
        # What this project already knows, so a follow-up command builds on it
        # instead of planning blind and repeating work (see app/context.py).
        context = self._project_context(task)
        # `web_build` must follow the template: the order build -> push -> deploy is
        # a correctness requirement (a service cannot deploy before its repository
        # exists), so it is not left to the model to reorder or drop.
        if kind in ("business_investigation", "web_build") or not use_model:
            return build_plan(command, kind, self.registry, permissions, self.settings.max_steps)
        plan, source = await model_plan(command, kind, self.registry, permissions,
                                        self.gateway, self.settings.max_steps,
                                        project_context=context)
        if source != "model":
            plan2, src2 = build_plan(command, kind, self.registry, permissions,
                                     self.settings.max_steps)
            return plan2, src2
        return plan, source

    def _project_context(self, task: dict[str, Any]) -> str:
        """Compile this project's durable memory for the planner. Never raises."""
        from .context import build_project_context

        try:
            workspace = self.settings.data_dir / "workspaces" / task["project_id"]
            return build_project_context(self.store, task["project_id"],
                                         current_task_id=task.get("id"),
                                         workspace=workspace)
        except Exception as exc:  # noqa: BLE001 - memory is an aid, not a dependency
            try:
                self.store.emit(task.get("project_id"), task.get("id"), None,
                                "context.error",
                                summary=f"Project memory unavailable: {exc}",
                                level="warning")
            except Exception:  # noqa: BLE001
                pass
            return ""

    def _skip_pending(self, task_id: str, reason: str) -> int:
        """Mark not-yet-run steps as skipped so a finished task stays finished.

        Used when the reactive loop stops early: the steps that never ran are
        recorded as skipped (visible in the ledger and on the phone) rather than
        left `pending`, which would make the worker pick the task up again.
        """
        n = 0
        for s in self.store.list_steps(task_id):
            if s["status"] in ("pending", "retrying"):
                self.store.update_step(s["id"], status="skipped",
                                       error=f"not run: {reason}",
                                       finished_at=time.time())
                n += 1
        return n

    async def _react(self, task: dict[str, Any], task_id: str) -> bool:
        """Let the model revise the remaining work in light of a real result.

        Returns True when the loop should stop (the goal is met or the model said
        so). Every proposed step is validated by `reactive.decide` against the
        registry and each tool's schema before it is written, so an invalid
        proposal can never reach execution. The decision and its reason are
        recorded in the ledger, so the phone can show why the plan changed.
        """
        from .reactive import decide

        permissions = self._permissions()
        try:
            reaction = await decide(self.store, task, self.registry, permissions,
                                    self.gateway, self.settings)
        except Exception as exc:  # noqa: BLE001
            # The reactive loop is advisory: any failure must leave the original
            # plan to run, never abort the task.
            self.store.emit(task["project_id"], task_id, None, "task.react",
                            summary=f"Reactive loop skipped after an error: {exc}",
                            level="warning", verification="skipped")
            return False
        if reaction.source != "model" or reaction.action == "continue":
            if reaction.action == "stop":
                self.store.emit(task["project_id"], task_id, None, "task.react",
                                summary=f"Reactive loop stopped the task: {reaction.reason or 'goal met'}",
                                data={"action": "stop", "reason": reaction.reason},
                                verification="verified")
                return True
            return False

        if reaction.action == "stop":
            self.store.emit(task["project_id"], task_id, None, "task.react",
                            summary=f"Reactive loop stopped the task: {reaction.reason or 'goal met'}",
                            data={"action": "stop", "reason": reaction.reason},
                            verification="verified")
            return True

        if reaction.action == "insert":
            fresh = self._dedupe_new_steps(task_id, reaction.steps)
            if not fresh:
                self.store.emit(task["project_id"], task_id, None, "task.react",
                                summary="Reactive loop proposed a step that already "
                                        "exists; ignoring it",
                                data={"action": "insert", "deduplicated": True},
                                level="warning", verification="skipped")
                return False
            created = self.store.append_steps(task_id, fresh)
            self.store.emit(
                task["project_id"], task_id, None, "task.react",
                summary=(f"Reactive loop added {len(created)} step(s)"
                         + (f": {reaction.reason}" if reaction.reason else "")),
                data={"action": "insert", "reason": reaction.reason,
                      "steps": [{"title": s["title"], "tool": s["tool"]} for s in created]},
                verification="pending")
            return False

        if reaction.action == "revise":
            fresh = self._dedupe_new_steps(task_id, reaction.steps)
            dropped = self.store.drop_pending_steps(task_id)
            created = self.store.append_steps(task_id, fresh)
            self.store.emit(
                task["project_id"], task_id, None, "task.react",
                summary=(f"Reactive loop revised the remaining plan: replaced "
                         f"{dropped} step(s) with {len(created)}"
                         + (f" — {reaction.reason}" if reaction.reason else "")),
                data={"action": "revise", "reason": reaction.reason, "dropped": dropped,
                      "steps": [{"title": s["title"], "tool": s["tool"]} for s in created]},
                verification="pending")
            return False

        return False

    def _dedupe_new_steps(self, task_id: str,
                          steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Drop proposed steps that duplicate a step already in the task.

        Without this, a model that keeps proposing the same useful-looking step
        would grow the plan on every reaction. Two steps are treated as the same
        when either:

          * the same tool is called with the same arguments, or
          * the same tool is called and the normalised titles match.

        The second rule exists because a model re-proposing planned work rarely
        reproduces its arguments exactly - it paraphrases the title and tweaks the
        query. Comparing only arguments let those through, and the plan grew with
        near-copies of steps that had not even run yet.
        """
        def _norm(text: Any) -> str:
            return " ".join(str(text or "").lower().split()).strip(" .:;,-")

        def _args(s: dict[str, Any]) -> str:
            return json.dumps(s.get("args") or {}, sort_keys=True)

        seen_args: set[tuple[str, str]] = set()
        seen_titles: set[tuple[str, str]] = set()
        for s in self.store.list_steps(task_id):
            seen_args.add((s["tool"], _args(s)))
            seen_titles.add((s["tool"], _norm(s.get("title"))))

        out: list[dict[str, Any]] = []
        for s in steps:
            tool = s["tool"]
            args_key = (tool, _args(s))
            title_key = (tool, _norm(s.get("title")))
            if args_key in seen_args or title_key in seen_titles:
                continue
            seen_args.add(args_key)
            seen_titles.add(title_key)
            out.append(s)
        return out

    def _permissions(self) -> dict[str, bool]:
        perms = self.store.db.get_setting("tool_permissions")
        if not isinstance(perms, dict):
            perms = {}
        return {t.name: perms.get(t.name, t.default_enabled) for t in self.registry.all()}

    async def _run_step(self, task: dict[str, Any], step: dict[str, Any]) -> None:
        tool = self.registry.get(step["tool"])
        if tool is None:
            # A plan can name a tool that does not exist. Treat that as a
            # repairable failure rather than a dead end: the model is asked to
            # re-point the step at a real tool, and the proposal is validated
            # against the registry before it is substituted.
            await self._handle_step_failure(task, step, step["tool"],
                                            f"no tool named {step['tool']!r} in the registry")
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
        #
        # Whether a given effect needs asking is decided by the autonomy policy
        # (app/autonomy.py): read-only work never asks, a reversible action may
        # run on its own at the "operate" level, and a consequential action -
        # spending money, emailing a third party, a legal commitment - always
        # waits, at every level.
        from .autonomy import explain, requires_approval

        autonomy = getattr(self.settings, "autonomy", "assist")
        if requires_approval(tool, autonomy,
                             approval_enabled=self.settings.require_approval_for_effects) \
                and step.get("approval_status") != "granted":
            preview = self._approval_preview(tool, step, task["project_id"])
            preview["policy"] = explain(tool, autonomy,
                                        approval_enabled=self.settings.require_approval_for_effects)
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

        # A reversible action that the autonomy policy allows is recorded as such,
        # so the ledger distinguishes "ran without asking" from "you approved it".
        auto_approved = (tool.effects and step.get("approval_status") != "granted"
                         and not requires_approval(
                             tool, autonomy,
                             approval_enabled=self.settings.require_approval_for_effects))
        if auto_approved:
            self.store.emit(task["project_id"], task["id"], step["id"], "approval.auto",
                            tool=tool.name,
                            summary=f"Ran without asking (autonomy {autonomy}): {step['title']}",
                            data={"policy": explain(tool, autonomy)}, approval="auto",
                            verification="verified")

        self.store.update_step(step["id"], status="running",
                               started_at=time.time(), attempts=step["attempts"] + 1)
        self.store.emit(task["project_id"], task["id"], step["id"], "step.start",
                        tool=tool.name, summary=f"Running: {step['title']}",
                        approval="auto" if auto_approved else (
                            "granted" if step.get("approval_status") == "granted"
                            else "not_required"))

        ctx = ToolContext(project_id=task["project_id"], task_id=task["id"],
                          step_id=step["id"], data_dir=str(self.settings.data_dir),
                          settings=self.settings, gateway=self.gateway, store=self.store,
                          credentials=self.credentials)

        args = dict(step["args"])
        # A template step may carry a slug placeholder. Fill it from the project's
        # own name so the generated repository and service have a stable identifier.
        if "{{SLUG}}" in json.dumps(args):
            project = self.store.get_project(task["project_id"]) or {}
            base = project.get("name") or task["command"]
            slug = re.sub(r"[^a-z0-9]+", "-", str(base).lower()).strip("-")[:40] or "site"
            args = json.loads(json.dumps(args).replace("{{SLUG}}", slug))
        if isinstance(args.get("content"), str) and (
                args["content"] == "{{REPORT}}" or _is_placeholder_content(args["content"])):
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

        # The outer deadline must not be shorter than the tool's own budget, or the
        # worker would kill a command the sandbox is still legitimately running.
        if getattr(tool, "environment", "") == "sandboxed_subprocess":
            cap = int(getattr(self.settings, "sandbox_command_timeout", 300) or 300) + 30
        else:
            cap = self.settings.tool_timeout * 4
        timeout = min(tool.timeout, cap)
        try:
            result = await asyncio.wait_for(tool.execute(args, ctx), timeout=timeout)
        except asyncio.TimeoutError:
            await self._handle_step_failure(task, step, tool.name,
                                            f"tool timed out after {timeout}s")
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

        if blocked:
            # A missing credential is a wait the operator resolves, not a fault to
            # repair: the tool already queued an action naming what to provide.
            return

        if not result.ok:
            await self._handle_step_failure(task, step, tool.name, result.error or "failed")
            return

        # A successful build is not the same as a working build. For tools that
        # declare an artifact kind, run the artifact here, repair it if it
        # fails, and re-run until it passes or the repair rounds run out. This
        # is what stops a broken site being reported as done.
        if result.ok and getattr(tool, "artifact_kind", ""):
            await self._verify_artifact(task, step, tool, args, ctx, result)

    async def _verify_artifact(self, task: dict[str, Any], step: dict[str, Any],
                               tool: Tool, args: dict[str, Any], ctx: ToolContext,
                               result: Any) -> None:
        """Run the generated artifact, repair it, and record the outcome honestly."""
        from .verify import verify_and_repair_async
        root = tool.artifact_root(args, ctx)
        if root is None or not Path(root).exists():
            return
        root = Path(root)

        def on_event(kind: str, data: dict[str, Any]) -> None:
            if kind == "verify.result":
                ok = bool(data.get("ok"))
                summary = "Artifact verified" if ok else "Artifact verification failed"
                level = "info" if ok else "error"
                verification = "verified" if ok else "failed"
            elif kind == "repair.start":
                summary, level, verification = "Repairing generated artifact", "warning", "pending"
            elif kind == "repair.result":
                applied = int(data.get("changed") or 0)
                summary = (f"Repair applied ({applied} rule(s))" if applied
                           else "No deterministic rule applied; escalating")
                level, verification = "info" if applied else "warning", "pending"
            elif kind == "repair.escalate":
                summary = "Asking the model to repair the artifact"
                level, verification = "warning", "pending"
            elif kind == "repair.model":
                summary = ("Model repair applied" if data.get("changed")
                           else "Model repair did not help")
                level, verification = "info" if data.get("changed") else "warning", "pending"
            else:
                summary, level, verification = kind, "info", "pending"
            self.store.emit(task["project_id"], task["id"], step["id"], f"artifact.{kind}",
                            tool=tool.name, summary=summary, data=data, level=level,
                            verification=verification)

        outcome = await verify_and_repair_async(
            root, gateway=self.gateway, on_event=on_event)

        # Merge the verification result into the step's stored output so the
        # phone can render it, and set `verified` to the truth.
        out = result.to_dict()
        out["verification"] = outcome.to_dict()
        self.store.update_step(step["id"], output_json=json.dumps(out))

        if outcome.ok:
            self.store.emit(
                task["project_id"], task["id"], step["id"], "artifact.verified",
                tool=tool.name,
                summary=(f"Verified by running it: {len(outcome.report.checks)} checks passed"
                         + (f" after {len([r for r in outcome.repairs if r.changed])} repair(s)"
                            if outcome.repairs else "")),
                data={"checks": [c.name for c in outcome.report.checks],
                      "repairs": [r.rule for r in outcome.repairs if r.changed]},
                verification="verified")
        else:
            # Do not let an unverified artifact pass as done: that would let the
            # push and deploy steps run against a broken build. Mark the step
            # failed so its dependents are held, and queue an action for the
            # operator naming exactly what did not pass.
            reason = outcome.error or "one or more checks failed"
            self.store.update_step(step["id"], status="failed",
                                   error=f"artifact not verified: {reason}")
            self.store.emit(
                task["project_id"], task["id"], step["id"], "artifact.unverified",
                tool=tool.name, level="error", verification="failed",
                summary=f"Could not verify the generated artifact: {reason}",
                data=outcome.to_dict())
            self.store.add_human_action(
                task["project_id"], task_id=task["id"],
                title="Generated artifact failed its checks",
                description=(f"The {tool.name} step ran, but running the result failed: "
                             f"{reason}. It has not been reported as working, and the "
                             "steps that deploy it are held."),
                why="The app only marks generated work verified after running it. This one did not pass.",
                next_step="Review the artifact checks in the activity ledger, then Retry the task.",
                risk="Deploying an unverified artifact could expose the fault publicly.",
                est_cost="Free.")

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

    async def _handle_step_failure(self, task: dict[str, Any], step: dict[str, Any],
                                   tool: str, error: str) -> None:
        """Diagnose a failed step and try to solve it before giving up.

        The order mirrors the artifact ladder: classify the failure, then act on
        the cheapest fix. A transient error is retried after a backoff; a bad
        argument list or an unusable tool is repaired by the model (arguments
        validated against the tool's schema, tool name validated against the
        registry) and retried with the corrected step. Only when nothing works
        does the step fail, and then the queued action carries the diagnosis.
        """
        from .recovery import classify_failure

        diag = classify_failure(tool=tool, error=error,
                                known_tools=self.registry.names())
        self.store.emit(task["project_id"], task["id"], step["id"], "step.diagnosed",
                        tool=tool, summary=f"{tool} failed ({diag.category}): {diag.reason}",
                        data=diag.to_dict(), level="warning", verification="pending")

        # A missing credential is not a failure the app should fight: the tool has
        # already queued an action naming what to provide.
        if diag.category in ("transient", "bad-args", "unknown-tool", "tool-error"):
            if await self._attempt_step_repair(task, step, tool, diag, error):
                return

        # No repair worked: record the failure with the diagnosis attached, and
        # leave a human-action item that explains what was tried.
        self._record_step_failure(task, step, tool, error)
        self.store.update_step(
            step["id"],
            output_json=json.dumps({"diagnosis": diag.to_dict(),
                                    "attempted": self._repair_log.get(step["id"], [])}))
        self.store.add_human_action(
            task["project_id"], task_id=task["id"],
            title=f"Step could not be completed automatically: {step.get('title')}",
            description=(f"The step '{step.get('title')}' (tool: {tool}) failed and the app "
                         f"could not fix it on its own.\n\nDiagnosis: {diag.category} — {diag.reason}"
                         + (f"\n\nWhat was tried: {'; '.join(self._repair_log.get(step['id'], []))}"
                            if self._repair_log.get(step["id"]) else "")),
            why="The app tried to repair this step itself and could not, so it needs you.",
            next_step=("Review the step in the activity ledger, adjust the project's inputs, "
                       "then press Retry on this task."),
            risk="A step left uncompleted may leave the report or deliverable incomplete.",
            est_cost="Free.")

    async def _attempt_step_repair(self, task: dict[str, Any], step: dict[str, Any],
                                   tool: str, diag: Any, error: str) -> bool:
        """Try to repair a failed step. Returns True if the step was re-queued.

        At most `max_step_repairs` model-assisted repairs per step, and a
        transient error gets a single backoff retry. Every attempt is logged so
        the human-action item can say exactly what was tried.
        """
        log = self._repair_log.setdefault(step["id"], [])
        used = int(step.get("attempts") or 0)
        max_repairs = int(getattr(self.settings, "max_step_repairs", 2) or 2)

        if diag.retryable and used == 0:
            from .recovery import backoff_seconds
            wait = backoff_seconds(1)
            log.append(f"transient error; retrying after {wait:.0f}s")
            self.store.emit(task["project_id"], task["id"], step["id"], "step.repair",
                            tool=tool, summary=f"Transient failure; retrying in {wait:.0f}s",
                            data={"category": diag.category}, level="warning",
                            verification="pending")
            await asyncio.sleep(wait)
            # Count the retry so a permanently-flaky tool cannot loop forever.
            self.store.update_step(step["id"], status="pending", error=None, attempts=used + 1)
            return True

        if diag.repairable and used < max_repairs and self.gateway is not None:
            from .recovery import repair_step
            new_tool, new_args, err = await repair_step(step, diag, self.registry, self.gateway)
            if err:
                log.append(f"model repair failed: {err}")
                self.store.emit(task["project_id"], task["id"], step["id"], "step.repair_failed",
                                tool=tool, summary=f"Could not repair the step: {err}",
                                level="warning", verification="pending")
                return False
            # The repair is validated, so it is safe to substitute and re-run.
            self.store.emit(task["project_id"], task["id"], step["id"], "step.repaired",
                            tool=new_tool,
                            summary=(f"Repaired the step: now {new_tool}"
                                     if new_tool != tool else "Repaired the step's arguments"),
                            data={"tool": new_tool, "args": new_args, "reason": diag.reason},
                            level="info", verification="pending")
            log.append(f"model supplied {'tool ' + new_tool if new_tool != tool else 'corrected arguments'}")
            self.store.update_step(step["id"], status="pending", error=None, attempts=used + 1)
            # Persist the corrected tool/args so the next eligibility pass runs them.
            self._apply_step_repair(step["id"], new_tool, new_args)
            return True

        log.append(f"no repair available (category={diag.category}, attempts={used})")
        return False

    def _apply_step_repair(self, sid: str, tool: str, args: dict[str, Any]) -> None:
        """Write a validated (tool, args) repair back onto the step row."""
        self.store.db.execute(
            "UPDATE steps SET tool=?, args_json=? WHERE id=?",
            (tool, json.dumps(args), sid))

    async def _finish(self, task_id: str, failed: bool) -> None:
        task = self.store.get_task(task_id)
        if not task:
            return
        steps = self.store.list_steps(task_id)
        # The step ids are unique, so dropping their logs now cannot lose data for
        # any other task; it just keeps the in-memory map from growing without bound.
        for s in steps:
            self._repair_log.pop(s["id"], None)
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

        # The project's goal is not the task's steps. Once a task finishes cleanly,
        # the agent may queue one bounded follow-up on its own, so the operator
        # does not have to hand it the next move. It never does this when the task
        # failed or is waiting on the operator, and never more than the budget
        # allows. See app/continuation.py.
        if not failed and not blocked_steps:
            await self._maybe_continue(task)

    async def _maybe_continue(self, task: dict[str, Any]) -> None:
        """Queue one follow-up task for the project, if policy allows. Never raises."""
        from .continuation import decide_next

        try:
            decision = await decide_next(self.store, task["project_id"], self.gateway,
                                         self.settings)
        except Exception as exc:  # noqa: BLE001 - continuation is an aid, not a dependency
            self.store.emit(task["project_id"], task["id"], None, "continuation.error",
                            summary=f"Continuation check failed: {exc}", level="warning")
            return
        if not decision.proceed:
            if decision.source != "disabled":
                self.store.emit(task["project_id"], task["id"], None, "continuation.skipped",
                                summary=f"No follow-up queued ({decision.source}): "
                                        f"{decision.reason or 'no clear next step'}",
                                data={"source": decision.source, "reason": decision.reason},
                                verification="skipped")
            return
        from .planner import classify_command

        kind = classify_command(decision.command)
        follow = self.store.create_task(task["project_id"], decision.command, kind=kind,
                                        priority=task.get("priority", 5) or 5,
                                        origin="continuation")
        self.store.emit(task["project_id"], follow["id"], None, "continuation.queued",
                        summary=f"Follow-up queued by the agent: {decision.command[:140]}",
                        data={"reason": decision.reason, "origin": "continuation"},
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

    def _approval_preview(self, tool: Tool, step: dict[str, Any],
                          project_id: str = "") -> dict[str, Any]:
        """Plain description of what the step will do, for the phone to render.

        The operator is consenting to something specific, so the preview names the
        action and its concrete arguments rather than just the tool. Credentials
        the tool still needs are listed so approval is not wasted on a step that
        cannot complete.
        """
        def _have(name: str) -> bool:
            if self.credentials is not None:
                return bool(self.credentials.get(project_id, name))
            return bool(os.getenv(name, "").strip())

        missing = [c for c in (tool.requires_credentials or []) if not _have(c)]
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
               priority: int = 5, client_task_id: str | None = None,
               origin: str = "operator") -> dict[str, Any]:
        task = self.store.create_task(project_id, command, kind=kind, priority=priority,
                                      task_id=client_task_id, origin=origin)
        return task
