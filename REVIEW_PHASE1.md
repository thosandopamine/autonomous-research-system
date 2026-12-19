# Review Package — Autonomous Research System Phase 1

Gói review theo yêu cầu của Nong (reviewer thiết kế) trước khi viết thêm code
hay kết nối thật. Phase 1 là **mock-only**: không Google Sheets thật, không
Claude thật, không API thật, không browser automation, không dữ liệu thật.

## 1. Cây thư mục thực tế (không gồm .venv/cache)

```text
autonomous-research-system/
  .gitignore
  ARCHITECTURE.md          # kiến trúc cuối + keyword intake + roadmap
  README.md                # setup / chạy / test / giới hạn mock
  REVIEW_PHASE1.md         # file này
  config.example.toml
  requirements.txt         # fastapi, uvicorn, pydantic, pytest, httpx, python-multipart
  app/
    __init__.py
    main.py                # FastAPI UI: Overview/Results/Approval/Monitor, keyword intake
    engine.py              # ResearchSystem, Mu workflow, ApprovalService, link repository
    modules.py             # MuOrchestrator, MockClaudeResearchAdapter, ResearchTask/Result
    models.py              # entity/status enums, ResearchLog, ProductLink
    storage.py             # append-only log + readback verify + snapshot projection/recovery
    fake_sheets.py         # Fake Sheets Adapter + fault injection
    sqlite_ops.py          # SQLite operational-only: runs/executions/checkpoints/lock/queue
  tests/
    test_phase1.py         # 28 test
  runtime/                 # (sinh khi chạy) fake_sheets_state.json + operational.sqlite3
```

## 2. Schema ResearchTask và ResearchResult

### ResearchTask — Mu tạo, giao cho Claude (app/modules.py)

| Trường | Kiểu | Ý nghĩa |
|---|---|---|
| `task_id` | str (`task_…`) | ID ổn định của nhiệm vụ |
| `workflow` | str | `series_workflow` / `episode_workflow` / `product_workflow` |
| `entity_type` | str | `series` / `episode` / `product` |
| `entity_id` | str | Thực thể đích của research |
| `objective` | str | Mục tiêu research Mu phân rã |
| `questions` | list[str] | Câu hỏi research cụ thể |
| `required_fields` | list[str] | Trường finding bắt buộc theo loại thực thể |
| `evidence_criteria` | list[str] | Tiêu chí bằng chứng chấp nhận được: finding không rỗng và liên quan trực tiếp; ≥2 nguồn phân biệt; evidence truy vết được tới nguồn; confidence ≥ 0.5; gaps khai báo tường minh |
| `completion_conditions` | list[str] | Điều kiện Mu kiểm tra trước khi chấp nhận kết quả là hoàn thành: đủ required_fields, đạt evidence_criteria, không còn missing_data trong giới hạn vòng |
| `max_rounds` | int | Tổng số vòng tối đa = 3 (1 vòng đầu + tối đa 2 vòng bổ sung) |
| `round` | int | Vòng hiện tại (1-based) |
| `missing_data` | list[str] | Dữ liệu còn thiếu (task bổ sung chỉ rõ phần này) |

`required_fields` theo thực thể: Series = market_demand, trend, user_need,
competition; Episode = cultural_context, storytelling_angle,
audience_interest, integration_opportunity; Product = market_demand,
competition, affiliate_potential, user_need.

### ResearchResult — Claude trả về (Phase 1: MockClaudeResearchAdapter)

| Trường | Kiểu | Ý nghĩa |
|---|---|---|
| `task_id` | str | Khớp với ResearchTask đã giao |
| `findings` | dict[str, str] | Finding theo từng required_field |
| `sources` | list[dict] | Nguồn `{title, url, snippet}` (Phase 1: `mock://…`) |
| `evidence` | list[str] | Tham chiếu bằng chứng (URL nguồn) |
| `gaps` | list[str] | Khoảng trống dữ liệu Claude tự khai báo |
| `confidence` | float | Mức tin cậy 0–1 |

