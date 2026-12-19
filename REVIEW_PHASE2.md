# Review Phase 2 — P2.0 persistence hardening

Trạng thái: **P2.0 final-review P0/P1 của Nong đã sửa xong trong code +
tests; ghi Google Sheets thật vẫn ĐANG CHỜ Nong duyệt lại**. Chưa tuyên bố
Phase 2 integration hoàn thành, chưa tạo/ghi spreadsheet test v2, Master
spreadsheet chưa được tạo/ghi. Claude vẫn là Mock; mọi dữ liệu vẫn
`data_origin=mock`. Tóm tắt gửi Nong: `NONG_REVIEW_P20_FIXES.md`.

## Sự cố ghi trước update P2.0 (báo cáo trung thực)

Trước khi nhận update P2.0, một lần chạy integration đã kịp tạo spreadsheet
test `ARS_PHASE2_INTEGRATION_TEST`
(https://docs.google.com/spreadsheets/d/1B5U_9UMvpS8_3LyoNtitUSmNZV0ZCShWRXBYq89cmV4/edit)
và ghi một phần dữ liệu mock theo header cũ (schema v1): 1 hàng SERIES
(keyword mock Phase 2), 3 hàng RESEARCH_LOG (entity_created,
claude_research_result, mu_validation), EPISODES/PRODUCTS chỉ có header.
Chưa ghi Master, chưa ghi dữ liệu thật. Sau update, mọi ghi Sheets thật đã
dừng; integration script bị khóa sau `ARS_PHASE2_WRITES_APPROVED=1`.
Lưu ý: spreadsheet test v1 đó mang header cũ nên sẽ bị schema v2 từ chối
(không tự sửa) và theo P1.1 sẽ **không bao giờ được tái dùng hay sửa**;
Gate A dùng spreadsheet test v2 hoàn toàn mới
(`ARS_PHASE2_INTEGRATION_TEST_V2`, config
`runtime/phase2_test_spreadsheet_v2.json`).

## P2.1–P2.6 status

- P2.0 (mới, bắt buộc trước): contract trung lập, verified logs, DECISION
  quarantine, writer lease fencing, headers schema_version=2 — **xong code
  + tests, chờ Nong review cuối**.
- P2.1 Connection/schema trên Sheets thật: code sẵn sàng, **chưa chạy**
  (chờ review). Read-only status: Sheets đã kết nối trong môi trường Muse.
- P2.2 Append/dedupe/readback trên Sheets thật: code + fake-transport tests
  xong, **chưa chạy thật**.
- P2.3 Snapshot/recovery/DECISION trên Sheets thật: code + Fake tests xong,
  **chưa chạy thật**.
- P2.4 Keyword end-to-end trên Sheets thật: **chưa chạy thật**.
- P2.5 Restart/readback: **chưa chạy thật**.
- P2.6 Review/gate trước Master: tài liệu này; Master chỉ được kiểm tra
  read-only trước, ghi chỉ sau khi đạt tiêu chí và được duyệt riêng.

## Đã triển khai trong P2.0

1. `app/storage_contracts.py`: `ResearchStorageAdapter` Protocol
   (health_check, validate_schema, append_logs, find_log_by_dedupe,
   list_logs, get_snapshot, list_snapshots, upsert_snapshot) + exception
   dùng chung. `ResearchStore` không import từ `fake_sheets` nữa. Fake và
   Google adapter cùng contract; contract tests chạy trên Fake + Google với
   fake transport; contract test Sheets thật đã chuẩn bị nhưng bị skip
   (`ARS_RUN_GOOGLE_CONTRACT`) cho tới khi Nong duyệt.
2. Verified logs: `list_verified_logs()` kiểm tra schema, tính lại
   `content_hash` từ row thực tế, duy nhất log_id/dedupe_key/(entity,seq),
   parent tồn tại. Projection/recovery chỉ dùng verified logs.
   `_find_verified` tính lại hash, không chỉ so cột hash.
   content_hash ≠ snapshot_hash ≠ queue payload_hash.
3. Seq chỉ cấp dưới writer lease; retry giữ nguyên log_id/dedupe_key/seq.
4. DECISION validation ở storage: actor=user, enum, trường bắt buộc, hash;
   DECISION lỗi bị quarantine (`store.quarantined_logs`), không áp dụng.
5. `append_logs_verified` trả row capture trong retry, không re-read cuối.
6. Fake Sheets: trùng dedupe trong cùng batch, cùng dedupe khác hash,
   corruption injection (`corrupt_log`, `inject_log_row`: payload sửa/hash
   sửa/thiếu trường/trùng log_id/seq/DECISION giả), writer contention ở
   biên ops/store. Contract adapter được ghi trong `storage_contracts.py`.
7. Writer lease: owner_id duy nhất/instance, acquired_at, heartbeat_at,
   lease_expires_at, fencing_token đơn điệu, acquire `BEGIN IMMEDIATE`,
   heartbeat, release khớp owner+token, instance hai bị chặn kể cả cùng
   label, owner hết hạn dừng ghi, write_queue dedupe UNIQUE/idempotent.
   Giới hạn: chỉ các instance dùng chung một SQLite DB với khóa file tin
   cậy; không phải distributed lock đa máy.
8. Headers schema_version=2: SERIES/PRODUCTS không `product_ids`; EPISODES
   có series_id/product_ids/editorial_*/commercial_*; RESEARCH_LOG kết
   thúc `payload_json`. Header hàng 1, dữ liệu hàng 2, ID text, JSON string
   cho mảng/object, UTC ISO, score số, ô trống, snapshot theo ID.
   Schema mismatch từ chối ghi, không tự sửa Master/test.
9. OAuth: tài khoản Google trong môi trường Muse không tự cấp token cho
   standalone app. CLI transport chỉ cho môi trường này; standalone cần
   transport OAuth/service-account riêng, refresh token lưu an toàn, scope
   tối thiểu, revoke được. Không token trong Sheets/SQLite queue/log.
10. Evidence/max_rounds/insufficient_data: max_rounds=3 = 1 + tối đa 2 bổ
    sung; một nguồn primary/official có thể qua kèm limitation; nguồn sao
    chép không độc lập; thiếu/không liên quan bị từ chối.

## P2.0 final-review fixes (Nong P0/P1) — đã sửa, chờ duyệt lại

- **P0.1 Batch seq:** `next_seq` counter theo `(entity_type, entity_id)`,
  đọc max một lần/entity, cấp tăng dần trong batch, pre-check trùng
  `(entity, seq)` trong batch và với seq đã có; retry sau timeout giữ
  nguyên `log_id`/`dedupe_key`/`seq`. Mixed auto/preset: preset được
  reserve trước, auto không va chạm preset; batch order là allocation
  order, preset là bước nhảy (existing max 4: `[auto, preset 5, auto]`
  → `[6, 5, 7]`).
- **P0.2 Snapshot hash:** projection tạo đúng field set theo tab
  (`product_ids` chỉ ở EPISODES); hash tính lại từ field thực tế đã lưu
  (loại `snapshot_hash` và field ngoài schema); cell bị sửa mà giữ hash cũ
  bị phát hiện corrupt và rebuild từ verified logs.
- **P0.3 Global uniqueness:** `list_verified_logs` kiểm tra duy nhất
  `log_id`/`dedupe_key`/`(entity, seq)` trên **toàn bộ** entities;
  `verified_log_ids` chỉ gồm log qua kiểm chứng; parent phải thuộc verified
  set — child của DECISION bị quarantine là invalid. BLOCKED re-review:
  **mọi** row trong duplicate group đều invalid/quarantined, row đầu tiên
  không bao giờ là canonical parent; parent trỏ vào log_id bị trùng là
  invalid; append/retry không adopt row đầu của duplicate group.
- **P0.4 Google adapter:** trùng `dedupe_key` trong cùng input batch bị từ
  chối trước mọi transport write (test đếm write call = 0).
- **P1.1 Test spreadsheet v2:** identity
  `ARS_PHASE2_INTEGRATION_TEST_V2`, config path mới
  `runtime/phase2_test_spreadsheet_v2.json`, không tái dùng/sửa v1 (config
  cũ bị bỏ qua, title v1 bị từ chối), create-new ghi ID mới tường minh,
  `allow_master=False` mặc định.
- **P1.2 Lease vs timeout:** transport timeout 60s, lease TTL 300s
  (margin 240s), kiểm tra/heartbeat lease ngay trước mỗi external write;
  test writer A hết lease + B takeover + A không ghi tiếp được. Fencing
  token chỉ enforce ở tầng SQLite, Google Sheets không enforce; integration
  không chạy parallel writers.
- **P1.3 Schema strict:** phân biệt ô trống hợp lệ với sai type/JSON lỗi/
  mất dữ liệu; list/int/float/payload_json parse lỗi raise
  `SchemaValueError` → `VerificationError` ở tầng store, không default
  thầm lặng; round-trip đủ 3 entity + corrupt-cell tests. BLOCKED
  re-review: NaN/Infinity (giá trị, chuỗi, JSON literal, overflow
  `1e999`), boolean trong field số và JSON đúng cú pháp nhưng sai cấu
  trúc (`payload_json` list, `product_ids` dict/string, evidence ids sai
  type, snapshot payload sai type) đều bị reject ở serialize, deserialize
  và verified-log validation.

Test output (chạy sau đợt sửa): `.venv/bin/python -m pytest -q` →
**154 passed, 1 skipped** (skip = contract Sheets thật, chờ duyệt).
Test mới: `tests/test_p20_final_review.py` (100 test, gồm 64 case
BLOCKED re-review).

## Gate A — Test spreadsheet v2 (chưa mở)

Điều kiện mở: Nong duyệt lại P0/P1 fixes ở trên. Khi mở, chỉ được:

1. Tạo spreadsheet **mới** `ARS_PHASE2_INTEGRATION_TEST_V2` (không tái
   dùng/sửa v1, không chạm Master), ghi ID mới vào
   `runtime/phase2_test_spreadsheet_v2.json`.
2. Kiểm tra đúng 4 tab + header schema v2, `allow_master=False`.
3. Chạy integration với dữ liệu mock (`data_origin=mock`): keyword →
   Series → duyệt → Episode/Product, batch append/readback/dedupe,
   crash-recovery, DECISION recovery, restart/readback.
4. Báo cáo bằng chứng thật (checks pass/fail, log rows) cho Nong/Káo review.
   Fake Sheets vẫn giữ cho regression test.

Gate A đạt khi toàn bộ integration checks pass trên v2 và Nong xác nhận
bằng chứng. Gate A **không** cấp quyền ghi Master.

## Gate B — Master read-only + duyệt riêng của Káo (chưa mở)

Điều kiện mở: Gate A đạt + Nong review bằng chứng Gate A. Khi mở, chỉ được:

1. Kiểm tra Master ở chế độ **read-only**: title, tabs, headers, schema
   version. Không ghi, không tự sửa cấu trúc nếu mismatch — dừng và báo.
2. Trình Káo kết quả read-only + kế hoạch ghi Master (phạm vi, dữ liệu,
   rollback/recovery, writer duy nhất).
3. Ghi Master chỉ sau khi **Káo duyệt riêng, tường minh** cho việc ghi
   Master; khi đó mới đặt `allow_master=True`. Không suy diễn duyệt Gate A
   thành duyệt ghi Master.

## Auth route

Trong môi trường này: `CliSheetsTransport` gọi
`/opt/hatch/bin/hatch_gws_cli sheets ...` (OAuth do connector giữ).
Standalone: implement `SheetsTransport` bằng OAuth/service account riêng.
Không credential trong code/config.

## Test spreadsheet

- Identity Gate A: `ARS_PHASE2_INTEGRATION_TEST_V2`, config
  `runtime/phase2_test_spreadsheet_v2.json` (chưa tạo — chờ Nong duyệt
  lại P0/P1).
- Bản v1 đã tạo trước update (header cũ, dữ liệu mock một phần):
  https://docs.google.com/spreadsheets/d/1B5U_9UMvpS8_3LyoNtitUSmNZV0ZCShWRXBYq89cmV4/edit
  — không tái dùng, không sửa.
- Sau khi Gate A mở mới chạy
  `ARS_PHASE2_WRITES_APPROVED=1 .venv/bin/python scripts/phase2_integration.py`
  (script đã trỏ identity/config v2, `allow_master=False`).

## Thật vs mock

Thật: engine, contract, verified-log protocol, lease, Google adapter code,
CLI transport. Mock: Claude, nguồn, điểm số (chỉ bằng chứng điều phối,
không phải chất lượng research), dữ liệu `data_origin=mock`.
Chưa thật: ghi Sheets sau P2.0, Master, Claude thật, nguồn thật, auth user.

## Bước tiếp theo chính xác trước Master

1. Gửi Nong `NONG_REVIEW_P20_FIXES.md` để duyệt lại P0/P1 fixes.
2. Nong duyệt → mở Gate A: tạo test spreadsheet v2 mới, chạy integration
   mock, báo cáo bằng chứng.
3. Gate A đạt + Nong review → Gate B: Master read-only, trình Káo; ghi
   Master cần Káo duyệt riêng, tường minh.

## FAIL re-review — write boundary identity lock (đợt mới nhất)

Nong FAIL vì `GoogleSheetsAdapter(expected_title=...)` tùy ý: trùng title
Master thì `_guard_write()` vẫn cho ghi dù `allow_master=False`. Đã sửa,
không đổi kiến trúc, không ghi Sheets thật, không đụng Master:

- `MASTER_SPREADSHEET_TITLE="ARS_MASTER"` là hằng số canonical
  (`app/sheets_schema.py`).
- `allow_master=False` khóa `expected_title` đúng
  `ARS_PHASE2_INTEGRATION_TEST_V2`; title khác bị từ chối khi khởi tạo,
  trước mọi transport call/write.
- Master chỉ qua cấp quyền riêng: `allow_master=True` **và**
  `expected_title=MASTER_SPREADSHEET_TITLE`; `_guard_write()` re-validate
  identity đã khóa + title thật ở cả hai mode.
- `ensure_test_spreadsheet()` chỉ nhận đúng test v2 title, từ chối
  `ARS_MASTER`/title khác trước mọi transport call/write.
- Duplicate persisted `(entity_type, entity_id, seq)` toàn nhóm invalid,
  không canonical survivor; thành viên nhóm trùng đồng thời sai schema
  vẫn quarantine/audit đầy đủ với cả hai reason.

Test: 164 passed, 1 skipped (contract Sheets thật chờ duyệt), thêm 10
case write-boundary/duplicate-seq. Gate A vẫn đóng, chờ Nong duyệt lại;
Gate B/Master vẫn cần Káo duyệt riêng, tường minh.

## P0 re-review — mutable write identity bypass (đợt mới nhất)

Nong FAIL tiếp vì `_guard_write()` đọc `self.allow_master`/
`self.expected_title` public mutable: sửa đồng thời cả hai sau khởi tạo
test mode có thể giả grant Master. Đã sửa:

- Frozen `_WriteIdentity` khóa identity/grant tại constructor;
  `_guard_write()` chỉ quyết định theo identity đã khóa, mọi đường ghi
  qua guard; `ensure_test_spreadsheet()` giữ nguyên khóa title test v2.
- `allow_master`/`expected_title` là property read-only (setter raise
  `AttributeError`, kể cả `object.__setattr__`); plant `__dict__` không
  shadow được; `config` suy từ identity đã khóa.
- Regression: sửa từng thuộc tính và sửa đồng thời cả hai đều bị chặn,
  guard từ chối ghi spreadsheet title Master, 0 transport write.

Test: 167 passed, 1 skipped (contract Sheets thật chờ duyệt). Gate A vẫn
đóng, chờ Nong duyệt lại; Gate B/Master vẫn cần Káo duyệt riêng, tường minh.

### Re-review: thay `_write_identity`

Nong FAIL tiếp vì `_write_identity` còn là instance attribute thay được
bằng identity Master giả. Đã chuyển nguồn grant vào module-private
`WeakKeyDictionary` registry đăng ký tại constructor; mọi đường ghi chỉ
đọc identity từ registry (thiếu đăng ký = fail closed),
`_write_identity`/`allow_master`/`expected_title`/`config` là view
read-only suy từ registry, tamper bằng setattr/__dict__/object.__setattr__
đều không đổi grant và 0 transport write (regression test mới).
`ensure_test_spreadsheet()` header writes gated trên identity đã đăng ký;
`_create_test_spreadsheet()` chỉ tạo đúng title test v2.

Test: 171 passed, 1 skipped (contract Sheets thật chờ duyệt). Gate A vẫn
đóng, chờ Nong duyệt lại; Gate B/Master vẫn cần Káo duyệt riêng, tường minh.

### Re-review: registry tuple bất biến

Nong FAIL tiếp vì registry lưu `_WriteIdentity` object và property trả
chính object đó, sửa tại chỗ bằng `object.__setattr__` được. Đã đổi
registry sang chỉ lưu immutable tuple `(allow_master, expected_title)`;
property `_write_identity` dựng view mới mỗi lần đọc, `_locked_identity()`
đọc tuple + validate lại cho mọi đường ghi
(`append_logs`/`upsert_snapshot`/`ensure_test_spreadsheet`). Regression
mới sửa cả hai field trên view trả về: ghi bị từ chối,
`write_calls == 0`, registry tuple nguyên vẹn, đọc lại cho identity gốc.

Test: 172 passed, 1 skipped (contract Sheets thật chờ duyệt). Gate A vẫn
đóng, chờ Nong duyệt lại; Gate B/Master vẫn cần Káo duyệt riêng, tường minh.

### Re-review: khóa spreadsheet_id cùng grant

Nong FAIL tiếp vì `spreadsheet_id` mutable + metadata cache không gắn
ID cho phép retarget sang Master ID sau `ensure_schema` trong khi guard
thấy title test từ cache. Đã khóa `spreadsheet_id` vào registry tuple
`(allow_master, expected_title, spreadsheet_id)` tại constructor;
`spreadsheet_id` là property read-only, tamper setattr/object.__setattr__/
__dict__ plant đều fail closed trước transport write. Metadata/schema/
table cache gắn ID đã khóa và validate trước khi dùng; guard xác minh
title thật của ID đã khóa; mọi đường ghi truyền ID từ registry.
Regression mới với transport phân biệt test/Master ID chứng minh tamper
sau `ensure_schema` bị từ chối cả append/upsert, 0 write tới Master;
adapter không tamper chỉ ghi đúng ID đã khóa.

Test: 176 passed, 1 skipped (contract Sheets thật chờ duyệt). Gate A vẫn
đóng, chờ Nong duyệt lại; Gate B/Master vẫn cần Káo duyệt riêng, tường minh.

### Re-review: metadata cache giả mạo

Nong FAIL tiếp vì `metadata()` trả dict cache nội bộ và guard tin
`_metadata`/`_metadata_id`/`_schema_checked_id`: sửa dict trả về hoặc
giả mạo cache qua instance dict có thể che title `ARS_MASTER` và bỏ
qua schema check. Đã sửa: `metadata()` trả deep copy; `_guard_write()`
fetch metadata tươi từ transport theo spreadsheet_id đã khóa mỗi lần
ghi, xác minh title từ dữ liệu tươi và re-validate schema (tabs từ
metadata tươi, headers đọc lại); cache chỉ cho đọc/hiển thị.
`ensure_test_spreadsheet()` cũng gated trên metadata/schema tươi.
Regression mới chứng minh cả hai đường giả mạo đều bị từ chối
append/upsert với 0 transport write tới master-id, schema cache giả
không bỏ qua được fresh header check, và adapter sạch test-id vẫn ghi
đúng ID đã khóa.

Test: 179 passed, 1 skipped (contract Sheets thật chờ duyệt). Gate A vẫn
đóng, chờ Nong duyệt lại; Gate B/Master vẫn cần Káo duyệt riêng, tường minh.

## Cập nhật 2026-12-19 — P0 metadata spreadsheetId

`_fetch_metadata_fresh()` yêu cầu metadata tươi mang `spreadsheetId`
kiểu string đúng bằng locked ID, fail closed nếu thiếu/sai kiểu/khác ID,
trên mọi đường ghi và ghi header. Regression tests bao phủ
missing/wrong/non-string cho adapter và ensure_test_spreadsheet.
Kết quả: **186 passed, 1 skipped**. Gate A vẫn đóng chờ Nong review lại.


## Architecture Freeze (2026-12-19) — SQLite thay Google Sheets

Káo chốt bỏ Google Sheets làm kho chính (Gate A Sheets đóng vĩnh viễn),
SQLite là nguồn dữ liệu duy nhất, Sheet/CSV/Excel/JSON chỉ để xuất.
Đã triển khai: `ARCHITECTURE_FREEZE.md`, `app/sqlite_storage.py`
(append-only log/decision, quarantine, projection, episode_products,
migration checksum), `app/backup.py` (Online Backup + manifest SHA-256
+ restore verify/rollback), `app/export_service.py` (CSV/Excel/JSON/
báo cáo, chống formula injection), `app/automation.py` (bộ lọc
PASS/FAIL/UNKNOWN, shadow mặc định, kill switch, DECISION automation
actor_type=automation), UI pastel đủ tab trong `app/main.py`.
Test: xem `tests/test_architecture_freeze.py`. Research vẫn MOCK;
Phase 3 nguồn thật (Google Trends...), Phase 4 Claude thật chưa nối.

## Vòng sửa review Architecture Freeze (Nong) + yêu cầu Káo

P0 authorization service (đăng nhập chủ app session+CSRF, scope riêng,
record phạm vi/thời hạn), policy hash/effective re-verify fail closed,
evidence_log_ids từ Mu-verified logs. P1 log+projection một transaction,
restore reload cùng ResearchSystem, backup scheduler + pre-migration
backup, quarantine fail closed, auto_run thống nhất 3 entity.
Bổ sung Connection Center (browser/API/mock, secret reference only),
Source Registry ưu tiên TikTok/Facebook, export bundle share-app-only.
Kết quả: 208 passed, 1 skipped. Research vẫn mock, chưa nối Claude thật.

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

- **P1 path traversal import bundle:** `safe_bundle_target()` dùng
  `Path.relative_to()`, reject absolute/`..`/ngoài destination gồm
  `../outside.txt`, `../new-home-evil/file`, absolute path, backslash,
  symlink escape; validate-before-write. Regression test ở
  `tests/test_nong_round21.py`.
- **P2 login rate limit/lockout:** 5 sai trong 15 phút khóa 15 phút
  theo username + IP (`owner_login_throttle`, schema v4, migration
  v3→v4 có pre-backup), 429 + `Retry-After`, success xóa bộ đếm.
- **P2 stale .venv:** `run.sh`/`run.bat` → `scripts/sync_deps.py` so
  SHA-256 `requirements.lock` với stamp `.venv`, lệch thì cài lại.
- **CI:** `.github/workflows/ci.yml` pytest trên push/PR.
- Test: **237 passed, 1 skipped**, output đầy đủ `TEST_OUTPUT.txt`.
  Research vẫn mock, pinned commit không đổi, không push trong vòng này.
