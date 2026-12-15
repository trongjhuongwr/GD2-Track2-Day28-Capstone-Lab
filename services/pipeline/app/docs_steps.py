"""Documents -> Bronze -> Silver -> Contract -> Embed -> Qdrant pipeline steps."""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timezone
from typing import Any

import duckdb
import httpx
import pyarrow as pa

from app.cdc_steps import ContractViolationError, evaluate_contract_duckdb
from app.config import Settings
from app.lineage import LineageTracker
from app.metrics import PIPELINE_CONTRACT_FAILURES_TOTAL, PIPELINE_STEPS_TOTAL
from app.storage import LakeStorage

DOCS_BRONZE_SCHEMA = pa.schema(
    [
        ("id", pa.string()),
        ("title", pa.string()),
        ("category", pa.string()),
        ("min_role", pa.string()),
        ("content", pa.string()),
        ("revision", pa.string()),
        ("active", pa.bool_()),
        ("ingested_at_ms", pa.int64()),
    ]
)

DOCS_SILVER_SCHEMA = pa.schema(
    [
        ("id", pa.string()),
        ("title", pa.string()),
        ("category", pa.string()),
        ("min_role", pa.string()),
        ("content", pa.string()),
        ("revision", pa.string()),
    ]
)

EXPECTED_VECTOR_DIM = 384
EMBED_BATCH_SIZE = 16