Mu kiểm chứng: khớp task_id, đủ required_fields, ≥2 nguồn phân biệt, không
trùng nguồn, finding liên quan chủ đề, confidence ≥ 0.5. Chưa đạt
`completion_conditions` → task bổ sung (tối đa 2 vòng) → vẫn thiếu thì dừng
an toàn với `insufficient_data` (mục 7, tiêu chí 5).

## 3. Danh sách test và kết quả

Lệnh: `.venv/bin/python -m pytest -q` → **28 passed** (chạy lại khi lập gói
review này; trước đợt sửa gap là 23, thêm 5 test mới ở cuối danh sách).

Fake Sheets / ghi dữ liệu:

1. `test_batch_write_and_readback`
2. `test_partial_batch_failure_recovers_without_duplicates`
3. `test_timeout_before_commit`
4. `test_timeout_after_commit_ambiguous_no_duplicate`
5. `test_duplicate_dedupe_detection`
6. `test_stale_readback_eventually_verifies`

Phục hồi snapshot / DECISION là nguồn chuẩn:

7. `test_crash_after_log_verified_before_snapshot`
8. `test_partial_snapshot_recovery_ignores_corrupt_approval`
9. `test_decision_is_source_of_truth_after_corrupt_snapshot`

Quyền duyệt:

10. `test_ai_cannot_create_decision_or_approve`
11. `test_episode_and_product_approval_independent`

Workflow / vận hành:

12. `test_end_to_end_series_waiting_approval_then_user_approval`
13. `test_workflow_isolation_on_forced_failure`
14. `test_module_rerun_new_analysis_raw_preserved`
15. `test_many_to_many_repository`
16. `test_three_statuses_independent`
17. `test_episode_requires_approved_series`
18. `test_write_queue_payload_purged_after_ack`

Luồng Mu ↔ Claude (mock):

19. `test_insufficient_result_triggers_supplemental_then_succeeds`
20. `test_still_insufficient_after_bound_stops_safely`
21. `test_missing_sources_not_distributed_as_fact`
22. `test_distribution_to_correct_entity_and_tab`
23. `test_episode_editorial_commercial_separate`

Gap fixes đợt này:

24. `test_keyword_intake_auto_develops_after_series_approval`
25. `test_keyword_intake_rejects_empty_and_unapproved_continuation`
26. `test_research_task_has_evidence_criteria_and_completion_conditions`
27. `test_episode_ranking_editorial_only_commercial_never_raises_rank`
28. `test_insufficient_data_is_not_a_low_quality_evaluation`

Smoke test server thật (uvicorn, thư mục dữ liệu tạm): Overview hiện form từ
khóa; POST `/keyword` với "Tết cổ truyền" → 303; Approval Center hiện Series;
POST duyệt Series → 303; Results hiện Episode ứng viên tự tạo với
"Editorial: score 75"; Monitor trả 200. Server đã tắt sau khi test.

## 4. Bằng chứng end-to-end Mu → Mock Claude → Mu → Fake Sheets

- `test_end_to_end_series_waiting_approval_then_user_approval`: tạo Series →
  Mu giao ResearchTask → Mock Claude trả ResearchResult kèm nguồn → Mu kiểm
  chứng/chuẩn hóa/đánh giá → RESEARCH_LOG có đủ RAW_SOURCE, NORMALIZED,
  ANALYSIS → snapshot `waiting_approval`, approval vẫn `pending` → người dùng
  duyệt tạo đúng 1 DECISION log, snapshot khớp `latest_decision_log_id`.
- `test_distribution_to_correct_entity_and_tab`: log của mỗi thực thể nằm đúng
  entity/tab của nó; RAW log chứa cả `research_task` và `research_result`;
  chuỗi truy vết `parent_log_id`: mu_evaluate → mu_normalize → RAW_SOURCE.
- `test_insufficient_result_triggers_supplemental_then_succeeds`: kết quả vòng
  1 thiếu trường → Mu ghi `mu_supplemental_request` chỉ rõ missing_data →
  Claude vòng 2 đủ → workflow tới `waiting_approval` (2 lần execute).
- `test_missing_sources_not_distributed_as_fact`: kết quả không nguồn không
  bao giờ tới mu_normalize/mu_evaluate, không thành kết luận.
