"""FastAPI application: serves the REST API and the PWA.

One process. The API returns a task id immediately and never holds long-running
work inside a request - the orchestrator worker executes tasks in the background.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .auth import (SESSION_COOKIE, check_operator_token, issue_session,
                   require_session, session_payload)
from .autonomy import level_summary
from .config import Settings, get_settings
from .credentials import (CATALOG, CATALOG_BY_KEY, CredentialStore,
                          validate_value)
from .providers_catalog import catalog_with_status
from .db import Database
from .gateway import ModelError, ModelGateway
from .generated_tools import load_generated_tools
from .orchestrator import Orchestrator
from .schemas import (CommandCreate, CredentialSlotCreate, CredentialUpdate,
                      HumanActionUpdate,
                      LoginRequest, ModelProbe,
                      PaymentChange, PaymentSetup, ProjectCreate, ProjectUpdate,
                      SecretUpdate, SettingsUpdate, SyncAck, SyncPush, TaskAction)
from .store import Store
from .tools import Registry
from .watchdog import Watchdog

STATIC_DIR = Path(__file__).parent / "static"

# --- simple in-process rate limiter ---------------------------------------
_RATE: dict[str, list[float]] = {}


def _rate_limit(key: str, limit: int, window: float = 60.0) -> bool:
    now = time.time()
    hits = [t for t in _RATE.get(key, []) if now - t < window]
    hits.append(now)
    _RATE[key] = hits
    return len(hits) <= limit


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    db = Database(settings.db_path)
    store = Store(db)
    gateway = ModelGateway(settings)
    registry = Registry()
    # Approved, vetted generated tools are added to the registry. Disabled by
    # default, and each one is hash-checked against its approval first, so this
    # is a no-op until the operator both enables the feature and approves a tool.
    generated_loaded, generated_rejected = load_generated_tools(
        settings.data_dir, store, enabled=getattr(settings, "generated_tools_enabled", False))
    for loaded in generated_loaded:
        registry.add(loaded.tool)
    credentials = CredentialStore(db)
    orchestrator = Orchestrator(settings, store, registry, gateway, credentials=credentials)
    watchdog = Watchdog(settings, store, gateway)
    watchdog.registry = registry

    app.state.settings = settings
    app.state.db = db
    app.state.store = store
    app.state.gateway = gateway
    app.state.registry = registry
    app.state.orchestrator = orchestrator
    app.state.credentials = credentials
    app.state.watchdog = watchdog
    app.state.generated_rejected = [
        {"file": r.path.name, "reason": r.reason} for r in generated_rejected]

    # Preferences the operator set from the phone persist in the database, so a
    # restart must re-apply them over the environment defaults.
    stored_default = db.get_setting("default_provider")
    if stored_default:
        settings.default_provider = str(stored_default)
    stored_reactive = db.get_setting("reactive")
    if stored_reactive is not None:
        settings.reactive = bool(stored_reactive)
    stored_autonomy = db.get_setting("autonomy")
    if stored_autonomy:
        settings.autonomy = str(stored_autonomy)
    stored_auto_continue = db.get_setting("auto_continue")
    if stored_auto_continue is not None:
        settings.auto_continue = bool(stored_auto_continue)
    stored_retention = db.get_setting("retention_hours")
    if stored_retention is not None:
        settings.retention_hours = int(stored_retention)

    def _usage_sink(provider: str, model: str, pt: int, ct: int, ok: bool, detail: str) -> None:
        store.record_usage(provider, model, None, pt, ct, 0.0, ok, detail)
        if not ok:
            store.emit(None, None, None, "model.error", provider=provider,
                       summary=f"Model provider {provider} failed: {detail}",
                       level="warning", verification="failed")

    gateway.usage_sink = _usage_sink

    store.emit(None, None, None, "system.start",
               summary=f"Backend started (v{__version__}, schema {db.stats()['schema_version']})")
    await orchestrator.start()
    watchdog.start()
    try:
        yield
    finally:
        await watchdog.stop()
        await orchestrator.stop()
        await gateway.aclose()
        store.emit(None, None, None, "system.stop", summary="Backend stopping")


app = FastAPI(title="AI Business Operator", version=__version__, lifespan=lifespan,
              docs_url="/api/docs", openapi_url="/api/openapi.json")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # private single-operator app; auth is cookie/token based
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


# =========================== auth ===========================
@app.post("/api/auth/login")
async def login(body: LoginRequest, request: Request, response: Response):
    settings: Settings = request.app.state.settings
    client = request.client.host if request.client else "unknown"
    if not _rate_limit(f"login:{client}", limit=10, window=300):
        raise HTTPException(status_code=429, detail="Too many login attempts. Wait a few minutes.")
    if not settings.operator_token:
        raise HTTPException(status_code=500,
                            detail="Server is not configured: OPERATOR_TOKEN is not set.")
    if not check_operator_token(settings, body.token):
        request.app.state.store.emit(None, None, None, "auth.failed",
                                     summary="Failed login attempt", level="warning")
        raise HTTPException(status_code=401, detail="Invalid operator token")
    token = issue_session(settings)
    response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax",
                        secure=settings.cookie_secure, max_age=60 * 60 * 24 * 30, path="/")
    request.app.state.store.emit(None, None, None, "auth.login",
                                 summary="Operator signed in")
    return session_payload(settings)


@app.post("/api/auth/logout")
async def logout(response: Response):
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@app.get("/api/auth/session")
async def get_session(request: Request):
    settings: Settings = request.app.state.settings
    from .auth import verify_session
    token = request.cookies.get(SESSION_COOKIE)
    return {"authenticated": verify_session(settings, token),
            "configured": bool(settings.operator_token)}


# =========================== health ===========================
@app.get("/api/health")
async def health(request: Request):
    store: Store = request.app.state.store
    orch: Orchestrator = request.app.state.orchestrator
    return {
        "ok": True, "version": __version__, "time": time.time(),
        "db": store.db.stats(),
        "worker": {"global_paused": orch.global_paused, "active_tasks": len(orch._active)},
    }


@app.get("/api/health/deep")
async def health_deep(request: Request):
    gateway: ModelGateway = request.app.state.gateway
    store: Store = request.app.state.store
    model = await gateway.health()
    return {"ok": model.get("ok", False), "model": model,
            "db": store.db.stats(), "providers": await gateway.available_providers()}


@app.get("/api/watchdog")
async def watchdog_status(request: Request, _: str = Depends(require_session)):
    """Status of the scheduled verify-and-repair sweep over generated sites."""
    wd = getattr(request.app.state, "watchdog", None)
    if wd is None:
        return {"enabled": False}
    return {"enabled": True, **wd.state.to_dict()}


@app.post("/api/watchdog/run")
async def watchdog_run(request: Request, _: str = Depends(require_session)):
    """Run one sweep now, without waiting for the interval."""
    wd = getattr(request.app.state, "watchdog", None)
    if wd is None:
        raise HTTPException(status_code=404, detail="watchdog is not enabled")
    # Use the async sweep so a fault the deterministic ladder cannot fix still
    # escalates to the model, exactly as the scheduled sweep does.
    result = await wd.sweep()
    return {"ok": True, "result": result, "state": wd.state.to_dict()}


# =========================== projects ===========================
@app.get("/api/projects")
async def list_projects(request: Request, _: str = Depends(require_session)):
    return {"projects": request.app.state.store.list_projects()}


@app.post("/api/projects", status_code=201)
async def create_project(body: ProjectCreate, request: Request, _: str = Depends(require_session)):
    return request.app.state.store.create_project(body.name, body.objective)


@app.get("/api/projects/{pid}")
async def get_project(pid: str, request: Request, _: str = Depends(require_session)):
    store: Store = request.app.state.store
    project = store.get_project(pid)
    if not project:
        raise HTTPException(status_code=404, detail="project not found")
    return {
        "project": project,
        "tasks": store.list_tasks(project_id=pid),
        "findings": store.list_findings(pid),
        "human_actions": store.list_human_actions(project_id=pid),
        "events": store.list_events(project_id=pid, limit=100),
    }


@app.patch("/api/projects/{pid}")
async def update_project(pid: str, body: ProjectUpdate, request: Request,
                         _: str = Depends(require_session)):
    store: Store = request.app.state.store
    if not store.get_project(pid):
        raise HTTPException(status_code=404, detail="project not found")
    return store.update_project(pid, name=body.name, objective=body.objective,
                                status=body.status)


# =========================== commands / tasks ===========================
@app.post("/api/commands", status_code=201)
async def submit_command(body: CommandCreate, request: Request, _: str = Depends(require_session)):
    store: Store = request.app.state.store
    orch: Orchestrator = request.app.state.orchestrator

    project_id = body.project_id
    if not project_id:
        name = body.project_name or body.command.strip()[:60]
        project = store.create_project(name, objective=body.command)
        project_id = project["id"]
    elif not store.get_project(project_id):
        raise HTTPException(status_code=404, detail="project not found")

    if body.client_task_id:
        existing = store.get_task(body.client_task_id)
        if existing:
            return {"task": existing, "deduplicated": True}

    # Let the wording choose the plan when the caller did not specify one, so the
    # operator does not have to know which template a command needs.
    from .planner import classify_command
    kind = body.kind if body.kind and body.kind != "general" else classify_command(body.command)
    task = orch.submit(project_id, body.command, kind=kind, priority=body.priority,
                       client_task_id=body.client_task_id)
    return {"task": task, "deduplicated": False}


@app.get("/api/tasks")
async def list_tasks(request: Request, project_id: str | None = None,
                     state: str | None = None, _: str = Depends(require_session)):
    states = [s for s in (state or "").split(",") if s] or None
    return {"tasks": request.app.state.store.list_tasks(project_id=project_id, states=states)}


@app.get("/api/tasks/{tid}")
async def get_task(tid: str, request: Request, _: str = Depends(require_session)):
    store: Store = request.app.state.store
    task = store.get_task(tid)
    if not task:
        raise HTTPException(status_code=404, detail="task not found")
    steps = store.list_steps(tid)
    return {"task": task, "steps": steps,
            "events": store.list_events(task_id=tid, limit=200)}


@app.get("/api/approvals")
async def list_approvals(request: Request, _: str = Depends(require_session)):
    """Every step across all tasks that is waiting for the operator's consent.

    This is the queue the operator works through: each entry says exactly what will
    happen, whether it can be undone, and whether anything needed is still missing.
    """
    store: Store = request.app.state.store
    out = []
    for task in store.list_tasks(limit=200):
        if task["state"] != "waiting_approval":
            continue
        for s in store.list_steps(task["id"]):
            if s.get("approval_status") != "required":
                continue
            out.append({"task_id": task["id"], "project_id": task["project_id"],
                        "step_id": s["id"], "title": s["title"], "tool": s["tool"],
                        "command": task["command"],
                        "reason": task.get("approval_reason") or "",
                        "preview": s.get("approval") or {}})
    return {"approvals": out, "count": len(out)}


@app.post("/api/commands/preview")
async def preview_command(body: CommandCreate, request: Request,
                          _: str = Depends(require_session)):
    """Return the plan that WOULD be executed, without executing it."""
    from .planner import build_plan, classify_command
    settings: Settings = request.app.state.settings
    orch: Orchestrator = request.app.state.orchestrator
    perms = orch._permissions()
    # Classify the same way submit does, so the preview shows the plan that will
    # actually run rather than the generic one.
    kind = body.kind if body.kind and body.kind != "general" else classify_command(body.command)
    plan, source = build_plan(body.command, kind, request.app.state.registry,
                              perms, settings.max_steps)
    steps = []
    for i, s in enumerate(plan):
        tool = request.app.state.registry.get(s["tool"])
        steps.append({"index": i, "title": s["title"], "tool": s["tool"],
                      "depends_on": s.get("depends_on", []),
                      "effects": bool(tool.effects) if tool else False,
                      "criteria": s.get("criteria", "")})
    return {"plan": steps, "source": source,
            "requires_approval": any(s["effects"] for s in steps)}


@app.post("/api/tasks/{tid}/pause")
async def pause_task(tid: str, body: TaskAction, request: Request, _: str = Depends(require_session)):
    store: Store = request.app.state.store
    if not store.get_task(tid):
        raise HTTPException(status_code=404, detail="task not found")
    request.app.state.orchestrator.pause_task(tid, body.reason)
    return {"ok": True, "task": store.get_task(tid)}


@app.post("/api/tasks/{tid}/resume")
async def resume_task(tid: str, request: Request, _: str = Depends(require_session)):
    store: Store = request.app.state.store
    if not store.get_task(tid):
        raise HTTPException(status_code=404, detail="task not found")
    request.app.state.orchestrator.resume_task(tid)
    return {"ok": True, "task": store.get_task(tid)}


@app.post("/api/tasks/{tid}/cancel")
async def cancel_task(tid: str, body: TaskAction, request: Request, _: str = Depends(require_session)):
    store: Store = request.app.state.store
    if not store.get_task(tid):
        raise HTTPException(status_code=404, detail="task not found")
    request.app.state.orchestrator.cancel_task(tid, body.reason)
    return {"ok": True, "task": store.get_task(tid)}


@app.post("/api/tasks/{tid}/retry")
async def retry_task(tid: str, request: Request, _: str = Depends(require_session)):
    result = request.app.state.orchestrator.retry_task(tid)
    if not result["ok"]:
        raise HTTPException(status_code=409, detail=result["error"])
    return {"ok": True, "task": request.app.state.store.get_task(tid)}


@app.post("/api/tasks/{tid}/approve")
async def approve_task(tid: str, body: TaskAction, request: Request, _: str = Depends(require_session)):
    result = request.app.state.orchestrator.approve(tid, body.reason)
    if not result["ok"]:
        raise HTTPException(status_code=409, detail=result["error"])
    return {"ok": True, "task": request.app.state.store.get_task(tid)}


@app.post("/api/tasks/{tid}/reject")
async def reject_task(tid: str, body: TaskAction, request: Request, _: str = Depends(require_session)):
    result = request.app.state.orchestrator.reject(tid, body.reason)
    if not result["ok"]:
        raise HTTPException(status_code=409, detail=result["error"])
    return {"ok": True, "task": request.app.state.store.get_task(tid)}


# =========================== ledger / findings / actions ===========================
@app.get("/api/events")
async def list_events(request: Request, task_id: str | None = None, project_id: str | None = None,
                      level: str | None = None, limit: int = 200,
                      _: str = Depends(require_session)):
    return {"events": request.app.state.store.list_events(
        task_id=task_id, project_id=project_id, limit=min(limit, 1000), level=level)}


@app.get("/api/human-actions")
async def list_human_actions(request: Request, project_id: str | None = None,
                             status_filter: str | None = None,
                             _: str = Depends(require_session)):
    return {"human_actions": request.app.state.store.list_human_actions(
        project_id=project_id, status=status_filter)}


@app.patch("/api/human-actions/{hid}")
async def update_human_action(hid: str, body: HumanActionUpdate, request: Request,
                              _: str = Depends(require_session)):
    result = request.app.state.store.update_human_action(hid, status=body.status, notes=body.notes)
    if not result:
        raise HTTPException(status_code=404, detail="human action not found")
    return result


@app.get("/api/projects/{pid}/findings")
async def list_findings(pid: str, request: Request, _: str = Depends(require_session)):
    return {"findings": request.app.state.store.list_findings(pid)}


@app.get("/api/projects/{pid}/files")
async def list_files(pid: str, request: Request, _: str = Depends(require_session)):
    settings: Settings = request.app.state.settings
    root = settings.data_dir / "workspaces" / pid
    files = []
    if root.exists():
        for p in sorted(root.rglob("*")):
            if p.is_file():
                files.append({"path": str(p.relative_to(root)), "bytes": p.stat().st_size})
    return {"files": files}


@app.get("/api/projects/{pid}/files/{path:path}")
async def get_file(pid: str, path: str, request: Request, _: str = Depends(require_session)):
    settings: Settings = request.app.state.settings
    root = (settings.data_dir / "workspaces" / pid).resolve()
    target = (root / path).resolve()
    if root not in target.parents and target != root:
        raise HTTPException(status_code=400, detail="invalid path")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="file not found")
    return FileResponse(target, media_type="text/plain")


# =========================== sync ===========================
@app.get("/api/sync/pull")
async def sync_pull(request: Request, cursor: int = 0, limit: int = 500,
                    _: str = Depends(require_session)):
    items, new_cursor = request.app.state.store.pull_since(cursor, limit=min(limit, 2000))
    return {"items": items, "cursor": new_cursor, "count": len(items)}


@app.post("/api/sync/ack")
async def sync_ack(body: SyncAck, request: Request, _: str = Depends(require_session)):
    n = request.app.state.store.acknowledge(body.ids)
    return {"acknowledged": n}


@app.post("/api/sync/push")
async def sync_push(body: SyncPush, request: Request, _: str = Depends(require_session)):
    """Accept locally-created records (e.g. notes) from the phone.

    Idempotent: records are stored by stable id so a retry never duplicates.
    """
    store: Store = request.app.state.store
    stored = 0
    for item in body.items:
        store.db.upsert("settings", {
            "key": f"client_record:{item.id}",
            "value": __import__("json").dumps(
                {"kind": item.kind, "payload": item.payload,
                 "created_at": item.created_at or time.time()}),
            "updated_at": time.time()}, key="key")
        stored += 1
    return {"stored": stored}


# =========================== settings / tools ===========================
@app.get("/api/settings")
async def get_settings_endpoint(request: Request, _: str = Depends(require_session)):
    settings: Settings = request.app.state.settings
    store: Store = request.app.state.store
    return {
        "provider_status": settings.provider_status(),
        "provider_catalog": catalog_with_status(settings.provider_status()),
        "default_provider": settings.default_provider,
        "models": {
            "groq": settings.groq_model, "gemini": settings.gemini_model,
            "cerebras": settings.cerebras_model, "github": settings.github_models_model,
            "mistral": settings.mistral_model,
            "openrouter": settings.openrouter_model, "openai": settings.openai_model,
            "openai_base_url": settings.openai_base_url,
        },
        "preferences": {
            "tool_permissions": store.db.get_setting("tool_permissions") or {},
            "privacy_minimize_payloads": store.db.get_setting("privacy_minimize_payloads", True),
            "use_model_planner": store.db.get_setting("use_model_planner", True),
            "reactive": settings.reactive,
            "autonomy": getattr(settings, "autonomy", "assist"),
            "autonomy_summary": level_summary(getattr(settings, "autonomy", "assist")),
            "auto_continue": getattr(settings, "auto_continue", False),
            "continue_budget": getattr(settings, "continue_budget", 3),
            "retention_hours": settings.retention_hours,
        },
        "worker": {"global_paused": request.app.state.orchestrator.global_paused},
        "usage": store.usage_summary(),
        "limits": {"max_steps": settings.max_steps, "max_concurrent_tasks": settings.max_concurrent_tasks,
                   "tool_timeout": settings.tool_timeout,
                   "require_approval_for_effects": settings.require_approval_for_effects},
        "storage": store.db.stats(),
    }


@app.patch("/api/settings")
async def update_settings(body: SettingsUpdate, request: Request, _: str = Depends(require_session)):
    store: Store = request.app.state.store
    if body.tool_permissions is not None:
        store.db.set_setting("tool_permissions", body.tool_permissions)
    if body.privacy_minimize_payloads is not None:
        store.db.set_setting("privacy_minimize_payloads", body.privacy_minimize_payloads)
    if body.retention_hours is not None:
        store.db.set_setting("retention_hours", body.retention_hours)
    if body.default_provider:
        store.db.set_setting("default_provider", body.default_provider)
    if body.reactive is not None:
        request.app.state.settings.reactive = body.reactive
        store.db.set_setting("reactive", body.reactive)
    if body.autonomy is not None:
        request.app.state.settings.autonomy = body.autonomy
        store.db.set_setting("autonomy", body.autonomy)
        store.emit(None, None, None, "settings.autonomy",
                   summary=f"Autonomy set to '{body.autonomy}'")
    if body.auto_continue is not None:
        request.app.state.settings.auto_continue = body.auto_continue
        store.db.set_setting("auto_continue", body.auto_continue)
        store.emit(None, None, None, "settings.auto_continue",
                   summary=f"Agent self-continuation "
                           f"{'enabled' if body.auto_continue else 'disabled'}")
    store.emit(None, None, None, "settings.updated", summary="Settings updated by operator")
    return {"ok": True}


@app.post("/api/settings/secrets")
async def update_secrets(body: SecretUpdate, request: Request, _: str = Depends(require_session)):
    """Store provider credentials server-side only.

    These are written to the process environment for this session and persisted
    in the server-side settings store. They are never returned to the client.
    """
    import os
    store: Store = request.app.state.store
    settings: Settings = request.app.state.settings
    mapping = {
        "groq_api_key": "GROQ_API_KEY", "gemini_api_key": "GEMINI_API_KEY",
        "cerebras_api_key": "CEREBRAS_API_KEY",
        "github_models_token": "GITHUB_MODELS_TOKEN",
        "mistral_api_key": "MISTRAL_API_KEY",
        "openrouter_api_key": "OPENROUTER_API_KEY", "openai_api_key": "OPENAI_API_KEY",
        "openai_base_url": "OPENAI_BASE_URL", "openai_model": "OPENAI_MODEL",
        "openalex_api_key": "OPENALEX_API_KEY",
    }
    updated = []
    for field, env_name in mapping.items():
        value = getattr(body, field)
        if value is None:
            continue
        value = value.strip()
        setattr(settings, field, value)
        os.environ[env_name] = value
        updated.append(field)
    if updated:
        store.emit(None, None, None, "secrets.updated",
                   summary=f"Provider credentials updated: {', '.join(updated)}")
    return {"ok": True, "updated": updated,
            "provider_status": settings.provider_status()}


# ==================== credentials (per project and account-wide) ====================
# Credential name -> Settings attribute, for the keys the model gateway reads.
_MODEL_KEY_FIELDS = {
    "GROQ_API_KEY": "groq_api_key",
    "GEMINI_API_KEY": "gemini_api_key",
    "CEREBRAS_API_KEY": "cerebras_api_key",
    "GITHUB_MODELS_TOKEN": "github_models_token",
    "MISTRAL_API_KEY": "mistral_api_key",
    "OPENROUTER_API_KEY": "openrouter_api_key",
    "OPENAI_API_KEY": "openai_api_key",
    "OPENAI_BASE_URL": "openai_base_url",
    "OPENAI_MODEL": "openai_model",
    "OPENALEX_API_KEY": "openalex_api_key",
    "POLLINATIONS_TOKEN": "pollinations_token",
}


def _cred_payload(store: CredentialStore, project_id: str) -> dict[str, Any]:
    """The catalog plus this scope's status. Never includes a secret value."""
    status = store.status(project_id)
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in store.every_item():
        key = item["key"]
        st = status.get(key, {"set": False, "source": "none", "hint": ""})
        entry = {
            "key": key,
            "label": item["label"],
            "scope": item["scope"],
            "free": item["free"],
            "help": item["help"],
            "unlocks": item["unlocks"],
            "url": item.get("url", ""),
            "placeholder": item.get("placeholder", ""),
            "secret": item.get("secret", True),
            "custom": item.get("custom", False),
            "required": item.get("required", False),
            "set": st["set"],
            "source": st["source"],
            "hint": st["hint"],
            "here": st["source"] == ("project" if project_id else "global"),
        }
        groups.setdefault(item["group"], []).append(entry)
    missing = [i["key"] for i in store.every_item()
               if i.get("required") and not status.get(i["key"], {}).get("set")]
    return {"project_id": project_id,
            "groups": [{"group": g, "items": items} for g, items in groups.items()],
            "missing_required": missing}