def _doc_revision(doc: dict[str, Any]) -> str:
    canonical = json.dumps(
        {
            "id": doc.get("id", ""),
            "title": doc.get("title", ""),
            "category": doc.get("category", ""),
            "min_role": doc.get("min_role", ""),
            "content": doc.get("content", ""),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _deterministic_point_id(doc_id: str) -> int:
    digest = hashlib.sha256(doc_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") & ((1 << 63) - 1)


def run_docs_bronze(
    settings: Settings,
    storage: LakeStorage,
    lineage: LineageTracker,
    airflow_run_id: str,
) -> dict[str, Any]:
    run_id = lineage.emit(
        event_type="START",
        job_name="docs_bronze",
        airflow_run_id=airflow_run_id,
        inputs=[str(settings.docs_json_path)],
    )
    try:
        docs_raw = json.loads(settings.docs_json_path.read_text(encoding="utf-8"))
        existing = storage.read_delta_arrow("bronze/documents")

        current_active_revs: dict[str, str] = {}
        if existing is not None and existing.num_rows > 0:
            con = duckdb.connect(database=":memory:")
            try:
                con.register("bd", existing)
                rows = con.execute(
                    """
                    SELECT id, revision, active
                    FROM (
                        SELECT id, revision, active,
                               ROW_NUMBER() OVER (PARTITION BY id ORDER BY ingested_at_ms DESC) AS rn
                        FROM bd
                    ) t
                    WHERE rn = 1
                    """
                ).fetchall()
                for doc_id, rev, is_active in rows:
                    if is_active:
                        current_active_revs[str(doc_id)] = str(rev)
            finally:
                con.close()

        now_ms = int(time.time() * 1000)
        to_append: list[dict[str, Any]] = []
        incoming_ids: set[str] = set()

        for doc in docs_raw:
            doc_id = str(doc.get("id", ""))
            incoming_ids.add(doc_id)
            rev = _doc_revision(doc)
            if current_active_revs.get(doc_id) != rev:
                to_append.append(
                    {
                        "id": doc_id,
                        "title": str(doc.get("title", "")),
                        "category": str(doc.get("category", "")),
                        "min_role": str(doc.get("min_role", "")),
                        "content": str(doc.get("content", "")),
                        "revision": rev,
                        "active": True,
                        "ingested_at_ms": now_ms,
                    }
                )

        # Record deletions if a previously active document was removed from documents.json
        for removed_id in sorted(set(current_active_revs.keys()) - incoming_ids):
            to_append.append(
                {
                    "id": removed_id,
                    "title": "",
                    "category": "",
                    "min_role": "",
                    "content": "",
                    "revision": "deleted",
                    "active": False,
                    "ingested_at_ms": now_ms,
                }
            )

        if to_append:
            tbl = pa.Table.from_pylist(to_append, schema=DOCS_BRONZE_SCHEMA)
            storage.write_delta_arrow("bronze/documents", tbl, mode="append")

        changed = len(to_append) > 0
        lineage.emit(
            event_type="COMPLETE",
            job_name="docs_bronze",
            airflow_run_id=airflow_run_id,
            ol_run_id=run_id,
            inputs=[str(settings.docs_json_path)],
            outputs=[("bronze/documents", len(to_append))],
        )
        PIPELINE_STEPS_TOTAL.labels(step="docs_bronze", outcome="ok").inc()
        return {"step": "docs_bronze", "changed": changed, "rows": len(to_append)}
    except Exception as exc:
        PIPELINE_STEPS_TOTAL.labels(step="docs_bronze", outcome="failed").inc()
        lineage.emit(
            event_type="FAIL",
            job_name="docs_bronze",
            airflow_run_id=airflow_run_id,
            ol_run_id=run_id,
            error_message=str(exc),
        )
        raise


def run_docs_silver(
    settings: Settings,
    storage: LakeStorage,
    lineage: LineageTracker,
    airflow_run_id: str,
) -> dict[str, Any]:
    run_id = lineage.emit(
        event_type="START",
        job_name="docs_silver",
        airflow_run_id=airflow_run_id,
        inputs=["bronze/documents"],
    )
    try:
        bronze_docs = storage.read_delta_arrow("bronze/documents")
        if bronze_docs is None or bronze_docs.num_rows == 0:
            silver_docs = pa.Table.from_pylist([], schema=DOCS_SILVER_SCHEMA)
        else:
            con = duckdb.connect(database=":memory:")
            try:
                con.register("bd", bronze_docs)
                silver_docs = con.execute(
                    """
                    SELECT id, title, category, min_role, content, revision
                    FROM (
                        SELECT
                            id, title, category, min_role, content, revision, active,
                            ROW_NUMBER() OVER (PARTITION BY id ORDER BY ingested_at_ms DESC) AS rn
                        FROM bd
                    ) t
                    WHERE rn = 1 AND active = TRUE
                    ORDER BY id
                    """
                ).fetch_arrow_table()
            finally:
                con.close()

        storage.write_delta_arrow("silver/documents", silver_docs, mode="overwrite")
        lineage.emit(
            event_type="COMPLETE",
            job_name="docs_silver",
            airflow_run_id=airflow_run_id,
            ol_run_id=run_id,
            inputs=["bronze/documents"],
            outputs=[("silver/documents", silver_docs.num_rows)],
        )
        PIPELINE_STEPS_TOTAL.labels(step="docs_silver", outcome="ok").inc()
        return {"step": "docs_silver", "changed": True, "rows": silver_docs.num_rows}
    except Exception as exc:
        PIPELINE_STEPS_TOTAL.labels(step="docs_silver", outcome="failed").inc()
        lineage.emit(
            event_type="FAIL",
            job_name="docs_silver",
            airflow_run_id=airflow_run_id,
            ol_run_id=run_id,
            error_message=str(exc),
        )
        raise


def run_docs_contract(
    settings: Settings,
    storage: LakeStorage,
    lineage: LineageTracker,
    airflow_run_id: str,
) -> dict[str, Any]:
    run_id = lineage.emit(
        event_type="START",
        job_name="docs_contract",
        airflow_run_id=airflow_run_id,
        inputs=["silver/documents"],
    )
    try:
        silver_docs = storage.read_delta_arrow("silver/documents") or pa.Table.from_pylist(
            [], schema=DOCS_SILVER_SCHEMA
        )
        ok, results, failed = evaluate_contract_duckdb(
            settings.contracts_dir / "docs_contract.yaml",
            {"silver_documents": silver_docs},
        )
        report = {
            "airflow_run_id": airflow_run_id,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "ok": ok,
            "checks_total": len(results),
            "failed_count": len(failed),
            "results": results,
        }
        safe_slug = re.sub(r"[^A-Za-z0-9._-]+", "_", airflow_run_id)
        storage.write_json(f"contracts/docs_{safe_slug}.json", report)
        storage.write_json("contracts/docs_latest.json", report)

        if not ok:
            PIPELINE_CONTRACT_FAILURES_TOTAL.labels(stage="docs_contract").inc(len(failed))
            storage.write_json(
                f"quarantine/docs_contract_{safe_slug}.json",
                {"airflow_run_id": airflow_run_id, "failed": failed},
            )
            PIPELINE_STEPS_TOTAL.labels(step="docs_contract", outcome="failed").inc()
            lineage.emit(
                event_type="FAIL",
                job_name="docs_contract",
                airflow_run_id=airflow_run_id,
                ol_run_id=run_id,
                error_message=f"Docs contract failed: {[f['name'] for f in failed]}",
            )
            raise ContractViolationError(
                message="Documents contract validation failed; Qdrant upsert blocked.",
                failed=failed,
            )

        lineage.emit(
            event_type="COMPLETE",
            job_name="docs_contract",
            airflow_run_id=airflow_run_id,
            ol_run_id=run_id,
            inputs=["silver/documents"],
            outputs=[("contracts/docs_latest.json", len(results))],
        )
        PIPELINE_STEPS_TOTAL.labels(step="docs_contract", outcome="ok").inc()
        return {"step": "docs_contract", "changed": True, "ok": True, "checks": len(results)}
    except ContractViolationError:
        raise
    except Exception as exc:
        PIPELINE_STEPS_TOTAL.labels(step="docs_contract", outcome="failed").inc()
        lineage.emit(
            event_type="FAIL",
            job_name="docs_contract",
            airflow_run_id=airflow_run_id,
            ol_run_id=run_id,
            error_message=str(exc),
        )
        raise


def _ensure_qdrant_collection(client: httpx.Client, qdrant_url: str, headers: dict[str, str]) -> None:
    resp = client.get(f"{qdrant_url}/collections/docs", headers=headers)
    if resp.status_code == 404:
        create_resp = client.put(
            f"{qdrant_url}/collections/docs",
            headers=headers,
            json={"vectors": {"size": EXPECTED_VECTOR_DIM, "distance": "Cosine"}},
        )
        create_resp.raise_for_status()
    else:
        resp.raise_for_status()

    for field in ("doc_id", "category", "min_role"):
        idx_resp = client.put(
            f"{qdrant_url}/collections/docs/index",
            headers=headers,
            json={"field_name": field, "field_schema": "keyword"},
        )
        idx_resp.raise_for_status()


def _embed_texts(
    client: httpx.Client,
    embed_base: str,
    embed_key: str,
    texts: list[str],
) -> list[list[float]]:
    headers = {"Content-Type": "application/json"}
    if embed_key:
        headers["Authorization"] = f"Bearer {embed_key}"
    resp = client.post(
        f"{embed_base.rstrip('/')}/v1/embeddings",
        headers=headers,
        json={"model": "embed", "input": texts},
    )
    resp.raise_for_status()
    data = sorted(resp.json()["data"], key=lambda item: item["index"])
    vectors = [item["embedding"] for item in data]
    for vec in vectors:
        if len(vec) != EXPECTED_VECTOR_DIM:
            raise ValueError(
                f"Expected {EXPECTED_VECTOR_DIM}-dim embedding from alias 'embed', got {len(vec)}"
            )
    return vectors


def run_docs_embed(
    settings: Settings,
    storage: LakeStorage,
    lineage: LineageTracker,
    airflow_run_id: str,
) -> dict[str, Any]:
    run_id = lineage.emit(
        event_type="START",
        job_name="docs_embed",
        airflow_run_id=airflow_run_id,
        inputs=["silver/documents"],
    )
    try:
        silver_tbl = storage.read_delta_arrow("silver/documents")
        docs = silver_tbl.to_pylist() if silver_tbl is not None else []
        qdrant_headers = {"api-key": settings.qdrant_api_key, "Content-Type": "application/json"}
        qdrant_base = settings.qdrant_url.rstrip("/")

        with httpx.Client(timeout=60.0) as client:
            _ensure_qdrant_collection(client, qdrant_base, qdrant_headers)

            points: list[dict[str, Any]] = []
            for idx in range(0, len(docs), EMBED_BATCH_SIZE):
                batch = docs[idx : idx + EMBED_BATCH_SIZE]
                texts = [f"{d['title']}\n\n{d['content']}" for d in batch]
                vectors = _embed_texts(client, settings.embed_api_base, settings.embed_api_key, texts)
                for doc, vec in zip(batch, vectors):
                    points.append(
                        {
                            "id": _deterministic_point_id(doc["id"]),
                            "vector": vec,
                            "payload": {
                                "doc_id": doc["id"],
                                "id": doc["id"],
                                "title": doc["title"],
                                "category": doc["category"],
                                "min_role": doc["min_role"],
                                "content": doc["content"],
                                "revision": doc["revision"],
                            },
                        }
                    )

            if points:
                upsert_resp = client.put(
                    f"{qdrant_base}/collections/docs/points?wait=true",
                    headers=qdrant_headers,
                    json={"points": points},
                )
                upsert_resp.raise_for_status()

            # Remove stale points no longer in silver/documents
            active_point_ids = {_deterministic_point_id(d["id"]) for d in docs}
            existing_ids: list[int] = []
            next_offset = None
            while True:
                scroll_body: dict[str, Any] = {"limit": 256, "with_payload": False, "with_vector": False}
                if next_offset is not None:
                    scroll_body["offset"] = next_offset
                scroll_resp = client.post(
                    f"{qdrant_base}/collections/docs/points/scroll",
                    headers=qdrant_headers,
                    json=scroll_body,
                )
                scroll_resp.raise_for_status()
                res = scroll_resp.json().get("result", {})
                for pt in res.get("points", []):
                    existing_ids.append(pt["id"])
                next_offset = res.get("next_page_offset")
                if next_offset is None:
                    break

            stale_ids = [pid for pid in existing_ids if pid not in active_point_ids]
            if stale_ids:
                del_resp = client.post(
                    f"{qdrant_base}/collections/docs/points/delete?wait=true",
                    headers=qdrant_headers,
                    json={"points": stale_ids},
                )
                del_resp.raise_for_status()

        lineage.emit(
            event_type="COMPLETE",
            job_name="docs_embed",
            airflow_run_id=airflow_run_id,
            ol_run_id=run_id,
            inputs=["silver/documents"],
            outputs=[("qdrant:docs", len(points))],
        )
        PIPELINE_STEPS_TOTAL.labels(step="docs_embed", outcome="ok").inc()
        return {
            "step": "docs_embed",
            "changed": True,
            "upserted": len(points),
            "deleted_stale": len(stale_ids),
        }
    except Exception as exc:
        PIPELINE_STEPS_TOTAL.labels(step="docs_embed", outcome="failed").inc()
        lineage.emit(
            event_type="FAIL",
            job_name="docs_embed",
            airflow_run_id=airflow_run_id,
            ol_run_id=run_id,
            error_message=str(exc),
        )
        raise
