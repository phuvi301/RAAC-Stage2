# Phân tích chuyên sâu các lượt run `latex-webapp` (bản đầu tiên, 14/12)

Bổ sung cho [`token_allocation_report_2026-12-15.md`](token_allocation_report_2026-12-15.md) (báo cáo tổng hợp, so sánh cũ/mới). Tài liệu này chỉ xét **bản đầu tiên** và đi theo **từng run**: run nào tốn, tốn vì sao, lỗi gì, và giải pháp nào (kể cả công cụ bên thứ 3) xử lý được.

**Nguồn:** 27 file `results/chain-*/llm.jsonl` có `workspace.project_dir = latex-webapp`, `result.json` của từng run, `currentProject/latex-webapp/.raac/{pre_executor,ra,orchestration}`.
**Script:** `scripts/analysis/run_breakdown.py` (mới, theo run và theo lượt role), cùng `token_allocation.py` và `read_usefulness.py`.

```
python -I -X utf8 scripts/analysis/run_breakdown.py results latex-webapp currentProject/latex-webapp/.raac/orchestration/state.json > out.json
```

## 1. Tóm tắt

| | Giá trị |
| --- | --- |
| Task / run MAS | 21 task, 27 run (6 run hỏng: 4 của T16, 2 của T20) |
| Kết quả | 21/21 task PASS gate |
| Token prompt MAS | **19,72M** (610 lần gọi), completion 0,58M (2,9%) |
| Macro (clarify, BA, SA, PM) | prompt 0,20M, completion **0,17M** (6 lần gọi) |
| RA `analyze` (chạy sau khi xong project, 07:34–11:50) | prompt 0,42M, completion 0,05M (22 lần gọi) |
| Thời gian chạy MAS thực | 138 phút (LLM chiếm 99 phút) + khoảng **2 giờ chờ chết** sau 2 sự cố provider |
| Trung bình một task PASS | 0,73M prompt (T1 bootstrap 2,07M) |

Năm phát hiện chính:

1. **22,7% token MAS (4,49M) nằm ở 6 run hỏng**, trong đó **một run T16 tốn 3,66M (18,6%)**: Coder lặp 3 vòng vì tiêu chí nghiệm thu cần TeX Live, bubblewrap và Docker, mà máy chạy là Windows. Không có cơ chế nhận ra "môi trường không kiểm chứng được", nên Reviewer cứ yêu cầu sửa cho tới khi người dùng hủy run.
2. **Lỗi provider bị coi là output của model.** Run T20 đầu tiên (`b8394c68`) nhận câu "Rất tiếc, hệ thống vẫn chưa kết nối lại được với OpenAI…" với `completion_tokens = 0`, bị parse như JSON, fail `invalid_output`. Run T20 trước đó (`6771282a`) chết vì 3 lần HTTP 503 trong khoảng 1,5 giây. Hai sự cố để lại 54 + 70 phút không ai chạy tiếp.
3. **Vòng sửa ≥ 2 bắt đầu với context rất lớn:** Coder vòng 2 của T16 khởi đầu 46,6k token, vòng 3 là 65,3k; Coder vòng 2 của T1 là 75,7k. Lý do: vòng mới nhận lại đầy đủ handoff (khoảng 71k ký tự: task, spec, plan, patch, test_report…) thay vì chỉ phần thay đổi.
4. **Đọc file vẫn là phần lớn nhất (31% prompt):** 6,17M token đọc, trong đó **48,6% là file role khác đã đọc** và 12% là file đọc xong không sửa, không nhắc tới.
5. **Gate PASS nhưng bằng chứng mỏng:** `stdout_tail` của gate bị cắt ở 4.000 ký tự nên từ T11 trở đi chỉ còn thấy kết quả frontend; T21 (E2E) viết spec Playwright nhưng **không chạy**, không chạy test backend và có `ac_catalog` rỗng (0/0 AC); T20 PASS với 15 test bị skip.

## 2. Từng run

Token theo nghìn (k). Cột role ghi `token/lần gọi`. Dấu * là run hỏng.

