# Rà soát RAAC từ Macro tới MAS và hướng giảm token (2026-12-02)

Dữ liệu: 2 project chạy đủ (GlowUp, todo-app), 16 task, 21 lượt MAS, toàn bộ ở L3 chain, model `cc/claude-opus-5-5` qua proxy.
Mọi số liệu dưới đây đo từ `results/<run>/llm.jsonl` và `.raac/*/usage.json`; giá quy đổi theo bảng giá Claude Opus 5.5
($4 / $20 mỗi 1M token vào / ra, đọc cache $0.20, ghi cache 1.25×).

## 0. Tóm tắt

1. **Tiền gần như toàn bộ là input gửi lại.** MAS dùng 19,2M token vào và chỉ 0,62M token ra (khoảng 31:1). 75% input là phần
   đầu prompt (system, task, schema) bị gửi lại ở mỗi lượt gọi tool. Proxy không báo cache, harness không đặt cache, và còn
   tự làm hỏng prefix ở vài chỗ.
2. **Agent đọc lại cùng một file rất nhiều lần.** 1.468 lần đọc cho 344 file, tức 4,3 lần mỗi file. 54% là chính role đó đọc
   lại file mình đã đọc. Kết quả của `read_file`/`read_files` chiếm 69% toàn bộ dữ liệu tool trả về.
3. **Micro làm lại việc Macro đã làm.** BA, SA và PM đã viết spec, hợp đồng và kế hoạch, vậy mà mỗi task lại có Analyst viết
   spec mới và Planner viết plan mới (3,8M token, 20% MAS). Sau đó 5 role, mỗi role bắt đầu từ context trống, tự đọc lại repo.
4. **Đổi hướng có bằng chứng mạnh nhất từ các dự án khác:**
   - cache một prefix ổn định, chỉ nối thêm (−41% đến −81% chi phí);
   - che (mask) kết quả tool cũ nhưng **phục hồi được** (khoảng −50%, tỉ lệ giải không giảm);
   - giới hạn kích thước kết quả tool (cửa sổ khoảng 100 dòng, chỉ trả chữ ký hàm);
   - dùng workflow cố định thay cho vòng lặp mở khi các bước đã biết trước;
   - ít role hơn, bàn giao bằng tài liệu ngắn thay vì gửi lại toàn bộ.
5. **Ước lượng trên chính dữ liệu RAAC:** riêng việc giữ ngữ cảnh append-only và có cache đã đưa chi phí MAS của 2 project
   từ $89 xuống khoảng $37 (−59%), cùng model, cùng hành vi. Cộng thêm việc che kết quả tool cũ, bỏ đọc lặp và gộp role, mục
   tiêu hợp lý là **0,3–0,4M token mỗi task, thay vì 1,2M**. Con số này phải được đo lại, chưa chứng minh.

## 1. Số liệu thật

### 1.1 Theo tầng

| Tầng | GlowUp | todo-app | Ghi chú |
|---|---|---|---|
| Macro (clarify, BA, SA, PM) | khoảng 168k vào / 85k ra | khoảng 218k vào / 110k ra | rẻ; chất lượng ở đây quyết định MAS |
| RA (chấm C/T/S/A) | 243k / 29k | 163k / 19k | **lãng phí**: mọi task bị ép L3 nên điểm chấm không được dùng |
| MAS | 11,0M / 0,36M (234 lượt gọi) | 8,2M / 0,26M (217 lượt gọi) | khoảng 1,2M vào mỗi task |

### 1.2 MAS theo role (cả 2 project)

| Role | Lượt gọi | Token vào | Token ra | Lượt gọi mỗi lần kích hoạt (trung bình / tối đa) |
|---|---|---|---|---|
| Analyst | 52 | 2,00M | 116k | 2,9 / 4 |
| Planner | 55 | 1,83M | 104k | 3,2 / 4 |
| **Coder** | 174 | **7,89M** | 263k | 9,7 / 20 |
| **Tester** | 139 | **5,95M** | 110k | 6,6 / 14 |
| Reviewer | 31 | 1,55M | 27k | 1,9 / 4 |

