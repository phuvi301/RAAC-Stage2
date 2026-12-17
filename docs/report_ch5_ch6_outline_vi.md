# Bố cục Đề xuất Chương 5 & Chương 6 — Báo cáo Đồ án Chuyên ngành RAAC

> **Nguyên tắc phân tách:**
> - **Chương 5 (Thiết kế hệ thống RAAC):** Tập trung giải thích hệ thống *được tổ chức thế nào và hoạt động ra sao* (kiến trúc, hợp đồng, máy trạng thái, luật điều phối, thuật toán, biện luận thiết kế).
> - **Chương 6 (Cài đặt và Kiểm thử):** Tập trung trình bày *cách hiện thực trong mã nguồn, giao diện vận hành và bằng chứng kiểm chứng* (tổ chức gói, kỹ thuật cài đặt trọng tâm, CLI/TUI/WebUI/Trace Viewer, kết quả kiểm thử tự động).
> - **Nối liền mạch với Chương 2:** Đặt **Tổng quan Agent Harness 4 Layer** ở đầu mục `5.5` rồi ánh xạ trực tiếp 4 Layer sang các thành phần Core (`5.5.2–5.5.6`) và Quản lý ngữ cảnh (`5.6`).

---

## Chương 5. Thiết kế hệ thống RAAC *(~14–16 trang)*

### 5.1. Kiến trúc tổng thể Hai tầng Macro – Micro *(~2 trang)*
- Phân tách hai tầng theo phạm vi và vòng đời:
  - **Tầng 1 – Macro (`raac.pre_executor`):** Chạy một lần cho toàn dự án để chốt đặc tả nghiệp vụ, Hợp đồng Kiến trúc Toàn cục bất biến (*Global Contract*) và DAG các tác vụ nhỏ $T_1 \dots T_n$.
  - **Tầng 2 – Micro (`raac.orchestration` + `raac.collaboration`):** Lặp theo thứ tự topo của DAG; mỗi tác vụ $T_i$ chạy trong một `run_id` độc lập, sạch ngữ cảnh.
- **3 nguyên tắc khóa cứng:**
  1. *Global Contract bất biến (Immutable)* ở Tầng Micro.
  2. *Cắt lát ngữ cảnh tất định bằng Python* (`Deterministic Context Slicing`).
  3. *Bảo toàn không gian thích ứng* của `L2/L3/L4` nhờ phân tách ranh giới vai trò Macro (cấp sản phẩm) vs Micro (cấp mã nguồn).
- **Hình & Bảng:**
  - *Hình 5.1:* Kiến trúc tổng thể Hai tầng Macro–Micro của hệ thống RAAC.
  - *Bảng 5.1:* Chuỗi artifact và định danh truy vết xuyên suốt Macro–Micro (`F-n → FR-n → AC → MOD/DM/API/CON → T_i → HandoffNote`).
  - *Bảng 5.2:* Phân tách ranh giới trách nhiệm giữa các cặp vai trò Macro và Micro (`BA vs Analyst`, `SA vs Local Design`, `PM vs Planner`).

### 5.2. Thiết kế Tầng 1 — Macro (`raac.pre_executor`) *(~2 trang)*
- **5.2.1. Chuỗi 4 luồng đặc tả nối tiếp (`Clarifier → BA → SA → PM`):**
  - **Clarifier:** Đánh giá 10 nhóm độ phủ Spec Kit (`clear / partial / missing / deferred / not_applicable`), tối đa 5 câu/vòng, hỗ trợ tương tác hoặc `--auto-assume`.
  - **Business Analyst:** Sinh `ba_spec.json` (`F-n`, `FR-n` EARS, `FR-n.ACm` Given/When/Then phân loại `automated`/`manual`, `NFR-n` ISO/IEC 25010, `ENT-n`, `INT-n`, `OQ-n`).
  - **Solution Architect:** Sinh `solution_architecture.json` (`TechStack`, `MOD-n` không vòng, `DM-n`, `API-n`, `ExternalIntegrationSpec`, `SecurityArchitecture`, `RuntimeContract`, `CON-n`, `ADR-n`).
  - **Project Manager:** Sinh `tasks.json` (DAG $T_1 \dots T_n$, bảo phủ 100% AC `automated` và `MOD-n`, sắp xếp thứ tự thực thi tất định theo thuật toán Kahn).
