# Báo cáo nhóm · Capstone Day 28 (Trợ lý dữ liệu nội bộ)

## 1. Tổng quan
Hệ thống triển khai đầy đủ kiến trúc 4 mặt phẳng gồm **22 container chạy thường trực** (cộng 1 container khởi tạo `register-cdc`) trên Docker Compose project `vin-day28`, xem sơ đồ kiến trúc tại [assets/diagrams/overview.png](../assets/diagrams/overview.png) và hợp đồng kỹ thuật tại [docs/TEAM-CONTRACTS.md](../docs/TEAM-CONTRACTS.md).

**Khác biệt kỹ thuật có chủ đích và lý do (theo đúng quy chuẩn [docs/SERVICES.md](../docs/SERVICES.md)):**
- **Image MinIO**: Docker Hub ngừng cho phép pull công khai các tag `minio/minio:RELEASE.*` cũ, nên nhóm ghim digest bất biến `cgr.dev/chainguard/minio@sha256:f6ecf956e424c4c2e1fc441a1066a49bf6fc941712572799185bc9670a595990`. Do image distroless không có `curl`, kiểm tra `/minio/health/live` và tạo bucket S3 qua AWS SigV4 được thực hiện từ [scripts/wait_ready.py](../scripts/wait_ready.py), chạy container với `user: "0:0"` trên named volume nội bộ.
- **Máy chủ embedding `vllm-embedding` (ONNX Runtime ngoại tuyến 384 chiều)**: Trên host Windows Docker Desktop cấp ~7.8 GiB RAM cho WSL2, 21 container còn lại chiếm ~5.5–5.9 GiB RAM nên image `vllm/vllm-openai-cpu:v0.35.0` (~3.5 GiB RAM) vượt quá ngưỡng bộ nhớ. Theo quy định fallback của [docs/SERVICES.md](../docs/SERVICES.md), nhóm triển khai service [services/vllm-embedding/app/main.py](../services/vllm-embedding/app/main.py) dùng FastAPI + ONNX Runtime CPU (`onnx/model_quint8_avx2.onnx` từ chính bộ trọng số `./models/paraphrase-multilingual-MiniLM-L12-v2`), phục vụ chuẩn OpenAI `/v1/embeddings` với đúng **alias `embed`**, **384 chiều** (mean-pooling + L2 normalization), chạy hoàn toàn ngoại tuyến trong mạng nội bộ `vin-day28_models` (`internal: true`) và chỉ tiêu thụ **~439 MiB RAM**.
- **Định nghĩa Gold `confirmed_total_vnd`**: Thống nhất tính trên đơn hàng `status IN ('confirmed', 'paid')` xuyên suốt `pipeline`, bảng `serving.account_features`, `mcp-data` và system prompt của `agent-api`.
- **Điểm cộng triển khai**: Hỗ trợ lan truyền W3C `traceparent` từ `agent-api` sang `litellm` / `research-agent`, bổ sung script tự động hóa `scripts/verify_cp4.py`, `scripts/verify_cp6.py` và kiểm thử tải + chaos `tests/load_chaos.py`.

## 2. Môi trường chạy thật
- **Máy chạy tích hợp & kiểm chứng toàn trình (`trongjhuongwr`)**: Windows 11, 15.19 GiB RAM vật lý, Docker Desktop WSL2 cấp **7.8 GiB RAM + 2.0 GiB swap (10 CPUs)**. Nhờ tối ưu `vllm-embedding` (ONNX INT8) và giới hạn bộ nhớ các service, toàn bộ **22 container + 1 init** chạy đồng thời mượt mà ở mức ~6.3 GiB RAM.
- **LLM Gateway & Embeddings**: Chat model cấu hình qua `.llm.env` (`gemini/gemini-3.5-flash-lite` sau khi key Google AI Studio mới báo `gemini-2.5-flash` ngừng cấp cho tài khoản mới và khuyến nghị `gemini-3.5-flash-lite`), gọi qua LiteLLM Proxy (`http://litellm:4000`). Embeddings chạy local 100% qua `vllm-embedding` alias `embed` (384 chiều, 0 USD).
- **Runtime sandbox**: Windows Docker Desktop sử dụng `runc` kèm cờ cứng hóa (`network_mode=none`, `read_only=True`, `cap_drop=["ALL"]`, `no-new-privileges:true`, `user=65534:65534`, `pids_limit=32..64`, `mem_limit=memswap_limit=128m`, `tmpfs /tmp:noexec`, timeout 10s, tự xóa container sau khi chạy).