| Task | Giờ (UTC) | Phút | Kết thúc | Vòng | Gọi | Prompt | Analyst | Planner | Coder | Tester | Reviewer | Model |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| T1 | 02:17 | 8,3 | pass | **2** | 40 | **2.068** | 54/3 | 39/2 | **1.251/19** | 638/14 | 86/2 | Claude |
| T2 | 02:26 | 4,4 | pass | 1 | 16 | 422 | 83/4 | 34/2 | 159/5 | 111/4 | 35/1 | Claude |
| T3 | 02:31 | 3,8 | pass | 1 | 16 | 479 | 93/4 | 36/2 | 142/4 | 84/3 | 125/3 | Claude |
| T4 | 02:35 | 2,3 | pass | 1 | 14 | 307 | 88/4 | 33/2 | 62/3 | 66/3 | 57/2 | Claude |
| T5 | 02:37 | 4,8 | pass | 1 | 23 | 865 | 108/4 | 43/2 | 320/8 | 155/4 | 238/5 | Claude |
| T6 | 02:42 | 3,1 | pass | 1 | 23 | 697 | 120/4 | 29/2 | 99/4 | 274/8 | 175/5 | Claude |
| T7 | 02:45 | 2,7 | pass | 1 | 19 | 501 | 102/4 | 57/3 | 132/5 | 102/4 | 109/3 | Claude |
| T8 | 02:48 | 3,3 | pass | 1 | 23 | 762 | 160/5 | 73/3 | 199/6 | 228/6 | 102/3 | Claude |
| T9 | 02:52 | 1,9 | pass | 1 | 17 | 327 | 79/4 | 24/2 | 55/3 | 56/3 | 114/5 | Claude |
| T10 | 02:54 | 3,4 | pass | 1 | 24 | 732 | 158/5 | 53/3 | 187/6 | 142/5 | 192/5 | Claude |
| T11 | 02:58 | 4,1 | pass | 1 | 21 | 686 | 148/5 | 32/2 | 97/4 | 310/7 | 98/3 | Claude |
| T12 | 03:02 | 3,1 | pass | 1 | 19 | 488 | 123/5 | 63/3 | 142/5 | 97/4 | 62/2 | Claude |
| T13 | 03:05 | 4,5 | pass | 1 | 25 | 843 | 99/4 | 32/2 | 238/8 | 276/6 | 199/5 | Claude |
| T14 | 03:10 | 4,4 | pass | **2** | 27 | 901 | 139/5 | 36/2 | 402/10 | 120/5 | 203/5 | Claude |
| T15 | 03:15 | 4,7 | pass | 1 | 22 | 864 | 182/5 | 39/2 | 323/7 | 223/6 | 97/2 | Claude |
| T16* `07a60451` | 03:20 | 3,8 | hủy | 1 | 18 | 608 | 179/5 | 112/4 | 318/8 | 0/1 | – | Claude |
| T16* `7055fcaa` | 03:24 | 0,0 | hủy | 1 | 1 | 0 | – | – | – | 0/1 | – | Claude |
| T16* `5d3d1850` | 03:25 | 0,1 | hủy | 1 | 2 | 20 | – | – | – | 20/2 | – | GPT astra |
| T16* `1d826907` | 03:26 | **22,6** | hủy | **3** | **113** | **3.659** | 46/5 | 50/5 | **2.731/71** | 656/25 | 176/7 | GPT astra |
| T16 | 03:49 | 10,1 | pass | 1 | 23 | 788 | 57/3 | 28/2 | 232/7 | 353/8 | 119/3 | GPT medium |
| T17 | 03:59 | 9,8 | pass | 1 | 26 | 841 | 54/3 | 58/3 | 160/6 | **476/11** | 94/3 | GPT medium |
| T18 | 04:09 | 7,2 | pass | 1 | 22 | 613 | 41/3 | 27/2 | 120/6 | 379/9 | 46/2 | GPT medium |
| T19 | 04:17 | 7,4 | pass | 1 | 23 | 623 | 58/4 | 23/2 | 140/6 | 293/8 | 109/3 | GPT medium |
| T20* `6771282a` | 04:25 | 3,8 | HTTP 503 | 1 | 14 | 189 | 38/3 | 48/3 | 103/8 | – | – | GPT medium |
| T20* `b8394c68` | 05:23 | 7,3 | invalid_output | 0 | 4 | 10 | 10/4 | – | – | – | – | GPT (cd/) |
| T20 | 06:40 | 3,7 | pass | 1 | 23 | 828 | 131/4 | 33/2 | 96/5 | **465/9** | 103/3 | Claude |
| T21 | 06:45 | 3,6 | pass | 1 | 20 | 594 | 152/5 | 94/4 | 136/5 | 117/4 | 95/2 | Claude |

