# Báo cáo phân bổ token, độ hữu dụng và lãng phí (2026-12-15)

Dữ liệu là log thật của hai dự án sinh từ **cùng một yêu cầu** (web soạn thảo LaTeX). Mọi số liệu là token prompt do provider báo, đã chia theo từng phần của request. Báo cáo không có số tiền vì giá phụ thuộc model và cache.

## 1. Tóm tắt

| | latex-webapp (14/12) | latex-webapp-new (15/12) |
| --- | --- | --- |
| Task / run MAS | 21 / 27 | 15 / 17 |
| Lần gọi model | 610 | 452 |
| Token prompt | 19,72M | 15,93M |
| Token completion | 0,58M (2,9%) | 0,47M (2,9%) |
| Prompt trung bình mỗi task | 0,94M | 1,06M |

Ba kết luận chính:

1. **79% token prompt là phần lặp lại của lần gọi trước** trong cùng một lượt role, tức có thể cache. Với GPT, router báo cache 72–82%, gần mức tối đa. Với Claude (12,8M token, 80% của dự án mới), router không trả số cache về RAAC (`cached_tokens` là `null`). Tuy vậy, sổ usage của chính 9router cho thấy **cache Claude có chạy**: Sonnet đọc từ cache khoảng 80% token input, Opus khoảng 51% (xem 6.1). Không cần sửa gì để bật cache.
2. **Đọc file là phần lớn nhất: 42% prompt** (33% file repo, 8,8% context file). Trong đó **56% là file mà role khác đã đọc trong cùng run**. Khoảng 22% số token đọc là file role không sửa và cũng không nhắc tới trong output.
3. Các thay đổi S1/S2/T1 ngày 15/12 đã có hiệu quả đo được trên dự án mới:

   | Phần | Trước | Sau | Giảm |
   | --- | --- | --- | --- |
   | `spec` | 1,70M | 0,31M | 82% |
   | `test_report` | 0,71M | 0,04M | 94% |
   | Kết quả `run_tests` | 1,11M | 0,11M | 90% |

   Lãng phí do run bị bỏ dở và vòng sửa lại cũng giảm mạnh (mục 5).

## 2. Dữ liệu và phương pháp

**Nguồn:** `results/chain-*/llm.jsonl` có `run_started.workspace.project_dir` là `latex-webapp` hoặc `latex-webapp-new`, gồm 44 run và 1.062 lần gọi có `usage`.

**Cách chia token:** mỗi lần gọi, `prompt_tokens` thật được chia cho các phần của request (system, từng mục trong `messages[1]`, từng artifact, lời gọi tool của assistant, kết quả tool theo tên tool, tool schema) theo tỉ lệ số ký tự.
- Một kết quả tool nằm lại trong mọi lần gọi sau của cùng lượt role, nên được tính đúng số lần nó bị gửi lại.
- Gọi là **chi phí mang theo**: file đọc ở lượt 1 của Coder 18 lượt bị trả 18 lần.

**Phần lặp lại:** với mỗi lượt role, phần lặp lại ở lần gọi thứ *t* là `min(prompt[t-1], prompt[t])`. Đây là giới hạn trên của phần cache được.

**Phân loại lần đọc:**
- *đọc đầu tiên trong run*;
- *role khác đã đọc*;
- *cùng role, lượt khác*;
- *trùng trong cùng lượt*.

**"Có dùng"** nghĩa là path đó bị sửa ở bất kỳ đâu trong run, hoặc tên file xuất hiện trong output của lượt đã đọc nó. Context file luôn tính là có dùng. Đây là cách đo thô: một file đọc để hiểu API mà không nhắc tới vẫn bị tính "không dùng".

**Script:** `scripts/analysis/token_allocation.py` và `scripts/analysis/read_usefulness.py`, chạy lại với `results <tên dự án>`.

**Giới hạn:**
- Chia theo ký tự nên lệch theo ngôn ngữ (tiếng Việt tốn token hơn tiếng Anh).
- Hai dự án khác nhau về kiến trúc, số task, phiên bản prompt và harness, nên so sánh cũ/mới chỉ mang tính chỉ dẫn.

## 3. Token đi đâu

### 3.1 Theo loại nội dung (% token prompt)

| Nhóm | Cũ | Mới |
| --- | --- | --- |
| A. Đọc file repo (`read_file`) | 23,3% | **33,0%** |
| C. Artifact `task` (từ `tasks.json`) | 10,6% | 14,7% |
| D. Artifact của role trước (spec, plan, patch, report…) | 21,6% | 12,3% |
| I. Cố định mỗi lần gọi (system, tool schema, output schema) | 11,5% | 11,9% |
| E. Nội dung Coder tự viết (tham số `edit_file` / `replace_text`) | 6,7% | 9,9% |
| B. Context file (global contract, danh sách file) | 9,7% | 8,8% |
| G. `search_repo` / `list_files` | 2,1% | 4,3% |
| H. `run_tests` / `run_command` | 7,9% | 1,8% |
| K. Tin nhắn harness chèn giữa hội thoại | 3,4% | 0,2% |
| F, J, L. Khác (lời gọi tool khác, tool lỗi, đọc trùng trong lượt, id…) | 3,1% | 3,1% |

