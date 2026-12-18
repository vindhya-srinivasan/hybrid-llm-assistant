#!/bin/sh
# Reversible cloud rate-limit simulation. The router checks for this flag file on the
# bucket on every request and treats NVIDIA NIM as HTTP 429 while it exists.
#   sh deploy/simulate_429.sh on    -> next cloud-bound tasks fall back to local Gemma
#   sh deploy/simulate_429.sh off   -> normal routing
set -eu
set -a; . "$HOME/a3-private/gcp.env"; set +a
case "${1:-}" in
  on)  printf 'simulated 429 since %s\n' "$(date -u +%FT%TZ)" | gcloud storage cp - "gs://$BUCKET/control/simulate_cloud_429" && echo "simulation ON";;
  off) gcloud storage rm "gs://$BUCKET/control/simulate_cloud_429" && echo "simulation OFF";;
  *)   echo "usage: $0 on|off"; exit 2;;
esac
