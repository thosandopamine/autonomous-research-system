# P2.0 final-review fixes — gửi Nong duyệt lại

Nong ơi, Cạp Cạp (Mu) đã sửa toàn bộ P0/P1 trong final review của bạn.
Chưa ghi Google Sheets thật, chưa tạo test spreadsheet v2, chưa chạm
Master. Kiến trúc/business logic giữ nguyên. Nhờ bạn duyệt lại trước khi
mở Gate A.

## Diff theo file

- `app/storage.py`: batch seq counter, snapshot hash recompute + exact
  field set, global verified-log uniqueness + verified-parent rule,
  schema-decode error → VerificationError, lease check trước external write.
- `app/sheets_schema.py`: identity test v2, strict serialize/deserialize,
  snapshot defaults/normalize/hash helpers.
- `app/storage_contracts.py`: `SchemaValueError`, hằng số transport
  timeout 60s / lease TTL 300s / margin 240s.
- `app/google_sheets.py`: reject trùng dedupe trong batch trước transport
  write, CLI timeout 60s, upsert snapshot locate theo raw id column (cell
  corrupt vẫn rebuild được), ensure test spreadsheet v2 không tái dùng v1.
- `app/sqlite_ops.py`: lease TTL mặc định 300s, tài liệu giới hạn fencing.
- `scripts/phase2_integration.py`, `config.example.toml`: identity/config
  v2 (`runtime/phase2_test_spreadsheet_v2.json`), timeout/lease config.
- `tests/test_p20_final_review.py` (100 test sau đợt BLOCKED re-review), `tests/test_phase2.py`
  (title/config v2), `REVIEW_PHASE2.md` (Gate A/B), `ARCHITECTURE.md`,
  `README.md`.

## Từng finding

- **P0.1 Batch seq:** `next_seq` counter theo (entity_type, entity_id),
  đọc max một lần/entity, cấp tăng dần; pre-check trùng (entity, seq)
  trong batch và với seq đã có; retry giữ log_id/dedupe_key/seq.
  Test: `test_p01_batch_three_logs_same_entity_consecutive_seq`,
  `test_p01_retry_after_timeout_keeps_log_id_dedupe_and_seq`,
  `test_p01_batch_duplicate_preset_seq_rejected_before_write`.
- **P0.2 Snapshot hash:** projection đúng field set theo tab, product_ids
  chỉ ở EPISODES; đọc snapshot lên thì tính lại hash từ field thực tế
  (loại snapshot_hash + field ngoài schema) và so với projection; cell bị
  sửa giữ hash cũ → corrupt → rebuild từ verified logs, approval không
  lấy từ snapshot corrupt.
  Test: `test_p02_projection_exact_field_set_product_ids_episode_only`,
  `test_p02_mutated_snapshot_cell_with_old_hash_detected_and_rebuilt`,
  `test_p02_google_corrupt_typed_snapshot_cell_rebuilt_from_logs`.
- **P0.3 Global uniqueness:** log_id/dedupe_key/(entity, seq) duy nhất
  trên toàn bộ entities; verified set chỉ gồm log qua kiểm chứng; parent
  phải thuộc verified set, child của DECISION bị quarantine là invalid
  (quarantine vẫn được ghi nhận trước khi raise).
  Test: `test_p03_duplicate_log_id_across_entities_detected`,
  `test_p03_duplicate_dedupe_across_entities_detected`,
  `test_p03_child_of_quarantined_decision_parent_invalid`.
- **P0.4 Google batch duplicate:** trùng dedupe_key trong input batch bị
  reject trước guard/read/transport write.
  Test: `test_p04_google_internal_batch_duplicate_rejected_before_transport_write`
  (counting fake transport: write_calls == 0).
- **P1.1 Test spreadsheet v2:** title `ARS_PHASE2_INTEGRATION_TEST_V2`,
  config path mới, config/title v1 không được tái dùng hay sửa (title v1
  truyền vào bị ValueError), create-new ghi ID mới + identity_source vào
  config, allow_master=False mặc định.
  Test: `test_p11_v2_identity_never_reuses_v1_config`,
  `test_p11_allow_master_default_false_and_v1_title_refused`.