@app.get("/api/credentials")
async def credentials_global(request: Request, _: str = Depends(require_session)):
    """Account-wide credentials (model providers, research keys)."""
    store: CredentialStore = request.app.state.credentials
    return _cred_payload(store, "")


@app.get("/api/projects/{project_id}/credentials")
async def credentials_for_project(project_id: str, request: Request,
                                  _: str = Depends(require_session)):
    """Credentials for one project, plus what it inherits from the account."""
    st: Store = request.app.state.store
    if not st.get_project(project_id):
        raise HTTPException(status_code=404, detail="project not found")
    store: CredentialStore = request.app.state.credentials
    return _cred_payload(store, project_id)


@app.post("/api/credentials")
async def set_credential(body: CredentialUpdate, request: Request,
                         _: str = Depends(require_session)):
    """Set or clear one credential. The value is stored server-side and encrypted.

    A project-scoped credential overrides the account-wide one for that project
    only, so two projects can hold different email accounts or publishing tokens.
    """
    store: CredentialStore = request.app.state.credentials
    known = {i["key"]: i for i in store.every_item()}
    if body.key not in known:
        raise HTTPException(status_code=400, detail=f"unknown credential: {body.key}")
    if body.value:
        problem = validate_value(body.key, body.value)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
    scope_required = known[body.key]["scope"]
    project_id = ""
    if body.scope == "project":
        if scope_required == "global":
            # A global-only credential set "per project" would be misleading:
            # model keys are account-wide. Store it globally instead of silently
            # creating a project row that nothing else reads.
            project_id = ""
        else:
            project_id = request.headers.get("X-Project-Id", "").strip()
            if not project_id:
                raise HTTPException(status_code=400,
                                    detail="X-Project-Id header required for a project credential")
            st: Store = request.app.state.store
            if not st.get_project(project_id):
                raise HTTPException(status_code=404, detail="project not found")

    store: CredentialStore = request.app.state.credentials
    store.set(project_id, body.key, body.value)
    action = "cleared" if body.value == "" else "set"

    # A model-provider key is read by the gateway from `settings`, which is built
    # from the environment at startup. Apply a global change to both now so the
    # new key takes effect without a restart.
    if project_id == "" and body.key in _MODEL_KEY_FIELDS:
        settings: Settings = request.app.state.settings
        setattr(settings, _MODEL_KEY_FIELDS[body.key], body.value)
        os.environ[body.key] = body.value

    st2: Store = request.app.state.store
    st2.emit(project_id or None, None, None, "credential.updated",
             summary=f"{body.key} {action} ({'project' if project_id else 'account-wide'})")
    return {"ok": True, "key": body.key, "action": action,
            "scope": "project" if project_id else "global",
            "status": _cred_payload(store, project_id)}


