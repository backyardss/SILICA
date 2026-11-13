# ARCHITECTURE — Autonomous AI Business Operator

Status: Phase 0 complete. Architecture selected from direct inspection of this environment and
current official documentation (retrieved 2026-11-13).

---

## 1. Phase 0 findings (what inspection actually established)

### 1.1 Development environment (verified by command)

| Item | Result |
|---|---|
| OS | Debian GNU/Linux 13 (trixie), x86_64, 4 vCPU, 15 GiB RAM, 25 GB free on `/workspace` |
| Python | 3.13.15 (`/usr/local/bin/python3`), `pip`, `uv` present |
| Node | v24.22.1, npm 11.21.0 |
| Other tools | `git`, `curl`, `jq`, `docker` (daemon not started), `chromium` |
| Absent | `sqlite3` CLI (Python `sqlite3` module is present), `psql`, `redis-server`, `nginx` |
| Network | Egress to GitHub, PyPI, npm, Cloudflare, Render all reachable (HTTP 200/301) |
| Public ingress | `RUNTIME_URL=https://uftpisdmwvexcdkw.prod-runtime.all-hands.dev`; two work hosts proxy **ports 12000 and 12001** over HTTPS |

**Verified:** a plain HTTP server bound to `0.0.0.0:12001` is reachable over HTTPS from the
public internet at `https://work-2-…prod-runtime.all-hands.dev/` for both `GET` and `POST`
with JSON bodies and CORS. This lets the phone reach a real backend during development.

### 1.2 Credentials actually available (verified)

| Credential | Status | Usable for |
|---|---|---|
| `GITHUB_TOKEN` | present, **read-only** (`x-oauth-scopes:` empty; repo create → 403; identity `anhsul-web`) | reading public repos, GitHub API reads only |
| `OPENHANDS_API_KEY` | present | OpenHands cloud API; **not** for this app's runtime |
| OpenHands managed LLM proxy | present (`llm-proxy.app.all-hands.dev`, profile key encrypted, requires `X-Session-API-Key`) | **development only** — it is OpenHands' own proxy and is not part of the delivered app |

No hosting-provider tokens (Cloudflare, Render, Vercel, Fly, Supabase) are present. No payment
method is assumed. Therefore **deployment to a third-party host cannot be fully automated**;
that is one of the few genuinely manual steps (Section 9).

### 1.3 Free model providers (researched from official docs / live probes)

| Provider | Key needed? | Free reality (verified) | Verdict |
|---|---|---|---|
| **Pollinations** (`text.pollinations.ai/openai`) | **No** | OpenAI-compatible; live test returned HTTP 200 with a real completion; anonymous tier | **Primary default** |
| Google Gemini API | Yes | Free tier exists but rate-limited per project; requires account + key | Optional provider |
| Groq API | Yes | Free tier exists; requires account + key | Optional provider |
| Cloudflare Workers AI | Yes (account) | 10,000 Neurons/day free; several strong models require paid plan | Optional provider |
| OpenRouter `:free` models | Yes | 15 models at `prompt: 0` pricing (verified via public models API); requires key | Optional provider |
| GitHub Models (`models.github.ai`) | n/a | **Not usable here** — DNS resolves to `140.82.113.21` (github.com) and returns a canned `OK`; not a real inference endpoint | Rejected |
| OpenHands managed proxy | Yes (dev) | Works only inside this dev container | Dev-only |
| Local/browser model | — | 15 GiB RAM but phone inference of a useful model is impractical; browser models (WebLLM) need large downloads and battery | Rejected for v1 (documented) |

### 1.4 Keyless research sources (live-tested)

| Source | Result |
|---|---|
| Wikipedia REST + Action API | 200, real data — works |
| Crossref API | 200, real scholarly works — works |
| OpenAlex API | 200, real scholarly works (shared free budget; optional free key raises it) — works |
| World Bank API | 200, real economic indicators — works |
| `ddgs` (DuckDuckGo/Bing/Google metasearch, keyless) | Partial — `bing`/`google`/`yahoo` backends returned results; `brave`/`mojeek` blocked from this IP |
| Direct page fetch (`httpx`) | Works for normal sites (respects `robots.txt` + rate limits) |
| Google Books API | 429 quota-exceeded (shared IP) — not relied on |

