# Output Contract — Luồng Káo chốt + Nong P0

Tinh giản, trình bày giống Sheet, không hiện link nguồn ở bảng chính
(provenance/source_url/hash lưu nội bộ trong log), không bịa dữ liệu:
thiếu = `INSUFFICIENT_DATA` / `INCOMPLETE`, ít đăng nhập.
Research proposals là **MOCK** (ghi rõ) trừ Google Trends RSS công khai.

## Luồng theo thứ tự

1. **Tab 1 Tổng quan — tối đa 3 trends đã lọc.** Google Trends RSS VN,
   không đăng nhập. Lọc bỏ bóng đá/xổ số/cá cược/tin sự kiện không
   thương mại/chính trị; chừa ngoại lệ văn hóa (Tết...). Thiếu thì hiện
   ít hơn 3 hoặc `INSUFFICIENT_DATA`, không bù trend giả.
2. **Keyword:** chọn trend hoặc nhập tay; lưu keyword gốc + chuẩn hóa.
3. **Series:** đề xuất kèm khán giả/góc editorial/điểm thành phần/rủi ro
   văn hóa; tách Research Fact / Creative Idea / Cultural Claim
   (claim văn hóa `UNVERIFIED` tới khi kiểm chứng).
4. **Episodes:** số tập + nội dung từng tập; editorial tách commercial.
   **Phân tích nỗi đau người xem:** Series có nỗi đau tổng; mỗi tập một
   nỗi đau chính (`main_pain`) + mong muốn người xem (`viewer_desire`) +
   góc giải quyết (`resolution_angle`), hiện trong bảng Episodes/Content.
   Mock ghi rõ `[MOCK]`/`UNVERIFIED`; thiếu dữ liệu nỗi đau ghi thiếu
   (`INSUFFICIENT_DATA`), không bịa. Sản phẩm win phải khớp nỗi đau tập:
   `pain_fit ≥ 70` (`MATCH`) mới đủ điều kiện Win Score/auto; thiếu
   `pain_fit` hoặc `MISMATCH` → Win Score `INCOMPLETE`, không tự qua lọc.
5. **Characters:** hồ sơ nhân vật/mascot xuyên suốt series.
6. **Sản phẩm win:** Data Completeness + Evidence Status; giá kèm đơn vị;
   commission dự kiến = giá × rate (không phải tiền đã nhận);
   purchase/rating/review chỉ khi nguồn có, thiếu ghi thiếu.
7. **Bảng sản phẩm tiềm năng kiểu Sheet:** tên, ảnh, giá, hoa hồng %/tiền
   dự kiến, lượt mua, rating, review, shop, tập gắn, độ khớp, Win Score,
   lý do, trạng thái. Win Score `win-score-v1`: Commercial 30,
   Rating/reviews 20, Episode fit 25, Commission 15, Reliability 10.
   Thiếu thành phần → `INCOMPLETE/PROVISIONAL`, không mặc định 0/trung
   bình, không tự qua bộ lọc.
8. **Content:** chỉ từ Series Approved → Episode Approved → Product
   Approved (tùy chọn). Outline/hook/caption/hashtag; lịch đăng là
   `PROPOSED_SCHEDULE` tới khi Káo cấp quyền tự đăng + connector.

## 7 bảng Sheet

Trends · Series · Episodes · Characters · Products · Content ·
Automation — hàng/cột, lọc (`?min_win_score=75`) và sắp xếp (`?sort=rating`).

## Bộ lọc auto hoặc không

Từng mục: `AUTO_APPROVE` / `AUTO_EXECUTE` / `MANUAL_REVIEW` tách quyền;
bật auto một mục không cấp quyền toàn app. Policy version/hash/
authorization ghi trong DECISION automation. Thiếu dữ liệu, Win Score
INCOMPLETE, evidence INSUFFICIENT_DATA, policy hết hạn/không rõ →
fail closed chờ duyệt tay. Bộ lọc mẫu: Win Score ≥75, Rating ≥4.5,
Commission ≥8%, Completeness ≥80%, Episode fit ≥70%, Evidence=VERIFIED.

