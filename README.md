# CSCI 599 A3 — Hybrid-LLM Personal Assistant (Hermes on Cloud Run Instances)

A proactive personal assistant ("Atlas", for the fictional user Alex Rivera) built on
**Hermes Agent v0.22.7**, deployed on a **Google Cloud Run Instance**, with a **task-aware
hybrid router** that sends each request either to **Gemma 4 E2B running in Ollama on my
laptop** (reached privately over **Tailscale**) or to **NVIDIA NIM Nemotron 3.5 Lightning**
in the cloud. It talks over **Telegram**, reads a dedicated test Gmail inbox and Google
Calendar, and runs a morning briefing, an evening recap and proactive alerts on its own.

All accounts are dedicated, class-only test accounts with synthetic data.

## Deliverables at a glance

| Required deliverable | Where |
|---|---|
| 1. Source code (platform config, skills, routing, scheduling, container/deploy) | see layout below; `.env.example` lists every variable with placeholders |
| 2. Deployment evidence (URL, 48 h logs, bucket persistence) | §9, `evidence/SUMMARY.md` (raw exports not in the public repo, see §9), `evidence/instance_config.yaml` |
| 3. Security audit | `docs/SECURITY_AUDIT.md` (summary in §5) |
| 4. Performance comparison | `docs/PERFORMANCE_REPORT.md` |
| 5. Personalization profile | `personalization/` (`SOUL.md`, `USER.md`, `MEMORY.md`) |
| 6. Process log | `PROCESS_LOG.md` |
| 7. Demo video | Brightspace upload `Assignment3-CSCI599-vindhyas.mp4` |
| Advanced integration (published skill) | §8, `published-skill/`, `docs/skill_install_transcript.txt` |
| Grader access (URL, API key, test account) | Brightspace Comments only, never in this repo (§7) |

## Repository layout

```
README.md, PROCESS_LOG.md
Dockerfile, .dockerignore      image: Hermes v0.22.7 + router + Tailscale, non-root, tini
.env.example, .gitignore       variable names with placeholders; real values in Secret Manager
router/
  a3_router.py                 hybrid router (classification, routing, fallbacks, JSON logs, health, heartbeat)
  test_router.py               12 unit tests with mock Ollama/NIM upstreams
  requirements.txt             aiohttp, aiohttp-socks (pinned)
hermes_home/                   overlaid onto HERMES_HOME at boot
  config.yaml                  Hermes config (router as provider, toolsets, memory settings, approvals)
  SOUL.md, memories/           persona + seed USER.md / MEMORY.md
  plugins/a3-assistant/        Gmail, Calendar, weather, activity journal tools; approval + injection hooks; /runjob
  scripts/a3_alerts.py         proactive alerts (no-agent cron script, every 5 min)
  skills/                      a3-morning-briefing, a3-eod-recap, a3-calendar-intelligence
container/
  entrypoint.sh                boot order: isolation report, restore state, Tailscale, router, web UI, gateway, jobs, backups
  state_sync.py                single writer to the bucket: snapshot / restore / lifecycle journal
  register_jobs.sh             registers the 3 cron jobs idempotently
  web_ui.py                    course-provided grader chat UI + proxy (timeout raised to 300 s)
deploy/
  build.sh, deploy.sh          Cloud Build image, deploy the Cloud Run Instance
  google_auth.py               one-time OAuth sign-in for the test Google account
  routing_log.sh               routing log for the last 30 min
  simulate_429.sh              reversible cloud rate-limit simulation (on/off)
  export_evidence.sh           export the 48 h evidence from Cloud Logging + bucket
  perf_summary.py              latency/success table from routing.csv
local/Modelfile.a3             Gemma 4 E2B with num_ctx 65536 (Ollama on the laptop)
docs/                          security audit, performance report, skill install transcript
evidence/                      SUMMARY.md (48 h results; raw exports kept private)
personalization/               personalization profile (from the live state snapshot)
published-skill/               copy of the public skill tap repo (ics-schedule-doctor, LICENSE)
```

---

## 1. Architecture

```
Telegram ─────────┐                      Grader browser (HTTPS, API key)
                  ▼                                  ▼
┌──────────── Google Cloud Run INSTANCE  a3-agent  (us-west1, 1 vCPU, 1 GiB) ────────────┐
│ non-root user agent (uid 1000), tini PID 1                                              │
│  web_ui.py :8080 ──► Hermes API server 127.0.0.1:8081                                   │
│  Hermes gateway: Telegram + API server + cron scheduler + a3-assistant plugin           │
│        │ every model call (OpenAI-compatible)                                           │
│        ▼                                                                                │
│  a3_router.py 127.0.0.1:8090 ──► NVIDIA NIM (HTTPS, API key)                            │
│        │                     └─► SOCKS5 127.0.0.1:1055 ─► tailscaled (userspace) ─┐     │
│  state_sync.py ──single writer──► /mnt/agent-state (Cloud Storage bucket, FUSE)   │     │
│  JSON logs (stdout) ──► Cloud Logging (routing log, heartbeats, lifecycle)        │     │
│  Secret Manager ──► env at boot (NIM key, bot token, TS auth key, API key, Google)│     │
└───────────────────────────────────────────────────────────────────────────────────│─────┘
                                                                     Tailscale tailnet
                                                                                    ▼
                         MacBook Air M4 16 GB: tailscale serve tcp:11434 ─► 127.0.0.1:11434
                                               Ollama ─► gemma4-a3:e2b (Gemma 4 E2B, 64K ctx, GPU)
```