- **5.2.2. Cơ chế Cổng duyệt khóa băm `SHA-256` và Kiểm tra toàn vẹn:**
  - Bộ kiểm định luật nghiệp vụ tất định (`_checks.py`) trước khi cho phép duyệt.
  - Trạng thái cổng duyệt (`missing → draft → approved → stale`) lưu trong `approvals.json`; tự động vô hiệu hóa (`invalidate_from`) toàn bộ bước sau khi bước trước bị sửa.
- **5.2.3. Cắt lát ngữ cảnh tất định (`Deterministic Context Slicing`):**
  - PM chỉ tham chiếu mã ID; Python thuần trích xuất đúng `context_slice` cho từng $T_i$, loại bỏ ảo giác sao chép và giảm token đầu vào tầng Micro.
- **Hình:** *Hình 5.2:* Luồng dữ liệu Tầng Macro và cơ chế Cổng duyệt `SHA-256`.

### 5.3. Thiết kế Requirement Analyzer (`raac.ra`) và Rubric 4 trục v1.0 *(~1.5 trang)*
- **5.3.1. Cơ chế phân tích Just-in-Time và Ranh giới trực giao 4 trục:**
  - 4 trục cùng chiều tăng dần độ khó/rủi ro trên thang `1–5`: **Complexity (`C`)**, **Testability (`T` — độ khó kiểm chứng)**, **Security (`S`)**, **Architecture Impact (`A`)**.
  - Lưu cache tại `.raac/ra/` theo mã băm ngữ cảnh và tự động chấm lại khi đầu vào `stale`.
- **5.3.2. Hợp đồng đầu ra và Kiểm tra tính hợp lệ:**
  - Lược đồ Pydantic strict gồm `(score, factors, evidence, confidence)` ràng buộc `factors` thuộc đúng bảng `AXIS_FACTORS` của từng trục, kết hợp cơ chế retry giới hạn khi vi phạm luật.
- **Bảng:** *Bảng 5.3:* Tóm tắt Rubric 4 trục chính thức v1.0 (câu hỏi cốt lõi, nguồn tín hiệu đầu vào, ranh giới loại trừ).

### 5.4. Thiết kế Orchestration và Adaptivity Controller RAAC v1 *(~2 trang)*
- **5.4.1. Rule-based Adaptivity Controller (`raac-v1-rules`):**
  - Hàm thuần `decide()` ánh xạ `(C, T, S, A) → L1 / L2 / L3` kèm bất biến không chồng lấn vùng (`l1_max_axis < l3_min_max_axis` và `l1_max_sum < l3_min_sum`).
  - Xuất tường minh `rule_matched` và `rationale` bảo đảm khả năng giải thích; hỗ trợ cờ `--force-level` phục vụ thực nghiệm đối chứng.
- **5.4.2. Vòng lặp thực thi DAG, Micro Prompt, Task Gate và Chính sách dừng an toàn:**
  - Micro Prompt 5 phần có cấu trúc kèm `snapshot_repo` (lọc `.raac/`, `.env*`, khóa bí mật) và `HandoffNote` từ các tác vụ tiền đề chống hiện tượng kế hoạch lạc hậu (*Plan Staleness*).
  - **Task Gate an toàn:** phân tách `test_command` thành mảng `argv` chạy trực tiếp không qua shell, từ chối mọi toán tử shell nguy hiểm (`;`, `&&`, `|`, `||`, `>`, `$(`, backtick).
  - Chính sách dừng an toàn khi thất bại và khóa điều kiện `resume` (`tasks_sha256`, `registry/VERSION`, hash cấu hình, `force_level`).