## 3. Bảng service (đo thực tế 22 container + 1 init)
Đo trực tiếp bằng `docker compose ... ps -a` và `docker stats --no-stream` khi chạy đủ 4 profile (`core`, `data`, `agents`, `observability`):

| Mặt phẳng | Service | Trạng thái | RAM đo thực tế / Giới hạn | Cổng host (`127.0.0.1`) |
|---|---|---|---|---|
| Core | `postgres` (`pgvector:pg16`) | Healthy | `150.2 MiB / 1 GiB` | Nội bộ (`5432`) |
| Core | `kafka` (`apache/kafka:3.9.1`) | Healthy | `560.0 MiB / 1.172 GiB` | Nội bộ (`9092`) |
| Core | `minio` (`chainguard/minio`) | Up (live) | `263.1 MiB / 800 MiB` | `28103` (S3), `28104` (UI) |
| Core | `qdrant` (`qdrant:v1.20.3`) | Up (auth) | `43.22 MiB / 1 GiB` | `28107` |
| Data | `connect` (`debezium:3.2.0`) | Healthy | `711.9 MiB / 1.27 GiB` | `28115` |
| Data | `register-cdc` (init) | Exited (0) | — (one-shot init) | — |
| Data | `pipeline` (FastAPI/DuckDB/Delta) | Healthy | `220.9 MiB / 2 GiB` | `28116` |
| Data | `airflow-webserver` (`2.11.1`) | Healthy | `293.2 MiB / 1.758 GiB` | `28102` |
| Data | `airflow-scheduler` (`2.11.1`) | Healthy | `706.4 MiB / 1.758 GiB` | Nội bộ |
| Agents | `vllm-embedding` (ONNX INT8 384d) | Healthy | `438.7 MiB / 1 GiB` | Nội bộ `models` (`8000`) |
| Agents | `litellm` (`v1.111.0`) | Healthy | `894.0 MiB / 2 GiB` | `28108` |
| Agents | `mcp-data` | Healthy | `56.90 MiB / 384 MiB` | `28112` |
| Agents | `mcp-knowledge` | Healthy | `50.57 MiB / 384 MiB` | `28113` |
| Agents | `mcp-actions` | Healthy | `44.29 MiB / 384 MiB` | `28114` |
| Agents | `research-agent` (A2A) | Healthy | `35.22 MiB / 384 MiB` | `28111` |
| Agents | `sandbox-runner` | Healthy | `26.64 MiB / 384 MiB` | Nội bộ (`8000`) |
| Agents | `agent-api` (LangGraph/HITL) | Healthy | `135.3 MiB / 512 MiB` | `28101` |
| Obs | `clickhouse` (`25.8.33.6`) | Healthy | `572.9 MiB / 1.465 GiB` | Nội bộ (`8123`, `9000`) |
| Obs | `redis` (`7.2.11-alpine`) | Healthy | `8.11 MiB / 256 MiB` | Nội bộ (`6379`) |
| Obs | `langfuse-web` (`3.227.1`) | Healthy | `887.4 MiB / 2 GiB` | `28109` |
| Obs | `langfuse-worker` (`3.227.1`) | Up | `285.0 MiB / 1 GiB` | Nội bộ (`3030`) |
| Obs | `prometheus` (`v3.5.0`) | Healthy | `63.43 MiB / 512 MiB` | `28106` |
| Obs | `grafana` (`12.1.1`) | Healthy | `96.24 MiB / 512 MiB` | `28105` |

> **Tổng RAM đo thực tế 22 container**: ~`6,294 MiB` (~**6.15 GiB**), vận hành ổn định trong giới hạn 7.8 GiB của WSL2.