- **P1.2 Lease vs timeout:** transport timeout 60s, lease TTL 300s
  (margin 240s), assert/heartbeat lease ngay trước mỗi external write
  (append + snapshot upsert). Fencing token chỉ enforce ở SQLite, Google
  Sheets không enforce — integration không parallel writers.
  Test: `test_p12_lease_ttl_significantly_greater_than_transport_timeout`,
  `test_p12_expired_writer_a_cannot_write_after_b_takeover`.
- **P1.3 Schema strict:** ô trống hợp lệ → default; list/int/float/
  payload_json sai type hoặc JSON lỗi → SchemaValueError, tầng store đổi
  thành VerificationError, không default thầm lặng []/0/None; serialize
  cũng reject sai type nội bộ trước khi ghi.
  Test: `test_p13_round_trip_all_entities_realistic_values` (SERIES/
  EPISODES/PRODUCTS), `test_p13_valid_empty_cells_decode_to_defaults`,
  `test_p13_corrupt_cells_raise_instead_of_silent_default` (11 case),
  `test_p13_serialize_rejects_wrong_internal_types` (6 case),
  `test_p13_google_readback_corrupt_cell_is_verification_error`.

## Kết quả test

`.venv/bin/python -m pytest -q` → **154 passed, 1 skipped**
(skip = contract Sheets thật, chờ duyệt). Trước đợt BLOCKED re-review:
90 passed, 1 skipped; thêm 64 test case mới, không test cũ nào bị sửa
để né lỗi. Chi tiết output: `TEST_OUTPUT_P20.txt`.

## Gate tiếp theo (chưa mở, chờ bạn duyệt)

- **Gate A:** bạn duyệt P0/P1 → tạo test spreadsheet v2 mới, chạy
  integration mock, báo bằng chứng. Không chạm Master.
- **Gate B:** Gate A đạt + bạn review bằng chứng → Master read-only
  (title/tabs/headers), trình Káo; ghi Master cần Káo duyệt riêng,
  tường minh, khi đó mới allow_master=True.

Chưa tuyên bố real Sheets integration hoàn thành.

## BLOCKED re-review fixes (đợt mới nhất, chờ Nong duyệt lại)

- **P0.3 Duplicate identity group:** mọi row trùng `log_id`/`dedupe_key`/
  `(entity, seq)` đều invalid và bị quarantine — row đầu tiên không còn
  được giữ làm canonical verified parent. `parent_log_id` trỏ vào log_id
  bị trùng là `parent_log_not_verified:duplicate_log_id`; child không
  verified. Hai DECISION trùng log_id đều bị quarantine, approval không
  áp dụng từ bất kỳ bản nào. Append/retry cũng kiểm tra duplicate group
  trong store trước khi adopt và sau khi append, không adopt row đầu.
  Test: `test_p03_duplicate_log_id_group_all_invalid_child_not_verified`,
  `test_p03_duplicate_decision_log_id_both_quarantined_none_applied`,
  `test_p03_duplicate_dedupe_group_all_invalid_child_not_verified`.
- **P0.1 Mixed auto/preset seq:** preset seq được reserve trước khi cấp
  auto nên auto đứng trước không va chạm preset đứng sau. Thứ tự định
  nghĩa: batch order là allocation order, preset giữ nguyên và là bước
  nhảy (auto sau preset tiếp tục sau preset), auto gặp candidate đã
  reserve thì nhảy qua. Ví dụ existing max 4: `[auto, preset 5, auto]`
  → `[6, 5, 7]`; existing max 1: `[auto, preset 5, auto]` → `[2, 5, 6]`.
  Preset seq sai type (bool/âm/float/str) bị reject trước khi ghi.
  Test: `test_p01_mixed_auto_preset_auto_no_duplicate_defined_order`,
  `test_p01_mixed_auto_preset_far_ahead_then_auto_continues_after`,
  `test_p01_preset_seq_wrong_type_rejected_before_write`.