- **Bảng & Thuật toán:**
  - *Bảng 5.4:* Bảng luật ánh xạ 4 trục trong RAAC v1.
  - *Thuật toán 5.1:* Vòng lặp điều phối trọn vòng đời Macro → Micro (`run_pipeline`).

### 5.5. Kiến trúc Core dùng chung và Agent Harness 4 Layer *(~3 trang)*
- **5.5.1. Tổng quan Agent Harness 4 Layer và Tách biệt Trạng thái:**
  - Sơ đồ **4 Layer bọc từng tác nhân** tách biệt hoàn toàn với **Collaboration Engine** phía trên:
    - *Layer 1 (Interface & Lifecycle)* → chi tiết ở `5.5.2` & `5.5.6`.
    - *Layer 2 (Intelligence Core)* → tách riêng thành toàn bộ mục **`5.6. Quản lý ngữ cảnh`**.
    - *Layer 3 (Execution & Security)* → chi tiết ở `5.5.4`.
    - *Layer 4 (Protocol Connectors)* → giao diện mở rộng ngoại vi (`base`, `mcp_client` tối thiểu, `a2a_connector` stub — mô tả gọn tại đây).
  - *Hình 5.3:* Kiến trúc Agent Harness 4 Layer bọc quanh từng tác nhân và tách biệt với Collaboration Engine.
- **5.5.2. Agent Lifecycle *(Layer 1)*:**
  - Vòng lặp `Reason – Decide – Act – Observe – Finalize` trên LangGraph.
  - `StateMachine` 6 trạng thái (`IDLE`, `PLANNING`, `EXECUTING_TOOL`, `WAITING_HUMAN_APPROVAL`, `FAILED`, `COMPLETED`), chặn và ghi vết mọi chuyển trạng thái sai; cơ chế phục hồi lỗi output (quota 1 lần/activation).
- **5.5.3. LLM Client và Model Routing:**
  - Tách biệt `ReasoningClient` (tác vụ suy luận/sinh mã nặng, hỗ trợ SSE streaming UTF-8 và ghép delta tool-call) và `DecisionClient` (tác vụ ra quyết định cấu trúc cho Router/Hub/RA, tự động fallback an toàn về cấu hình reasoning khi thiếu khóa).
  - Ánh xạ model profile theo vai trò, `usage guard` (chặn gọi tiếp khi thiếu thống kê token) và chính sách retry/backoff (bao gồm xử lý `InvalidStream`).
- **5.5.4. Tool Execution, Guardrails và Approval *(Layer 3)*:**
  - `ToolOrchestrator`, thực thi cục bộ (`LocalExecutor`) và cô lập dự phòng (`DockerSandbox`, `WASM` stub).
  - Kiểm soát chi phí (`CostControl`: ngân sách token, trần `max_llm_calls`, `wall deadline`), Guardrails lọc bí mật, và Approval Gate 2 chế độ (`Ask each time` cho TUI/WebUI và `Auto-approve` cho thực nghiệm).
- **5.5.5. Agent Registry và Handoff:**
  - Quản lý tập trung **13 vai trò** (6 core thực thi, 2 core điều phối, 4 pre_executor, 1 RA), danh mục công cụ và phiên bản `registry/VERSION`.
  - Tách biệt **wire output** của model (kiểm định Pydantic strict) với **runtime metadata** tin cậy (`RoleHandoff`: `patch`, `patch_hash`, kết quả `run_tests` quan sát trực tiếp) và bộ phán quyết tất định (`tests_passed`, `review_approved`, `failure_scope`).
- **5.5.6. Checkpoint, Logging và Provenance *(Layer 1 & Cross-cutting)*:**
  - Lưu checkpoint riêng theo từng phạm vi (Layer 1 SQLite WAL vs DAG `state.json`), nhật ký JSONL có lọc bí mật 1 lượt (`redact_checked`), và đóng băng truy vết nguồn gốc (`make freeze`).

