# 48-hour run — evidence summary

> **Public repo note:** the raw log exports named below (`heartbeats.csv`, `routing.csv`,
> `lifecycle.json`, `bucket_lifecycle.jsonl`, `cron_text.csv`, `isolation_report.json`,
> `instance_config.yaml`) were submitted for grading but are left out of this public copy,
> because they identify the live deployment. Every number here was computed from them.

| | |
|---|---|
| Instance | Cloud Run Instance `a3-agent`, us-west1, 1 vCPU / 1 GiB |
| URL | Cloud Run Instance HTTPS URL (given to graders privately) |
| Window | **2026-11-16T05:44:46Z → 2026-11-18T05:44:46Z** (Sun 9:44 PM → Tue 9:44 PM PT) |
| Heartbeats | **575** (one every 5 min, `heartbeats.csv`) |
| Restarts | **0**: the router's uptime counter rose steadily across every heartbeat (900 s at the first, 173,146 s ≈ 48.1 h at the last) |
| Requests routed | 19 (`routing.csv`): 13 cloud (13 succeeded), 5 local (4 succeeded), 1 held. The failed local request was private: it timed out after ≈30 s and was correctly **not** sent to the cloud |
| State backups | Periodic snapshot every 10 min to the bucket. `bucket_lifecycle.jsonl` has 370 backup events (window + earlier stop/start tests) and **0 failures** |

## Scheduled jobs firing on time (from `routing.csv`)
Each agent-run cron job sends its model calls through the router, so its timestamps show
when it ran. The proactive-alerts job runs every 5 min as a no-agent script, so it makes no
model calls and doesn't appear here; it is shown in the demo video.

| Job (schedule, PT) | Fired (UTC) | Route | Result |
|---|---|---|---|
| morning-briefing 07:00 | 2026-11-16 15:00:56 | cloud | 4 model calls, all succeeded |
| eod-recap 21:00 | 2026-11-17 05:00:54 | held | not delivered: misrouted as private while the laptop was asleep (see below) |
| morning-briefing 07:00 | 2026-11-17 15:00:57 | cloud | 2 model calls, all succeeded |
| eod-recap 21:00 | 2026-11-18 05:01:25 | local | 1 call succeeded, 1 timed out (≈30 s), no cloud fallback |

**Known issue:** the recap skill text says "time-sensitive", which the router's privacy
regex matches (`sensitive`), so scheduled recaps are treated as private. Details and fix in
`docs/PERFORMANCE_REPORT.md` §3. Not redeployed, so the graded instance stays unchanged.

## Container isolation (startup reports)
`isolation_report.json` holds the `isolation_report` line written at each container boot.
There were six boots on Nov 16 (03:13Z to 05:34Z). The last one, at **05:34:04Z**, is the
container that then ran through the entire window. Every report shows `user=agent`,
`uid=1000`, `isRoot=false`, no effective capabilities (`capEff=0`), `noNewPrivs=1`,
`seccomp=2`, no writable root-filesystem directories, and no terminal, file or code tools
exposed.

## Persistence configuration
- Private Cloud Storage bucket mounted at `/mnt/agent-state` (Cloud
  Storage FUSE, `uid=1000,gid=1000,file-mode=600,dir-mode=700`). See `instance_config.yaml`.
- `HERMES_HOME` is kept on local disk. `container/state_sync.py` is the only process that
  writes to the bucket: it writes a consistent snapshot every 10 min and on SIGTERM, and
  restores it at boot.
- Persistence test: the fact "gym buddy Riley" survived `instances stop` → `start`
  (`state_backup reason=shutdown` → `state_restore snapshot=hermes_home.tar.gz`).

## Laptop (local Gemma) availability
These times come from the router's `local_health` events in `lifecycle.json`. It checks
Ollama over Tailscale every 15 s. Local Gemma was reachable for about **33.4 h** and
unreachable for about **14.6 h** of the window. Offline periods longer than 30 min:

| From (UTC) | To (UTC) | Pacific | Hours |
|---|---|---|---|
| 2026-11-16 06:09 | 06:59 | Sun 10:09 PM → 10:59 PM | 0.8 |
| 2026-11-16 18:27 | 19:06 | Mon 10:27 AM → 11:06 AM | 0.6 |
| 2026-11-16 19:24 | 2026-11-17 05:34 | Mon 11:24 AM → 9:34 PM | 10.2 |
| 2026-11-17 13:49 | 15:34 | Tue 5:49 AM → 7:34 AM | 1.8 |

Many shorter drops (15 s to a few minutes) also appear while the laptop was asleep. During
offline periods, normal tasks went to the cloud (`simple_task_local_unavailable`) and private
tasks were held (`privacy_sensitive_local_unavailable`).

## Files
`heartbeats.csv`, `routing.csv`, `lifecycle.json`, `bucket_lifecycle.jsonl`, `cron_text.csv`
(exported with `deploy/export_evidence.sh`), `instance_config.yaml`, and `isolation_report.json`.
