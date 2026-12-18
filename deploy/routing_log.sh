#!/bin/sh
# Routing log for the video (last 30 min, newest first). Adapted from the course's
# Hermes routing_log.sh — same filter and fields (our router writes them to Cloud Logging).
set -a; . "$HOME/a3-private/gcp.env"; set +a
gcloud logging read \
  'jsonPayload.kind="route_decision" OR jsonPayload.kind="route_result" OR jsonPayload.kind="model_call"' \
  --project="$PROJECT_ID" --freshness=30m --order=desc --limit=30 \
  --format='table(timestamp.date("%H:%M:%S"), jsonPayload.kind, jsonPayload.requestId, jsonPayload.target, jsonPayload.servedModel, jsonPayload.reason, jsonPayload.succeeded, jsonPayload.latencyMs)'