**Chi tiết artifact `task` của dự án mới** (khoảng 11k ký tự, gửi cho cả 5 role ở **mọi** lần gọi):

| Phần | Tỉ lệ |
| --- | --- |
| `acceptance_criteria` | 35% |
| `dependency_handoffs` | 19% |
| `non_functional_requirements` | 14% |
| `external_integrations` | 8% |
| `verification_scope` | 5% |
| `integration_notes` | 5% |

### 3.2 Theo role (dự án mới)

| Role | Token prompt | Tỉ lệ | Lần gọi | Phần lặp lại | Nội dung chính |
| --- | --- | --- | --- | --- | --- |
| Coder | 8,00M | 50,2% | 175 | 86% | đọc repo 35%, tự viết 12%, task 12% |
| Tester | 3,97M | 24,9% | 124 | 82% | đọc repo 40%, task 16% |
| Analyst | 1,72M | 10,8% | 65 | 69% | đọc repo 42%, task 21% |
| Reviewer | 1,48M | 9,3% | 43 | 58% | patch 39%, task 12% |
| Planner | 0,75M | 4,7% | 45 | 55% | task 32%, context file 18% |

Coder và Tester chiếm 75% token. Vì mỗi lượt gửi lại gần hết hội thoại cũ, kích thước context × số lượt mới là thứ quyết định chi phí.

## 4. Độ hữu dụng

| Loại | Dự án mới | Đánh giá |
| --- | --- | --- |
| Đọc file lần đầu trong run, có dùng | phần lớn của 2,61M | Cần thiết |
| Nội dung Coder tự viết | 1,58M | Cần thiết: đây chính là công việc |
| Artifact task / spec / plan / patch | khoảng 4,3M | Cần thiết, nhưng gửi đủ cho mọi role ở mọi lần gọi |
| Kết quả `run_tests` / `run_command` | 0,28M | Cần thiết, đã gọn sau T1 |
| Phần cố định mỗi lần gọi | 1,89M | Cần thiết, và cache được hoàn toàn |
| Đọc file mà role khác đã đọc | **3,56M (56% token đọc)** | Một phần cần (Coder phải thấy code mới sửa được), một phần lặp |
| Đọc file không sửa và không nhắc tới | **1,42M (22% token đọc)**: Coder 1,08M, Tester 0,32M | Phần lớn là lãng phí; một số là đọc để hiểu API |
| Đọc trùng trong cùng lượt | 0,14M (2,2%) | Rất nhỏ, F1 không đáng làm |

File đọc mà không dùng tốn nhiều nhất (dự án mới, nghìn token mang theo):

| File | Nghìn token |
| --- | --- |
| `backend/src/projects/state.ts` | 191 |
| `backend/src/projects/service.ts` | 128 |
| `frontend/src/app/ui.tsx` | 114 |
| `backend/src/history/versions.ts` | 83 |
| `backend/src/backup/service.ts` | 81 |

## 5. Lãng phí

| Nguồn | Cũ | Mới | Ghi chú |
| --- | --- | --- | --- |
| Run không có `run_completed` (bỏ dở hoặc treo) | **4,29M (22%)** | 0 | Dự án cũ có nhiều run dừng giữa chừng |
| Run lỗi (`agent_error`) | 0,19M | 0,17M | |
| Vòng sửa lại (round ≥ 2) | 3,34M (17%) | 1,08M (7%) | Chi phí do lỗi Reviewer/Tester bắt được, không hẳn là lãng phí |
| Lần gọi sau `output_invalid` (sửa định dạng output) | 0,12M | 0,39M | Coder trả JSON sai rồi phải sửa |
| Tool lỗi | 0,02M | 0,003M | Không đáng kể |
| Tin nhắn harness chèn giữa | 0,68M | 0,04M | Đã bỏ nudge |
| Ghi cache Claude (giá khoảng 1,25×) | | Opus 40%, Sonnet 14% token input | Opus chạy ở các lượt ngắn (Analyst, Planner) nên ghi nhiều hơn đọc |

## 6. Giải pháp, xếp theo lợi ích ước tính

### 6.1 Prompt cache cho Claude: đã chạy sẵn, chỉ thiếu số liệu trong log RAAC

Đã kiểm tra ngày 15/12 bằng 4 lần gọi thử `cc/claude-sonnet-5-5` qua 9router (stream, prefix khoảng 18k token, có và không có `cache_control`), sau đó đọc bảng `usageHistory` trong `%APPDATA%\9router\db\data.sqlite` ở chế độ chỉ đọc.