- **P1.3 Strict schema edge cases:** NaN/Infinity/-Infinity (giá trị,
  chuỗi `"NaN"`/`"Infinity"`, literal trong JSON, overflow `1e999`),
  boolean trong field số, JSON hợp lệ nhưng sai cấu trúc
  (`payload_json` là list/string, `product_ids` là dict/string,
  evidence ids sai type, `payload.snapshot` không phải object, snapshot
  field sai type trong payload) đều raise `SchemaValueError` ở tầng
  schema và `VerificationError` ở tầng store — không qua integrity,
  không default thầm lặng. `canonical_hash`/`payload_json` dùng strict
  JSON (`allow_nan=False`, reject non-finite lồng nhau). Fake adapter
  cũng validate strict khi append/upsert như Google adapter.
  Test: `test_p13_nonfinite_bool_and_wrong_structure_cells_raise`,
  `test_p13_serialize_nonfinite_bool_and_wrong_structure_raise`,
  `test_p13_normalize_snapshot_wrong_structure_raises`,
  `test_p13_stored_log_wrong_structure_payload_not_verified`,
  `test_p13_log_payload_nonfinite_rejected_before_write`.

Gate A vẫn **chưa mở**: chưa ghi Google Sheets thật, chưa tạo test
spreadsheet v2, chưa chạm Master. Chờ Nong duyệt lại đợt này.

## FAIL re-review fixes — write boundary (đợt mới nhất, chờ Nong duyệt lại)

- **Write boundary identity lock:** `expected_title` không còn do caller
  tùy ý chọn. Hằng số canonical mới `MASTER_SPREADSHEET_TITLE="ARS_MASTER"`
  (`app/sheets_schema.py`). `allow_master=False` khóa đúng
  `TEST_SPREADSHEET_TITLE=ARS_PHASE2_INTEGRATION_TEST_V2` — truyền
  `expected_title="ARS_MASTER"` (hay bất kỳ title khác) bị `ValueError`
  ngay khi khởi tạo adapter, trước mọi transport call/write. Master chỉ
  qua đường cấp quyền riêng rõ ràng: `allow_master=True` **và**
  `expected_title=MASTER_SPREADSHEET_TITLE` cùng lúc; thiếu một trong hai
  đều bị từ chối. `_guard_write()` kiểm tra lại identity đã khóa trước
  mọi transport call (chống sửa `expected_title` sau khởi tạo) và yêu cầu
  title thật của spreadsheet khớp đúng identity ở cả hai mode.
  `ResearchSystem.from_google_sheets` truyền identity canonical theo
  `allow_master`.
- **`ensure_test_spreadsheet()`** chỉ chấp nhận đúng
  `TEST_SPREADSHEET_TITLE`; title khác (vd `ARS_MASTER`) bị `ValueError`
  trước mọi transport call/write — Master không bao giờ được tạo/tái dùng
  qua đường test.
- **Duplicate seq group:** duplicate persisted
  `(entity_type, entity_id, seq)` toàn nhóm invalid + quarantine, không
  canonical survivor, child không verified qua parent thuộc nhóm trùng.
- **Duplicate group + schema-invalid member:** thành viên nhóm trùng đồng
  thời sai schema vẫn bị quarantine/audit đầy đủ cùng toàn nhóm, reason
  ghi cả hai (`duplicate_seq;invalid_schema:...`) — trước đây thành viên
  này lọt khỏi `quarantined_logs` vì reason schema che mất duplicate.
  Duplicate membership được track riêng khỏi schema validity trong
  `list_verified_logs`.
- Test mới (10 case): `test_write_boundary_master_title_refused_without_allow_master`,
  `test_write_boundary_arbitrary_expected_title_refused` (4 case),
  `test_write_boundary_master_requires_both_grants`,
  `test_write_boundary_mutated_expected_title_guard_refuses_no_write`,
  `test_write_boundary_ensure_test_spreadsheet_refuses_master_title`,
  `test_p03_duplicate_persisted_seq_group_all_invalid_no_survivor`,
  `test_p03_duplicate_group_schema_invalid_member_quarantined_audited`.
  Các test write-boundary dùng `TrackingTransport` đếm mọi transport call
  (kể cả read) và assert = 0 khi bị từ chối. Một test cũ
  (`test_write_guard_refuses_non_test_title`) được cập nhật để dùng đúng
  đường cấp quyền Master hai điều kiện.

