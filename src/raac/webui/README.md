# raac.webui: RAAC Studio

Giao diện web cục bộ cho cả chuỗi, thay cho việc gõ từng lệnh:

```
Yêu cầu → làm rõ (clarify) → đặc tả nghiệp vụ (business_analyst) → kiến trúc (solution_architect)
        → kế hoạch task (project_manager) → chấm task (Requirement Analyzer) → chạy task qua MAS (raac.orchestration)
```

## Chạy

```powershell
python -m raac.webui --workspace currentProject/todo-app
```

Lệnh tự mở trình duyệt ở `http://127.0.0.1:8780/`. Thêm `--port` để đổi cổng, `--no-open` để không tự mở. Không truyền
`--workspace` thì chọn workspace ngay trên web. Workspace là một thư mục đã có sẵn; một workspace là một dự án.

## Các bước trên web

1. **Yêu cầu & làm rõ**:
   - Nhập yêu cầu.
   - Mỗi vòng hiện các câu hỏi của Clarifier: chọn đáp án (khuyến nghị được chọn sẵn), tự nhập, hoặc trả lời ngắn.
   - "Gửi câu trả lời và hỏi tiếp" để agent hỏi vòng sau hoặc tự chốt.
   - "Dùng khuyến nghị và chốt" để kết thúc ngay.
2. **Đặc tả nghiệp vụ / Kiến trúc / Kế hoạch task**: chạy agent, đọc bản nháp, gửi góp ý để agent sửa, rồi Approve.
   Bước sau chỉ chạy được khi bước trước đã duyệt.
3. **Task → RA → MAS**:
   - Bảng task theo thứ tự thực thi, có điểm C/T/S/A (đánh dấu "cũ" khi đầu vào đổi) và trạng thái MAS.
   - Nút "Chấm" gọi Requirement Analyzer.
   - Chọn level L1/L2/L3 rồi "Chạy MAS". Nút "Chạy cả chuỗi" chạy lần lượt mọi task chưa passed ở level đã chọn,
     dừng khi có task fail.
   - Tuỳ chọn: tự duyệt mọi lệnh của agent, bật/tắt Task Gate, cho chạy khi task phụ thuộc chưa passed.
   - Bấm một task để xem: requirement gửi MAS, Requirement Profile (bằng chứng từng trục), các lần chạy (verdict,
     file đã đổi, output test của Task Gate, nút mở trace viewer của MAS).

Khi đang chạy MAS, trang task hiện **graph MAS trực tiếp** theo topology của level (L1 fixed-workflow, L2
linear-routed, L3 chain/star/...):

- role đang chạy, đã xong, bị bỏ qua, lỗi;
- token vào/ra và số lượt gọi model của từng role, tool gần nhất;
- tổng token, thứ tự role đã chạy, lý do dừng;
- nút mở trace viewer đầy đủ của MAS;
- bấm vào một role để xem **đầu vào** (request đầu tiên mỗi lần role được kích hoạt: các phần lớn như artifacts,
  previous_attempt, role_memory xếp trước kèm số ký tự, system prompt, JSON gốc) và **bản bàn giao** của nó (đầu ra
  mỗi lần role đó chạy xong, hoặc lỗi), mỗi trường là một mục
  mở/đóng, kèm JSON gốc.

Khối **Biến môi trường bắt buộc** liệt kê biến dự án cần (placeholder không có mặc định), báo đã có hay thiếu, và có
ô nhập (ô mật khẩu với biến bí mật). Bấm "Lưu vào .env" để ghi giá trị vào `.env` của workspace. Còn thiếu biến thì
nút Chạy MAS bị từ chối kèm thông báo tên biến.

Lần chạy cũ xem lại bằng nút "Xem graph" ở tab "Lần chạy". Khối **Môi trường trên máy** cho biết toolchain đã dò
(bản nào, ở đâu, khớp hay lệch hợp đồng) mà requirement sẽ gửi kèm cho MAS.

Panel bên phải hiện việc đang chạy và log trực tiếp của agent (gọi model, tool, token, vi phạm luật). Khi MAS muốn
chạy lệnh (`run_command`, `run_tests`, ...) mà chưa bật tự duyệt, panel hiện lệnh đó kèm nút **Cho phép / Từ chối**.

Mỗi lúc chỉ chạy một việc. Kết quả vẫn ghi đúng các file như khi dùng CLI:

- `.raac/pre_executor/`
- `.raac/ra/requirement_profile.json`
- `.raac/orchestration/state.json`

Vì vậy dùng web hay CLI xen kẽ đều được.

## Kỹ thuật

- Chỉ dùng thư viện chuẩn (`http.server`) và HTML/CSS/JS tĩnh trong `assets/`, không thêm dependency. Giống trace
  viewer của MAS (`raac.common.trace_web`).
- Chỉ nghe `127.0.0.1` và kiểm tra header Host. POST chỉ nhận `application/json` để chặn form từ trang khác.
  CSP chỉ cho phép script của chính server.
- Việc gọi model chạy trong một luồng nền (`jobs.py`). Log lấy từ trace của harness qua
  `raac.pre_executor.events.describe`. Duyệt lệnh dùng approval handler của harness: handler chờ người dùng bấm trên web.
- API chính:
  - `GET`: `/api/overview`, `/api/clarify`, `/api/doc`, `/api/tasks`, `/api/task`, `/api/job`, `/api/trace`,
    `/api/mas_live` (graph + token của một run, đọc nối tiếp `llm.jsonl`), `/api/mas_handoffs` (bản bàn giao của
    một role), `/api/toolchain`, `/api/env` (GET trạng thái, POST lưu giá trị).
  - `POST`: `/api/workspace`, `/api/request`, `/api/clarify/answers`, `/api/flow/run`, `/api/flow/approve`,
    `/api/ra/analyze`, `/api/micro/run`, `/api/approval`.