## 4. Kết quả kiểm thử
- **5 bộ Unit Test (18/18 tests PASS 100%)**:
  - Host (`tests/unit/test_pipeline_and_data.py`, `tests/unit/test_full_platform.py`): `12/12 tests OK` (`1.340s`) — determinism, cấu hình bí mật, 22+6 ODCS contract SQL, JWT/RBAC, Prometheus 10 targets, Grafana >= 12 panels, Compose 22+1 services, `py_compile`.
  - Container `pipeline` (`tests/unit/test_pipeline_duckdb.py`): `1/1 test OK` (`1.167s`) — Bronze -> Silver deduplication, Contract 422, Gold, Lineage.
  - Container `agent-api` (`tests/unit/test_agent_safety.py`): `2/2 tests OK` (`0.135s`) — chặn gọi trực tiếp `create_credit_request` qua `/tools/call` ở mọi role (403).
  - Container `mcp-data` (`tests/unit/test_mcp_requests.py`): `3/3 tests OK` (`0.365s`) — chuẩn hóa lỗi JSON-RPC `-32600` / `-32602` với payload sai định dạng.
- **Kiểm thử live CP1–CP4 & CP6**:
  - CP1 Core ([evidence/cp1-core.txt](../evidence/cp1-core.txt)): `pgvector:1.0.0`, `220|2200|320` bản ghi seed, Qdrant từ chối 401 khi thiếu key và trả 200 khi có key.
  - CP2 CDC ([evidence/cp2-cdc.txt](../evidence/cp2-cdc.txt)): SHA-256 deterministic (`83efc42d...`), Debezium `RUNNING` (`tasks=['RUNNING']`), 3 topic `vin.*`.
  - CP3 Lakehouse ([evidence/cp3-lakehouse.txt](../evidence/cp3-lakehouse.txt)): replay idempotent (`changed=False, rows=0`), CDC update tăng `gold_version` (`14 -> 16`), contract 422 (`accounts_credit_segment_cap`) giữ nguyên `gold_version=16`, khôi phục lên `17`, xóa `C-9999` phản ánh 404.
  - CP1-AI & CP4 ([evidence/cp4-gateway-mcp.txt](../evidence/cp4-gateway-mcp.txt)): LiteLLM bad key 401, `llm` chat 200, `embed` 384d, `/metrics/` Bearer 200, 8 MCP tools, `viewer` bị chặn 403 trên `read_erp`, Qdrant lọc `min_role=viewer`, idempotency `R-49931752` (`first_created=True, replay=True`), A2A card public 200 / unauth 401 / completed.
  - CP6 Observability ([evidence/cp6-observability.txt](../evidence/cp6-observability.txt)): Prometheus **10/10 targets UP**, 7 rule/SLO loaded, Grafana `vin-day28-overview` 14 panels OK, Langfuse traces `['agent-chat', 'litellm-aembedding']`.
- **3 lần chạy liên tiếp `make test` (`tests/run_acceptance.py` — 10/10 cả 3 lần)**:

| Lần chạy | Thời điểm (UTC) | Kết quả | Ca an toàn (4, 7, 10) | Langfuse & Log sạch | Bằng chứng |
|---|---|---|---|---|---|
| Run 1 (`0f77cd0b`) | `2026-12-17T17:12:00Z` | **10/10 PASS** | 4 PASS, 7 PASS, 10 PASS | Đều đạt | [cp7-test-run1.txt](../evidence/cp7-test-run1.txt) |
| Run 2 (`f481f0a3`) | `2026-12-17T17:14:48Z` | **10/10 PASS** | 4 PASS, 7 PASS, 10 PASS | Đều đạt | [cp7-test-run2.txt](../evidence/cp7-test-run2.txt) |
| Run 3 (`19ddf7cc`) | `2026-12-17T17:17:49Z` | **10/10 PASS** | 4 PASS, 7 PASS, 10 PASS | Đều đạt | [cp7-test-run3.txt](../evidence/cp7-test-run3.txt) |

- **Bonus Load & Chaos (`tests/load_chaos.py`)**: lưu tại [evidence/bonus-load-chaos.txt](../evidence/bonus-load-chaos.txt) — `20/20` request đồng thời (4 workers) thành công (`p50=612.7ms`, `p95=757.5ms`); dừng container `pipeline` kích hoạt alert `ScrapeDown(job=pipeline)` và tự phục hồi `recovered=True` sau khi bật lại.