- **Router tự đặt điểm cache:** lần gọi đầu ghi `cache_creation_input_tokens` 18.037, lần thứ hai đọc `cached_tokens` 18.037. Kết quả giống nhau dù có hay không gửi `cache_control`.
- **Phản hồi trả về RAAC chỉ có** `prompt_tokens` / `completion_tokens` / `total_tokens`, nên log RAAC ghi `cached_tokens: null`.
- **Run thật ngày 15/12** (cột `promptTokens` của 9router đã cộng thêm phần cache, nên token input thật = `promptTokens` − đọc cache − ghi cache):

  | Model | Input thật | Đọc cache | Ghi cache | Không cache |
  | --- | --- | --- | --- | --- |
  | Sonnet | 10,29M | 8,19M (80%) | 1,46M (14%) | 0,64M (6%) |
  | Opus | 1,86M | 0,94M (51%) | 0,74M (40%) | 0,18M (10%) |

  Ngày 14/12 cho kết quả tương tự.

**Hệ quả:**
- Không cần thêm `cache_control`.
- Chỗ tiết kiệm lớn còn lại là Opus ghi cache nhiều: Analyst và Planner chạy ít lượt, nên cache vừa ghi chưa kịp đọc lại. Ghi cache tính khoảng 1,25× giá nên các role ngắn có thể đắt hơn khi không cache. Nên cân nhắc đưa Analyst/Planner sang Sonnet nếu chất lượng giữ được.
- Muốn RAAC tự đo cache thì phải lấy số từ sổ usage của 9router, vì router không trả các trường này trong phản hồi. Không cần làm ngay.

### 6.2 Coder và Tester đọc có chủ đích hơn (khoảng 4–6%)

- 1,42M token đọc file không sửa và không nhắc tới. Phần lớn là đọc nguyên file lớn chỉ để xem vài hàm.
- **Cách làm:** sửa prompt Coder và Tester. Khi chỉ cần một hàm hay kiểu dữ liệu thì dùng `search_repo` rồi đọc theo khoảng dòng. File đọc ở lượt đầu sẽ bị gửi lại ở mọi lượt sau, nên chỉ đọc nguyên file khi định sửa nó.
- Đây là hướng dẫn trong prompt, không phải ràng buộc phía harness.

### 6.3 Giảm đọc lại giữa các role (khoảng 5–8%)

- 3,56M token là file role khác đã đọc. Cần đặc biệt chú ý Tester (1,66M token đọc): phần lớn là đọc lại code mà Coder vừa viết, trong khi `patch` đã có sẵn trong artifact.
- **Cách làm:**
  - Prompt Tester và Reviewer: ưu tiên `patch` và các hunk đã đổi, chỉ đọc file khi cần xem phần không có trong patch.
  - Thêm khoảng dòng vào `code_context` của Analyst (`CodeAnchor` hiện chỉ có `path`, `symbol`, `note`), để các role sau đọc đúng đoạn đó thay vì cả file.

### 6.4 Chiếu artifact `task` theo role (khoảng 2–3%)

- Artifact `task` khoảng 11k ký tự gửi cho mọi role ở mọi lần gọi (14,7%).
- **Cách làm**, theo kiểu S1:
  - `dependency_handoffs` và `external_integrations` chỉ gửi cho Analyst, Planner, Coder.
  - `integration_notes` không gửi cho Reviewer.
  - Mỗi bớt một mục phải kiểm tra role đó có thật sự không dùng không.

### 6.5 Giảm lần gọi do output sai định dạng (khoảng 2%)

- 0,39M token sau `output_invalid`, chủ yếu ở Coder (output không phải JSON).
- **Cách làm:** xem lại các lỗi cụ thể, nhắc định dạng ngay trong prompt Coder, hoặc dùng structured output nếu provider hỗ trợ.

### 6.6 Phần cố định mỗi lần gọi (11,9%)

- System, tool schema và output schema giống hệt nhau ở mọi lần gọi của một role, nên cache được trọn vẹn.
- Cache đã chạy (6.1) nên phần này gần như đã rẻ. Rút gọn mô tả tool không đáng ưu tiên.

### Không nên làm (đã đo)

- **Che kết quả tool cũ (T3) và chặn đọc lại trong lượt (F1):** đã thử và gỡ ngày 15/12. Đọc trùng trong lượt chỉ 2,2%. Che theo đợt lời dưới 1,5% nhưng khoảng 50% file bị che phải đọc lại, và khi có cache thì còn làm mất cache. Xem `docs/ContextManager.md` mục 3.
- **Nhét mục hợp đồng vào `context_slice`:** các role đã đọc `global_contract.json` theo đúng khoảng dòng cần. Nhét vào thì bị gửi lại ở mọi lần gọi của mọi role, tốn hơn.
- **Tóm tắt bằng LLM (T4) để tiết kiệm:** request lớn nhất của một role khoảng 80k, chưa tới ngưỡng cần tóm tắt. Nên giữ T4 làm phương án dự phòng khi context quá dài.

## 7. Đề xuất thứ tự làm

1. Sửa prompt Coder/Tester đọc có chủ đích, Tester/Reviewer dựa vào `patch` (6.2, 6.3), rồi đo lại trên một dự án với cùng script.
2. Chiếu artifact `task` theo role (6.4) và xử lý lỗi định dạng output của Coder (6.5).

Sau mỗi bước, chạy lại `scripts/analysis/token_allocation.py` và `scripts/analysis/read_usefulness.py` trên dự án mới để so với các bảng trên.
