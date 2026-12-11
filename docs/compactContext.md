# Context Manager
## I. Tài liệu tham khảo
### 1. The Complexity Trap: Simple Observation Masking Is as Efficient as LLM Summarization for Agent Context Management
Bài nghiên cứu **"The Complexity Trap: Simple Observation Masking Is as Efficient as LLM Summarization for Agent Context Management"** (của nhóm JetBrains Research & TUM, công bố năm 2025, arXiv: `2508.21433`) đặt vấn đề về cách quản lý context (lịch sử tương tác) cho các LLM agent trong bài toán kỹ thuật phần mềm (SE).   

#### 1.1. Bối cảnh & Vấn đề

- Khi agent làm việc theo vòng lặp nhiều bước (suy luận → gọi tool → nhận kết quả môi trường), lịch sử context phình to rất nhanh, gây tốn kém token, tăng độ trễ và dễ gặp hiện tượng *"lost in the middle"*.
- Trong các tác vụ lập trình (như SWE-bench), **output từ môi trường (observations)** chiếm khoảng **84%** tổng số token (do log test dài, đọc cả file, liệt kê thư mục...), nhưng phần lớn lại nhiễu hoặc ít giá trị về sau.
- Hiện có hai hướng tiếp cận phổ biến:

1. **Observation Masking** (dùng ở SWE-agent, SWE-Search): giữ nguyên chuỗi suy luận/hành động nhưng thay các observation cũ bằng placeholder ngắn gọn.
2. **LLM-Summary** (dùng ở OpenHands, Cursor): dùng LLM tóm tắt đệ quy các đoạn lịch sử cũ.

#### 1.2. Thiết lập thực nghiệm

- Thực hiện trên **SWE-bench Verified** (giới hạn tối đa 250 lượt/task) với nền tảng **SWE-agent** (và kiểm chứng thêm tính khái quát trên **OpenHands**).
- Đánh giá trên nhiều cấu hình mô hình (như Qwen3-32B, Qwen3-Coder-480B tự host và Gemini 2.5 Flash qua API, có/không bật chế độ thinking).

#### 1.3. Phát hiện chính

- **Đơn giản nhưng hiệu quả cao**: Ở **4/5 cấu hình thực nghiệm**, *Observation Masking* đạt chi phí thấp nhất trên mỗi instance mà vẫn giữ tỷ lệ giải quyết bài toán (solve rate) cạnh tranh. Ví dụ với `Qwen3-Coder-480B`, observation masking giảm **52% chi phí** so với raw agent và tăng solve rate thêm **2,6 điểm phần trăm**.
- **Cái bẫy của việc tóm tắt bằng LLM (*Complexity Trap* / *Trajectory elongation*)**:

- Tóm tắt bằng LLM tốn thêm chi phí gọi model tóm tắt (tới **7,2%** tổng chi phí instance) và khó tận dụng prompt cache do chuỗi hội thoại biến đổi.
- Đáng chú ý, bản tóm tắt đôi khi làm mờ đi tín hiệu bế tắc/lỗi lặp lại, khiến agent có xu hướng **kéo dài quỹ đạo (trajectory elongation)** thay vì dừng sớm khi đi sai hướng, làm giảm hiệu quả kinh tế.
- **Hướng kết hợp (Hybrid)**: Kết hợp *LLM-Summary* và *Observation Masking* giúp giảm thêm chi phí (khoảng **7%** so với chỉ dùng masking và **11%** so với chỉ dùng summary).

#### 1.4. Ý nghĩa thực tiễn
Khi thiết kế harness/context management cho coding agent, không nên mặc định chọn giải pháp tóm tắt phức tạp hơn; loại bỏ/ẩn bớt observation cũ theo cửa sổ trượt thường là baseline mạnh, rẻ và ít rủi ro làm sai lệch tín hiệu trạng thái hơn

### 2. Context Engineering for AI Agents: Lessons from Building Manus
Bài viết **"Context Engineering for AI Agents: Lessons from Building Manus"** (do Yichao "Peak" Ji — đồng sáng lập & CSO của Manus đăng tháng 7/2025) chia sẻ các kinh nghiệm thực chiến tối ưu context window cho AI agent chạy vòng lặp dài (trung bình ~50 lượt gọi tool mỗi tác vụ).   

Nhóm Manus chọn hướng **xây dựng trên các model có sẵn và tập trung tối ưu context (Context Engineering)** thay vì tự huấn luyện lại model nền tảng, xoay quanh 6 nguyên tắc cốt lõi:

