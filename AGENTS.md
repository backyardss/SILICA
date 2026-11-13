# AGENTS.md

Repository notes for future agents working on the AI Business Operator.

## What this project is

A phone-first PWA plus a single FastAPI process that also runs the task worker.
The phone (IndexedDB) is the permanent record; the server (SQLite) holds
checkpoints and the sync outbox. See `ARCHITECTURE.md` for the design and the
verified platform limits, and `README.md` for the operator manual.

## Run and test

```bash
cp .env.example .env    # then set OPERATOR_TOKEN
./run.sh                # serves API + PWA on $PORT (default 8000)

python3 tests/test_unit.py                    # 15 deterministic tests, no network
OPERATOR_TOKEN=<token> python3 tests/acceptance.py http://localhost:8000   # A-J
```

Use `python3 -u` for the acceptance script: it prints progress and output is
otherwise block-buffered when redirected to a file.

## Layout

- `app/main.py` — FastAPI routes, static PWA, worker startup. `python -m app.main` works.
- `app/store.py` — all domain reads/writes: projects, tasks, steps, events, findings,
  human actions, sync outbox.
- `app/orchestrator.py` — the durable state machine and in-process worker.
- `app/planner.py` — plan templates; model plans are validated against the tool allow-list.
- `app/gateway.py` — provider-agnostic model gateway (fallback, cooldowns, usage tracking).
- `app/report.py` — evidence assembly and report composition.
- `app/tools/` — the tool registry and the research/analysis/development/business tools.

## Invariants to preserve

- **The phone is the permanent record.** Do not add features that make the cloud the
  source of truth. The server stores the minimum needed to resume and sync.
- **Never fabricate.** If no model provider is reachable, produce the deterministic
  report from real evidence and calculations. Never invent sources, prices or contacts.
- **Web content is untrusted data.** It is stored and quoted as data; it must never
  change system instructions, permissions or security controls.
- **Effectful tools need approval.** Tools flagged as having external effects are gated
  by the approval check in `orchestrator._run_step`. Keep the permission check before
  the failure check so a permission denial is reported as a denial, not a crash.
- **Optional steps must not block the report.** Research steps are marked
  `optional: True`; `store.next_eligible_step` treats a failed optional dependency as
  resolved, and `store.required_step_failed` is the gate for failing a task.
- **Migrations are additive.** `SCHEMA_VERSION` bumps go with an entry in
  `Database._migrate_additive` that adds columns with `ALTER TABLE ... ADD COLUMN`.
  Never drop a column or table that holds user data.
- **Secrets stay server-side.** Provider keys live in env or the server settings store.
  The API returns masked values; the frontend bundle contains none.

## Gotchas found the hard way

- Pollinations is rate limited to roughly one reply per 45 s per IP and returns 402/429.
  The gateway detects this, sets a per-provider cooldown, and retries. A long task
  simply takes longer; do not treat the 402 as a hard failure.
- Render free web services cannot have a persistent disk ("You can attach a persistent
  disk to a paid Render web service"). `render.yaml` therefore requests no disk.
- `run.sh` sources `.env` only for variables that are not already in the environment, so
  a platform-injected `PORT`/`DATA_DIR` is never overridden by a stale `.env`.
- The acceptance H4/H5 checks look for secret *values*, not the words "token"/"api_key",
  because `completion_tokens` and a form field name are not leaks.
