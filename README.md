# Autonomous Research System — SQLite (Architecture Freeze)

Ứng dụng nghiên cứu tự động hóa: Káo nhập **keyword**, app tự phát triển
**Series → Episode**, **Product** liên kết nhiều-nhiều với Episode.
Claude là Research Agent (hiện Mock; nguồn thật Phase 3, Claude thật
Phase 4), Mu/Cạp Cạp là Orchestrator/Data Operator, Nong hỗ trợ
design/review, Káo quyết định cuối.

**SQLite là nguồn dữ liệu duy nhất** (xem `ARCHITECTURE_FREEZE.md`).
Google Sheets không còn là kho chính; CSV/Excel/JSON/báo cáo chỉ là
định dạng xuất. DECISION log là nguồn sự thật phê duyệt; automation chỉ
duyệt theo bộ lọc Káo đã ủy quyền (shadow mode mặc định).

## Cài đặt & chạy

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Mở http://127.0.0.1:8000 — giao diện pastel: Tổng quan, Series,
Episodes, Products, Approval Center, Automation, Export Center,
System Monitor/Backup.

Dữ liệu nằm trong `runtime/` (`app.sqlite3`, `operational.sqlite3`,
`backups/`), hoặc thư mục `ARS_DATA_DIR`. Share = bê app đi, không cần
file đính kèm rời.

## Test

```bash
.venv/bin/python -m pytest -q
```

## Cập nhật review Nong + Connection Center

- Cấp quyền automation yêu cầu đăng nhập chủ app (session + CSRF),
  scope `auto_approve`/`auto_run` cấp riêng, hash/hiệu lực kiểm tra lại
  mỗi lần evaluate, fail closed khi lệch/hết hạn.
- Connection Center (`/connections`): chọn kết nối Claude qua trình
  duyệt Muse, API (chỉ tham chiếu `env:`/`vault:`, không lưu key), hoặc
  mock/thủ công. Source Registry (`/sources`) ưu tiên TikTok/Facebook
  cho affiliate/content, chưa scrape/chưa nối thật.
- Share chỉ bê app đi: Export Center có bundle bàn giao đóng gói trong
  app. Test hiện tại: 208 passed, 1 skipped.
