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

    # Additional free, OpenAI-compatible providers. All have a no-cost tier and
    # are tried only when a key is present, so adding a key is the whole setup.
    cerebras_api_key: str = ""
    cerebras_model: str = "llama-3.3-70b"
    mistral_api_key: str = ""
    mistral_model: str = "mistral-small-latest"
    github_models_token: str = ""
    github_models_model: str = "gpt-4o-mini"

    # When set, the gateway has no providers at all. Used to exercise the
    # deterministic no-model path (and in CI, where outbound model access may be
    # blocked). The app must still produce a real report from real evidence.
    offline_mode: bool = False

    retention_hours: int = 72
    max_steps: int = 40
    max_concurrent_tasks: int = 2
    tool_timeout: int = 60
    require_approval_for_effects: bool = True

    # How long a worker's claim on a task stays valid without renewal. It must be
    # longer than the slowest single step, or a second worker could claim a task
    # the first is still running and repeat its work. A model call can take
    # minutes (timeout x retries), so the default leaves generous headroom and the
    # orchestrator renews it around every step.
    lease_seconds: int = 600

    # How much the operator may do without asking, per task.
    #   report - gather evidence and produce a report; never act outside the app.
    #   assist - report, plus reversible actions (build, publish, deploy) once the
    #            tool is enabled. Consequential actions still wait for approval.
    #   operate- assist, plus the operator may pre-authorise reversible actions for
    #            a task so a run completes without stopping at each one. Spending
    #            money, emailing a third party and legal steps ALWAYS wait.
    # The default is `assist`: useful autonomy with no irreversible action taken
    # without consent. `operate` is a deliberate opt-in.
    autonomy: str = "assist"

    # The reactive loop lets the model revise the remaining plan after each real
    # result (see app/reactive.py). On by default: an operator adapts to what it
    # actually found, and a plan written before any evidence existed is often
    # wrong. It costs one model call per step, so set REACTIVE=0 to force the
    # cheap deterministic path. Bounded by max_react_steps so it cannot run away.
    reactive: bool = True
    max_react_steps: int = 8

    # Continuation: after a task finishes, may the agent queue ONE follow-up task
    # for the same project on its own? Off by default because each continuation
    # costs model calls, and because an operator should opt in to unattended work.
    # Bounded by continue_budget so a project cannot loop unattended.
    auto_continue: bool = False
    continue_budget: int = 3
    # Per-task ceiling for run_tests commands. Code that installs a dependency or
    # builds a project needs more than the default tool timeout.
    sandbox_command_timeout: int = 300

    # How many model-assisted repairs a single failed step may receive before it
    # is handed to the operator. Bounded so a bad step cannot loop forever.
    max_step_repairs: int = 2

    # The watchdog re-runs generated artifacts on a timer and repairs what it
    # can. Off by default only when WATCHDOG_ENABLED is explicitly false.
    watchdog_enabled: bool = True
    watchdog_interval: int = 300

    # Self-improvement. The scout researches a free tool and queues a proposal
    # for the operator; it never writes or runs code itself. Generated tools are
    # loaded only when this is enabled AND the operator approved that exact
    # source, so the default state runs nothing the operator has not seen.
    tool_scout_enabled: bool = False
    tool_scout_interval_days: int = 30
    generated_tools_enabled: bool = False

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
            cerebras_api_key=os.getenv("CEREBRAS_API_KEY", "").strip(),
            cerebras_model=os.getenv("CEREBRAS_MODEL", "llama-3.3-70b").strip(),
            mistral_api_key=os.getenv("MISTRAL_API_KEY", "").strip(),
            mistral_model=os.getenv("MISTRAL_MODEL", "mistral-small-latest").strip(),
            github_models_token=(os.getenv("GITHUB_MODELS_TOKEN", "").strip()
                                 or os.getenv("GITHUB_TOKEN", "").strip()),
            github_models_model=os.getenv("GITHUB_MODELS_MODEL", "gpt-4o-mini").strip(),
            offline_mode=_bool("OFFLINE_MODE", False),
            retention_hours=_int("RETENTION_HOURS", 72),
            max_steps=_int("MAX_STEPS", 40),
            max_concurrent_tasks=_int("MAX_CONCURRENT_TASKS", 2),
            tool_timeout=_int("TOOL_TIMEOUT", 60),
            require_approval_for_effects=_bool("REQUIRE_APPROVAL_FOR_EFFECTS", True),
            lease_seconds=_int("LEASE_SECONDS", 600),
            autonomy=(os.getenv("AUTONOMY", "assist").strip().lower() or "assist"),
            reactive=_bool("REACTIVE", True),
            max_react_steps=_int("MAX_REACT_STEPS", 8),
            auto_continue=_bool("AUTO_CONTINUE", False),
            continue_budget=_int("CONTINUE_BUDGET", 3),
            sandbox_command_timeout=_int("SANDBOX_COMMAND_TIMEOUT", 300),
            max_step_repairs=_int("MAX_STEP_REPAIRS", 2),
            watchdog_enabled=_bool("WATCHDOG_ENABLED", True),
            watchdog_interval=_int("WATCHDOG_INTERVAL", 300),
            tool_scout_enabled=_bool("TOOL_SCOUT_ENABLED", False),
            tool_scout_interval_days=_int("TOOL_SCOUT_INTERVAL_DAYS", 30),
            generated_tools_enabled=_bool("GENERATED_TOOLS_ENABLED", False),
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
            "cerebras": bool(self.cerebras_api_key),
            "github": bool(self.github_models_token),
            "mistral": bool(self.mistral_api_key),
            "openrouter": bool(self.openrouter_api_key),
            "openai": bool(self.openai_api_key),
        }


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings.load()
    return _settings
