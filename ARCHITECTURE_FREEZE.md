# Architecture Freeze — Autonomous Research System

Chốt bởi Káo 2026-12-19, sau review của Nong. Đây là hợp đồng triển khai;
thay đổi cần Káo duyệt riêng.

## Quyết định nền

- **SQLite là nguồn dữ liệu nghiệp vụ duy nhất.** Google Sheets không còn là
  kho chính; Gate A Sheets đóng vĩnh viễn. CSV/Excel/JSON/báo cáo chỉ là
  định dạng xuất, không đồng bộ ngược vào app.
- Đúng 3 cấp nghiệp vụ: **Series → Episode**, **Product** liên kết
  nhiều-nhiều với Episode qua bảng `episode_products`.
- Káo nhập **keyword**; app tự phát triển Series, sau duyệt tự tạo
  Episode/Product ứng viên. Không ép tạo thủ công từng entity.
- **Claude** = Research Agent (Phase 3 nguồn thật như Google Trends,
  Phase 4 Claude thật); **Mu/Cạp Cạp** = Orchestrator/Data Operator;
  **Nong** = design/review, không phải runtime dependency; **Káo** =
  người quyết định cuối.
- ResearchTask/ResearchResult giữ nguyên: tối đa 2 supplemental rounds
  (`max_rounds=3`), thiếu bằng chứng = `insufficient_data`, không trình
  bày thành kết luận tiêu cực. Mọi bằng chứng giữ provenance (source, URL,
  thời điểm thu thập, task, module/version, parent log).
- Editorial và Commercial của Episode tách riêng khi lưu, chấm điểm,
  xếp hạng và hiển thị; điểm headline là editorial.

## Hợp đồng dữ liệu

- Bảng: `series`, `episodes`, `products`, `episode_products`,
  `research_log`, `decision_log`, `quarantine`, `entity_projection`,
  `automation_policies`, `policy_evaluations`, `automation_settings`,
  `schema_migrations`.
- `research_log` và `decision_log` **append-only**: trigger cấm
  UPDATE/DELETE; sửa sai bằng record mới tham chiếu record trước.
- Unique: `log_id`, `dedupe_key`, `(entity_type, entity_id, seq)`.
  Foreign key bật trên mọi connection. CHECK cho enum/trạng thái/điểm.
  JSON strict: cấm NaN/Infinity, sai kiểu bị từ chối.
- Log + projection cập nhật trong **cùng transaction** (SQLite), không
  bê cơ chế retry/readback của Sheets sang; idempotency bằng dedupe_key.
- Snapshot/projection là bản dựng lại được từ verified logs.
  `approval_status` chỉ dựng từ DECISION hợp lệ, không tin cờ approved.
- DECISION tối thiểu: decision_id, entity, decision, actor_type
  (`human`/`automation`), actor_id, decided_at, source
  (`manual`/`policy_engine`), policy_id/version/hash, authorization_id,
  evidence_log_ids, rule_results, reason, parent_decision_id.
  Automation không ghi dưới danh tính user.
- Quarantine bền vững: record gốc/tham chiếu, lý do/mã lỗi, thời điểm,
  validator version, trạng thái xử lý; nhóm trùng không tự chọn bản chuẩn.
- Migration có version + checksum; checksum lệch thì fail closed.

## Backup / Restore (P0)

- Backup bằng SQLite Online Backup API, ghi file tạm rồi atomic rename,
  kèm manifest: snapshot ID, schema version, thời điểm, kích thước,
  SHA-256, app version, integrity status. Không chứa secret.
- Backup tự động/trước migration, giữ nhiều phiên bản, vị trí độc lập
  với file DB chính (thư mục `backups/` trong app data).
- Restore: kiểm checksum/manifest/schema, `PRAGMA integrity_check`,
  foreign_key_check, uniqueness/log hash/parent, dựng lại projection,
  đối chiếu số entity/log/decision/quarantine; chỉ thay DB khi đạt,
  giữ DB cũ để rollback. Phải có test restore thật.

## Export

- Export Service tách khỏi Storage Adapter, đọc snapshot nhất quán
  (một read transaction cho nhiều bảng).
- CSV riêng từng bảng, Excel nhiều worksheet (filter, freeze header,
  ID dạng text), JSON có schema_version/timestamp/quan hệ, báo cáo
  trạng thái phê duyệt/thống kê/quarantine/bằng chứng.
- Chống formula injection (`= + - @`), phân biệt null/rỗng/0/false,
  không làm mất số 0 đầu của ID, xuất được DECISION_LOG riêng,
  chọn export hiện tại hoặc cả lịch sử.

## Automation Policy

- Bộ lọc do Káo đặt, riêng cho Series/Episode/Product: điểm editorial,
  bằng chứng, độ tin cậy, danh mục, commercial. Mỗi rule cho kết quả
  PASS/FAIL/UNKNOWN; **UNKNOWN không bao giờ là PASS**.
