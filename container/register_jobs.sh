#!/bin/sh
# Idempotently register the A3 scheduled jobs (cron jobs persist in the restored
# state snapshot, so after a restart this only adds jobs that are missing).
HH="${HERMES_HOME:-/opt/data}"
EV() { python3 /app/container/state_sync.py event "$1" "$2"; }

i=0; until [ -S "$HH/gateway.sock" ] || [ $i -ge 90 ]; do i=$((i+1)); sleep 2; done
sleep 5

has_job() {
  python3 - "$HH/cron/jobs.json" "$1" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[1])); jobs = d["jobs"] if isinstance(d, dict) else d
    sys.exit(0 if any(j.get("name") == sys.argv[2] for j in jobs) else 1)
except Exception:
    sys.exit(1)
PY
}

create() {  # name, then hermes cron create args
  name="$1"; shift
  if has_job "$name"; then
    EV cron_job_present "{\"name\":\"$name\"}"
  elif env -u NVIDIA_API_KEY -u TAILSCALE_AUTHKEY -u GOOGLE_TOKEN_JSON hermes cron create "$@" --name "$name" >/dev/null 2>&1; then
    EV cron_job_registered "{\"name\":\"$name\",\"succeeded\":true}"
  else
    EV cron_job_registered "{\"name\":\"$name\",\"succeeded\":false}"
  fi
}

TZN="America/Los_Angeles"
create morning-briefing "0 7 * * *" \
  "Run the a3-morning-briefing skill now and produce today's morning briefing for Alex. This is a scheduled run: never send email." \
  --skill a3-morning-briefing --deliver telegram --timezone "$TZN"
create eod-recap "0 21 * * *" \
  "Run the a3-eod-recap skill now and produce today's end-of-day recap for Alex. This is a scheduled run: never send email." \
  --skill a3-eod-recap --deliver telegram --timezone "$TZN"
create proactive-alerts "every 5m" --no-agent --script a3_alerts.py --deliver telegram
