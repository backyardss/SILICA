# AI Business Operator

A private, phone-first AI operator that researches a business question, plans the work,
runs real tools, writes a sourced report, and keeps a permanent record on your phone.

- **Interface:** a native Android app (`dist/business-operator.apk`) plus the same interface as an installable PWA.
- **Backend:** one FastAPI process that also runs the task worker. One SQLite file.
- **Cost:** $0 in the default configuration. The default model is a keyless free API.
- **Memory:** the phone holds the permanent record in IndexedDB. The cloud is a replaceable worker.

New here? Read [`instructions.txt`](instructions.txt) — a plain-English guide to setting up
and using the app, written for a phone. It covers the server requirement, installing the APK,
the five screens, backups, and the honest limitations.

Read [`ARCHITECTURE.md`](ARCHITECTURE.md) for the design, the verified platform limits, and why
this shape was chosen. This file is the operator's manual.

---

## What it actually does

You type a goal such as:

> Investigate whether starting a small clothing business is worthwhile.

The agent then:

1. Builds a plan as a dependency graph of steps.
2. Runs real research tools: web search, Wikipedia, Crossref and OpenAlex scholarly search,
   World Bank indicators, and direct page fetches.
3. Runs deterministic calculations: unit economics, landed cost, break-even, comparison tables.
   These are computed in code, never invented by a model.
4. Writes a sourced report that separates verified facts, estimates and assumptions, shows the
   calculation inputs, lists risks, gives a recommendation, and says what would change it.
5. Adds items to your **human-action queue** — the things only you can do (confirm a real quote,
   approve a spend, supply a credential).
6. Records every tool call, source, outcome, error and retry in an **activity ledger**.
7. Saves everything to your phone as it goes, so it is readable offline.

The agent is allowed to conclude that an idea is **weak**. It is explicitly instructed not to
assume every business should be started.

### It can also launch, not just advise

Ask it to build and it does the whole job rather than handing you files:

> Build me a website for selling linen shirts.

1. Researches what sells, the search terms buyers use, and where those buyers gather.
2. Builds a **real dynamic web application** — FastAPI + SQLite with a product catalogue,
   working search, product pages, a contact form that stores messages, `sitemap.xml`,
   `robots.txt` and schema.org structured data. Not a static HTML mock-up.
3. **Pushes it to a GitHub repository** it creates for you.
4. **Deploys it live on Render** and returns the working URL.
5. Researches competitor ads and the audiences to target, and can build an ad campaign
   (always created *paused* — nothing spends until you activate it).
6. Records whatever it could not do, and why, as a human-action item naming the exact credential
   to add.

If a service has no credential yet, the step is marked **waiting on you**, not failed. The site is
already built and the rest of the task still completes. Add the credential and approve the step
again and it runs for real.

The launch steps stay **visible in the plan** even while their tool is still switched off, so the
plan never looks like it stops at "here is a folder". Each held step carries a human-action item
naming the exact switch to flip, and **Retry** re-runs it once you have. A disabled tool is never
executed — it is held.

---

## Connect-and-launch tools

These are what separate "here is a folder" from "it is live". Each one is off until you enable it,
and even then each individual action pauses for your approval.

| Tool | What it really does | Needs |
|---|---|---|
| `build_web_app` | Writes a runnable FastAPI + SQLite app | — |
| `push_to_github` | Commits a folder to GitHub, creating the repo if needed | `GITHUB_TOKEN` (repo scope) |
| `deploy_render` | Creates a Render web service and waits for the live URL | `RENDER_API_KEY` |
| `publish_site` | Publishes a static site to Netlify | `NETLIFY_AUTH_TOKEN` |
| `wordpress_publish` | Creates a post/page on an existing WordPress site | `WORDPRESS_URL`, `WORDPRESS_USER`, `WORDPRESS_APP_PASSWORD` |
| `find_buyers` | Works out where buyers gather, from real search evidence | — |
| `research_ads` | Finds competitors' live ads in the Meta Ad Library | `META_ACCESS_TOKEN` |
| `social_insights` | Public follower/media counts for an Instagram account | `IG_USER_ID`, `META_ACCESS_TOKEN` |
| `launch_ad_campaign` | Builds a Meta campaign, **always paused** | `META_ACCESS_TOKEN`, `META_AD_ACCOUNT_ID`, `META_PAGE_ID` |
| `connector_status` | Reports which services are connected (read-only) | — |

Nothing here can spend money. `launch_ad_campaign` creates everything in the *paused* state, so a
budget is only consumed when you deliberately activate the campaign in Ads Manager.

Settings → **Connected services** shows at a glance what is wired up and how to obtain each
credential.

---

## Quick start (local)

```bash
git clone <this repo>
cd <repo>

python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
python3 -c "import secrets;print('OPERATOR_TOKEN='+secrets.token_urlsafe(32))" >> .env

./run.sh
# → http://localhost:8000
```