@app.delete("/api/credentials/{key}")
async def delete_credential(key: str, request: Request, scope: str = "global",
                            _: str = Depends(require_session)):
    """Remove a credential from one scope."""
    store: CredentialStore = request.app.state.credentials
    if key not in {i["key"] for i in store.every_item()}:
        raise HTTPException(status_code=400, detail=f"unknown credential: {key}")
    project_id = ""
    if scope == "project":
        project_id = request.headers.get("X-Project-Id", "").strip()
        if not project_id:
            raise HTTPException(status_code=400, detail="X-Project-Id header required")
    store: CredentialStore = request.app.state.credentials
    store.delete(project_id, key)
    return {"ok": True, "key": key, "scope": scope,
            "status": _cred_payload(store, project_id)}


# ==================== operator-defined credential slots ====================
# The built-in catalog covers what the shipped tools already read. A slot lets the
# operator (or the agent, through create_credential_slot) declare a credential the
# catalog does not cover, with the same descriptive fields, so Settings can render
# it identically instead of showing a bare key box.
@app.get("/api/credential-slots")
async def list_credential_slots(request: Request, _: str = Depends(require_session)):
    store: CredentialStore = request.app.state.credentials
    return {"slots": store.list_slots()}


@app.post("/api/credential-slots", status_code=201)
async def create_credential_slot(body: CredentialSlotCreate, request: Request,
                                 _: str = Depends(require_session)):
    """Add a credential slot. Rejects keys that collide or are malformed."""
    store: CredentialStore = request.app.state.credentials
    try:
        slot = store.add_slot(
            key=body.key, label=body.label, help_text=body.help, url=body.url,
            group=body.group, scope=body.scope, secret=body.secret,
            placeholder=body.placeholder, required=body.required)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    request.app.state.store.emit(None, None, None, "credential.slot_added",
                                 summary=f"Credential slot added: {slot['key']}")
    return {"ok": True, "slot": slot}


