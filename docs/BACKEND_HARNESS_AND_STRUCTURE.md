# TungTung Backend Directory Structure & Audit Harness

Tài liệu quy chuẩn tổ chức thư mục và hệ thống kiểm toán tự động cho `tungtung-be`.

## 1. Cấu trúc Thư mục Chuẩn

```text
tungtung-be/
├── alembic/                      # Database migrations (Alembic)
├── app/                          # Mã nguồn FastAPI phân tầng chuẩn
│   ├── core/                     # Config, database, security, redis, celery, exceptions, rate_limit, route
│   ├── models/                   # SQLAlchemy ORM models (kế thừa BaseModel + deleted_at)
│   ├── repositories/             # Data access / query layer
│   ├── routers/                  # FastAPI routers (dùng ResponseWrapperRoute + Depends(auth/RBAC))
│   ├── schemas/                  # Pydantic v2 DTOs phân theo 13 domain folders (academic, adaptive_quiz, ai, class_post, finance, flashcard, kpi, message, pronunciation, schedule, system, test, vocabulary; root chỉ giữ base_schema.py & generator.py)
│   ├── services/                 # Business logic phân theo 14 domain folders (academic, adaptive_quiz, ai, class_post, finance, flashcard, infra, kpi, message, pronunciation, schedule, system, test, vocabulary; root chỉ giữ base.py)
│   ├── tasks/                    # Celery background tasks
│   ├── templates/                # Jinja2 HTML email templates
│   ├── dependencies.py           # Auth, RBAC, CommonQueryParams, WebSocket token dependencies
│   └── main.py                   # FastAPI entrypoint, CORS, exception handlers, static mounts
├── artifacts/                    # (Gitignored) Kết quả xuất từ Harness & Diagnostics (artifacts/audit/*)
├── crawled_data/                 # Dữ liệu JSON thô phục vụ nạp đề IELTS mẫu
├── docs/                         # Tài liệu kỹ thuật & đặc tả nội bộ
│   ├── specs/                    # Đặc tả hệ thống (VD: ielts_system_spec_part2.md)
│   └── BACKEND_HARNESS_AND_STRUCTURE.md
├── media/                        # Static fonts (media/fonts/ tracked) & runtime receipts/exports/certs (gitignored)
├── scripts/                      # Tiện ích CLI phân theo chức năng (xem scripts/README.md)
│   ├── harness.py                # Entrypoint chạy Audit Harness & Pytest
│   ├── README.md                 # Bảng tra cứu toàn bộ script & mức tác động DB
│   ├── seeds/                    # Các script nạp dữ liệu phụ trợ
│   ├── ml/                       # Huấn luyện / hiệu chỉnh mô hình (IRT calibration)
│   ├── benchmarks/               # Đo tải CAT Engine / FSRS
│   ├── maintenance/              # Script dọn/sửa dữ liệu dev có kiểm soát
│   └── diagnostics/              # Khảo sát DB, OpenAPI export, RBAC/HTTP smoke probe
├── tests/                        # Kiểm thử tự động
│   ├── conftest.py               # Shared unit test fixtures (mock_db_session, mock_upload_service)
│   ├── harness/                  # Automated Architecture, RBAC, ORM & Structure Audit Harness
│   ├── unit/                     # Offline deterministic pytest unit tests
│   └── e2e/                      # Live-server E2E scripts (chạy thủ công khi server bật)
├── alembic.ini
├── Dockerfile
├── docker-compose.yml
├── pytest.ini
├── requirements.txt
└── seed_data.py                  # Script seed dữ liệu chính ở root theo runbook
```

## 2. Quy định Vị trí Đặt File Mới
- **Nghiệp vụ API mới**: bắt buộc đặt đúng 5 tầng `app/models/`, `app/schemas/<domain>/`, `app/repositories/`, `app/services/<domain>/`, `app/routers/`. Không đặt schema/service nghiệp vụ trực tiếp ở gốc `app/schemas/` hay `app/services/`.
- **Script mới**: đặt vào đúng nhóm `scripts/seeds/`, `scripts/ml/`, `scripts/benchmarks/`, `scripts/maintenance/` hoặc `scripts/diagnostics/`; luôn thêm `BE_ROOT = Path(__file__).resolve().parents[2]` vào `sys.path` và bọc toàn bộ lời gọi DB/HTTP trong `if __name__ == "__main__":`.
- **Test mới**:
  - Unit tests chạy offline (mock DB/Redis/HTTP): đặt vào `tests/unit/test_*.py`.
  - E2E scripts cần DB/Server chạy thật: đặt vào `tests/e2e/e2e_*.py` và cập nhật `__main__` guard.