### 1.5 Hosting limits (from official docs, retrieved 2026-11-13)

| Platform | Free limits (as documented) | Fit |
|---|---|---|
| **Cloudflare Workers** | 100,000 req/day, **10 ms CPU/request**, 128 MB, cron 10 ms CPU | 10 ms CPU cannot run an agent loop; would need Durable Objects/Queues → complexity |
| **Cloudflare Pages** | 500 builds/month, 20,000 files, functions count toward Workers quota | Good for static PWA only |
| **Cloudflare D1** | 5 GB/account, 500 MB/DB, 50 queries/invocation (free) | Durable checkpoint store (optional) |
| **Render free** | Free web services exist; **spin down on idle**, cold start on next request; free Postgres/Key-Value | Viable backend host; must tolerate sleep |
| **Hugging Face Spaces** | Free CPU Spaces; public by default; sleep on inactivity | Viable, but public-by-default is a privacy concern |
| **Any VPS / home machine** | n/a | Viable; full control |

**Conclusion:** A 10 ms-CPU serverless function cannot run a multi-step agent. The honest design is
a **single long-lived application process** (FastAPI + SQLite + in-process worker) that is
deployed to a container host, tolerates idle spin-down by resuming from durable checkpoints, and
never pretends to be unlimited background compute.

---

## 2. Chosen architecture (simplest viable)

**One coherent application.** No microservices, no external queue, no second database, no
multi-agent hierarchy. A single Python process serves the API, serves the PWA, and runs the
task worker. State that must survive a restart lives in one SQLite file.

```
                    ┌──────────────────────────────────────────────┐
   Android phone    │            ONE FastAPI PROCESS               │
   ┌───────────┐    │  ┌────────────┐   ┌───────────────────────┐  │
   │  PWA      │    │  │  REST API  │   │  Orchestrator/Worker  │  │
   │ (install- │HTTPS│  │  (auth,    │──▶│  asyncio task loop    │  │
   │  able)    │────┼─▶│  projects, │   │  step machine,        │  │
   │           │    │  │  tasks,    │   │  retries, checkpoints │  │
   │ IndexedDB │    │  │  sync)     │   └──────────┬────────────┘  │
   │ = permanent│   │  └─────┬──────┘              │               │
   │ local      │   │        │              ┌──────▼──────────┐   │
   │ memory    │    │  ┌─────▼──────────┐   │  Tool Registry  │   │
   └───────────┘    │  │ SQLite (WAL)   │   │  research/calc/ │   │
        ▲           │  │ durable cloud  │   │  dev/business   │   │
        │           │  │ checkpoints    │   └──────┬──────────┘   │
        └───────────┤  └────────────────┘          │              │
        sync pull   │                       ┌──────▼──────────┐   │
                    │                       │ Model Gateway   │   │
                    │                       │ Pollinations +  │   │
                    │                       │ OpenAI-compat   │   │
                    │                       └─────────────────┘   │
                    └──────────────────────────────────────────────┘
```

### 2.1 Component diagram (text)

- **PWA (frontend)** — installable, offline-capable, holds permanent memory in IndexedDB.
- **REST API (backend)** — authentication, projects, tasks, sync, settings, health.
- **Orchestrator/Worker** — durable task state machine executed by an in-process asyncio worker.
- **Tool Registry** — declarative tools with schemas, permissions, timeouts, effect flags.
- **Model Gateway** — provider-agnostic LLM interface with fallback, retries, usage tracking.
- **SQLite store** — the *only* durable cloud state: job checkpoints, sync outbox, minimal records.

### 2.2 Frontend and backend technologies

- **Backend:** Python 3.13 + **FastAPI** + **uvicorn**. Why FastAPI: specified as default, mature,
  async-native (needed for the worker loop and concurrent HTTP calls), tiny footprint.
- **Database:** **SQLite** in WAL mode via the stdlib `sqlite3` module (async-wrapped). Why: zero
  external infrastructure, single file, transactional, survives restarts, trivially backed up.
  Migration to Postgres is possible later without changing the app shape (repository layer).
