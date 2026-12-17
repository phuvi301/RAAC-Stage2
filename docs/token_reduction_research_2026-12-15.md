# Giảm token cho MAS: đối chiếu số liệu 2026-12-15 với các project và nghiên cứu

Bổ sung cho [`token_review_2026-12.md`](token_review_2026-12.md) (02/12) và [`ContextManager.md`](ContextManager.md). Tài liệu này chỉ xét những dòng lớn trong bảng phân tích token mới (3 ảnh Tuấn gửi ngày 15/12). Những gì đã làm (offload `global_contract`, cắt `artifacts.task`, T4 tóm tắt) không nhắc lại.

## 0. Đọc số liệu cho đúng

| Nhóm | Token | % tổng context |
| --- | --- | --- |
| Kết quả tool | 8,41M | 41,3% |
| Đầu vào task (`messages[1]`) | 7,55M, trong đó `artifacts` 6,49M | 37,1% |
| Còn lại (system, schema tool, lượt assistant) | khoảng 4,4M | khoảng 21,6% |
| **Tổng** | **khoảng 20,4M** | |

Đây là **tổng theo từng request**: một token nằm trong `messages[1]` bị tính lại ở mỗi lượt gọi của role đó. Vì vậy:

1. **Một token artifact tốn bằng (kích thước) × (số lượt của role nhận nó).** Coder có nhiều lượt nhất (trung bình 9,7, tối đa 20 trở lên ở đợt đo trước), nên mọi thứ gửi cho Coder bị nhân lên nhiều nhất. Cắt một trường khỏi request của Coder lợi hơn nhiều so với cắt cùng trường đó khỏi Reviewer (1,9 lượt).
2. **Tiền thật phụ thuộc cache.** Phần lặp lại mà trúng prompt cache chỉ tốn khoảng 10% giá input. Trước khi tối ưu cần biết tỉ lệ `cached_tokens / prompt_tokens` của chính bộ run này: nếu đi qua proxy không cache thì cả 20,4M đều bị tính đủ giá, và cache là đòn bẩy lớn nhất (mục 3.1).
3. **Kết quả tool cũng bị nhân.** Một lần `read_file` 1,2k token ở lượt 3 của Coder sẽ được gửi lại ở các lượt 4, 5, …, 20. Đọc lặp và đọc sớm đều tốn theo cấp số cộng.

## 1. Artifact trong đầu vào task (6,49M)

### 1.1 `spec` (1,61M): chiếu theo role, đây là đòn bẩy rõ nhất

Hiện `prepare_role_request` gửi **nguyên `spec`** cho Planner, Coder, Tester và Reviewer ở mọi lượt. Bên trong `spec`:

| Trường | Token | Ai thực sự cần |
| --- | --- | --- |
| `code_context` (58%) | 935k | Planner (để chọn file). Coder nhận `plan` đã có file nên không cần; Tester và Reviewer cũng không |
| `assumptions` (28%) | 445k | Coder và Tester cần các giả định `affects_behavior=true` (đó là oracle cho test). Giả định không ảnh hưởng hành vi chỉ cần trong kết quả cuối |
| `conflicts` (14%) | 221k | Planner. Sau khi đã có plan thì không role nào dùng |
| `acceptance_criteria`, `constraints` | 9k | Mọi role |

**Đề xuất S1: chiếu `spec` theo role** (giống cách đã làm cho `plan` của Tester/Reviewer):
- Planner nhận đủ.
- Coder và Tester nhận `acceptance_criteria`, `constraints`, `assumptions` có `affects_behavior`.
- Reviewer nhận thêm toàn bộ `assumptions` (để đối chiếu) nhưng không nhận `code_context` hay `conflicts`.

**Đề xuất S2: giới hạn ở schema.** Thêm `max_length` cho `CodeAnchor.note` và giới hạn số phần tử của `code_context`, `assumptions`, `conflicts`. Prompt Analyst yêu cầu `note` là một dòng ngắn trỏ tới file/symbol, không chép code hay diễn giải dài. Nghiên cứu AgentPrune/"Cut the Crap" gọi đây là *communication redundancy*: thông tin role sau không dùng mà vẫn được chuyển tiếp. Cắt phần này giảm 28–73% token mà không giảm kết quả.

Ước lượng: S1 + S2 bỏ được khoảng 0,8–1,1M (4–5% tổng), chủ yếu nhờ không gửi `code_context` cho Coder.

### 1.2 `task` (1,97M)