"Claude" = Analyst/Planner `cc/claude-opus-5-5`, các role khác `cc/claude-sonnet-5-5`. "GPT astra/medium" = `cx/gpt-6.3-astra[-medium]` cho cả 5 role.

**Đọc bảng:**
- T1–T15 chạy đều, 2–5 phút mỗi task, 0,3–0,9M token. T1 tốn gấp 3 vì bootstrap (`npm install`, `rebuild`, build) và có vòng 2.
- Đoạn **03:20–03:49 là chỗ mất nhiều nhất**: 4 lần thử T16 (4,29M) trước khi run thứ 5 pass.
- Đoạn GPT medium (T16–T19) chậm hơn rõ (7–10 phút mỗi task) và **Tester chiếm 45–57% token của run** (T17: 476k, 11 lần gọi). Tester GPT đọc nhiều file hơn (T16 Tester: 31 lần `read_file`, 13 `run_command`). Các task này khó hơn (sandbox, PDF, SyncTeX), nên chưa kết luận được do model hay do task.
- Đoạn 04:29–06:40 gần như trống vì 2 sự cố provider.

### 2.1 Run tốn nhất: T16 `1d826907` (3,66M, 18,6% toàn bộ)

| Lượt | Lần gọi | Token | Prompt đầu → cuối | Kết quả |
| --- | --- | --- | --- | --- |
| Analyst | 5 | 46k | → 11,8k | |
| Planner | 5 | 50k | → 11,7k | |
| Coder vòng 1 | **34** | 739k | 9,0k → 29,9k | 27 `read_file`, 5 `replace_text`. Tự báo "Implementation and verification remain incomplete" |
| Tester vòng 1 | 18 | 490k | 8,7k → 59,2k | `failure_scope=product`: thư mục output latexmk không khớp |
| Coder vòng 2 | 26 | **1.319k** | **46,6k** → 56,9k | Sửa lỗi; tự báo blocker: "latexmk unavailable on the Windows host", Docker timeout |
| Tester vòng 2 | 7 | 166k | | `failure_scope=none`, 124 pass, **14 skip** (TeX thật) |
| Reviewer vòng 2 | 7 | 176k | | `request_changes`: 14 test TeX thật bị skip, Docker chưa chạy |
| Coder vòng 3 | 11 | 673k | **65,3k** → ? | 8 `run_command` (thử Docker), bị hủy |

**Nguyên nhân gốc:** task yêu cầu kiểm chứng trong môi trường (TeX Live, bubblewrap, Docker) mà host Windows không có. Coder đã ghi rõ blocker ở vòng 2, nhưng Reviewer vẫn `request_changes`, nên vòng 3 chỉ là Coder thử cài/chạy Docker với context 65k mỗi lần gọi. Run thứ 5 (`64caff13`) pass vì Tester dựng được stage Docker và chạy 17 test TeX thật. Tức là **cách kiểm chứng đúng có tồn tại, nhưng không ai chỉ ra từ đầu**.

### 2.2 Hai sự cố provider của T20

| Run | Chuyện gì xảy ra | Vì sao harness không cứu |
| --- | --- | --- |
| `6771282a` | Coder lượt 6 nhận HTTP 503 ba lần liên tiếp (1,5 s, 15 ms, 15 ms) | `max_retries: 2`, `backoff_seconds: 0.5`, nên cả 3 lần thử nằm trong khoảng 2 giây. Một sự cố router thường kéo dài vài phút |
| `b8394c68` | Analyst lượt 2 và 3 nhận câu tiếng Việt "Rất tiếc, hệ thống vẫn chưa kết nối lại được với OpenAI…", `completion_tokens: 0`, `prompt_tokens: 2000` (số giả), mỗi lần chờ 140–170 s | `is_transient_upstream_banner` trong `src/raac/llm/streaming.py` chỉ bắt banner bắt đầu bằng `[Error]`. Câu này không có tiền tố đó nên bị coi là output thật, rồi fail `invalid_output` |

Sau mỗi sự cố, orchestration dừng hẳn; người dùng phải chạy lại thủ công (chờ 54 và 70 phút).

## 3. Token đi đâu (bản 14/12)

### 3.1 Theo phần của request (% của 19,72M)

