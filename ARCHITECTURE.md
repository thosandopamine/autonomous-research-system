# Autonomous Research System v1.0 — Kiến trúc cuối (Phase 1)

Phase 1 là **mock-only**: Fake Sheets Adapter, Mock Claude (Research Agent), Mu (Orchestrator/Data Operator), mock
nguồn dữ liệu. Không kết nối Google Sheets thật, không API AI thật, không
browser automation, không thu thập dữ liệu thật. Google Sheets thật thuộc Phase 2.

## Dữ liệu nghiệp vụ: đúng 3 cấp

- **Series** → nhiều **Episode**; **Episode ↔ Product** nhiều-nhiều.
- Không có cấp dữ liệu nghiệp vụ thứ tư.
- Kho trung tâm theo thiết kế: một Google Sheets Master với 4 bảng
  `SERIES`, `EPISODES`, `PRODUCTS`, `RESEARCH_LOG`. Phase 1 dùng Fake Sheets
  Adapter có cùng interface.
- `SERIES`/`EPISODES`/`PRODUCTS` chỉ là **snapshot hiện tại**.
- `RESEARCH_LOG` là sổ **append-only** chứa toàn bộ dữ liệu đã thu thập/xử lý,
  phân lớp bằng `data_layer`: `RAW_SOURCE`, `NORMALIZED`, `ANALYSIS`, `DECISION`.
  Mỗi bản ghi có ID ổn định, entity, `parent_log_id`, nguồn, timestamp,
  module + phiên bản, `content_hash`, `dedupe_key`, payload.
  Dữ liệu RAW không bao giờ bị ghi đè; chạy lại tạo log/version mới.

## DECISION là nguồn dữ liệu chuẩn cho duyệt

- Khi người dùng duyệt / từ chối / yêu cầu chỉnh sửa, hệ thống append một bản
  ghi `DECISION` mới vào `RESEARCH_LOG`.
- **DECISION logs là nguồn dữ liệu chuẩn (source of truth)** cho lịch sử và
  trạng thái duyệt. Snapshot chỉ là bản phản chiếu trạng thái hiện tại.
- Khi projection/phục hồi snapshot, các trường `approval_status`,
  `approved_by`, `approved_at` và quyết định gần nhất được dựng lại **chỉ từ
  những DECISION logs đã xác minh**.
- Nếu snapshot lỗi hoặc ghi dở dang, **không bao giờ** lấy trường approval từ
  snapshot lỗi để phục hồi.
- Chỉ thao tác hợp lệ của người dùng qua Approval Center / ApprovalService
  (`actor="user"`) mới tạo được DECISION. Muse, Claude và mọi module AI bị
  chặn quyền tạo DECISION và ghi trường approval (engine kiểm tra theo trường).

## Ghi dữ liệu và phục hồi snapshot (không giả định transaction atomic)

1. Append log vào `RESEARCH_LOG`.
2. Đọc lại theo `dedupe_key`, xác minh `content_hash`.
3. Chỉ sau khi log đã xác minh mới cập nhật snapshot.
4. Đọc lại snapshot, xác minh `snapshot_hash`.

Phục hồi dựa trên `last_applied_log_id` và projection xác định từ các log đã
xác minh: sập sau khi log đã xác minh nhưng trước khi cập nhật snapshot, hoặc
snapshot ghi dở dang, đều phục hồi được mà không tạo log trùng, không tăng
version hai lần, không mất dữ liệu. `version` của snapshot bằng số log phân
biệt đã áp dụng.

Fake Sheets Adapter mô phỏng: batch write, partial failure, timeout trước
commit, timeout sau commit (mơ hồ), readback chậm/stale, trùng `dedupe_key`,
snapshot update thất bại/ghi dở dang.

## SQLite: chỉ operational storage

SQLite giữ workflow runs, module executions, checkpoints, retry state, writer
lock (một engine local duy nhất) và hàng đợi ghi tạm thời (payload bị xóa sau
khi kho dữ liệu xác nhận; chỉ giữ hash/trạng thái). SQLite **không** phải nguồn
dữ liệu nghiệp vụ thứ hai.