Đã cắt ngày 11/12 (T8 dental: 11,8k → 9,0k ký tự). Còn hai hướng:
- **T1:** Gửi `verification_scope`, `requirements` dạng văn xuôi và `handoff` của task trước chỉ cho role cần (Tester/Reviewer cần `verification_scope`; Coder cần `handoff` của task trước, Reviewer không cần).
- **T2:** Không cache chéo role được, vì system prompt mỗi role khác nhau và đứng trước task. Muốn cache `task` qua 5 role phải đưa task lên trước phần riêng của role. Cách này đổi cấu trúc prompt nên chỉ nên thử khi đã đo được cache.

### 1.3 `plan` (819k), `test_report` (714k), `patch` (612k), `coder_evidence` (211k)

- **P1:** Ở vòng sửa (round ≥ 2), Coder vẫn nhận nguyên plan. Có thể gửi plan một lần rồi chỉ gửi các bước liên quan tới test hoặc review bị fail.
- **R1 (`test_report`):** Coder chỉ cần danh sách test fail, thông báo lỗi và vị trí; Reviewer chỉ cần số liệu và AC đã phủ. `raw_stdout` và phần log dài ghi ra file `.raac/` rồi trỏ đường dẫn, giống cách Cursor *dynamic context discovery* biến output dài thành file để agent tự `tail`/`grep` khi cần (giảm 46,9% token ở A/B nội bộ của họ).
- **R2 (`patch`):** Tester và Coder đã được thay bằng danh sách file khi patch > 2.000 ký tự. Reviewer vẫn nhận **nguyên diff ở mọi lượt**. Có thể gửi `git diff --stat` kèm diff các file trong `target_paths`, còn file khác (lockfile, file sinh tự động) chỉ để tên.
- **R3 (`coder_evidence`):** Giới hạn mỗi bằng chứng chỉ giữ lệnh, exit code và vài dòng cuối.

## 2. Kết quả tool (8,41M)

### 2.1 `read_file` (6,12M, 5.129 lần, trung bình 1,2k): đọc lặp và đọc thừa

Đợt đo 02/12 cho thấy trung bình mỗi file bị đọc 4,3 lần, trong đó 54% là **chính role đó đọc lại**. Ngày 07/12 đã bỏ masking vì masking làm Coder phải đọc lại file đã bị che.

| Kỹ thuật | Ai đã làm | Áp vào RAAC |
| --- | --- | --- |
| **F1. Chặn đọc lại file không đổi** | Claude Code (từ v2.1.86): đọc lại file không đổi chỉ trả về câu ngắn "file unchanged since your last Read", trỏ về kết quả cũ. Sau đó họ gỡ bỏ vì lỗi khi hội thoại bị revert hoặc file đổi từ bên ngoài. Các hook cộng đồng (read-once) cũng làm điều này: sửa 3 dòng trong file 200 dòng chỉ tốn khoảng 30 token thay vì khoảng 2.000 | Trong **một lần chạy role**, nếu `(path, sha256, khoảng dòng)` trùng lần đọc trước **và kết quả đó vẫn còn trong lịch sử** (chưa bị T4 tóm tắt) thì trả `{"unchanged_since_call": "<id>"}`. Kiểm sha thật thay vì mtime để tránh lỗi stale như Claude Code. Đây là quy tắc trong tool, không phải nhắc nhở runtime |
| **F2. Đọc theo cửa sổ và outline trước** | SWE-agent: cửa sổ 100 dòng. Claude Code: `offset`/`limit`. Serena: `get_symbols_overview` khoảng 200–500 token so với 5k+ khi đọc nguyên file (số liệu ước lượng, không phải benchmark). Aider: repo map tree-sitter khoảng 1k token. AutoCodeRover: 37k so với 245k token cùng tỉ lệ giải | Thêm tool `outline(path)` trả chữ ký class, hàm, endpoint; `read_file` không có khoảng dòng thì trả tối đa khoảng 200 dòng kèm `total_lines` |
| **F3. Bàn giao "đã đọc gì" giữa role** | MetaGPT: bàn giao tài liệu có cấu trúc | Coder bàn giao `files_inspected` (đường dẫn và 1 dòng mô tả) để Tester/Reviewer không phải dò lại cây thư mục |

Ước lượng: nếu một nửa số lần đọc lại là file không đổi, F1 bỏ được khoảng 1,5M (7%). F2 làm nhỏ mỗi lần đọc. Hai kỹ thuật cộng dồn được.

### 2.2 `run_tests` (1,17M, 136 lần, **trung bình 8,6k mỗi lần**)