| Phần | Token | % | Ghi chú |
| --- | --- | --- | --- |
| `read_file` file repo | 4,60M | 23,3% | |
| `read_file` context file (`global_contract.json`) | 1,56M | 7,9% | Analyst 24% token của chính nó |
| Artifact `task` | 2,09M | 10,6% | `context_slice` chiếm 85–92% mỗi task trong `tasks.json` |
| Artifact `spec` | 1,70M | 8,6% | Đã chiếu theo role ngày 15/12 (S1/S2) |
| `run_tests` | 1,11M | 5,6% | Tester 18% token của nó. Đã gọn ngày 15/12 (T1) |
| system + tool schema | 1,95M | 9,9% | Cố định, cache được |
| Tham số `edit_file` Coder tự viết | 1,06M | 5,4% | Là công việc thật |
| `plan`, `test_report`, `patch` | 2,19M | 11,1% | Reviewer: `test_report` 27% + `patch` 23% |
| Tin nhắn harness chèn giữa | 0,68M | 3,4% | 77 lần "Prepare to hand off", 11 lần "calls left". Đã bỏ ngày 15/12 |

### 3.2 Theo lượt role

| Role | Số lượt | Lần gọi trung vị / p90 / max | Prompt lần đầu (trung vị) | Prompt lần cuối (trung vị) | Tăng mỗi lần gọi | Tổng |
| --- | --- | --- | --- | --- | --- | --- |
| Coder | 28 | 6 / 11 / **34** | 16,9k | 39,4k | 4,6k | **7,84M (40%)** |
| Tester | 28 | 4,5 / 9 / 18 | 16,5k | 41,5k | 6,6k | 5,64M (29%) |
| Reviewer | 24 | 3 / 5 / 7 | **32,9k** | 39,3k | 1,2k | 2,63M (13%) |
| Analyst | 25 | 4 / 5 / 5 | 9,5k | 32,9k | **8,3k** | 2,50M (13%) |
| Planner | 24 | 2 / 3 / 5 | 12,7k | 21,2k | 7,6k | 1,10M (6%) |

- **Analyst tăng nhanh nhất mỗi lần gọi (8,3k):** đọc nhiều file song song trong một lượt (T13: 6 file trong lượt 1) và đọc `global_contract.json`.
- **Reviewer khởi đầu đã 33k** vì nhận `patch` + `test_report` nguyên vẹn.
- Chi phí một lượt role xấp xỉ `số lần gọi × (prompt đầu + tăng/2 × số lần gọi)`, nên **cắt số lần gọi của Coder/Tester lợi hơn cắt kích thước artifact**.

### 3.3 Cache

| Model | Lần gọi | Prompt | Cache báo về RAAC |
| --- | --- | --- | --- |
| `cc/claude-sonnet-5-5` | 266 | 9,91M | không báo (`null`) |
| `cc/claude-opus-5-5` | 123 | 3,06M | không báo |
| `cx/gpt-6.3-astra` | 113 | 3,68M | **85%** |
| `cx/gpt-6.3-astra-medium` | 105 | 3,05M | 64% |

Với Claude, sổ usage của 9router cho thấy cache có chạy (Sonnet khoảng 80%, Opus khoảng 51%; xem báo cáo 15/12 mục 6.1), nhưng RAAC không tự đo được.

### 3.4 Macro tốn ít nhưng output dài

Macro chỉ 0,37M token tổng, nhưng **completion chiếm 46%** (BA 47k, SA 56k, PM 54k token output, mỗi bước một lần gọi). Một lần gọi output 50k+ token là điểm dễ hỏng nhất khi router chập chờn (mất cả bước nếu đứt giữa chừng). Còn `tasks.json` 553k ký tự, trong đó `context_slice` chiếm 85–92% mỗi task, rồi được gửi lại qua artifact `task` ở mọi lần gọi MAS.

## 4. Thiếu sót (ngoài token)

