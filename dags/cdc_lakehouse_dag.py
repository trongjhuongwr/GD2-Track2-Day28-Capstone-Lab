"""Airflow DAG: CDC -> Bronze -> Silver -> Contract -> Gold -> Publish."""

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
        with urllib.request.urlopen(req, timeout=180) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body)
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        if exc.code == 422:
            raise AirflowFailException(f"Contract check failed (HTTP 422): {err_body}") from exc
        raise RuntimeError(f"Pipeline step {step} failed with HTTP {exc.code}: {err_body}") from exc


def _step_bronze(**context: Any) -> bool:
    result = _call_pipeline_step("bronze", **context)
    return bool(result.get("changed", False))


def _step(name: str):
    def _runner(**context: Any) -> dict[str, Any]:
        return _call_pipeline_step(name, **context)

    return _runner


with DAG(
    dag_id="cdc_lakehouse_pipeline",
    description="CDC to Bronze, Silver, ODCS Contract, Gold, and Postgres serving publish",
    schedule="* * * * *",
    start_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
    catchup=False,
    max_active_runs=1,
    default_args={
        "owner": "vin-day28",
        "retries": 2,
        "retry_delay": timedelta(seconds=15),
    },
    tags=["day28", "cdc", "lakehouse"],
) as dag:
    cdc_to_bronze = ShortCircuitOperator(
        task_id="cdc_to_bronze",
        python_callable=_step_bronze,
    )

    bronze_to_silver = PythonOperator(
        task_id="bronze_to_silver",
        python_callable=_step("silver"),
    )

    contract_check = PythonOperator(
        task_id="contract_check",
        python_callable=_step("contract"),
    )

    silver_to_gold = PythonOperator(
        task_id="silver_to_gold",
        python_callable=_step("gold"),
    )

    publish = PythonOperator(
        task_id="publish",
        python_callable=_step("publish"),
    )

    cdc_to_bronze >> bronze_to_silver >> contract_check >> silver_to_gold >> publish