- **Tài liệu / Báo cáo sinh tự động**: không commit `openapi.json` hay báo cáo test vào repo; xuất vào `artifacts/audit/` (đã nằm trong `.gitignore`).

## 3. Cơ chế Hoạt động của Backend Audit Harness

Harness (`tests/harness/`) kiểm soát chất lượng và độ tuân thủ kiến trúc qua 4 cổng tự động:

1. **Structure & Hygiene Audit (`audit_structure_and_hygiene`)**:
   - Chốt chặt allowlist thư mục gốc `tungtung-be/`, `app/`, `scripts/`, `tests/`.
   - Ép chuẩn subfolder domain trong `app/services/` (`ALLOWED_SERVICES_ROOT_FILES` / `ALLOWED_SERVICES_SUBDIRS`) và `app/schemas/` (`ALLOWED_SCHEMAS_ROOT_FILES` / `ALLOWED_SCHEMAS_SUBDIRS`).
   - Kiểm tra đầy đủ `__init__.py` cho mọi Python package dưới `app/` và `tests/`.
   - Bắt buộc đặt tên file `snake_case.py`.
   - Xác minh `.gitignore` bảo vệ `.env`, `artifacts/`, `media/*` (giữ lại `!media/fonts/`).
2. **AST Layering & Safety Audit (`audit_ast_layering_and_safety`)**:
   - Dùng Python `ast` chặn mọi **import ngược tầng** mới (`models` -> `repositories/services/routers`, `schemas` -> `services/routers`, `repositories` -> `services/routers`, `services` -> `routers`), khóa chặt nợ kỹ thuật cũ trong `REVERSE_LAYER_IMPORT_ALLOWLIST`.
   - Kiểm tra **Internal `app.*` Import Resolution** trên toàn bộ `app/`, `scripts/`, `tests/` để phát hiện ngay mọi đường dẫn import cũ/sai sau khi tái cấu trúc.
   - **Direct-DB Ratchet (`ROUTER_DIRECT_DB_RATCHET`)**: đếm lời gọi `db.query()`/`db.execute()` trong `app/routers/*.py`. Mọi router mới bắt buộc ở mức `0`; router cũ không được phép tăng thêm nợ.
   - **Envelope Wrapper Ratchet (`ROUTERS_WITHOUT_WRAPPER_ALLOWLIST`)**: mọi router mới bắt buộc khai báo `route_class=ResponseWrapperRoute` (hoặc dùng `create_crud_router`).
   - **Script Side-Effect Guard**: cấm gọi trực tiếp `SessionLocal()`, `AsyncSessionLocal()`, `requests.*`, `asyncio.run()` ở module top-level trong `scripts/` và `tests/e2e/`.
   - **Secret Scan**: quét chuỗi secret API key cứng trong mã nguồn và đảm bảo `.env` không bị git track.
3. **Routes, RBAC & OpenAPI Audit (`audit_routes_rbac_and_openapi`)**:
   - Sinh `app.openapi()` kiểm tra hợp lệ toàn bộ paths & schemas.
   - Duyệt toàn bộ `APIRoute` (`FastAPI`) xác minh mọi route `/api/v1/*` đều có tags và dependency xác thực/phân quyền (`AUTH_DEPENDENCY_NAMES`), trừ các endpoint công khai được khai báo tường minh trong `EXPLICIT_PUBLIC_ROUTES`.
   - Chạy `TestClient(app)` in-memory kiểm tra `/health` (`200`) và kiểm tra `GET /api/v1/users` không token trả về `401` kèm envelope lỗi chuẩn `{"success": false, "error": {"code": ..., "message": ...}}`.
4. **ORM Models Integrity Audit (`audit_orm_models`)**:
   - Kiểm tra `__tablename__` theo `snake_case`.
   - **Soft-Delete & PK Ratchet**: mọi model ORM mới bắt buộc kế thừa `BaseModel` có đủ `id` và `deleted_at` (chỉ các bảng log/junction/config liệt kê trong `MODELS_WITHOUT_SOFT_DELETE_ALLOWLIST` được miễn trừ).

## 4. Lệnh CLI Kiểm Toán & Kiểm Thử

```bash
cd tungtung-be

# 1. Chạy toàn bộ Pytest (gồm cả tests/harness và tests/unit)
python -m pytest -v

# 2. Chạy Harness tổng hợp + Pytest + Xuất báo cáo vào artifacts/audit/
python scripts/harness.py

# 3. Chạy nhanh chỉ 4 cổng Audit (không chạy unit test) + xuất OpenAPI
python scripts/harness.py --audit-only --export-openapi

# 4. Chế độ nghiêm ngặt (báo FAIL nếu còn bất kỳ warning nợ kỹ thuật cũ nào)
python scripts/harness.py --strict-warnings
```
