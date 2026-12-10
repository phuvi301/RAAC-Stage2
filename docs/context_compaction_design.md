# Thiết kế lại quản lý context (compaction) cho harness RAAC

Trạng thái: **đề xuất, chưa hiện thực**. Code compact cũ đã gỡ toàn bộ ngày 2026-12-11. Tài liệu này là bản thiết kế để triển khai lại từ đầu.

## 1. Vì sao cần làm lại

### 1.1. Số liệu đo trên 150 run gần nhất (2.124 lần gọi LLM, ước tính khoảng 115 triệu token prompt)

| Nhóm nội dung trong prompt | Tỷ lệ | Ghi chú |
|---|---|---|
| Message task/handoff (`messages[1]`) | **67%**, khoảng 36k token mỗi lần gọi | Gửi lại nguyên văn ở mọi lần gọi |
| Kết quả tool (`tool_results`) | 22% (27% trước khi cắt log) | Log `run_tests` bị cắt có trung vị 36k ký tự, p90 92k, lớn nhất 479k |
| Lịch sử assistant | 7% | |
| System prompt và schema tool | 4% | |

Các phát hiện chính:
- `artifacts.task` và `task_artifact` **trùng nhau 100%**, gặp ở 1.530/2.124 lần gọi, lãng phí khoảng **18% tổng token**. Riêng `global_contract` khoảng 19k ký tự nằm trong cả hai bản.
- Lịch sử phình không có giới hạn. Lần gọi cuối của Coder và Tester đạt p90 khoảng 106–108k token, lớn nhất khoảng 190k. p90 số lần gọi mỗi activation là 11.
- Cơ chế cũ chỉ có một phần thật sự hiệu quả: cắt log `run_tests`/`run_command` lúc nạp, tiết kiệm khoảng 6%. Model không phải chạy lại test nhiều hơn sau khi log bị cắt. Các cơ chế còn lại (chặn đọc trùng, nén JSON task, nén schema, `previous_attempt`) gần như không tác dụng hoặc không bao giờ chạy.
- Log raw_stdout còn mã màu ANSI và tiếng Việt bị lỗi mã hoá (UTF-8 bị đọc thành cp1252), tốn gấp khoảng 2–3 lần token cho phần chữ có dấu.
- Chỗ bị cắt hướng model sang `read_tool_result`, nhưng **không role nào được cấp tool này**. Tool đã bị xoá ngày 2026-12-11.

### 1.2. Ràng buộc riêng của RAAC
- **Không dùng được compaction gốc của provider.** Model đi qua 9router, trộn nhiều provider (`cd/gpt-*`, `cc/claude-*`). Mỗi role có thể dùng model khác nhau. Các tính năng compaction gốc của Anthropic và OpenAI chỉ chạy với API của chính hãng, và kết quả nén (khối mã hoá hoặc khối compaction) không mang sang model khác được. Vì vậy phải làm **phía client, độc lập provider**.
- **9router không trả `cached_tokens`.** Ta không đo trực tiếp được cache hit, nên thiết kế phải giữ được cache "theo cấu trúc" (append-only, tất định) chứ không thể tối ưu dựa trên số liệu cache.
- **Activation ngắn, handoff lớn.** Phần tốn nhất là handoff giữa các role, không phải hội thoại dài. Thứ tự ưu tiên vì thế khác các agent chat dài như Claude Code hay Codex.

## 2. Các bên khác làm thế nào

