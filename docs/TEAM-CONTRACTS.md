# Hợp đồng nội bộ giữa 3 thành viên (Team Contracts)

Tài liệu này chốt các quy ước kỹ thuật dùng chung giữa **Vai 1 (`trongjhuongwr`)**, **Vai 2 (`HoangHongNgo`)** và **Vai 3 (`jadenphm29`)** để ghép nối các PR trơn tru, đúng 100% đặc tả repo.

---

## 1. Quy ước định nghĩa Gold (`confirmed_total_vnd`)

Theo lựa chọn được phép tại [DATA-SPEC.md](DATA-SPEC.md), nhóm thống nhất định nghĩa chính thức cho toàn hệ thống (`pipeline`, `serving.account_features`, `mcp-data`, `agent-api`):

- **`confirmed_order_count`**: số lượng đơn hàng trong `silver/orders` có `status IN ('confirmed', 'paid')`.
- **`confirmed_total_vnd`**: tổng `amount_vnd` của các đơn hàng trong `silver/orders` có `status IN ('confirmed', 'paid')`.
- **`open_credit_requests`**: số lượng yêu cầu hạn mức trong `silver/credit_requests` có `status = 'submitted'`.
- **Trần hạn mức theo phân khúc**:
  - `sme`: tối đa `400_000_000` VND (400 triệu)
  - `mid`: tối đa `2_000_000_000` VND (2 tỷ)
  - `enterprise`: tối đa `10_000_000_000` VND (10 tỷ)

---

## 2. Hạ tầng dùng chung (do Vai 1 đã dựng)

### 2.1 Docker Compose & Mạng
- Project name: `vin-day28` (`compose.yml` dùng `include:`).
- Các file theo vai:
  - `compose/core.yml` (Vai 1): `postgres`, `kafka`, `minio`, `qdrant` (profile `core`)
  - `compose/data.yml` (Vai 1): `connect`, `register-cdc`, `airflow-webserver`, `airflow-scheduler`, `pipeline` (profile `data`)
  - `compose/agents.yml` (Vai 2 + Vai 3): `vllm-embedding`, `litellm`, `mcp-data`, `mcp-knowledge`, `mcp-actions`, `research-agent`, `sandbox-runner`, `agent-api` (profile `agents`)
  - `compose/observability.yml` (Vai 3): `clickhouse`, `redis`, `langfuse-web`, `langfuse-worker`, `prometheus`, `grafana` (profile `observability`)
- Các mạng đã khai báo ở `compose.yml`: `core-net`, `agents-net`, `obs-net`, `sandbox-net` (`internal: true`), `models` (`internal: true`).
- **Quy tắc cổng**: mọi cổng host bắt buộc bind `127.0.0.1:28101-28116` đúng bảng trong [SERVICES.md](SERVICES.md); mọi service bắt buộc có `mem_limit`.

### 2.2 Postgres (`postgres:5432`, image `pgvector/pgvector:pg16`)
Các database và role đã được khởi tạo sẵn trong `infra/postgres/init/`:

| Database | Owner / Role | Mục đích & Quyền |
|---|---|---|
| `capstone` | `postgres` (ext `vector` bật sẵn) | `crm.accounts`, `erp.orders`, `erp.credit_requests`, `serving.account_features` |
| `capstone` | `cdc` | `REPLICATION`, `SELECT` trên `crm.accounts`, `erp.orders`, `erp.credit_requests` |
| `capstone` | `ingest` | `SELECT, INSERT, UPDATE, DELETE` trên `serving.account_features` |
| `capstone` | `agent_app` | `SELECT` trên `crm.*`, `erp.*`, `serving.*`; **CHỈ `INSERT`** trên `erp.credit_requests` |
| `airflow` | `airflow` | Metadata Airflow |
| `litellm` | `litellm` | LiteLLM virtual keys & spend logs |
| `langfuse` | `langfuse` | Langfuse PostgreSQL metadata |
| `agent` | `agent_state` (ext `vector` bật sẵn) | LangGraph Postgres checkpointer (`agent-api`) |

### 2.3 MinIO (`http://minio:9000`, host `127.0.0.1:28103/28104`)
- 3 buckets tự tạo bởi `scripts/wait_ready.py`: `lake`, `artifacts`, `langfuse`.
- Đường dẫn Delta & JSON trong bucket `lake`:
  - `bronze/cdc`, `bronze/documents`
  - `silver/accounts`, `silver/orders`, `silver/credit_requests`, `silver/documents`
  - `gold/account_facts`, `gold/region_summary`
  - `manifests/latest.json` (`{gold_version, published_at, cdc_delay_seconds}`)
  - `lineage/YYYYMMDD/*.json` (OpenLineage `START`/`COMPLETE`/`FAIL`)
  - `contracts/*.json`, `quarantine/*.json`

