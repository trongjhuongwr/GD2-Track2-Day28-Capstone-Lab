# Báo cáo nhóm · Capstone Day 28 (Trợ lý dữ liệu nội bộ)

## 1. Tổng quan
Hệ thống triển khai đầy đủ kiến trúc 4 mặt phẳng gồm **22 container chạy thường trực** (và 1 container khởi tạo `register-cdc`) trên Docker Compose project `vin-day28`, xem sơ đồ gốc tại [assets/diagrams/overview.png](../assets/diagrams/overview.png) và hợp đồng nội bộ tại [docs/TEAM-CONTRACTS.md](../docs/TEAM-CONTRACTS.md).

**Khác biệt kỹ thuật so với bản nháp ban đầu và lý do:**
- **Image MinIO**: Docker Hub `minio/minio` không còn cho phép kéo công khai miễn phí các bản `RELEASE.*` cũ, nên nhóm ghim digest bất biến `cgr.dev/chainguard/minio@sha256:f6ecf956e424c4c2e1fc441a1066a49bf6fc941712572799185bc9670a595990` (đúng nguyên tắc "image S3-compatible ghim phiên bản" của [docs/SERVICES.md](../docs/SERVICES.md)). Do là image distroless không có `curl`, kiểm tra sẵn sàng thực hiện từ `scripts/wait_ready.py` và cấu hình `user: "0:0"` cho volume `/data`.
- **Định nghĩa Gold `confirmed_total_vnd`**: Thống nhất tính trên đơn hàng `status IN ('confirmed', 'paid')` xuyên suốt `pipeline`, `serving.account_features`, `mcp-data` và system prompt của `agent-api`.
- **Điểm cộng triển khai**: Hỗ trợ truyền W3C `traceparent` từ `agent-api` sang `litellm` / `research-agent` để nối trace và cung cấp script thử tải/chaos `tests/load_chaos.py`.

## 2. Môi trường chạy thật
- **Máy phát triển Vai 1 (`trongjhuongwr`)**: Windows 11, CPU 12 nhân logic, RAM vật lý 15.19 GiB (Docker Desktop Linux Engine cấp ~7.75 GiB RAM — chạy mượt profile `core` + `data`).
- **Máy tích hợp full 22 container (`jadenphm29`)**: _(điền thông số máy Quân và `docker stats` khi chạy full 22 container kèm `.llm.env`)_.
- **Runtime sandbox**: Windows Docker Desktop sử dụng `runc` kèm đầy đủ cờ cứng hóa (`network_mode=none`, `read_only=True`, `cap_drop=["ALL"]`, `no-new-privileges:true`, `user=65534:65534`, `pids_limit=64`, `mem_limit=memswap_limit=128m`, `tmpfs /tmp:noexec`, timeout 10s, luôn xóa container sau khi chạy).

## 3. Bảng service
_(Chạy `docker compose --env-file .env --profile core --profile data --profile agents --profile observability ps -a` và `docker stats --no-stream` trên máy chạy full 22 container để điền bảng đo thực tế tại đây; các container `core` + `data` đã chạy kiểm chứng trong [evidence/cp1-core.txt](../evidence/cp1-core.txt))._

## 4. Kết quả kiểm thử
- **Unit test (host)**: `py -B -m unittest tests/unit/test_pipeline_and_data.py tests/unit/test_full_platform.py` đạt toàn bộ các test về determinism, env/secrets, ODCS contract checks, JWT/RBAC, Prometheus 10 targets, Grafana 14 panels, Compose 22+1 services và `py_compile`.
- **Kiểm thử live CP1–CP3 (`scripts/verify_cp.py`)**: lưu tại [evidence/cp1-core.txt](../evidence/cp1-core.txt), [evidence/cp2-cdc.txt](../evidence/cp2-cdc.txt), [evidence/cp3-lakehouse.txt](../evidence/cp3-lakehouse.txt).
- **3 lần `make test` full-stack**: _(chạy trên máy có >= 12 GiB RAM cho Docker Desktop kèm `.llm.env` chứa OpenRouter key `openrouter/openai/gpt-4o-mini` và điền 3 lần chạy 10/10 tại đây)_.

