#!/bin/sh
# WhatsApp worker cron — the one-liner an external cron calls.
# BACKEND_URL and JOBS_RUN_SECRET must be set in the caller's environment
# (cron-job.org, Railway Cron, or a crontab). One call every 5-10 minutes
# runs due jobs, drains pending webhook events (agent fan-out) and
# delivers queued WhatsApp messages for every clinic.
#
#   BACKEND_URL=https://backend-production-b97c4a17.up.railway.app \
#   JOBS_RUN_SECRET='<secret from Railway variables>' \
#   sh scripts/whatsapp-cron.sh
#
# Exit code is curl's: non-zero means the backend was not reached at all.
# A 200 with per-clinic counts is printed; check "whatsapp.sent" there.
set -eu
: "${BACKEND_URL:?BACKEND_URL is not set}"
: "${JOBS_RUN_SECRET:?JOBS_RUN_SECRET is not set}"
curl -fsS -X POST "$BACKEND_URL/api/jobs/run" \
  -H "x-jobs-secret: $JOBS_RUN_SECRET" \
  -H "Content-Type: application/json" \
  -d '{}'
echo
