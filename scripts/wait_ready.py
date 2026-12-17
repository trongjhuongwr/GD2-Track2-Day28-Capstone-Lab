#!/usr/bin/env python3
"""Readiness waiter for vin-day28 services (never hangs on one-shot containers)."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def load_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.exists():
        return env
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip()
    return env


def active_services(compose_base: list[str]) -> set[str]:
    proc = subprocess.run(
        [*compose_base, "ps", "--services", "--status", "running"],
        capture_output=True,
        text=True,
        check=False,
    )
    running = {s.strip() for s in proc.stdout.splitlines() if s.strip()}
    proc_all = subprocess.run(
        [*compose_base, "ps", "--services"],
        capture_output=True,
        text=True,
        check=False,
    )
    all_svcs = {s.strip() for s in proc_all.stdout.splitlines() if s.strip()}
    return running | all_svcs


def _http_status(url: str, headers: dict[str, str] | None = None, timeout: float = 3.0) -> int | None:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)
    except Exception:
        return None


def _s3_put_bucket_sigv4(endpoint: str, access_key: str, secret_key: str, bucket: str) -> None:
    """Create a MinIO/S3 bucket idempotently using pure stdlib AWS SigV4."""
    now = dt.datetime.now(dt.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    region = "us-east-1"
    service = "s3"
    host = endpoint.replace("http://", "").replace("https://", "").rstrip("/")
    payload_hash = hashlib.sha256(b"").hexdigest()

    canonical_uri = f"/{bucket}"
    canonical_headers = f"host:{host}\nx-amz-content-sha256:{payload_hash}\nx-amz-date:{amz_date}\n"
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical_request = (
        f"PUT\n{canonical_uri}\n\n{canonical_headers}\n{signed_headers}\n{payload_hash}"
    )
    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = (
        f"AWS4-HMAC-SHA256\n{amz_date}\n{credential_scope}\n"
        + hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
    )

    def _sign(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    k_date = _sign(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _sign(k_date, region)
    k_service = _sign(k_region, service)
    k_signing = _sign(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    auth_header = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    req = urllib.request.Request(
        f"{endpoint.rstrip('/')}/{bucket}",
        data=b"",
        method="PUT",
        headers={
            "x-amz-date": amz_date,
            "x-amz-content-sha256": payload_hash,
            "Authorization": auth_header,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5):
            pass
    except urllib.error.HTTPError as exc:
        if exc.code not in (200, 409):
            raise RuntimeError(f"Failed creating MinIO bucket {bucket}: HTTP {exc.code}") from exc


def wait_until(desc: str, fn, timeout_s: int = 180, interval_s: float = 3.0) -> None:
    deadline = time.monotonic() + timeout_s
    last_err = ""
    while time.monotonic() < deadline:
        try:
            ok, detail = fn()
            if ok:
                print(f"[OK] {desc}: {detail}")
                return
            last_err = detail
        except Exception as exc:
            last_err = str(exc)
        time.sleep(interval_s)
    raise TimeoutError(f"Timed out waiting for {desc}: {last_err}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Wait for vin-day28 services to be ready.")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--timeout", type=int, default=240)
    args = parser.parse_args()

    env = load_env(args.env_file)
    compose_base = ["docker", "compose", "--env-file", str(args.env_file)]
    if Path(".llm.env").exists():
        compose_base.extend(["--env-file", ".llm.env"])

    svcs = active_services(compose_base)
    if not svcs:
        print("No active services found in docker compose.")
        sys.exit(1)

    if "postgres" in svcs:
        wait_until(
            "postgres",
            lambda: (
                subprocess.run(
                    [*compose_base, "exec", "-T", "postgres", "pg_isready", "-U", "postgres", "-d", "capstone"],
                    capture_output=True,
                    check=False,
                ).returncode
                == 0,
                "pg_isready",
            ),
            timeout_s=args.timeout,
        )

    if "kafka" in svcs:
        wait_until(
            "kafka",
            lambda: (
                subprocess.run(
                    [
                        *compose_base,
                        "exec",
                        "-T",
                        "kafka",
                        "/opt/kafka/bin/kafka-topics.sh",
                        "--bootstrap-server",
                        "localhost:9092",
                        "--list",
                    ],
                    capture_output=True,
                    check=False,
                ).returncode
                == 0,
                "topics reachable",
            ),
            timeout_s=args.timeout,
        )

    if "minio" in svcs:
        wait_until(
            "minio",
            lambda: (
                _http_status("http://127.0.0.1:28103/minio/health/live") == 200,
                "live",
            ),
            timeout_s=args.timeout,
        )
        for bucket in ("lake", "artifacts", "langfuse"):
            _s3_put_bucket_sigv4(
                "http://127.0.0.1:28103",
                env.get("MINIO_ROOT_USER", "minioadmin"),
                env.get("MINIO_ROOT_PASSWORD", ""),
                bucket,
            )
        print("[OK] minio buckets: lake, artifacts, langfuse ensured")

    if "qdrant" in svcs:
        qkey = env.get("QDRANT_API_KEY", "")

        def _check_qdrant() -> tuple[bool, str]:
            no_auth = _http_status("http://127.0.0.1:28107/collections")
            with_auth = _http_status(
                "http://127.0.0.1:28107/collections", headers={"api-key": qkey}
            )
            ok = no_auth in (401, 403) and with_auth == 200
            return ok, f"no_auth={no_auth}, with_auth={with_auth}"

        wait_until("qdrant", _check_qdrant, timeout_s=args.timeout)

    if "connect" in svcs:
        wait_until(
            "debezium-connect",
            lambda: (
                _http_status("http://127.0.0.1:28115/connectors") == 200,
                "connectors API up",
            ),
            timeout_s=args.timeout,
        )

        def _check_cdc() -> tuple[bool, str]:
            try:
                with urllib.request.urlopen(
                    "http://127.0.0.1:28115/connectors/day28-postgres-cdc/status", timeout=3
                ) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    c_state = data.get("connector", {}).get("state")
                    t_states = [t.get("state") for t in data.get("tasks", [])]
                    ok = c_state == "RUNNING" and bool(t_states) and all(s == "RUNNING" for s in t_states)
                    return ok, f"connector={c_state}, tasks={t_states}"
            except Exception as exc:
                return False, str(exc)

        wait_until("debezium-cdc-connector", _check_cdc, timeout_s=args.timeout)

    if "pipeline" in svcs:
        wait_until(
            "pipeline",
            lambda: (_http_status("http://127.0.0.1:28116/health") == 200, "healthy"),
            timeout_s=args.timeout,
        )

    if "airflow-webserver" in svcs:
        wait_until(
            "airflow-webserver",
            lambda: (_http_status("http://127.0.0.1:28102/health") == 200, "healthy"),
            timeout_s=args.timeout,
        )

    if "vllm-embedding" in svcs:
        def _check_vllm() -> tuple[bool, str]:
            proc = subprocess.run(
                [*compose_base, "ps", "--format", "json", "vllm-embedding"],
                capture_output=True,
                text=True,
                check=False,
            )
            status = proc.stdout.strip()
            ok = '"Health":"healthy"' in status or '"healthy"' in status.lower()
            return ok, status[:120] if status else "starting"

        wait_until("vllm-embedding", _check_vllm, timeout_s=max(args.timeout, 300), interval_s=5.0)

    # Optional checks for Role 2 & Role 3 services when enabled
    optional_http = [
        ("litellm", "http://127.0.0.1:28108/health/liveliness"),
        ("research-agent", "http://127.0.0.1:28111/health"),
        ("mcp-data", "http://127.0.0.1:28112/health"),
        ("mcp-knowledge", "http://127.0.0.1:28113/health"),
        ("mcp-actions", "http://127.0.0.1:28114/health"),
        ("agent-api", "http://127.0.0.1:28101/health"),
        ("grafana", "http://127.0.0.1:28105/api/health"),
        ("prometheus", "http://127.0.0.1:28106/-/ready"),
        ("langfuse-web", "http://127.0.0.1:28109/api/public/health"),
    ]
    for svc_name, url in optional_http:
        if svc_name in svcs:
            wait_until(
                svc_name,
                lambda u=url: (_http_status(u) == 200, "healthy"),
                timeout_s=args.timeout,
            )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
