"""Request/response schemas. Responses never contain secrets."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

TaskState = Literal[
    "queued", "planning", "running", "waiting_approval",
    "waiting_external", "paused", "completed", "failed", "cancelled",
]


class LoginRequest(BaseModel):
    token: str = Field(min_length=1, max_length=512)


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    objective: str = Field(default="", max_length=4000)


class ProjectUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    objective: str | None = Field(default=None, max_length=4000)
    status: str | None = Field(default=None, max_length=40)


class CommandCreate(BaseModel):
    command: str = Field(min_length=1, max_length=8000)
    project_id: str | None = None
    project_name: str | None = Field(default=None, max_length=200)
    kind: Literal["general", "business_investigation", "research", "development",
                 "marketing", "web_build"] = "general"
    priority: int = Field(default=5, ge=1, le=9)
    client_task_id: str | None = Field(default=None, max_length=80)


class TaskAction(BaseModel):
    reason: str = Field(default="", max_length=1000)


class HumanActionUpdate(BaseModel):
    status: Literal["open", "in_progress", "done", "cancelled", "blocked"] | None = None
    notes: str | None = Field(default=None, max_length=8000)


class SyncAck(BaseModel):
    ids: list[str] = Field(default_factory=list)


class SyncPushItem(BaseModel):
    id: str = Field(max_length=80)
    kind: str = Field(max_length=40)
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: float | None = None


class SyncPush(BaseModel):
    items: list[SyncPushItem] = Field(default_factory=list)


class SettingsUpdate(BaseModel):
    """Only non-secret, user-controlled settings may be changed from the phone."""

    default_provider: str | None = None
    tool_permissions: dict[str, bool] | None = None
    privacy_minimize_payloads: bool | None = None
    reactive: bool | None = None
    autonomy: Literal["report", "assist", "operate"] | None = None
    auto_continue: bool | None = None
    retention_hours: int | None = Field(default=None, ge=1, le=24 * 365)


class SecretUpdate(BaseModel):
    """Provider credentials submitted from Settings; stored server-side only."""

    groq_api_key: str | None = Field(default=None, max_length=400)
    gemini_api_key: str | None = Field(default=None, max_length=400)
    cerebras_api_key: str | None = Field(default=None, max_length=400)
    github_models_token: str | None = Field(default=None, max_length=400)
    mistral_api_key: str | None = Field(default=None, max_length=400)
    openrouter_api_key: str | None = Field(default=None, max_length=400)
    openai_api_key: str | None = Field(default=None, max_length=400)
    openai_base_url: str | None = Field(default=None, max_length=400)
    openai_model: str | None = Field(default=None, max_length=200)
    openalex_api_key: str | None = Field(default=None, max_length=400)


class ModelProbe(BaseModel):
    provider: str | None = None
    prompt: str = Field(default="Reply with the single word: ready", max_length=2000)


class CredentialUpdate(BaseModel):
    """Set or clear one credential. `scope` is 'project' or 'global'.

    A `value` of "" clears it. The value is written server-side only and is
    never echoed back to the client.
    """

    key: str = Field(min_length=1, max_length=80)
    value: str = Field(default="", max_length=4000)
    scope: str = Field(default="project", pattern="^(project|global)$")


class CredentialSlotCreate(BaseModel):
    """Declare a credential slot the built-in catalog does not cover.

    Everything here is descriptive metadata the Settings screen renders: what the
    slot is for, where to get the value, and whether it is sensitive. The key is
    normalised to upper snake case and must not collide with a built-in.
    """

    key: str = Field(min_length=3, max_length=49)
    label: str = Field(min_length=1, max_length=80)
    help: str = Field(default="", max_length=400)
    url: str = Field(default="", max_length=300)
    group: str = Field(default="Custom", max_length=40)
    scope: str = Field(default="project", pattern="^(project|global)$")
    secret: bool = True
    placeholder: str = Field(default="", max_length=80)
    required: bool = False


class PaymentSetup(BaseModel):
    """First-time UPI setup. The password is stored only as a PBKDF2 hash."""

    upi_id: str = Field(min_length=3, max_length=100)
    password: str = Field(min_length=6, max_length=200)
    payee_name: str = Field(default="", max_length=80)
    currency: str = Field(default="INR", max_length=3)


class PaymentChange(BaseModel):
    """Any later change to the UPI ID or password. Current password always required."""

    current_password: str = Field(min_length=1, max_length=200)
    upi_id: str | None = Field(default=None, max_length=100)
    new_password: str | None = Field(default=None, max_length=200)
    payee_name: str | None = Field(default=None, max_length=80)
    currency: str | None = Field(default=None, max_length=3)