@app.delete("/api/credential-slots/{key}")
async def delete_credential_slot(key: str, request: Request,
                                 _: str = Depends(require_session)):
    """Remove a slot and any value stored for it. Built-ins cannot be removed."""
    store: CredentialStore = request.app.state.credentials
    if key in CATALOG_BY_KEY:
        raise HTTPException(status_code=400,
                            detail=f"{key} is a built-in credential and cannot be removed")
    if not store.remove_slot(key):
        raise HTTPException(status_code=404, detail="slot not found")
    request.app.state.store.emit(None, None, None, "credential.slot_removed",
                                 summary=f"Credential slot removed: {key}")
    return {"ok": True, "key": key}


# ==================== payments (UPI, money in only) ====================
@app.get("/api/payments")
async def payments_status(request: Request, _: str = Depends(require_session)):
    """Payment settings. Returns only a masked UPI ID - never the full value."""
    from .payments import PaymentStore
    ps = PaymentStore(request.app.state.store.db)
    return ps.public_status()


@app.post("/api/payments/setup")
async def payments_setup(body: PaymentSetup, request: Request,
                         _: str = Depends(require_session)):
    """First-time setup: store the UPI ID behind a password. Fails if already set."""
    from .payments import PaymentStore, validate_upi_id
    client = request.client.host if request.client else "unknown"
    if not _rate_limit(f"pay-setup:{client}", limit=10, window=300):
        raise HTTPException(status_code=429, detail="Too many attempts. Wait a few minutes.")
    ok, err = validate_upi_id(body.upi_id)
    if not ok:
        raise HTTPException(status_code=400, detail=err)
    ps = PaymentStore(request.app.state.store.db)
    ok, msg = ps.set_credentials(body.upi_id, body.password, body.payee_name, body.currency)
    if not ok:
        raise HTTPException(status_code=409, detail=msg)
    request.app.state.store.emit(None, None, None, "payments.configured",
                                 summary="UPI payment details saved (password protected)")
    return {"ok": True, "status": ps.public_status()}