### 1.3 Chỉ số chẩn đoán

| Chỉ số | Giá trị | Ý nghĩa |
|---|---|---|
| Phần đầu prompt × số lượt gọi, chia cho tổng input | **75%** | Mỗi lượt gọi gửi lại khoảng 25–32k token giống hệt lượt trước |
| Số lần đọc mỗi file | **4,27** (1.468 lần / 344 file) | 54% là cùng role đọc lại; 325 lần một file bị thêm role khác đọc |
| Kết quả tool theo loại | `read_file` 35%, `read_files` 34%, `run_tests` 18%, `run_command` 6% | Đọc file là nguồn phình context chính |
| Mật độ token thực | **khoảng 2,0 ký tự/token** (p10 1,8, p90 2,2) | Harness ước lượng 4 ký tự/token, nên mọi ngưỡng context đang lệch khoảng 2 lần |
| Lượt gọi đầu tiên | 21–34k token | Harness ước lượng chỉ khoảng 15k (system 2k, task 10–13k, schema tool 2,7k) |

## 2. Rà soát từng tầng

### 2.1 Macro (`pre_executor`): ổn, nên giữ

- **Tốt:** chi phí thấp (dưới 0,4M mỗi project). Có cổng duyệt từng bước và luật kiểm bằng code (ví dụ cấm ghim phiên bản
  vá cứng). SA sinh cấu trúc đến mức file. PM cắt `context_slice` cho từng task.
- **Vấn đề:**
  - Spec, hợp đồng và `context_slice` là tài liệu tốt, nhưng Micro không tin vào chúng mà để Analyst viết lại (mục 2.4).
  - `tasks.json` rất lớn (khoảng 570KB trên todo-app cũ) vì `context_slice` chép lặp data model, file, ràng buộc vào từng task.
  - Toàn bộ sản phẩm viết bằng tiếng Việt và được nhúng dưới dạng JSON escape, khoảng 2 ký tự/token (xem 2.6).

### 2.2 RA và Controller (`raac.ra`, `orchestration.controller`)

- RA tốn 20–30k token mỗi task (406k cho 16 task), trong khi cả 16 task đều chạy `force_level=L3`. Khi đã ép level thì
  không nên gọi RA. Khi không ép thì nên chấm bằng luật hoặc bằng model rẻ, vì đầu ra chỉ là 4 con số.
- Chạy L3 cho task bootstrap hoặc task CRUD đơn giản là đắt nhất có thể. Controller có luật L1/L2 nhưng chưa được dùng.

### 2.3 Orchestration (`raac.orchestration`)

- **Tốt:** Task Gate chạy lại test ở gốc workspace. Có bàn giao giữa các task (file đã đổi, mã băm). Có state để resume.
  Lệnh test của hợp đồng được nạp sẵn cho harness (`mas_test_spec`, trên nhánh `tuan`).
- **Vấn đề:** prompt cho MAS dựng lại từ đầu cho mỗi task và chưa tách thành phần ổn định (hợp đồng toàn cục, giống nhau ở mọi
  task, cache được giữa các task) với phần riêng của task. Nhánh `main` còn đổ hợp đồng dạng JSON `indent=2`.

### 2.4 Collaboration L3 chain: nguồn tốn chính

Luồng hiện tại: Hub → Analyst → Planner → Coder ⇄ Tester → Reviewer. Mỗi role là một agent riêng với context trống, nhận
handoff dạng JSON rồi tự khám phá repo.

- **Làm lặp với Macro:** Analyst viết lại spec và AC (2,0M), Planner viết lại plan (1,8M). Cả hai đọc repo (công cụ read/search)
  để làm việc mà PM đã làm ở mức task.
- **Mất ngữ cảnh giữa các role:** Coder đã đọc 20 file, Tester bắt đầu lại từ 0 và đọc lại; Reviewer đọc lại lần nữa. Đây
  đúng là "thuế giao tiếp" mà nghiên cứu Tokenomics đo trên ChatDev (khâu review và test chiếm phần lớn token vì gửi lại
  toàn bộ code) và Cognition cảnh báo (chia agent làm mất các quyết định ngầm).
