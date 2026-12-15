"""OpenLineage RunEvent helper for Lakehouse steps."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from app.storage import LakeStorage

PRODUCER = "https://github.com/vin-day28/pipeline"
JOB_NAMESPACE = "vin-day28-lakehouse"
SCHEMA_URL = "https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/RunEvent"


class LineageTracker:
    def __init__(self, storage: LakeStorage) -> None:
        self.storage = storage

    def emit(
        self,
        *,
        event_type: str,
        job_name: str,
        airflow_run_id: str,
        ol_run_id: str | None = None,
        inputs: list[str] | None = None,
        outputs: list[tuple[str, int]] | None = None,
        error_message: str | None = None,
    ) -> str:
        run_uuid = ol_run_id or str(uuid.uuid5(uuid.NAMESPACE_URL, f"{job_name}:{airflow_run_id}"))
        now = datetime.now(timezone.utc)
        day_prefix = now.strftime("%Y%m%d")
        ts_slug = now.strftime("%H%M%S%f")

        output_datasets = []
        for ds_name, row_count in outputs or []:
            output_datasets.append(
                {
                    "namespace": JOB_NAMESPACE,
                    "name": ds_name,
                    "facets": {
                        "outputStatistics": {
                            "_producer": PRODUCER,
                            "_schemaURL": "https://openlineage.io/spec/facets/1-0-2/OutputStatisticsOutputDatasetFacet.json",
                            "rowCount": int(row_count),
                        }
                    },
                }
            )

        run_facets: dict[str, Any] = {
            "airflowRun": {"airflow_run_id": airflow_run_id},
        }
        if error_message:
            run_facets["errorMessage"] = {
                "_producer": PRODUCER,
                "_schemaURL": "https://openlineage.io/spec/facets/1-0-1/ErrorMessageRunFacet.json",
                "message": error_message,
                "programmingLanguage": "PYTHON",
            }

        event = {
            "eventType": event_type,
            "eventTime": now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "schemaURL": SCHEMA_URL,
            "producer": PRODUCER,
            "run": {
                "runId": run_uuid,
                "facets": run_facets,
            },
            "job": {
                "namespace": JOB_NAMESPACE,
                "name": job_name,
            },
            "inputs": [
                {"namespace": JOB_NAMESPACE, "name": name} for name in (inputs or [])
            ],
            "outputs": output_datasets,
        }

        key = f"lineage/{day_prefix}/{ts_slug}_{job_name}_{event_type.lower()}_{run_uuid[:8]}.json"
        self.storage.write_json(key, event)
        return run_uuid

    def list_recent(self, limit: int = 20) -> list[dict[str, Any]]:
        keys = self.storage.list_keys("lineage/")
        selected = list(reversed(keys))[: max(1, min(limit, 200))]
        events: list[dict[str, Any]] = []
        for key in selected:
            doc = self.storage.read_json(key)
            if doc is not None:
                events.append(doc)
        return events