### 2.4 Qdrant (`http://qdrant:6333`, host `127.0.0.1:28107`)
- Yêu cầu header `api-key: ${QDRANT_API_KEY}`.
- Collection `docs`: vector **384 chiều**, khoảng cách `Cosine`.
- Payload index đã tạo: `doc_id` (keyword), `category` (keyword), `min_role` (keyword).
- Payload mỗi point: `{doc_id, title, category, min_role, content, revision}`.
- Filter phân quyền bắt buộc trong truy vấn Qdrant của `mcp-knowledge`:
  - `viewer` -> `min_role IN ["viewer"]`
  - `analyst` -> `min_role IN ["viewer", "analyst"]`
  - `admin` -> `min_role IN ["viewer", "analyst", "admin"]`
  - `research` -> `min_role IN ["viewer", "analyst"]` (hoặc theo cấu hình chuẩn [API-SPEC.md](API-SPEC.md))

---

## 3. Giao tiếp giữa Pipeline (Vai 1) ↔ Gateway & MCP (Vai 2)

- **Pipeline gọi Embedding qua LiteLLM (Vai 2 cung cấp)**:
  - `pipeline` đọc `EMBED_API_BASE` (mặc định `http://litellm:4000`) và `EMBED_API_KEY` (`${LITELLM_PIPELINE_KEY:-${LITELLM_MASTER_KEY}}`).
  - Khi chạy `POST /steps/docs_embed`, `pipeline` gọi `POST ${EMBED_API_BASE}/v1/embeddings` với `{"model": "embed", "input": [...]}` theo lô 16, kiểm tra vector trả về đúng **384 chiều**.
  - Lưu ý: `vllm-embedding` nằm trên mạng nội bộ `models` (không có Internet), chạy `vllm/vllm-openai-cpu:v0.35.0` mount `./models` chỉ đọc, `--served-model-name embed`.
- **MCP-Data gọi Pipeline (Vai 1 cung cấp)**:
  - `pipeline` lắng nghe tại `http://pipeline:8000` (host `127.0.0.1:28116`), xác thực `Authorization: Bearer ${PIPELINE_TOKEN}`.
  - Endpoints sẵn dùng cho `mcp-data`:
    - `GET /publication` -> `{gold_version, published_at, cdc_delay_seconds}`
    - `GET /facts/{account_id}` -> bản ghi `gold/account_facts` kèm `gold_version`
    - `GET /gold/region_summary` -> danh sách vùng kèm `gold_version`
    - `GET /tables` -> trạng thái version/row_count từng bảng Delta
    - `GET /lineage/events?limit=20` -> các sự kiện OpenLineage mới nhất
    - `GET /metrics` -> Prometheus metrics (`day28_pipeline_*`)

---

## 4. Phạm vi Điểm cộng (+10) & Giao tiếp Vai 2 ↔ Vai 3

Nhóm thống nhất triển khai **2 mục điểm cộng khả thi trên mọi máy**:
1. **Nối trace `agent-api` và `LiteLLM` bằng W3C `traceparent`**:
   - `agent-api` tạo trace `agent-chat` (`session_id = "<sub>:<thread_id>"`), truyền header `traceparent` vào mọi request tới `litellm` (`/chat/completions` và `/mcp`).
   - `litellm` bật callback `langfuse_otel` / `otel` để span LLM/MCP gắn cùng `trace_id`.
2. **Kịch bản thử tải / chaos có số đo (`tests/load_chaos.py`)**:
   - Đo latency p50/p95, throughput, tỷ lệ thành công khi tăng tải đồng thời và khi tắt/bật lại một service (`pipeline` hoặc `mcp-data`), ghi số liệu thật vào `submission/REPORT.md`.

---

## 5. Quy tắc Git & Pull Request (Phần G — 8 điểm)

- Mỗi vai làm việc trên nhánh riêng (`feat/platform-data`, `feat/gateway-mcp-a2a`, `feat/agent-obs-tests`).
- Merge vào `main` qua **Pull Request có review chéo** từ thành viên khác.
- **Tuyệt đối không squash commit** để giữ nguyên lịch sử đóng góp của từng người, **không force-push**, **không commit `.env` / `.llm.env` / khóa bí mật**.