- **Tester tự viết test sau khi đọc implementation:** Tester tốn 5,95M token, nhiều nhất sau Coder. Nó cần đọc gần hết code
  mới viết được test. Đây là kiểu kiểm "hộp trắng" tốn kém mà lại không độc lập thật.
- **Vòng sửa:** mỗi vòng chạy lại cả Coder lẫn Tester với context trống. Dừng sớm khi Coder không đổi patch đã có trên `tuan`.

### 2.5 Harness tầng 1: vòng lặp agent (`layer1_lifecycle/agent.py`)

- Toàn bộ request (cả requirement markdown) được `json.dumps` thành một chuỗi trong tin nhắn user
  (`layer2_core/prompt_hydrator.py:76`). Markdown bị escape (`\n`, `\"`), làm tăng token và khó đọc cho model.
- **Làm hỏng cache:**
  - ở các lượt gần cuối, harness nối thêm câu "Prepare to hand off…" vào chính system prompt (`prepared[0]["content"] +=`);
  - `messages[1]` có lúc bị dựng lại ở dạng khác giữa chừng;
  - compaction viết lại các tin nhắn cũ ở mọi lượt (khi bật).
  
  Mỗi lần như vậy toàn bộ prefix phải tính lại giá đầy đủ.
- `max_llm_calls` rộng: Coder và Reviewer 20, Tester 15. Có bản ghi Coder chạy hết 20 lượt.

### 2.6 Harness tầng 2: context và memory

- Compaction (`recent_tool_turns: 1`, `max_file_context_chars: 12000`) cắt mất nội dung file mà không cho cách lấy lại gọn
  gàng, gây vòng đọc lại: Tester ở `chain-6719b63f` đọc `GlobalExceptionHandler.java` 6 lần. Đây là kiểu nén **không phục hồi
  được**, ngược với khuyến nghị của Manus và Anthropic.
- Ước lượng 4 ký tự/token trong khi thực tế khoảng 2, nên ngân sách context (`max_file_context_chars`, `previous_attempt_tokens`…)
  đang sai khoảng 2 lần.
- `role_memory`, `previous_attempt` và báo cáo vòng trước chồng lên nhau. Trên `tuan` đã bớt `previous_attempt`.

### 2.7 Harness tầng 3: tool

- `read_file` mặc định trả **nguyên file, tối đa 131.072 ký tự**. Không có cửa sổ theo dòng, không có công cụ "outline"
  (chỉ chữ ký hàm). Theo ablation của SWE-agent, xem nguyên file cho kết quả kém hơn cửa sổ 100 dòng.
- `read_files` khuyến khích đọc theo lô lớn (34% dữ liệu tool).
- Không có repo map hay skeleton dùng chung cho mọi role.
- `run_tests` đã rút gọn output (tốt), nhưng trên `main` chưa đọc được báo cáo JUnit của Maven, nên từng gây fail giả
  (T5 todo-app).

### 2.8 Tầng LLM và registry

- Gọi qua proxy kiểu OpenAI (`cc/…`): không gửi `cache_control`, không nhận số liệu cache (`cached_tokens: null`), không có
  `effort`. Không biết được proxy có cache hay không.
- Prompt role: Analyst 5,9k ký tự, Tester 4,6k, Reviewer 4,4k, Coder 4,0k. `environment.md` (7,4k) không còn được dùng ở L3.
- Mỗi role gửi kèm `output_schema` (3–4,7k ký tự) và khối `execution_environment` (khoảng 1,7k) ở mọi lượt gọi.

## 3. Các dự án khác làm thế nào

