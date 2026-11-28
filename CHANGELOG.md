# Changelog

Dated record of features, functions and fixes added to the AI Business Operator.
Newest first. Each entry says what changed and where it lives, so a future agent can
find the code without re-reading the whole tree.

Format: `## YYYY-MM-DD` then bullets. Append to the top; never rewrite past entries.

## 2026-11-28

- **Credential slots: the operator can now add their own.** Settings previously
  only offered the 29 keys in `CATALOG`, so any service not already known had no
  place to put a key. Added table `credential_slots`, `CredentialStore.add_slot`
  / `remove_slot` / `every_item`, and `GET|POST /api/credential-slots`,
  `DELETE /api/credential-slots/{key}`. A slot carries label, purpose, provider
  URL, group, scope, masking and a "required" flag — the same fields a built-in
  entry has — so Settings renders both identically instead of showing a bare box.
- **The agent can declare slots it needs.** New tool `request_credential`
  (`app/tools/connectors.py`) adds a slot under `Requested by the agent` and
  queues exactly one human action. It never stores a value: only the operator can
  do that, and the tool says so rather than pretending the gap is filled.
- **Key and value validation.** `validate_key` normalises to `UPPER_SNAKE` and
  rejects collisions with built-ins and malformed keys; `validate_value` applies
  optional shape checks (`ghp_…`, `act_\d+`, numeric port). Unlisted providers are
  always accepted — only shape is checked, nothing ever reaches the network.
- **Deleting a slot deletes its secrets** in both scopes, so no ciphertext is left
  with no UI to clear it.
- **Settings now shows where to get each key.** Built-in entries gained `url` and
  `placeholder` (`CATALOG_URLS`, `CATALOG_PLACEHOLDERS`), rendered as a "Get one
  here" link and a realistic example (`gsk_…`, `AIza…`). Config keys such as
  `SMTP_PORT` and `OPENAI_MODEL` render as plain text instead of being masked.
- **Required-but-unset keys are surfaced** as `missing_required` in the payload and
  a "needs attention" line in Settings.
- **APK rebuilt at v1.1 (versionCode 2).** The previous `dist/business-operator.apk`
  predated the credentials work. Verified it is a different binary from the
  committed one (new sha256, `onShowFileChooser` present, absent in the old build),
  signed with APK Signature Scheme v2+v3, zipalign-clean, and 8 valid zip entries.
- **Backup restore now works in the APK.** A `WebView` silently ignores a file input
  unless the app registers a file chooser, so Settings → Import backup did nothing
  on the phone. `MainActivity` now handles `onShowFileChooser`/`onActivityResult`
  and returns the picked URI to the page.
- **Android README corrected.** It claimed build-tools 35 was required because `d8`
  in 34 crashes. That is no longer true — this build dexed the same sources with
  34.0.0. Documented the real requirement (34+) instead of leaving a stale claim.
- **Tests: 137 passing** (was 132). Five new cases cover key normalisation, slot
  merge into the catalog, encrypted storage with a masked hint, orphaned-secret
  removal, built-in/duplicate rejection, shape checks, and the tool queueing one
  action per request.

## 2026-11-21

- **Health audit, end to end.** Submitted a live task through `POST /api/commands`
  and watched it reach `completed` with 5/5 steps. Verified the arithmetic in the
  generated report (break-even `4000/(22-9) = 307.69` -> 308 units, `$6,776`).
- **Dev dependencies declared.** Added `requirements-dev.txt` (`pytest`,
  `pytest-asyncio`). They were previously undeclared, which is why every container
  reset forced a manual reinstall before tests would run.
- **Instructions corrected.** `AGENTS.md` said "18 deterministic tests" (actual: 21)
  and pointed at `./run.sh` while a later section called `serve.sh` "the only
  supported way". Both paths are now documented, with `serve.sh` as the supervised
  default and `run.sh` for single-shot/container use.
- **Supervisor verified.** Killed uvicorn with `SIGKILL`; `serve.sh` restarted it in
  3s and `/api/health` returned 200. This is the supported recovery path after a
  container reset.
- **Changelog added.** This file, at the user's request.

## 2026-11-15

- **Off-topic source filtering** — `app/relevance.py`. Drops search results that do
  not support the question (dictionary pages, unrelated academic papers) before they
  reach the report. Filtered sources are listed as struck-through, never cited.
- **Tool scout with a safety gate** — `app/watchdog.py` `maybe_scout()` proposes new
  tools on a schedule. `TOOL_SCOUT_ENABLED`, `TOOL_SCOUT_INTERVAL_DAYS` and
  `GENERATED_TOOLS_ENABLED` in `app/config.py` control it; proposals land in the
  human-action queue rather than executing.
- **Scout source verification** — the scheduled path now passes a real fetcher, so a
  proposal records `source_verified` and `source_url` instead of asserting them.

## 2026-11-14

- **Per-project credentials page** — `app/main.py`; fixed a frontend global-scope
  collision between the three scripts.
- **Real artifact building** — `app/tools/`; generates files (reports, spreadsheets,
  pages) rather than describing what it would generate.
- **Search latch fix** — escapes a search backend that latched onto the first query
  word and returned unrelated results.
- **Bounded task lease** — `app/orchestrator.py`; the lease now outlasts a slow step
  so a live task is not stolen mid-execution.
- **Operator autonomy** — project memory, autonomy levels, auto-continuation.
- **Adaptive execution** — more free providers, self-healing modules.

## 2026-11-13

- **Connect-and-launch** — real deploy path, dynamic sites, and honest credential
  blocking (reports a missing credential instead of faking success).
- **Search relevance, rate-limit retry, optional-step handling** — `app/tools/`,
  `app/planner.py`. A failed optional step no longer fails the whole task.
- **Android APK, build tooling and instructions.**
- **`scripts/push_to_repo.sh`** — push an existing repo to a remote.

## Known gaps (not yet built)

- Background execution across a full backend restart is bounded by the lease and
  checkpoint design; uncheckpointed in-flight work is lost, by design and documented.
- Only keyless Pollinations is configured by default. Other providers need a key in
  Settings; no paid provider is enabled without explicit authorisation.
- Browser automation and external API integrations are not implemented.
