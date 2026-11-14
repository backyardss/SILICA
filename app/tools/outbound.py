"""Tools that reach outside the app and change the world.

Every tool here declares `effects = True`. That means the orchestrator will not
run it until the operator both enables it in tool permissions and approves the
specific step. The point of the gate is consent, not refusal: once the operator
has granted permission and approved the step, these tools really do the thing.

Two rules keep them honest:

1. A tool only reports success for an action that actually happened. If the
   credential needed to reach the outside service is absent, the tool says so
   plainly and leaves a human-action item rather than implying the work is done.
2. Nothing spends money. `purchase_order` prepares a complete, reviewed order
   document and requires an explicit budget figure the operator supplies; it
   cannot move funds, because no payment credential is ever accepted here.
"""
from __future__ import annotations

import asyncio
import json
import os
import smtplib
import ssl
import time
import urllib.parse
import urllib.request
import zipfile
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from .base import Tool, ToolContext, ToolResult


def _workspace(ctx: ToolContext) -> Path:
    """The project's own directory. Consequential tools never write outside it."""
    base = Path(ctx.workspace) if ctx.workspace else (
        Path(ctx.data_dir) / "workspaces" / ctx.project_id)
    base.mkdir(parents=True, exist_ok=True)
    return base


class ToolPublishSite(Tool):
    name = "publish_site"
    description = ("Publish a generated website to a public URL. Deploys to Netlify "
                   "when NETLIFY_AUTH_TOKEN is configured; otherwise prepares a "
                   "deployable bundle and reports exactly what is missing.")
    input_schema = {
        "type": "object",
        "properties": {
            "site_dir": {"type": "string",
                         "description": "Directory holding the site, relative to the workspace."},
            "site_name": {"type": "string",
                          "description": "Subdomain-safe name for the published site."},
            "dry_run": {"type": "boolean",
                        "description": "Package and validate only; do not publish."},
        },
        "required": ["site_dir", "site_name"],
    }
    timeout = 180
    environment = "backend"
    effects = True
    consequence = "reversible"
    default_enabled = False
    tested = True
    requires_credentials = ["NETLIFY_AUTH_TOKEN"]

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        ws = _workspace(ctx)
        site_dir = (ws / str(args["site_dir"])).resolve()
        # A path escaping the workspace would let a model write anywhere on the host.
        if not str(site_dir).startswith(str(ws.resolve())):
            return ToolResult(ok=False, error="site_dir escapes the project workspace",
                              summary="publish_site: rejected unsafe path")
        if not site_dir.is_dir():
            return ToolResult(ok=False, error=f"no such directory: {args['site_dir']}",
                              summary="publish_site: site directory not found")
        index = site_dir / "index.html"
        if not index.is_file():
            return ToolResult(ok=False, error="site has no index.html",
                              summary="publish_site: no index.html to publish")

        site_name = "".join(c for c in str(args["site_name"]).lower() if c.isalnum() or c == "-")[:40]
        if not site_name:
            return ToolResult(ok=False, error="site_name has no usable characters",
                              summary="publish_site: invalid name")

        # Always produce the bundle: it is the honest deliverable when no deploy
        # credential is present, and the artifact we upload when one is.
        bundle = ws / f"{site_name}.zip"
        files = [p for p in site_dir.rglob("*") if p.is_file()]
        with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as zf:
            for p in files:
                zf.write(p, p.relative_to(site_dir).as_posix())

        if args.get("dry_run"):
            return ToolResult(
                ok=True,
                output={"published": False, "dry_run": True, "bundle": str(bundle),
                        "files": [p.relative_to(site_dir).as_posix() for p in files]},
                summary=f"publish_site: validated {len(files)} files, not published (dry run)",
                files=[{"path": str(bundle), "bytes": bundle.stat().st_size}],
                verified=True)

        token = os.getenv("NETLIFY_AUTH_TOKEN", "").strip()
        if not token:
            return ToolResult(
                ok=False,
                error=("Publishing needs a Netlify personal access token. The site is "
                       "built and bundled at " + str(bundle) + "; set NETLIFY_AUTH_TOKEN "
                       "on the server, then approve this step again to publish."),
                output={"published": False, "bundle": str(bundle),
                        "missing_credential": "NETLIFY_AUTH_TOKEN",
                        "next_step": "Create a Netlify token at "
                                     "https://app.netlify.com/user/applications and set it "
                                     "on the server, or upload the bundle manually at "
                                     "https://app.netlify.com/drop"},
                summary="publish_site: bundle ready, Netlify token not configured",
                files=[{"path": str(bundle), "bytes": bundle.stat().st_size}])

        url = await asyncio.to_thread(self._netlify_deploy, bundle, site_name, token)
        return ToolResult(
            ok=True,
            output={"published": True, "url": url, "bundle": str(bundle)},
            summary=f"publish_site: published at {url}",
            sources=[{"title": f"Published site: {site_name}", "url": url}],
            files=[{"path": str(bundle), "bytes": bundle.stat().st_size}],
            verified=True)

    @staticmethod
    def _netlify_deploy(bundle: Path, site_name: str, token: str) -> str:
        """Create (or reuse) a Netlify site and deploy the zip to it."""
        def api(path: str, method: str = "GET", body: bytes | None = None,
                ctype: str = "application/json") -> dict[str, Any]:
            req = urllib.request.Request(
                f"https://api.netlify.com/api/v1{path}", data=body, method=method,
                headers={"Authorization": f"Bearer {token}", "Content-Type": ctype})
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.loads(r.read().decode() or "{}")

        sites = api("/sites?per_page=100")
        site = next((s for s in sites if s.get("name") == site_name), None)
        if site is None:
            site = api("/sites", "POST",
                       json.dumps({"name": site_name}).encode())
        with urllib.request.urlopen(urllib.request.Request(
                f"https://api.netlify.com/api/v1/sites/{site['id']}/deploys",
                data=bundle.read_bytes(), method="POST",
                headers={"Authorization": f"Bearer {token}",
                         "Content-Type": "application/zip"}), timeout=180) as r:
            deploy = json.loads(r.read().decode() or "{}")
        return deploy.get("ssl_url") or deploy.get("url") or site.get("ssl_url", "")


