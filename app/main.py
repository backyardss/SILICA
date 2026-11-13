"""FastAPI application: serves the REST API and the PWA.

One process. The API returns a task id immediately and never holds long-running
work inside a request - the orchestrator worker executes tasks in the background.
"""
from __future__ import annotations

import asyncio
import json
import os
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
from .config import Settings, get_settings
from .db import Database
from .gateway import ModelError, ModelGateway
from .orchestrator import Orchestrator
from .schemas import (CommandCreate, HumanActionUpdate, LoginRequest, ModelProbe,
                      ProjectCreate, ProjectUpdate, SecretUpdate, SettingsUpdate,
                      SyncAck, SyncPush, TaskAction)
from .store import Store
from .tools import Registry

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
    orchestrator = Orchestrator(settings, store, registry, gateway)

    app.state.settings = settings
    app.state.db = db
    app.state.store = store
    app.state.gateway = gateway
    app.state.registry = registry
    app.state.orchestrator = orchestrator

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
    try:
        yield
    finally:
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
        "default_provider": settings.default_provider,
        "models": {
            "groq": settings.groq_model, "gemini": settings.gemini_model,
            "openrouter": settings.openrouter_model, "openai": settings.openai_model,
            "openai_base_url": settings.openai_base_url,
        },
        "preferences": {
            "tool_permissions": store.db.get_setting("tool_permissions") or {},
            "privacy_minimize_payloads": store.db.get_setting("privacy_minimize_payloads", True),
            "use_model_planner": store.db.get_setting("use_model_planner", True),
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


@app.get("/api/tools")
async def list_tools(request: Request, _: str = Depends(require_session)):
    store: Store = request.app.state.store
    perms = store.db.get_setting("tool_permissions") or {}
    return {"tools": request.app.state.registry.descriptors(perms)}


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