| Component | Choice |
|---|---|
| Platform | Hermes Agent **v0.22.7** (git tag, `uv sync --frozen`), Python 3.14. Inside the container `hermes --version` prints `vunknown (2026.9.24)` because the image drops `.git`; 2026.9.24 is the v0.22.7 build date and the tag is pinned by `ARG HERMES_TAG=v0.22.7` in the `Dockerfile` |
| Cloud LLM | NVIDIA NIM `nvidia/nemotron-3.5-lightning-30b-a3b`, backup `nvidia/nemotron-3-ultra-550b-a55b`; auth = NIM API key (Secret Manager) |
| Local LLM | `gemma4:e2b` via Ollama, served as `gemma4-a3:e2b` with `num_ctx 65536` (`local/Modelfile.a3`) — Hermes requires ≥64K |
| Messaging | Telegram (long polling), allow-listed numeric user ID |
| Email / Calendar | Dedicated Gmail account (Gmail API, OAuth, Testing mode) + dedicated "A3 Test Calendar" (Calendar API, read-only) |
| Weather | Open-Meteo; fallback **api.weather.gov** (Open-Meteo times out from Cloud Run egress — observed; weather.gov works) |
| Web search | Hermes built-in `web_search` with the keyless DuckDuckGo (`ddgs`) backend |
| Cloud | Cloud Run Instances (`gcloud beta run instances`), region **us-west1**, Artifact Registry, Cloud Build, Secret Manager, Cloud Storage, Cloud Logging |
| Memory | 1 GiB: Hermes idles ≈300 MB (course measurement) + router + tailscaled; no OOM observed |

## 2. Hybrid routing (`router/a3_router.py`)

Hermes' only model provider is the local router (`model.provider: custom`,
`base_url http://127.0.0.1:8090/v1`). For every request the router classifies **only the
user's own latest message** (never tool results or email bodies, so untrusted content
cannot steer routing), checks live state, forwards, and logs.

| Order | Rule (logged `reason`) | Trigger | Route |
|---|---|---|---|
| 1 | `privacy_sensitive` | privacy words (confidential, private, password, bank, medical, …) and local is up | **local** |
| 1b | `privacy_sensitive_local_unavailable` | privacy words, local down | **held** (policy below) |
| 1c | `privacy_sensitive_too_long_for_local` | privacy words, local up, prompt > 75 % of local window | **held** |
| 2 | `long_context_exceeds_local_window` | estimated prompt > 75 % of 65,536 tokens | cloud |
| 3 | `cloud_rate_limited_fallback` | cloud 429 (real cooldown 120 s, or simulation flag) and local up | local |
| 4 | `memory_write_needs_reliable_tool_call` | "remember this / don't forget / note that …" | cloud |
| 5 | `email_action_needs_reliable_tool_call` | send / reply / draft / forward an email | cloud |
| 6 | `reasoning_heavy` | explain, step by step, analyze, compare, plan, summarize, briefing, recap, … | cloud |
| 7 | `simple_task` / `simple_task_local_unavailable` | short message (≤160 chars), no reasoning words | local / cloud |
| 8 | `default_cloud` | anything else | cloud |

Fallbacks: cloud primary fails (404/5xx/timeout) → backup cloud model → local (if it fits);
local fails → cloud **except for private tasks, which never fall back to the cloud**.
Local requests are sent with `reasoning_effort: "none"` (Gemma thinking off).
Rules 4–5 were added after testing showed the 2B-active local model sometimes *claimed* a
memory write or Gmail draft without calling the tool (see `docs/PERFORMANCE_REPORT.md`).

**Private-task policy when local Gemma is unavailable: HELD.** The request is not sent to
any model; the user gets a "⏸️ Held" message and the log shows `target=held`,
`servedModel=None`. Enforced in code (`decide()` and the attempt list). Set by
`PRIVATE_WHEN_LOCAL_DOWN=held` (deploy env; `cloud` would allow cloud routing, not used).