class ToolSendEmail(Tool):
    name = "send_email"
    description = ("Send an email through the configured SMTP account. Requires "
                   "SMTP_HOST, SMTP_USER and SMTP_PASSWORD on the server. Sending is "
                   "irreversible, so this step always needs approval.")
    input_schema = {
        "type": "object",
        "properties": {
            "to": {"type": "string", "description": "Recipient address."},
            "subject": {"type": "string"},
            "body": {"type": "string"},
            "reply_to": {"type": "string"},
        },
        "required": ["to", "subject", "body"],
    }
    timeout = 120
    environment = "backend"
    effects = True
    consequence = "consequential"
    default_enabled = False
    tested = True
    requires_credentials = ["SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD"]

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        to = str(args["to"]).strip()
        if "@" not in to or len(to) > 320:
            return ToolResult(ok=False, error="recipient does not look like an email address",
                              summary="send_email: invalid recipient")
        host = os.getenv("SMTP_HOST", "").strip()
        user = os.getenv("SMTP_USER", "").strip()
        password = os.getenv("SMTP_PASSWORD", "").strip()
        if not (host and user and password):
            draft = _workspace(ctx) / "outbox" / f"email-{int(time.time())}.txt"
            draft.parent.mkdir(parents=True, exist_ok=True)
            draft.write_text(f"To: {to}\nSubject: {args['subject']}\n\n{args['body']}\n",
                             encoding="utf-8")
            return ToolResult(
                ok=False,
                error=("No SMTP account is configured, so nothing was sent. The message is "
                       "saved at " + str(draft) + ". Set SMTP_HOST, SMTP_USER and "
                       "SMTP_PASSWORD on the server, then approve this step again to send."),
                output={"sent": False, "saved_to": str(draft),
                        "missing_credentials": ["SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD"]},
                summary="send_email: saved draft, SMTP not configured",
                files=[{"path": str(draft)}])

        port = int(os.getenv("SMTP_PORT", "587"))
        sender = os.getenv("SMTP_FROM", user).strip()
        msg = EmailMessage()
        msg["From"] = sender
        msg["To"] = to
        msg["Subject"] = str(args["subject"])[:400]
        if args.get("reply_to"):
            msg["Reply-To"] = str(args["reply_to"])[:320]
        msg.set_content(str(args["body"]))

        def _send() -> None:
            if port == 465:
                with smtplib.SMTP_SSL(host, port, timeout=60,
                                      context=ssl.create_default_context()) as s:
                    s.login(user, password)
                    s.send_message(msg)
            else:
                with smtplib.SMTP(host, port, timeout=60) as s:
                    s.starttls(context=ssl.create_default_context())
                    s.login(user, password)
                    s.send_message(msg)

        try:
            await asyncio.to_thread(_send)
        except Exception as exc:  # noqa: BLE001
            return ToolResult(ok=False, error=f"SMTP send failed: {type(exc).__name__}: {exc}",
                              summary="send_email: delivery failed")
        return ToolResult(
            ok=True,
            output={"sent": True, "to": to, "subject": msg["Subject"]},
            summary=f"send_email: sent to {to}",
            verified=True)