### 5.6. Quản lý Ngữ cảnh *(Layer 2 — Intelligence Core)* *(~2 trang)*
- **5.6.1. Prompt Hydration và Bộ nhớ ngắn hạn:**
  - Ghép động system prompt từ định nghĩa vai trò, phiên bản prompt, danh sách tool khả dụng và thông tin topology/vòng hiện tại.
  - Bộ nhớ ngắn hạn cô lập và reset theo từng `run_id` (hỗ trợ `working_notes` cho Coder); chủ động tắt Long-term Memory / RAG để bảo toàn tính tái lập thực nghiệm.
- **5.6.2. Global Contract và Context Files (`.raac/context/`):**
  - Tách `global_contract` và `repository_files` khỏi thông điệp nhiệm vụ sang các tệp chỉ-đọc kèm chỉ mục theo mục/dòng (`sections`, `lines`, `sha256`).
  - Ghi tất định giúp **giữ ổn định prefix hội thoại để tận dụng Prompt Cache**, đồng thời tác nhân chỉ cần đọc đúng phần liên quan qua `read_file`.
- **5.6.3. Context Metrics:**
  - Đo lường kích thước biểu diễn từng lượt gọi và `repeated_representation_bytes` làm cơ sở phân tích chi phí và tối ưu hóa.
- **5.6.4. Nén biểu diễn và LLM Context Summary (T4 Fallback):**
  - Chính sách nén biểu diễn bảo toàn quan sát gốc (`observation_ref` + `read_tool_result`).
  - Cơ chế `LLM Context Summary`: khi vượt ngưỡng `trigger_tokens`, giữ nguyên đầu hội thoại (`system + task`) và `keep_recent_turns` lượt gần nhất (cắt tại `assistant turn` để không tách cặp tool call/result), dùng chính model của role tóm tắt đoạn giữa trên nguyên lịch sử gốc để **tận dụng trọn vẹn Prompt Cache**.
- **Hình:** *Hình 5.4:* Luồng chuẩn bị ngữ cảnh, ngoại hóa `Context Files` và cơ chế tóm tắt `LLM Context Summary (T4)`.

### 5.7. Kiến trúc Điều phối Đa tác nhân (`Collaboration Engine`) *(~3 trang)*
- **5.7.1. L1 — Fixed Workflow:**
  - Chuỗi 5 vai trò cố định (`Analyst → Planner → Developer → Tester → Code Reviewer`), vòng lặp phản hồi giới hạn (`max_rounds`), dừng sớm khi `tests_passed && review_approved`, và xử lý `test_side_failure` không đẩy sai về Coder.
- **5.7.2. L2 — Adaptive Routing:**
  - Nút `Router` chọn tập con từ 6 vai trò (luôn giữ `Coder`, `Tester`; bổ sung `Security Reviewer`), luật sàn **Profile Floor** bằng code, cổng cắt muộn **Late Gate** sau Tester vòng 1 và fallback an toàn về danh mục đầy đủ khi Router lỗi.
- **5.7.3. L3 — Adaptive Collaboration:**
  - Ba topology cấu hình được trên LangGraph: `chain` (kèm phát hiện `coder_no_progress`), `chain_review_loop` (Reviewer định tuyến phản hồi về `Planner` khi lệch kiến trúc/phạm vi hoặc `Coder` khi lỗi cục bộ), và `star` (`Hub` điều phối động trong tập hợp lệ `hub_options()`, giới hạn `max_dispatches`).
- **5.7.4. L4 — Adaptive Team Formation *(Thiết kế & Phạm vi ĐATN)*:**
  - Biện luận 3 phương án sinh vai trò mới (*Kho dự bị* vs **Tạo theo khuôn mẫu** vs *Tự do hoàn toàn*).
  - Thiết kế `Team Lead` kết hợp `Formation Policy` (*LLM đề xuất — Code kiểm duyệt*) với 3 khuôn mẫu (`Advisor`, `Specialist Reviewer`, `Coder`), điều chỉnh đội hình giữa các vòng; nêu rõ trạng thái kiểm chứng mock trong ĐACN và lộ trình đánh giá thực nghiệm ở ĐATN.
