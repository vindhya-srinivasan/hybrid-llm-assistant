#!/bin/sh
# Build the container image with Cloud Build (linux/amd64) and push to Artifact Registry.
# Usage (from the project root):  sh deploy/build.sh
set -eu
set -a; . "$HOME/a3-private/gcp.env"; set +a
TAG="$(date +%Y%m%d-%H%M%S)"
IMAGE="$REGION-docker.pkg.dev/$PROJECT_ID/$AR_REPO/a3-agent:$TAG"
gcloud builds submit --project "$PROJECT_ID" --region "$REGION" --tag "$IMAGE" .
echo "$IMAGE" > "$HOME/a3-private/last_image"
echo "BUILT: $IMAGE"
