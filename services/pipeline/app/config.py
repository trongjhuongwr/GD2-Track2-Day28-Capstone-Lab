"""Pipeline service configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    pipeline_token: str
    pg_host: str
    pg_port: int
    pg_db: str
    pg_ingest_user: str
    pg_ingest_password: str
    kafka_bootstrap_servers: str
    minio_endpoint: str
    minio_access_key: str
    minio_secret_key: str
    minio_bucket: str
    qdrant_url: str
    qdrant_api_key: str
    embed_api_base: str
    embed_api_key: str
    docs_json_path: Path
    contracts_dir: Path
    cdc_topics: tuple[str, ...] = (
        "vin.crm.accounts",
        "vin.erp.orders",
        "vin.erp.credit_requests",
    )

    @property
    def pg_dsn(self) -> str:
        return (
            f"host={self.pg_host} port={self.pg_port} dbname={self.pg_db} "
            f"user={self.pg_ingest_user} password={self.pg_ingest_password}"
        )


def load_settings() -> Settings:
    base_dir = Path(__file__).resolve().parent.parent
    return Settings(
        pipeline_token=os.environ.get("PIPELINE_TOKEN", ""),
        pg_host=os.environ.get("PG_HOST", "postgres"),
        pg_port=int(os.environ.get("PG_PORT", "5432")),
        pg_db=os.environ.get("PG_DB", "capstone"),
        pg_ingest_user=os.environ.get("PG_INGEST_USER", "ingest"),
        pg_ingest_password=os.environ.get("PG_INGEST_PASSWORD", ""),
        kafka_bootstrap_servers=os.environ.get("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092"),
        minio_endpoint=os.environ.get("MINIO_ENDPOINT", "http://minio:9000"),
        minio_access_key=os.environ.get("MINIO_ACCESS_KEY", "minioadmin"),
        minio_secret_key=os.environ.get("MINIO_SECRET_KEY", ""),
        minio_bucket=os.environ.get("MINIO_BUCKET", "lake"),
        qdrant_url=os.environ.get("QDRANT_URL", "http://qdrant:6333"),
        qdrant_api_key=os.environ.get("QDRANT_API_KEY", ""),
        embed_api_base=os.environ.get("EMBED_API_BASE", "http://litellm:4000"),
        embed_api_key=os.environ.get("EMBED_API_KEY", ""),
        docs_json_path=Path(os.environ.get("DOCS_JSON_PATH", "/data/documents.json")),
        contracts_dir=base_dir / "contracts",
    )