- **Frontend:** **vanilla JS + IndexedDB + a service worker**, no build step. Why: a build toolchain
  is maintenance the user asked to minimise; the required UI is achievable without one; the app
  stays readable and portable, and there is nothing to recompile after a change.

### 2.3 Task execution design

- Durable state machine: `queued → planning → running → (waiting_approval | waiting_external |
  paused) → completed | failed | cancelled`.
- A plan is an ordered DAG of **steps**; each step names a tool, validated arguments, optional
  `depends_on`, and completion criteria.
- The worker selects the next eligible step (dependencies satisfied, not done), validates
  permissions and arguments, executes with a timeout, records the result, and **checkpoints after
  every step**.
- Bounded retries with backoff; idempotency key per step; duplicate-execution prevention; pause,
  resume, cancel; prioritisation.
- Long-running work never sits inside one HTTP request — the API returns a `task_id` immediately.
- On process start the worker **resumes** any task in `planning`/`running` from its latest checkpoint.

#### 2.3.1 Step outcomes: `blocked` is not `failed`

A tool that needs a credential it does not have returns `missing_credential` in its output. The
orchestrator marks that step **`blocked`**, not `failed`, and the tool has already written a
human-action item naming the exact variable to add. This distinction is load-bearing:

- `required_step_failed()` ignores blocked steps, so a missing credential does not fail the task.
- `all_steps_terminal()` counts blocked as terminal, so the task still finishes.
- A dependent step may proceed past a blocked dependency: it hits the same gate and queues the
  same (deduplicated) action rather than the whole chain stalling on the first gap.
- The task summary reads `N/M steps completed, K waiting on you`, and the UI renders a
  **waiting on you** chip on the step.

The effect is that a launch chain completes as far as it can, holds the rest, and tells the
operator precisely what to unblock — instead of presenting a credential gap as an error.

#### 2.3.2 Connect-and-launch planning (`web_build`)

A command that asks to build something web-facing is classified (`classify_command`) into the
`web_build` kind and planned from a **fixed template**, not by the model:

```
research → find_buyers → research_ads → connector_status
        → build_web_app → push_to_github → deploy_render → report
```

The template is mandatory for this kind because the ordering is a correctness requirement, not a
preference: a service cannot deploy before its repository exists. A model that reorders or drops
`build → push → deploy` would produce a plan that cannot work, so it is not consulted. The launch
steps are marked `optional`, so a missing credential holds them without failing the task.

`{{SLUG}}` in a step's arguments is substituted from the project name at execution time, giving the
generated repository and service a stable identifier.

### 2.4 Storage and synchronization design

- **Phone = permanent memory.** IndexedDB stores commands, projects, tasks, plans, findings,
  sources, events, decisions, human actions, usage, reports, file metadata, sync status, settings.
  Written incrementally, never only at the end.
- **Cloud = replaceable worker + minimal durable checkpoints.** SQLite holds job id, state, current
  step, completed step ids, retry info, intermediate results needed to resume, the sync outbox,
  and idempotency keys. It does **not** keep a permanent duplicate of every report.
- **Sync protocol:** (1) phone submits command → task id; (2) backend durably records the job;
  (3) worker executes; (4) results/checkpoints recorded as it goes; (5) results stay until
  acknowledged; (6) phone pulls by cursor and writes to IndexedDB; (7) acknowledged results are
  pruned per retention policy; (8) retries never duplicate records (stable IDs + upsert);
  (9) worker restart resumes from the last valid checkpoint.
- **Honest limitation:** results produced but *not yet checkpointed* cannot be recovered after a
  hard crash. Only checkpointed work is recoverable.
- **Backup:** versioned JSON export from IndexedDB; import/restore with duplicate detection;
  optional passphrase encryption (AES-GCM via WebCrypto) with documented recovery. A backup is
  only claimed after it is written and re-read.

### 2.5 Model-provider strategy

1. **Deterministic code** for all arithmetic, validation, formatting, and the financial model.
2. **Keyless free API — Pollinations** as the default provider (zero configuration).
3. **Optional user-configured OpenAI-compatible providers** (Groq, Gemini OpenAI-compat, OpenRouter,
   OpenAI, or any base URL) via Settings; credentials stored **server-side only**.