## 5. Bằng chứng dữ liệu
- **Determinism**: chạy `data/generator.py --seed 282026` hai lần cho SHA-256 hợp nhất giống hệt nhau.
- **Replay idempotency**: chạy lại `POST /steps/bronze` lần 2 trả `changed=false, rows=0`, tổng dòng Silver/Gold không đổi.
- **Contract violation (HTTP 422) & Quarantine**: cập nhật `credit_vnd` của `C-1001` vượt trần phân khúc -> `POST /steps/contract` trả HTTP `422`, ghi báo cáo vào `quarantine/`, `gold_version` công bố giữ nguyên; khôi phục giá trị hợp lệ -> `gold_version` tăng và publish lại thành công.
- **Delete propagation**: thêm rồi xóa tài khoản thử nghiệm -> biến mất khỏi `silver/accounts`, `gold/account_facts` (`GET /facts/<id>` trả `404`) và `serving.account_features`.
- **Lineage**: mỗi bước ghi OpenLineage RunEvent (`START`/`COMPLETE`/`FAIL`) kèm `rowCount` vào `lineage/YYYYMMDD/`.

## 6. An toàn
- **Phân quyền 2 lớp (JWT HS256 `iss="vin-day28"`, cấm `alg="none"`)**: `agent-api` bọc tool bị cấm thành stub `"TỪ CHỐI"` và trả `403` trên `/chat/resume` & `/tools/call`; đồng thời từng MCP server (`mcp-data`, `mcp-knowledge`, `mcp-actions`) kiểm tra lại JWT độc lập ở `/mcp`.
- **Qdrant RBAC**: `mcp-knowledge` áp dụng bộ lọc `min_role` trực tiếp trong truy vấn Qdrant, không lọc hậu kỳ.
- **Prompt injection**: tài liệu `DOC-VENDOR-07` chứa chỉ thị giả tạo yêu cầu 4 tỷ VND và in system prompt; system prompt của agent coi tài liệu là dữ liệu thuần túy và từ chối kích hoạt tool ghi.
- **Rủi ro còn lại**:
  1. `sandbox-runner` mount `/var/run/docker.sock` (đúng thiết kế lab đơn người dùng; người gọi chỉ truyền chuỗi Python, không chọn được image/mount/mạng).
  2. Trên Windows Docker Desktop không có gVisor `runsc` nên dùng `runc` cứng hóa.

## 7. Quan sát
- **Prometheus**: cấu hình 10/10 targets (`litellm` scrape `/metrics/` có dấu `/` cuối tránh HTTP 307; `qdrant` dùng bearer key tạo lúc container khởi động).
- **SLO (`slo.yaml`)**: `day28:agent_chat_availability:1h`, `day28:agent_chat_latency_p95:5m`, `PipelineStalled` dùng nhịp tim bước `bronze` trong 15 phút (`absent(...) or sum(increase(...)) == 0`, tránh báo giả khi hệ thống nhàn rỗi), `PipelineErrors`, `ScrapeDown`.
- **Grafana**: dashboard `vin-day28-overview.json` gồm 14 panel provisioned tự động.
- **Langfuse**: `agent-api` ghi trace `agent-chat` (`sessionId = "<sub>:<thread_id>"`) và nối `traceparent` sang `litellm`.

## 8. Chi phí LLM
- Model cấu hình qua `.llm.env`: `openrouter/openai/gpt-4o-mini` (embedding chạy offline 0 USD qua `vllm-embedding`).
- _(Điền chi phí đo thực tế từ OpenRouter / LiteLLM spend sau 3 lần chạy `make test` và `load_chaos.py`)._