| Hệ thống | Cơ chế | Kích hoạt | Giữ lại | Ghi chú cho RAAC |
|---|---|---|---|---|
| **Anthropic API: context editing** (`clear_tool_uses`) | Xoá kết quả tool cũ phía server, thay bằng placeholder | Ngưỡng token (`trigger`) | `keep` N lượt tool gần nhất, `clear_at_least`, `exclude_tools`, tuỳ chọn xoá cả input của tool | Mỗi lần xoá làm mất cache phần prefix. Đây là mô hình gốc của "observation masking" |
| **Anthropic API: compaction** (`compact_20260112`) | Model tự viết tóm tắt vào một khối compaction rồi chạy tiếp từ đó | Input vượt ngưỡng | Tóm tắt và các lượt mới | Chỉ dùng được với Claude gọi trực tiếp |
| **OpenAI Responses: compaction** | `/responses/compact` hoặc `context_management` với ngưỡng; trả về item nén dạng mờ (opaque) | Ngưỡng token | Item nén và các lượt mới | Không chuyển được sang model khác |
| **Codex CLI** | Tự compact trước lượt mới khi gần chạm giới hạn. Với OpenAI thì gọi endpoint compact; với provider khác thì gửi prompt tóm tắt | Khoảng 90% cửa sổ, chỉnh được bằng `model_auto_compact_token_limit` | Tóm tắt và các tin nhắn gần đây của người dùng | Có fallback "prompt tóm tắt" cho provider bất kỳ, giống nhu cầu của RAAC |
| **Claude Code** | Tự compact khi gần đầy cửa sổ; `/compact [chỉ dẫn]` để nén thủ công. Kiến thức lâu dài để trong `CLAUDE.md` | Gần đầy cửa sổ | Tóm tắt có cấu trúc và file nhớ | Phù hợp phiên dài, ít liên quan tới activation ngắn |
| **LangChain** `SummarizationMiddleware` (cùng `ContextEditingMiddleware`) | Tóm tắt phần lịch sử cũ bằng LLM | `trigger`: token, số message hoặc tỷ lệ cửa sổ (OR/AND) | `keep`: N message, mặc định 20 | Dễ tích hợp nhất vì RAAC dùng LangGraph, nhưng chỉ đếm message trong state |
| **OpenHands condensers** | `RollingCondenser`, `LLMSummarizingCondenser`, masking, `PipelineCondenser` (ghép nhiều bộ) | Số event, rồi về sau theo token (`max_input_tokens`) | Các event đầu, tóm tắt và các event cuối | Ý tưởng **pipeline nhiều tầng** là thứ nên mượn |
| **SWE-agent** history processor | Thay output cũ bằng "Old environment output: (N lines omitted)" | Luôn chạy, giữ N observation cuối | N observation gần nhất | Đây là baseline trong bài của JetBrains |
| **JetBrains Research, "The Complexity Trap"** (NeurIPS 2025 workshop) | So sánh che observation với tóm tắt bằng LLM | | | Observation chiếm khoảng 84% token mỗi lượt. **Chỉ che observation đã ngang tóm tắt LLM** về tỷ lệ giải được bài, mà rẻ hơn. Kết hợp hai cách giảm thêm 7–11% |
| **Manus** (bài "Context Engineering") | KV-cache là chỉ số số một; context append-only; serialize tất định; **nén có thể hoàn tác** (bỏ nội dung nhưng giữ URL/đường dẫn); dùng file system làm bộ nhớ; giữ lỗi trong context | | | Áp thẳng vào RAAC: nén phải tham chiếu ngược lại được, và không phá prefix |

Kết luận rút ra:
1. **Che observation lỗi thời trước, tóm tắt bằng LLM sau.** Che rẻ, tất định, và đủ tốt theo JetBrains. Tóm tắt chỉ dùng làm phương án dự phòng khi gần đầy cửa sổ.
2. **Nén phải hoàn tác được.** Mọi phần bị bỏ phải còn `observation_ref` hoặc đường dẫn file, và model phải có tool để lấy lại.
3. **Giữ cache bằng cách thay đổi theo đợt.** Mỗi lần sửa nội dung cũ làm mất cache từ điểm đó trở đi, nên nén theo đợt có ngưỡng cao/thấp, không nén từng lượt.
4. **Với RAAC, handoff phải được xử lý trước lịch sử,** vì handoff chiếm 67% so với 22% của lịch sử tool.

## 3. Kiến trúc đề xuất

Một **pipeline nhiều tầng**, chia theo thời điểm can thiệp. Mỗi tầng bật/tắt riêng và đều ghi trace.