## Ba trạng thái tách biệt

- `research_status`: not_started, collecting, evidence_ready, analyzing,
  analyzed, needs_more_research.
- `workflow_status`: queued, running, waiting_approval, paused, retrying,
  failed, completed, cancelled.
- `approval_status`: pending, approved, rejected, revision_requested
  (chỉ thay đổi qua DECISION của người dùng).

Duyệt Series, nội dung Episode và Product là các quyết định độc lập.

## Workflow và module

Ba workflow độc lập (Series, Episode, Product), mỗi workflow dừng ở
`waiting_approval`; lỗi ở một workflow không làm hỏng workflow khác.
Episode workflow yêu cầu Series đã được người dùng duyệt.
Mỗi module khai báo tên, phiên bản, dependency, quyền đọc/ghi theo lớp dữ liệu
và trường snapshot, chính sách retry; module chạy lại độc lập được.

## Quan hệ Episode–Product

v1 lưu `product_ids` trong snapshot Episode, nhưng code nghiệp vụ chỉ dùng
abstraction `EpisodeProductRepository`
(`link`/`unlink`/`list_products_for_episode`/`list_episodes_for_product`,
trả về `ProductLink`). Liên kết ứng viên không đồng nghĩa Product đã duyệt.
Sau này đổi cách lưu chỉ cần thay implementation của repository.

## Mô hình cộng tác AI (cập nhật cuối)

- **Claude = Research Agent:** tìm kiếm/thu thập dữ liệu bên ngoài — thị trường,
  chủ đề, xu hướng, nhu cầu người dùng, sản phẩm, affiliate. Phase 1 dùng
  `MockClaudeResearchAdapter` trả `ResearchResult` có cấu trúc kèm nguồn;
  chưa kết nối Claude thật.
- **Mu = Orchestrator / Data Operator:** nhận mục tiêu, phân rã thành
  `ResearchTask` giao cho Claude, kiểm chứng kết quả (schema, nguồn, độ liên
  quan, độ đầy đủ, chống trùng), yêu cầu nghiên cứu bổ sung khi dữ liệu chưa
  đủ (tối đa 2 vòng bổ sung, sau đó dừng an toàn ở `needs_more_research`),
  chuẩn hóa, chấm điểm/đánh giá và phân phối kết quả vào đúng
  Series/Episode/Product. Mu không phải research agent thứ hai.
- **Người dùng = người duyệt cuối** cho Series, nội dung Episode và Product.

Luồng:

```text
Goal → Mu giao ResearchTask → Claude nghiên cứu/thu thập
     → Mu kiểm chứng (thiếu dữ liệu → task bổ sung, có giới hạn)
     → Mu chuẩn hóa/đánh giá/phân phối
     → Sheets Master (Fake Sheets ở Phase 1) lưu bằng chứng + kết luận
     → Người dùng xem và duyệt (DECISION log)
```

Mọi kết quả được phân phối đều truy vết được tới research task, kết quả của
Claude, bản ghi nguồn và chuỗi `parent_log_id`
RAW_SOURCE → NORMALIZED → ANALYSIS. Việc giao task, kết quả, kiểm chứng và
yêu cầu bổ sung đều được ghi trong `RESEARCH_LOG`.

## Cấu trúc Episode: Editorial và Commercial tách riêng

Mỗi Episode chứa hai nhóm trường lưu và chấm điểm riêng trong cùng một
Episode (không thêm cấp dữ liệu hay tab mới):

- **Editorial:** văn hóa, kể chuyện, thông tin, giá trị nội dung —
  `editorial_summary`, `editorial_angle`, `cultural_notes`,
  `editorial_score`, `editorial_evidence_log_ids`.
- **Commercial:** tích hợp sản phẩm đề xuất, vị trí, cách tích hợp, cơ hội
  affiliate — `commercial_summary`, `integration_position`,
  `integration_method`, `affiliate_opportunity`, `commercial_score`,
  `commercial_evidence_log_ids`, cộng liên kết Product qua repository.