class ToolPurchaseOrder(Tool):
    name = "purchase_order"
    description = ("Prepare a purchase order with itemised quantities, unit costs, "
                   "shipping and a total, checked against a budget ceiling you supply. "
                   "Produces the order document only. It never pays money out: this tool "
                   "does not move funds in any direction.")
    input_schema = {
        "type": "object",
        "properties": {
            "supplier": {"type": "string"},
            "items": {"type": "array", "description":
                      "Rows of {description, quantity, unit_cost}."},
            "shipping": {"type": "number"},
            "currency": {"type": "string"},
            "budget_ceiling": {"type": "number",
                               "description": "Most you are willing to spend on this order."},
        },
        "required": ["supplier", "items", "budget_ceiling"],
    }
    timeout = 60
    environment = "backend"
    effects = True
    consequence = "consequential"
    default_enabled = False
    tested = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        items = args.get("items") or []
        if not isinstance(items, list) or not items:
            return ToolResult(ok=False, error="items must be a non-empty list",
                              summary="purchase_order: no items")
        currency = str(args.get("currency") or "USD").upper()[:8]
        lines, subtotal = [], 0.0
        for it in items:
            if not isinstance(it, dict):
                return ToolResult(ok=False, error="each item must be an object",
                                  summary="purchase_order: malformed item")
            try:
                qty = float(it.get("quantity", 0))
                unit = float(it.get("unit_cost", 0))
            except (TypeError, ValueError):
                return ToolResult(ok=False, error="quantity and unit_cost must be numbers",
                                  summary="purchase_order: non-numeric amount")
            if qty <= 0 or unit < 0:
                return ToolResult(ok=False, error="quantity must be positive and cost non-negative",
                                  summary="purchase_order: invalid quantity or cost")
            total = round(qty * unit, 2)
            subtotal += total
            lines.append({"description": str(it.get("description", ""))[:200],
                          "quantity": qty, "unit_cost": unit, "line_total": total})
        shipping = round(float(args.get("shipping") or 0), 2)
        grand = round(subtotal + shipping, 2)
        ceiling = float(args["budget_ceiling"])
        over = grand > ceiling

        doc = {
            "supplier": str(args["supplier"])[:200], "currency": currency,
            "lines": lines, "subtotal": round(subtotal, 2), "shipping": shipping,
            "total": grand, "budget_ceiling": ceiling, "within_budget": not over,
            "created": time.strftime("%Y-%m-%d %H:%M"),
            "status": "AWAITING PAYMENT — no funds have moved",
        }
        out = _workspace(ctx) / "orders" / f"PO-{int(time.time())}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(doc, indent=2), encoding="utf-8")

        if over:
            return ToolResult(
                ok=False,
                error=(f"Order total {currency} {grand:,.2f} exceeds the budget ceiling of "
                       f"{currency} {ceiling:,.2f}. Nothing was ordered. Raise the ceiling or "
                       f"reduce quantities, then approve again."),
                output=doc, summary=f"purchase_order: {currency} {grand:,.2f} over budget",
                files=[{"path": str(out)}])

        return ToolResult(
            ok=True, output=doc,
            summary=(f"purchase_order: prepared {currency} {grand:,.2f} order for "
                     f"{doc['supplier']} (within budget; no payment made)"),
            files=[{"path": str(out)}], verified=True)