| Dự án | Cách làm chính | Số liệu | Nguồn |
|---|---|---|---|
| **Agentless** | Không có vòng lặp agent. Thu hẹp theo tầng: cây repo → skeleton file → dòng; sửa chỉ với ±10 dòng; xác thực bằng test tái hiện + vote | khoảng 78k token, $0,70 mỗi issue, 32% Lite | arxiv.org/html/2407.01489 |
| **SWE-agent (ACI)** | Cửa sổ xem 100 dòng; tìm kiếm tối đa 50 kết quả; sửa bị linter chặn; chỉ giữ đầy đủ 5 kết quả tool gần nhất, cũ hơn gộp còn 1 dòng | cửa sổ 100 dòng 18,0% so với nguyên file 12,7%; lịch sử gộp 18% so với đầy đủ 15% | arxiv.org/html/2405.15793 |
| **mini-swe-agent** | Chỉ bash, khoảng 100 dòng code, lịch sử tuyến tính | >74% Verified | github.com/SWE-agent/mini-swe-agent |
| **AutoCodeRover** | API tìm theo AST: lớp chỉ trả chữ ký, hàm trả thân, đoạn code ±3 dòng; tối đa 10 vòng | 37k token, $0,43, 19% (SWE-agent khi đó: 245k, $2,51, 18%) | arxiv.org/html/2404.05427 |
| **Aider** | Repo map bằng tree-sitter + PageRank trong khoảng 1k token; định dạng sửa search/replace; chế độ architect/editor 2 model | architect+editor 85% so với 79,7% đơn lẻ | aider.chat/docs/repomap.html |
| **OpenHands** | Condenser: giữ các sự kiện đầu và cuối, tóm tắt phần giữa, chỉ chạy khi vượt ngưỡng (giữ được cache) | chi phí mỗi lượt giảm đến 2×, tăng tuyến tính thay vì bậc hai | docs.openhands.dev/sdk/guides/context-condenser |
| **JetBrains "Complexity Trap"** | Che kết quả tool cũ bằng placeholder, giữ suy luận và hành động, giữ 10 lượt gần nhất | **−50% chi phí**, tỉ lệ giải bằng hoặc hơn ở 4/5 cấu hình; tóm tắt bằng LLM làm quỹ đạo dài thêm 13–15% | arxiv.org/html/2508.21433 |
| **Manus** | Tỉ lệ trúng KV-cache là chỉ số số 1; prefix ổn định, append-only, JSON tất định; không thêm/bớt tool giữa chừng; dùng file làm bộ nhớ, **nén phục hồi được** (giữ đường dẫn); tự ghi `todo.md`; giữ lại lỗi | vào:ra khoảng 100:1; cache rẻ hơn 10× | manus.im/blog/Context-Engineering-for-AI-Agents-Lessons-from-Building-Manus |
| **Anthropic** | Lấy dữ liệu đúng lúc cần theo đường dẫn; xóa kết quả tool cũ (context editing); subagent khám phá trả tóm tắt 1–2k token; multi-agent tốn khoảng 15× chat và kém phù hợp với code | context editing −84% token trên eval 100 lượt | anthropic.com/engineering/effective-context-engineering-for-ai-agents ; anthropic.com/engineering/multi-agent-research-system |
| **Cognition** | Mặc định một agent tuyến tính; chia agent làm mất quyết định ngầm; nén lịch sử bằng model riêng khi chạy dài | — | cognition.com/blog/dont-build-multi-agents |
| **MetaGPT / ChatDev** | Role bàn giao **tài liệu có cấu trúc** (SOP), đăng ký nhận theo role; ChatDev chỉ mang *lời giải* qua các pha | ChatDev trên GPT-5: review chiếm 59,4% token vì gửi lại toàn bộ code | arxiv.org/html/2308.00352 ; arxiv.org/html/2601.14470 |
| **"Don't Break the Cache"** | Cache prompt cho agent: chỉ cache system prompt là ổn định nhất; để phần động ở cuối, cố định danh sách tool | −78% đến −81% chi phí (Sonnet 4.5, GPT-5.2) | arxiv.org/html/2601.06007v2 |

Một số điểm trong bảng do agent nghiên cứu ghi "chưa kiểm chứng" (ví dụ thiết kế state machine cũ của Moatless) nên đã được bỏ ra.

## 4. Đề xuất chuyển hướng (xếp theo tác động / công sức)

### A. Prefix ổn định, append-only, có cache (tác động rất lớn, công sức nhỏ đến vừa)

