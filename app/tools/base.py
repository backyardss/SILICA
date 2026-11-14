"""Tool base types."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ToolResult:
    ok: bool
    output: Any = None
    error: str | None = None
    summary: str = ""
    sources: list[dict[str, Any]] = field(default_factory=list)
    files: list[dict[str, Any]] = field(default_factory=list)
    verified: bool = False
    duration_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "output": self.output, "error": self.error,
            "summary": self.summary, "sources": self.sources, "files": self.files,
            "verified": self.verified, "duration_ms": self.duration_ms,
        }


@dataclass
class ToolContext:
    """Everything a tool may need. `gateway` is injected to avoid a hard import cycle."""
    project_id: str
    task_id: str
    step_id: str
    data_dir: str
    settings: Any
    gateway: Any = None
    store: Any = None
    workspace: str = ""
    credentials: Any = None

    def credential(self, name: str) -> str:
        """Resolve a credential for this project.

        Order: this project, then the account-wide value, then the process
        environment. Tools must call this rather than os.getenv so a project's
        own email account or publishing token is the one that is used.
        """
        if self.credentials is not None:
            return self.credentials.get(self.project_id, name)
        return (os.getenv(name) or "").strip()


class Tool:
    """Declarative tool contract."""

    name: str = "tool"
    description: str = ""
    input_schema: dict[str, Any] = {"type": "object", "properties": {}}
    output_format: str = "json"
    permission: str = "default"
    timeout: int = 60
    environment: str = "backend"
    effects: bool = False  # external or irreversible side effects
    # How consequential an effect is, when `effects` is True. This is what the
    # autonomy setting reads: "operate" may run a `reversible` effect on its own
    # (publishing a site, pushing a repo), but never a `consequential` one
    # (spending money, emailing a third party, a legal commitment). Those always
    # wait for the operator, at every autonomy level.
    #   read          - no external effect (the default, for effects=False)
    #   reversible    - outward, but undoable (publish, deploy, push)
    #   consequential - spends money, binds the operator, or cannot be recalled
    consequence: str = "read"
    error_behavior: str = "fail_step"
    default_enabled: bool = True
    implemented: bool = True
    tested: bool = False
    requires_credentials: list[str] = []

    # Tools that write an artifact the app can check by running it declare the
    # kind here (e.g. "fastapi_shop") and return its root from artifact_root.
    # The orchestrator then verifies and, if needed, repairs it before the step
    # is allowed to count as done. Empty means "nothing to verify by running".
    artifact_kind: str = ""

    def artifact_root(self, args: dict[str, Any], ctx: "ToolContext") -> Any:
        """Return the directory of the generated artifact, or None."""
        return None

    def descriptor(self) -> dict[str, Any]:
        return {
            "name": self.name, "description": self.description,
            "input_schema": self.input_schema, "output_format": self.output_format,
            "permission": self.permission, "timeout": self.timeout,
            "environment": self.environment, "effects": self.effects,
            "consequence": self.consequence,
            "error_behavior": self.error_behavior,
            "implemented": self.implemented, "tested": self.tested,
            "requires_credentials": self.requires_credentials,
        }

    def validate_args(self, args: dict[str, Any]) -> tuple[bool, str]:
        """Minimal JSON-schema validation: required keys and basic types."""
        schema = self.input_schema or {}
        required = schema.get("required", [])
        props = schema.get("properties", {})
        if not isinstance(args, dict):
            return False, "arguments must be an object"
        for key in required:
            if key not in args:
                return False, f"missing required argument '{key}'"
        type_map = {"string": str, "integer": int, "number": (int, float),
                    "boolean": bool, "array": list, "object": dict}
        for key, value in args.items():
            spec = props.get(key)
            if not spec:
                continue  # unknown keys are tolerated but unused
            expected = type_map.get(spec.get("type", ""))
            if expected and not isinstance(value, expected):
                if spec.get("type") == "number" and isinstance(value, int):
                    continue
                return False, f"argument '{key}' must be {spec.get('type')}"
            if "enum" in spec and value not in spec["enum"]:
                return False, f"argument '{key}' must be one of {spec['enum']}"
            if spec.get("format") == "uri" and not str(value).startswith(("http://", "https://")):
                return False, f"argument '{key}' must be an http(s) URL"
        return True, ""

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        raise NotImplementedError

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """Validate, run, and always return a ToolResult (never raise)."""
        ok, err = self.validate_args(args)
        if not ok:
            return ToolResult(ok=False, error=f"invalid arguments: {err}",
                              summary=f"{self.name}: invalid arguments")
        start = time.time()
        try:
            result = await self.run(args, ctx)
        except Exception as exc:  # tools must not crash the worker
            result = ToolResult(ok=False, error=f"{type(exc).__name__}: {exc}",
                                summary=f"{self.name}: raised {type(exc).__name__}")
        result.duration_ms = int((time.time() - start) * 1000)
        if not result.summary:
            result.summary = f"{self.name}: {'ok' if result.ok else 'failed'}"
        return result
