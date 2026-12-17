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



## II. Thiết kế context manager trong dự án
### 1. Nguyên tắc KV-cache

#### Request gửi cho LLM gồm những gì?

Một request có cấu trúc khái quát:

```text
model + tools (schema) + tool_choice + messages[]
```

`tools` và `tool_choice` là các trường riêng của request, không phải phần tử trong `messages[]`. Provider thường cache theo prefix của request; implementation hiện tính prefix trên `[tools, messages]` vì một số provider đặt schema tool trước messages. Cache thực tế còn tùy provider/model và chỉ được xác nhận khi usage trả `cached_tokens`.

Trong mỗi activation của một role, `messages[]` bắt đầu bằng:

```json
[
  {"role": "system", "content": "<prompt của role + quy tắc chung + hướng dẫn tool>"},
  {"role": "user", "content": "<task/handoff đã serialize thành JSON>"}
]
```

Sau đó lịch sử được nối ở cuối theo đúng thứ tự:

```json
[
  {"role": "assistant", "content": null, "tool_calls": ["..."]},
  {"role": "tool", "tool_call_id": "call-1", "content": "<kết quả tool dạng JSON>"},
  {"role": "tool", "tool_call_id": "call-2", "content": "<kết quả tool dạng JSON>"},
  {"role": "assistant", "content": null, "tool_calls": ["..."]},
  {"role": "tool", "tool_call_id": "call-3", "content": "<kết quả tool dạng JSON>"}
]
```

- `system`: được tạo từ prompt Registry của role và hướng dẫn chung/allowlist tool. Không thêm trạng thái lượt gọi thay đổi vào giữa prompt này.
- `user` đầu tiên: task/handoff của activation. Request được serialize ổn định; dữ liệu động của vòng sau không được sửa ngược vào message này.
- `assistant` có `tool_calls`: giữ nguyên ID, thứ tự gọi và arguments do model tạo. Có thể có nhiều tool call trong cùng một message assistant.
- `tool`: một kết quả cho mỗi tool call, ghép đúng bằng `tool_call_id`. Không tách hoặc sắp xếp lại một nhóm assistant/tool.
- Kết quả cuối bình thường được parse thành output của role, không nối lại vào lịch sử. Chỉ luồng sửa định dạng mới thêm câu trả lời lỗi và message hướng dẫn sửa vào cuối.

Messages thuộc về lịch sử của activation; chúng không phải một hội thoại dùng chung cho tất cả role. Handoff giữa các role được đóng gói thành task/artifact của role kế tiếp. Coder có thể được tiếp tục bằng lịch sử cũ theo chính sách continuation riêng.

#### Append-only nghĩa là gì?

Append-only áp dụng cho lịch sử chuẩn `state["messages"]` trong một activation:

1. Tạo `system` và `user` ban đầu một lần; giữ nguyên nội dung và vị trí của chúng.
2. Khi model gọi tool, nối message `assistant` chứa `tool_calls` vào cuối. Khi tool chạy xong, nối từng kết quả `tool` vào cuối theo thứ tự gọi.
3. Lượt tiếp theo gửi lại lịch sử hiện có cùng tool schema; kết quả mới lại được nối sau cùng. Không sửa nội dung cũ, không xóa, chèn vào giữa, đổi thứ tự hoặc serialize lại message cũ.
4. Giữ ổn định thứ tự/schema của `tools`. Ở lượt cuối có thể đặt `tool_choice="none"` nhưng vẫn giữ nguyên khai báo tool để tránh làm đổi phần prefix schema.
5. Tuân thủ thứ tự khóa và serialization xác định được: task JSON dùng thứ tự khóa ổn định; tool result JSON sắp xếp khóa. Offload phải tạo cùng bytes, path và SHA-256 cho cùng dữ liệu, chỉ ghi lại file khi nội dung thực sự đổi.

Ví dụ sau khi đã có hai vòng tool, request kế tiếp chứa nguyên phần prefix trước đó rồi thêm nội dung mới ở cuối; không dựng lại lịch sử từ bản tóm tắt mỗi lượt:

```text
[system, user_task,
 assistant(tool_calls_1), tool(result_1),
 assistant(tool_calls_2), tool(result_2),
 ...]
```

