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
| `GITHUB_TOKEN` | **empty** in-container; the git credential var is a sandbox JWT (`401`). Pushing needs an operator PAT for `repo` scope. | reads only; pushes are run by `scripts/push_to_repo.sh` with an operator token |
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
3. **Optional user-configured OpenAI-compatible providers** (Groq, Gemini OpenAI-compat, Cerebras,
   GitHub Models, Mistral, OpenRouter, OpenAI, or any base URL) via Settings; credentials stored
   **server-side only**.
4. **No** undocumented endpoints, no login bypass, no rate-limit evasion, no paid usage without
   explicit authorisation.

The gateway provides: provider abstraction, task-specific model selection, structured-output
validation, timeouts, bounded retries, rate-limit handling, fallback, availability checks, usage
tracking, backend-only credentials, and clear unavailability errors. **If no provider is
available, the task is preserved and the limitation is reported — never fabricated.**

Providers are ordered by the free-tier capability of their model (a 120B open model writes better
reports than a 20B keyless one). Only providers that can actually be called are in the pool: keyless,
or holding a key. **Task-tier routing** (`tier="strong"` by default, `tier="cheap"` for mechanical
calls) reorders the same pool so that extraction, formatting and classification prefer keyless
providers and do not spend a paid key, while planning and report writing use the strongest available
model. The set of providers is never changed by the tier — only the order they are tried in.

