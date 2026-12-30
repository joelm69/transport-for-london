#!/bin/sh
# Builds and deploys the tfl-snapshots Cloud Run service and the Cloud Scheduler job that calls
# it every 5 minutes. Replaced the VM's collectors on 2026-12-30. Run: sh deploy/snapshots/deploy.sh
#
# A service, not a job: jobs are billed for at least a minute a run, a service only for the few
# seconds a snapshot takes, which stays in the free tier. Only the scheduler's service account
# may call it. One instance, one request at a time: snapshots share one state object.
set -eu

PROJECT=transport-for-london-511318
REGION=us-central1
SERVICE=tfl-snapshots
SERVICE_ACCOUNT=tfl-pipeline-sa@$PROJECT.iam.gserviceaccount.com
ROOT=$(cd "$(dirname "$0")/../.." && pwd)

CONTEXT=$(mktemp -d)
trap 'rm -rf "$CONTEXT"' EXIT
cp "$ROOT/deploy/snapshots/Dockerfile" "$CONTEXT/"
for path in src/__init__.py src/clients src/collectors src/deduplication src/storage src/validation \
            config scripts/snapshot_service.py; do
    [ -e "$ROOT/$path" ] || continue
    mkdir -p "$CONTEXT/$(dirname "$path")"
    cp -R "$ROOT/$path" "$CONTEXT/$path"
done
find "$CONTEXT" -name __pycache__ -prune -exec rm -rf {} +

gcloud run deploy "$SERVICE" \
    --project "$PROJECT" --region "$REGION" --source "$CONTEXT" --quiet \
    --service-account "$SERVICE_ACCOUNT" --no-allow-unauthenticated \
    --set-secrets "TFL_API_KEY=tfl-api-key:latest" \
    --cpu 1 --memory 512Mi --cpu-throttling --concurrency 1 \
    --min-instances 0 --max-instances 1 --timeout 150

gcloud run services add-iam-policy-binding "$SERVICE" --project "$PROJECT" --region "$REGION" \
    --member "serviceAccount:$SERVICE_ACCOUNT" --role roles/run.invoker --quiet >/dev/null

URL=$(gcloud run services describe "$SERVICE" --project "$PROJECT" --region "$REGION" --format "value(status.url)")
VERB=create
gcloud scheduler jobs describe tfl-snapshots-every-5-min --project "$PROJECT" --location "$REGION" \
    >/dev/null 2>&1 && VERB=update
gcloud scheduler jobs $VERB http tfl-snapshots-every-5-min --project "$PROJECT" --location "$REGION" \
    --schedule "*/5 * * * *" --time-zone Etc/UTC --uri "$URL/" --http-method POST \
    --oidc-service-account-email "$SERVICE_ACCOUNT" --oidc-token-audience "$URL" --attempt-deadline 180s
