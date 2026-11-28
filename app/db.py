"""SQLite persistence layer.

The cloud keeps only what it must to run and resume work:
projects, tasks, steps, checkpoints, ledger events, human-action items,
sync records (outbox), settings, and model-usage rows. It is NOT a permanent
duplicate of the phone's memory; acknowledged sync records are pruned.

SQLite runs in WAL mode with a single writer guarded by a threading lock,
which is sufficient for one process with a handful of concurrent tasks.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

SCHEMA_VERSION = 7

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    objective TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    command TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'general',
    state TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 5,
    plan_json TEXT,
    current_step INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    result_summary TEXT,
    approval_reason TEXT,
    origin TEXT NOT NULL DEFAULT 'operator',
    lease_owner TEXT,
    lease_expires REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    FOREIGN KEY (project_id) REFERENCES projects(id)
);

CREATE TABLE IF NOT EXISTS steps (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    title TEXT NOT NULL,
    tool TEXT NOT NULL,
    args_json TEXT NOT NULL DEFAULT '{}',
    depends_on TEXT NOT NULL DEFAULT '',
    criteria TEXT NOT NULL DEFAULT '',
    optional INTEGER NOT NULL DEFAULT 0,
    approval_status TEXT NOT NULL DEFAULT 'not_required',
    approval_preview TEXT NOT NULL DEFAULT '',
    approved_at REAL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    idempotency_key TEXT NOT NULL,
    output_json TEXT,
    error TEXT,
    started_at REAL,
    finished_at REAL,
    FOREIGN KEY (task_id) REFERENCES tasks(id)
);
CREATE INDEX IF NOT EXISTS idx_steps_task ON steps(task_id, idx);

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    seq INTEGER,
    project_id TEXT,
    task_id TEXT,
    step_id TEXT,
    kind TEXT NOT NULL,
    tool TEXT,
    provider TEXT,
    summary TEXT NOT NULL DEFAULT '',
    data_json TEXT,
    level TEXT NOT NULL DEFAULT 'info',
    verification TEXT NOT NULL DEFAULT 'none',
    retry INTEGER NOT NULL DEFAULT 0,
    files_json TEXT,
    approval TEXT NOT NULL DEFAULT 'n/a',
    usage_json TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at);

CREATE TABLE IF NOT EXISTS findings (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    task_id TEXT,
    title TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    publisher TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL DEFAULT '',
    retrieved_at TEXT NOT NULL DEFAULT '',
    excerpt TEXT NOT NULL DEFAULT '',
    claim TEXT NOT NULL DEFAULT '',
    confidence TEXT NOT NULL DEFAULT 'medium',
    kind TEXT NOT NULL DEFAULT 'fact',
    limitations TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_findings_project ON findings(project_id, created_at);

CREATE TABLE IF NOT EXISTS human_actions (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    task_id TEXT,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    why TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    link TEXT NOT NULL DEFAULT '',
    next_step TEXT NOT NULL DEFAULT '',
    draft TEXT NOT NULL DEFAULT '',
    est_cost TEXT NOT NULL DEFAULT '',
    risk TEXT NOT NULL DEFAULT '',
    requires_approval INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'open',
    notes TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_human_project ON human_actions(project_id, status);

CREATE TABLE IF NOT EXISTS sync_outbox (
    id TEXT PRIMARY KEY,
    project_id TEXT,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    acknowledged INTEGER NOT NULL DEFAULT 0,
    acknowledged_at REAL
);
CREATE INDEX IF NOT EXISTS idx_outbox_ack ON sync_outbox(acknowledged, created_at);

CREATE TABLE IF NOT EXISTS model_usage (
    id TEXT PRIMARY KEY,
    task_id TEXT,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    est_cost_usd REAL NOT NULL DEFAULT 0.0,
    ok INTEGER NOT NULL DEFAULT 1,
    detail TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_created ON model_usage(created_at);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);

-- Credentials the operator sets from the phone. Stored encrypted (see
-- app/credentials.py); project_id '' means the account-wide scope. A project
-- row wins over a global row, which wins over the process environment.
CREATE TABLE IF NOT EXISTS credentials (
    project_id TEXT NOT NULL DEFAULT '',
    key TEXT NOT NULL,
    value_enc TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (project_id, key)
);

CREATE TABLE IF NOT EXISTS credential_slots (
    key TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    help TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    grp TEXT NOT NULL DEFAULT 'Custom',
    scope TEXT NOT NULL DEFAULT 'project',
    secret INTEGER NOT NULL DEFAULT 1,
    placeholder TEXT NOT NULL DEFAULT '',
    required INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
"""


def _now() -> float:
    return time.time()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


