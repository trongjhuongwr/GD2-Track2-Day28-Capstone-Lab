"""Airflow DAG: Policy JSON -> Bronze -> Silver -> Contract -> Embed -> Qdrant."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

from airflow import DAG
from airflow.exceptions import AirflowFailException
from airflow.operators.python import PythonOperator, ShortCircuitOperator

PIPELINE_URL = os.environ.get("PIPELINE_URL", "http://pipeline:8000").rstrip("/")
PIPELINE_TOKEN = os.environ.get("PIPELINE_TOKEN", "")


def _call_pipeline_step(step: str, **context: Any) -> dict[str, Any]:
    run_id = str(context.get("run_id", "manual"))
    url = f"{PIPELINE_URL}/steps/{step}"
    payload = json.dumps({"airflow_run_id": run_id}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {PIPELINE_TOKEN}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        if exc.code == 422:
            raise AirflowFailException(f"Docs contract check failed (HTTP 422): {err_body}") from exc
        raise RuntimeError(f"Docs step {step} failed with HTTP {exc.code}: {err_body}") from exc


def _docs_bronze(**context: Any) -> bool:
    result = _call_pipeline_step("docs_bronze", **context)
    return bool(result.get("changed", False))


def _step(name: str):
    def _runner(**context: Any) -> dict[str, Any]:
        return _call_pipeline_step(name, **context)

    return _runner


with DAG(
    dag_id="docs_qdrant_pipeline",
    description="Policy documents ingestion to Delta Silver, ODCS contract, and Qdrant",
    schedule="*/10 * * * *",
    start_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
    catchup=False,
    max_active_runs=1,
    default_args={
        "owner": "vin-day28",
        "retries": 2,
        "retry_delay": timedelta(seconds=30),
    },
    tags=["day28", "docs", "qdrant"],
) as dag:
    docs_bronze = ShortCircuitOperator(
        task_id="docs_bronze",
        python_callable=_docs_bronze,
    )

    docs_silver = PythonOperator(
        task_id="docs_silver",
        python_callable=_step("docs_silver"),
    )

    docs_contract = PythonOperator(
        task_id="docs_contract",
        python_callable=_step("docs_contract"),
    )

    docs_embed = PythonOperator(
        task_id="docs_embed",
        python_callable=_step("docs_embed"),
    )

    docs_bronze >> docs_silver >> docs_contract >> docs_embed