@app.post("/api/payments/change")
async def payments_change(body: PaymentChange, request: Request,
                          _: str = Depends(require_session)):
    """Change the UPI ID and/or password. Requires the current password.

    The password gate is deliberate: a change here redirects incoming money, so
    an authenticated session alone must not be enough to do it.
    """
    from .payments import PaymentStore
    client = request.client.host if request.client else "unknown"
    if not _rate_limit(f"pay-change:{client}", limit=10, window=300):
        raise HTTPException(status_code=429, detail="Too many attempts. Wait a few minutes.")
    ps = PaymentStore(request.app.state.store.db)
    if not ps.is_configured():
        raise HTTPException(status_code=404, detail="Payments are not set up yet")
    ok, msg = ps.change(body.current_password, body.new_password, body.upi_id,
                        body.payee_name, body.currency)
    if not ok:
        request.app.state.store.emit(None, None, None, "payments.change_denied",
                                     summary="Payment change denied: wrong password",
                                     level="warning")
        raise HTTPException(status_code=403, detail=msg)
    request.app.state.store.emit(None, None, None, "payments.changed",
                                 summary="UPI payment details changed")
    return {"ok": True, "status": ps.public_status()}


@app.post("/api/payments/verify")
async def payments_verify(body: PaymentChange, request: Request,
                          _: str = Depends(require_session)):
    """Check a password without changing anything (used to unlock the edit form)."""
    from .payments import PaymentStore
    client = request.client.host if request.client else "unknown"
    if not _rate_limit(f"pay-verify:{client}", limit=20, window=300):
        raise HTTPException(status_code=429, detail="Too many attempts. Wait a few minutes.")
    ps = PaymentStore(request.app.state.store.db)
    if not ps.is_configured():
        raise HTTPException(status_code=404, detail="Payments are not set up yet")
    if not ps.verify_password(body.current_password):
        raise HTTPException(status_code=403, detail="Incorrect password")
    return {"ok": True}


