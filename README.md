# Autonomous Research System v1.0 — Phase 1 (MOCK)

Ứng dụng nghiên cứu tự động hóa với 3 cấp dữ liệu Series → Episode ↔ Product,
3 workflow độc lập, và Approval Center chỉ dành cho người dùng.

**Phase 1 là mock-only.** Mọi dữ liệu đều là giả lập (`data_origin=mock`):
Fake Sheets Adapter thay cho Google Sheets Master, Mock Claude là Research Agent thu thập dữ liệu giả lập, Mu là Orchestrator/Data Operator điều phối/kiểm chứng/chuẩn hóa/phân phối. Chưa có kết nối Google
Sheets thật, API AI thật, browser automation hay thu thập dữ liệu thật —
các phần đó thuộc Phase 2 trở đi. Xem `ARCHITECTURE.md` để biết kiến trúc cuối,
bao gồm quy tắc DECISION log là nguồn chuẩn cho trạng thái duyệt.

## Cài đặt

```bash
cd autonomous-research-system
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Chạy app

```bash
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Mở http://127.0.0.1:8000 — bốn khu vực: Overview, Research Results,
Approval Center, System Monitor.

Quy trình thử (keyword-only): nhập một từ khóa ở Overview → hệ thống tự tạo
Series và chạy research tới điểm chờ duyệt → duyệt Series trong Approval
Center → hệ thống tự tạo Episode + Product ứng viên, liên kết và chạy workflow
của chúng → duyệt nội dung Episode và Product độc lập. UI không có form tạo
thực thể thủ công.

Dữ liệu runtime (trạng thái Fake Sheets + SQLite operational) nằm trong
`runtime/`, hoặc thư mục đặt trong biến môi trường `ARS_DATA_DIR`.
Xóa `runtime/` để bắt đầu lại từ đầu.

## Chạy test

```bash
.venv/bin/python -m pytest -q
```

Test bao phủ: batch write/readback, partial failure, timeout trước/sau commit,
trùng dedupe, readback stale, phục hồi snapshot sau crash và sau ghi dở dang
(approval dựng lại chỉ từ DECISION logs), AI không thể tự duyệt, duyệt
Episode/Product độc lập, cô lập lỗi workflow, chạy lại module, quan hệ
nhiều-nhiều, ba trạng thái độc lập, và luồng mock end-to-end tới
`waiting_approval` rồi người dùng duyệt.

## Giới hạn Phase 1

- Không có dữ liệu nghiên cứu thật; điểm số/kết luận đều là mock xác định.
- Fake Sheets state là fixture mô phỏng kho bên ngoài, không phải kho dữ liệu.
- Một engine local duy nhất (writer lock trong SQLite).
- Chưa có xác thực người dùng; Approval Center giả định người thao tác là
  người dùng. Việc xác thực thuộc phase triển khai thật.

Xem `REVIEW_PHASE1.md` cho gói review Phase 1 (cây thư mục, schema
ResearchTask/ResearchResult, danh sách test, bằng chứng end-to-end, schema 4
tab, phần thật vs mock, và 6 tiêu chí bổ sung).

## Phase 2 / P2.0 (chưa ghi Sheets thật)

Google Sheets Adapter đã có code (`app/google_sheets.py`) sau contract trung
lập `app/storage_contracts.py`, nhưng **ghi Sheets thật đang chờ Nong review
cuối P2.0**. `scripts/phase2_integration.py` từ chối chạy nếu chưa đặt
`ARS_PHASE2_WRITES_APPROVED=1`. Chạy app với Sheets test (sau khi được duyệt):

```bash
ARS_STORAGE=google_sheets ARS_SPREADSHEET_ID=<test-id> \
  .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Adapter từ chối ghi spreadsheet không có tiêu đề
`ARS_PHASE2_INTEGRATION_TEST_V2` (bản v1 không bao giờ tái dùng/sửa) trừ khi `ARS_ALLOW_MASTER=1` được đặt tường
minh. Auth trong môi trường Muse do connector CLI giữ; app standalone cần
transport OAuth/service-account riêng (xem `ARCHITECTURE.md`).
