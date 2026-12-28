# Backend Scripts Directory (`tungtung-be/scripts/`)

Tài liệu tra cứu nhanh cho toàn bộ script CLI của Backend. Mọi script dưới thư mục con `scripts/<nhóm>/` đều tự động thêm thư mục gốc `tungtung-be` vào `sys.path` qua `Path(__file__).resolve().parents[2]` và có `__main__` guard an toàn.

## 1. Entrypoint chính
| Script | Mục đích | Tác động DB | Lệnh mẫu |
| :--- | :--- | :--- | :--- |
| `scripts/harness.py` | Chạy Audit Kiến trúc/RBAC/ORM + Pytest suite & xuất báo cáo vào `artifacts/audit/` | Không (Offline) | `python scripts/harness.py` |

## 2. Nhóm Seed dữ liệu (`scripts/seeds/`)
| Script | Mục đích | Tác động DB |
| :--- | :--- | :--- |
| `scripts/seeds/seed_official_ielts_tests.py` | Tải & seed bộ đề IELTS Official Practice (Listening/Reading) | Write |
| `scripts/seeds/seed_crawled_to_db.py` | Nạp đề thi đã crawl từ `crawled_data/*.json` vào PostgreSQL | Write |
| `scripts/seeds/crawl_ielts_batch.py` | Crawl dữ liệu mẫu IELTS từ nguồn ngoài ra `crawled_data/` | Không (Ghi file JSON) |
| `scripts/seeds/seed_flashcards.py` | Tạo bộ flashcard Oxford Academic List mẫu | Write |
| `scripts/seeds/seed_irt_params.py` | Khởi tạo & hiệu chỉnh tham số IRT (`a`, `b`, `c`) cho QuestionBank | Write |
| `scripts/seeds/seed_finance_data.py` | Xóa & seed lại dữ liệu mẫu Lương, Hóa đơn, Thanh toán, Hoàn tiền | Destructive + Write |
| `scripts/seeds/seed_test_users.py` | Tạo/reset mật khẩu 6 tài khoản kiểm thử theo từng role (`@test.com`) | Write |
| `scripts/seeds/enrich_diverse_schedule_data.py` | Bổ sung dữ liệu đa dạng phục vụ kiểm thử xếp lịch CSOP | Write |
| `scripts/seeds/seed_class_feed_ielts_fd01.py` | Seed bài đăng, bình luận, học liệu mẫu cho lớp IELTS-FD-01 | Write |
| `scripts/seeds/seed_ielts_trainer_2.py` | Trích xuất & seed 12 đề IELTS Trainer 2 | Write |
| `scripts/seeds/seed_pronunciation_practice_items.py` | Seed 14 chủ đề luyện phát âm & lộ trình mẫu | Write |

## 3. Nhóm Học máy / Hiệu chỉnh (`scripts/ml/`)
| Script | Mục đích | Tác động DB |
| :--- | :--- | :--- |
| `scripts/ml/run_irt_calibration.py` | Chạy offline IRT calibration (JML/EM) cho ngân hàng câu hỏi | Write |

## 4. Nhóm Benchmark hiệu năng (`scripts/benchmarks/`)
| Script | Mục đích | Tác động DB / HTTP |
| :--- | :--- | :--- |
| `scripts/benchmarks/load_test_cat.py` | Đo tải đồng thời (50 workers) cho `cat_engine` (MFI + theta update) | Không (Pure Compute) |
| `scripts/benchmarks/perf_test_fsrs.py` | Load test HTTP endpoint `/api/v1/flashcards/reviews` | Read DB + Live HTTP |
| `scripts/benchmarks/benchmark_schedule.py` | Benchmark GA, CP-SAT, HYBRID_SEQ, HYBRID_SEL theo nhiều scale/seed | Không (Pure Compute) |

## 5. Nhóm Bảo trì / Dọn dữ liệu (`scripts/maintenance/`)
> [!WARNING]
> Các script trong nhóm này sửa hoặc xóa dữ liệu trực tiếp trong DB, **chỉ dùng trên môi trường dev/staging**.

| Script | Mục đích | Tác động DB |
| :--- | :--- | :--- |
| `scripts/maintenance/clear_enrollment_data.py` | Xóa toàn bộ `refunds`, `payments`, `invoices`, `class_enrollments` và reset `current_students = 0` | Destructive |
| `scripts/maintenance/clear_recs.py` | Xóa `recommendation_logs` của user mẫu `usr@example.com` | Destructive |
| `scripts/maintenance/clear_student_recs.py` | Xóa `recommendation_logs` của học viên mẫu theo UUID | Destructive |
| `scripts/maintenance/fix_alembic.py` | Cập nhật thủ công `alembic_version.version_num` về revision chỉ định | Destructive |
| `scripts/maintenance/backfill_system_streaks.py` | Backfill idempotent bảng `user_daily_activities` và `user_streaks` từ lịch sử | Write |

## 6. Nhóm Chẩn đoán & Smoke Probe (`scripts/diagnostics/`)
| Script | Mục đích | Tác động DB / HTTP |
| :--- | :--- | :--- |
| `scripts/diagnostics/db_survey.py` | Khảo sát nhanh số lượng bản ghi các bảng chính trong DB | Read-only |
| `scripts/diagnostics/export_openapi.py` | Xuất đặc tả `artifacts/audit/openapi.json` (indent=2) | Không |
| `scripts/diagnostics/rbac_live_probe.py` | Probe phân quyền theo 6 role qua `TestClient(app)` và ghi `artifacts/audit/rbac_live_report.md` | Read/Write HTTP via TestClient |
| `scripts/diagnostics/smoke_get_endpoints.py` | Khởi động Uvicorn cục bộ và smoke test toàn bộ route `GET` -> `artifacts/audit/smoke_get_report.md` | Live Server HTTP |
| `scripts/diagnostics/smoke_all_methods.py` | Khởi động Uvicorn cục bộ và kiểm tra các endpoint `GET/POST/PUT/DELETE` -> `artifacts/audit/smoke_all_report.md` | Live Server HTTP |
| `scripts/diagnostics/check_ai_schedule_prompt.py` | Kiểm thử prompt phân tích ràng buộc lịch học Gemini AI với dữ liệu giả lập | Không DB (Gọi AI API) |
| `scripts/diagnostics/test_schedule_api_e2e.py` | Kiểm thử tích hợp E2E tạo/chạy/áp dụng lịch CP-SAT & calendar API | Write |