```
                 ┌────────────────────────────────────────────────────────────┐
 Collaboration → │ T1 Handoff shaping   (1 lần, khi dựng request cho role)     │
                 └────────────────────────────────────────────────────────────┘
 Layer 3 tool  → │ T2 Ingestion shaping (1 lần, khi observation vào messages)  │
                 └────────────────────────────────────────────────────────────┘
 Layer 1 _reason→│ T3 Stale masking     (theo đợt, ngưỡng cao/thấp)           │
                 │ T4 Summary fallback  (hiếm, khi gần đầy cửa sổ model)       │
                 └────────────────────────────────────────────────────────────┘
 Giữa các vòng → │ T5 Session carry-over (Coder nối tiếp phiên có ngân sách)   │
                 └────────────────────────────────────────────────────────────┘
 Mọi tầng      → context_metrics (đo) + context_transform (trace từng biến đổi)
```

Nguyên tắc chung:
- **Tất định:** cùng input thì cho cùng output; JSON serialize `sort_keys`.
- **Append-only:** T1 và T2 chỉ chạy một lần khi nội dung được tạo ra, kết quả lưu thẳng vào `state["messages"]`, không nén lại ở mỗi lượt. T3 và T4 chỉ sửa lịch sử ở thời điểm vượt ngưỡng.
- **Hoàn tác được:** bản đầy đủ luôn được ghi ra file `.raac/observations/<run>/<observation_ref>.txt` (hoặc `.json`); model lấy lại bằng `read_file` có khoảng dòng, không cần tool riêng.
- **Bất biến an toàn:** không bao giờ che system prompt, message task, các message `[Harness note]`, kết quả test fail của lần chạy mới nhất, lần đọc gần nhất của một file đang sửa, hay output của lượt gọi cuối.

### T1. Handoff shaping (ưu tiên cao nhất, ước tính tiết kiệm khoảng 18–30%)
**Chức năng**
- **Bỏ bản trùng:** chỉ giữ `task_artifact` hoặc `artifacts.task`, không giữ cả hai.
- **Đưa artifact lớn ra file:** `global_contract`, `spec`, `plan`, `patch`, các report lớn được ghi vào `.raac/context/<run>/<name>.json`. Request chỉ mang `{path, sha256, chars, outline}`, trong đó `outline` là danh sách khoá hoặc tiêu đề mục. Role cần chi tiết thì đọc bằng `read_file`, theo cách "file system as context" của Manus.
- **Chọn theo role:** mỗi role khai báo trong `registry/roles/*.yaml` những artifact nó cần đọc inline và những artifact chỉ cần tham chiếu. Ví dụ Reviewer cần `patch` inline nhưng `global_contract` chỉ cần tham chiếu.
- **Report test:** giữ đủ bộ đếm, verdict, mọi ca fail (một mẫu cho mỗi kiểu lỗi), `observation_ref`. Ca passed chỉ còn số đếm.

**Cách hoạt động:** một hàm `shape_handoff(role_spec, request, policy) -> (request, refs)` chạy trong `collaboration/handoff.py` trước khi gọi runner. Hàm ghi các file tham chiếu một cách tất định: cùng nội dung thì cùng đường dẫn và cùng digest.

### T2. Ingestion shaping (thay cơ chế cắt log cũ)
**Chức năng**
- **Làm sạch:** bỏ ANSI, sửa lỗi mã hoá (decode UTF-8 có fallback, nhận diện và sửa chuỗi cp1252 bị đọc nhầm), gộp các dòng progress/spinner, lọc nhiễu Maven/Spring/npm theo bảng quy tắc riêng cho từng toolchain.
- **Cắt theo ngân sách:** giữ đầu, các dòng chẩn đoán ở giữa, và đuôi. Ngân sách tính theo **token ước tính**, không theo ký tự.
- **Report có cấu trúc:** giữ mọi ca fail; ca passed chỉ giữ số đếm và vài mẫu.
- **Đánh dấu rõ:** thêm `{"clipped": true, "observation_ref": "...", "omitted_chars": N}`.
- **Ghi bản đầy đủ ra file** `.raac/observations/<run>/<observation_ref>.txt`, đã làm sạch (bỏ ANSI, sửa mã hoá). Placeholder ghi đường dẫn và số dòng để model dùng `read_file` với `start_line`/`end_line`. Thư mục này phải bị loại khỏi patch, snapshot và `list_files`.

