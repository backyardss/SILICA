# AGENTS.md

Repository notes for future agents working on the AI Business Operator.

## What this project is

A phone-first PWA plus a single FastAPI process that also runs the task worker.
The phone (IndexedDB) is the permanent record; the server (SQLite) holds
checkpoints and the sync outbox. See `ARCHITECTURE.md` for the design and the
verified platform limits, and `README.md` for the operator manual.

## Run and test

```bash
cp .env.example .env                 # then set OPERATOR_TOKEN
python3 -m pip install -r requirements-dev.txt   # app deps + pytest

./serve.sh                           # supervised: reinstalls deps, restarts on crash
./run.sh                             # single-shot start, no supervision (containers/CI)

python3 tests/test_unit.py           # 21 deterministic tests, no network
python3 -m pytest tests/ -q          # full suite: 132 tests, ~40s
OPERATOR_TOKEN=<token> python3 tests/acceptance.py http://localhost:8000   # A-J
```

`pytest` and `pytest-asyncio` are in `requirements-dev.txt`, not `requirements.txt`,
so the deployed image stays lean. Install the dev file before running tests.

Use `python3 -u` for the acceptance script: it prints progress and output is
otherwise block-buffered when redirected to a file.

## Layout

- `app/main.py` — FastAPI routes, static PWA, worker startup. `python -m app.main` works.
- `app/store.py` — all domain reads/writes: projects, tasks, steps, events, findings,
  human actions, sync outbox.
- `app/orchestrator.py` — the durable state machine and in-process worker.
- `app/planner.py` — plan templates; model plans are validated against the tool allow-list.
- `app/gateway.py` — provider-agnostic model gateway (fallback, cooldowns, usage tracking,
  task-tier ordering).
- `app/brief.py` — compiles the durable record into a bounded "running brief" for model context.
- `app/reactive.py` — bounded after-each-step decision (continue / insert / revise / stop).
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
  `planner._validate_plan` must keep this flag: a model plan that omits `optional` on
  evidence steps still gets it from `OPTIONAL_BY_DEFAULT`, otherwise one bad URL fails
  the whole task.
- **Dependencies are indices into the plan the model produced.** `_validate_plan` drops
  invalid steps in a first pass, then translates `depends_on` through a raw-to-compacted
  index map and keeps only dependencies that are strictly earlier. Translating against
  the compacted index instead lets a step depend on itself, which makes it permanently
  ineligible. `store.create_steps` refuses a self-dependency as a second line of defence,
  and the worker's stall guard fails a task that cannot make progress rather than looping.
- **A URL argument is validated at plan time.** `fetch_page.url` carries
  `"format": "uri"` and `Tool.validate_args` enforces the http(s) prefix, so a
  model-invented non-URL is dropped during planning instead of failing at run time.
- **Migrations are additive.** `SCHEMA_VERSION` bumps go with an entry in
  `Database._migrate_additive` that adds columns with `ALTER TABLE ... ADD COLUMN`.
  Never drop a column or table that holds user data.
- **Secrets stay server-side.** Provider keys live in env or the server settings store.
  The API returns masked values; the frontend bundle contains none.
- **A generated artifact is verified by running it, never by trusting the build tool.**
  Tools that write something runnable declare `artifact_kind` and return its root from
  `artifact_root`. After such a step succeeds, `orchestrator._verify_artifact` runs
  `app/verify.py` against it and repairs recognised faults before the step counts as done.
  Build tools must therefore leave `verified=False` in their `ToolResult` — the orchestrator
  sets it from the actual run. If verification cannot pass, the step is failed and its
  dependents (push, deploy) are held; never let an unverified artifact be reported as done.
- **Self-healing has two triggers, not one.** The orchestrator verifies right after a build;
  `app/watchdog.py` re-verifies on a timer (`WATCHDOG_INTERVAL`) so a regression after a
  clean build is caught. The watchdog fingerprints artifacts and skips unchanged healthy
  ones, and `store.add_human_action` dedupes by title, so a persistent failure yields one
  action rather than one per tick.
- **Repairs climb a ladder; never skip a rung.** `app/verify.py` tries surgical rules first
  (exact, keyed to a known fault), then regeneration from the canonical templates, then a
  model patch. Regeneration refuses to run when the catalogue cannot be recovered — wiping a
  site's products to make it "pass" would be worse than leaving it held. The model patch is
  only kept if every file it proposes parses and the path stays inside the artifact; whether
  it fixes the fault is decided by re-verification, not by the model's claim.