**Routing log.** Every request writes three JSON lines to Cloud Logging with the same
`requestId`: `route_decision`, `model_call` (one per attempt), `route_result` — fields
`target`, `servedModel`, `reason`, `succeeded`, `latencyMs`. No message text is logged.
```bash
sh deploy/routing_log.sh        # last 30 min, newest first
```

**Rate-limit simulation (reversible).** `sh deploy/simulate_429.sh on` writes
`control/simulate_cloud_429` to the bucket; the router then treats NIM as HTTP 429 and
routes cloud-bound tasks to local (`cloud_rate_limited_fallback`). `… off` removes it.

**Health.** The router probes Ollama `/api/tags` through the SOCKS path every 15 s, logs
`local_health` on every change (laptop sleep/wake is visible in the logs), keeps Gemma
loaded (`keep_alive 30m`), and logs a `heartbeat` every 5 min (48-hour evidence).

## 3. Skills and features

| Skill / tool | Where | Notes |
|---|---|---|
| **Email** | `a3-assistant` plugin: `email_list_messages`, `email_read_message`, `email_create_draft`, `email_send` | read + draft; send = human approval in Telegram + recipient allowlist |
| **Calendar** | `calendar_list_events` (conflict detection), `calendar_find_free_slots` | read-only, "A3 Test Calendar" |
| **Web search** | Hermes `web_search` (ddgs) | news in the briefing |
| **Weather** (4th skill) | `weather_forecast` | Open-Meteo → api.weather.gov fallback |
| Activity journal | `activity_today` | source for the EOD recap (metadata only) |
| Skills (procedures) | `hermes_home/skills/a3-morning-briefing`, `a3-eod-recap`, `a3-calendar-intelligence` | |
| Published skill | `ics-schedule-doctor` — see §8 | |

Advanced features implemented (≥4 required): **Morning Briefing** (cron 07:00 PT),
**End-of-Day Recap** (cron 21:00 PT), **Email Integration** (summaries, drafts,
urgent flags, approval-gated send), **Proactive Alerts** (no-agent cron every 5 min:
meeting within 40 min, new time-sensitive email, time-sensitive email unread > 20 h),
**Calendar Intelligence** (conflicts, free-slot suggestions, meeting prep),
**Personal Knowledge Base** (SOUL.md + USER.md/MEMORY.md, learned via the memory tool).

Run a scheduled job on demand from Telegram: `/runjob morning-briefing`,
`/runjob eod-recap`, `/runjob proactive-alerts` (same delivery path as the schedule).
Don't trigger the same job twice within a few minutes (Hermes skips a run while the
previous one is still being recorded).

## 4. Memory, persistence and concurrency

- `HERMES_HOME=/opt/data` on **local container disk** (SQLite/WAL and atomic renames are
  unsafe on Cloud Storage FUSE).
- `container/state_sync.py` is the **single writer** to the bucket: every 10 min and on
  SIGTERM it snapshots HERMES_HOME (SQLite online-backup API for every `*.db`, tar for the
  rest, written as `.tmp` then renamed, previous snapshot kept) to
  `gs://<bucket>/snapshot/`. At boot it restores the newest snapshot, then overlays code
  and config from the image. Every backup/restore is logged and appended to
  `journal/lifecycle.jsonl` on the bucket.
- Inside the container: Hermes is the only writer of its memory files; the plugin's
  activity journal and the alert script only **append** small JSON lines (append-only
  journal); alert dedupe state is written atomically (tmp + rename).
- Background memory writers disabled (`auxiliary.background_review.enabled: false`,
  `memory.nudge_interval: 0`) so email content can't be written to memory unattended.
- Verified: taught "gym buddy Riley" → `instances stop` → `start` → new conversation
  recalled "Riley" (logs: `state_backup reason=shutdown` → `state_restore
  snapshot=hermes_home.tar.gz`). Cron jobs are registered idempotently
  (`cron_job_present` after restart, no duplicates).

## 5. Security (summary — full audit in `docs/SECURITY_AUDIT.md`)

Container isolation (non-root uid 1000, no terminal/file/code-execution tools exposed,
per-process secret stripping, startup isolation report), human approval for every email
send enforced in code + recipient allowlist, prompt-injection defenses (4/4 attacks
passed), Secret Manager for all credentials, Tailscale ACL allowing the agent only
`tcp:11434` on the laptop, Ollama on loopback behind `tailscale serve`.

## 6. Deploy / run

Prereqs: gcloud with `beta` + `alpha`, Docker not required (Cloud Build), Ollama,
Tailscale. Private values live in `~/a3-private/` (never in this repo):
`secrets.env`, `gcp.env`, `google_client.json`, `google_token.json`.