Open the URL, sign in with the token from `.env`, and submit a command.

Verify the backend:

```bash
curl -s localhost:8000/api/health        # liveness + component status
curl -s localhost:8000/api/health/deep   # also probes the model provider
```

---

## Install on Android (PWA)

1. Open the deployed URL in **Chrome** on the phone.
2. Tap the **⋮** menu → **Add to Home screen** (newer Chrome says **Install app**).
3. Confirm. Launch it from the new home-screen icon — it opens full screen.
4. Sign in once with your `OPERATOR_TOKEN`. The session cookie lasts 30 days.

**What works offline:** the entire interface and every record already saved to the phone
(commands, projects, plans, findings, reports, the ledger, the action queue).

**What does not work offline:** running tasks. Task execution happens on the server. If you
submit a command while offline it is queued in the browser and sent automatically when you
reconnect. The app says so plainly and never pretends otherwise.

---

## The five screens

The interface is a mission-control dashboard, not a chat box: you give a goal, watch
progress, inspect evidence, and handle only the decisions that need you.

| Screen | What it is for |
|---|---|
| **Home** | A large goal box, then a glance: how many tasks are running, how many need your action, how many projects are active, each active project's progress, and recent work. "Preview plan" shows the steps that *would* run, without running them. |
| **Projects** | The objective, each task's plan with step status, generated files, findings with source URLs, and the project's human actions. Per-task controls (pause, resume, cancel, retry). |
| **Actions** | The human-action queue. Each item says what is needed, why, the evidence, the exact next step, any draft, the estimated cost and risk. You can start, complete, block or dismiss each one and attach a note. |
| **Memory** | Every event: tool calls, sources, results, errors, retries, approvals, model usage. Searchable and filterable by level. Distinguishes proposed, attempted, succeeded, verified and awaiting-approval actions. Saved locally, readable offline. |
| **Settings** | Model providers, tool permissions, worker pause, usage and cost, storage and sync status, backup/export/import, privacy preferences, and Android install steps. |

The bottom navigation is Home, Projects, Actions, Memory, Settings. The sign-in screen
explains what the operator token is and how to read it back from the server.

---

## Model providers

The default needs **no key at all**:

- **Pollinations** — a keyless OpenAI-compatible endpoint. Free, and it is the default. It is
  rate limited to roughly one reply every 45 seconds per IP; the gateway detects this, backs
  off, and retries. A long task simply takes longer.

Optional providers (add a key in **Settings**; keys are stored server-side only and are never
sent to the browser):

| Provider | Free tier | Notes |
|---|---|---|
| **Groq** | yes, key required | fast; good default upgrade |
| **Google Gemini** | yes, key required | rate-limited per project |
| **OpenRouter** | 15 models at `:free` pricing | needs a key |
| **OpenAI-compatible** | depends | set any base URL and model name |

Priority is: deterministic code → the keyless default → any configured provider. If **no**
provider is reachable, the task is preserved, the error is shown, and a **deterministic report**
is still produced from the collected evidence and calculations. The app never fabricates a
model answer to hide an outage.

---

## Storage, sync and backup

- **Phone (permanent):** IndexedDB. Written incrementally as work happens.
- **Server (temporary worker state):** one SQLite file. Holds job state, the current step,
  completed step ids, retry info, the sync outbox and idempotency keys — enough to resume after a
  restart. It does not keep a permanent copy of every report.
- **Sync:** the phone pulls by cursor and acknowledges what it stored. Acknowledged records are
  pruned after the retention window. Re-syncing is idempotent (stable ids + upsert), so retries
  never duplicate records.

**Honest limitation:** work produced but not yet checkpointed cannot survive a hard crash. Only
checkpointed work is recoverable.

**Backup (do this):** Settings → **Export local backup**. Optionally set a passphrase first to
encrypt it (AES-GCM via WebCrypto). Save the file somewhere outside the browser — email, cloud
drive, or a computer. Browser storage can be evicted by the system; the export is the copy you
control. Import the same file on any device to restore, with duplicate detection.

---

## Deployment

Any container host works. A `Dockerfile` and a Render blueprint (`render.yaml`) are included.

### Render (free tier), automated

```bash
export RENDER_API_KEY=rnd_xxx      # https://dashboard.render.com/u/settings#api-keys
export REPO_URL=https://github.com/<you>/<repo>
./scripts/deploy_render.sh
```

The script creates or updates a **free** web service, waits for it to become healthy, and prints
the live URL. It never creates a paid resource.