@app.get("/api/payments/qr.svg")
async def payments_qr(request: Request, amount: float | None = None, note: str = "",
                      _: str = Depends(require_session)):
    """The operator's own payment QR, for their eyes only. Requires a session."""
    from .payments import PaymentStore
    from fastapi.responses import Response as RawResponse
    ps = PaymentStore(request.app.state.store.db)
    link = ps.payment_link(amount=amount, note=note)
    if not link.get("configured") or not link.get("qr_svg"):
        raise HTTPException(status_code=404, detail="Payments are not configured")
    return RawResponse(content=link["qr_svg"], media_type="image/svg+xml")


@app.get("/api/tools")
async def list_tools(request: Request, _: str = Depends(require_session)):
    store: Store = request.app.state.store
    perms = store.db.get_setting("tool_permissions") or {}
    return {"tools": request.app.state.registry.descriptors(perms)}


@app.get("/api/self-improvement")
async def self_improvement_status(request: Request, _: str = Depends(require_session)):
    """What the self-improvement machinery is doing, and what it has proposed.

    Read-only. It reports the switches, the proposals waiting for a decision, and
    any file that was rejected by static vetting, so the operator can see why a
    tool they approved is not running.
    """
    settings: Settings = request.app.state.settings
    store: Store = request.app.state.store
    db = store.db
    last = float(db.get_setting("tool_scout_last_run", 0) or 0)
    proposals = []
    for a in store.list_human_actions(status="open"):
        notes = a.get("notes") or ""
        if '"tool_proposal"' in notes:
            try:
                meta = json.loads(notes)
            except (json.JSONDecodeError, TypeError):
                meta = {}
            proposals.append({
                "id": a["id"], "title": a["title"], "description": a.get("description", ""),
                "link": a.get("link", ""), "est_cost": a.get("est_cost", ""),
                "evidence": a.get("evidence", ""), "slug": meta.get("slug", ""),
                "consequence": meta.get("consequence", ""),
                "source_url": meta.get("source_url", ""),
            })
    return {
        "scout_enabled": bool(getattr(settings, "tool_scout_enabled", False)),
        "scout_interval_days": int(getattr(settings, "tool_scout_interval_days", 30) or 30),
        "generated_tools_enabled": bool(getattr(settings, "generated_tools_enabled", False)),
        "last_scout_run": last or None,
        "proposals": proposals,
        "rejected": getattr(request.app.state, "generated_rejected", []),
        "generated_tools_loaded": sorted(
            n for n in request.app.state.registry.names()
            if n in {p.get("slug") for p in proposals}),
    }


