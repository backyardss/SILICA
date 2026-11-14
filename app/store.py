"""Domain store: typed helpers over the SQLite database.

Every write that the phone must eventually see is mirrored into `sync_outbox`
with a stable id and a monotonic sequence, so the phone can pull by cursor and
upsert without creating duplicates.
"""
from __future__ import annotations

import json
import time
from typing import Any

from .db import Database, new_id


def _now() -> float:
    return time.time()


def _dumps(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def _loads(v: str | None, default: Any = None) -> Any:
    if not v:
        return default
    try:
        return json.loads(v)
    except (json.JSONDecodeError, TypeError):
        return default


class Store:
    def __init__(self, db: Database):
        self.db = db

    # ---------------- projects ----------------
    def create_project(self, name: str, objective: str = "") -> dict[str, Any]:
        pid = new_id("prj")
        now = _now()
        self.db.insert("projects", {
            "id": pid, "name": name, "objective": objective,
            "status": "active", "created_at": now, "updated_at": now,
        })
        proj = self.get_project(pid)
        self._emit(pid, None, None, "project.created", summary=f"Project created: {name}")
        return proj

    def get_project(self, pid: str) -> dict[str, Any] | None:
        row = self.db.one("SELECT * FROM projects WHERE id=?", (pid,))
        return dict(row) if row else None

    def list_projects(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.query(
            "SELECT * FROM projects ORDER BY updated_at DESC")]

    def update_project(self, pid: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {"name", "objective", "status"}
        sets = {k: v for k, v in fields.items() if k in allowed and v is not None}
        if not sets:
            return self.get_project(pid)
        sets["updated_at"] = _now()
        cols = ", ".join(f"{k}=?" for k in sets)
        self.db.execute(f"UPDATE projects SET {cols} WHERE id=?", (*sets.values(), pid))
        proj = self.get_project(pid)
        self._emit(pid, None, None, "project.updated",
                   summary=f"Project updated: {', '.join(sets.keys())}")
        return proj

    # ---------------- tasks ----------------
    def create_task(self, project_id: str, command: str, kind: str = "general",
                    priority: int = 5, task_id: str | None = None,
                    origin: str = "operator") -> dict[str, Any]:
        tid = task_id or new_id("tsk")
        now = _now()
        self.db.insert("tasks", {
            "id": tid, "project_id": project_id, "command": command, "kind": kind,
            "state": "queued", "priority": priority, "plan_json": None,
            "current_step": 0, "error": None, "result_summary": None,
            "approval_reason": None, "origin": origin, "lease_owner": None,
            "lease_expires": None, "created_at": now, "updated_at": now,
        })
        label = "Task queued" if origin == "operator" else "Follow-up queued by the agent"
        self._emit(project_id, tid, None, "task.created",
                   summary=f"{label}: {command[:160]}")
        return self.get_task(tid)

    def get_task(self, tid: str) -> dict[str, Any] | None:
        row = self.db.one("SELECT * FROM tasks WHERE id=?", (tid,))
        if not row:
            return None
        t = dict(row)
        t["plan"] = _loads(t.pop("plan_json", None))
        return t

    def list_tasks(self, project_id: str | None = None,
                   states: list[str] | None = None,
                   limit: int = 100) -> list[dict[str, Any]]:
        sql = "SELECT * FROM tasks"
        params: list[Any] = []
        where = []
        if project_id:
            where.append("project_id=?")
            params.append(project_id)
        if states:
            where.append("state IN (%s)" % ",".join("?" * len(states)))
            params.extend(states)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY priority ASC, created_at DESC LIMIT ?"
        params.append(limit)
        out = []
        for r in self.db.query(sql, params):
            t = dict(r)
            t["plan"] = _loads(t.pop("plan_json", None))
            out.append(t)
        return out

    def next_runnable_task(self) -> dict[str, Any] | None:
        row = self.db.one(
            "SELECT * FROM tasks WHERE state IN ('queued','planning','running') "
            "ORDER BY priority ASC, created_at ASC LIMIT 1")
        if not row:
            return None
        t = dict(row)
        t["plan"] = _loads(t.pop("plan_json", None))
        return t

    def update_task(self, tid: str, **fields: Any) -> None:
        allowed = {"state", "plan_json", "current_step", "error", "result_summary",
                   "approval_reason", "priority", "lease_owner", "lease_expires"}
        sets = {k: v for k, v in fields.items() if k in allowed}
        if not sets:
            return
        sets["updated_at"] = _now()
        cols = ", ".join(f"{k}=?" for k in sets)
        self.db.execute(f"UPDATE tasks SET {cols} WHERE id=?", (*sets.values(), tid))

    def set_task_state(self, tid: str, state: str, **extra: Any) -> None:
        task = self.get_task(tid)
        self.update_task(tid, state=state, **extra)
        if task:
            self._emit(task["project_id"], tid, None, "task.state",
                       summary=f"Task state → {state}", data={"state": state, **extra})

    # ---------------- steps ----------------
    def create_steps(self, task_id: str, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Create steps. Plan-level `depends_on` entries are plan indexes and are
        resolved to the ids of the steps created here."""
        ids = [new_id("stp") for _ in steps]
        out = []
        for idx, s in enumerate(steps):
            sid = ids[idx]
            deps = []
            for d in s.get("depends_on", []) or []:
                resolved = None
                if isinstance(d, int) and 0 <= d < len(ids):
                    resolved = ids[d]
                elif isinstance(d, str) and d:
                    resolved = d
                # A step must never depend on itself, and only on an earlier step:
                # a self-dependency would make it permanently ineligible and the
                # worker would spin without ever running it.
                if resolved and resolved != sid and resolved in ids[:idx]:
                    deps.append(resolved)
            self.db.insert("steps", {
                "id": sid, "task_id": task_id, "idx": idx,
                "title": s.get("title", f"Step {idx + 1}"),
                "tool": s.get("tool", "noop"),
                "args_json": _dumps(s.get("args", {})),
                "depends_on": ",".join(deps),
                "criteria": s.get("criteria", ""),
                "optional": 1 if s.get("optional") else 0,
                "status": "pending", "attempts": 0,
                "idempotency_key": f"{task_id}:{idx}:{s.get('tool', 'noop')}",
                "output_json": None, "error": None,
                "started_at": None, "finished_at": None,
            })
            out.append(self.get_step(sid))
        return out

    def append_steps(self, task_id: str, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Add steps to the end of an existing plan, continuing the `idx` sequence.

        Used by the reactive loop to insert or replace remaining work after a step
        has run. New steps are independent (`depends_on` empty) so they are eligible
        immediately: what they depend on has, by construction, already happened.
        """
        existing = self.db.query(
            "SELECT COALESCE(MAX(idx), -1) AS m FROM steps WHERE task_id=?", (task_id,))
        start = int(existing[0]["m"]) + 1 if existing else 0
        out: list[dict[str, Any]] = []
        for offset, s in enumerate(steps):
            idx = start + offset
            sid = new_id("stp")
            self.db.insert("steps", {
                "id": sid, "task_id": task_id, "idx": idx,
                "title": s.get("title", f"Step {idx + 1}"),
                "tool": s.get("tool", "noop"),
                "args_json": _dumps(s.get("args", {})),
                "depends_on": "",
                "criteria": s.get("criteria", ""),
                "optional": 1 if s.get("optional") else 0,
                "status": "pending", "attempts": 0,
                "idempotency_key": f"{task_id}:{idx}:{s.get('tool', 'noop')}",
                "output_json": None, "error": None,
                "started_at": None, "finished_at": None,
            })
            out.append(self.get_step(sid))
        return out

    def drop_pending_steps(self, task_id: str) -> int:
        """Delete the not-yet-run steps of a task. Returns how many were dropped.

        Used by `revise`: the remaining plan is replaced, so the steps that had
        not started are removed. Only `pending`/`retrying` steps are touched, so a
        step that already ran (or is waiting on approval) is never lost.
        """
        rows = self.db.query(
            "SELECT id FROM steps WHERE task_id=? AND status IN ('pending','retrying')",
            (task_id,))
        for r in rows:
            self.db.execute("DELETE FROM steps WHERE id=?", (r["id"],))
        return len(rows)

    def get_step(self, sid: str) -> dict[str, Any] | None:
        row = self.db.one("SELECT * FROM steps WHERE id=?", (sid,))
        if not row:
            return None
        s = dict(row)
        s["args"] = _loads(s.pop("args_json", None), {})
        s["output"] = _loads(s.pop("output_json", None))
        s["depends_on"] = [x for x in (s.get("depends_on") or "").split(",") if x]
        # Decode the stored approval preview here so every caller (API, worker, tests)
        # sees the same structured object rather than a JSON string.
        raw_preview = s.pop("approval_preview", "") or ""
        s["approval"] = _loads(raw_preview, None) if raw_preview else None
        return s

    def list_steps(self, task_id: str) -> list[dict[str, Any]]:
        rows = self.db.query("SELECT id FROM steps WHERE task_id=? ORDER BY idx", (task_id,))
        return [self.get_step(r["id"]) for r in rows]

    def update_step(self, sid: str, **fields: Any) -> None:
        allowed = {"status", "attempts", "output_json", "error", "started_at",
                   "finished_at", "approval_status", "approval_preview", "approved_at"}
        sets = {k: v for k, v in fields.items() if k in allowed}
        if not sets:
            return
        cols = ", ".join(f"{k}=?" for k in sets)
        self.db.execute(f"UPDATE steps SET {cols} WHERE id=?", (*sets.values(), sid))

    def next_eligible_step(self, task_id: str) -> dict[str, Any] | None:
        """The next step whose dependencies are all resolved.

        A dependency is resolved when it is done, or when it failed/was skipped
        and it was marked `optional`. Optional steps are best-effort evidence
        gathering, so one failed search never blocks the report that depends on
        it. A required dependency that failed still blocks its dependents.
        """
        steps = self.list_steps(task_id)
        by_id = {s["id"]: s for s in steps}
        for s in steps:
            if s["status"] not in ("pending", "retrying"):
                continue
            ready = True
            for d in s["depends_on"]:
                dep = by_id.get(d)
                if dep is None:
                    continue
                if dep["status"] == "done":
                    continue
                if dep["status"] in ("failed", "skipped") and dep.get("optional"):
                    continue
                # A blocked dependency is one whose credential is still missing. Let
                # the dependent run: it will hit the same gate and queue the same
                # action, rather than the whole chain stalling on the first gap.
                if dep["status"] == "blocked":
                    continue
                ready = False
                break
            if ready:
                return s
        return None

    def all_steps_terminal(self, task_id: str) -> bool:
        steps = self.list_steps(task_id)
        return all(s["status"] in ("done", "skipped", "failed", "blocked") for s in steps)

    def any_step_failed(self, task_id: str) -> bool:
        return any(s["status"] == "failed" for s in self.list_steps(task_id))

    def blocked_steps(self, task_id: str) -> list[dict[str, Any]]:
        return [s for s in self.list_steps(task_id) if s["status"] == "blocked"]

    def required_step_failed(self, task_id: str) -> bool:
        """Only a failed non-optional step fails the whole task.

        A `blocked` step (waiting on a credential) is not a failure: the work is
        held, not lost, and a human-action item records what to provide.
        """
        return any(s["status"] == "failed" and not s.get("optional")
                   for s in self.list_steps(task_id))

    def failed_steps(self, task_id: str) -> list[dict[str, Any]]:
        return [s for s in self.list_steps(task_id) if s["status"] == "failed"]

    # ---------------- events / ledger ----------------
    def _emit(self, project_id: str | None, task_id: str | None, step_id: str | None,
              kind: str, tool: str | None = None, provider: str | None = None,
              summary: str = "", data: Any = None, level: str = "info",
              verification: str = "none", retry: int = 0, files: Any = None,
              approval: str = "n/a", usage: Any = None) -> dict[str, Any]:
        eid = new_id("evt")
        seq = self.db.next_seq()
        now = _now()
        row = {
            "id": eid, "seq": seq, "project_id": project_id, "task_id": task_id,
            "step_id": step_id, "kind": kind, "tool": tool, "provider": provider,
            "summary": summary, "data_json": _dumps(data) if data is not None else None,
            "level": level, "verification": verification, "retry": retry,
            "files_json": _dumps(files) if files else None, "approval": approval,
            "usage_json": _dumps(usage) if usage else None, "created_at": now,
        }
        self.db.insert("events", row)
        self._outbox(project_id, "event", {k: v for k, v in row.items() if k != "seq"} | {"seq": seq})
        return row

    def emit(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self._emit(*args, **kwargs)

    def list_events(self, task_id: str | None = None, project_id: str | None = None,
                    limit: int = 200, level: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM events"
        where, params = [], []
        if task_id:
            where.append("task_id=?")
            params.append(task_id)
        if project_id:
            where.append("project_id=?")
            params.append(project_id)
        if level:
            where.append("level=?")
            params.append(level)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        out = []
        for r in self.db.query(sql, params):
            e = dict(r)
            e["data"] = _loads(e.pop("data_json", None))
            e["files"] = _loads(e.pop("files_json", None))
            e["usage"] = _loads(e.pop("usage_json", None))
            out.append(e)
        return out

    # ---------------- findings ----------------
    def add_finding(self, project_id: str, task_id: str | None, **f: Any) -> dict[str, Any]:
        fid = new_id("fnd")
        now = _now()
        row = {
            "id": fid, "project_id": project_id, "task_id": task_id,
            "title": f.get("title", "")[:500], "url": f.get("url", ""),
            "publisher": f.get("publisher", ""), "published_at": f.get("published_at", ""),
            "retrieved_at": f.get("retrieved_at", time.strftime("%Y-%m-%d")),
            "excerpt": f.get("excerpt", "")[:4000], "claim": f.get("claim", "")[:2000],
            "confidence": f.get("confidence", "medium"), "kind": f.get("kind", "fact"),
            "limitations": f.get("limitations", "")[:1000], "created_at": now,
        }
        self.db.insert("findings", row)
        self._outbox(project_id, "finding", row)
        return row

    def list_findings(self, project_id: str, limit: int = 200) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.query(
            "SELECT * FROM findings WHERE project_id=? ORDER BY created_at DESC LIMIT ?",
            (project_id, limit))]

    # ---------------- human actions ----------------
    def add_human_action(self, project_id: str, task_id: str | None, **a: Any) -> dict[str, Any]:
        hid = new_id("act")
        now = _now()
        title = a.get("title", "")[:300]
        # The same missing credential is often hit by several steps in one task.
        # Reuse the open item rather than filling the queue with copies of it.
        existing = self.db.one(
            "SELECT * FROM human_actions WHERE project_id=? AND title=? AND status='open'",
            (project_id, title))
        if existing:
            self.db.execute(
                "UPDATE human_actions SET updated_at=?, task_id=COALESCE(task_id,?) WHERE id=?",
                (now, task_id, existing["id"]))
            return self.db.one("SELECT * FROM human_actions WHERE id=?", (existing["id"],))
        row = {
            "id": hid, "project_id": project_id, "task_id": task_id,
            "title": title, "description": a.get("description", "")[:4000],
            "why": a.get("why", "")[:2000], "evidence": a.get("evidence", "")[:4000],
            "link": a.get("link", ""), "next_step": a.get("next_step", "")[:2000],
            "draft": a.get("draft", "")[:8000], "est_cost": a.get("est_cost", "")[:200],
            "risk": a.get("risk", "")[:500],
            "requires_approval": 1 if a.get("requires_approval", True) else 0,
            "status": a.get("status", "open"), "notes": a.get("notes", ""),
            "created_at": now, "updated_at": now,
        }
        self.db.insert("human_actions", row)
        self._outbox(project_id, "human_action", row)
        self._emit(project_id, task_id, None, "human_action.created",
                   summary=f"Human action required: {row['title']}",
                   approval="required")
        return row

    def list_human_actions(self, project_id: str | None = None,
                           status: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM human_actions"
        where, params = [], []
        if project_id:
            where.append("project_id=?")
            params.append(project_id)
        if status:
            where.append("status=?")
            params.append(status)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC"
        return [dict(r) for r in self.db.query(sql, params)]

    def update_human_action(self, hid: str, status: str | None = None,
                            notes: str | None = None) -> dict[str, Any] | None:
        sets: dict[str, Any] = {"updated_at": _now()}
        if status is not None:
            sets["status"] = status
        if notes is not None:
            sets["notes"] = notes
        cols = ", ".join(f"{k}=?" for k in sets)
        self.db.execute(f"UPDATE human_actions SET {cols} WHERE id=?", (*sets.values(), hid))
        row = self.db.one("SELECT * FROM human_actions WHERE id=?", (hid,))
        if row:
            d = dict(row)
            self._outbox(d["project_id"], "human_action", d)
            return d
        return None

    # ---------------- sync outbox ----------------
    def _outbox(self, project_id: str | None, kind: str, payload: dict[str, Any]) -> None:
        self.db.insert("sync_outbox", {
            "id": new_id("sync"), "project_id": project_id, "kind": kind,
            "payload_json": _dumps(payload), "created_at": _now(),
            "acknowledged": 0, "acknowledged_at": None,
        })

    def pull_since(self, cursor: int, limit: int = 500) -> tuple[list[dict[str, Any]], int]:
        """Return sync records newer than `cursor` plus the new cursor value.

        Cursor is the monotonic event sequence. Sync records carry their event's
        sequence so the phone can resume exactly where it stopped.
        """
        rows = self.db.query(
            "SELECT * FROM sync_outbox WHERE acknowledged=0 ORDER BY created_at ASC LIMIT ?",
            (limit,))
        items, new_cursor = [], cursor
        for r in rows:
            payload = _loads(r["payload_json"], {})
            seq = int(payload.get("seq") or 0)
            if seq and seq <= cursor:
                continue
            items.append({
                "sync_id": r["id"], "kind": r["kind"], "created_at": r["created_at"],
                "payload": payload,
            })
            if seq > new_cursor:
                new_cursor = seq
        return items, new_cursor

    def acknowledge(self, ids: list[str]) -> int:
        if not ids:
            return 0
        now = _now()
        n = 0
        with self.db.tx() as c:
            for sid in ids:
                cur = c.execute(
                    "UPDATE sync_outbox SET acknowledged=1, acknowledged_at=? "
                    "WHERE id=? AND acknowledged=0", (now, sid))
                n += cur.rowcount
        return n

    def prune_acknowledged(self, older_than_hours: int) -> int:
        cutoff = _now() - older_than_hours * 3600
        with self.db.tx() as c:
            cur = c.execute(
                "DELETE FROM sync_outbox WHERE acknowledged=1 AND acknowledged_at<?",
                (cutoff,))
            return cur.rowcount

    # ---------------- usage ----------------
    def record_usage(self, provider: str, model: str, task_id: str | None,
                     prompt_tokens: int = 0, completion_tokens: int = 0,
                     est_cost: float = 0.0, ok: bool = True, detail: str = "") -> None:
        self.db.insert("model_usage", {
            "id": new_id("use"), "task_id": task_id, "provider": provider,
            "model": model, "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens, "est_cost_usd": est_cost,
            "ok": 1 if ok else 0, "detail": detail[:500], "created_at": _now(),
        })

    def usage_summary(self) -> dict[str, Any]:
        row = self.db.one(
            "SELECT COUNT(*) n, COALESCE(SUM(prompt_tokens),0) pt, "
            "COALESCE(SUM(completion_tokens),0) ct, "
            "COALESCE(SUM(est_cost_usd),0) cost FROM model_usage")
        by_provider = [dict(r) for r in self.db.query(
            "SELECT provider, COUNT(*) n, COALESCE(SUM(prompt_tokens),0) pt, "
            "COALESCE(SUM(completion_tokens),0) ct, "
            "COALESCE(SUM(est_cost_usd),0) cost FROM model_usage GROUP BY provider")]
        return {
            "calls": int(row["n"]), "prompt_tokens": int(row["pt"]),
            "completion_tokens": int(row["ct"]),
            "est_cost_usd": round(float(row["cost"]), 6),
            "by_provider": by_provider,
        }