- Policy có id/version/hash, enabled, hiệu lực, điều kiện/ngưỡng,
  action_on_pass/fail/unknown, phạm vi ủy quyền, người duyệt/thời điểm.
- Mặc định **disabled + shadow mode**: chỉ đánh giá và ghi evaluation,
  không tự duyệt. Káo cấp quyền thật theo entity/action mới chạy thật.
- Tách quyền auto-approve và auto-run; không suy ra quyền này từ quyền kia.
- Kill switch toàn hệ thống và từng entity type. Policy hết hạn/hash sai
  thì fail closed. Evidence quarantine, decision thủ công mới hoặc yêu
  cầu sửa chưa xử lý chặn automation. Automation không tự sửa policy.
- Qua lọc + có ủy quyền → DECISION actor_type=automation ghi rõ
  policy/version/hash, rule_results, evidence, authorization.
  Không qua lọc → chờ Káo duyệt tay ở Approval Center.

## Giao diện & chia sẻ

- UI pastel dễ thương vịt vàng, trình bày như Sheet: Tổng quan, Series,
  Episodes, Products, Approval Center, Automation, Export Center,
  System Monitor/Backup. Badge approved mở được DECISION history.
- **Share chỉ bê app đi**: dữ liệu, export, đóng gói bàn giao nằm trong
  app; không cần file đính kèm rời.

## Thứ tự triển khai

Phase 0 Architecture Freeze → 1 SQLite Core → 2 Data Integrity &
Recovery → 3 Migration → 4 Export Service → 5 Automation Policy Engine
→ 6 UI → 7 End-to-end Gate (Káo duyệt trước vận hành thật).
Phase 3 nguồn thật/Phase 4 Claude thật nối sau qua ResearchTask/Result.

## Bổ sung review Nong + yêu cầu Káo (2026-12-19)

- **Authorization service:** cấp quyền automation phải qua đăng nhập chủ
  app (scrypt password, session token băm, CSRF double-submit); không
  hardcode `approved_by`. Grant ghi riêng scope `auto_approve`/`auto_run`,
  phạm vi entity, hiệu lực từ/đến, người cấp/thời điểm trong
  `automation_authorizations`. Mỗi lần evaluate tái tính policy hash,
  đối chiếu authorization record + cửa sổ hiệu lực; policy đổi → version/
  hash mới, authorization cũ bị thu hồi, fail closed.
- **Evidence provenance:** DECISION automation ghi đúng evidence log IDs
  đã qua Mu verification từ RESEARCH_LOG (raw result + mu_validation
  accepted + normalize/evaluate), không dùng `last_applied_log_id`.
- **Atomicity:** log + DECISION mirror + projection cùng một transaction
  SQLite; crash giữa chừng rollback toàn bộ. Quarantine write failure
  fail closed, không nuốt lỗi.
- **Restore:** đóng/khởi tạo lại connection/service trên cùng
  ResearchSystem sau restore; backup scheduler tự động + backup trước
  migration; rollback giữ DB cũ.
- **Connection Center:** chọn kiểu kết nối Claude — trình duyệt Muse
  (đăng nhập một lần rồi tự chạy), API (key chỉ qua tham chiếu kho an
  toàn `env:`/`vault:`, không lưu plaintext trong DB/log), mock/thủ công.
  Research vẫn mock tới Phase 3/4, ưu tiên đường không chi phí.
- **Source Registry:** ưu tiên TikTok/Facebook cho affiliate + content,
  cùng Google Trends/YouTube/GDELT/World Bank/OpenAlex; khai báo access
  method/API/terms/retention; chưa scrape, chưa nối thật.
- **Share chỉ bê app đi:** bundle bàn giao đóng gói trong app (database
  snapshot + export + manifest + hướng dẫn), không file đính kèm rời,
  không chứa secret.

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

- **Bundle import chống path traversal (P1):** containment chứng minh
  bằng `Path.relative_to()` trên path đã resolve trong
  `safe_bundle_target()`; từ chối absolute/drive/UNC/`..`/backslash/
  rỗng/trùng/`manifest.json`/symlink escape/sibling-prefix. Validate
  toàn bộ manifest trước khi ghi file đầu tiên.
- **Login lockout (P2):** 5 sai/15 phút → khóa 15 phút theo username
  và client IP, lưu bền vững ở `owner_login_throttle` (schema v4);
  `/login` trả 429 + `Retry-After`; success xóa bộ đếm; throttle
  không vào bundle.
- **Dependency sync (P2):** runner so hash `requirements.lock` với
  stamp trong `.venv` qua `scripts/sync_deps.py`; `.venv` cũ được
  cập nhật thay vì dùng tiếp âm thầm.
- **CI:** GitHub Actions chạy pytest trên push/PR.
- Test: **237 passed, 1 skipped** (`TEST_OUTPUT.txt`). Research mock,
  pinned commit không đổi.