@app.post("/api/self-improvement/scout")
async def run_scout_now(request: Request, _: str = Depends(require_session)):
    """Run the tool scout immediately instead of waiting for its monthly slot."""
    settings: Settings = request.app.state.settings
    store: Store = request.app.state.store
    gateway: ModelGateway = request.app.state.gateway
    registry = request.app.state.registry

    from .tool_scout import proposal_action_fields, scout_for_tool
    from .tools.base import ToolContext
    from .tools.research import ToolFetchPage

    fetch_tool = ToolFetchPage()
    ctx = ToolContext(project_id="", task_id="", step_id="scout", data_dir=str(settings.data_dir),
                      settings=settings)

    async def fetch(url: str):
        return await fetch_tool.execute({"url": url, "max_chars": 400}, ctx)

    recent = [t.get("command", "") for t in store.list_tasks(limit=15)]
    proposal = await scout_for_tool(gateway, registry, recent, fetch=fetch)
    store.db.set_setting("tool_scout_last_run", time.time())
    if not proposal.propose:
        store.emit(None, None, None, "tool_scout.no_proposal",
                   summary=f"Scout found nothing to add: {proposal.reason}",
                   data={"source": proposal.source}, verification="verified")
        return {"proposed": False, "reason": proposal.reason, "source": proposal.source}
    fields = proposal_action_fields(proposal)
    fields["notes"] = json.dumps({
        "kind": "tool_proposal", "slug": proposal.slug,
        "consequence": proposal.consequence, "source_url": proposal.source_url,
        "sketch": proposal.sketch,
    })
    action = store.add_human_action("", None, **fields)
    store.emit(None, None, None, "tool_scout.proposed",
               summary=f"Proposed tool '{proposal.name}' for review",
               data={"slug": proposal.slug, "source_url": proposal.source_url},
               verification="verified")
    return {"proposed": True, "action_id": action["id"], "name": proposal.name,
            "slug": proposal.slug, "source_url": proposal.source_url,
            "source_verified": proposal.source_verified,
            "source_status": proposal.source_status}


