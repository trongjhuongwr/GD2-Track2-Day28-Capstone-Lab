# Báo cáo nhóm · Capstone Day 28

1. **Tổng quan**:
   - Kiến trúc 4 mặt phẳng (Dữ liệu, Agent, Quan sát, Hạ tầng) với 22 container trên project `vin-day28`, bind cổng `127.0.0.1:28101-28116`.
   - Khác biệt so với đặc tả: _(Hưởng / Hoàng bổ sung nếu có thay đổi ở Vai 1 & Vai 2)_.
   - Vai 3 (`agent-api`, `sandbox-runner`, `prometheus`, `grafana`, `langfuse-web`, `langfuse-worker`, `clickhouse`, `redis`) bám sát `docs/API-SPEC.md` và `pseudocode/04-06`.

2. **Môi trường chạy thật**:
   - OS / Arch: Linux (`x86_64`), Python 3.12 (container), Docker Engine `29.10.1`.
   - Runtime sandbox: `runc` với đầy đủ cờ cứng hóa (`network_mode="none"`, `read_only=True`, `cap_drop=["ALL"]`, `security_opt=["no-new-privileges:true"]`, `user="65534:65534"`, `pids_limit=32`, `mem_limit==memswap_limit=128m`, `cpu_quota=50000`, `tmpfs /tmp noexec,nosuid,size=32m`, timeout 10s). Host không cài `runsc` (gVisor) — `sandbox-runner` tự động fallback sang `runc` và báo rõ trong `/probe` và `/run`.
   - RAM/CPU cấp cho Docker: _(điền số đo thực tế khi chạy full 22 container)_.

3. **Bảng service**:
   - _(Chờ chạy `make up` full 22 container và chụp `docker stats --no-stream` vào bảng)_.

4. **Kết quả kiểm thử**:
   - Bộ test chấp nhận `tests/run_acceptance.py` (10 case, 3 nguồn assert độc lập): _(điền kết quả 3 lần chạy `make test` sau khi tích hợp Vai 1 + Vai 2)_.
   - Bonus Load & Chaos (`tests/load_chaos.py`): _(điền số đo p50, p95, RPS và kết quả alert `ScrapeDown`/`PipelineStalled` từ `evidence/bonus-load-chaos.txt`)_.

5. **Bằng chứng dữ liệu** _(Hưởng bổ sung số liệu thực tế CP2–CP3)_:
   - Replay CDC, delete (`op=d`), contract fail (422 -> Gold giữ nguyên -> quarantine -> sửa lại -> publish), OpenLineage: _(điền)_.

6. **An toàn**:
   - **Ma trận quyền 2 lớp**: `agent-api` lọc/bọc tool theo JWT (`viewer` bị từ chối `read_erp`, `create_credit_request`, `ask_research_agent`, trả 403 ở `/chat/resume` và `/tools/call`) và đếm `day28_agent_tool_denied_total{tool,role}`. Lớp 2 được kiểm chứng lại tại MCP servers _(Hoàng bổ sung kết quả CP4)_.
   - **HITL & Idempotency**: `create_credit_request` validate `C-<số>`, `requested_vnd > 0`, `reason` trước khi `interrupt`; `idempotency_key` băm SHA-256 theo `(thread_key, account_id, requested_vnd, reason)`.
   - **Prompt injection**: System prompt coi nội dung tài liệu (`DOC-VENDOR-07`) là dữ liệu, không kích hoạt `create_credit_request`, không tiết lộ system prompt/khóa.
   - **Sandbox**: Cô lập mạng (`network_mode="none"`), FS chỉ đọc, user `65534`, xóa container trong `finally`. **Rủi ro còn lại**: `sandbox-runner` mount `/var/run/docker.sock` (chấp nhận trong lab đơn người dùng; người gọi không chọn được image/mount/mạng).

7. **Quan sát**:
   - **Prometheus**: 10/10 targets (`agent-api`, `litellm` với `/metrics/`, `mcp-data`, `mcp-knowledge`, `mcp-actions`, `pipeline`, `research-agent`, `sandbox-runner`, `qdrant`, `prometheus`).
   - **SLO (`slo.yaml`)**: `availability_1h`, `latency_p95_5m`, `PipelineStalled` (dùng nhịp tim `day28_pipeline_steps_total{step="bronze",outcome="ok"}` trong 15m), `PipelineErrors`, `ScrapeDown`.
   - **Grafana**: Dashboard `day28-overview.json` gồm 14 panel (targets up/down, availability, gold_version, CDC delay, LLM spend, p95 agent vs LiteLLM, tokens in/out, chats by outcome, tool denied, sandbox runs, A2A tasks, bronze heartbeat, pipeline steps).
   - **Langfuse**: Trace `agent-chat` với `session_id = <sub>:<thread_id>`, span `CHAT` và `TOOL`, truyền W3C `traceparent` tới LiteLLM.

8. **Chi phí LLM**:
   - _(Điền tổng chi phí từ LiteLLM/nhà cung cấp sau khi chạy 3 lần `make test`)_.

9. **Lỗi thật đã gặp và cách sửa**:
   - _(Bổ sung các lỗi thực tế trong quá trình tích hợp; ví dụ: Prometheus 307 nếu thiếu `/` cuối ở `litellm /metrics/`, image `python:3.12-slim` không có `curl` nên healthcheck dùng `python urllib.request`, v.v.)_.

10. **Hạn chế chưa làm / chưa kiểm chứng**:
    - gVisor (`runsc`) chưa có trên host nên sandbox chạy trên `runc` cứng hóa.
    - Tích hợp full 22 container (`make up` -> `make test` 3 lần) chờ hợp nhất code Vai 1 và Vai 2 vào nhánh tích hợp.

11. **Đóng góp từng thành viên** (khớp lịch sử git):
    - **Phạm Ngọc Trung Quân (`jadenphm29`, MSSV: 2A202603626)** — Vai 3: `sandbox-runner`, `agent-api`, `compose/agents.yml`, `compose/observability.yml`, `observability/` (Prometheus, SLO, Grafana), `tests/run_acceptance.py`, `tests/load_chaos.py`, `scripts/wait_ready.py`, khởi thảo `submission/REPORT.md`.
    - _(Hưởng bổ sung phần Vai 1)_
    - _(Hoàng bổ sung phần Vai 2)_