`editorial_score` và `commercial_score` được tính độc lập; tiềm năng thương
mại không làm tăng giá trị biên tập. Giao diện hiển thị hai nhóm riêng.
Duyệt nội dung Episode vẫn là quyết định của người dùng; duyệt Product độc lập.

## Keyword-only intake (định hướng app)

Người dùng chỉ nhập **một từ khóa/chủ đề** ở Overview
(`ResearchSystem.start_from_keyword`). Hệ thống tự tạo Series từ từ khóa và
chạy Series workflow tới `waiting_approval`. Sau khi người dùng duyệt Series,
Approval Center gọi `continue_after_series_approval(series_id)` (idempotent):
hệ thống tự tạo Episode ứng viên và Product ứng viên, liên kết qua
`EpisodeProductRepository`, chạy Episode/Product workflow tới
`waiting_approval`. Không có gì được tự duyệt; duyệt Episode và Product vẫn
độc lập. UI không có form tạo Series/Episode/Product thủ công;
`create_series/create_episode/create_product` chỉ là method nội bộ cho
engine/test.

## ResearchTask / ResearchResult

`ResearchTask` (Mu tạo, giao cho Claude): `task_id`, `workflow`,
`entity_type`, `entity_id`, `objective`, `questions`, `required_fields`,
`evidence_criteria` (tiêu chí bằng chứng chấp nhận được),
`completion_conditions` (điều kiện Mu kiểm tra trước khi chấp nhận kết quả là
hoàn thành), `max_rounds` (= 1 + tối đa 2 vòng bổ sung), `round`,
`missing_data`.

`ResearchResult` (Claude trả): `task_id`, `findings`, `sources`, `evidence`,
`gaps`, `confidence`. Mu kiểm chứng schema/nguồn/liên quan/đầy đủ/chống
trùng; chưa đạt `completion_conditions` thì giao task bổ sung (tối đa 2 vòng).
Hết vòng mà vẫn thiếu: thực thể được đánh dấu `data_quality=insufficient_data`,
`research_status=needs_more_research`, `recommendation=insufficient_data`,
`score=None` — thiếu bằng chứng **không** phải đánh giá chất lượng thấp.

## Editorial/Commercial độc lập cả ở xếp hạng

Xếp hạng Episode (`rank_episodes`, dùng trong Research Results) chỉ theo
`editorial_score`; `commercial_score` không bao giờ được đọc khi xếp hạng,
nên tiềm năng affiliate không nâng thứ hạng hay điểm biên tập.

## Vai trò Nong

Nong (ChatGPT) chỉ hỗ trợ **thiết kế/review** ở cấp dự án. Nong không phải
dependency của runtime workflow: code không gọi Nong, workflow không chờ
Nong, và không có module nào phụ thuộc vào Nong.

## Roadmap (đề xuất, chưa triển khai)

- Phase 2: Google Sheets thật trước (adapter cùng interface với Fake Sheets,
  spreadsheet test với dữ liệu mock, chạy lại kịch bản phục hồi trên Sheets
  thật) — trước Claude thật, để kiểm chứng kho lưu trữ trước khi đưa dữ liệu
  khó đoán vào.
- Phase 3: nguồn dữ liệu thật (search/source adapters, kiểm chứng trích dẫn).
- Phase 4: Claude thật làm Research Agent (đường kết nối + trần chi phí do
  người dùng chốt).
- Phase 5: tự động hóa/vận hành cứng hơn (auth, lịch chạy, monitor, backup).

Roadmap này là định hướng, không phải tính năng đã có. Xem `REVIEW_PHASE1.md`
để biết gói review Phase 1.

## Phase 2 / P2.0 — persistence hardening (chưa ghi Sheets thật)

Theo review sâu của Nong: kiến trúc nghiệp vụ đạt, nhưng persistence phải
cứng hóa ở P2.0 trước khi ghi dữ liệu thật. **Ghi Google Sheets thật đang
chờ Nong review cuối** các file `storage.py`, `fake_sheets.py`,
`sqlite_ops.py` và contract mới. Integration script bị khóa sau cờ
`ARS_PHASE2_WRITES_APPROVED=1`.