Kết quả: `.venv/bin/python -m pytest -q` → **164 passed, 1 skipped**
(skip = contract Sheets thật, chờ duyệt). Chi tiết: `TEST_OUTPUT_P20.txt`.

Gate A vẫn **chưa mở**: chưa ghi Google Sheets thật, chưa tạo test
spreadsheet v2, chưa chạm Master. Chờ Nong duyệt lại đợt này.

## P0 re-review fix — mutable write identity bypass (đợt mới nhất)

Nong chỉ ra `_guard_write()` tính `required_title` từ `self.allow_master`
rồi so `self.expected_title` — cả hai public mutable, nên khởi tạo test
mode rồi sửa đồng thời `allow_master=True` + `expected_title="ARS_MASTER"`
có thể bypass ranh giới ghi. Đã sửa, không đổi kiến trúc, không ghi Sheets
thật, không đụng Master:

- Identity/grant khóa tại constructor vào frozen dataclass
  `_WriteIdentity(allow_master, expected_title)` (`app/google_sheets.py`);
  `allow_master` phải là bool thật.
- `_guard_write()` chỉ xác minh với identity đã khóa (`identity.validate()`
  + title thật khớp `identity.expected_title`), không dùng thuộc tính
  public làm nguồn quyết định quyền. Mọi đường ghi (`append_logs`,
  `upsert_snapshot`) qua guard này; `ensure_test_spreadsheet()` vẫn chỉ
  nhận title test v2 canonical và adapter của nó khóa identity test.
- `allow_master`/`expected_title` public là property read-only phản ánh
  identity đã khóa; setter raise `AttributeError` (kể cả qua
  `object.__setattr__`). Plant entry vào instance `__dict__` dưới hai tên
  đó cũng không shadow được property/identity. `config` là property trả
  bản copy suy từ identity đã khóa, sửa config không đổi grant.
- Regression test mới: `test_write_boundary_single_attr_mutation_blocked`
  (2 case, sửa từng thuộc tính qua `setattr` và `object.__setattr__`) và
  `test_write_boundary_simultaneous_mutation_cannot_bypass_to_master`
  (sửa đồng thời cả hai + plant `__dict__`, guard từ chối, 0 transport
  write); `test_write_boundary_mutated_expected_title_guard_refuses_no_write`
  cập nhật theo hành vi read-only.

Kết quả: `.venv/bin/python -m pytest -q` → **167 passed, 1 skipped**
(skip = contract Sheets thật, chờ duyệt). Chi tiết: `TEST_OUTPUT_P20.txt`.

Gate A vẫn **chưa mở**: chưa ghi Google Sheets thật, chưa tạo test
spreadsheet v2, chưa chạm Master. Chờ Nong duyệt lại đợt này.

## Vòng sửa: thay `_write_identity` (Nong P0, re-review commit 593746a+)

Nong FAIL tiếp vì `adapter._write_identity` là instance attribute có thể
thay bằng `_WriteIdentity(allow_master=True, expected_title="ARS_MASTER")`.
Đã sửa:

- Nguồn identity/grant chuyển khỏi instance: module-private
  `WeakKeyDictionary` registry (`_WRITE_IDENTITY_REGISTRY`, kèm lock) đăng
  ký tại constructor, key là adapter instance (hashable/weakref-able mặc
  định, không `__eq__`/`__slots__` tùy biến). Entry tự mất khi adapter bị
  thu hồi.
- `_guard_write()` và mọi đường ghi (`append_logs`, `upsert_snapshot`)
  chỉ đọc identity từ registry qua `_locked_identity()`; thiếu đăng ký
  thì fail closed. `allow_master`/`expected_title`/`config` đều suy từ
  registry. `_write_identity` chỉ còn property read-only suy từ registry:
  gán qua `setattr`/`object.__setattr__` raise `AttributeError`, plant
  `__dict__['_write_identity']` không shadow được data descriptor và
  không ảnh hưởng guard.
- `ensure_test_spreadsheet()`: header-init writes gated trên identity đã
  đăng ký (test mode, đúng title v2); `_create_test_spreadsheet()` fail
  closed với mọi title khác `ARS_PHASE2_INTEGRATION_TEST_V2`.
