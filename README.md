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
./run.sh        # Linux/macOS — tự tạo .venv, cài requirements.lock, chạy app
run.bat         # Windows
```

Mở http://127.0.0.1:8000 — giao diện pastel: Tổng quan, Series,
Episodes, Products, Approval Center, Automation, Export Center,
GitHub/Agents, System Monitor/Backup.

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
  app. Test hiện tại: 218 passed, 1 skipped.

## Vòng 2 review Nong + yêu cầu mới (2026-12-19)

- **Mọi POST ghi dữ liệu** (`/keyword`, `/run`, `/decide`, automation,
  connections, GitHub, backup/restore, `/logout`) qua `require_owner`
  (Principal đã xác thực) + CSRF. `/setup-owner`/`/login` dùng pre-auth
  CSRF double-submit. Cookie `Secure` trên HTTPS; HTTP chỉ cho local dev
  khi `ARS_ALLOW_INSECURE_HTTP_LOCAL=1` rõ ràng.
- **Authorization service nhận Principal** (session re-verify trong DB),
  từ chối chuỗi `approved_by` tự do và principal giả/hết session.
- **Tập evidence Mu xác nhận rõ ràng:** raw result chỉ vào tập khi
  `mu_validation` accepted xác nhận qua `parent_log_id`/
  `confirmed_evidence_log_ids`; normalize/evaluate chỉ khi chuỗi parent
  dẫn tới raw đã xác nhận. DECISION chỉ trích IDs trong tập đã xác minh.
- **Bundle portable hoàn chỉnh, đã sanitize:** source code +
  `requirements.lock` + `run.sh`/`run.bat` + DB snapshot + export +
  manifest SHA-256 từng file. Không chứa `owner_credentials`,
  `owner_sessions`, `automation_authorizations`; policy về
  shadow/disabled; người nhận setup owner mới, session cũ bị thu hồi.
  `ExportService.import_bundle` verify manifest + cài đặt độc lập.
- **Restore an toàn:** đóng connection + checkpoint WAL trước swap,
  health check sau reload, rollback tự động khi reload/health/swap lỗi.
- **Backup scheduler theo lifecycle app:** startup backup nếu quá hạn +
  chạy định kỳ (không nhân đôi thread), shutdown dừng sạch, trạng thái
  hiển thị ở System Monitor.
- **Connection Center phân biệt** `configured` / `credential_present` /
  `authenticated` / `connection_test_passed` / `research_enabled`;
  chưa test thật (Phase 4) không bao giờ hiển thị `ready`.
- **GitHub/Agents tích hợp sẵn:** repo public
  https://github.com/thosandopamine/autonomous-research-system gắn cứng
  trong app; đọc commit/issue/PR/comment public không cần đăng nhập,
  ghi (tạo issue) cần token reference đăng nhập một lần; ghim pinned
  commit đã duyệt, code mới chưa review không tự chạy.
- **Source Registry nguồn tổng hợp:** TikTok Creative Center, TikTok
  Shop Affiliate Center, Meta Ad Library, ACCESSTRADE, Ecomobi (miễn
  phí trước); Kalodata/FastMoss/SocialHeat/Kompa/Metric ở
  `pending_access` chưa mua. Nhãn provenance
  `PLATFORM_REPORTED`/`NETWORK_REPORTED`/`PROVIDER_ESTIMATE`; GMV ước
  tính tách riêng khỏi doanh thu thật. Schema SQLite v3 (cột provenance/
  metric/pricing + connection flags, migration cộng cột + pre-backup).
- Test: **218 passed, 1 skipped** (skip = contract Sheets thật cũ).
  Research vẫn mock, chưa nối Claude/nguồn thật, không chi tiền.

## Vòng 2.1 review Nong (2026-12-19)

- **P1 — Path traversal khi import bundle đã khóa:**
  `safe_bundle_target()` trong `app/export_service.py` dùng
  `Path.relative_to()` trên đường dẫn đã resolve, từ chối path tuyệt
  đối (POSIX/Windows/drive/UNC), `..`, backslash, path rỗng/trùng/
  `manifest.json`, symlink thoát ra ngoài và sibling-prefix escape
  (`../new-home-evil/file`). Toàn bộ entry được validate (path +
  SHA-256 manifest) **trước khi ghi bất kỳ file nào**.
- **P2 — Login rate limit/lockout:** 5 lần đăng nhập sai trong 15 phút
  khóa 15 phút, theo dõi riêng theo username và client IP (bảng
  `owner_login_throttle`, schema SQLite v4, migration từ v3 có
  pre-migration backup). Đang khóa thì mật khẩu đúng cũng bị từ chối;
  route `/login` trả 429 + `Retry-After`. Đăng nhập thành công xóa
  bộ đếm; user không tồn tại vẫn tính vào lockout. Bảng throttle
  không xuất hiện trong bundle bàn giao.
- **P2 — `.venv` cũ được cập nhật dependency:** `run.sh`/`run.bat`
  gọi `scripts/sync_deps.py`, so SHA-256 của `requirements.lock` với
  stamp `.venv/.ars-requirements.sha256`; lệch thì `pip install` lại
  rồi mới ghi stamp (install lỗi không ghi stamp, lần sau thử lại).
- **CI:** `.github/workflows/ci.yml` chạy pytest trên mọi push/PR
  (Python 3.11 + 3.12, dependency từ `requirements.lock`).
- Test: **237 passed, 1 skipped** (output đầy đủ ở `TEST_OUTPUT.txt`;
  skip = contract Sheets thật cũ). Research vẫn mock, pinned commit
  không đổi, chưa nối Claude/nguồn thật.