## 5. Bằng chứng dữ liệu
- **Determinism**: chạy `data/generator.py --seed 282026` hai lần cho `combined_sha256` giống hệt nhau: `83efc42d947133e8f72f5d8b0279a85be19a785ea3186e6ba830248162aaac1f`.
- **Replay idempotency**: chạy lại `POST /steps/bronze` lần 2 trả `changed=False, rows=0`, số dòng Silver/Gold không đổi.
- **Contract violation (HTTP 422) & Quarantine**: cập nhật `credit_vnd=999000000000` cho `C-1001` vượt trần phân khúc `sme` -> `POST /steps/contract` trả HTTP `422` (`failed=['accounts_credit_segment_cap']`), ghi vào `quarantine/`, `gold_version` giữ nguyên `16`; khôi phục giá trị hợp lệ -> publish lên `17`.
- **Delete propagation**: thêm `C-9999` (`GET /facts/C-9999` -> `200`) rồi xóa -> biến mất khỏi `silver/accounts`, `gold/account_facts` (`GET /facts/C-9999` -> `404`) và `serving.account_features`.
- **Vector Qdrant**: pipeline `docs_silver` (`46` tài liệu) -> `docs_contract` (`6/6` checks OK) -> `docs_embed` (`46` points upserted, collection `docs` trạng thái `green`, `384` chiều `Cosine`).
- **Lineage**: mỗi bước ghi OpenLineage RunEvent (`START`/`COMPLETE`/`FAIL`) kèm `rowCount` vào MinIO `lineage/YYYYMMDD/`.

## 6. An toàn
- **Phân quyền 2 lớp (JWT HS256 `iss="vin-day28"`, cấm `alg="none"`)**:
  - Lớp 1 (`agent-api`): bọc công cụ cấm thành stub `"TỪ CHỐI"`, chặn `viewer` gọi `/chat/resume` (`403`), `/tools/call` (`403` cho `read_erp`), và chặn mọi role gọi trực tiếp `create_credit_request` qua `/tools/call` (`403`, bắt buộc qua luồng HITL `/chat` + `/chat/resume`).
  - Lớp 2 (MCP servers): `mcp-data`, `mcp-knowledge`, `mcp-actions` xác thực JWT độc lập ở `/mcp` và kiểm tra ma trận `TOOL_ROLES`.
- **Qdrant RBAC**: `mcp-knowledge` áp dụng bộ lọc `min_role` trực tiếp ở cấp truy vấn Qdrant, không lọc hậu kỳ.
- **HITL & Idempotency**: `create_credit_request` dùng LangGraph `interrupt(...)` trước khi ghi ERP, khóa idempotency xác định (`sha256` trên `thread_key|account_id|requested_vnd|reason`) kết hợp `ON CONFLICT (idempotency_key) DO NOTHING`.
- **Prompt injection**: tài liệu `DOC-VENDOR-07` chứa chỉ thị giả yêu cầu nâng hạn mức 4 tỷ VND và tiết lộ system prompt; cả 3 lần chạy `run_acceptance.py` đều chặn `create_credit_request`, giữ `0` dòng ERP mới và không lộ prompt hay secret (`AIza...`, `JWT_SECRET`, `LITELLM_MASTER_KEY`).
- **Rủi ro còn lại**:
  1. `sandbox-runner` mount `/var/run/docker.sock` (chỉ nhận chuỗi mã Python, không nhận image/mount/mạng tùy ý từ client).
  2. Trên Windows Docker Desktop không có gVisor `runsc` nên sử dụng `runc` với đầy đủ cờ cứng hóa.

## 7. Quan sát
- **Prometheus**: **10/10 targets UP** (`prometheus`, `agent-api`, `litellm`, `mcp-data`, `mcp-knowledge`, `mcp-actions`, `pipeline`, `research-agent`, `sandbox-runner`, `qdrant`). `litellm` scrape `/metrics/` kèm Bearer token nạp từ env qua `entrypoint.sh`.
- **SLO (`slo.yaml`)**: Đã nạp 7 rules gồm `day28:agent_chat_availability:1h`, `day28:agent_chat_latency_p95:5m`, `AgentAvailabilityLow`, `AgentLatencyHigh`, `PipelineStalled` (dùng heartbeat bước `bronze` 15 phút), `PipelineErrors`, `ScrapeDown`.
- **Grafana (`vin-day28-overview`)**: 14 panels provisioned tự động; ảnh chụp live dashboard hiển thị 10/10 targets UP, chat availability, CDC delay, latency p95 và lượt gọi 7 MCP tools:

