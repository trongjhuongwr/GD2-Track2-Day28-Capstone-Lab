"""Hardened Python code execution sandbox runner using Docker SDK."""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import platform
import time
from typing import Any

import docker
from docker.errors import DockerException, NotFound
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, generate_latest
from pydantic import BaseModel, Field

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("sandbox-runner")

SANDBOX_TOKEN = os.getenv("SANDBOX_TOKEN", "")
SANDBOX_IMAGE = os.getenv("SANDBOX_IMAGE", "python:3.12-alpine")
SANDBOX_TIMEOUT_SECONDS = float(os.getenv("SANDBOX_TIMEOUT_SECONDS", "10"))
SANDBOX_MEM_LIMIT = os.getenv("SANDBOX_MEM_LIMIT", "128m")
SANDBOX_PIDS_LIMIT = int(os.getenv("SANDBOX_PIDS_LIMIT", "32"))
SANDBOX_CPU_QUOTA = int(os.getenv("SANDBOX_CPU_QUOTA", "50000"))
STDOUT_MAX_CHARS = 4000
STDERR_MAX_CHARS = 2000

SANDBOX_RUNS_TOTAL = Counter(
    "day28_sandbox_runs_total",
    "Total sandbox execution runs by outcome",
    ["outcome"],
)

app = FastAPI(title="Day28 Sandbox Runner", version="1.0.0")


class RunRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=8000)


class RunResponse(BaseModel):
    exit_code: int
    timed_out: bool
    stdout: str
    stderr: str
    oom_killed: bool
    runtime: str
    seconds: float


class ProbeResponse(BaseModel):
    kernel: str
    runtime: str


def _get_docker_client() -> docker.DockerClient:
    return docker.from_env()


def _detect_runtime(client: docker.DockerClient) -> str:
    """Use runsc (gVisor) if registered on the Docker host, else runc."""
    try:
        info = client.info()
        runtimes = info.get("Runtimes") or {}
        if "runsc" in runtimes:
            return "runsc"
    except DockerException as exc:
        logger.warning("Could not inspect Docker runtimes: %s", exc)
    return "runc"


def verify_bearer(authorization: str | None = Header(default=None)) -> None:
    if not SANDBOX_TOKEN:
        raise HTTPException(status_code=503, detail="Sandbox token not configured")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    token = authorization[len("Bearer ") :].strip()
    if not hmac.compare_digest(token.encode("utf-8"), SANDBOX_TOKEN.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Invalid bearer token")


def _run_in_container(code: str) -> RunResponse:
    client = _get_docker_client()
    runtime = _detect_runtime(client)
    container = None
    start = time.monotonic()
    timed_out = False
    exit_code = 1
    oom_killed = False
    actual_runtime = runtime
    stdout_text = ""
    stderr_text = ""

    try:
        container = client.containers.create(
            image=SANDBOX_IMAGE,
            command=["python", "-I", "-c", code],
            network_mode="none",
            read_only=True,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            user="65534:65534",
            pids_limit=SANDBOX_PIDS_LIMIT,
            mem_limit=SANDBOX_MEM_LIMIT,
            memswap_limit=SANDBOX_MEM_LIMIT,
            cpu_period=100000,
            cpu_quota=SANDBOX_CPU_QUOTA,
            tmpfs={"/tmp": "rw,noexec,nosuid,size=32m"},
            runtime=runtime,
            detach=True,
        )
        container.start()

        try:
            wait_res: dict[str, Any] = container.wait(timeout=SANDBOX_TIMEOUT_SECONDS)
            exit_code = int(wait_res.get("StatusCode", 1))
        except Exception:
            timed_out = True
            exit_code = 137
            try:
                container.kill()
            except DockerException:
                pass

        try:
            container.reload()
            attrs = container.attrs or {}
            state = attrs.get("State") or {}
            oom_killed = bool(state.get("OOMKilled", False))
            host_cfg = attrs.get("HostConfig") or {}
            actual_runtime = str(host_cfg.get("Runtime") or runtime)
        except DockerException:
            pass

        try:
            raw_out = container.logs(stdout=True, stderr=False)
            raw_err = container.logs(stdout=False, stderr=True)
            stdout_text = raw_out.decode("utf-8", errors="replace")[:STDOUT_MAX_CHARS]
            stderr_text = raw_err.decode("utf-8", errors="replace")[:STDERR_MAX_CHARS]
        except DockerException as exc:
            stderr_text = f"Failed to read container logs: {exc}"[:STDERR_MAX_CHARS]

    except DockerException as exc:
        logger.error("Sandbox execution failed: %s", exc)
        SANDBOX_RUNS_TOTAL.labels(outcome="error").inc()
        raise HTTPException(status_code=500, detail=f"Sandbox error: {exc}") from exc
    finally:
        if container is not None:
            try:
                container.remove(force=True)
            except (NotFound, DockerException):
                pass

    elapsed = round(time.monotonic() - start, 3)
    if timed_out:
        outcome = "timeout"
    elif exit_code == 0:
        outcome = "ok"
    else:
        outcome = "error"
    SANDBOX_RUNS_TOTAL.labels(outcome=outcome).inc()

    return RunResponse(
        exit_code=exit_code,
        timed_out=timed_out,
        stdout=stdout_text,
        stderr=stderr_text,
        oom_killed=oom_killed,
        runtime=actual_runtime,
        seconds=elapsed,
    )


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/metrics")
def metrics() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/probe", response_model=ProbeResponse, dependencies=[Depends(verify_bearer)])
def probe() -> ProbeResponse:
    client = _get_docker_client()
    runtime = _detect_runtime(client)
    return ProbeResponse(kernel=platform.release(), runtime=runtime)


@app.post("/run", response_model=RunResponse, dependencies=[Depends(verify_bearer)])
async def run_code(req: RunRequest) -> RunResponse:
    return await asyncio.to_thread(_run_in_container, req.code)
