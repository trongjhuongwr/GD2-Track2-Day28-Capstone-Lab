"""Hardened Python sandbox runner executing untrusted code in ephemeral containers."""

from __future__ import annotations

import hmac
import os
import time
from typing import Any

import docker
from docker.errors import DockerException
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, generate_latest
from pydantic import BaseModel, Field

SANDBOX_IMAGE = os.environ.get("SANDBOX_IMAGE", "python:3.12-slim")
SANDBOX_TIMEOUT_S = int(os.environ.get("SANDBOX_TIMEOUT_S", "10"))
STDOUT_LIMIT = 4000
STDERR_LIMIT = 2000

SANDBOX_RUNS_TOTAL = Counter(
    "day28_sandbox_runs_total",
    "Total sandbox execution runs by outcome.",
    ["outcome"],
)

app = FastAPI(title="Vin Day-28 Sandbox Runner", version="1.0.0")


class RunRequest(BaseModel):
    code: str = Field(min_length=1, max_length=8000)


def require_sandbox_token(authorization: str | None = Header(default=None)) -> None:
    expected = os.environ.get("SANDBOX_TOKEN", "")
    if not expected:
        raise HTTPException(status_code=500, detail="SANDBOX_TOKEN not configured")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    provided = authorization.removeprefix("Bearer ").strip()
    if not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=403, detail="Invalid SANDBOX_TOKEN")


def _detect_runtime(client: docker.DockerClient) -> str:
    try:
        info = client.info()
        runtimes = info.get("Runtimes") or {}
        if "runsc" in runtimes:
            return "runsc"
    except Exception:
        pass
    return "runc"


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "sandbox-runner"}


@app.get("/metrics")
def metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/probe", dependencies=[Depends(require_sandbox_token)])
def probe() -> dict[str, str]:
    client = docker.from_env()
    info = client.info()
    return {
        "kernel": str(info.get("KernelVersion", "unknown")),
        "runtime": _detect_runtime(client),
    }


@app.post("/run", dependencies=[Depends(require_sandbox_token)])
def run_code(req: RunRequest) -> dict[str, Any]:
    client = docker.from_env()
    runtime = _detect_runtime(client)
    started = time.monotonic()
    container = None
    timed_out = False
    exit_code = -1
    oom_killed = False
    stdout = ""
    stderr = ""

    try:
        create_kwargs: dict[str, Any] = {
            "image": SANDBOX_IMAGE,
            "command": ["python", "-I", "-c", req.code],
            "network_mode": "none",
            "read_only": True,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "user": "65534:65534",
            "pids_limit": 64,
            "mem_limit": "128m",
            "memswap_limit": "128m",
            "nano_cpus": 500_000_000,
            "tmpfs": {"/tmp": "rw,noexec,nosuid,size=32m"},
            "detach": True,
        }
        if runtime == "runsc":
            create_kwargs["runtime"] = "runsc"

        container = client.containers.create(**create_kwargs)
        container.start()

        try:
            wait_res = container.wait(timeout=SANDBOX_TIMEOUT_S)
            exit_code = int(wait_res.get("StatusCode", -1))
        except Exception:
            timed_out = True
            exit_code = 137
            try:
                container.kill()
            except DockerException:
                pass

        container.reload()
        state = container.attrs.get("State", {})
        oom_killed = bool(state.get("OOMKilled", False))
        used_runtime = str(container.attrs.get("HostConfig", {}).get("Runtime") or runtime)
        stdout = container.logs(stdout=True, stderr=False).decode("utf-8", errors="replace")[:STDOUT_LIMIT]
        stderr = container.logs(stdout=False, stderr=True).decode("utf-8", errors="replace")[:STDERR_LIMIT]

        if timed_out:
            SANDBOX_RUNS_TOTAL.labels(outcome="timeout").inc()
        elif exit_code == 0:
            SANDBOX_RUNS_TOTAL.labels(outcome="ok").inc()
        else:
            SANDBOX_RUNS_TOTAL.labels(outcome="error").inc()

        return {
            "exit_code": exit_code,
            "timed_out": timed_out,
            "stdout": stdout,
            "stderr": stderr,
            "oom_killed": oom_killed,
            "runtime": used_runtime,
            "seconds": round(time.monotonic() - started, 3),
        }
    except DockerException as exc:
        SANDBOX_RUNS_TOTAL.labels(outcome="error").inc()
        raise HTTPException(status_code=500, detail=f"Sandbox execution failed: {exc}") from exc
    finally:
        if container is not None:
            try:
                container.remove(force=True)
            except Exception:
                pass
