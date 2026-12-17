#!/usr/bin/env bash
set -euo pipefail

CONNECT_URL="${CONNECT_URL:-http://connect:8083}"
CONNECTOR_NAME="day28-postgres-cdc"

if [ -z "${CDC_PASSWORD:-}" ]; then
  echo "ERROR: CDC_PASSWORD is not set" >&2
  exit 1
fi

echo "Waiting for Debezium Connect at ${CONNECT_URL}..."
for i in $(seq 1 60); do
  if curl -sf "${CONNECT_URL}/connectors" >/dev/null 2>&1; then
    break
  fi
  if [ "$i" -eq 60 ]; then
    echo "ERROR: Debezium Connect did not become ready in time" >&2
    exit 1
  fi
  sleep 2
done

EXISTING_STATUS=$(curl -sf "${CONNECT_URL}/connectors/${CONNECTOR_NAME}/status" || true)
if echo "${EXISTING_STATUS}" | grep -q '"state":"RUNNING"' && echo "${EXISTING_STATUS}" | grep -q '"tasks":\[{.*"state":"RUNNING"'; then
  echo "Connector ${CONNECTOR_NAME} and task are already RUNNING; skipping PUT."
  exit 0
fi

PAYLOAD=$(cat <<EOF
{
  "connector.class": "io.debezium.connector.postgresql.PostgresConnector",
  "tasks.max": "1",
  "database.hostname": "postgres",
  "database.port": "5432",
  "database.user": "cdc",
  "database.password": "${CDC_PASSWORD}",
  "database.dbname": "capstone",
  "topic.prefix": "vin",
  "plugin.name": "pgoutput",
  "publication.name": "day28_publication",
  "publication.autocreate.mode": "disabled",
  "slot.name": "day28_slot",
  "table.include.list": "crm.accounts,erp.orders,erp.credit_requests",
  "snapshot.mode": "initial",
  "tombstones.on.delete": "true",
  "decimal.handling.mode": "double",
  "time.precision.mode": "connect",
  "key.converter": "org.apache.kafka.connect.json.JsonConverter",
  "value.converter": "org.apache.kafka.connect.json.JsonConverter",
  "key.converter.schemas.enable": "false",
  "value.converter.schemas.enable": "false"
}
EOF
)

HTTP_CODE=$(curl -sS -o /tmp/register_cdc_resp.json -w "%{http_code}" \
  -X PUT \
  -H "Content-Type: application/json" \
  -d "${PAYLOAD}" \
  "${CONNECT_URL}/connectors/${CONNECTOR_NAME}/config")

if [ "$HTTP_CODE" -lt 200 ] || [ "$HTTP_CODE" -ge 300 ]; then
  echo "ERROR: Failed to register connector (HTTP ${HTTP_CODE})" >&2
  cat /tmp/register_cdc_resp.json >&2 || true
  exit 1
fi

echo "Waiting for connector ${CONNECTOR_NAME} to enter RUNNING state..."
for i in $(seq 1 45); do
  STATUS_JSON=$(curl -sf "${CONNECT_URL}/connectors/${CONNECTOR_NAME}/status" || true)
  if echo "${STATUS_JSON}" | grep -q '"state":"RUNNING"' && echo "${STATUS_JSON}" | grep -q '"tasks":\[{.*"state":"RUNNING"'; then
    echo "Connector ${CONNECTOR_NAME} is RUNNING."
    exit 0
  fi
  sleep 2
done

echo "ERROR: Connector ${CONNECTOR_NAME} did not reach RUNNING state" >&2
curl -sS "${CONNECT_URL}/connectors/${CONNECTOR_NAME}/status" >&2 || true
exit 1