#### 2.1. Thiết kế xoay quanh KV-Cache (Chỉ số quan trọng nhất)
Trong agent, tỷ lệ input/output rất lệch (khoảng 100:1), nên **tỷ lệ trúng KV-cache (cache hit rate)** quyết định trực tiếp chi phí (rẻ hơn tới ~10 lần) và độ trễ prefill.   

- **Giữ prefix ổn định tuyệt đối:** Tránh đặt timestamp động (như giờ/giây hiện tại) ở đầu system prompt vì chỉ cần lệch 1 token là hỏng toàn bộ cache phía sau.
- **Context chỉ thêm mới (append-only):** Không sửa đổi lịch sử action/observation cũ; đảm bảo serialize JSON theo thứ tự key cố định (deterministic).
- **Đặt cache breakpoint rõ ràng:** Đánh dấu điểm ngắt cache ít nhất ở cuối system prompt nếu hạ tầng không tự động cache tăng dần.

#### 2.2. Che (Mask) action thay vì xóa/thêm tool động
Khi số lượng tool tăng lên hàng chục, agent dễ chọn nhầm hoặc đi đường vòng. Tuy nhiên, Manus **không dùng RAG để nạp/gỡ tool động** giữa chừng vì:   

- Việc thêm/xóa định nghĩa tool ở đầu context sẽ làm vô hiệu hóa KV-cache của các bước sau.
- Lịch sử cũ vẫn còn tham chiếu tới các tool đã bị gỡ, khiến model bối rối hoặc tự bịa schema.
- **Giải pháp:** Giữ nguyên toàn bộ danh sách tool trong context, dùng **logits masking (state machine)** dựa trên tiền tố tên tool (ví dụ: `browser_`, `shell_`, `file_`) để chặn hoặc cho phép nhóm tool hợp lệ ở từng trạng thái.

#### 2.3. Dùng Filesystem làm bộ nhớ mở rộng (Nén có thể khôi phục)
Nhồi toàn bộ trang web, PDF hay log lớn vào context vừa tốn tiền vừa làm giảm chất lượng suy luận.   

- **Nén có thể khôi phục (Recoverable Compression):** Thay vì tóm tắt làm mất dữ liệu gốc, Manus lưu nội dung đầy đủ ra file/URL trong sandbox, trong context chỉ giữ đường dẫn hoặc liên kết. Khi cần, agent có thể đọc lại chính xác nội dung đó.

#### 2.4. Thao túng sự chú ý (Attention) bằng việc ghi chú lại mục tiêu
Trong các tác vụ dài 50+ bước, agent dễ bị lệch mục tiêu ban đầu (*goal drift* / *lost-in-the-middle*).   

- Manus cho agent duy trì và liên tục cập nhật một file `todo.md`. Việc đọc/viết lại checklist này đẩy kế hoạch tổng thể xuống **cuối context** (vùng chú ý gần nhất của LLM), giúp agent tự giữ tập trung mà không cần can thiệp kiến trúc phức tạp.

#### 2.5. Giữ lại cả các bước sai và lỗi (Keep the Wrong Stuff In)
Nhiều hệ thống thường xóa dấu vết lỗi và thử lại để context "sạch". Manus làm ngược lại: **giữ nguyên hành động thất bại kèm stack trace/lỗi** trong context. Nhờ thấy bằng chứng thất bại, model tự điều chỉnh niềm tin và tránh lặp lại đúng sai lầm đó.   

#### 2.6. Tránh tự rơi vào bẫy Few-shot đồng nhất
Khi xử lý các tác vụ lặp lại (như duyệt 20 CV liên tiếp), lịch sử context quá đồng nhất khiến LLM bắt chước quán tính hành động cũ (*few-shot drift*), dẫn đến làm ẩu hoặc ảo giác.   

- **Giải pháp:** Chủ động tạo biến thể có cấu trúc nhỏ trong định dạng serialize/cách diễn đạt action và observation để phá vỡ nhịp lặp đơn điệu.
*Điểm giao thoa thú vị với bài **"The Complexity Trap"** của JetBrains ở trên:* Cả hai đều cùng chỉ ra rằng việc **giữ lịch sử append-only để bảo toàn KV-cache** và **ưu tiên phương pháp nén có thể phục hồi / giữ tín hiệu lỗi** hiệu quả và ổn định hơn việc liên tục dùng LLM tóm tắt lại lịch sử.



## II. Thiết kế
Tầng 1 Handoff shaping:
Tầng 2 Observation Masking:
Tầng 3 LLM Summarization: Tóm tắt bằng LLM kích hoạt khi tràn context