- Không sửa system prompt sau lượt gọi đầu. Thay câu "Prepare to hand off…" và các nhắc nhở theo lượt bằng một tin nhắn
  **nối vào cuối** (tin nhắn user, hoặc tin nhắn system giữa hội thoại nếu dùng API Claude trực tiếp).
- Không dựng lại `messages[1]`. Serialize JSON tất định (`sort_keys`). Danh sách tool cố định suốt một role.
- Thứ tự cố định: tool → system role → **hợp đồng toàn cục của project** (giống nhau cho mọi task, cache được qua nhiều
  task) → task → lịch sử.
- Kiểm tra proxy có truyền `cache_control` và trả `cache_read_input_tokens` không. Nếu không thì cân nhắc gọi API Claude
  trực tiếp qua SDK Anthropic.
- Ước lượng trên dữ liệu RAAC: **−59%** chi phí MAS (Opus 5.5: $89 → $37 cho 2 project), không đổi hành vi agent.

### B. Che kết quả tool cũ nhưng phục hồi được, thay cho compaction hiện tại (tác động lớn, công sức vừa)

- Giữ đầy đủ N=5–10 lượt tool gần nhất. Lượt cũ hơn thay bằng placeholder: `đã đọc src/x.java dòng 1–120, sha=…, xem lại
  bằng read_file`. Giữ nguyên suy luận và hành động của agent.
- Che theo **lô**, mỗi khi vượt ngưỡng, để không làm hỏng cache ở mọi lượt (cách của OpenHands và context editing).
- Luôn giữ "bộ file đang làm" (các file đang sửa) và lỗi gần nhất.
- Sửa ước lượng token thành khoảng 2 ký tự/token, hoặc đếm token thật.
- Bằng chứng: JetBrains −50% với tỉ lệ giải không giảm; SWE-agent 18% so với 15%.

### C. Tool nhỏ và có giới hạn (tác động lớn, công sức vừa)

- `read_file` mặc định cửa sổ khoảng 150 dòng kèm `total_lines`; đọc nguyên file phải yêu cầu rõ ràng.
- Thêm `outline(path)` (chữ ký class, hàm, endpoint qua tree-sitter hoặc regex cho Java/TS/Python) và `repo_map` khoảng
  1–2k token, dùng chung cho mọi role và mọi task. Cập nhật sau mỗi task từ danh sách file đã đổi.
- `search_repo` giới hạn khoảng 50 kết quả và từ chối truy vấn quá rộng.
- **Bộ nhớ đệm file theo lượt chạy:** đọc lại một file không đổi thì trả về "không đổi so với lượt X". Ngay cả khi
  placeholder đã che nội dung, có cửa sổ thì đọc lại cũng rẻ.
- Bằng chứng: AutoCodeRover 37k so với 245k token ở cùng tỉ lệ giải; Agentless thu hẹp theo tầng.

### D. Micro không làm lại việc của Macro (tác động lớn, công sức vừa đến lớn)

- Khi task có `context_slice` và hợp đồng của PM/SA: **bỏ Analyst**, lấy AC từ BA/PM làm `ac_catalog`. Planner chỉ là một
  lượt gọi ngắn, không dùng tool: liệt kê file sẽ sửa, dựa trên repo map và danh sách file dự kiến của SA.
- Giữ Analyst cho task không có spec (chạy MAS trực tiếp từ yêu cầu tự do).
- Tiết kiệm trực tiếp khoảng 3,8M (20% MAS), và các role sau đọc ít hơn vì đã có danh sách file.

### E. Gộp vòng code và test (tác động lớn, công sức lớn, cần đo A/B)

- Chuyển sang **một agent code tuyến tính** (Coder viết code kèm test theo AC, chạy `run_tests` cho tới khi qua). Sau đó là
  một **người kiểm độc lập nhẹ**:
  - Tester hộp đen chỉ nhìn hợp đồng, AC và outline (không đọc thân hàm); viết một số test chấp nhận và chạy toàn bộ suite;
  - Reviewer chỉ đọc diff, hợp đồng và báo cáo test tóm tắt.