- Regression mới: `test_write_boundary_replacing_write_identity_cannot_bypass`
  (3 cách tamper: setattr / __dict__ plant / object.__setattr__; cả
  `append_logs` lẫn `upsert_snapshot` bị từ chối, `write_calls == 0`,
  registry identity nguyên vẹn) và
  `test_write_boundary_registry_identity_survives_all_tampering`.

Kết quả: `.venv/bin/python -m pytest -q` → **171 passed, 1 skipped**
(skip = contract Sheets thật, chờ duyệt). Chi tiết: `TEST_OUTPUT_P20.txt`.

Gate A vẫn **chưa mở**: chưa ghi Google Sheets thật, chưa tạo test
spreadsheet v2, chưa chạm Master. Chờ Nong duyệt lại đợt này.

## Vòng sửa: registry chỉ lưu tuple bất biến (Nong P0)

Nong FAIL tiếp vì registry lưu chính `_WriteIdentity` object và property
`adapter._write_identity` trả object đó; caller dùng `object.__setattr__`
sửa `allow_master`/`expected_title` ngay trong registry. Đã sửa:

- `_WRITE_IDENTITY_REGISTRY` chỉ lưu immutable primitive tuple
  `(allow_master: bool, expected_title: str)`, không lưu object nào.
- Property `_write_identity` tạo `_WriteIdentity` view mới mỗi lần đọc;
  sửa view (kể cả `object.__setattr__` cả hai field) không chạm registry.
- `_locked_identity()` đọc tuple từ registry, validate shape
  `(bool, str)` + canonical grant rồi mới dựng view; `_guard_write()`
  (qua `append_logs`/`upsert_snapshot`) và `ensure_test_spreadsheet()`
  đều qua cơ chế này, fail closed khi thiếu/sai dạng đăng ký.
- Regression mới:
  `test_write_boundary_mutating_returned_identity_view_cannot_bypass` —
  lấy view, `object.__setattr__` thành `True`/`ARS_MASTER` trên
  spreadsheet title `ARS_MASTER` schema hợp lệ; `append_logs` và
  `upsert_snapshot` đều bị từ chối, `transport.write_calls == 0`,
  registry tuple nguyên vẹn `(False, ARS_PHASE2_INTEGRATION_TEST_V2)`,
  đọc lại property cho identity test gốc (object khác view đã sửa).

Kết quả: `.venv/bin/python -m pytest -q` → **172 passed, 1 skipped**
(skip = contract Sheets thật, chờ duyệt). Chi tiết: `TEST_OUTPUT_P20.txt`.

Gate A vẫn **chưa mở**: chưa ghi Google Sheets thật, chưa tạo test
spreadsheet v2, chưa chạm Master. Chờ Nong duyệt lại đợt này.

## Vòng sửa: khóa spreadsheet_id cùng grant (Nong P0)

Nong FAIL tiếp vì `spreadsheet_id` còn mutable và metadata cache không
gắn ID: đổi `adapter.spreadsheet_id` sang Master ID sau `ensure_schema`
có thể ghi Master trong khi guard thấy title test từ cache. Đã sửa:

- Registry tuple nay là `(allow_master, expected_title, spreadsheet_id)`:
  đích ghi khóa cùng grant tại constructor. `spreadsheet_id` public là
  property read-only suy từ registry; gán qua setattr/`object.__setattr__`
  bị từ chối và ghi nhận tamper, plant `__dict__['spreadsheet_id']` khác
  registry ID bị `_guard_write()` phát hiện — mọi tamper identity đều
  fail closed trước mọi transport call/write (`write_calls == 0`).
- Mọi đường ghi (`append_logs`, `upsert_snapshot`, header writes của
  `ensure_test_spreadsheet`) truyền đúng spreadsheet_id từ registry,
  không dùng instance attribute mutable.
- Metadata/schema/table cache gắn ID đã khóa (`_metadata_id`,
  `_schema_checked_id`, `_cache_id`), validate khớp registry ID trước
  khi dùng, mismatch thì refresh/fail closed; metadata trả về mô tả ID
  khác ID đã khóa bị từ chối. Guard xác minh title thật của chính ID
  đã khóa, không chỉ title cache.