- `test_keyword_intake_auto_develops_after_series_approval`: chỉ nhập từ khóa
  → Series chờ duyệt → người dùng duyệt → Episode + Product ứng viên tự tạo,
  liên kết qua repository, cả hai workflow chờ duyệt, không gì tự duyệt; gọi
  lại lần hai không tạo trùng.

Chuỗi log một workflow điển hình (theo `seq` tăng dần của thực thể):
`entity_created` (RAW_SOURCE) → `claude_research_result` (RAW_SOURCE, chứa
task+result) → `mu_validation` (ANALYSIS) → `mu_normalize` (NORMALIZED) →
`mu_evaluate` (ANALYSIS; Episode có hai section editorial/commercial riêng) →
`user_decision` (DECISION, chỉ khi người dùng quyết định).

## 5. Schema chi tiết 4 tab (như thực tế đang lưu trong Fake Sheets)

Snapshot là dict phẳng; trường có thể vắng mặt ở giai đoạn sớm (ví dụ chưa có
`score` trước khi đánh giá). Mọi snapshot đều do projection từ RESEARCH_LOG
dựng lại.

### SERIES

| Trường | Ý nghĩa |
|---|---|
| `id`, `entity_type` | ID ổn định (`ser_…`), luôn `"series"` |
| `title`, `summary` | Tên Series (từ từ khóa), tóm tắt đánh giá |
| `research_status` | not_started/collecting/evidence_ready/analyzing/analyzed/needs_more_research |
| `workflow_status` | queued/running/waiting_approval/paused/retrying/failed/completed/cancelled |
| `approval_status`, `approved_by`, `approved_at`, `latest_decision`, `latest_decision_log_id` | Dựng lại **chỉ** từ DECISION logs |
| `score`, `recommendation` | Điểm mock / `proceed_to_review` hoặc `insufficient_data` |
| `data_quality` | `sufficient` hoặc `insufficient_data` |
| `evidence_count` | Số nguồn của kết quả được chấp nhận |
| `product_ids` | Luôn `[]` ở Series (trường projection chung) |
| `error` | Lỗi workflow gần nhất (khi có) |
| `version`, `last_applied_log_id`, `snapshot_hash` | Số log đã áp dụng, log cuối, hash xác minh snapshot |

### EPISODES

Mọi trường như SERIES (ID `epi_…`) cộng:

| Trường | Ý nghĩa |
|---|---|
| `series_id` | Series cha |
| `product_ids` | Danh sách Product ứng viên liên kết (v1; code chỉ dùng qua repository) |
| `editorial_summary`, `editorial_angle`, `cultural_notes`, `editorial_score`, `editorial_evidence_log_ids` | Nhóm Editorial |
| `commercial_summary`, `integration_position`, `integration_method`, `affiliate_opportunity`, `commercial_score`, `commercial_evidence_log_ids` | Nhóm Commercial |
| `score` | Bằng `editorial_score` (không phải commercial) |

### PRODUCTS

Như SERIES (ID `pro_…`): title, summary, ba trạng thái, approval từ DECISION,
score, recommendation, data_quality, evidence_count, version,
last_applied_log_id, snapshot_hash. `product_ids` là `[]` (trường projection
chung); quan hệ ngược Episode được suy ra qua repository.

### RESEARCH_LOG (append-only)

| Cột | Ý nghĩa |
|---|---|
| `log_id` | ID ổn định của bản ghi |
| `seq` | Số thứ tự theo thực thể (tăng dần, dùng cho projection) |
| `entity_type`, `entity_id` | Thực thể sở hữu bản ghi |
| `data_layer` | RAW_SOURCE / NORMALIZED / ANALYSIS / DECISION |
| `record_type` | entity_created, claude_research_result, mu_validation, mu_supplemental_request, mu_normalize, mu_evaluate, product_link/unlink, workflow_error, user_decision |
| `parent_log_id` | Truy vết chuỗi RAW → NORMALIZED → ANALYSIS |
| `source`, `source_url` | Nguồn dữ liệu (Phase 1: mock/mock_claude_research/mu_orchestrator/user) |
| `module`, `module_version` | Module tạo bản ghi + phiên bản |
| `dedupe_key` | Khóa chống trùng/idempotency |
| `content_hash` | Hash nội dung, xác minh khi readback |
| `payload_json` | Payload đầy đủ; gồm `snapshot` (trường snapshot bản ghi này đóng góp) và dữ liệu gốc (task/result/validation/decision…) |
| `data_origin` | Luôn `"mock"` ở Phase 1 |
| `created_at` | Timestamp UTC ISO |