Append-only **không có nghĩa là không gửi lại lịch sử**: client vẫn gửi cả `messages[]` trong từng request. Mục tiêu là để provider có thể tái sử dụng KV-cache cho phần prefix giống hệt, giảm prefill/chi phí cache nếu provider hỗ trợ. Chỉ cần thay một message cũ, cache có thể không dùng lại được từ vị trí thay đổi trở đi; các message trước điểm đó vẫn có thể là prefix chung.

#### Dữ liệu động và ngoại lệ compaction

- Các nhắc nhở runtime thay đổi theo lượt (ví dụ số lượt còn lại, tiến độ Coder, deadline) được thêm thành message `[Harness note]` ở cuối bản `prepared` dùng riêng cho request. Đây là bản sao nông của lịch sử; note không ghi ngược vào `state["messages"]` và không sửa system/task prefix. Vì nằm ở cuối, phần lịch sử ổn định trước nó vẫn có thể trùng prefix.
- Offload file xảy ra trước khi task message được tạo. Tham chiếu ổn định thay cho dữ liệu inline giúp prefix task giữ nguyên giữa các lượt; file gốc vẫn có thể được đọc theo nhu cầu.
- Summary là ngoại lệ có chủ đích với append-only: khi compaction được bật và vượt ngưỡng, summarizer nhận lịch sử chưa sửa cùng chỉ thị tóm tắt ở cuối request. Nếu thành công, harness lưu phần bị thay vào archive rồi thay đoạn giữa bằng một message `[Context summary]`, giữ system, task và các lượt gần nhất. Request tóm tắt có thể tận dụng prefix lịch sử cũ; request chính sau khi thay đoạn giữa sẽ có prefix mới từ điểm thay đổi, nên compaction chỉ nên chạy khi lợi ích giảm context đáng giá chi phí tạo lại cache.
- Nếu summarizer lỗi, giữ nguyên lịch sử đầy đủ và tiếp tục role; không xóa lịch sử để tạo một kết quả thành công giả.


### 2. Offload file (T1 — đã triển khai)

Offload file chuyển dữ liệu dài mà role chỉ cần tra cứu từng phần ra file trong `.raac/context/`. Task message giữ một reference ngắn; khi đến bước cần dữ liệu, role dùng `read_file` để lấy đúng section/entry, thay vì nạp toàn bộ contract vào context ngay từ đầu.

#### `global_contract`: thông tin dự án dùng chung

Contract được tạo từ thông tin nền của task/project: `tech_stack`, `runtime_contract`, `constraints`, `api_contracts`, `data_models`, `modules`, `files` và `security_architecture` nếu có. File nằm tại `.raac/context/<task>/global_contract.json`.

JSON được serialize ổn định; mỗi section và mỗi entry trong danh sách có dòng riêng. Reference `context_files.global_contract` chứa `path`, `sha256`, tổng số dòng, line range/count của từng section và index ánh xạ ID (hoặc target path trong section `files`) tới dòng của entry. Vì vậy Coder sắp sửa DTO có thể đọc entry data model liên quan; role chọn lệnh chạy test có thể đọc runtime contract. Không cần đọc toàn bộ contract trước khi làm việc.

#### Dữ liệu giữ inline

Các trường trực tiếp xác định công việc vẫn nằm trong task message: ID/goal, target paths, verification scope và acceptance criteria. Các artifact handoff mà role kế tiếp cần dùng—như `spec`, `plan`, test/review report và kết quả vòng trước—cũng giữ inline. Đây là thông tin thiết yếu để role hiểu yêu cầu và tiếp tục công việc; offload chúng rồi bắt role đọc lại toàn bộ sẽ tốn thêm lượt/tool và có thể đưa toàn bộ nội dung trở lại context.

#### Danh sách file repository

Danh sách `repository_files` được ghi thành từng path một dòng tại `.raac/context/<run>/<work>/<role>/repository_files.txt`. Request thay danh sách dài bằng reference có `path`, `sha256`, số dòng, `count` và cờ `truncated`. Role có thể đọc danh sách bằng `read_file`, hoặc gọi `list_files` nếu cần trạng thái hiện tại của workspace.

#### Phạm vi role và cách sử dụng

