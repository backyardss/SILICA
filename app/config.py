"""Configuration loaded from environment variables.

Secrets live only here (server side). Nothing in this module is ever sent to the
frontend except booleans describing whether a provider is configured.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


@dataclass
class Settings:
    operator_token: str = ""
    host: str = "0.0.0.0"
    port: int = 8000
    data_dir: Path = field(default_factory=lambda: Path("./data"))
    cookie_secure: bool = False

    # Empty means "choose the strongest available provider" (see gateway).
    # Pollinations keyless is the last-resort fallback, not the default: it
    # serves a 20B reasoning model at one reply per 45 s.
    default_provider: str = ""
    pollinations_token: str = ""

    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-120b"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    openrouter_api_key: str = ""
    openrouter_model: str = "google/gemma-4-31b-it:free"
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    openai_base_url: str = "https://api.openai.com/v1"

    openalex_api_key: str = ""

    # When set, the gateway has no providers at all. Used to exercise the
    # deterministic no-model path (and in CI, where outbound model access may be
    # blocked). The app must still produce a real report from real evidence.
    offline_mode: bool = False

    retention_hours: int = 72
    max_steps: int = 40
    max_concurrent_tasks: int = 2
    tool_timeout: int = 60
    require_approval_for_effects: bool = True

    version: str = "1.0.0"

    @classmethod
    def load(cls) -> "Settings":
        s = cls(
            operator_token=os.getenv("OPERATOR_TOKEN", "").strip(),
            host=os.getenv("HOST", "0.0.0.0"),
            port=_int("PORT", 8000),
            data_dir=Path(os.getenv("DATA_DIR", "./data")),
            cookie_secure=_bool("COOKIE_SECURE", False),
            default_provider=os.getenv("DEFAULT_PROVIDER", "").strip(),
            pollinations_token=os.getenv("POLLINATIONS_TOKEN", "").strip(),
            groq_api_key=os.getenv("GROQ_API_KEY", "").strip(),
            groq_model=os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip(),
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            gemini_model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip(),
            openrouter_api_key=os.getenv("OPENROUTER_API_KEY", "").strip(),
            openrouter_model=os.getenv("OPENROUTER_MODEL", "google/gemma-4-31b-it:free").strip(),
            openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
            openai_model=os.getenv("OPENAI_MODEL", "gpt-4o-mini").strip(),
            openai_base_url=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").strip(),
            openalex_api_key=os.getenv("OPENALEX_API_KEY", "").strip(),
            offline_mode=_bool("OFFLINE_MODE", False),
            retention_hours=_int("RETENTION_HOURS", 72),
            max_steps=_int("MAX_STEPS", 40),
            max_concurrent_tasks=_int("MAX_CONCURRENT_TASKS", 2),
            tool_timeout=_int("TOOL_TIMEOUT", 60),
            require_approval_for_effects=_bool("REQUIRE_APPROVAL_FOR_EFFECTS", True),
        )
        s.data_dir.mkdir(parents=True, exist_ok=True)
        return s

    @property
    def db_path(self) -> Path:
        return self.data_dir / "operator.sqlite3"

    def provider_status(self) -> dict[str, bool]:
        """Which providers have usable credentials (booleans only, no secrets)."""
        return {
            "pollinations": True,  # keyless default
            "groq": bool(self.groq_api_key),
            "gemini": bool(self.gemini_api_key),
            "openrouter": bool(self.openrouter_api_key),
            "openai": bool(self.openai_api_key),
        }


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings.load()
    return _settings