- **The verifier must exercise the whole surface, not one path.** Checks are grouped
  (structure, syntax, import, core, pages, orders, seo, payments) and every check is a real
  request through `TestClient`. When adding a generated-app behaviour, add a check for it in
  `_exercise_shop` and, where a rule can fix it, a rule in `repair_fastapi_shop`.
- **A failed step is diagnosed and repaired, not just retried.** `app/recovery.py`
  classifies the failure (transient / bad-args / unknown-tool / tool-error). Transient errors
  get a bounded backoff retry; bad arguments and unusable tools are repaired by the model and
  the proposal is validated (tool name against the registry, arguments against the tool's
  schema) before it is substituted onto the step and re-run. The model never runs a tool
  itself. Bounded by `MAX_STEP_REPAIRS`. A missing credential is left as a `blocked` wait —
  do not route it through the repair ladder.
- **Provenance makes regeneration safe.** `build_web_app` writes `.silica/spec.json`; the
  repair path reads it (falling back to the artifact's own files, then the seeded database) so
  a rebuilt file keeps the operator's products and payment details. Never regenerate from a
  spec that has no products.
- **The reactive loop is advisory, never load-bearing.** `app/reactive.py` may continue, insert,
  revise or stop, but it must never execute a tool and must never break a task: a bad proposal is
  dropped after the same registry/schema validation the planner uses, a duplicate `(tool, args)` is
  ignored, and any failure (unreachable provider, bad JSON) falls back to running the original plan.
  It is off by default (`REACTIVE=0`) and bounded by `MAX_REACT_STEPS` on top of the task step budget.
  The model's decision is context, not authority.
- **Prompt context is bounded.** `app/brief.py` feeds the model a compiled, hard-capped brief
  (`MAX_SOURCES`/`MAX_COMPUTED`/`MAX_BRIEF_CHARS`), not the raw event log. Keep new sections of the
  brief bounded too, or a long task will grow the prompt without limit.

## Gotchas found the hard way

- Pollinations is rate limited to roughly one reply per 45 s per IP and returns 402/429.
  The gateway detects this, sets a per-provider cooldown, and retries. A long task
  simply takes longer; do not treat the 402 as a hard failure.
- Render free web services cannot have a persistent disk ("You can attach a persistent
  disk to a paid Render web service"). `render.yaml` therefore requests no disk.
- `run.sh` sources `.env` only for variables that are not already in the environment, so
  a platform-injected `PORT`/`DATA_DIR` is never overridden by a stale `.env`.
- `jinja2` is a real runtime dependency, not just a test one: the generated FastAPI shops use
  `Jinja2Templates`, and `app/verify.py` imports the generated app to check it. If it is missing,
  verification fails with "jinja2 must be installed" and every site test fails. It is pinned in
  `requirements.txt`; keep it there.
- `run_tests` runs inside the project sandbox with a configurable ceiling
  (`SANDBOX_COMMAND_TIMEOUT`, default 300 s). The orchestrator's outer deadline is derived from the
  same value, so raising the tool's budget cannot cause the worker to kill a command the sandbox is
  still running.
- The acceptance H4/H5 checks look for secret *values*, not the words "token"/"api_key",
  because `completion_tokens` and a form field name are not leaks.
- **The in-container `GITHUB_TOKEN` cannot push to `anhsul-web/Cons`.** It is a GitHub App
  installation token (no OAuth scopes; `x-oauth-scopes` is empty). It authenticates as the
  user `anhsul-web` and can push to five other repos, but `Cons` returns **404 on read** and
  **403 "Write access to repository not granted" on push** — the app is simply not installed
  on that repo. `POST /user/repos` also fails with "Resource not accessible by integration".
  So a push to `Cons` must be run outside the container with a token that has `repo` scope;
  `scripts/push_to_repo.sh` is written for exactly that. Do not report the branch as pushed
  when the push returned 403.
- A model-planned task once looped forever emitting `task.state → running`. The cause was
  a step that depended on its own id, so `next_eligible_step` always returned `None` while
  the loop re-set the state. Both the planner and the store now prevent it, and the worker
  fails a stalled task after three ineligible passes.
- `search_web` can return an unrelated popular page for a specific query (a dictionary
  entry for a word in the query). `_filter_relevant` drops results sharing no meaningful
  word with the query, and `_LOW_VALUE_DOMAINS` drops dictionary and text-generator hosts
  outright (a definition of a query acronym is not business evidence). If every raw result
  is filtered out, the tool reports an honest failure instead of success with no sources.
- Pollinations intermittently returns 400 `output_token_limit_exceeded` for a large prompt
  when the routed model spends its budget on reasoning. It is not a rate limit, so there is
  nothing to wait for; `compose_report` retries with a varied budget (3000, 2000, 3000).
  The deterministic fallback names the real cause rather than always claiming no provider.
- The model numbers its report headings ("## 5. Calculation Steps"), so `_drop_written_sections`
  compares normalised words, not exact strings, to avoid repeating the guaranteed sections.
  The bundled "Estimates and assumptions" block is dropped only when the model wrote both.
- The report tail can stop mid-sentence at the model's token limit.
  `report._trim_incomplete_tail` removes the unfinished last line and notes the cut.
- `classify_command` was imported inside the preview endpoint only, so `POST /api/commands`
  raised `NameError` and returned 500 for any command submitted with the default kind. The
  unit suite called the orchestrator directly and never saw it. Test the HTTP path, not just
  the class.
- A disabled tool used to make the plan filter *drop* its step silently, so "build me a
  website" produced a plan that stopped at "here is a folder" and never mentioned deployment.
  The `web_build` template now keeps effectful steps visible; the runtime gate marks them
  `blocked` and queues a human-action item. Execution is still refused, so a disabled tool
  can never run — visibility and execution are separate decisions.
- A missing credential is not a failure. Tools return `missing_credential` in their output;
  the orchestrator marks the step `blocked`, which does not fail the task, does not stall
  dependents, and is excluded from `required_step_failed()`. Reporting it as `failed` would
  tell the operator a working build had broken.
- `x-oauth-scopes` empty on `GITHUB_TOKEN` means it is an integration token: it can write to
  repositories it is installed on but cannot create new ones (`Resource not accessible by
  integration`). Check scopes before assuming a push failure is a code problem.
- A model-planned task grew from 13 steps to 21 with the reactive loop on, because
  `_dedupe_new_steps` compared only `(tool, args)`. The model re-proposes planned work by
  paraphrasing the title and tweaking the query, so near-copies slipped through. It now also
  drops a proposal whose normalised `(tool, title)` matches an existing step, and the reactor
  prompt names "STILL PLANNED (not yet run)" as work that must not be re-proposed.
- The task lease was a module constant of 120 s while a single step can be two model calls
  (each with a 120 s timeout and up to 3 retries). A step could outlive its own claim, so a
  second worker could pick the task up mid-step and repeat it. The lease is now
  `Settings.lease_seconds` (default 600, `LEASE_SECONDS`) and the orchestrator renews it
  immediately before planning and before every step.
- Unit tests must not depend on the network. `_fresh()` now sets `reactive = False` and
  `offline_mode = True`; the two provider-composition tests opt back out with
  `s.offline_mode = False` and clear `github_models_token`, because a real token in the
  environment otherwise changes which providers exist. Before this, a single
  `orch.run_task()` in a unit test hung for minutes on a live model call.
- An effectful tool that never set `consequence` used to fall through as `read` and run with
  no approval, because the check read the attribute raw. `app/autonomy.py` now treats an
  undeclared consequence on an `effects=True` tool as `reversible`, and an unrecognised
  value as `consequential`. Silence about an effect is never consent to take it.
- The free DDGS search backends latch onto the *first* word of a query and ignore the rest:
  "subscription newsletter Indian personal finance" returns the dictionary page for
  "subscription". Every `_simplify_queries` variant truncated from the front, so all of them
  kept the latching word and the retry could never escape it. The retry list now also tries
  variants with the leading word dropped. The backends are still weak on some topics
  (personal-finance newsletters returned 0 usable pages from 32 raw results); `search_web`
  correctly reports "no usable evidence" rather than recording an unrelated page. A better
  keyless provider is the real fix.

## Building artifacts

`build_artifact` (in `app/tools/artifacts.py`) makes the operator produce a made thing, not a
description of one: a goal in, a self-contained program out, the program runs, and its real
stdout and files come back as evidence. The step is `verified` only because the program exited
0. A program that does not run is a failure, not a finished artifact.

- Generated code is untrusted. `scan_program` refuses code that touches the network,
  subprocesses, the environment, or paths outside the workspace. Confinement is the restricted
  environment plus the timeout, not the scan alone.
- The runtime has no numpy or matplotlib. A model-written program that imports one of them is
  detected (`_missing_imports`) and replaced by the built-in program for that goal, rather than
  run and failed on the ImportError.
- Built-in programs exist for Mobius strip, pendulum and prime sieve so a goal still produces a
  working artifact when no model is reachable. Each emits SVG, which needs no library.
- `planner.artifact_build_plan` builds, then re-runs the artifact as an independent check, then
  reports. Routing is conservative (`classify_command`); a website keeps its own `web_build` plan.
- The artifact's own output is citable evidence in `report.build_evidence` (`_render_artifact`),
  so a report quotes what the program computed instead of describing the topic generically.

Two bugs found only by running it live, both now pinned by tests: a model planner handed
`build_artifact` a numpy program (fixed by the missing-import fallback), and a relative
`DATA_DIR=./data` doubled the path so the program was not found (fixed by resolving paths).

## Operator autonomy

Three knobs, all in `Settings` and on the Settings screen, all applied per task:

- `autonomy` (`report` | `assist` | `operate`, default `assist`) - the main dial. It decides
  whether a tool with an external effect waits for approval (`app/autonomy.py`). A read-only
  tool never waits. A `reversible` tool waits below `operate`. A `consequential` tool
  (spends money, contacts a third party, cannot be undone) always waits, at every level, and
  still waits when `REQUIRE_APPROVAL_FOR_EFFECTS=0` - that switch is a preference, not a
  guard. `app/orchestrator.py` calls `requires_approval()` at the gate.
- `auto_continue` (default off) - after a task finishes cleanly the agent may queue ONE
  follow-up task for the same project (`app/continuation.py`). It is refused while an open
  human action exists, while the project is at `continue_budget`, and when the proposed
  command duplicates one the project already ran. A self-queued task has
  `origin='continuation'` and the workspace labels it "agent-started".
- `reactive` (default on) - see `app/reactive.py`; the plan adapts after each real result.

`app/context.py` compiles durable project memory (objective, prior commands, findings,
computed numbers) so a follow-up command builds on earlier work instead of planning blind.
It is passed to the model planner; `current_task_id` is excluded so the command being planned
is not echoed back as history.

## Process supervision

`serve.sh` is the only supported way to run the backend. It re-installs missing
dependencies, restarts uvicorn on exit with capped exponential backoff, and holds
a per-port lock at `${TMPDIR:-/tmp}/ai-operator-<port>.lock`.

`run.sh` is the single-shot alternative: it starts the server once with no
supervision, for containers, CI and systemd where the platform owns restarts.
Neither script is wrong; do not edit one to match the other.

**Do not start uvicorn by hand.** Running `python3 -m uvicorn app.main:app` directly
skips the dependency check and the restart loop, so a container reset leaves the app
dead at a 502 with nothing to bring it back. This is the most common self-inflicted
outage: if the app is down, check `pgrep -af "serve.sh|uvicorn app.main"` before
changing any code.

Two supervisors on one port fight over it and leave orphaned uvicorn processes.
The lock prevents a second start: `./serve.sh` prints
`another supervisor (pid N) already owns port P` and exits 0. A stale lock
(owner process gone) is cleared automatically. To run more than one instance,
give each a distinct `PORT` (the lock is per port).

If the public URL returns 502, the container reset almost certainly killed the
supervisor and wiped pip packages. Start it again with:

    (set -a; . ./.env; set +a; nohup ./serve.sh > /tmp/operator.log 2>&1 &)

Then check `pgrep -af "serve.sh|uvicorn app.main"` shows exactly one of each.

### Verified crash recovery (2026-11-21)

Killing uvicorn with `SIGKILL` mid-task does not lose the task. Observed end to end:

1. `serve.sh` restarted the server within 3s.
2. The dead worker's lease stayed held until `lease_expires`, so the task sat
   `running` with no progress for ~10 minutes. This is expected, not a hang.
3. `orchestrator._claim_next` treats an expired lease as claimable, the new worker
   took the task, and it resumed at the next pending step.
4. The task reached `completed` with 6/6 steps and the ledger recorded the resume.

So the bound on recovery is `lease_seconds` (default 600), not the crash itself.
`lease_expires` in the future plus a stale `lease_owner` means "wait", not "stuck".

## Service worker caching

`app/static/service-worker.js` is network-first for the shell, cache-first is
deliberately avoided: a cache-first shell keeps serving an old interface after an
update. Bump the `CACHE` constant (`operator-shell-vN`) when changing the shell so
clients drop the old cache on activate. API traffic is never cached.

## Credentials (per project and account-wide)

`app/credentials.py` holds a named-secret store with two scopes, resolved in order
`project -> global -> process environment`. A project value wins so one project's SMTP
account or publishing token is never used for another. The environment stays last so a
host-injected variable still works when nothing was set in the app.

- Encryption is stdlib-only (no `cryptography` in this image). The key is derived from
  `OPERATOR_TOKEN`, so a copy of the database alone does not reveal the secrets. Change
  `OPERATOR_TOKEN` and previously stored credentials no longer decrypt; re-enter them.
- Values are write-only over the API. `status()` returns only `set`, `source` and a
  masked `hint`; a secret is never sent back to the client. Tests assert this.
- The catalog lives in `CATALOG` (29 entries), each with `scope`, `group`, `free` and a
  `help` line. Model-provider keys are `global`; email/shop/publishing keys are `project`.
- API: `GET /api/credentials`, `GET|POST /api/projects/{id}/credentials`,
  `DELETE /api/credentials/{key}`. A project write needs an `X-Project-Id` header.
  Setting a global model key also applies it to the live `Settings` object so the
  gateway picks it up without a restart.
- Tools read through `ctx.credential(name)` (`app/tools/base.py`), which asks the store
  first and falls back to `os.environ`.
- UI: a collapsed card in the project workspace (per project) and one in Settings
  (account-wide). `renderCredentials(root, projectId)` drives both; `projectId` null
  means the account-wide page.

### Operator-defined slots

The fixed catalog cannot cover a service it has never heard of, so the same store also
accepts slots the operator or the agent declares at runtime. A slot is not a bare key box:
it carries the descriptive fields the built-in entries have, so Settings renders both the
same way.

- Table `credential_slots` (`key, label, help, url, grp, scope, secret, placeholder,
  required, created_at`). Keys are normalised to `UPPER_SNAKE` by `validate_key` and must
  not collide with the built-in catalog; a collision or a malformed key is a `400`.
- `CredentialStore.every_item()` merges `CATALOG` and the slot table into one list, so
  `status()`, `for_project()` and the API payload all see both. A slot is therefore usable
  by `ctx.credential(name)` the moment it exists — no code change needed.
- `secret` decides masking. Config-like keys (`SMTP_PORT`, `OPENAI_MODEL`) render as plain
  text, because masking a port number protects nothing and makes the screen unreadable.
- `required=True` surfaces in the payload as `missing_required`, which Settings shows as a
  "needs attention" line rather than failing anything silently.
- Deleting a slot deletes its stored values in **both** scopes. Leaving the ciphertext
  behind would be an orphaned secret with no UI to clear it.
- API: `GET|POST /api/credential-slots`, `DELETE /api/credential-slots/{key}`. A built-in
  key is refused on delete with `400`; the catalog is code, not data.
- The agent declares slots through the `request_credential` tool, which adds the slot
  under group `Requested by the agent` and queues one human action. Asking twice is a
  no-op (the store raises "already exists" and the tool tolerates it), and the human-action
  queue de-duplicates by title, so repeated requests do not pile up.
- `validate_value` applies optional shape checks (`ghp_…` for GitHub, `act_\d+` for a Meta
  ad account, digits for a port). It only checks shape, never reaches the network, and an
  unlisted provider is always accepted — the app cannot know every key format.

## Frontend: one global scope across three scripts

`db.js`, `api.js` and `app.js` are classic scripts sharing a single global scope. A
`const` declared in two of them makes the *later* file throw `SyntaxError` and never
run, with no error in the page body. This bit the project once: `api.js` and `app.js`
both declared `const API`, so the entire frontend silently did nothing in a browser.
`api.js` now exposes `const api` and assigns `window.OperatorAPI`. Keep exactly one
global name per file; check with a quick duplicate-declaration scan before shipping.

Guard every `getElementById`-style binding when the element may not exist in
`index.html`. `bindGlobal()` bound `#sync-now`, which is not in the markup, and threw
before the later bindings ran.

## GitHub remote for this project

The `cons` remote (`https://github.com/anhsul-web/Cons.git`) is not writable: it returns
`404` as a repo and `403 Write access to repository not granted` on push, so `Cons` does
not exist or the token has no access. The provided `GITHUB_TOKEN` belongs to
`anhsul-web` and can only push to five existing **public** repos
(`content-ops-starter`, `Go`, `New-both`, `Prototype-`, `Unicontrol-`); it cannot create
repos (`Resource not accessible by integration`). Publishing this private platform to a
public repo is a disclosure, so it is not done without explicit approval.

Re-verified later: still blocked. `GET /repos/anhsul-web/Cons` returns `404`, push returns
`403`, repo creation returns `403`, and the `credential.helper` (the
`OH_GIT_CREDENTIAL_ACCESS_TOKEN_GITHUB` path) returns `401 Bad credentials`. So the only
route is a repo the operator creates and grants the token access to.

Diagnosed again when asked to push to a public repo: **the token is read-only.** It
authenticates as `anhsul-web` (type `User`, so it is an App installation token, not a
classic PAT - classic tokens report their scopes in `x-oauth-scopes`, and this one returns
an empty value plus `allows_permissionless_access=true`). Write probes all return
`403 Resource not accessible by integration`:

| Probe | Result |
|---|---|
| `PUT /repos/anhsul-web/New-both/contents/.probe.txt` | 403 |
| `PUT /repos/anhsul-web/content-ops-starter/contents/.probe.txt` | 403 |
| `POST /user/repos` (create) | 403 |
| `POST /gists` | 403 |
| `git push` over HTTPS, token in URL | `403 Permission to anhsul-web/New-both.git denied to anhsul-web` |
| `git push` via `credential.helper` | same 403 |

So the API can read but not write, and the git transport is refused outright. A repo being
*listed* with `permissions.push: true` in `/user/repos` does not mean the token can push to
it - that field describes the authenticated user, not the token's granted scopes. The
failure reads as a repo-permission problem and is actually a token-scope problem; that
misreading cost a round trip, so check write with a real `PUT` probe before blaming the repo.

There is no SSH key in the environment and `gh` reports the same token, so there is no
alternative auth path. Pushing needs either a token with `Contents: write` on the target
repo, or the operator running one `git push` themselves (a verified bundle can be made with
`git bundle create <file> --all`).


## Self-improvement: proposing and loading generated tools

Four files, added together, that let the agent extend its own toolset without letting a
model write code that runs. `tool_scout.py` proposes, `tool_safety.py` vets,
`generated_tools.py` loads, `providers_catalog.py` is the free-model list.

The gate fails closed at four points, and each one is load-bearing:

1. `generated_tools_enabled` is off by default, so an approved file on disk does not load.
2. Approval is bound to `source_hash(source)` - a hash of the exact bytes. `_approved_records`
   reads the ledger for `tool.proposal.approved` events; a file whose hash is not among them
   is rejected as "not approved", and a file edited after approval is rejected as "changed
   after approval". This is what makes approval meaningful rather than a one-time click.
3. `vet_tool_source` runs an AST pass before the file is written and again at load. Both
   matter: writing is refused so a bad tool never lands in a loadable directory, and loading
   re-checks so a file edited on disk is caught.
4. A loaded tool is forced to `tested=False`.

`load_generated_tools(data_dir, store, enabled=...)` takes the data dir and the store as
arguments, never globals, so it is testable with `tmp_path` and a stub store.

Vetting is a denylist of escape routes, not a sandbox: `subprocess`, `socket`, `urllib`,
`requests`, `ctypes`, `pickle`, `eval`, `exec`, `__import__`, `os.environ`, `open`,
`getattr`, dunder-attribute chains, imports of `app.*` internals, and a class that does not
inherit `Tool` are all refused. It stops the obvious escapes; it is not a substitute for
running untrusted code in a separate process, and the code comments say so.

The scout verifies the source URL it cites with `verify_source_url`, because a model names
documentation paths that 404. `HTTP 401`/`403` counts as reachable (the page exists and
needs a key); `404` does not. The proposal records `source_verified` and the UI shows the
status, so an unverified link is visible rather than silently trusted.

`scout_for_tool(gateway, registry, recent_commands, fetch=...)` takes `fetch` as an
argument rather than importing the tool, which keeps the module importable in a test.

The Settings payload carries `provider_catalog` from `catalog_with_status(configured)`.
It lists the eight wired providers with official key URLs and live configured status. No
rate-limit numbers are hardcoded on purpose: free tiers change, and a stale number is worse
than no number. `configured` is computed from the settings fields, so it cannot drift from
what the gateway actually has.