Mỗi lần chạy test nặng gấp 7 lần một lần đọc file, và bị gửi lại ở mọi lượt sau. Ngày 04/12 đã nén một phần nhưng vẫn quá lớn.

| Kỹ thuật | Ai đã làm |
| --- | --- |
| Lọc output lệnh: bỏ thanh tiến trình, log build, dòng pass; chỉ giữ tóm tắt và lỗi. **Lệnh fail thì lưu nguyên output vào file** để agent đọc mà không phải chạy lại | RTK (Rust Token Killer): proxy CLI cho Claude Code/Cursor/Codex, báo giảm 60–90% output lệnh phổ biến |
| Cắt đầu + cuối khi output dài: giữ nửa đầu và nửa cuối để lỗi ở cuối không bị mất | Codex CLI: giới hạn 10KB/256 dòng, chia head/tail (PR #6476), có `tool_output_token_limit` |
| Output dài thành file, agent tự `grep`/`tail` | Cursor dynamic context discovery |

**Đề xuất T1:**
- `run_tests` trả về số liệu (`tests_run`/`failed`/`skipped`) kèm tối đa N test fail. Mỗi test fail gồm tên, thông báo và vài dòng stack thuộc code của project; bỏ frame của framework.
- Toàn bộ log ghi ra `.raac/runs/<run>/test-<n>.log` và trả về đường dẫn.
- Mục tiêu khoảng 1,5k token mỗi lần thay vì 8,6k, tức bỏ được khoảng 0,9M (4%).
- Vẫn giữ `raw_stdout` + `stdout_counts` (thiết kế không đoán regex) cho phần đếm.

### 2.3 `run_command` (455k), `search_repo` (375k)

- Áp cùng bộ lọc RTK-style và cắt đầu + cuối cho `run_command`.
- `search_repo`: tối đa khoảng 50 kết quả và một dòng mỗi kết quả. Truy vấn quá rộng thì trả số lượng và yêu cầu thu hẹp, giống SWE-agent.

## 3. Đòn bẩy chung (không gắn với một dòng)

### 3.1 Cache trước, cắt sau

- Manus coi tỉ lệ trúng KV-cache là chỉ số số 1.
- "Don't Break the Cache" đo được giảm 41–81% chi phí chỉ nhờ giữ prefix ổn định.
- RAAC đã có nhánh gọi thẳng API Claude với breakpoint (02/12), đạt 87% cache ở một run.
- **Việc đầu tiên:** tính tỉ lệ cache của bộ run trong ảnh. Nếu thấp thì mọi tối ưu ở mục 1–2 chỉ là phần nhỏ so với bật cache.

### 3.2 Xoá kết quả tool cũ theo đợt, có thể phục hồi

- **Anthropic context editing** (`clear_tool_uses_20250919`):
  - mặc định kích hoạt khi input > 100k;
  - giữ `keep` lượt gần nhất, có `exclude_tools`;
  - cảnh báo rằng mỗi lần xoá làm mất cache nên phải xoá đủ nhiều mới đáng;
  - +29% hiệu quả trên eval của họ, +39% khi kết hợp memory tool.
- **JetBrains "Complexity Trap":** che observation cũ giảm khoảng 50% chi phí mà không giảm tỉ lệ giải; tóm tắt bằng LLM làm quỹ đạo dài thêm 13–15%.
- **Bài học của RAAC ngày 07/12:** che mỗi lượt làm vỡ cache và gây đọc lại.
- Cách đúng là T3 trong `ContextManager.md`:
  - che **theo đợt** khi vượt ngưỡng;
  - placeholder ghi đường dẫn và sha để đọc lại được;
  - không che file đang sửa;
  - kết hợp với F1 để lần đọc lại sau khi che vẫn rẻ.

### 3.3 Ít lượt hơn

Token đầu vào tăng gần theo bình phương số lượt, vì mỗi lượt gửi lại toàn bộ lịch sử. Có hai cách giảm lượt:
- gộp tool call trong một lượt (đã cho tối đa 16 call mỗi lượt);
- `read_files` đọc nhiều file một lần.

Các nghiên cứu multi-agent đi theo hướng này:
- **AgentDropout:** bỏ bớt agent hoặc lượt, giảm 19–24% prompt token.
- **Phase-scheduled MAS:** agent đang chờ chỉ nhận bản tóm tắt.

Với RAAC, điều này trùng với đề xuất D trong `token_review_2026-12.md`: bỏ Analyst khi Macro đã có spec và AC.

### 3.4 Học quy tắc nén từ lỗi (để sau)

**ACON** (Microsoft, ICLR 2026) tối ưu *hướng dẫn nén* bằng ngôn ngữ tự nhiên dựa trên các ca agent fail. Kết quả: giảm 26–54% token đỉnh mà giữ hiệu năng; chưng cất được sang model nhỏ và giữ trên 95% độ chính xác. Hướng này hợp với prompt tóm tắt T4 của RAAC: khi có log fail sau tóm tắt, sửa `context_summary.md` theo đúng cách đó.

## 4. Thứ tự đề xuất

> **Trạng thái 2026-12-15:** đã làm mục 1 (S1 + S2) và mục 2 (T1). Xem dòng checklist cùng ngày. Chưa đo lại trên run thật.


| # | Việc | Dòng bị ảnh hưởng | Ước lượng | Công sức | Rủi ro |
| --- | --- | --- | --- | --- | --- |
| 0 | Đo tỉ lệ cache của bộ run trong ảnh | tất cả | quyết định giá trị của các mục khác | rất nhỏ | không |
| 1 | S1 + S2: chiếu `spec` theo role, giới hạn schema Analyst | `spec` 1,61M | −0,8 đến −1,1M | nhỏ | Coder thiếu giả định nếu chiếu sai; có test |
| 2 | T1: `run_tests` chỉ trả lỗi, log ra file | `run_tests` 1,17M, `test_report` 0,71M | −1,0 đến −1,3M | nhỏ đến vừa | mất ngữ cảnh lỗi; giữ đường dẫn log |
| 3 | F1: đọc lại file không đổi trả tham chiếu | `read_file` 6,12M | −1 đến −1,5M | vừa | stale khi state bị viết lại; kiểm sha và kiểm tin nhắn còn trong lịch sử |
| 4 | R1–R3: chiếu `test_report`/`patch`/`evidence` | 1,5M | −0,5M | nhỏ | thấp |
| 5 | F2: `outline` + cửa sổ đọc mặc định | `read_file` | khó ước lượng, cộng dồn với F1 | vừa | role phải học dùng tool mới |
| 6 | T3 che theo đợt + F1 | tool results | khoảng −30 đến −50% theo JetBrains/Anthropic | vừa | đã từng hồi quy (07/12) |
| 7 | Bỏ Analyst khi có spec Macro | toàn bộ Analyst + `spec` | khoảng −20% MAS (đo 02/12) | lớn | đổi luồng L3 |

Mục 1–4 cộng lại khoảng −3,3 đến −4,4M trên 20,4M (**khoảng 16–22% token đầu vào**). Các mục này không đổi luồng role. Mọi con số đều ước lượng từ bảng tổng, chưa đo lại. Mỗi thay đổi cần chạy lại cùng bộ task và so `input/cached/output` theo role.

## 5. Nguồn

- Cursor, *Dynamic context discovery*: https://cursor.com/blog/dynamic-context-discovery ; InfoQ: https://www.infoq.com/news/2026/01/cursor-dynamic-context-discovery
- RTK (Rust Token Killer): https://github.com/rtk-ai/rtk
- Codex CLI, cắt head/tail: https://github.com/openai/codex/pull/6476 ; https://openai.com/index/unrolling-the-codex-agent-loop/
- Anthropic context editing: https://platform.claude.com/docs/en/build-with-claude/context-editing ; https://www.anthropic.com/news/context-management
- Claude Code, chặn đọc lại file không đổi và các lỗi đi kèm: https://claudeissues.com/issue/40123-docs-read-tool-docs-omit-compact-line-number-output-and-unchanged-re-read-dedupl ; https://claudeissues.com/issue/60684-bug-read-tool-returns-file-unchanged-after-external-on-disk-edits-serving-a-stal ; https://wmedia.es/en/tips/claude-code-rereading-same-file-tokens ; hook read-once: https://dev.to/boucle2026/read-once-a-claude-code-hook-that-stops-redundant-file-reads-4bjk
- Serena (tool theo symbol): https://pantheon-org.github.io/agentic-context/analysis/oraios-serena/
- ACON: https://arxiv.org/abs/2510.00615
- AgentPrune ("Cut the Crap"): https://arxiv.org/pdf/2410.02506 ; AgentDropout: https://arxiv.org/pdf/2503.18891 ; Phase-scheduled MAS: https://arxiv.org/pdf/2604.17400 ; AgentTaxo: https://icml.cc/virtual/2025/49320
- Các nguồn của đợt trước (SWE-agent, Aider, AutoCodeRover, OpenHands, JetBrains, Manus, "Don't Break the Cache", MetaGPT/ChatDev): xem `token_review_2026-12.md` mục 3.
