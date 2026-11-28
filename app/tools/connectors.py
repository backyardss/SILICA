"""Connectors: tools that put the work live on real services.

These are the difference between "here is a folder" and "it is running". Each one
takes something the app built (a site, a report, a campaign) and connects it to a
real external service using a credential the operator supplies.

Same two rules as `outbound.py`:

1. A tool reports success only for something that actually happened. No
   credential means a clear failure that names the missing variable - never a
   claim that a site is live when it is not.
2. Nothing spends money. The advertising connector creates campaigns *paused*,
   so no budget is consumed until the operator activates them deliberately.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import time
import urllib.parse
from pathlib import Path
from typing import Any

import httpx

from .base import Tool, ToolContext, ToolResult

GITHUB_API = "https://api.github.com"
RENDER_API = "https://api.render.com/v1"


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _workspace(ctx: ToolContext) -> Path:
    base = Path(ctx.workspace) if ctx.workspace else (
        Path(ctx.data_dir) / "workspaces" / ctx.project_id)
    base.mkdir(parents=True, exist_ok=True)
    return base


def _missing(name: str, what: str, how: str, ctx: ToolContext) -> ToolResult:
    """A credential is absent: say so plainly and record what the operator must do."""
    ctx.store.add_human_action(
        ctx.project_id, task_id=ctx.task_id,
        title=f"Provide {name} to {what}",
        description=f"{what} needs the {name} credential before it can run.",
        why="The agent has no credential for this service, so nothing was done.",
        next_step=how,
        risk="Low. Adding a credential to the server settings only.",
        evidence="", est_cost="Free tier unless you choose to pay.")
    return ToolResult(
        ok=False,
        error=(f"{what} needs {name}. Nothing was done. {how} Then approve this step "
               f"again and it will run for real."),
        output={"done": False, "missing_credential": name, "how_to_fix": how},
        summary=f"{what}: {name} not configured")


class ToolPushToGithub(Tool):
    name = "push_to_github"
    description = ("Commit a folder of generated files to a GitHub repository, creating "
                   "the repository if it does not exist. This is the first step to putting "
                   "anything live, because hosting services deploy from a repository. "
                   "Needs a GITHUB_TOKEN with repo scope.")
    input_schema = {
        "type": "object",
        "properties": {
            "source_dir": {"type": "string",
                           "description": "Folder to push, relative to the workspace."},
            "repo_name": {"type": "string",
                          "description": "Repository name, e.g. 'clothing-store'."},
            "owner": {"type": "string",
                      "description": "GitHub user or org. Defaults to the token's own account."},
            "private": {"type": "boolean"},
            "commit_message": {"type": "string"},
            "branch": {"type": "string"},
        },
        "required": ["source_dir", "repo_name"],
    }
    timeout = 180
    environment = "backend"
    effects = True
    consequence = "reversible"
    default_enabled = False
    tested = True
    requires_credentials = ["GITHUB_TOKEN"]

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        ws = _workspace(ctx)
        src = (ws / str(args["source_dir"])).resolve()
        if not str(src).startswith(str(ws.resolve())):
            return ToolResult(ok=False, error="source_dir escapes the project workspace",
                              summary="push_to_github: rejected unsafe path")
        if not src.is_dir():
            return ToolResult(ok=False, error=f"no such folder: {args['source_dir']}",
                              summary="push_to_github: folder not found")
        files = [p for p in src.rglob("*") if p.is_file()]
        if not files:
            return ToolResult(ok=False, error="folder is empty",
                              summary="push_to_github: nothing to push")
        # A stray credential in the tree would be published. Refuse, loudly. This
        # check runs before anything else so it holds regardless of configuration.
        for p in files:
            if p.name in (".env", ".env.local") or p.suffix in (".pem", ".key"):
                return ToolResult(
                    ok=False, error=f"refusing to push likely-secret file: {p.name}",
                    summary="push_to_github: secret file in tree")

        token = ctx.credential("GITHUB_TOKEN")
        if not token:
            return _missing("GITHUB_TOKEN", "push_to_github",
                            "Create a token at https://github.com/settings/tokens with the "
                            "'repo' scope and set it as GITHUB_TOKEN on the server.", ctx)

        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28"}
        async with httpx.AsyncClient(timeout=60, headers=headers) as c:
            me = await c.get(f"{GITHUB_API}/user")
            if me.status_code >= 400:
                ctx.store.add_human_action(
                    ctx.project_id, task_id=ctx.task_id,
                    title="Fix GITHUB_TOKEN permissions",
                    description=("GitHub rejected the configured GITHUB_TOKEN, so nothing was "
                                 "pushed. The site is built and waiting."),
                    why=f"GitHub returned {me.status_code}: {me.text[:200]}",
                    next_step=("Create a token with the 'repo' scope at "
                               "https://github.com/settings/tokens and set it as GITHUB_TOKEN "
                               "on the server, then approve this step again."),
                    risk="Low. Replacing a token with one that has the needed scope.",
                    evidence="https://docs.github.com/en/rest/authentication", est_cost="Free.")
                return ToolResult(ok=False, error=f"GitHub auth failed ({me.status_code})",
                                  output={"done": False, "missing_credential": "GITHUB_TOKEN",
                                          "how_to_fix": "the token lacks the 'repo' scope"},
                                  summary="push_to_github: token rejected")
            owner = str(args.get("owner") or me.json()["login"])
            repo = str(args["repo_name"]).strip()
            private = bool(args.get("private", True))
            branch = str(args.get("branch") or "main")

            info = await c.get(f"{GITHUB_API}/repos/{owner}/{repo}")
            created = False
            if info.status_code == 404:
                made = await c.post(f"{GITHUB_API}/user/repos" if owner == me.json()["login"]
                                    else f"{GITHUB_API}/orgs/{owner}/repos",
                                    json={"name": repo, "private": private, "auto_init": True})
                if made.status_code >= 400:
                    ctx.store.add_human_action(
                        ctx.project_id, task_id=ctx.task_id,
                        title="Grant GITHUB_TOKEN repository-creation permission",
                        description=("GitHub refused to create the repository, so nothing was "
                                     "pushed. The site is built and waiting."),
                        why=f"GitHub returned {made.status_code}: {made.text[:200]}",
                        next_step=("Use a token with the 'repo' scope (classic) or the "
                                   "'Administration: write' permission (fine-grained), or create "
                                   "the repository by hand, then approve this step again."),
                        risk="Low. Token scope only.",
                        evidence="https://docs.github.com/en/rest/repos/repos", est_cost="Free.")
                    return ToolResult(ok=False,
                                      error=f"could not create repository: {made.text[:200]}",
                                      output={"done": False, "missing_credential": "GITHUB_TOKEN",
                                              "how_to_fix": "token needs repo-creation scope"},
                                      summary="push_to_github: repo creation failed")
                created = True
            elif info.status_code >= 400:
                return ToolResult(ok=False, error=f"repository lookup failed: {info.text[:200]}",
                                  summary="push_to_github: repo lookup failed")

            base = await c.get(f"{GITHUB_API}/repos/{owner}/{repo}/git/ref/heads/{branch}")
            if base.status_code >= 400:
                # Empty repo: seed a root commit, then continue.
                seed = await c.put(f"{GITHUB_API}/repos/{owner}/{repo}/contents/README.md",
                                   json={"message": "Initialize repository",
                                         "content": base64.b64encode(
                                             f"# {repo}\n".encode()).decode(), "branch": branch})
                if seed.status_code >= 400:
                    return ToolResult(ok=False, error=f"could not seed repository: {seed.text[:200]}",
                                      summary="push_to_github: seed failed")
                base = await c.get(f"{GITHUB_API}/repos/{owner}/{repo}/git/ref/heads/{branch}")
            parent_sha = base.json()["object"]["sha"]
            commit = await c.get(f"{GITHUB_API}/repos/{owner}/{repo}/git/commits/{parent_sha}")
            base_tree = commit.json()["tree"]["sha"]

            # One atomic commit for the whole tree, via the Git Data API.
            tree_items = []
            for p in files:
                blob = await c.post(f"{GITHUB_API}/repos/{owner}/{repo}/git/blobs",
                                    json={"content": base64.b64encode(p.read_bytes()).decode(),
                                          "encoding": "base64"})
                if blob.status_code >= 400:
                    return ToolResult(ok=False, error=f"blob upload failed: {blob.text[:200]}",
                                      summary="push_to_github: blob upload failed")
                tree_items.append({"path": p.relative_to(src).as_posix(), "mode": "100644",
                                   "type": "blob", "sha": blob.json()["sha"]})
            new_tree = await c.post(f"{GITHUB_API}/repos/{owner}/{repo}/git/trees",
                                    json={"base_tree": base_tree, "tree": tree_items})
            new_commit = await c.post(f"{GITHUB_API}/repos/{owner}/{repo}/git/commits",
                                      json={"message": str(args.get("commit_message")
                                                           or "Add generated files"),
                                            "tree": new_tree.json()["sha"],
                                            "parents": [parent_sha]})
            ref = await c.patch(f"{GITHUB_API}/repos/{owner}/{repo}/git/refs/heads/{branch}",
                                json={"sha": new_commit.json()["sha"], "force": False})
            if ref.status_code >= 400:
                return ToolResult(ok=False, error=f"ref update failed: {ref.text[:200]}",
                                  summary="push_to_github: push failed")

        repo_url = f"https://github.com/{owner}/{repo}"
        return ToolResult(
            ok=True,
            output={"pushed": True, "repo_url": repo_url, "owner": owner, "repo": repo,
                    "branch": branch, "created": created,
                    "commit": new_commit.json()["sha"][:10],
                    "files": [p.relative_to(src).as_posix() for p in files]},
            summary=(f"push_to_github: pushed {len(files)} files to {repo_url}"
                     + (" (new repository)" if created else "")),
            sources=[{"title": f"Repository {owner}/{repo}", "url": repo_url}],
            verified=True)


class ToolDeployRender(Tool):
    name = "deploy_render"
    description = ("Create (or update) a Render web service from a GitHub repository and wait "
                   "for it to go live. Render's free plan runs the service on 750 instance "
                   "hours a month and sleeps after 15 minutes idle, waking on the next request. "
                   "Needs a RENDER_API_KEY.")
    input_schema = {
        "type": "object",
        "properties": {
            "repo": {"type": "string",
                     "description": "Repository as owner/name, or a full GitHub URL."},
            "name": {"type": "string", "description": "Service name (becomes the subdomain)."},
            "branch": {"type": "string"},
            "runtime": {"type": "string", "description": "'python', 'node', or 'docker'."},
            "build_command": {"type": "string"},
            "start_command": {"type": "string"},
            "env_vars": {"type": "object", "description": "Environment variables for the service."},
            "region": {"type": "string"},
        },
        "required": ["repo", "name"],
    }
    timeout = 600
    environment = "backend"
    effects = True
    consequence = "reversible"
    default_enabled = False
    tested = True
    requires_credentials = ["RENDER_API_KEY"]

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        key = ctx.credential("RENDER_API_KEY")
        if not key:
            return _missing("RENDER_API_KEY", "deploy_render",
                            "Create an API key in the Render dashboard under Account Settings → "
                            "API Keys and set it as RENDER_API_KEY on the server.", ctx)
        repo = str(args["repo"]).strip()
        if repo.startswith("http"):
            repo = repo.rstrip("/").removesuffix(".git").replace("https://github.com/", "")
        if "/" not in repo:
            return ToolResult(ok=False, error="repo must be owner/name",
                              summary="deploy_render: bad repo")
        name = "".join(ch for ch in str(args["name"]).lower()
                       if ch.isalnum() or ch == "-")[:40]
        runtime = str(args.get("runtime") or "python").lower()
        headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}

        async with httpx.AsyncClient(timeout=120, headers=headers) as c:
            owners = await c.get(f"{RENDER_API}/owners")
            if owners.status_code >= 400:
                return ToolResult(ok=False, error=f"Render auth failed ({owners.status_code})",
                                  summary="deploy_render: key rejected")
            owner_id = (owners.json() or [{}])[0].get("owner", {}).get("id")
            if not owner_id:
                return ToolResult(ok=False, error="could not determine the Render workspace id",
                                  summary="deploy_render: no workspace")

            existing = await c.get(f"{RENDER_API}/services", params={"name": name, "limit": 20})
            svc_id = None
            for item in (existing.json() or []):
                s = item.get("service", item)
                if s.get("name") == name:
                    svc_id = s.get("id")
                    break

            details: dict[str, Any] = {"plan": "free", "region": args.get("region") or "oregon"}
            if runtime == "python":
                details["env"] = "python"
                details["buildCommand"] = str(args.get("build_command") or "pip install -r requirements.txt")
                details["startCommand"] = str(args.get("start_command")
                                              or "uvicorn app.main:app --host 0.0.0.0 --port $PORT")
            elif runtime == "node":
                details["env"] = "node"
                details["buildCommand"] = str(args.get("build_command") or "npm install && npm run build")
                details["startCommand"] = str(args.get("start_command") or "npm start")
            else:
                details["env"] = "docker"
            if args.get("env_vars"):
                details["envVars"] = [{"key": k, "value": str(v)}
                                      for k, v in dict(args["env_vars"]).items()]

            body = {"type": "web_service", "name": name, "ownerId": owner_id, "repo": repo,
                    "branch": str(args.get("branch") or "main"), "autoDeploy": "yes",
                    "serviceDetails": details}
            if svc_id:
                resp = await c.patch(f"{RENDER_API}/services/{svc_id}", json=body)
            else:
                resp = await c.post(f"{RENDER_API}/services", json=body)
            if resp.status_code >= 400:
                return ToolResult(ok=False, error=f"Render rejected the service: {resp.text[:300]}",
                                  summary="deploy_render: service creation failed")
            svc = resp.json().get("service", resp.json())
            svc_id = svc.get("id")

        url = await asyncio.to_thread(self._wait_for_live, svc_id, key)
        if not url:
            dash = f"https://dashboard.render.com/web/{svc_id}"
            return ToolResult(
                ok=False,
                error=("The Render service was created but had not reported a live URL yet. "
                       f"It is still building. Check progress at {dash}"),
                output={"created": True, "service_id": svc_id, "dashboard": dash,
                        "live": False},
                summary="deploy_render: service created, still building")
        return ToolResult(
            ok=True,
            output={"deployed": True, "url": url, "service_id": svc_id, "plan": "free",
                    "sleeps_after_minutes_idle": 15},
            summary=f"deploy_render: live at {url}",
            sources=[{"title": f"Deployed service: {name}", "url": url}],
            verified=True)

    @staticmethod
    def _wait_for_live(service_id: str, key: str, attempts: int = 20) -> str:
        """Poll the service until it reports a URL. Free services take ~1 min to build."""
        headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
        for _ in range(attempts):
            try:
                with httpx.Client(timeout=30, headers=headers) as c:
                    r = c.get(f"{RENDER_API}/services/{service_id}")
                    if r.status_code < 400:
                        s = r.json().get("service", r.json())
                        url = s.get("serviceDetails", {}).get("url") or s.get("url")
                        if url:
                            return url
            except Exception:  # noqa: BLE001
                pass
            time.sleep(15)
        return ""


class ToolWordpressPublish(Tool):
    name = "wordpress_publish"
    description = ("Create a post or page on a WordPress site through its REST API. This is how "
                   "content reaches an existing site the operator already runs, including one "
                   "on free hosting. Needs WORDPRESS_URL, WORDPRESS_USER and "
                   "WORDPRESS_APP_PASSWORD.")
    input_schema = {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "content": {"type": "string", "description": "HTML or block markup."},
            "status": {"type": "string", "enum": ["draft", "publish", "private", "pending"]},
            "post_type": {"type": "string", "enum": ["posts", "pages"]},
            "slug": {"type": "string"},
            "excerpt": {"type": "string"},
        },
        "required": ["title", "content"],
    }
    timeout = 120
    environment = "backend"
    effects = True
    consequence = "reversible"
    default_enabled = False
    tested = True
    requires_credentials = ["WORDPRESS_URL", "WORDPRESS_USER", "WORDPRESS_APP_PASSWORD"]

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        base = ctx.credential("WORDPRESS_URL").rstrip("/")
        user = ctx.credential("WORDPRESS_USER")
        password = ctx.credential("WORDPRESS_APP_PASSWORD")
        if not (base and user and password):
            return _missing("WORDPRESS_APP_PASSWORD", "wordpress_publish",
                            "In WordPress go to Users → Profile → Application Passwords, create "
                            "one, then set WORDPRESS_URL, WORDPRESS_USER and "
                            "WORDPRESS_APP_PASSWORD on the server.", ctx)
        if not base.startswith("http"):
            base = "https://" + base
        kind = str(args.get("post_type") or "posts")
        status = str(args.get("status") or "draft")
        payload: dict[str, Any] = {"title": str(args["title"])[:300],
                                   "content": str(args["content"]), "status": status}
        if args.get("slug"):
            payload["slug"] = str(args["slug"])[:200]
        if args.get("excerpt"):
            payload["excerpt"] = str(args["excerpt"])[:500]

        async with httpx.AsyncClient(timeout=60, auth=(user, password)) as c:
            r = await c.post(f"{base}/wp-json/wp/v2/{kind}", json=payload)
            if r.status_code >= 400:
                return ToolResult(
                    ok=False, error=f"WordPress returned {r.status_code}: {r.text[:300]}",
                    summary="wordpress_publish: rejected by WordPress")
            data = r.json()
        link = data.get("link", "")
        return ToolResult(
            ok=True,
            output={"published": True, "id": data.get("id"), "status": data.get("status"),
                    "link": link, "post_type": kind},
            summary=(f"wordpress_publish: {status} {kind[:-1]} '{payload['title'][:40]}' "
                     f"created on {base}"),
            sources=[{"title": f"WordPress: {payload['title'][:60]}", "url": link}] if link else [],
            verified=True)


class ToolRequestCredential(Tool):
    name = "request_credential"
    description = ("Declare a credential the current workflow needs but that is not in the "
                   "built-in catalog, so the operator can fill it in from Settings instead of "
                   "being asked in prose. Adds a described slot (label, purpose, where to get "
                   "it) and queues one human action. Does not store a value: only the operator "
                   "can do that. Use this when a tool you need requires a key the app has no "
                   "slot for.")
    input_schema = {
        "type": "object",
        "required": ["key", "label"],
        "properties": {
            "key": {"type": "string",
                    "description": "UPPER_SNAKE env-style name, e.g. SHOPIFY_ADMIN_TOKEN"},
            "label": {"type": "string", "description": "Human name for Settings"},
            "purpose": {"type": "string",
                        "description": "One sentence on what it lets the agent do"},
            "url": {"type": "string", "description": "Where the operator creates it"},
            "scope": {"type": "string", "description": "'project' or 'global'"},
            "secret": {"type": "boolean", "description": "Mask the value (default true)"},
            "placeholder": {"type": "string", "description": "Example value shape"},
        },
    }
    timeout = 15
    environment = "backend"
    tested = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if ctx.credentials is None:
            return ToolResult(ok=False, error="credential store unavailable",
                              summary="request_credential: no store")
        key = str(args.get("key", "")).strip()
        label = str(args.get("label", "")).strip()
        purpose = str(args.get("purpose", "")).strip()
        url = str(args.get("url", "")).strip()
        try:
            slot = ctx.credentials.add_slot(
                key=key, label=label, help_text=purpose, url=url,
                group="Requested by the agent",
                scope=str(args.get("scope", "project")),
                secret=bool(args.get("secret", True)),
                placeholder=str(args.get("placeholder", "")), required=True)
            key = slot["key"]
        except ValueError as exc:
            # An existing slot is a no-op rather than an error: the agent asking
            # twice for the same key should not fail the step.
            if "already" not in str(exc):
                return ToolResult(ok=False, error=str(exc),
                                  summary=f"request_credential: {exc}")
            key = key.strip().upper()
        # The value can only be provided by the operator, so the step always ends
        # with a human action rather than pretending it is satisfied.
        if ctx.store is not None:
            ctx.store.add_human_action(
                project_id=ctx.project_id, task_id=ctx.task_id,
                title=f"Provide {label or key}",
                description=purpose or f"The agent needs {key} to continue.",
                why="Only you can create this credential. The agent cannot sign up "
                    "to a service on your behalf.",
                next_step=(f"Open Settings, find {key} under 'Requested by the agent', "
                           f"paste the value and save."),
                link=url, est_cost="", risk="Low: storing a key does not spend money.")
        return ToolResult(
            ok=True,
            output={"key": key, "slot_created": True, "awaiting": "operator"},
            summary=f"request_credential: queued a slot for {key}",
            verified=True)


class ToolConnectorStatus(Tool):
    name = "connector_status"
    description = ("Report which external services are connected, which credential each one "
                   "needs, and what the app can therefore do right now. Read-only; use it to "
                   "plan without guessing what is available.")
    input_schema = {"type": "object", "properties": {}}
    timeout = 15
    environment = "backend"
    tested = True

    _SERVICES = [
        ("github", "GITHUB_TOKEN", "Push generated code to a repository",
         "https://github.com/settings/tokens"),
        ("render", "RENDER_API_KEY", "Deploy and run a dynamic web service",
         "https://dashboard.render.com/u/settings#api-keys"),
        ("netlify", "NETLIFY_AUTH_TOKEN", "Publish a static site",
         "https://app.netlify.com/user/applications"),
        ("wordpress", "WORDPRESS_APP_PASSWORD", "Publish to an existing WordPress site",
         "Users → Profile → Application Passwords"),
        ("meta_ads", "META_ACCESS_TOKEN", "Research competitor ads and run campaigns",
         "https://developers.facebook.com/tools/explorer/"),
        ("instagram", "IG_USER_ID", "Read social insights and publish posts",
         "Instagram Graph API with a professional account"),
        ("email", "SMTP_HOST", "Send email",
         "Set SMTP_HOST, SMTP_USER, SMTP_PASSWORD"),
    ]

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        rows = []
        for service, var, purpose, how in self._SERVICES:
            rows.append({"service": service, "credential": var, "enables": purpose,
                         "connected": bool(ctx.credential(var)), "how_to_get": how})
        connected = [r["service"] for r in rows if r["connected"]]
        return ToolResult(
            ok=True,
            output={"connectors": rows, "connected": connected,
                    "not_connected": [r["service"] for r in rows if not r["connected"]]},
            summary=(f"connector_status: {len(connected)} connected"
                     + (f" ({', '.join(connected)})" if connected else "")),
            verified=True)