```bash
# laptop: local model
ollama pull gemma4:e2b && ollama create gemma4-a3:e2b -f local/Modelfile.a3
tailscale serve --bg --tcp=11434 tcp://127.0.0.1:11434
# Google sign-in for the TEST account, then upload as secret google-token
python3 deploy/google_auth.py ~/a3-private/google_client.json ~/a3-private/google_token.json
# build + deploy the Cloud Run Instance
sh deploy/build.sh && sh deploy/deploy.sh
# tests (12, mock upstreams; needs the router deps)
pip install -r router/requirements.txt && python -m unittest router/test_router.py
```
GCP resources: project, APIs (run, artifactregistry, cloudbuild, secretmanager, storage,
logging, iam, gmail, calendar), private bucket (uniform access, public-access prevention),
Artifact Registry repo, runtime service account `a3-agent` with only
`roles/storage.objectUser` on the bucket, `roles/logging.logWriter`, and
`secretAccessor` on its 5 secrets. Bucket mounted at `/mnt/agent-state` with
`uid=1000;gid=1000;file-mode=600;dir-mode=700`.

Operational notes: `gcloud beta run instances start` right after `stop` failed once
("Instance stopped") and succeeded on retry. Hermes logs a one-time SQLite WAL-bug
warning and uses `journal_mode=DELETE` automatically.

## 7. Grader access

Open the Cloud Run Instance URL in a browser, paste the API key (submitted privately on
Brightspace), click Save, chat. The web UI cannot approve actions, so `email_send` is
**blocked** there (it offers a draft instead) rather than hanging. Laptop may be off during
grading: non-private tasks are answered by the cloud model; private tasks are held.

## 8. Advanced integration — published skill (Hermes skill tap)

- Public tap: https://github.com/vindhya-srinivasan/hermes-a3-skills
- Skill: `ics-schedule-doctor` — pinned commit `02ca4d8bcfb0d12d72e61cd33c14468ff7f9496e`
- Copy of the tap in this zip: `published-skill/`
- Fresh-install transcript: `docs/skill_install_transcript.txt` (fresh Hermes v0.22.7 →
  `hermes skills tap add` → `hermes skills install …` (scan: SAFE) → helper run → agent run).

## 9. Evidence

> **Public repo note:** the raw log exports named below (`heartbeats.csv`, `routing.csv`,
> `lifecycle.json`, `bucket_lifecycle.jsonl`, `cron_text.csv`, `isolation_report.json`,
> `instance_config.yaml`) were submitted for grading but are left out of this public copy,
> because they identify the live deployment. Every number here was computed from them.


- 48-hour window: **2026-11-16T05:44:46Z → 2026-11-18T05:44:46Z** (Pacific: Sun 9:44 PM →
  Tue 9:44 PM). An earlier start at 05:14:45Z was abandoned to deploy the email-action
  routing fix (v5).
- Export after the window: `sh deploy/export_evidence.sh 2026-11-16T05:44:46Z 2026-11-18T05:44:46Z`
  → `evidence/heartbeats.csv`, `routing.csv`, `lifecycle.json`, `bucket_lifecycle.jsonl`,
  `cron_text.csv`; `python3 deploy/perf_summary.py evidence/routing.csv` → latency table.
- **Result: 575 heartbeats, 0 restarts.** The router's uptime counter rose steadily across
  the whole window (48.1 h at the last heartbeat). Every bucket backup succeeded. The laptop
  (local Gemma) was reachable for ≈33 of 48 h; it was offline while asleep, and those periods are
  visible as `local_health` events. The scheduled briefings (07:00 PT) and recaps (21:00 PT)
  fired on time on both days. Known issue: the recap skill's "time-sensitive" wording trips
  the privacy rule, so one recap was held while the laptop was asleep (see
  `evidence/SUMMARY.md` and `docs/PERFORMANCE_REPORT.md` §3). Details: `evidence/SUMMARY.md`.
- Container isolation: `evidence/isolation_report.json` (startup isolation report from every
  boot, including the container that ran the whole window).
- Deployed configuration: `evidence/instance_config.yaml` (`gcloud beta run instances
  describe`; Telegram user ID and laptop tailnet IP redacted, and secrets appear only as
  Secret Manager references).
- Personalization profile: `personalization/` (`SOUL.md`, plus `USER.md` and `MEMORY.md`
  taken from the live state snapshot in the bucket).
- Demo video: submitted separately on Brightspace as `Assignment3-CSCI599-vindhyas.mp4`
  (10:58).

## 10. Attribution

- Hermes Agent (NousResearch, MIT) is used unmodified at tag v0.22.7; fork point: none
  (pinned upstream). All A3 code lives in this repo.
- `container/web_ui.py` — course-provided (Assignment3_local_Gemma scripts), timeout raised to 300 s.
- Tailscale multi-stage Dockerfile pattern — adapted from https://tailscale.com/docs/install/cloud/cloudrun.
- `deploy/routing_log.sh` — adapted from the course's Hermes routing_log.sh.
- AI assistance (Claude) — see `PROCESS_LOG.md`.