| # | Thiếu sót | Bằng chứng | Mức |
| --- | --- | --- | --- |
| D1 | Không có trạng thái "không kiểm chứng được trong môi trường này"; Reviewer lặp `request_changes` | T16 `1d826907`, 3 vòng, 3,66M, người dùng phải hủy | Cao |
| D2 | Banner lỗi provider không có `[Error]` bị coi là output model | T20 `b8394c68` | Cao |
| D3 | Retry HTTP 503 quá ngắn (0,5 s × 2ⁿ, 2 lần) | T20 `6771282a` | Cao |
| D4 | Orchestration dừng hẳn khi một run hỏng, không tự chạy lại sau khi provider hồi | 54 + 70 phút trống | Vừa |
| D5 | Vòng sửa gửi lại toàn bộ handoff, không gửi phần chênh | Coder vòng 2/3 khởi đầu 46–76k | Vừa |
| D6 | Coder dùng `run_command` với `python -c` / `node -e` để sửa file thay vì `edit_file`/`replace_text` | T12 (3 lần), T16 | Vừa: bỏ qua kiểm tra conflict của tool sửa file |
| D7 | Gọi tool sai tham số: `command` là chuỗi thay vì mảng, `"cmd"`, `"npm"` không đối số | T6, T7, T13, T15, T16, T20 (6 lần `Invalid tool arguments` với `run_command`, thêm 3 lần với `list_files`) | Thấp |
| D8 | Reviewer gọi tool tên `json` (không tồn tại) thay vì trả output | T3, T9, T11, T13 | Thấp: tốn một lượt mỗi lần |
| D9 | `stdout_tail` của gate cắt 4.000 ký tự, mất phần backend | `state.json` từ T11 | Vừa: bằng chứng nghiệm thu không đủ |
| D10 | Task tích hợp T21 không có AC (`ac_catalog` rỗng), E2E Playwright không chạy, test backend không chạy, vẫn PASS | `result.json` T21 | Vừa |
| D11 | Phần lớn comment của Reviewer là "ASSUMPTION: Followed…" mức minor | T16: 5/6 comment, T21: 3/5 | Thấp: nhiễu output |
| D12 | Log phình: `provenance.registry_snapshot` (khoảng 6 KB) lặp ở nhiều event; run 4 phút có `llm.jsonl` 5,6 MB; `results/` 6,3 GB | `llm.jsonl` | Thấp, nhưng làm phân tích chậm |
| D13 | Đổi model giữa chừng project (Claude → GPT astra → GPT medium → Claude) | Bảng mục 2 | Làm số liệu so sánh khó; cache bị reset |

D1–D4 gây ra gần như toàn bộ 4,49M token của các run hỏng và khoảng 2 giờ trống.

## 5. Giải pháp

Ký hiệu: **Đã làm** = đã có trong code sau 15/12 (xem báo cáo 15/12 và checklist). Ước lượng tính trên số liệu 14/12, chưa đo lại.

### 5.1 Trong RAAC (không cần bên thứ 3)

| # | Giải pháp | Xử lý | Ước lượng trên bản 14/12 | Công sức |
| --- | --- | --- | --- | --- |
| G1 | **Kết quả `environment_blocked`:** Tester/Reviewer được trả verdict này khi phần chưa kiểm chứng chỉ do môi trường (tool/OS/Docker không có). Harness dừng vòng sửa và chuyển gate cho người hoặc cho bước kiểm chứng bằng Docker | D1 | −3,0 đến −3,6M (phần lớn run `1d826907`) | Vừa |
| G2 | PM ghi `verification_scope.environment` (vd. `docker`, `texlive`) trong `tasks.json`; Tester nhận sẵn lệnh dựng môi trường (như run T16 thứ 5 đã tự tìm ra) | D1 | Tránh được cả 4 lần thử T16 | Nhỏ đến vừa |
| G3 | Bắt banner lỗi provider theo **dấu hiệu chứ không theo câu chữ**: `completion_tokens == 0`, không có tool call, `finish_reason=stop`, nội dung ngắn → coi là lỗi tạm thời, retry theo `invalid_stream_*` | D2 | Tránh run `b8394c68` + 70 phút | Nhỏ |
| G4 | Retry 429/502/503/529 với backoff dài hơn (vd. 5 s, 15 s, 45 s) và tôn trọng `Retry-After` | D3 | Tránh run `6771282a` + 54 phút | Nhỏ |
| G5 | Orchestration: run hỏng vì lỗi provider thì tự resume từ checkpoint sau một khoảng chờ, thay vì dừng toàn bộ | D4 | Thời gian | Vừa |
| G6 | **Handoff chênh cho vòng ≥ 2:** Coder vòng mới nhận `failing_tests`/`blocking_issues`, `git diff --stat` và các hunk liên quan, không gửi lại toàn bộ `spec`/`plan`/`test_report` | D5 | −0,5 đến −1,0M (vòng 2–3 của T1, T14, T16) | Vừa |
| G7 | Prompt Tester/Reviewer: dựa vào `patch`, chỉ đọc file khi cần phần ngoài patch; Coder: đọc theo khoảng dòng khi không định sửa | Đọc lặp 3,0M, đọc thừa 0,74M | −0,8 đến −1,5M | Nhỏ |
| G8 | Tool `run_command`: chấp nhận chuỗi (tự tách bằng `shlex`) thay vì báo lỗi; prompt Coder cấm sửa file qua `python -c`/`node -e` | D6, D7 | Nhỏ, nhưng giữ được kiểm tra conflict | Nhỏ |
| G9 | Gate lưu toàn bộ stdout ra file trong `.raac/`, trong state chỉ giữ tóm tắt số test theo từng bước (backend, frontend) | D9 | Bằng chứng | Nhỏ |
| G10 | Validator `tasks.json`: task `integration` phải có AC; E2E chưa chạy thì gate ghi `partial`, không ghi `PASS` | D10 | Chất lượng | Nhỏ |
| G11 | Ghi `provenance` một lần ở `run_started`; event khác chỉ ghi hash | D12 | Log nhỏ khoảng 30–50% | Nhỏ |
| — | **Đã làm:** chiếu `spec` (S1/S2), `run_tests` gọn (T1), bỏ nudge harness | | Bản 15/12: `spec` −82%, `run_tests` −90% | |

