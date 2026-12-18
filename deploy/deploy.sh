#!/bin/sh
# Deploy (or update) the Cloud Run INSTANCE with the last built image.
# Usage (from the project root):  sh deploy/deploy.sh
set -eu
set -a; . "$HOME/a3-private/gcp.env"; set +a
IMAGE="$(cat "$HOME/a3-private/last_image")"
TG_USER="$(grep '^TELEGRAM_ALLOWED_USERS=' "$HOME/a3-private/secrets.env" | cut -d= -f2- | tr -d '[:space:]')"
ENVF="$(mktemp)"
cat > "$ENVF" <<YAML
TELEGRAM_ALLOWED_USERS: "$TG_USER"
A3_RECIPIENT_ALLOWLIST: "$RECIPIENT_ALLOWLIST"
A3_CALENDAR_NAME: "A3 Test Calendar"
OLLAMA_URL: "http://$LAPTOP_TS_IP:11434"
LOCAL_MODEL: "gemma4-a3:e2b"
CLOUD_MODEL: "nvidia/nemotron-3.5-lightning-30b-a3b"
CLOUD_BACKUP_MODEL: "nvidia/nemotron-3-ultra-550b-a55b"
PRIVATE_WHEN_LOCAL_DOWN: "held"
A3_IMAGE_TAG: "${IMAGE##*:}"
YAML
gcloud beta run instances deploy "$INSTANCE" \
  --project "$PROJECT_ID" --region "$REGION" \
  --image "$IMAGE" \
  --service-account "$SA_EMAIL" \
  --cpu 1 --memory 1Gi --port 8080 \
  --no-invoker-iam-check \
  --env-vars-file "$ENVF" \
  --set-secrets "NVIDIA_API_KEY=nvidia-api-key:latest,TELEGRAM_BOT_TOKEN=telegram-bot-token:latest,TAILSCALE_AUTHKEY=tailscale-authkey:latest,API_SERVER_KEY=api-server-key:latest,GOOGLE_TOKEN_JSON=google-token:latest" \
  --clear-volumes --clear-volume-mounts \
  --add-volume "name=state,type=cloud-storage,bucket=$BUCKET,mount-options=uid=1000;gid=1000;file-mode=600;dir-mode=700" \
  --add-volume-mount "volume=state,mount-path=/mnt/agent-state"
rm -f "$ENVF"
gcloud beta run instances describe "$INSTANCE" --project "$PROJECT_ID" --region "$REGION" \
  --format="value(status.url,uri,status.uri)" 2>/dev/null || true
