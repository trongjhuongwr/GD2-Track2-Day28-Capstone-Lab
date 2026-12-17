#!/bin/sh
set -eu

printf "%s" "${QDRANT_API_KEY:-}" > /tmp/qdrant_api_key
chmod 600 /tmp/qdrant_api_key
printf "%s" "${LITELLM_MASTER_KEY:-}" > /tmp/litellm_api_key
chmod 600 /tmp/litellm_api_key

exec /bin/prometheus \
  --config.file=/etc/prometheus/prometheus.yml \
  --storage.tsdb.path=/prometheus \
  --web.enable-lifecycle