### 5.2 Bên thứ 3 có thể tích hợp và tùy biến

Xếp theo mức khớp với vấn đề đo được. Giấy phép cần kiểm tra lại file LICENSE ở repo gốc trước khi dùng.

| Công cụ | Làm gì | Gắn vào RAAC thế nào | Giải quyết | Lưu ý |
| --- | --- | --- | --- | --- |
| **[Serena](https://github.com/oraios/serena)** (oraios) | Tool theo symbol qua LSP: `get_symbols_overview`, `find_symbol`, `find_referencing_symbols`, sửa theo symbol | Chạy như MCP server (checklist đã cho phép adapter MCP tối thiểu khi cần tool ngoài) hoặc gọi thư viện Python `serena-agent`; cho Analyst/Coder/Tester thêm `outline(path)` và `find_symbol` | `read_file` 31%: đọc nguyên file chỉ để xem vài hàm | Các nguồn ghi giấy phép khác nhau: MIT ở một số mirror, PyPI ghi GPL-3.0-or-later. Cần language server cho TS (đã có Node) |
| **[ast-grep MCP](https://github.com/ast-grep/ast-grep-mcp)** | Tìm theo cấu trúc AST (`find_code`, rule YAML) | Thay hoặc bổ sung `search_repo`: trả về đúng node khớp thay vì cả dòng grep | `search_repo` + đọc file để định vị | Dự án ghi là "experimental"; cần CLI `ast-grep` |
| **Repo map kiểu Aider** ([cách làm](https://aider.chat/2023/10/22/repomap.html); bản tách: [RepoMapper](https://github.com/Cryect/RepoMapper), [pyrepomap](https://pypi.org/project/pyrepomap/)) | tree-sitter + PageRank → bản đồ chữ ký hàm/lớp khoảng 1k token, xếp theo file đang liên quan | Sinh một lần sau mỗi task (sau gate), đưa vào context file thay cho danh sách file; Analyst đọc map trước khi đọc file | Analyst +8,3k mỗi lần gọi; Tester đọc lại code Coder vừa viết | Aider không phát hành bản tách chính thức; bản tách mức độ bảo trì chưa rõ. Có thể tự viết bằng `tree-sitter` + `grep-ast` (khoảng 200 dòng) |
| **[RTK](https://github.com/rtk-ai/rtk)** (Rust Token Killer) | Lọc output lệnh (bỏ progress bar, dòng pass), lệnh fail thì lưu nguyên output ra file và trả đường dẫn | Bọc `run_command` (`npm install`, `tsc`, `docker build`) bằng `rtk <cmd>`, hoặc chép bộ lọc của nó cho các lệnh hay gặp | `run_command` 2,3%, phần còn lại của `run_tests` | Tự báo giảm 60–90%; một bài thử độc lập thấy output ngắn có cấu trúc không giảm. Cần kiểm tra chạy được trên Windows |
| **[LiteLLM](https://docs.litellm.ai/docs/router/learn/reliability) proxy** | Retry, fallback sang model khác, cooldown deployment lỗi, đọc `Retry-After`; trả `cache_read_input_tokens` | Đặt trước 9router (hoặc thay 9router) ở `base_url`; cấu hình fallback Claude ↔ GPT theo role | D2, D3, D4 và đo được cache Claude | Fallback sang provider khác thì mất cache. Một issue ghi nhận giá cache-read có lúc bị tính sai |
| **[Langfuse](https://langfuse.com/docs)** (self-host, MIT) | Trace từng lần gọi LLM và tool, token, chi phí, theo phiên | RAAC dùng LLM client riêng nên phải tự gắn (SDK `@observe` hoặc OpenTelemetry), mỗi `agent_call_id` là một span | Thay các script phân tích rời rạc; thấy ngay run nào đang lặp | Tích hợp LangChain callback không dùng được trực tiếp vì client riêng. Chưa xác nhận có tổng theo node LangGraph |
| **Anthropic context editing** (`clear_tool_uses`) | Server tự xóa kết quả tool cũ khi input vượt ngưỡng | Chỉ dùng được khi gọi thẳng API Anthropic, không qua 9router | Coder/Tester lượt dài | Xóa làm mất cache; RAAC đã thử che (T3) và gỡ ngày 15/12 |
| **[LLMLingua-2](https://www.microsoft.com/en-us/research/project/llmlingua/)** | Nén prompt văn xuôi 2–5× bằng mô hình nhỏ | Chỉ nén phần văn xuôi trong `context_slice` / ghi chú `spec` | Artifact `task` 10,6% | Không có số liệu cho JSON; nén code làm giảm chất lượng rõ ở tỉ lệ cao. Ưu tiên thấp |

**Gợi ý chọn:** nếu chỉ làm một thứ bên ngoài, chọn **LiteLLM** (giải quyết D2–D4, vốn gây gần 0,2M token hỏng và 2 giờ trống, và cho số cache Claude). Nếu làm hai, thêm **repo map hoặc Serena** để cắt phần đọc file, vốn là khoản lớn nhất còn lại.

## 6. Thứ tự đề xuất

| # | Việc | Lý do ưu tiên |
| --- | --- | --- |
| 1 | G3 + G4 (bắt lỗi provider theo dấu hiệu, backoff dài) | Nhỏ, sửa trong `src/raac/llm/`, chặn được 2 run hỏng |
| 2 | G1 + G2 (`environment_blocked`, môi trường kiểm chứng trong `tasks.json`) | Khoản tốn nhất: 18,6% token |
| 3 | G6 (handoff chênh cho vòng ≥ 2) | Vòng sửa khởi đầu 46–76k |
| 4 | G7 + repo map/Serena | Đọc file 31% |
| 5 | G9 + G10 (bằng chứng gate, AC cho task tích hợp) | Chất lượng nghiệm thu |
| 6 | LiteLLM hoặc Langfuse | Độ tin cậy và đo lường lâu dài |

Sau mỗi bước, chạy lại 3 script trên cùng yêu cầu LaTeX và so với bảng mục 2–3. Giữ cố định model cho cả project (D13) để số liệu so sánh được.

## 7. Thử nghiệm `outline` / `read_symbol` / repo map (16/12)

Đã làm theo hướng "repo map/Serena" ở mục 5.2, nhưng tự viết trong RAAC bằng tree-sitter thay vì chạy Serena.

**Đã thêm:**
- `src/raac/harness/layer3_execution/tools/code_outline.py`:
  - TS/TSX/JS dùng tree-sitter; Python dùng `ast`.
  - Lấy ra hàm, class và method, interface/type/enum, const có giá trị là hàm, khối `describe`/`it`, kèm khoảng dòng và chữ ký.
  - Repo map kiểu Aider: cạnh là import cùng tham chiếu tới symbol export, xếp hạng bằng PageRank ưu tiên `target_paths`, cắt ở 6.000 ký tự.
- Hai tool chỉ đọc cho cả 5 role lõi:
  - `outline(path)`: symbol và khoảng dòng, không có thân;
  - `read_symbol(path, symbol)`: chỉ thân một symbol; không khớp thì trả danh sách ứng viên.
- Orchestration ghi `.raac/context/<task>/repo_map.txt` lúc task bắt đầu và đưa vào `context_files.repo_map`. Task bootstrap chưa có file nguồn thì bỏ qua.
- Hướng dẫn dùng tool trong system prompt chung (`prompt_hydrator`): với file không định sửa thì `outline` trước, rồi `read_symbol` hoặc đọc theo khoảng dòng. Prompt Analyst/Planner/Reviewer nhắc tên tool mới. Prompt Coder/Tester không đổi vì đã sát giới hạn 2.200 ký tự. Đây là hướng dẫn trong prompt, không phải ràng buộc phía harness.
- Khai báo tool của Coder tăng từ 4.167 lên 4.980 ký tự ở mọi lần gọi. Phần này cố định nên cache được.
- Dependency: `tree-sitter`, `tree-sitter-typescript`, `tree-sitter-javascript`.

**Đo offline trên log 14/12** (`scripts/analysis/outline_savings.py`):
- Phát lại mọi lần `read_file` đọc nguyên file TS/JS/Python, dùng đúng nội dung file lúc đọc trong log.
- Chi phí mỗi lần đọc = token × số lần gọi sau đó của cùng lượt role phải mang theo nó.
- Chỉ thay những file mà chính lượt đó không sửa.

| | Lần đọc | Token mang theo |
| --- | --- | --- |
| Đọc nguyên file TS/JS/Python | 574 | 3,13M |
| Trong đó lượt đọc tự sửa file đó (phải đọc đủ) | 73 | 0,80M |
| **Thay được** | 501 | **2,33M** |
| Nếu thay bằng `outline` | | 0,41M (**−1,92M**, giới hạn trên) |
| Nếu thay bằng `outline` + 1 `read_symbol` cỡ trung vị | | 1,12M (**−1,21M, khoảng 6% tổng**) |
| Chỉ tính lần đọc "không dùng" (giới hạn dưới) | 101 | 0,39M → 0,08M (−0,31M) |

Theo role, kịch bản outline + 1 symbol giảm: Tester 1,02M → 0,45M, Analyst 0,77M → 0,39M, Coder 0,35M → 0,19M.

`outline` có kích thước bằng 5–18% file gốc. Ví dụ `compileService.ts`: 13,0k ký tự → 2,4k.

**Chưa biết:**
- Model có thực sự dùng tool mới hay vẫn đọc nguyên file.
- Repo map tốn khoảng 2k token mỗi lần đọc. Nếu Analyst và Planner đều đọc thì khoảng 16k mỗi task; lợi ích (ít `list_files`/`search_repo`/đọc dò hơn) chỉ đo được khi chạy thật.

Cần chạy lại cùng yêu cầu LaTeX, rồi so bằng `read_usefulness.py` và `run_breakdown.py`.

### 7.1 Thêm Java (16/12, sau run jira-app)

Run jira-app đầu tiên dùng bản trên với backend Spring Boot. Analyst gọi `outline` 4 lần trên file `.java` và cả 4 đều bị từ chối (`OutlineUnavailable`), nên mất thêm lượt gọi mà không lợi gì. Đã thêm Java bằng `tree-sitter-java`:

- Symbol: class/interface/enum/record/annotation (kể cả lồng nhau), method, constructor, field. Enum ghi luôn các hằng (`enum Mode { STRICT, LAX }`).
- Getter/setter/`is…` ngắn (≤ 4 dòng) gộp thành một dòng `accessors (short get/set/is): …`; vẫn đọc được từng cái bằng `read_symbol`.
- Repo map: import `com.acme.X` được nối về file theo đường dẫn sau `/java/`; import `pkg.*` nối tới mọi file của package đó; static import và lớp lồng nối về file ngoài. Field và accessor không vào map.

Trên backend jira-app (51 file, 120k ký tự), outline bằng 25% file gốc. Trong 2 run đầu, 56 lần đọc nguyên file `.java` (114k ký tự) sẽ còn 30k ký tự nếu chỉ dùng outline.

## 8. Giới hạn

- Token mỗi phần được chia theo tỉ lệ ký tự trong request, nên lệch theo ngôn ngữ.
- Các ước lượng tiết kiệm là giới hạn trên, tính từ số liệu một project; chưa chạy lại.
- So sánh Claude và GPT ở mục 2 không công bằng vì khác task.
- RA `analyze` (22 lần gọi sau 07:34) không thuộc luồng build và không được phân tích ở đây.