4. **No** undocumented endpoints, no login bypass, no rate-limit evasion, no paid usage without
   explicit authorisation.

The gateway provides: provider abstraction, task-specific model selection, structured-output
validation, timeouts, bounded retries, rate-limit handling, fallback, availability checks, usage
tracking, backend-only credentials, and clear unavailability errors. **If no provider is
available, the task is preserved and the limitation is reported — never fabricated.**

### 2.6 Security boundaries

- Private by default: token/password auth (`OPERATOR_TOKEN`), signed HTTP-only session cookie,
  HTTPS in deployment, rate limiting, request validation.
- Secrets only in backend env / server-side settings store; never in the frontend bundle, logs, or
  generated sites. The API returns masked secret values only.
- Tools run through the registry with declared permissions and timeouts; unvalidated model output is
  never executed directly.
- **Retrieved web pages, documents and tool outputs are untrusted data** and are stored/quoted as
  data — they never change system instructions, permissions, or security controls.
- Consequential external actions (spend money, purchase, sign, send, publish, delete, change
  security, legal/financial commitments) run only with explicit human permission: the tool is off
  until enabled in Settings, and each action pauses for approval showing exactly what it will do.
  With permission the agent performs the action for real. It never moves money — `purchase_order`
  produces an order document for the operator to pay.
- Global pause + per-task cancel; export and delete workflows.

### 2.7 Hosting choices and documented limitations

Primary target: **any container host** (Dockerfile provided) — Render free tier, Fly.io, Koyeb,
Hugging Face Spaces, or a home machine/VPS.

- **Render free** spins a service down when idle: the first request after idle incurs a cold start.
  The design tolerates this (durable checkpoints + resume-on-start), but a task cannot *progress*
  while the instance is asleep. Stated plainly in the UI. Also verified in Render's docs:
  **persistent disks require a paid service**, so on the free tier the server filesystem is
  ephemeral and the SQLite file does not survive a redeploy. That is acceptable because the phone
  holds the permanent record; the Dockerfile on any host with a volume gives durable checkpoints.
- **HF Spaces** are public by default; if used, set the app token and keep the Space private.
- **Cloudflare Workers** is rejected for the backend (10 ms CPU/request) and is only relevant as a
  static PWA host.
- During development the app runs in this environment and is reachable from the phone through the
  work-host HTTPS proxy (ports 12000/12001). That proxy is part of the dev container and is **not**
  the permanent deployment.

### 2.8 Estimated costs

| Item | Cost |
|---|---|
| Backend host (Render free / HF free / own machine) | $0 |
| SQLite storage | $0 (bundled) |
| Default model (Pollinations keyless) | $0 |
| Keyless research APIs | $0 |
| Optional paid model APIs | $0 unless the user enables them |
| **Total** | **$0** for the default configuration |

### 2.9 Remaining external dependencies

- A host account (Render/HF/Fly) **or** any always-on machine, for permanent deployment.
- Optional: a model provider key for higher quality/limits (the app works without one).
- Optional: an OpenAlex free key to raise the shared search budget.
- No payment method is required for the default configuration.

### 2.10 First implementation milestone

**Milestone 1 — minimum complete product:** a phone-accessible PWA that accepts a command, runs a
real multi-step task through the orchestrator with a real tool and a real model call, records the
activity ledger, saves results to IndexedDB, and shows a human-action checklist. Then Milestones
2–6 (recovery/sync, gateway/research, business analysis, deployment/security, extensions).

---

## 3. Deployment steps

1. `cp .env.example .env` and set `OPERATOR_TOKEN` (a long random string) and optionally provider keys.
2. `pip install -r requirements.txt`
3. `python -m app.main` (or `./run.sh`) — serves API + PWA on `PORT` (default 8000).
4. Container hosts: build with the provided `Dockerfile`; `render.yaml` is included for Render.
5. Open the deployed URL on the phone → "Add to Home screen" → enter the operator token once.
6. Health check: `GET /api/health` returns component status; `GET /api/health/deep` checks the model
   provider and database.
