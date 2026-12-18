#!/bin/sh
# A3 container entrypoint (runs as non-root user "agent", uid 1000, under tini).
# Order: isolation report -> bucket check -> restore state -> overlay code/config ->
# Tailscale (userspace) -> router -> web UI -> Hermes gateway -> cron jobs -> backups.
# Any core process exiting stops the container so Cloud Run Instances restarts it.
set -u

export HERMES_HOME="${HERMES_HOME:-/opt/data}"
export STATE_MOUNT="${STATE_MOUNT:-/mnt/agent-state}"
export PORT="${PORT:-8080}"
export HERMES_PORT="${HERMES_PORT:-8081}"
APP=/app
SYNC="python3 $APP/container/state_sync.py"
EV() { if [ $# -ge 2 ]; then $SYNC event "$1" "$2"; else $SYNC event "$1" '{}'; fi; }

EV container_start "{\"image\":\"${A3_IMAGE_TAG:-unknown}\",\"hostname\":\"$(hostname)\"}"

# ---- 1. startup isolation report (evidence for the security audit)
python3 - <<'PY'
import json, os, pwd, datetime
st = dict(l.split(":\t", 1) for l in open("/proc/self/status").read().splitlines() if ":\t" in l)
def caps(v): return [i for i in range(64) if int(v, 16) >> i & 1]
print(json.dumps({"severity": "INFO", "component": "a3-isolation", "kind": "isolation_report",
  "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
  "uid": os.getuid(), "gid": os.getgid(), "user": pwd.getpwuid(os.getuid()).pw_name,
  "isRoot": os.getuid() == 0, "capEff": st.get("CapEff", "").strip(),
  "capEffBits": caps(st.get("CapEff", "0").strip() or "0"), "capBnd": st.get("CapBnd", "").strip(),
  "noNewPrivs": st.get("NoNewPrivs", "").strip(), "seccomp": st.get("Seccomp", "").strip(),
  "writableRootFsDirs": [d for d in ("/", "/usr", "/app", "/opt/hermes") if os.access(d, os.W_OK)],
  "hermesHomeWritable": os.access(os.environ.get("HERMES_HOME", "/opt/data"), os.W_OK),
  "toolsetsExposed": "a3, web, memory, skills, session_search, todo, clarify (no terminal/file/code tools)"}),
  flush=True)
PY

# ---- 2. bucket mount must be present and writable
mkdir -p "$STATE_MOUNT/journal" "$STATE_MOUNT/control" 2>/dev/null
if ! touch "$STATE_MOUNT/journal/.write_test" 2>/dev/null; then
  EV mount_error '{"succeeded":false,"error":"state bucket not mounted or not writable"}'
  exit 1
fi

# ---- 3. restore durable state, then overlay code/config from the image
mkdir -p "$HERMES_HOME"
$SYNC restore
cd "$HERMES_HOME" || exit 1
cp "$APP/hermes_home/config.yaml" "$APP/hermes_home/SOUL.md" "$HERMES_HOME/"
rm -rf "$HERMES_HOME/plugins/a3-assistant" "$HERMES_HOME/scripts"
mkdir -p "$HERMES_HOME/plugins" "$HERMES_HOME/skills" "$HERMES_HOME/memories" "$HERMES_HOME/a3"
cp -r "$APP/hermes_home/plugins/a3-assistant" "$HERMES_HOME/plugins/"
cp -r "$APP/hermes_home/scripts" "$HERMES_HOME/scripts"
for s in "$APP"/hermes_home/skills/*; do rm -rf "$HERMES_HOME/skills/$(basename "$s")"; cp -r "$s" "$HERMES_HOME/skills/"; done
for f in USER.md MEMORY.md; do
  [ -s "$HERMES_HOME/memories/$f" ] || cp "$APP/hermes_home/memories/$f" "$HERMES_HOME/memories/$f"
done
chmod 700 "$HERMES_HOME/a3"

# ---- 4. secrets from Secret Manager (env) -> private files; never logged
umask 077
printf '%s' "${GOOGLE_TOKEN_JSON:-}" > "$HERMES_HOME/a3/google_token.json"
cat > "$HERMES_HOME/.env" <<EOF
TELEGRAM_BOT_TOKEN=${TELEGRAM_BOT_TOKEN:-}
TELEGRAM_ALLOWED_USERS=${TELEGRAM_ALLOWED_USERS:-}
TELEGRAM_HOME_CHANNEL=${TELEGRAM_ALLOWED_USERS:-}
API_SERVER_ENABLED=true
API_SERVER_HOST=127.0.0.1
API_SERVER_PORT=${HERMES_PORT}
API_SERVER_KEY=${API_SERVER_KEY:-}
A3_RECIPIENT_ALLOWLIST=${A3_RECIPIENT_ALLOWLIST:-}
A3_CALENDAR_NAME=${A3_CALENDAR_NAME:-A3 Test Calendar}
EOF
umask 022

# ---- 5. Tailscale, userspace networking (no TUN on Cloud Run), SOCKS5 on loopback
TS_SOCK="$HOME/.tailscale/tailscaled.sock"; mkdir -p "$HOME/.tailscale"
tailscaled --tun=userspace-networking --socks5-server=127.0.0.1:1055 \
  --state=mem: --socket="$TS_SOCK" >/dev/null 2>&1 &
TS_PID=$!
i=0; until tailscale --socket="$TS_SOCK" status --json >/dev/null 2>&1 || [ $i -ge 20 ]; do i=$((i+1)); sleep 1; done
if tailscale --socket="$TS_SOCK" up --authkey="${TAILSCALE_AUTHKEY:-}" \
     --hostname="${TAILSCALE_HOSTNAME:-a3-cloud-agent}" --timeout=60s >/dev/null 2>&1; then
  EV tailscale_up "{\"succeeded\":true,\"ip\":\"$(tailscale --socket="$TS_SOCK" ip -4 2>/dev/null | head -1)\"}"
else
  EV tailscale_up '{"succeeded":false,"note":"local Gemma unavailable; cloud routing continues"}'
fi

# processes below never see secrets they don't need
CLEAN="env -u TAILSCALE_AUTHKEY -u GOOGLE_TOKEN_JSON"

# ---- 6. hybrid router (needs only the NVIDIA key)
$CLEAN -u TELEGRAM_BOT_TOKEN -u API_SERVER_KEY /opt/router-venv/bin/python "$APP/router/a3_router.py" &
ROUTER_PID=$!

# ---- 7. grader web UI on $PORT -> Hermes API server on 127.0.0.1:$HERMES_PORT
$CLEAN -u NVIDIA_API_KEY -u TELEGRAM_BOT_TOKEN -u API_SERVER_KEY python3 "$APP/container/web_ui.py" &
WEB_PID=$!

# ---- 8. Hermes gateway (Telegram + API server + cron scheduler)
sleep 2
$CLEAN -u NVIDIA_API_KEY hermes --version 2>/dev/null | head -1 | sed 's/^/{"component":"a3-lifecycle","kind":"hermes_version","version":"/; s/$/"}/'
$CLEAN -u NVIDIA_API_KEY hermes gateway run &
AGENT_PID=$!
EV services_started "{\"router\":$ROUTER_PID,\"web\":$WEB_PID,\"hermes\":$AGENT_PID}"

# ---- 9. idempotent cron job registration + periodic state backups + tailscale watchdog
sh "$APP/container/register_jobs.sh" &
$SYNC loop "${BACKUP_INTERVAL_S:-600}" &
BACKUP_PID=$!
(
  while sleep 60; do
    st=$(tailscale --socket="$TS_SOCK" status --json 2>/dev/null | python3 -c 'import sys,json;print(json.load(sys.stdin).get("BackendState",""))' 2>/dev/null)
    if [ "$st" != "Running" ]; then
      EV tailscale_repair "{\"backendState\":\"$st\"}"
      tailscale --socket="$TS_SOCK" up --hostname="${TAILSCALE_HOSTNAME:-a3-cloud-agent}" --timeout=30s >/dev/null 2>&1
    fi
  done
) &
WATCH_PID=$!

shutdown() {
  EV shutdown_signal '{"note":"SIGTERM: final backup then stop"}'
  kill -TERM "$AGENT_PID" 2>/dev/null; wait "$AGENT_PID" 2>/dev/null
  $SYNC backup shutdown
  kill -TERM "$ROUTER_PID" "$WEB_PID" "$BACKUP_PID" "$WATCH_PID" "$TS_PID" 2>/dev/null
  EV container_stop '{"reason":"sigterm"}'
  exit 0
}
trap shutdown TERM INT

while kill -0 "$AGENT_PID" 2>/dev/null && kill -0 "$ROUTER_PID" 2>/dev/null && kill -0 "$WEB_PID" 2>/dev/null; do
  sleep 5
done
EV process_exit '{"succeeded":false,"note":"a core process exited; container will restart"}'
$SYNC backup process_exit
kill -TERM "$AGENT_PID" "$ROUTER_PID" "$WEB_PID" "$BACKUP_PID" "$WATCH_PID" "$TS_PID" 2>/dev/null
exit 1