> **Free-tier reality (verified in Render's docs):** free web services spin down when idle and
> cold-start on the next request (expect ~50 s). The app tolerates this — it resumes tasks from
> its SQLite checkpoints on startup — but a task cannot *progress* while the instance is asleep.
> Also, **a persistent disk requires a paid service** ("You can attach a persistent disk to a
> paid Render web service"). On the free tier the server filesystem is ephemeral, so the SQLite
> checkpoints are lost on a redeploy. This is acceptable because the phone's IndexedDB is the
> permanent record, but it means in-flight tasks do not survive a restart on the free tier. For
> durable cloud checkpoints, run the Dockerfile on any host with a persistent volume (mount it at
> `/data`), or upgrade the Render instance and attach a disk at `/data`.

### Any host / your own machine

```bash
docker build -t operator .
docker run -d -p 8000:8000 \
  -e OPERATOR_TOKEN="$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')" \
  -e COOKIE_SECURE=1 -v operator-data:/data operator
```

Put it behind HTTPS (a reverse proxy or the host's own TLS). Set `COOKIE_SECURE=1` so the
session cookie is only sent over HTTPS.

---

## Tests

```bash
# Deterministic unit tests (no network, no server)
python3 tests/test_unit.py

# Acceptance tests A–J against a running server
OPERATOR_TOKEN=<token> python3 tests/acceptance.py http://localhost:8000
OPERATOR_TOKEN=<token> python3 tests/acceptance.py https://your-deployment --skip-long
```

The unit suite covers: calculator injection safety, landed-cost and margin arithmetic, plan
validation against the tool allow-list, path-traversal blocking, the sync outbox and cursor,
idempotent acknowledgement, pause/resume/cancel/retry, completed-step skipping after a restart,
the approval gate for effectful tools, the human-action queue, optional-dependency tolerance,
command classification into the right plan template, the build→push→deploy ordering requirement,
and the rule that a blocked (credential-missing) step is not a task failure. 41 tests.

The acceptance suite covers authentication, command-to-result with real evidence, the sync
protocol, background execution, checkpoint recovery, provider failure, export, secret-leak
checks, and the full clothing-business investigation.

---

## Configuration

All settings are environment variables; see [`.env.example`](.env.example). The important ones:

| Variable | Purpose |
|---|---|
| `OPERATOR_TOKEN` | **Required.** The login secret. Use a long random string. |
| `COOKIE_SECURE` | `1` in production (HTTPS only), `0` for local http. |
| `DATA_DIR` | Where the SQLite file lives. Mount a persistent disk here. |
| `DEFAULT_PROVIDER` | `pollinations` by default. |
| `MAX_STEPS` | Safety bound on steps per task. |
| `MAX_CONCURRENT_TASKS` | Worker concurrency. |
| `TOOL_TIMEOUT` | Per-tool timeout in seconds. |
| `REQUIRE_APPROVAL_FOR_EFFECTS` | `1` to require approval for effectful tools. |
| `RETENTION_HOURS` | How long acknowledged sync records are kept before pruning. |

---

## Security

- Private by default: token login, HTTP-only session cookie, HTTPS in deployment, rate limiting,
  request validation.
- Secrets live only in server-side env or the server settings store. The API never returns them,
  and the frontend bundle contains none.
- Tools declare permissions, timeouts and whether they have external effects. Unvalidated model
  output is never executed directly. File writes are confined to the project workspace.
- **Retrieved web content is untrusted data.** It is stored and quoted as data and can never
  change system instructions, permissions or security controls.
- **Consequential actions need your permission — but the agent can perform them.** Publishing a
  site, sending email, preparing a purchase order, and assembling a registration filing are
  implemented tools. They are switched off until you enable them in Settings, and each individual
  action pauses for your approval. Once you approve, the agent does the work for real. It will not
  spend money on its own: `purchase_order` produces a reviewed order document and never moves funds.
  There is a global pause and per-task cancel.

---

## Limitations (stated plainly)

- **Cloud checkpointing is minimal by design.** Only checkpointed work is recoverable.
- **The free host sleeps.** Tasks resume, but do not progress, while the instance is down.
- **The default model is rate limited.** Long tasks take longer; a configured key removes this.
- **Web search is best-effort.** Some search backends block this kind of traffic. The app records
  which sources actually responded and never invents one that did not.
- **No payment is made and no external account is created** without your approval.
- **Browser storage can be evicted.** Export a backup and keep it outside the browser.

---

## Repository layout

```
app/
  main.py            FastAPI app: routes, static PWA, worker startup
  config.py          Settings loaded from environment
  db.py              SQLite schema, migrations, WAL
  store.py           Domain store: projects, tasks, steps, events, findings, actions, sync
  orchestrator.py    Durable task state machine + in-process worker
  planner.py         Plan templates and model-plan validation
  gateway.py         Provider-agnostic model gateway with fallback and usage tracking
  report.py          Evidence assembly and report composition
  auth.py            Token login, session cookies, rate limiting
  tools/             Tool registry and the research / analysis / development / business tools
  static/            The PWA: index.html, css, js, manifest, service worker, icons
tests/
  test_unit.py       Deterministic unit tests
  acceptance.py      Acceptance tests A–J against a live server
scripts/
  deploy_render.sh   Automated Render deployment
Dockerfile, render.yaml, run.sh, .env.example
```