## 6. Cái gì chạy thật, cái gì là mock

Chạy thật (code thật, kiểm chứng bằng test):

- Engine/workflow/module registry, checkpoint + retry + writer lock trong
  SQLite operational, hàng đợi ghi xóa payload sau ack.
- Giao thức ghi log → readback verify theo dedupe_key/content_hash → cập nhật
  snapshot → verify snapshot_hash; phục hồi không trùng log, không tăng
  version hai lần, approval dựng lại chỉ từ DECISION.
- MuOrchestrator: tạo task, kiểm chứng, task bổ sung có giới hạn, chuẩn hóa,
  chấm điểm, phân phối, keyword intake, xếp hạng editorial-only.
- ApprovalService: chỉ actor=user tạo được DECISION; AI bị chặn theo trường.
- UI FastAPI 4 khu vực + keyword intake + tự phát triển sau duyệt Series.

Mock / chưa có:

- Dữ liệu research, nguồn (`mock://…`), điểm số, kết luận: giả lập xác định,
  `data_origin=mock`. Mock Claude không tìm kiếm gì thật.
- Fake Sheets Adapter thay Google Sheets Master; state JSON của nó chỉ là
  fixture mô phỏng kho bên ngoài sống sót qua restart, không phải kho dữ liệu.
- Chưa xác thực người dùng: Approval Center giả định người thao tác là user.
- Một engine local duy nhất (writer lock SQLite không bảo vệ đa máy).
- Chưa nối Google Sheets thật, Claude thật, nguồn thật (Phase 2/3/4).

## 7. Sáu tiêu chí bổ sung và cách đáp ứng

1. **Keyword-only intake.** Overview chỉ còn một form từ khóa; đã bỏ form tạo
   Series/Episode/Product thủ công khỏi UI và route. `start_from_keyword`
   tạo Series + chạy workflow; duyệt Series xong Approval Center gọi
   `continue_after_series_approval` (idempotent) tự tạo/liên kết/chạy Episode
   + Product ứng viên tới chờ duyệt, không tự duyệt. Test 24, 25 + smoke test.
2. **ResearchTask schema.** Đã thêm `evidence_criteria` và
   `completion_conditions`, Mu điền khi tạo task và mang theo task bổ sung;
   ResearchResult giữ findings/sources/evidence/gaps/confidence. Schema ở mục
   2; test 26 kiểm chứng cả hai trong payload RAW log.
3. **Supplemental tối đa 2 vòng.** `MAX_SUPPLEMENTAL_ROUNDS=2`,
   `max_rounds=3`; test 19/20/28 xác nhận dừng sau đúng 3 lần execute.
4. **Editorial/Commercial độc lập cả xếp hạng/hiển thị.** Điểm tính riêng,
   `score` headline = editorial, `rank_episodes` chỉ đọc editorial_score và
   Results dùng xếp hạng này kèm ghi chú; test 23 (thêm Product không tăng
   editorial) và test 27 (commercial 100 không nâng hạng).
5. **Provenance + insufficient_data.** Hết vòng bổ sung: `data_quality=
   insufficient_data`, `research_status=needs_more_research`,
   `recommendation=insufficient_data`, `score=None`, summary nói rõ đây không
   phải đánh giá chất lượng thấp; bằng chứng RAW vẫn lưu đầy đủ để truy vết.
   Test 20, 21, 28.
6. **Nong chỉ thiết kế/review.** Ghi rõ trong ARCHITECTURE.md; không code,
   workflow hay module nào phụ thuộc vào Nong lúc runtime.

## 8. Roadmap đề xuất (chưa triển khai, chờ duyệt)

Phase 2 Google Sheets thật trước Claude thật → Phase 3 nguồn dữ liệu thật →
Phase 4 Claude thật → Phase 5 tự động hóa/vận hành cứng hơn. Chi tiết trong
ARCHITECTURE.md. Không phần nào của roadmap đã được code trong đợt này.