- Chỉ áp dụng cho task-chain roles có `read_file`: Analyst, Planner, Coder, Tester, Reviewer và Security Reviewer. Hub, Router, Environment và các role pre-executor không bị thay đổi.
- System prompt hướng dẫn role **không đọc trước toàn bộ** contract; chỉ lấy section/entry liên quan ngay trước khi dùng, với line index để giới hạn phạm vi đọc.
- Offload sửa bản request riêng của role; không xóa dữ liệu khỏi state/task artifact gốc. File nằm dưới `.raac/`, không xuất hiện trong `list_files`/`search_repo` và không được đưa vào snapshot hay patch của workspace.
- File được ghi UTF-8. Cùng dữ liệu tạo cùng bytes/path/hash; chỉ ghi lại nếu bytes thay đổi, giúp reference và task prefix ổn định giữa các lượt.

#### Kết quả và giới hạn

Phát lại 150 log cũ cho thấy tổng `msg[1]` giảm từ 42,3k xuống 21,4k (49%). Mức giảm theo role: Analyst 72%, Planner 65%, Coder 51%, Tester 51%, Reviewer 31%. Đây là kết quả phát lại/ước lượng trên log, **không phải** benchmark gọi model thật hay số tiền API đã tiết kiệm.

### 3. Stale masking (che observation lỗi thời theo đợt)

#### Trạng thái

**Chưa triển khai** (đã thử rồi gỡ ngày 2026-12-15, xem "Thử nghiệm 2026-12-15" cuối mục). Mặc định giữ nguyên lịch sử tool, không thay các observation đã gửi. Lý do trì hoãn là masking sửa một message cũ trong `messages[]`; từ token đầu tiên bị đổi trở đi, provider có thể không dùng lại KV-cache của phần suffix. Chỉ bật khi đã đo được lợi ích token/chi phí ròng cao hơn chi phí tạo lại cache. Append-only vẫn là hành vi mặc định.

#### Mục tiêu và cách hoạt động

Masking chỉ rút gọn bản observation đang nằm trong context; bản đầy đủ phải được giữ ngoài `messages[]` để khôi phục. Khi một kết quả đủ điều kiện bị mask, thay `tool.content` bằng placeholder ngắn có thông tin nhận diện:

```json
{
  "masked": true,
  "tool": "read_file",
  "path": "src/a.py",
  "reason": "superseded_by_edit",
  "observation_ref": "obs-42",
  "chars": 18234
}
```

Giữ nguyên message `assistant` chứa `tool_calls`, ID và thứ tự tool call, cùng `tool_call_id` của từng kết quả. Nhờ vậy giao thức vẫn hợp lệ và agent vẫn biết đã gọi tool nào. Bản gốc đã làm sạch, được giới hạn theo `run_id` và có thể truy xuất bằng `read_file` tới file/line range tương ứng; không chạy lại tool chỉ để lấy lại output cũ. Không lưu secret vào observation store.

#### Quy tắc chọn observation lỗi thời

Chỉ mask khi có bằng chứng observation cũ đã mất giá trị hiện tại:

1. `read_file(path)` cũ bị thay thế bởi edit/write cùng path, hoặc bởi lần đọc mới bao phủ cùng vùng dòng. Nếu file vẫn đang được sửa hoặc các dòng chưa được thay thế còn cần cho quyết định hiện tại, giữ lại hoặc chỉ cho phép khôi phục theo vùng.
2. Kết quả `run_tests` cũ được thay bởi lần chạy mới tương đương (cùng test scope/config và revision phù hợp). Không mask bằng chứng fail vẫn còn ở kết quả mới; luôn giữ kết quả test mới nhất và các lỗi chưa được giải quyết.
3. `list_files`/`search_repo` cũ chỉ thành ứng viên sau K lượt hoặc khi kết quả mới đã thay thế chúng.
4. `run_command` cũ chỉ được mask nếu chạy thành công, không có lỗi/diagnostic còn cần thiết và đã đủ cũ. Không mask output thất bại chỉ vì có output mới hơn.

Luôn giữ nguyên system prompt, task message, `[Harness note]`, các lượt gần nhất, output của lần gọi cuối và bằng chứng lỗi/test fail còn hiệu lực. Chỉ mask các tool exchange hoàn chỉnh; không cắt giữa assistant `tool_calls` và các kết quả tool của nó.

