#!/usr/bin/env bash
set -euo pipefail

# Incoming arguments
JOB=${1:-}
NAMESPACE=${2:-}
PROJECT=${3:-}
RENOVATE_OPERATOR_WEBHOOK_URL=${4:-}

# URL encode the project name
PROJECT=$(echo "${PROJECT}" | jq -Rr @uri)

# The operator's webhook API requires a bearer token (RenovateJob
# spec.webhook.authentication). The token reaches curl on stdin (-H @-), not
# argv, and there is no `-v`: verbose mode would print the Authorization
# header into the pod log.
printf 'Authorization: Bearer %s\n' "${RENOVATE_WEBHOOK_TOKEN:?RENOVATE_WEBHOOK_TOKEN is not set}" |
  curl -sS --fail-with-body -X POST -H @- \
    "${RENOVATE_OPERATOR_WEBHOOK_URL}/webhook/v1/schedule?job=${JOB}&namespace=${NAMESPACE}&project=${PROJECT}"