**Cách hoạt động:** chạy trong `tool_orchestrator` ngay sau khi tool trả kết quả, trước khi append vào `messages`. Observation gốc lưu trong observation store. Vì chỉ chạy một lần, prefix không bao giờ đổi do tầng này.

### T3. Stale masking (che observation lỗi thời theo đợt)
**Quy tắc "lỗi thời"** (ưu tiên từ trên xuống):
1. `read_file(path)` đã bị **thay thế**: sau đó có `write_file`/`edit_file`/`replace_text` vào cùng `path`, hoặc có một lần đọc mới hơn bao trùm cùng vùng dòng.
2. `run_tests` cũ khi đã có lần chạy mới hơn với cùng spec, và lần cũ không chứa ca fail nào còn fail ở lần mới.
3. `list_files`/`search` cũ hơn K lượt.
4. `run_command` thành công cũ hơn K lượt, không có lỗi.

**Placeholder** (ngắn, có cấu trúc):
```json
{"masked": true, "tool": "read_file", "path": "src/a.ts", "reason": "superseded_by_edit",
 "observation_ref": "obs-42", "chars": 18234}
```

**Kích hoạt theo đợt, có khoảng đệm**
- Khi `tool_results` vượt `high_watermark_tokens` (ví dụ 40k), che các observation lỗi thời theo thứ tự cũ nhất trước, cho tới khi còn dưới `low_watermark_tokens` (ví dụ 20k).
- Tập observation đã che **chỉ tăng, không giảm**. Như vậy prefix chỉ đổi ở những lượt có đợt che, các lượt khác vẫn trúng cache.
- Luôn giữ nguyên `keep_recent_turns` lượt gần nhất, ví dụ 3.

### T4. Summary fallback (tóm tắt bằng LLM, hiếm khi chạy)
**Kích hoạt:** tổng token ước tính vượt `trigger_ratio` (ví dụ 0,7) của cửa sổ model, khai báo trong `configs/models.yaml` (`context_window`), **sau khi** T3 đã chạy mà vẫn không đủ.

**Cách hoạt động**
- Giữ system prompt, message task và `keep_recent_turns` lượt cuối.
- Phần giữa được thay bằng một message tóm tắt có cấu trúc **cố định**, theo kiểu "anchored summary": mục tiêu, file đã sửa (đường dẫn và digest), quyết định đã chốt, test đang fail cùng `observation_ref`, việc còn dang dở, rủi ro.
- Tóm tắt do model rẻ sinh ra (`model_ref: summarizer`). Lần sau thì **cập nhật bản tóm tắt cũ** cộng phần mới bị gộp, không tóm tắt lại từ đầu (giống `LLMSummarizingCondenser`).
- Mỗi lần tóm tắt ghi trace `context_summarized`, lưu bản tóm tắt và danh sách message bị thay vào `.raac/context/`.

### T5. Session carry-over (Coder nối tiếp phiên có ngân sách)
Cơ chế `_coder_sessions` hiện gửi lại **nguyên văn** hội thoại của vòng trước. Cách mới:
- Trước khi nối tiếp, áp T3 cho toàn bộ hội thoại cũ: che tất cả observation lỗi thời, giữ lần đọc cuối của mỗi file đã sửa.
- Nếu vẫn vượt `carry_over_max_tokens`, áp T4 rồi nối message feedback mới vào sau.
- Ghi trace `coder_session_continued` kèm số token mang sang.

## 4. Cấu hình đề xuất