- Cognition, mini-swe-agent và Anthropic đều cho thấy với code, một luồng tuyến tính rẻ và ổn định hơn chuỗi nhiều agent.
  Phần "kiểm độc lập" vẫn giữ được ý tưởng nghiên cứu của RAAC (vai trò kiểm định).
- Bàn giao giữa các role bằng tài liệu ngắn (1–2k token) trỏ tới file, không phải transcript.

### F. Định dạng đầu vào (tác động vừa, công sức nhỏ)

- Gửi request dạng markdown hoặc khối có nhãn, không `json.dumps` cả cục. `output_schema` gửi một lần trong system
  (được cache), không lặp mỗi lượt.
- Bỏ `environment.md` khỏi các luồng không dùng tới. Rút gọn prompt Analyst/Tester.
- Thử nghiệm: sản phẩm của Macro cho máy đọc (hợp đồng, AC) viết tiếng Anh hoặc khóa ngắn, còn giao diện hiển thị tiếng Việt.
  Phải đo trước, vì đây là quyết định sản phẩm.

### G. Chọn level và model theo việc (tác động vừa, công sức nhỏ)

- Bỏ ép L3 hàng loạt; cho Controller chọn L1/L2 cho task bootstrap/CRUD. Khi ép level thì không gọi RA.
- RA, Hub, Router dùng model rẻ; giữ model mạnh cho Coder và Reviewer.
- Giảm `max_llm_calls` (Coder 20 → 12, Reviewer 20 → 4) cùng ngân sách theo task.

## 5. Hình dạng đề xuất cho Micro ("RAAC Micro v2")

```text
Orchestration
  ├─ Prefix cache được: system role + tool cố định + HỢP ĐỒNG TOÀN CỤC (cache qua mọi task)
  ├─ Task brief (từ PM): mục tiêu, AC, file dự kiến, bàn giao task trước, repo map 1–2k token
  └─ Lệnh test nạp sẵn
Micro
  1. Plan nhanh (1 lượt gọi, không tool): file sẽ sửa + thứ tự       [thay Analyst + Planner]
  2. Coder (vòng lặp tuyến tính): outline → đọc cửa sổ → sửa → run_tests   [che kết quả cũ, append-only]
  3. Checker độc lập: chạy suite + test chấp nhận hộp đen từ AC        [không đọc thân hàm]
  4. Reviewer: diff + hợp đồng + tóm tắt test (1 lượt gọi)
  5. Lỗi → quay lại bước 2 với báo cáo ngắn (không gửi lại transcript); không đổi patch → dừng
Task Gate
```

## 6. Lộ trình và cách đo

1. **Đo nền (benchmark):** dùng 16 task của GlowUp và todo-app làm bộ chuẩn. Chỉ số: token vào và ra mỗi task, tỉ lệ
   cache, số lần đọc mỗi file, tỉ lệ pass Task Gate, số vòng sửa. Undo về sau PM rồi chạy lại từng task theo cùng thứ tự.
2. **Giai đoạn 1 (vài ngày, ít rủi ro):** A (prefix ổn định và cache, kiểm tra proxy), F (markdown, schema một lần), sửa ước
   lượng token, cửa sổ `read_file`, giới hạn search, bỏ RA khi ép level. Kỳ vọng: −50% đến −60% chi phí.
3. **Giai đoạn 2:** B (che phục hồi được), C (outline, repo map, bộ nhớ đệm file), D (bỏ Analyst khi có spec Macro).
   Kỳ vọng: còn 0,4–0,6M token mỗi task.
4. **Giai đoạn 3 (A/B):** E (agent code tuyến tính + checker hộp đen) so với chain hiện tại trên cùng bộ 16 task. Chỉ chuyển
   khi tỉ lệ pass không giảm.

Mỗi thay đổi đo trên cùng bộ task. Lưu ý: một task chạy lại có thể chênh token rất nhiều, bài "How do AI agents spend your
money?" ghi nhận tới 30×. Nên chạy mỗi cấu hình ít nhất 2 lần cho các task tốn nhất (GlowUp T1, T3, T8; todo-app T6, T8).