@app.post("/api/self-improvement/approve")
async def approve_proposed_tool(request: Request, _: str = Depends(require_session)):
    """Record approval of a proposed tool and write it for vetting.

    Approval is bound to the exact bytes written here: the loader recomputes the
    hash and refuses if the file changed, so editing a tool after approval
    invalidates the approval. This endpoint does not enable the tool - it is
    loaded with tested=False and the operator must enable it in Settings.
    """
    body = await request.json()
    action_id = str(body.get("action_id") or "")
    source = str(body.get("source") or "")
    store: Store = request.app.state.store
    settings: Settings = request.app.state.settings

    if not source.strip():
        raise HTTPException(status_code=400, detail="no tool source supplied")

    from .tool_safety import vet_tool_source
    from .generated_tools import GENERATED_SUBDIR, source_hash
    report = vet_tool_source(source)
    if not report.ok:
        # Refuse before writing: a tool that fails vetting must never reach disk
        # in a loadable location, whatever the operator clicked.
        return {"approved": False, "written": False,
                "violations": report.violations, "summary": report.summary()}

    slug = str(body.get("slug") or report.tool_name or "generated_tool")
    slug = re.sub(r"[^a-z0-9_]+", "_", slug.lower()).strip("_")[:40] or "generated_tool"
    target_dir = settings.data_dir / GENERATED_SUBDIR
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{slug}.py"
    target.write_text(source, encoding="utf-8")

    store.emit(None, None, None, "tool.proposal.approved",
               summary=f"Approved generated tool '{slug}'",
               data={"slug": slug, "sha256": source_hash(source),
                     "action_id": action_id, "vetting": report.declared},
               approval="approved", verification="verified")
    if action_id:
        try:
            store.update_human_action(action_id, status="done",
                                      notes=f"Approved; written to {target.name}")
        except Exception:  # noqa: BLE001 - the approval record is what matters
            pass
    return {"approved": True, "written": True, "slug": slug,
            "file": target.name, "sha256": source_hash(source),
            "note": "Written and vetted. It loads on the next restart, with "
                    "tested=False; enable it in Settings to allow use."}


@app.get("/api/connectors")
async def connectors_status(request: Request, _: str = Depends(require_session)):
    """Which external services are connected, and what each one enables.

    Read-only and credential-free: it reports whether each environment variable is
    present, never the value.
    """
    registry = request.app.state.registry
    tool = registry.get("connector_status")
    services = []
    if tool is not None:
        for service, var, purpose, how in tool._SERVICES:
            services.append({"service": service, "credential": var, "enables": purpose,
                             "connected": bool((os.getenv(var) or "").strip()),
                             "how_to_get": how})
    return {
        "services": services,
        "connected": [s["service"] for s in services if s["connected"]],
        "not_connected": [s["service"] for s in services if not s["connected"]],
    }


@app.post("/api/tools/probe-model")
async def probe_model(body: ModelProbe, request: Request, _: str = Depends(require_session)):
    gateway: ModelGateway = request.app.state.gateway
    try:
        comp = await gateway.complete(
            [{"role": "user", "content": body.prompt}],
            max_tokens=60, temperature=0.0, provider=body.provider, retries=1)
        return {"ok": True, "provider": comp.provider, "model": comp.model,
                "text": comp.text.strip()[:400],
                "usage": {"prompt_tokens": comp.prompt_tokens,
                          "completion_tokens": comp.completion_tokens}}
    except ModelError as exc:
        return JSONResponse(status_code=503,
                            content={"ok": False, "error": str(exc),
                                     "retryable": exc.retryable})


@app.post("/api/worker/pause")
async def worker_pause(request: Request, _: str = Depends(require_session)):
    request.app.state.orchestrator.set_global_pause(True)
    return {"ok": True, "global_paused": True}


@app.post("/api/worker/resume")
async def worker_resume(request: Request, _: str = Depends(require_session)):
    request.app.state.orchestrator.set_global_pause(False)
    return {"ok": True, "global_paused": False}


@app.get("/api/export")
async def export_all(request: Request, _: str = Depends(require_session)):
    """Full server-side export (the phone keeps its own richer local export)."""
    store: Store = request.app.state.store
    return {
        "export_version": 1,
        "exported_at": time.time(),
        "projects": store.list_projects(),
        "tasks": store.list_tasks(limit=10000),
        "events": store.list_events(limit=10000),
        "human_actions": store.list_human_actions(),
        "settings": store.db.all_settings(),
    }


# =========================== static PWA ===========================
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/manifest.webmanifest")
async def manifest():
    return FileResponse(STATIC_DIR / "manifest.webmanifest",
                        media_type="application/manifest+json")


@app.get("/service-worker.js")
async def service_worker():
    return FileResponse(STATIC_DIR / "service-worker.js",
                        media_type="application/javascript",
                        headers={"Service-Worker-Allowed": "/"})


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/{path:path}")
async def spa_fallback(path: str):
    if path.startswith(("api/", "static/")):
        raise HTTPException(status_code=404, detail="not found")
    candidate = STATIC_DIR / path
    if candidate.is_file():
        return FileResponse(candidate)
    return FileResponse(STATIC_DIR / "index.html")


def main() -> None:
    """Run the app directly: `python -m app.main`."""
    import uvicorn

    settings = Settings.load()
    uvicorn.run("app.main:app", host=settings.host, port=settings.port,
                proxy_headers=True, forwarded_allow_ips="*", workers=1)


if __name__ == "__main__":
    main()