#### Kích hoạt theo đợt và cache

Đếm token ước tính của tool observations. Khi vượt `high_watermark_tokens`, xét ứng viên từ cũ nhất và thay dần tới khi xuống dưới `low_watermark_tokens`, đồng thời không vượt qua các quy tắc bảo vệ ở trên. `keep_recent_turns` giữ nguyên N lượt mới nhất. Mốc 40k/20k token và 3 lượt gần nhất chỉ là giá trị khởi đầu trong thiết kế, không phải giới hạn phổ quát; phải hiệu chỉnh theo model và log thật. Tập observation đã mask chỉ tăng trong một phiên compaction, không liên tục thay placeholder qua từng lượt.

Masking theo đợt giảm số lần sửa lịch sử, nhưng **không bảo toàn cache từ vị trí bị thay đổi trở đi**. Trước khi bật, cần ghi `context_transform` (ref, lý do, token trước/sau) và so A/B tổng prompt/cached tokens, chi phí cache miss, độ trễ và tỷ lệ pass. Chỉ chấp nhận nếu chất lượng không giảm, chi phí ròng tốt hơn và tỉ lệ agent phải truy xuất lại observation đã mask thấp (mục tiêu ban đầu dưới 5%). Nếu cache usage không đo được hoặc A/B không chứng minh lợi ích, để masking tắt.

#### Thử nghiệm 2026-12-15 (đã gỡ)

Đã cài sổ observation theo `tool_call_id`, F1 (đọc lại không đổi trả tham chiếu `same_as`) và T3 che theo đợt (5 quy tắc: đọc lại sau, chạy test mới hơn, list/search mới hơn, file sửa sau khi đọc, lệnh cũ). Chạy thật trên latex-webapp-new, ngưỡng 40k, 33 run:

- T3 chạy 2 lần, đều ở Coder với lý do `file_changed_after_read`. Request giảm 78,4k → 53,4k và 79,3k → 62,6k, lời ròng ước tính 110–126k token mỗi run.
- Coder đọc lại 5/6 và 3/4 file vừa bị che, phần lớn ngay lượt sau, tức khoảng 50% so với mục tiêu dưới 5%. Nguyên nhân: Coder sửa từng đoạn bằng `replace_text` nên phần còn lại của lần đọc cũ vẫn cần. Chỉ nên coi lần đọc là lỗi thời khi file bị ghi đè toàn bộ bằng `edit_file`.
- Ở run Coder viết file mới (không đọc lại), các ứng viên chỉ khoảng 4,6k token, dưới `min_gain_tokens` 15k, nên đợt che bị huỷ mà không có trace nào.
- F1 chỉ chạy 1 lần, và tham chiếu còn dài hơn nội dung 149 ký tự. Nếu làm lại, F1 phải chỉ áp khi tiết kiệm đáng kể. Phần lớn lần đọc lại nằm ở lượt role khác, nơi F1 không áp dụng.
- Claude qua 9router báo 0 `cached_tokens`, nên trong lần thử này không đo được chi phí vỡ cache.

### 4. Summary fallback (tóm tắt bằng LLM, hiếm khi chạy)

#### Mục tiêu và nguyên tắc

Summary fallback chỉ dùng khi lịch sử của một role đã lớn đến mức cần giải phóng context. Nó thay phần giữa của lịch sử bằng một bản tóm tắt ngắn; không thay thế system prompt, task ban đầu, workspace, test report hay archive làm nguồn sự thật. Khi cần nội dung chính xác đã bị thay, role phải đọc lại file/chạy kiểm tra từ nguồn hiện hành, không suy diễn chi tiết từ summary.

#### Điều kiện kích hoạt

- Tính `estimate_tokens({"messages": messages, "tools": tools}, model=model_name)` trước mỗi lượt gọi LLM. Đây là ước lượng dựa trên số ký tự/model, không phải tokenizer chính xác hay context-window metadata.
- Chỉ kích hoạt nếu ước lượng vượt `trigger_tokens` **và** có đủ lịch sử cũ để rút gọn; nếu không có phần lịch sử an toàn để thay thì giữ nguyên.
- Hiện có thể cấu hình `trigger_tokens` và `keep_recent_turns`; giá trị mặc định trong `SummaryPolicy` lần lượt là `300000` và `3`. `trigger_tokens` là ngưỡng tuyệt đối, **không đồng nghĩa** 70% context window. Cần xác minh cửa sổ context theo model và hiệu chỉnh ngưỡng trước khi bật cho model thật.
- Summary policy không cấu hình hoặc `enabled: false` thì bỏ qua. Trong `configs/harness.yaml`, T4 mặc định tắt; WebUI có thể bật theo từng run và chọn ngưỡng.