- Regression mới (transport phân biệt test-id/Master-id, ghi nhận đích
  ghi): `test_write_boundary_spreadsheet_id_tamper_cannot_retarget_to_master`
  (3 cách tamper sau `ensure_schema`; `append_logs` và `upsert_snapshot`
  đều bị từ chối, 0 write tới Master) và
  `test_write_boundary_untampered_adapter_writes_only_locked_id`.

Kết quả: `.venv/bin/python -m pytest -q` → **176 passed, 1 skipped**
(skip = contract Sheets thật, chờ duyệt). Chi tiết: `TEST_OUTPUT_P20.txt`.

Gate A vẫn **chưa mở**: chưa ghi Google Sheets thật, chưa tạo test
spreadsheet v2, chưa chạm Master. Chờ Nong duyệt lại đợt này.

## Vòng sửa: metadata cache giả mạo (Nong P0)

Nong FAIL tiếp vì `metadata()` trả dict nội bộ (sửa title trên dict trả
về làm độc cache) và `_guard_write()` tin `_metadata`/`_metadata_id`/
`_schema_checked_id` cache: giả mạo các cache này qua instance dict có
thể làm spreadsheet `ARS_MASTER` trông như test sheet và bỏ qua kiểm
tra schema. Đã sửa:

- `metadata()` luôn trả `copy.deepcopy`; metadata fetch từ transport
  cũng deep-copy vào cache, không alias object của transport hay caller.
- `_guard_write()` không đọc cache để quyết định quyền ghi: mỗi lần
  ghi đều fetch metadata mới từ transport theo đúng spreadsheet_id đã
  khóa trong registry, xác minh title từ metadata tươi, rồi
  `_validate_schema_fresh()` re-validate tabs từ metadata tươi và
  header rows đọc lại từ transport. Cache chỉ phục vụ đọc/hiển thị;
  `_schema_checked_id` chỉ là hint cho đường đọc, không bao giờ được
  guard dùng để bỏ qua xác minh.
- `ensure_test_spreadsheet()` header writes và schema check cuối cũng
  gated trên metadata/schema tươi theo ID đã khóa.
- Regression mới: sửa title/spreadsheetId trên dict `metadata()` trả
  về không đổi cache nội bộ; giả mạo trực tiếp
  `_metadata`/`_metadata_id`/`_schema_checked_id` trên adapter test
  mode trỏ `master-id` (title `ARS_MASTER`, schema hợp lệ) — cả
  `append_logs` lẫn `upsert_snapshot` bị từ chối theo title tươi,
  `write_calls == 0`, không write tới master-id; giả mạo schema cache
  trên test-id có header sai vẫn bị fresh schema check chặn, 0 write;
  adapter sạch test-id vẫn ghi được và guard fetch metadata tươi mỗi
  lần ghi.

Kết quả: `.venv/bin/python -m pytest -q` → **179 passed, 1 skipped**
(skip = contract Sheets thật, chờ duyệt). Chi tiết: `TEST_OUTPUT_P20.txt`.

Gate A vẫn **chưa mở**: chưa ghi Google Sheets thật, chưa tạo test
spreadsheet v2, chưa chạm Master. Chờ Nong duyệt lại đợt này.

## Vòng sửa P0 metadata thiếu spreadsheetId (2026-12-19)

- `_fetch_metadata_fresh()` bắt buộc `fetched["spreadsheetId"]` là `str`
  đúng bằng locked spreadsheet_id; thiếu/sai kiểu/khác ID đều fail closed
  trước khi title được dùng cấp quyền ghi. Áp dụng cho `_guard_write`
  (append_logs/upsert_snapshot), `ensure_test_spreadsheet` và mọi đường
  xác minh trước ghi header; spreadsheet mới tạo không ghi header/filter
  trước khi metadata tươi được xác minh ID + title.
- Regression test: metadata thiếu/sai/không-phải-string spreadsheetId với
  title test + schema hợp lệ → append/upsert bị từ chối, write_calls == 0;
  ensure_test_spreadsheet không ghi header; metadata đúng ID vẫn ghi được.
- Toàn bộ: **186 passed, 1 skipped** (skip = contract Sheets thật chờ
  Gate A). Gate A vẫn đóng, chưa ghi Sheets thật, chưa đụng Master.