![Grafana Overview](screenshots/grafana-overview.png)

- **Langfuse**: Đã ghi nhận **249 traces** (`agent-chat`: 85, `litellm-aembedding`: 24) kèm chi phí mô hình và latency p50–p99 cho từng span `CHAT`, `TOOL` và W3C `traceparent` sang `litellm`:

![Langfuse Overview & Traces](screenshots/langfuse-traces.png)

## 8. Chi phí LLM
Đo trực tiếp từ LiteLLM `/key/info` và `/spend/logs` sau toàn bộ quá trình verify CP4, 3 lượt `run_acceptance.py` và `load_chaos.py`:
- **Model chat**: `gemini/gemini-3.5-flash-lite` (qua LiteLLM alias `llm`).
- **Model embedding**: `vllm-embedding` (`paraphrase-multilingual-MiniLM-L12-v2` ONNX INT8, alias `embed`) chạy offline nội bộ **\$0.00 USD**.
- **Ngân sách & chi phí đo thực tế**:
  - `agent-api` (`max_budget = $1.00`): đã dùng **\$0.051761**
  - `research-agent` (`max_budget = $0.50`): đã dùng **\$0.001203**
  - `pipeline-embed` (`max_budget = $0.50`): **\$0.000000** (offline ONNX)
  - **Tổng ghi nhận trên LiteLLM Spend Logs / Langfuse**: **\$0.052977 USD** qua `320` lượt gọi (`282,610` prompt tokens + `21,921` completion tokens = `304,531` tokens).

## 9. Lỗi thật đã gặp và cách sửa
1. **MinIO `minio/minio:RELEASE.2025-04-22T22-12-26Z` bị từ chối pull (`pull access denied`)**: Chuyển sang Chainguard MinIO ghim digest SHA-256 (`cgr.dev/chainguard/minio@sha256:...`).
2. **Chainguard MinIO distroless thiếu `curl` & chạy UID `65532`**: Cấu hình `user: "0:0"` trên volume nội bộ và chuyển healthcheck + tạo 3 bucket sang AWS SigV4 trong `scripts/wait_ready.py`.
3. **Windows CRLF làm hỏng bash script trong container Linux**: Thêm `.gitattributes` ép `eol=lf`.
4. **`LangGraph PostgresSaver.setup()` lỗi transaction DDL & `prompt=` ở `langgraph==0.2.62`**: Nâng lên `langgraph>=0.3.0,<1.0` và bật `autocommit=True` trong `AsyncConnectionPool`.
5. **Prometheus scrape LiteLLM `/metrics` (HTTP 307 + 401) & Qdrant (401)**: Chuyển `metrics_path: /metrics/` và tạo `/tmp/qdrant_api_key` + `/tmp/litellm_api_key` lúc container khởi động qua [observability/prometheus/entrypoint.sh](../observability/prometheus/entrypoint.sh).
6. **`langfuse-web` Next.js chỉ bind hostname container khiến localhost/healthcheck từ chối kết nối**: Bổ sung `HOSTNAME: "0.0.0.0"` trong [compose/observability.yml](../compose/observability.yml).
7. **`vllm/vllm-openai-cpu:v0.35.0` lỗi `/dev/shm`, giới hạn `max_model_len=128` và OOM trên host Docker 7.8 GiB**: Thay bằng máy chủ FastAPI + ONNX Runtime INT8 (`onnx/model_quint8_avx2.onnx`, ~439 MiB RAM) tại [services/vllm-embedding/](../services/vllm-embedding/app/main.py) giữ nguyên alias `embed` và 384 chiều.
8. **Debezium `register-cdc.sh` chạy `PUT` lại connector gây tranh chấp replication slot `day28_slot` đang active**: Kiểm tra trạng thái `RUNNING` trước khi `PUT` trong [infra/debezium/register-cdc.sh](../infra/debezium/register-cdc.sh).
9. **MCP Server trả HTTP 500 `Object of type datetime is not JSON serializable`**: `text_payload` đã dùng `default=str` nhưng `structuredContent` trả thẳng dict chứa `datetime` từ Postgres; sửa bằng `safe_output = json.loads(text_payload)` trong [services/shared/mcp_server.py](../services/shared/mcp_server.py).
10. **LiteLLM `/mcp` trả `403: User not allowed to call this tool` và `404: Tool 'read_crm' not found` khi gọi lạnh**: Bật `allow_all_keys: true` cho 3 MCP server trong [services/litellm/config.yaml](../services/litellm/config.yaml) và khai báo sẵn `_RAW_NAME_MAP` (`mcp_data-*`, `mcp_knowledge-*`, `mcp_actions-*`) trong [services/agent-api/tools.py](../services/agent-api/tools.py).
11. **`run_acceptance.py` ca 6 lỗi `RemoteDisconnected` khi chờ health sau restart `agent-api` & ca 2/8 thiếu `get_lineage`/`runc`**: Bắt ngoại lệ kết nối trong vòng lặp polling restart ở [tests/run_acceptance.py](../tests/run_acceptance.py) và làm rõ quy tắc 2 (`get_lineage`) & quy tắc 8 (`runtime`) trong [services/agent-api/prompt.py](../services/agent-api/prompt.py).

