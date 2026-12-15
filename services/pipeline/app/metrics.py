"""Prometheus metrics for the Lakehouse pipeline service."""

from prometheus_client import Counter, Gauge

PIPELINE_STEPS_TOTAL = Counter(
    "day28_pipeline_steps_total",
    "Total pipeline step executions by step and outcome.",
    ["step", "outcome"],
)

PIPELINE_GOLD_VERSION = Gauge(
    "day28_pipeline_gold_version",
    "Latest published Gold table version.",
)

PIPELINE_PUBLISHED_SECONDS = Gauge(
    "day28_pipeline_published_seconds",
    "Unix timestamp of the latest Gold publication.",
)

PIPELINE_CDC_DELAY_SECONDS = Gauge(
    "day28_pipeline_cdc_delay_seconds",
    "Observed CDC end-to-end delay in seconds at publish time.",
)

PIPELINE_CONTRACT_FAILURES_TOTAL = Counter(
    "day28_pipeline_contract_failures_total",
    "Total malformed envelopes or contract check failures.",
    ["stage"],
)
