#!/bin/sh
# Export 48-hour evidence from Cloud Logging + the bucket journal.
# Usage: sh deploy/export_evidence.sh 2026-11-16T04:00:00Z 2026-11-18T04:30:00Z
set -eu
set -a; . "$HOME/a3-private/gcp.env"; set +a
START="$1"; END="$2"; OUT="evidence"; mkdir -p "$OUT"
F="timestamp>=\"$START\" AND timestamp<=\"$END\""
gcloud logging read "$F AND jsonPayload.kind=\"heartbeat\"" --project "$PROJECT_ID" --order=asc --limit=100000 \
  --format='csv(timestamp,jsonPayload.uptimeS,jsonPayload.localUp,jsonPayload.cloudRateLimited,jsonPayload.counts)' > "$OUT/heartbeats.csv"
gcloud logging read "$F AND (jsonPayload.kind=\"route_decision\" OR jsonPayload.kind=\"model_call\" OR jsonPayload.kind=\"route_result\")" \
  --project "$PROJECT_ID" --order=asc --limit=100000 \
  --format='csv(timestamp,jsonPayload.kind,jsonPayload.requestId,jsonPayload.target,jsonPayload.servedModel,jsonPayload.reason,jsonPayload.succeeded,jsonPayload.latencyMs)' > "$OUT/routing.csv"
gcloud logging read "$F AND (jsonPayload.component=\"a3-state\" OR jsonPayload.component=\"a3-isolation\" OR jsonPayload.kind=\"local_health\" OR jsonPayload.kind=\"router_start\")" \
  --project "$PROJECT_ID" --order=asc --limit=100000 --format=json > "$OUT/lifecycle.json"
gcloud logging read "$F AND textPayload:\"cron\"" --project "$PROJECT_ID" --order=asc --limit=100000 \
  --format='csv(timestamp,textPayload)' > "$OUT/cron_text.csv" || true
gcloud storage cp "gs://$BUCKET/journal/lifecycle.jsonl" "$OUT/bucket_lifecycle.jsonl" || true
wc -l "$OUT"/*
echo "Exported $START .. $END into $OUT/"
