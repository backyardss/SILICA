# Deployment

This app is one container: it serves the API, the PWA and the task worker. It has no
external database and no paid dependency required. You can deploy it to any host that
runs a container and gives you a public HTTPS URL.

---

## 0. What you need first

| Requirement | Why | Cost |
|---|---|---|
| A host that runs a Docker container | Runs the API + worker | Free tiers exist (Render, Fly.io, Koyeb) |
| A public HTTPS URL | PWA install + secure cookie | Provided by the host |
| An `OPERATOR_TOKEN` | Your login secret | Free — generate one |
| A model provider key | Optional. The default is keyless | Free |

Nothing here needs a payment method. Do not add a paid resource without deciding to.

---

## 1. Run it locally (do this first)

```bash
cd /workspace/project
cp .env.example .env
python3 -c "import secrets;print('OPERATOR_TOKEN='+secrets.token_urlsafe(32))" >> .env
./run.sh                      # http://localhost:8000
```

Open the URL, sign in with the token from `.env`, submit a command, watch it run.
This proves the whole pipeline works before you involve a host.

---

## 2. Deploy to Render (free tier)

### Option A — one script

```bash
export RENDER_API_KEY=rnd_xxx     # https://dashboard.render.com/u/settings#api-keys
export REPO_URL=https://github.com/<you>/<repo>
./scripts/deploy_render.sh
```

The script creates a **free** web service from `render.yaml`, waits for the health check,
and prints the live URL. It never creates a paid resource.

### Option B — Blueprint in the dashboard

1. Push this repo to GitHub.
2. Render dashboard → **New** → **Blueprint** → pick the repo.
3. Render reads `render.yaml`, creates the service and generates `OPERATOR_TOKEN`.
4. Open the service → **Environment** → copy the generated `OPERATOR_TOKEN`.

### Verified free-tier limits (from Render's docs)

- Free web services **spin down when idle** and cold-start on the next request (~50 s).
  The app resumes tasks from its SQLite checkpoints on startup, but a task cannot
  *progress* while the instance is asleep. The UI says this plainly.
- **Persistent disks require a paid service** ("You can attach a persistent disk to a
  paid Render web service"). `render.yaml` therefore requests no disk. On the free tier
  the server filesystem is ephemeral, so the SQLite checkpoints are lost on a redeploy.
  This is acceptable: the phone's IndexedDB is the permanent record. For durable cloud
  checkpoints, deploy the Dockerfile on a host with a persistent volume mounted at
  `/data`, or upgrade the Render instance and add a disk at `/data`.

---

## 3. Deploy anywhere else

```bash
docker build -t operator .
docker run -d --name operator -p 8000:8000 \
  -e OPERATOR_TOKEN="$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')" \
  -e COOKIE_SECURE=1 \
  -e DATA_DIR=/data \
  -v operator-data:/data \
  operator
```

Put it behind HTTPS. Set `COOKIE_SECURE=1` so the session cookie is only sent over TLS.
The volume at `/data` keeps the SQLite file (and therefore in-flight checkpoints) across
restarts — this is the difference from the Render free tier.

---

## 4. Configure models (optional)

The app works with **no model key**: the default provider is keyless Pollinations, and if
no provider is reachable the report is still produced deterministically from real evidence
and calculations. To add a provider, set one of these in the host's environment (server-side
only — never in the frontend):

| Variable | Provider | Notes |
|---|---|---|
| `GROQ_API_KEY` | Groq | Free tier, fast |
| `GEMINI_API_KEY` | Google Gemini | Free tier |
| `OPENROUTER_API_KEY` | OpenRouter | Free models available |
| `OPENAI_API_KEY` | OpenAI | Paid — only if you choose |
| `OPENALEX_API_KEY` | OpenAlex | Free, raises research rate limits |

Set `DEFAULT_PROVIDER` to pick the default. The gateway falls back automatically and
records which provider answered each call.

---

## 5. Install on Android

1. Open the deployed URL in **Chrome**.
2. Sign in with your `OPERATOR_TOKEN`.
3. Chrome menu (**⋮**) → **Add to Home screen** → **Install**.
4. Launch it from the icon. It opens full-screen, and saved records are readable offline.

---

## 6. Verify the deployment

```bash
curl https://your-app/api/health          # {"ok":true,...}
curl https://your-app/api/health/deep     # provider + db + worker detail

OPERATOR_TOKEN=<token> python3 tests/acceptance.py https://your-app --skip-long
```

The acceptance suite checks authentication, the command-to-result path, sync, export and
the business investigation against the real deployment.

---

## 7. Update and roll back

- **Render:** push to the branch Render watches (`autoDeploy: true`) or click **Manual
  Deploy**. Rollback is **Deploys → Rollback** in the dashboard.
- **Docker:** rebuild and restart the container; the `/data` volume survives.
- **Health after a deploy:** `curl .../api/health/deep` and check the phone app's
  Settings → storage/sync status.

---

## 8. Remaining manual steps (only these need you)

1. **Create the GitHub repo and push.** The token available in the build environment is
   read-only for the GitHub API (no `repo` scope), so repo creation cannot be automated
   here. Run:
   ```bash
   export GITHUB_TOKEN=<token with repo scope>
   ./scripts/push_to_github.sh ai-business-operator
   ```
2. **Create the Render service** (dashboard or `scripts/deploy_render.sh` with a
   `RENDER_API_KEY`). Read the generated `OPERATOR_TOKEN`.
3. **Add a model key (optional).** Skip it and the app still works keyless.
4. **Install the PWA on your phone** (section 5).

Everything else — dependency install, migrations, health checks, the worker, the report
pipeline — is automated.