#### Phần được giữ và phần được tóm tắt

- Giữ nguyên tuyệt đối `messages[0]` (`system`) và `messages[1]` (task ban đầu).
- Giữ `keep_recent_turns` lượt assistant mới nhất cùng toàn bộ tool call/result tương ứng. Điểm cắt đặt ở đầu một message assistant; không cắt giữa assistant `tool_calls` và các message `tool`, tránh lịch sử tool mồ côi hoặc sai `tool_call_id`.
- Chỉ gửi phần hội thoại cũ nằm giữa hai phần trên cho summary thay thế. Không tóm tắt riêng một tool result theo cách làm mất liên kết với assistant call.
- Summary là message `user` có header `[Context summary]`, đặt giữa task ban đầu và các lượt gần nhất.

#### Request tóm tắt và nội dung đầu ra

Summarizer dùng cùng model/profile của role. Nó nhận nguyên lịch sử hiện tại và cùng tool schema, sau đó nối prompt cố định `registry/prompts/harness/context_summary.md` ở cuối request. `tool_choice="none"` khi có tools: summarizer chỉ đọc/tóm tắt, không thực thi tool. Đây là **một API call bổ sung**, nhưng không tăng bộ đếm lượt làm việc của role.

Đầu ra phải ngắn, theo đúng sáu mục:

1. `Goal and progress`
2. `Files`
3. `Commands and tests`
4. `Decisions`
5. `Remaining work`
6. `Open risks`

Giữ lại trạng thái hiện tại, file/đường dẫn liên quan, lệnh và kết quả test cần tiếp tục, lỗi/blocker chưa giải quyết, quyết định và các tham chiếu cần khôi phục. Không bịa kết quả, không biến việc chưa kiểm tra thành đã pass, và không chép nội dung của global contract/context file; các file đó vẫn giữ nguyên và có thể đọc lại.

**Giới hạn hiện tại:** prompt yêu cầu summary ngắn nhưng lời gọi chưa có `max_output_tokens` riêng; nó dùng cấu hình output của model/profile. Trước khi bật rộng, cần bổ sung giới hạn output dành riêng cho summary (có thể bắt đầu thử khoảng 1.200 token), xác thực summary không rỗng/không bị cắt, và nếu không hợp lệ thì giữ nguyên lịch sử đầy đủ.

#### Thay thế, lưu trữ và xử lý lỗi

Khi nhận được summary không rỗng, harness:

1. Lưu JSON gồm các message bị thay và nội dung summary vào `context_summaries/<agent_call_id>-turn<N>.json` cạnh log của run.
2. Tạo lịch sử mới theo dạng `messages[:2] + [summary_message] + messages[cut:]`.
3. Phát trace `context_summarized` với số token ước tính trước/sau, số message thay/giữ, độ dài summary, ID lời gọi summary và đường dẫn archive.

Nếu lời gọi lỗi hoặc trả nội dung rỗng, phát `context_summary_failed`, không sửa `state["messages"]`, không xóa archive cũ và tiếp tục role với lịch sử đầy đủ. Nếu có summary cũ, prompt hướng dẫn cập nhật summary đó cùng phần lịch sử mới thay vì nối thêm nhiều summary không liên quan.

#### Ảnh hưởng KV-cache và tiêu chí bật

Request summarizer dùng lịch sử chưa sửa cộng một chỉ thị ở cuối, nên có thể tái sử dụng prefix cache của request trước nếu provider hỗ trợ và prefix khớp. Sau khi thay phần giữa, request chính kế tiếp có prefix mới từ vị trí thay đổi; phần cache trước đó sau điểm này có thể phải tạo lại. Vì vậy không tóm tắt mỗi lượt: chỉ làm khi phần context được giải phóng và các lượt còn lại có khả năng bù được chi phí summary cùng chi phí cache bị mất.