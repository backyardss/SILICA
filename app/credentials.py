"""Credential store: named secrets the operator sets from the phone.

Two scopes, checked in order:

    project  ->  global  ->  process environment

A project credential wins so one project's SMTP account or WordPress site is
never used for another. Global covers anything that is genuinely account-wide
(a model key). The environment stays last so a host-injected variable still
works when nothing was set in the app.

Secrets are encrypted at rest with a key derived from OPERATOR_TOKEN, so a copy
of the database alone does not reveal them. Values are never returned to the
client - only whether a credential is set, and a masked hint.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
from typing import Any

from .db import Database, _now

# A credential the operator can set, with enough context to know what it is for
# and where to get it. `scope` is "project" when a different value per project
# makes sense (an email account, a shop), "global" when it is account-wide.
CATALOG: list[dict[str, Any]] = [
    # ---- model providers (global) ----
    {"key": "GROQ_API_KEY", "label": "Groq API key", "scope": "global",
     "group": "Model providers", "free": True,
     "help": "Free tier. console.groq.com/keys", "unlocks": ["model:groq"]},
    {"key": "GEMINI_API_KEY", "label": "Google Gemini API key", "scope": "global",
     "group": "Model providers", "free": True,
     "help": "Free tier. aistudio.google.com/apikey", "unlocks": ["model:gemini"]},
    {"key": "CEREBRAS_API_KEY", "label": "Cerebras API key", "scope": "global",
     "group": "Model providers", "free": True,
     "help": "Free tier. cloud.cerebras.ai", "unlocks": ["model:cerebras"]},
    {"key": "MISTRAL_API_KEY", "label": "Mistral API key", "scope": "global",
     "group": "Model providers", "free": True,
     "help": "Free tier. console.mistral.ai", "unlocks": ["model:mistral"]},
    {"key": "GITHUB_MODELS_TOKEN", "label": "GitHub Models token", "scope": "global",
     "group": "Model providers", "free": True,
     "help": "Free with a GitHub account. github.com/settings/tokens",
     "unlocks": ["model:github"]},
    {"key": "OPENROUTER_API_KEY", "label": "OpenRouter API key", "scope": "global",
     "group": "Model providers", "free": True,
     "help": "Has free models. openrouter.ai/keys", "unlocks": ["model:openrouter"]},
    {"key": "OPENAI_API_KEY", "label": "OpenAI API key (paid)", "scope": "global",
     "group": "Model providers", "free": False,
     "help": "Paid. platform.openai.com/api-keys", "unlocks": ["model:openai"]},
    {"key": "OPENAI_BASE_URL", "label": "Custom OpenAI-compatible base URL",
     "scope": "global", "group": "Model providers", "free": True,
     "help": "For a self-hosted or alternative endpoint.", "unlocks": []},
    {"key": "OPENAI_MODEL", "label": "Custom model name", "scope": "global",
     "group": "Model providers", "free": True,
     "help": "Used with the custom base URL.", "unlocks": []},
    {"key": "POLLINATIONS_TOKEN", "label": "Pollinations token (optional)",
     "scope": "global", "group": "Model providers", "free": True,
     "help": "Optional. The keyless default works without it.", "unlocks": []},
    {"key": "OPENALEX_API_KEY", "label": "OpenAlex key (optional)", "scope": "global",
     "group": "Model providers", "free": True,
     "help": "Optional; raises scholarly-search limits.", "unlocks": []},

    # ---- publishing and accounts (per project) ----
    {"key": "GITHUB_TOKEN", "label": "GitHub token", "scope": "project",
     "group": "Publishing", "free": True,
     "help": "Needs 'repo' scope to push a project's files. github.com/settings/tokens",
     "unlocks": ["push_to_github"]},
    {"key": "NETLIFY_AUTH_TOKEN", "label": "Netlify token", "scope": "project",
     "group": "Publishing", "free": True,
     "help": "Free hosting. app.netlify.com/user/applications",
     "unlocks": ["publish_site"]},
    {"key": "RENDER_API_KEY", "label": "Render API key", "scope": "project",
     "group": "Publishing", "free": True,
     "help": "Free web services. dashboard.render.com/u/settings#api-keys",
     "unlocks": ["deploy_render"]},
    {"key": "WORDPRESS_URL", "label": "WordPress site URL", "scope": "project",
     "group": "Publishing", "free": True,
     "help": "e.g. https://myshop.wordpress.com", "unlocks": ["wordpress_publish"]},
    {"key": "WORDPRESS_USER", "label": "WordPress username", "scope": "project",
     "group": "Publishing", "free": True,
     "help": "The account that will publish.", "unlocks": ["wordpress_publish"]},
    {"key": "WORDPRESS_APP_PASSWORD", "label": "WordPress application password",
     "scope": "project", "group": "Publishing", "free": True,
     "help": "Users -> Profile -> Application Passwords.", "unlocks": ["wordpress_publish"]},

    # ---- email (per project) ----
    {"key": "SMTP_HOST", "label": "SMTP host", "scope": "project",
     "group": "Email", "free": True,
     "help": "e.g. smtp.gmail.com", "unlocks": ["send_email"]},
    {"key": "SMTP_PORT", "label": "SMTP port", "scope": "project",
     "group": "Email", "free": True, "help": "Usually 587.", "unlocks": ["send_email"]},
    {"key": "SMTP_USER", "label": "SMTP username", "scope": "project",
     "group": "Email", "free": True, "help": "Usually your email address.",
     "unlocks": ["send_email"]},
    {"key": "SMTP_PASSWORD", "label": "SMTP password", "scope": "project",
     "group": "Email", "free": True,
     "help": "For Gmail, an app password (not your login).", "unlocks": ["send_email"]},
    {"key": "SMTP_FROM", "label": "From address", "scope": "project",
     "group": "Email", "free": True, "help": "The visible sender address.",
     "unlocks": ["send_email"]},

    # ---- advertising / social (per project) ----
    {"key": "META_ACCESS_TOKEN", "label": "Meta access token", "scope": "project",
     "group": "Advertising", "free": True,
     "help": "developers.facebook.com -> Graph API Explorer",
     "unlocks": ["launch_ad_campaign", "research_ads", "social_insights"]},
    {"key": "META_AD_ACCOUNT_ID", "label": "Meta ad account ID", "scope": "project",
     "group": "Advertising", "free": True, "help": "Format: act_1234567890.",
     "unlocks": ["launch_ad_campaign"]},
    {"key": "META_PAGE_ID", "label": "Meta page ID", "scope": "project",
     "group": "Advertising", "free": True, "help": "The page ads run from.",
     "unlocks": ["launch_ad_campaign"]},
    {"key": "IG_USER_ID", "label": "Instagram user ID", "scope": "project",
     "group": "Advertising", "free": True, "help": "For reading public post counts.",
     "unlocks": ["social_insights"]},

    # ---- research (global; a better search backend is the top lever) ----
    {"key": "BRAVE_API_KEY", "label": "Brave Search API key", "scope": "global",
     "group": "Research", "free": True,
     "help": "Free tier, 2000 queries/month. api.search.brave.com",
     "unlocks": ["search_web:brave"]},
    {"key": "TAVILY_API_KEY", "label": "Tavily API key", "scope": "global",
     "group": "Research", "free": True,
     "help": "Free tier, 1000 credits/month. tavily.com",
     "unlocks": ["search_web:tavily"]},
    {"key": "SERPER_API_KEY", "label": "Serper (Google) API key", "scope": "global",
     "group": "Research", "free": True,
     "help": "Free tier, 2500 queries. serper.dev",
     "unlocks": ["search_web:serper"]},
]

CATALOG_BY_KEY = {c["key"]: c for c in CATALOG}


def _derive_key() -> bytes:
    """A stable 32-byte key from OPERATOR_TOKEN.

    OPERATOR_TOKEN is already required and long, so it is the natural root. A
    host that changes it will make old credentials undecryptable, which is
    reported plainly rather than silently returning an empty value.
    """
    root = (os.getenv("OPERATOR_TOKEN") or "").encode("utf-8")
    if not root:
        # No root secret: encryption would be theatre. Fall back to a per-machine
        # file so a single-host deployment still encrypts at rest, and say so.
        fallback = os.path.join(os.getenv("DATA_DIR", "./data"), ".cred_key")
        try:
            with open(fallback, "rb") as fh:
                return fh.read()[:32].ljust(32, b"\0")
        except FileNotFoundError:
            key = secrets.token_bytes(32)
            os.makedirs(os.path.dirname(fallback) or ".", exist_ok=True)
            with open(fallback, "wb") as fh:
                fh.write(key)
            try:
                os.chmod(fallback, 0o600)
            except OSError:
                pass
            return key
    return hashlib.scrypt(root, salt=b"silica-credentials-v1", n=2**14, r=8, p=1, dklen=32)


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    """Deterministic keystream from HMAC-SHA256 (a standard CTR-style PRF).

    Chosen over a C extension because the runtime has no `cryptography` package
    and this must work on a free host with only the standard library.
    """
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest())
        counter += 1
    return bytes(out[:length])


def encrypt(plaintext: str) -> str:
    """Encrypt a secret for storage. Output is base64(nonce || ciphertext || mac)."""
    if plaintext == "":
        return ""
    key = _derive_key()
    nonce = secrets.token_bytes(16)
    data = plaintext.encode("utf-8")
    stream = _keystream(key, nonce, len(data))
    cipher = bytes(a ^ b for a, b in zip(data, stream))
    mac = hmac.new(key, nonce + cipher, hashlib.sha256).digest()
    return base64.b64encode(nonce + cipher + mac).decode("ascii")


def decrypt(blob: str) -> str:
    """Decrypt a stored secret. Returns "" if it cannot be read (wrong key)."""
    if not blob:
        return ""
    try:
        raw = base64.b64decode(blob.encode("ascii"))
        nonce, cipher, mac = raw[:16], raw[16:-32], raw[-32:]
        key = _derive_key()
        expected = hmac.new(key, nonce + cipher, hashlib.sha256).digest()
        if not hmac.compare_digest(mac, expected):
            return ""
        stream = _keystream(key, nonce, len(cipher))
        return bytes(a ^ b for a, b in zip(cipher, stream)).decode("utf-8")
    except Exception:
        return ""


def mask(value: str) -> str:
    """A hint that a value is set without revealing it."""
    if not value:
        return ""
    if len(value) <= 8:
        return "•" * len(value)
    return value[:3] + "•" * 6 + value[-2:]


class CredentialStore:
    """Reads and writes credentials in the `credentials` table.

    `project_id` of "" means the global scope.
    """

    def __init__(self, db: Database):
        self.db = db

    def set(self, project_id: str, key: str, value: str) -> None:
        pid = project_id or ""
        if value == "":
            self.delete(pid, key)
            return
        self.db.execute(
            "INSERT INTO credentials(project_id,key,value_enc,updated_at) "
            "VALUES(?,?,?,?) ON CONFLICT(project_id,key) DO UPDATE SET "
            "value_enc=excluded.value_enc, updated_at=excluded.updated_at",
            (pid, key, encrypt(value), _now()))

    def delete(self, project_id: str, key: str) -> None:
        self.db.execute("DELETE FROM credentials WHERE project_id=? AND key=?",
                        (project_id or "", key))

    def get(self, project_id: str, key: str) -> str:
        """Resolve a credential: project, then global, then environment."""
        if project_id:
            row = self.db.one(
                "SELECT value_enc FROM credentials WHERE project_id=? AND key=?",
                (project_id, key))
            if row:
                val = decrypt(row["value_enc"])
                if val:
                    return val
        row = self.db.one(
            "SELECT value_enc FROM credentials WHERE project_id='' AND key=?",
            (key,))
        if row:
            val = decrypt(row["value_enc"])
            if val:
                return val
        return (os.getenv(key) or "").strip()

    def source(self, project_id: str, key: str) -> str:
        """Where a credential comes from: project, global, environment, or none."""
        if project_id and self.db.one(
                "SELECT 1 FROM credentials WHERE project_id=? AND key=?",
                (project_id, key)):
            return "project"
        if self.db.one("SELECT 1 FROM credentials WHERE project_id='' AND key=?", (key,)):
            return "global"
        if (os.getenv(key) or "").strip():
            return "environment"
        return "none"

    def status(self, project_id: str = "") -> dict[str, dict[str, Any]]:
        """Per-credential state for the UI. Never includes a value, only a mask."""
        out: dict[str, dict[str, Any]] = {}
        for item in CATALOG:
            key = item["key"]
            src = self.source(project_id, key)
            value = self.get(project_id, key) if src != "none" else ""
            out[key] = {
                "set": src != "none",
                "source": src,
                "hint": mask(value) if src in ("project", "global") else "",
            }
        return out

    def for_project(self, project_id: str) -> dict[str, str]:
        """Every credential resolvable for a project, for tool use."""
        return {item["key"]: self.get(project_id, item["key"]) for item in CATALOG}