**Verified free, OpenAI-compatible options** (base URLs checked against official docs, 2026-11-13):
Cerebras (`https://api.cerebras.ai/v1`), Groq (`https://api.groq.com/openai/v1`), Mistral
(`https://api.mistral.ai/v1`), GitHub Models (`https://models.inference.ai.azure.com`, any GitHub
token with `models:read` — the app reuses `GITHUB_TOKEN` if present), Gemini OpenAI-compat, and
OpenRouter. Each is tried only when a key is present, so adding a key is the whole setup.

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
  With permission the agent performs the action for real. Money is one-directional by design: it can
  accept payment *in* (the operator's UPI details), and it never pays money *out* — `purchase_order`
  produces an order document for the operator to pay.
- Global pause + per-task cancel; export and delete workflows.

**Payment intake (UPI).** The operator stores one UPI ID in Settings, behind a password
(`app/payments.py`). It is the single setting that can misdirect money, so it is write-protected:
`POST /api/payments/setup` works once, and every later change goes through
`POST /api/payments/change`, which requires the current password even inside an authenticated
session. The password is stored only as a PBKDF2-HMAC-SHA256 hash with a random salt; the API
returns a masked ID (`an••••@okhdfcbank`) and never the full value. Read access needs no password,
because the agent must be able to *use* the ID. `build_web_app` reads it and embeds an order form
and a pay page into generated sites: the buyer places an order (recorded with a reference), then
pays via a `upi://pay?pa=…&am=…` deep link or a locally generated SVG QR (segno — no third party
sees the UPI ID). The generated site never touches funds; it records the order and the buyer's own
"I have paid" claim. Nothing in the app can move money *out*.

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

### 2.10 Self-healing: verify and repair generated artifacts

Writing generated files is not the same as producing working ones. A model can emit Python that
does not parse, an order flow that trusts a buyer-supplied price, or a handler that crashes on
malformed input. The app therefore treats "the build tool returned ok" as a claim, not a fact.

**What runs.** `app/verify.py` executes the generated FastAPI app in-process with `TestClient` and
drives real requests. The checks are grouped and cover the whole surface, not one happy path:
structure (every required file present, non-empty, `products.json` valid with numeric prices),
syntax and import, core (home and health render, a product is orderable), pages (product page,
unknown-product 404, search, contact form saves and validates), orders (price not
buyer-controllable, references unique, unknown product rejected, malformed and empty input do not
500), SEO (`sitemap.xml` well formed, `robots.txt` present), and payments (pay page renders,
unknown reference 404). Each is a named check with a pass/fail and a short reason.

**How it repairs.** Repairs climb a ladder and stop as soon as one works:

1. **Surgical rules** — deterministic, keyed to an exact failure: re-quote a broken string literal,
   price from the catalogue instead of the request, reject an unknown product, restore a missing or
   empty template file, rebuild a corrupt `products.json` from the seeded database.
2. **Regenerate** — a storefront is a template instance, so one corrupted beyond a surgical fix is
   re-rendered from the canonical templates in `tools/webapp.py`. The values come from the artifact's
   own provenance file (`.silica/spec.json`, written at build time) or read back from its files, so
   regeneration cannot invent a price or drop a product. If the catalogue cannot be recovered at all,
   regeneration refuses rather than wiping the site.
3. **Model-assisted** — for a fault no rule recognises and regeneration does not clear, the model is
   asked for a minimal patch. It returns a JSON map of files to new contents; each file is validated
   before it is written (Python must parse, JSON must parse, the path must stay inside the artifact)
   and a patch that does not clear its check is not kept.

**Where it hooks in.** `Tool` declares an `artifact_kind` and returns the artifact's root. After any
such step succeeds, the orchestrator runs verify-and-repair before the step can count as done. If it
cannot be verified, the step is marked failed, its dependents (push, deploy) are held, and a
human-action item records exactly what did not pass. `verify_artifact` is also a tool in its own
right, and a required step in the `web_build` plan between build and push.

**Fix intervals.** `app/watchdog.py` re-verifies artifacts on a timer (`WATCHDOG_INTERVAL`, default
300s) so a regression introduced after a clean build is caught by the app. It fingerprints each
artifact and skips unchanged healthy ones, repairs what it can through the same ladder (including
model escalation), records every outcome in the ledger, and queues one action per failing site.
Status is at `GET /api/watchdog`; `POST /api/watchdog/run` sweeps immediately. The Settings screen
shows the state and offers a manual run.

**Measured result.** Against a matrix of fourteen injected faults (buyer-controlled price,
un-rejected unknown product, broken health, crashing home page, deleted template, emptied or corrupt
`products.json`, removed route, lost form validation, non-unique order references, deleted
`render.yaml`, non-404 pay page, corrupted `main.py`, non-numeric price), the app **caught 14/14 and
repaired 14/14 with no human and no model**. The model rung is exercised separately with a stub
gateway, and its patch validator is unit-tested against path traversal, disallowed paths, invalid
Python, invalid JSON, and no-op patches — all rejected.

### 2.11 Self-repair: diagnosing and fixing a failed step

The artifact loop fixes generated code. A second ladder in `app/recovery.py` handles the other half
of "don't just park failures on the operator": a step that failed for a reason that is not the
artifact. Left alone, the orchestrator used to retry blindly twice and give up. It now classifies
the failure and acts on the cheapest fix:

| Category | What it means | What the app does |
|---|---|---|
| `transient` | timeout, 429, 502/503/504, connection reset, "try again" | waits a bounded backoff and retries the same call once |
| `bad-args` | the tool rejected its arguments (schema, required, malformed) | asks the model for corrected arguments, validates them against the tool's own schema, and re-runs |
| `unknown-tool` | the plan named a tool that is not in the registry | asks the model to re-point the step at a real tool, validated against the registry |
| `tool-error` | the tool raised | asks the model for corrected arguments or a different tool |

The model never runs a tool. It proposes a `(tool, args)` pair; the orchestrator validates the tool
name against the registry and the arguments against that tool's schema, then substitutes them onto
the step and re-runs it for real. Repairs are bounded by `MAX_STEP_REPAIRS` (default 2). Only when
every repair fails does the step end up failed — and the human-action item then carries the
diagnosis and a log of exactly what was tried, rather than a bare "it failed". A missing credential
is not fought at all: it stays a `blocked` wait, because the tool has already queued the action that
names what to provide.

### 2.12 Adaptive execution: the running brief and the reactive loop

A plan-then-execute agent commits to a plan written before any evidence existed, and forgets what it
learned between steps. Two components close that gap, both off the critical path so the cheap
deterministic run stays the default.

**The running brief** (`app/brief.py`) compiles the durable record — goal, plan progress, distinct
sources with the claim each supports, the numbers the `calc`/`business_model` tools actually computed,
failed and blocked steps, and the open human actions — into one small, hard-capped block. It is
context, not a transcript: `MAX_SOURCES`/`MAX_COMPUTED`/`MAX_BRIEF_CHARS` bound its size, because it
is prepended to a model call. It is deterministic and side-effect free.

**The reactive loop** (`app/reactive.py`) gives the model one bounded decision after each real
result, with the brief as context:

| Decision | Effect |
|---|---|
| `continue` | the remaining plan still fits; run the next eligible step |
| `insert` | add up to 3 new steps now (e.g. chase a source that just surfaced) |
| `revise` | replace the *un-run* plan with a better one |
| `stop` | the goal is met, or more work would not change the answer — skip the rest and finish |

Safety properties, which are why this is a separate, testable module:

- **The model never runs a tool.** It returns a decision; every proposed step is validated against
  the registry and that tool's own argument schema before anything is written — exactly as the planner
  does. An invalid proposal is dropped, not executed.
- **Effects are not granted here.** An inserted or revised step using an effectful tool still hits the
  same approval gate, because approval is enforced at execution time in the orchestrator.
- **It cannot run away.** Bounded by the task's step budget *and* by `MAX_REACT_STEPS`; a repeated
  proposal is deduplicated by `(tool, args)` so the plan cannot grow on every reaction.
- **It cannot break a task.** Any failure in the loop (unreachable provider, bad JSON) leaves the
  original plan to run and records a `task.react` event — it is advisory, never load-bearing.
- **Off by default** (`REACTIVE=0`); toggled in Settings and persisted.

Every decision and its reason is written to the ledger as a `task.react` event, so the phone can show
*why* the plan changed. Live-verified: a stub model returning `insert` produced exactly one added
step followed by deduped no-ops, and the task completed.

### 2.13 Remaining external dependencies

- A host account (Render/HF/Fly) **or** any always-on machine, for permanent deployment.
- Optional: a model provider key for higher quality/limits (the app works without one).
- Optional: an OpenAlex free key to raise the shared search budget.
- No payment method is required for the default configuration.

### 2.12 First implementation milestone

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
