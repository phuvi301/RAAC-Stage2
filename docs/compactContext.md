Bài nghiên cứu **"The Complexity Trap: Simple Observation Masking Is as Efficient as LLM Summarization for Agent Context Management"** (của nhóm JetBrains Research & TUM, công bố năm 2025, arXiv: `2508.21433`) đặt vấn đề về cách quản lý context (lịch sử tương tác) cho các LLM agent trong bài toán kỹ thuật phần mềm (SE).   

### 1. Bối cảnh & Vấn đề

- Khi agent làm việc theo vòng lặp nhiều bước (suy luận → gọi tool → nhận kết quả môi trường), lịch sử context phình to rất nhanh, gây tốn kém token, tăng độ trễ và dễ gặp hiện tượng *"lost in the middle"*.
- Trong các tác vụ lập trình (như SWE-bench), **output từ môi trường (observations)** chiếm khoảng **84%** tổng số token (do log test dài, đọc cả file, liệt kê thư mục...), nhưng phần lớn lại nhiễu hoặc ít giá trị về sau.
- Hiện có hai hướng tiếp cận phổ biến:

1. **Observation Masking** (dùng ở SWE-agent, SWE-Search): giữ nguyên chuỗi suy luận/hành động nhưng thay các observation cũ bằng placeholder ngắn gọn.
2. **LLM-Summary** (dùng ở OpenHands, Cursor): dùng LLM tóm tắt đệ quy các đoạn lịch sử cũ.

### 2. Thiết lập thực nghiệm

- Thực hiện trên **SWE-bench Verified** (giới hạn tối đa 250 lượt/task) với nền tảng **SWE-agent** (và kiểm chứng thêm tính khái quát trên **OpenHands**).
- Đánh giá trên nhiều cấu hình mô hình (như Qwen3-32B, Qwen3-Coder-480B tự host và Gemini 2.5 Flash qua API, có/không bật chế độ thinking).

### 3. Phát hiện chính

- **Đơn giản nhưng hiệu quả cao**: Ở **4/5 cấu hình thực nghiệm**, *Observation Masking* đạt chi phí thấp nhất trên mỗi instance mà vẫn giữ tỷ lệ giải quyết bài toán (solve rate) cạnh tranh. Ví dụ với `Qwen3-Coder-480B`, observation masking giảm **52% chi phí** so với raw agent và tăng solve rate thêm **2,6 điểm phần trăm**.
- **Cái bẫy của việc tóm tắt bằng LLM (*Complexity Trap* / *Trajectory elongation*)**:

- Tóm tắt bằng LLM tốn thêm chi phí gọi model tóm tắt (tới **7,2%** tổng chi phí instance) và khó tận dụng prompt cache do chuỗi hội thoại biến đổi.
- Đáng chú ý, bản tóm tắt đôi khi làm mờ đi tín hiệu bế tắc/lỗi lặp lại, khiến agent có xu hướng **kéo dài quỹ đạo (trajectory elongation)** thay vì dừng sớm khi đi sai hướng, làm giảm hiệu quả kinh tế.
- **Hướng kết hợp (Hybrid)**: Kết hợp *LLM-Summary* và *Observation Masking* giúp giảm thêm chi phí (khoảng **7%** so với chỉ dùng masking và **11%** so với chỉ dùng summary).

### 4. Ý nghĩa thực tiễn
Khi thiết kế harness/context management cho coding agent, không nên mặc định chọn giải pháp tóm tắt phức tạp hơn; loại bỏ/ẩn bớt observation cũ theo cửa sổ trượt thường là baseline mạnh, rẻ và ít rủi ro làm sai lệch tín hiệu trạng thái hơn


### 5. Thiết kế
Tầng 1 Handoff shaping:
Tầng 2 Observation Masking:
Tầng 3 LLM Summarization: Tóm tắt bằng LLM kích hoạt khi tràn context