## Connection Center — đăng nhập Muse trong app

Giới hạn thật (Nong P0): Muse/Claude chưa cấp OAuth/OIDC công khai để
app local quản lý phiên web. Đường chính thức của Claude là API key;
đăng nhập trình duyệt thuộc về trình duyệt. App KHÔNG giả lập CONNECTED
từ checkbox tự đánh dấu. Nút đăng nhập mở trang chính thức; app không
thu/lưu mật khẩu. Token lấy từ luồng chính thức được lưu mã hóa trong
vault nội bộ (`provider_sessions`, khóa 0600 riêng, không plaintext,
không vào bundle/export/log), tách theo người dùng + provider, có
refresh/revoke/logout; hết hạn mà không có refresher chính thức →
`REAUTH_REQUIRED`. Đăng nhập một lần, chỉ hỏi lại khi xóa dữ liệu
app/đăng xuất/phiên bị thu hồi. Người được share app thao tác y như
chủ app với tài khoản của họ.

## Mock guard (Nong P0)

Sản phẩm mock luôn `MOCK`/`UNVERIFIED`, Win Score mock luôn `INCOMPLETE`
và không auto-eligible. Policy Engine chặn `data_origin=mock` cho cả
auto-approve lẫn auto-execute; mock chỉ duyệt tay. Trend tối đa 3 cứng
kể cả khi xin limit lớn hơn; gambling/cá cược chặn cứng trước ngoại lệ
văn hóa Tết. Provenance RSS lưu bền vững ở `trend_evidence` (nội bộ).

## Fix Pack 2 (Nong review 4cb0f94)
- Session Vault dùng Fernet (`cryptography`), khóa file 0600 trong thư mục 0700; token chỉ vào kho qua xác thực chính thức (`complete_official_auth` verifier / `provision_api_key` validator), không còn `store_session` tự khai CONNECTED, không checkbox browser_logged_in. Muse/Claude chưa cấp OAuth/OIDC công khai cho app local quản lý phiên web — UI ghi rõ giới hạn.
- Pain enforcement trực tiếp trong `PolicyEngine.evaluate_and_act`: Product chỉ auto khi `pain_fit >= 70` và `pain_match_status == MATCH` nhất quán từ candidate/projection; thiếu/không đạt/không nhất quán → UNKNOWN/BLOCKED, không auto.
- Series proposal có `proposal_id` ổn định; chọn từng proposal ghi DECISION, entity cập nhật từ đúng proposal đã chọn, Episode phát triển từ proposal đó.
- RSS integrity: `content_hash` = SHA-256 nội dung RSS thực tế, `normalized_hash` phủ toàn bộ trường nguồn đã chuẩn hóa (kể cả mục bị lọc), `fetch_status`/`error_type` chính xác khi lỗi.

## Fix Pack 3 (Nong)
- Vault fail-closed: thư mục vault phải là thư mục thật (không symlink), chmod 0700 bắt buộc thành công và kiểm tra mode thực tế đúng 0700 + đúng chủ sở hữu, không đảm bảo thì từ chối khởi tạo. Key file phải là file thường (không symlink), chmod/fchmod 0600 bắt buộc và kiểm tra mode thực tế đúng 0600; lỗi chmod ở bất kỳ bước nào đều từ chối, không bỏ qua.
- `pain_fit` miền hợp lệ duy nhất: số int/float hữu hạn trong [0, 100]. Ngoài miền, NaN/Infinity, boolean, chuỗi hay kiểu khác → `UNKNOWN`/BLOCKED, Win Score `INCOMPLETE`, không auto; thiếu hẳn → `INSUFFICIENT_DATA`.

## Fix Pack 4 (Nong)
- `pain_fit` số nguyên cực lớn (vd `10**10000`) gây `OverflowError` khi `float()` được bắt ở cả `flow.valid_pain_fit` và `PolicyEngine._pain_gate`: chuẩn hóa invalid → Flow `UNKNOWN`, Win Score `INCOMPLETE`, không auto; Policy BLOCKED `pain_fit_invalid:UNKNOWN_blocked`, không exception.
