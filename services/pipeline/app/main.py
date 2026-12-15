"""FastAPI server for the Vin Day-28 Lakehouse Pipeline service."""

from __future__ import annotations

import hmac
from typing import Any

import duckdb
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel

from app.cdc_steps import (
    ContractViolationError,
    run_bronze,
    run_contract,
    run_gold,
    run_publish,
    run_silver,
)
from app.config import Settings, load_settings
from app.docs_steps import (
    run_docs_bronze,
    run_docs_contract,
    run_docs_embed,
    run_docs_silver,
)
from app.lineage import LineageTracker
from app.storage import LakeStorage

app = FastAPI(title="Vin Day-28 Lakehouse Pipeline", version="1.0.0")


class StepRequest(BaseModel):
    airflow_run_id: str = "manual"


def _get_settings() -> Settings:
    return load_settings()


def _get_storage(settings: Settings) -> LakeStorage:
    return LakeStorage(
        bucket=settings.minio_bucket,
        endpoint_url=settings.minio_endpoint,
        access_key=settings.minio_access_key,
        secret_key=settings.minio_secret_key,
    )


def require_bearer_token(
    authorization: str | None = Header(default=None),
    settings: Settings = Depends(_get_settings),
) -> None:
    if not settings.pipeline_token:
        raise HTTPException(status_code=500, detail="PIPELINE_TOKEN is not configured")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    provided = authorization.removeprefix("Bearer ").strip()
    if not hmac.compare_digest(provided, settings.pipeline_token):
        raise HTTPException(status_code=403, detail="Invalid bearer token")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/metrics")
def metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/steps/{step_name}", dependencies=[Depends(require_bearer_token)])
def execute_step(
    step_name: str,
    body: StepRequest,
    settings: Settings = Depends(_get_settings),
) -> Any:
    storage = _get_storage(settings)
    lineage = LineageTracker(storage)
    dispatch = {
        "bronze": run_bronze,
        "silver": run_silver,
        "contract": run_contract,
        "gold": run_gold,
        "publish": run_publish,
        "docs_bronze": run_docs_bronze,
        "docs_silver": run_docs_silver,
        "docs_contract": run_docs_contract,
        "docs_embed": run_docs_embed,
    }
    handler = dispatch.get(step_name)
    if handler is None:
        raise HTTPException(status_code=404, detail=f"Unknown step: {step_name}")

    try:
        return handler(settings, storage, lineage, body.airflow_run_id)
    except ContractViolationError as exc:
        return JSONResponse(
            status_code=422,
            content={"message": exc.message, "failed": exc.failed},
        )


@app.get("/publication", dependencies=[Depends(require_bearer_token)])
def get_publication(settings: Settings = Depends(_get_settings)) -> dict[str, Any]:
    storage = _get_storage(settings)
    manifest = storage.read_json("manifests/latest.json")
    if manifest is None:
        raise HTTPException(status_code=404, detail="No Gold publication manifest found yet")
    return manifest


@app.get("/facts/{account_id}", dependencies=[Depends(require_bearer_token)])
def get_account_fact(
    account_id: str,
    settings: Settings = Depends(_get_settings),
) -> dict[str, Any]:
    storage = _get_storage(settings)
    manifest = storage.read_json("manifests/latest.json")
    if manifest is None:
        raise HTTPException(status_code=404, detail="Gold has not been published yet")
    gold_tbl = storage.read_delta_arrow("gold/account_facts")
    if gold_tbl is None:
        raise HTTPException(status_code=404, detail="gold/account_facts table does not exist")

    con = duckdb.connect(database=":memory:")
    try:
        con.register("af", gold_tbl)
        rel = con.execute("SELECT * FROM af WHERE account_id = ?", [account_id]).fetch_arrow_table()
        rows = rel.to_pylist()
        if not rows:
            raise HTTPException(status_code=404, detail=f"Account {account_id} not found in Gold")
        fact = rows[0]
        fact["gold_version"] = manifest["gold_version"]
        return fact
    finally:
        con.close()


@app.get("/gold/region_summary", dependencies=[Depends(require_bearer_token)])
def get_region_summary(settings: Settings = Depends(_get_settings)) -> dict[str, Any]:
    storage = _get_storage(settings)
    manifest = storage.read_json("manifests/latest.json")
    if manifest is None:
        raise HTTPException(status_code=404, detail="Gold has not been published yet")
    summary_tbl = storage.read_delta_arrow("gold/region_summary")
    if summary_tbl is None:
        raise HTTPException(status_code=404, detail="gold/region_summary table does not exist")
    return {
        "gold_version": manifest["gold_version"],
        "regions": summary_tbl.to_pylist(),
    }


@app.get("/tables", dependencies=[Depends(require_bearer_token)])
def get_tables(settings: Settings = Depends(_get_settings)) -> dict[str, Any]:
    storage = _get_storage(settings)
    table_names = [
        "bronze/cdc",
        "silver/accounts",
        "silver/orders",
        "silver/credit_requests",
        "gold/account_facts",
        "gold/region_summary",
        "bronze/documents",
        "silver/documents",
    ]
    return {"tables": [storage.delta_table_info(name) for name in table_names]}


@app.get("/lineage/events", dependencies=[Depends(require_bearer_token)])
def get_lineage_events(
    limit: int = Query(default=20, ge=1, le=200),
    settings: Settings = Depends(_get_settings),
) -> dict[str, Any]:
    storage = _get_storage(settings)
    lineage = LineageTracker(storage)
    return {"events": lineage.list_recent(limit=limit)}
