"""MinIO S3 + Delta Lake storage abstraction (supports S3 and local root for testing)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import boto3
import pyarrow as pa
from botocore.exceptions import ClientError
from deltalake import DeltaTable, write_deltalake


class LakeStorage:
    """Unified Delta Lake and JSON object storage over MinIO S3 or a local path."""

    def __init__(
        self,
        *,
        bucket: str = "lake",
        endpoint_url: str | None = None,
        access_key: str | None = None,
        secret_key: str | None = None,
        local_root: Path | None = None,
    ) -> None:
        self.bucket = bucket
        self.local_root = local_root
        if local_root is not None:
            local_root.mkdir(parents=True, exist_ok=True)
            self._s3 = None
            self.storage_options: dict[str, str] = {}
        else:
            self._s3 = boto3.client(
                "s3",
                endpoint_url=endpoint_url,
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
                region_name="us-east-1",
            )
            self.storage_options = {
                "AWS_ACCESS_KEY_ID": access_key or "",
                "AWS_SECRET_ACCESS_KEY": secret_key or "",
                "AWS_ENDPOINT_URL": endpoint_url or "",
                "AWS_ALLOW_HTTP": "true",
                "AWS_REGION": "us-east-1",
                "AWS_S3_ALLOW_UNSAFE_RENAME": "true",
            }
            self.ensure_buckets((bucket, "artifacts", "langfuse"))

    def ensure_buckets(self, names: tuple[str, ...]) -> None:
        if self._s3 is None:
            return
        for name in names:
            try:
                self._s3.head_bucket(Bucket=name)
            except ClientError:
                self._s3.create_bucket(Bucket=name)

    def _table_uri(self, rel_path: str) -> str:
        clean = rel_path.strip("/")
        if self.local_root is not None:
            return str(self.local_root / clean)
        return f"s3://{self.bucket}/{clean}"

    def table_exists(self, rel_path: str) -> bool:
        try:
            DeltaTable(self._table_uri(rel_path), storage_options=self.storage_options or None)
            return True
        except Exception:
            return False

    def read_delta_arrow(self, rel_path: str) -> pa.Table | None:
        if not self.table_exists(rel_path):
            return None
        dt = DeltaTable(self._table_uri(rel_path), storage_options=self.storage_options or None)
        return dt.to_pyarrow_table()

    def write_delta_arrow(self, rel_path: str, table: pa.Table, mode: str = "overwrite") -> int:
        uri = self._table_uri(rel_path)
        if self.local_root is not None:
            Path(uri).parent.mkdir(parents=True, exist_ok=True)
        kwargs: dict[str, Any] = {"mode": mode}
        if mode == "overwrite":
            kwargs["schema_mode"] = "overwrite"
        if self.storage_options:
            kwargs["storage_options"] = self.storage_options
        write_deltalake(uri, table, **kwargs)
        dt = DeltaTable(uri, storage_options=self.storage_options or None)
        return int(dt.version())

    def delta_table_info(self, rel_path: str) -> dict[str, Any]:
        if not self.table_exists(rel_path):
            return {"table": rel_path, "exists": False, "version": None, "rows": 0}
        dt = DeltaTable(self._table_uri(rel_path), storage_options=self.storage_options or None)
        return {
            "table": rel_path,
            "exists": True,
            "version": int(dt.version()),
            "rows": int(dt.to_pyarrow_table().num_rows),
        }

    def write_json(self, key: str, data: Any) -> None:
        payload = json.dumps(data, ensure_ascii=False, indent=2, default=str)
        if self.local_root is not None:
            target = self.local_root / key.lstrip("/")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(payload, encoding="utf-8")
            return
        assert self._s3 is not None
        self._s3.put_object(
            Bucket=self.bucket,
            Key=key.lstrip("/"),
            Body=payload.encode("utf-8"),
            ContentType="application/json",
        )

    def read_json(self, key: str) -> Any | None:
        if self.local_root is not None:
            target = self.local_root / key.lstrip("/")
            if not target.exists():
                return None
            return json.loads(target.read_text(encoding="utf-8"))
        assert self._s3 is not None
        try:
            resp = self._s3.get_object(Bucket=self.bucket, Key=key.lstrip("/"))
            return json.loads(resp["Body"].read().decode("utf-8"))
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("NoSuchKey", "404", "NotFound"):
                return None
            raise

    def list_keys(self, prefix: str) -> list[str]:
        clean = prefix.lstrip("/")
        if self.local_root is not None:
            base = self.local_root / clean
            if not base.exists():
                return []
            if base.is_file():
                return [clean]
            return sorted(
                str(p.relative_to(self.local_root)).replace("\\", "/")
                for p in base.rglob("*.json")
            )
        assert self._s3 is not None
        paginator = self._s3.get_paginator("list_objects_v2")
        keys: list[str] = []
        for page in paginator.paginate(Bucket=self.bucket, Prefix=clean):
            for obj in page.get("Contents", []):
                keys.append(obj["Key"])
        return sorted(keys)