class Database:
    """Thin thread-safe wrapper around a single SQLite connection."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._migrate()

    # -- schema management -------------------------------------------------
    def _migrate(self) -> None:
        with self._lock:
            self._conn.executescript(_SCHEMA)
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'"
            ).fetchone()
            current = int(row["value"]) if row else 0
            if current and current < SCHEMA_VERSION:
                self._migrate_additive(current)
            if current < SCHEMA_VERSION:
                self._conn.execute(
                    "INSERT INTO meta(key,value) VALUES('schema_version',?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(SCHEMA_VERSION),),
                )
            self._conn.commit()

    def _migrate_additive(self, from_version: int) -> None:
        """Additive-only migrations. Existing rows are never dropped."""
        # `origin` records whether a task was submitted by the operator or queued
        # by the continuation loop, so the continuation budget can be counted and
        # the phone can label a self-directed task honestly.
        tcols = {r["name"] for r in
                 self._conn.execute("PRAGMA table_info(tasks)").fetchall()}
        if "origin" not in tcols:
            self._conn.execute(
                "ALTER TABLE tasks ADD COLUMN origin TEXT NOT NULL DEFAULT 'operator'")
        cols = {r["name"] for r in
                self._conn.execute("PRAGMA table_info(steps)").fetchall()}
        if "optional" not in cols:
            self._conn.execute(
                "ALTER TABLE steps ADD COLUMN optional INTEGER NOT NULL DEFAULT 0")
        # Approval is tracked on the step itself rather than by sniffing the error
        # text. 'not_required' | 'required' | 'granted' | 'rejected'. Existing rows
        # default to not_required, which is correct: nothing set effects=True before.
        if "approval_status" not in cols:
            self._conn.execute(
                "ALTER TABLE steps ADD COLUMN approval_status TEXT NOT NULL "
                "DEFAULT 'not_required'")
        # The preview shown to the operator before a consequential action runs, and
        # their decision. Stored as JSON so the phone can render exactly what will
        # happen without re-deriving it.
        if "approval_preview" not in cols:
            self._conn.execute(
                "ALTER TABLE steps ADD COLUMN approval_preview TEXT NOT NULL DEFAULT ''")
        if "approved_at" not in cols:
            self._conn.execute("ALTER TABLE steps ADD COLUMN approved_at REAL")
        # Operator-defined credential slots. The built-in CATALOG covers the
        # services the tools already read; this table lets the operator declare
        # their own (a niche API, a second mail account) and have it described in
        # Settings the same way, rather than only being able to edit known keys.
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS credential_slots ("
            " key TEXT PRIMARY KEY,"
            " label TEXT NOT NULL,"
            " help TEXT NOT NULL DEFAULT '',"
            " url TEXT NOT NULL DEFAULT '',"
            " grp TEXT NOT NULL DEFAULT 'Custom',"
            " scope TEXT NOT NULL DEFAULT 'project',"
            " secret INTEGER NOT NULL DEFAULT 1,"
            " placeholder TEXT NOT NULL DEFAULT '',"
            " required INTEGER NOT NULL DEFAULT 0,"
            " created_at REAL NOT NULL)")

    # -- low level ---------------------------------------------------------
    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            return cur.fetchall()

    def one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def execute(self, sql: str, params: Iterable[Any] = ()) -> None:
        with self.tx() as c:
            c.execute(sql, tuple(params))

    def insert(self, table: str, data: dict[str, Any]) -> None:
        cols = ", ".join(data.keys())
        placeholders = ", ".join("?" for _ in data)
        with self.tx() as c:
            c.execute(
                f"INSERT INTO {table} ({cols}) VALUES ({placeholders})",
                tuple(data.values()),
            )

    def upsert(self, table: str, data: dict[str, Any], key: str = "id") -> None:
        cols = ", ".join(data.keys())
        placeholders = ", ".join("?" for _ in data)
        updates = ", ".join(f"{k}=excluded.{k}" for k in data if k != key)
        with self.tx() as c:
            c.execute(
                f"INSERT INTO {table} ({cols}) VALUES ({placeholders}) "
                f"ON CONFLICT({key}) DO UPDATE SET {updates}",
                tuple(data.values()),
            )

    def next_seq(self) -> int:
        """Monotonic sequence for sync cursors."""
        with self.tx() as c:
            row = c.execute("SELECT value FROM meta WHERE key='sync_seq'").fetchone()
            seq = int(row["value"]) if row else 0
            seq += 1
            c.execute(
                "INSERT INTO meta(key,value) VALUES('sync_seq',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(seq),),
            )
        return seq

    # -- convenience -------------------------------------------------------
    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.one("SELECT value FROM settings WHERE key=?", (key,))
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return row["value"]

    def set_setting(self, key: str, value: Any) -> None:
        self.upsert(
            "settings",
            {"key": key, "value": json.dumps(value), "updated_at": _now()},
            key="key",
        )

    def all_settings(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for row in self.query("SELECT key, value FROM settings"):
            try:
                out[row["key"]] = json.loads(row["value"])
            except json.JSONDecodeError:
                out[row["key"]] = row["value"]
        return out

    def stats(self) -> dict[str, Any]:
        tables = ["projects", "tasks", "steps", "events", "findings",
                  "human_actions", "sync_outbox", "model_usage"]
        counts = {}
        for t in tables:
            row = self.one(f"SELECT COUNT(*) AS n FROM {t}")
            counts[t] = int(row["n"]) if row else 0
        return {
            "schema_version": SCHEMA_VERSION,
            "counts": counts,
            "db_bytes": self.path.stat().st_size if self.path.exists() else 0,
        }