```yaml
# configs/harness.yaml
context:
  enabled: true
  estimator: model_calibrated        # dùng lại context_metrics.chars_per_token_for_model
  handoff:                            # T1
    dedupe_task_artifact: true
    externalize_over_chars: 6000      # artifact lớn hơn ngưỡng thì ghi ra file và chỉ gửi tham chiếu
  ingestion:                          # T2
    max_tokens: 2500
    strip_ansi: true
    repair_encoding: true
    keep_diagnostic_lines: true
  masking:                            # T3
    enabled: true
    high_watermark_tokens: 40000
    low_watermark_tokens: 20000
    keep_recent_turns: 3
  summary:                            # T4
    enabled: false                    # bật sau khi T1–T3 đã đo xong
    trigger_ratio: 0.7
    keep_recent_turns: 4
    model_ref: summarizer
  carry_over:                         # T5
    max_tokens: 30000
roles:                                # ghi đè theo role (tuỳ chọn)
  Reviewer: {masking: {keep_recent_turns: 5}}
```

Phân lớp code đề xuất (thay thư mục `layer2_core` cũ):
```
src/raac/harness/layer2_core/context/
  policy.py      # ContextPolicy (pydantic, extra="forbid") và các ghi đè theo role
  handoff.py     # T1 shape_handoff
  ingestion.py   # T2 shape_observation (dùng bởi tool_orchestrator)
  masking.py     # T3 stale rules + watermark
  summary.py     # T4 anchored summary
  pipeline.py    # ghép các tầng, phát context_transform
```

## 5. Đo lường và tiêu chí nghiệm thu
**Đo trên mỗi lần gọi LLM** (sự kiện `context_metrics` có sẵn): token theo nhóm trước/sau, `cached_tokens` nếu provider trả về.

**Đo trên mỗi biến đổi** (sự kiện `context_transform`): tầng, quy tắc, `message_id`/`observation_ref`, ký tự và token trước/sau.

**Benchmark A/B:** cùng bộ task, cùng model, chạy ít nhất 3 lần mỗi cấu hình. So sánh:
- Tỷ lệ task pass và số vòng review/test. **Không được giảm.**
- Tổng token prompt. Mục tiêu giảm ≥ 30% sau T1 và T2, ≥ 45% sau T3.
- Số lần `read_file` vào `.raac/observations/` hoặc artifact đã đưa ra file (tín hiệu nén quá tay).
- Số lần chạy lại test khi chưa sửa code (tín hiệu thiếu thông tin).

## 6. Lộ trình

| Pha | Nội dung | Rủi ro | Điều kiện qua pha |
|---|---|---|---|
| P0 | Bỏ bản trùng `task_artifact`; sửa ANSI và lỗi mã hoá ở nguồn (`local_test_runner`/executor) | Rất thấp | Test xanh, token giảm khoảng 18% |
| P1 | T2 ingestion và ghi bản đầy đủ ra file `.raac/observations/` | Thấp | Tỷ lệ pass không giảm |
| P2 | T1 đưa artifact lớn ra file, chọn artifact theo role | Trung bình (role có thể thiếu thông tin) | A/B không giảm pass |
| P3 | T3 stale masking có ngưỡng cao/thấp | Trung bình | A/B; lượt lấy lại phần nén dưới 5% số lần che |
| P4 | T5 carry-over có ngân sách | Thấp | p90 token vòng 2 giảm |
| P5 | T4 summary fallback | Cao hơn (tốn LLM, có thể mất chi tiết) | Chỉ bật khi đo thấy chạm 70% cửa sổ |

## Nguồn tham khảo
- [JetBrains Research – The Complexity Trap (arXiv 2508.21433)](https://arxiv.org/abs/2508.21433)
- [Anthropic – Context editing](https://platform.claude.com/docs/en/build-with-claude/context-editing)
- [Anthropic – Compaction](https://platform.claude.com/docs/en/build-with-claude/compaction.md)
- [OpenAI – Compaction guide](https://developers.openai.com/api/docs/guides/compaction)
- [Codex CLI – issue về auto-compaction](https://github.com/openai/codex/issues/4106)
- [LangChain – Built-in middleware (Summarization, Context editing)](https://docs.langchain.com/oss/python/langchain/middleware/built-in/index.html)
- [OpenHands SDK – Condenser architecture](https://docs.openhands.dev/sdk/arch/condenser)
- [Manus – Context Engineering for AI Agents](https://manus.im/blog/Context-Engineering-for-AI-Agents-Lessons-from-Building-Manus)