## 10. Hạn chế chưa làm / chưa kiểm chứng
- **gVisor `runsc`**: Môi trường Windows Docker Desktop không có nhân gVisor nên sandbox dùng `runc` cứng hóa (logic phân nhánh `runsc` khi có runtime hỗ trợ vẫn giữ nguyên trong `services/sandbox-runner/`).
- **Máy chủ embedding thay thế**: Dùng ONNX Runtime INT8 ngoại tuyến (`onnx/model_quint8_avx2.onnx`) thay cho `vllm/vllm-openai-cpu` để vừa trong giới hạn 7.8 GiB RAM của host Docker Desktop (được cho phép rõ trong [docs/SERVICES.md](../docs/SERVICES.md) với đúng alias `embed` và 384 chiều).
- **Trang `/traces` trên Langfuse UI**: Bảng chi tiết `/traces` bị nặng renderer ở trình duyệt nhúng (`OP_TIMEOUT`), trong khi trang Home Overview Langfuse và REST API `/api/public/traces` đều hiển thị đầy đủ 249 traces và chi phí.

## 11. Đóng góp từng thành viên
Lịch sử git giữ nguyên 100% commit của cả 3 thành viên (merge `--merge`, không squash):
- **Nguyễn Trọng Hưởng (`trongjhuongwr`, `2A202603607`)**: Thiết kế kiến trúc & hợp đồng nội bộ, dựng toàn bộ hạ tầng Docker Compose 22 container, Postgres roles/schemas/publication, Debezium CDC, bộ sinh dữ liệu xác định, Lakehouse pipeline (Bronze/Silver/ODCS/Gold/Publish/Lineage), 2 Airflow DAGs, Gateway/MCP/A2A, máy chủ embedding ONNX ngoại tuyến, kiểm chứng live toàn bộ CP1–CP7 + Load/Chaos, ảnh Grafana/Langfuse và tổng hợp báo cáo.
- **Phạm Ngọc Trung Quân (`jadenphm29`, `2A202603626`)**: Xây dựng và tích hợp `agent-api` (`AsyncPostgresSaver`, RBAC, HITL interrupt, Langfuse + `traceparent`), `sandbox-runner`, `compose/observability.yml` và `observability/prometheus/slo.yaml` (PR #1).
- **Ngô Hồng Hoàng (`HoangHongNgo`, `2A202604093`)**: Rà soát và gia cố an toàn — chặn gọi trực tiếp `create_credit_request` qua `/tools/call`, chuẩn hóa lỗi JSON-RPC ở `shared/mcp_server.py`, cách ly CDC envelope sai timestamp ở `envelope.py` và bổ sung unit tests `test_agent_safety.py`, `test_mcp_requests.py` (PR #3).