- **5.7.5. So sánh bốn mức điều phối (`L1–L4`):**
  - *Hình 5.5:* Sơ đồ đồ thị trạng thái so sánh `L1`, `L2`, `L3 (chain / review_loop / star)` và `L4`.
  - *Bảng 5.5:* Ma trận so sánh 4 mức (biến tự do, danh mục vai trò, vòng lặp, cơ chế an toàn, chi phí kỳ vọng, phạm vi áp dụng).

---

## Chương 6. Cài đặt và Kiểm thử *(~6–8 trang)*

### 6.1. Tổ chức mã nguồn
- Cấu trúc gói `src/raac/` theo chiều phụ thuộc một chiều sạch (`orchestration` → `pre_executor`, `ra`, `collaboration`, `harness`, `llm`, `registry`, `tui`, `webui`, `common`).
- *Bảng 6.1:* Tổ chức các gói mã nguồn chính và vai trò tương ứng.

### 6.2. Hiện thực các cơ chế quan trọng
- **Tầng Macro & Cổng duyệt SHA-256:** `flows/base.py`, `_checks.py`, `gate.py`, `project_manager.py` (cắt lát `context_slice` và Kahn topo).
- **Requirement Analyzer & Controller RAAC v1:** `ra/analyze.py`, hàm thuần `orchestration/controller.py` (kèm đoạn mã nguồn minh họa) và `parse_test_command()` chặn shell injection trong `orchestration/gate.py`.
- **Core, Quản lý ngữ cảnh & Tối ưu hiệu năng:** `ReasoningClient`/`DecisionClient` (9router SSE + NaceAI SystemOne fallback), `CheckpointStore` SQLite WAL (`synchronous=NORMAL`), lọc bí mật 1 lượt `redact_checked()`, `context_files.py`, `context_summary.py`, và `edit_file` đa tệp ($\le 8$ tệp/lượt).

### 6.3. Giao diện CLI, TUI, WebUI và Trace Viewer
- **CLI (`raac-orch` / `raac-mas`):** Hỗ trợ đầy đủ cờ chạy tự động và đối chứng (`--force-level`, `--topology`, `--auto-approve`, `--retry-failed`, `--skip-task`, `status`, `reset`).
- **TUI trọn vòng đời (`raac-orch tui` trên Textual):** Bảng DAG, thanh tách bạch token `Macro | RA | Micro`, hộp thoại `ApprovalModal` và `TaskFailureModal`.
- **WebUI — RAAC Studio (`raac.webui`):** Giao diện web cục bộ trọn vòng đời không thêm dependency (`http.server` + HTML/CSS/JS tĩnh), đồ thị MAS trực tiếp (live graph), xem `Context / Đầu vào / Bàn giao` từng role, quản lý `.env` tự phát hiện placeholder thiếu và phê duyệt lệnh trực tiếp.
- **Web Trace Viewer (`common/trace_web.py`) & `make freeze`:** Giao diện chỉ-đọc phân tích topology, timeline gọi LLM/tool, so sánh bộ nhớ ngắn hạn Coder (`memory diff`) và đóng băng cấu hình thực nghiệm.
- *Hình ảnh thực tế:* Chèn ảnh chụp màn hình thật của **RAAC Studio (WebUI)**, **TUI** và **Web Trace Viewer**.

### 6.4. Kiểm thử từng phân hệ và Kiểm thử tích hợp
- Phương pháp kiểm thử: HTTP/SSE mock cho LLM kết hợp thực thi tệp, `git diff` và chạy lệnh/test thật trên thư mục tạm.
- *Bảng 6.2:* Tổng hợp kết quả chạy kiểm thử tự động thực tế theo từng phân hệ (`tests/pre_executor/`, `tests/ra/`, `tests/orchestration/`, `tests/mas/`, `tests/unit/`, `tests/webui/`, `tests/integration/` và Node tests cho Web Trace Viewer).
