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

Nút đăng nhập Muse/Claude mở trang chính thức ngay trong app; app không
thu/lưu mật khẩu. Phiên lưu bền vững trong kho app (tham chiếu vault),
đăng nhập một lần, chỉ hỏi lại khi xóa cache/đăng xuất/phiên bị thu hồi.
Người được share app thao tác y như chủ app với tài khoản của họ.
