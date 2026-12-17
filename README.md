# Capstone Day 28 · Trợ lý dữ liệu nội bộ (`vin-day28`)

Nền tảng trợ lý dữ liệu nội bộ gồm **22 container chạy thường trực** (+ 1 container khởi tạo `register-cdc`) trên Docker Compose: Postgres (`wal_level=logical` + `pgvector`) -> Debezium CDC -> Kafka -> Lakehouse Delta trên MinIO (`Bronze -> Silver -> ODCS Contract -> Gold -> Publish`) điều phối bởi Airflow -> `vllm-embedding` (384d) + Qdrant -> LiteLLM gateway -> 3 MCP servers (`mcp-data`, `mcp-knowledge`, `mcp-actions`) + `research-agent` (A2A) + `sandbox-runner` + `agent-api` (LangGraph HITL + Postgres checkpointer) -> Prometheus, Grafana, Langfuse.

![Tổng quan kiến trúc](assets/diagrams/overview.png)

## Chạy nhanh từ máy trống (<= 10 lệnh)

Yêu cầu: Docker Desktop / Docker Engine (>= 8 GiB RAM, 6 CPU để chạy đủ 22 container), Python 3.11+, `make` (hoặc chạy trực tiếp `python3 scripts/...`). Hỗ trợ mọi nhà cung cấp LiteLLM (`openrouter/...`, `openai/...`, `gemini/...`) qua `LLM_MODEL` trong `.llm.env`.

```bash
# 1. Tạo file khóa LLM (chỉ chứa 3 dòng bên dưới, KHÔNG commit lên git)
cat <<'EOF' > .llm.env
LLM_API_KEY=<key-openrouter-hoac-openai-cua-ban>
OPENROUTER_API_KEY=<key-openrouter-hoac-openai-cua-ban>
LLM_MODEL=openrouter/openai/gpt-4o-mini
EOF
chmod 600 .llm.env

# 2. Tải mô hình embedding đa ngôn ngữ 384 chiều vào ./models (chỉ một lần)
make models

# 3. Khởi động toàn bộ 22 container, tự sinh .env/dữ liệu mẫu, seed DB và tạo virtual keys
make up

# 4. Kiểm tra tự động CP1–CP3 (Core, CDC, Lakehouse)
make verify

# 5. Chạy bộ test chấp nhận 10 case (tests/ACCEPTANCE.md)
make test
```

Các lệnh phụ trợ:
- `make up-core` / `make up-data`: chỉ bật profile `core` hoặc `core,data` cho máy RAM nhỏ.
- `make status` / `make stop` / `make down-clean`: xem trạng thái, tạm dừng hoặc xóa sạch volume.
- Test tải & chaos (điểm cộng): `python3 tests/load_chaos.py`.

## Bảng cổng (`127.0.0.1` only)

| Service | Cổng host | Service | Cổng host |
|---|---|---|---|
| `agent-api` | `127.0.0.1:28101` | `langfuse-web` | `127.0.0.1:28109` |
| `airflow-webserver` | `127.0.0.1:28102` | `research-agent` (A2A) | `127.0.0.1:28111` |
| `minio` (S3 / Console) | `127.0.0.1:28103` / `28104` | `mcp-data` | `127.0.0.1:28112` |
| `grafana` | `127.0.0.1:28105` | `mcp-knowledge` | `127.0.0.1:28113` |
| `prometheus` | `127.0.0.1:28106` | `mcp-actions` | `127.0.0.1:28114` |
| `qdrant` | `127.0.0.1:28107` | `connect` (Debezium) | `127.0.0.1:28115` |
| `litellm` | `127.0.0.1:28108` | `pipeline` | `127.0.0.1:28116` |

## Thành viên nhóm

Xem chi tiết phân vai tại [TEAM.md](TEAM.md) và hợp đồng nội bộ tại [docs/TEAM-CONTRACTS.md](docs/TEAM-CONTRACTS.md):
- **Nguyễn Trọng Hưởng** (`2A202603607`, `trongjhuongwr`)
- **Ngô Hồng Hoàng** (`2A202604093`, `HoangHongNgo`)
- **Phạm Ngọc Trung Quân** (`2A202603626`, `jadenphm29`)