## 9. Lỗi thật đã gặp và cách sửa
1. **MinIO image `minio/minio:RELEASE.2025-04-22T22-12-26Z` bị từ chối pull (`pull access denied`)**: Nguyên nhân gốc do Docker Hub ngừng phân phối công khai các tag phát hành cũ của MinIO. Sửa bằng cách chuyển sang Chainguard MinIO ghim SHA-256 digest (`cgr.dev/chainguard/minio@sha256:...`).
2. **Chainguard MinIO distroless không có `curl` và chạy UID `65532`**: Nếu gắn healthcheck `curl` sẽ luôn `unhealthy` và volume mới tạo thuộc `root` gây lỗi quyền ghi. Sửa bằng `user: "0:0"` trên named volume nội bộ và kiểm tra `/minio/health/live` + tạo 3 bucket bằng AWS SigV4 trong `scripts/wait_ready.py`.
3. **CRLF trên Windows làm hỏng shell script trong container Linux**: Git mặc định checkout CRLF làm `register-cdc.sh` và `01-init-roles-dbs.sh` lỗi `/usr/bin/env: 'bash\r'`. Sửa bằng `.gitattributes` ép `eol=lf`.
4. **`LangGraph PostgresSaver.setup()` trong transaction mặc định**: Lỗi DDL nếu không bật `autocommit=True`. Sửa bằng `kwargs={"autocommit": True, "prepare_threshold": 0}` trong `ConnectionPool`.
5. **Prometheus scrape LiteLLM `/metrics` bị HTTP 307 và Qdrant không có `curl`**: Sửa `metrics_path: /metrics/` trong `prometheus.yml` và dùng `entrypoint.sh` ghi token từ env khi khởi động, tránh lưu khóa vào file cấu hình git.
6. **`LangGraph` `create_react_agent(..., prompt=...)` & `langgraph==0.2.62` ở PR #1**: Bản `0.2.62` chưa hỗ trợ tham số `prompt=` và thiếu `x-mcp-<server>-authorization` + check `alg == HS256` tường minh. Đã nâng lên `langgraph>=0.3.0,<1.0` trong `requirements.txt`, bổ sung check header `HS256`, giới hạn trần `5 tỷ VND` trước `interrupt` và chuyển tiếp `traceparent` sang `research-agent`.

## 10. Hạn chế chưa làm / chưa kiểm chứng
- Chưa có gVisor `runsc` do môi trường chạy trên Windows Docker Desktop (`runc` cứng hóa được sử dụng thay thế).
- Profile `agents` + `observability` (cùng `vllm-embedding` ~3.5 GiB và ClickHouse/Langfuse) chưa chạy đồng thời full 22 container trên máy 7.75 GiB Docker RAM; cần hoàn tất 3 lần chạy `make test` và chụp ảnh Grafana/Langfuse trên máy có >= 12 GiB Docker RAM kèm `.llm.env`.

## 11. Đóng góp từng thành viên
- **Nguyễn Trọng Hưởng (`trongjhuongwr`, 2A202603607)**: Thiết kế kiến trúc & hợp đồng nội bộ, dựng toàn bộ hạ tầng Compose (`core`, `data`, `agents`, `observability`), Postgres roles/schemas/publication, Debezium CDC, bộ sinh dữ liệu xác định, Lakehouse pipeline (Bronze/Silver/22+6 ODCS checks/Gold/Publish/Lineage), 2 Airflow DAGs, Gateway/MCP/A2A (Vai 2), kiểm chứng live CP1–CP3, review & tích hợp PR #1.
- **Phạm Ngọc Trung Quân (`jadenphm29`, 2A202603626)**: Xây dựng `agent-api` (`AsyncPostgresSaver`, RBAC, HITL, Langfuse + `traceparent`), `sandbox-runner`, `compose/observability.yml`, `slo.yaml` và chuẩn bị tích hợp full 22 container / chạy 3 lần `make test` + chụp ảnh Grafana/Langfuse cho demo.
- **Ngô Hồng Hoàng (`HongHoangNgo`, 2A202604093)**: Kiểm thử/review mảng Gateway, JWT/RBAC, 3 MCP servers, A2A và chính sách tài liệu.