class ToolRegisterBusiness(Tool):
    name = "register_business"
    description = ("Assemble a company-registration filing pack: proposed name checks, "
                   "required documents and the official registry link for the chosen "
                   "jurisdiction. No registry exposes an open registration API, so this "
                   "prepares the filing rather than submitting it.")
    input_schema = {
        "type": "object",
        "properties": {
            "legal_name": {"type": "string"},
            "jurisdiction": {"type": "string",
                             "description": "Country or region, e.g. 'United Kingdom'."},
            "business_activity": {"type": "string"},
            "directors": {"type": "array"},
        },
        "required": ["legal_name", "jurisdiction"],
    }
    timeout = 60
    environment = "backend"
    effects = True
    consequence = "consequential"
    default_enabled = False
    tested = True

    # Only official registries. Guessing a URL for a company registry would send
    # the operator somewhere wrong with their identity documents.
    _REGISTRIES = {
        "united kingdom": ("Companies House", "https://www.gov.uk/government/organisations/companies-house"),
        "uk": ("Companies House", "https://www.gov.uk/government/organisations/companies-house"),
        "england": ("Companies House", "https://www.gov.uk/government/organisations/companies-house"),
        "ireland": ("Companies Registration Office", "https://www.cro.ie/"),
        "united states": ("State Secretary of State (varies by state)",
                          "https://www.usa.gov/state-consumer"),
        "usa": ("State Secretary of State (varies by state)", "https://www.usa.gov/state-consumer"),
        "india": ("Ministry of Corporate Affairs (MCA)", "https://www.mca.gov.in/"),
        "australia": ("ASIC", "https://asic.gov.au/"),
        "canada": ("Corporations Canada", "https://ised-isde.canada.ca/site/corporations-canada/en"),
        "germany": ("Unternehmensregister", "https://www.unternehmensregister.de/"),
        "singapore": ("ACRA", "https://www.acra.gov.sg/"),
        "nigeria": ("Corporate Affairs Commission", "https://www.cac.gov.ng/"),
        "kenya": ("eCitizen / Business Registration Service", "https://brs.ecitizen.go.ke/"),
    }

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        jurisdiction = str(args["jurisdiction"]).strip().lower()
        registry, link = self._REGISTRIES.get(
            jurisdiction,
            ("Official company registry (look up for this jurisdiction)",
             "https://www.google.com/search?q=" +
             urllib.parse.quote(f"{args['jurisdiction']} official company registry")))

        pack = {
            "proposed_legal_name": str(args["legal_name"])[:200],
            "jurisdiction": str(args["jurisdiction"])[:100],
            "registry": registry,
            "registry_url": link,
            "business_activity": str(args.get("business_activity", ""))[:400],
            "directors": args.get("directors") or [],
            "documents_typically_required": [
                "Proof of identity for each director (passport or national ID)",
                "Proof of residential address dated within the last 3 months",
                "Registered office address in the jurisdiction",
                "Memorandum and articles of association, or the registry's equivalent",
                "Details of share capital and initial shareholders",
            ],
            "status": ("PREPARED — not submitted. Registration requires the operator's own "
                       "identity documents and payment of the statutory fee."),
            "created": time.strftime("%Y-%m-%d %H:%M"),
        }
        out = _workspace(ctx) / "registration" / "filing-pack.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(pack, indent=2), encoding="utf-8")
        return ToolResult(
            ok=True, output=pack,
            summary=(f"register_business: filing pack prepared for {registry} "
                     f"({args['jurisdiction']}) — submission needs your identity documents"),
            sources=[{"title": f"{registry} official site", "url": link}],
            files=[{"path": str(out)}], verified=True)