- **Contract trung lập** (`app/storage_contracts.py`): `ResearchStorageAdapter`
  Protocol (`health_check`, `validate_schema`, `append_logs`,
  `find_log_by_dedupe`, `list_logs`, `get_snapshot`, `list_snapshots`,
  `upsert_snapshot`) và exception dùng chung. `ResearchStore` không phụ
  thuộc `FakeSheetsAdapter`. Contract của adapter: không atomicity;
  exception không có nghĩa là chưa ghi; đối chiếu bằng readback
  dedupe/hash; schema mismatch từ chối ghi, không tự sửa.
- **Verified logs only:** `list_verified_logs()` kiểm tra schema, tính lại
  `content_hash` từ nội dung immutable thực tế trong row (không tin cột
  hash), duy nhất `log_id`/`dedupe_key`/`(entity, seq)`, `parent_log_id`
  tồn tại. Projection/recovery chỉ dùng verified logs. Ba hash phân biệt:
  `content_hash` (log), `snapshot_hash` (snapshot dẫn xuất),
  `payload_hash` (hàng đợi SQLite operational).
- **DECISION validation ở storage layer:** actor=user, enum hợp lệ, đủ
  trường, hash đúng; DECISION không hợp lệ bị quarantine (báo rõ qua
  `store.quarantined_logs`), không bao giờ được áp dụng.
- **Seq** chỉ cấp dưới writer lease hợp lệ; batch dùng `next_seq` counter
  theo từng entity (đọc max một lần, cấp tăng dần), retry giữ nguyên
  `log_id`/`dedupe_key`/`seq`. `append_logs_verified` trả row đã capture
  trong lúc retry, không đọc lại cuối có thể stale/None.
- **Writer lease SQLite:** owner_id duy nhất mỗi instance, `acquired_at`,
  `heartbeat_at`, `lease_expires_at`, `fencing_token` tăng đơn điệu; acquire
  bằng `BEGIN IMMEDIATE` chỉ khi free/expired; heartbeat gia hạn; release
  chỉ khi khớp owner+fencing token; instance thứ hai bị chặn kể cả cùng
  owner label; owner hết hạn phải dừng ghi. Lease TTL 300s >> transport
  timeout 60s (margin 240s), kiểm tra/heartbeat ngay trước mỗi external
  write. Fencing token chỉ được enforce ở tầng SQLite — Google Sheets
  không enforce nó — nên integration không chạy parallel writers. Lease
  chỉ bảo vệ các instance
  dùng chung một SQLite DB trên filesystem khóa file tin cậy — **không**
  phải distributed lock đa máy. `write_queue.dedupe_key` UNIQUE, enqueue
  idempotent.
- **Headers cố định (schema_version=2):** SERIES/PRODUCTS không có cột
  `product_ids`; EPISODES có `series_id`, `product_ids`, `editorial_*`,
  `commercial_*`; RESEARCH_LOG kết thúc bằng `payload_json`. Hàng 1 là
  header, dữ liệu từ hàng 2, ID dạng text, mảng/object dạng JSON string,
  timestamp UTC ISO, score dạng số, ô trống cho None, snapshot cập nhật
  theo ID (vị trí hàng chỉ là địa chỉ).
- **OAuth/transport:** tài khoản Google đã kết nối trong môi trường Muse
  không tự cấp token cho app standalone. `CliSheetsTransport` chỉ dùng
  trong môi trường này; standalone phải tự implement `SheetsTransport`
  bằng OAuth/service account, lưu refresh token an toàn, scope tối thiểu,
  có đường revoke. Token không nằm trong Sheets/SQLite queue/log.
- **Evidence rule:** `max_rounds=3` = 1 vòng đầu + tối đa 2 vòng bổ sung.
  Không cứng nhắc 2 nguồn cho mọi task: thường cần ≥2 nguồn độc lập; một
  nguồn primary/official có thể được chấp nhận kèm limitation ghi rõ;
  nguồn sao chép (cùng domain/nội dung) không tính độc lập; thiếu nguồn
  hoặc không liên quan vẫn bị từ chối, hết vòng thì `insufficient_data`.
- Điểm số mock trong smoke test chỉ là bằng chứng điều phối, không phải
  chất lượng research.
