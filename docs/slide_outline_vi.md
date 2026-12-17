# Bố cục Slide Thuyết trình Đồ án Chuyên ngành — Hệ thống RAAC

> **Cấu trúc:** 24 Slide chính (`~18–20 phút`) + 5 Slide Backup (`Q&A`)  
> **Đối chiếu:** Phiếu chấm ĐH Bách Khoa TP.HCM (`100đ + 10đ thưởng`) & cấu trúc **Chương 5–6 mới**

---

## Phân bổ thời gian & Gợi ý chia 3 thành viên

| Thành viên | Phạm vi Slide | Nội dung chính | Thời lượng dự kiến |
|---|---|---|---|
| **Thành viên 1** | Slide 1–9 & Slide 22–24 | Mở đầu, yêu cầu, tổng quan, biện luận giải pháp, kiến trúc Macro/RA/Controller, Kết luận & Kế hoạch ĐATN | ~7 phút |
| **Thành viên 2** | Slide 10–15 | Kiến trúc Core dùng chung, Quản lý ngữ cảnh, Điều phối đa tác nhân L1–L4 | ~6 phút |
| **Thành viên 3** | Slide 16–21 | Cài đặt, Giao diện (CLI/TUI/WebUI/Trace), Kiểm thử, Đánh giá thực nghiệm & Demo | ~6–7 phút |

---

## Phần I — Mở đầu, Bài toán & Yêu cầu *(Slide 1–5 · ~3.5 phút)*

### Slide 1 — Trang bìa
- **Tên đề tài:** Tác nhân LLM tự hợp tác cho phân tích yêu cầu đến sinh mã nguồn (**RAAC**)
- **Loại:** Báo cáo Đồ án Chuyên ngành (`HK261`) — Khoa KH&KTMT, Trường ĐH Bách Khoa TP.HCM
- **GVHD:** TS. Lê Xuân Bách
- **Nhóm sinh viên:**
  - Lư Chấn Vũ (`2313955`)
  - Nguyễn Phú Vinh (`2313922`)
  - Nguyễn Minh Tuấn (`2313749`)

### Slide 2 — Bối cảnh & Động lực nghiên cứu
- **Single-agent LLM:** quá tải ngữ cảnh, dễ bỏ sót ràng buộc và mất góc nhìn kiểm chứng độc lập.
- **Fixed MAS** *(MetaGPT, ChatDev)*: áp dụng quy trình cố định cho mọi yêu cầu → lãng phí token/độ trễ ở task đơn giản, thiếu rà soát ở task nhạy cảm.
- **Adaptive MAS hiện có** *(DyLAN, MasRouter)*: điều phối dựa vào tín hiệu runtime hoặc hộp đen → khó giải trình cho kỹ sư phần mềm.
- **Bài toán Greenfield quy mô lớn:** đưa thẳng yêu cầu sản phẩm vào MAS đơn tầng dễ nổ ngữ cảnh, trôi mục tiêu và mâu thuẫn kiến trúc.

### Slide 3 — Phát biểu bài toán, Câu hỏi (Q1–Q3) & Mục tiêu đề tài
> **Phiếu chấm:** Câu 1 — Mục tiêu của đề tài (**10 điểm**)

- **3 câu hỏi vận hành cho mỗi tác vụ:**
  1. Chọn mức điều phối nào trên thang thích ứng `L1–L4`?
  2. Dựa trên bằng chứng kỹ thuật tường minh nào?
  3. Khi nào dừng hoặc nâng mức khi kiểm định thất bại?
- **Câu hỏi nghiên cứu:** `Q1` (định lượng 4 trục), `Q2` (cân bằng Chất lượng–Chi phí của RAAC v1), `Q3` (Auto-Escalation ở ĐATN).
- **4 mục tiêu cụ thể của ĐACN:**
  1. Thiết kế & hiện thực **Tầng Macro** (`raac.pre_executor`) có cổng duyệt `SHA-256` và cắt lát ngữ cảnh tất định.
  2. Chuẩn hóa **Rubric 4 trục v1.0** (`C, T, S, A`) và xây dựng **Requirement Analyzer** (`raac.ra`).
  3. Xây dựng **Kiến trúc Core dùng chung** (Lifecycle, LLM Client, Tool/Approval, Registry/Handoff, Checkpoint/Provenance), **Quản lý ngữ cảnh** và **Điều phối đa tác nhân** trên LangGraph (`L1–L4`).
  4. Tích hợp **Orchestration (`RAAC v1`)**, **Task Gate**, giao diện `CLI / TUI / WebUI / Trace Viewer` và đánh giá thực nghiệm Greenfield.
- **Phạm vi:**
  - *Trong ĐACN:* Greenfield, hoàn chỉnh `L1–L3`, `L4` thiết kế + kiểm chứng mock, `RAAC v1`.
  - *Ngoài ĐACN (ĐATN):* `L4` với LLM thật, `RAAC v2` (Learned Controller), `RAAC v3` (Runtime Auto-Escalation), Brownfield (`SWE-bench`).

### Slide 4 — Yêu cầu hệ thống & Tác nhân
> **Phiếu chấm:** Câu 2 — Phát biểu yêu cầu của đề tài (**10 điểm**)

- **3 nhóm tác nhân:** Kỹ sư phần mềm / Người dùng cuối · Nhà nghiên cứu thực nghiệm · Hệ thống ngoại vi (LLM Providers & LocalExecutor/Docker).
- **8 Yêu cầu chức năng cốt lõi (`FR-01` → `FR-08`):**
  - `FR-01..03`: Clarify (10 nhóm độ phủ Spec Kit), sinh đặc tả BA/SA/PM (DAG), Cổng duyệt `SHA-256` & cắt lát `context_slice`.
  - `FR-04..05`: Chấm điểm 4 trục (`C, T, S, A`) & Điều phối thích ứng `RAAC v1` (hỗ trợ `--force-level`).
  - `FR-06..08`: Thực thi MAS + Task Gate (không gọi shell), Checkpoint/Resume/Provenance (`make freeze`), Giao diện `CLI/TUI/WebUI/Trace Viewer`.
- **4 Yêu cầu phi chức năng (NFR):** Tính tái lập (`Reproducibility`) · Tính giải thích (`Explainability`) · An toàn & Bảo mật (`Secret redaction`, chặn shell injection) · Kiểm soát chi phí & Độ ổn định.

### Slide 5 — Nghiên cứu tổng quan & Khoảng trống G1–G3
> **Phiếu chấm:** Câu 3 — Nghiên cứu tổng quan (**10 điểm** — ≥ 3 vấn đề, ≥ 3 nghiên cứu liên quan)

| Nhóm công trình | Đại diện | Mức thích ứng | Hạn chế so với bài toán |
|---|---|---|---|
| **Fixed MAS** | ChatDev, MetaGPT, AgileCoder, ALMAS | `L1` | Quy trình cứng nhắc, áp chung chi phí cho mọi độ khó |
| **Adaptive Routing / Collab.** | DyLAN, Puppeteer, DyFlow, MasRouter | `L2–L3` | Dùng tín hiệu runtime hoặc hộp đen, thiếu giải trình RE |
| **Team Formation** | AgentVerse, AutoAgents, TheBotCompany | `L4` | Chi phí điều phối cao, chưa phân tầng theo đặc trưng RE |
| **LLM cho RE** | MARE, UCD-LLM | *(chỉ RE)* | Dừng ở sinh tài liệu, chưa nối thành tín hiệu điều khiển MAS |
| **RAAC v1 (Đề xuất)** | **Hai tầng Macro–Micro** | **Đa mức `L1–L3` (+ `L4`)** | **Tín hiệu 4 trục tường minh + giải trình (`rule_matched`, `rationale`)** |

- **3 Khoảng trống nghiên cứu:**
  - **G1:** Đứt gãy giữa phân tích yêu cầu (RE) và điều phối MAS thích ứng.
  - **G2:** Các mức thích ứng rời rạc, thiếu thang đo và khung so sánh thống nhất (`L1–L4`).
  - **G3:** Thiếu cân bằng Chất lượng–Chi phí tường minh và cơ chế kiểm soát lỗi dây chuyền.

---

## Phần II — Biện luận Giải pháp & Thiết kế Hệ thống (Chương 5 mới) *(Slide 6–15 · ~8 phút)*

### Slide 6 — Biện luận lựa chọn giải pháp
> **Phiếu chấm:** Câu 4 — Giải pháp đề xuất (**30 điểm** — cần đưa **nhiều phương án** và biện luận rõ lý do chọn)

| Quyết định thiết kế | Các phương án đã cân nhắc | Phương án chọn & Lý do biện luận |
|---|---|---|
| **1. Kiến trúc tổng thể** | (A) Single-pass MAS *(dễ nổ context, trôi kiến trúc)*<br>(B) Flat Pipeline theo task *(lặp phân tích tốn kém, thiếu hợp đồng chung)*<br>(C) **Hai tầng Macro–Micro** | **Chọn (C):** Khóa Global Contract `SHA-256`, khấu hao $C_{\text{macro}}/N$ khi $N \ge 6$ task, bảo toàn không gian `L2/L3`. |
| **2. Tín hiệu điều khiển** | Runtime-only *(DyLAN)* vs Hộp đen *(MasRouter)* vs **Rubric 4 trục + Rule-based (`RAAC v1`)** | **Chọn Rubric 4 trục + Rule-based:** Tường minh, có bằng chứng (`evidence`), giải trình được (`rule_matched`, `rationale`) và kiểm thử tất định. |
| **3. Vai trò động `L4` & Ngữ cảnh** | `L4`: (A) Kho dự bị · (B) **Tạo theo khuôn** · (C) Tự do hoàn toàn<br>Ngữ cảnh: Nhồi inline · Tóm tắt sớm phá cache · **Context Files + T4 Summary** | **Chọn `L4` theo khuôn (Template):** Sinh vai trò mới linh hoạt nhưng vẫn khóa quyền tool & schema bằng code.<br>**Chọn Context Files + T4 Summary:** Giữ ổn định prefix cho Prompt Cache. |

### Slide 7 — 5.1 Kiến trúc tổng thể Hai tầng Macro–Micro
- **Sơ đồ 2 tầng:**
  - **Tầng Macro** (`raac.pre_executor` — chạy 1 lần/dự án): `Clarifier → BA → SA → PM` → chốt **Global Contract bất biến** + **DAG `T1..Tn`**.
  - **Tầng Micro** (`raac.orchestration` + `raac.collaboration` — lặp theo thứ tự topo DAG): `Snapshot → RA 4 trục → Controller RAAC v1 → L1/L2/L3(/L4) → Task Gate → HandoffNote`.
- **3 nguyên tắc khóa cứng:**
  1. Global Contract là **chỉ-đọc (Immutable)** ở Tầng Micro.
  2. **Cắt lát ngữ cảnh tất định bằng Python** (`Deterministic Context Slicing`).
  3. **Phân tách ranh giới vai trò:** Macro = cấp sản phẩm (`BA / SA / PM`), Micro = cấp mã nguồn (`Analyst / Planner / Coder / Tester / Reviewer`).

### Slide 8 — 5.2 Thiết kế Tầng Macro (`raac.pre_executor`)
- **4 luồng đặc tả nối tiếp** kèm chuỗi định danh truy vết:
  1. **Clarifier:** 10 nhóm độ phủ Spec Kit (`clear / partial / missing / deferred / not_applicable`), ≤ 5 câu/vòng, hỗ trợ `--auto-assume`.
  2. **Business Analyst:** `ba_spec.json` (`F-n`, `FR-n`, `FR-n.ACm` Given/When/Then, `NFR-n` ISO/IEC 25010, `ENT-n`, `INT-n`, `OQ-n`).
  3. **Solution Architect:** `solution_architecture.json` (`TechStack`, `MOD-n` không vòng, `DM-n`, `API-n`, `ExternalIntegrationSpec`, `SecurityArchitecture`, `RuntimeContract`, `CON-n`, `ADR-n`).
  4. **Project Manager:** `tasks.json` — DAG `T1..Tn`, kiểm tra phủ 100% AC `automated` và `MOD-n`, sắp thứ tự topo Kahn.
- **Cổng duyệt SHA-256 (`gate.py`):** `missing → draft → approved → stale`; sửa bước trước tự vô hiệu hóa (`invalidate_from`) các bước sau.
- **Deterministic Context Slicing:** PM chỉ ghi ID tham chiếu; Python tự cắt đúng `context_slice` cho từng $T_i$.

### Slide 9 — 5.3 Requirement Analyzer & 5.4 Orchestration + Controller RAAC v1
- **5.3 Requirement Analyzer (`raac.ra`):**
  - Rubric 4 trục trực giao, cùng chiều thang `1–5`: **Complexity (`C`)**, **Testability (`T` — độ khó kiểm chứng)**, **Security (`S`)**, **Architecture Impact (`A`)**.
  - Đầu ra Pydantic strict kèm `factors`, `evidence`, `confidence`; lưu cache tại `.raac/ra/` và tự chấm lại khi đầu vào `stale`.
- **5.4 Orchestration & Controller RAAC v1:**
  - Hàm thuần `decide()` (`raac-v1-rules`):
    - **L1 (`l1_simple`):** $\max(C,T,S,A) \le 2$ và $C+T+S+A \le 6$
    - **L3 (`l3_high_risk`):** $\max(C,T,S,A) \ge 4$ hoặc $C+T+S+A \ge 12$ *(mặc định `star`, `hub_mode: llm`)*
    - **L2 (`l2_moderate`):** các trường hợp còn lại
    - Hỗ trợ `--force-level` để chạy thực nghiệm đối chứng.
  - Vòng lặp `run_pipeline`: `snapshot_repo` lọc bí mật → Micro Prompt → MAS (`run_id` sạch) → **Task Gate** chạy `test_command` dạng `argv` (chặn `;`, `&&`, `|`, `$(`, backtick) → lưu `HandoffNote` hoặc dừng an toàn.

### Slide 10 — 5.5 Kiến trúc Core dùng chung *(5.5.1 – 5.5.3)*
- **Tổng quan:** Khối Core dùng chung bọc quanh từng tác nhân, tách biệt hoàn toàn với đồ thị điều phối đa tác nhân (`L1–L4`) bên trên.
- **5.5.1 Agent Lifecycle:** Vòng lặp `Reason – Decide – Act – Observe – Finalize` trên LangGraph; `StateMachine` 6 trạng thái (`IDLE`, `PLANNING`, `EXECUTING_TOOL`, `WAITING_HUMAN_APPROVAL`, `FAILED`, `COMPLETED`); từ chối & log mọi chuyển trạng thái bất hợp lệ.
- **5.5.2 LLM Client & Model Routing:** Tách `ReasoningClient` (`9router`, SSE streaming UTF-8, ghép delta tool-call) và `DecisionClient` (`NaceAI SystemOne`, tự fallback về reasoning khi thiếu key); hỗ trợ model profile theo vai trò, `usage guard` và retry/backoff (kể cả `InvalidStream`).
- **5.5.3 Tool Execution & Approval:** `ToolOrchestrator`, `LocalExecutor` / `DockerSandbox`, Guardrails lọc bí mật, `CostControl` (token budget, `max_llm_calls`, wall deadline) và Approval Gate (`Ask each time` / `Auto-approve`).

### Slide 11 — 5.5 Kiến trúc Core dùng chung *(5.5.4 – 5.5.5: Registry, Handoff, Checkpoint & Provenance)*
- **5.5.4 Registry & Handoff:**
  - Quản lý tập trung **13 vai trò** (6 core thực thi, 2 core điều phối, 4 pre_executor, 1 RA) và `tools.yaml` dưới `registry/VERSION` (`0.27.2`).
  - Tách biệt wire output của model (Pydantic strict, `extra="forbid"`) với metadata tin cậy của runtime (`RoleHandoff`: `patch`, `patch_hash`, kết quả `run_tests` quan sát trực tiếp).
  - Phán quyết `tests_passed()` và `review_approved()` do **code tính**, kiểm tra chống báo cáo lệch bản vá (`stale patch_hash`).
- **5.5.5 Checkpoint, Logging & Provenance:**
  - `CheckpointStore` dùng **SQLite WAL** (`synchronous=NORMAL`), cô lập theo `run_id`.
  - `JSONLTrace` (`llm.jsonl`) với lọc bí mật 1 lượt `redact_checked()`, lược bỏ lặp provenance ở sự kiện delta tần suất cao.
  - Đóng băng toàn bộ phiên bản & hash cấu hình (`make freeze`), khóa chặt điều kiện `resume`.

### Slide 12 — 5.6 Quản lý ngữ cảnh *(Prompt Hydration · Context Files · Metrics · Summary)*
- **5.6.1 Prompt Hydration (`prompt_hydrator.py`):** Ghép động system prompt theo role, phiên bản prompt, danh sách tool khả dụng và thông tin topology/vòng hiện tại.
- **5.6.2 Global Contract & Context Files (`context_files.py`):**
  - Tách `global_contract` và `repository_files` ra file chỉ-đọc trong `.raac/context/` kèm chỉ mục mục/dòng (`sections`, `lines`, `sha256`).
  - Agent chỉ đọc phần cần thiết bằng `read_file` → **giữ cố định prefix hội thoại để ăn Prompt Cache** và giảm phình prompt.
- **5.6.3 Context Metrics (`context_metrics.py`):** Đo kích thước biểu diễn từng lượt và theo dõi `repeated_representation_bytes`.
- **5.6.4 LLM Context Summary (`context_summary.py` — T4 Fallback):**
  - Khi request vượt `trigger_tokens`, giữ `system prompt + task message + keep_recent_turns` gần nhất, thay đoạn giữa bằng 1 khối `[Context summary]`.
  - Dùng **chính model của role** tóm tắt trên nguyên lịch sử gốc → tận dụng trọn vẹn Prompt Cache.

### Slide 13 — 5.7 Điều phối đa tác nhân: 5.7.1 L1 Fixed & 5.7.2 L2 Adaptive Routing
- **5.7.1 L1 — Fixed Workflow (`fixed-workflow`):**
  - 5 vai trò cố định: `Analyst → Planner → Developer (Coder) → Tester → Code Reviewer`.
  - Vòng phản hồi cố định (`max_rounds = 2`); lỗi phía test (`test_side_failure`) không đẩy sai về Coder; dừng sớm khi `tests_passed && review_approved`.
- **5.7.2 L2 — Adaptive Routing (`linear-routed`):**
  - `Router` (`DecisionClient`) chọn tập con từ 6 role (luôn giữ `Coder` & `Tester`; tùy chọn `Analyst`, `Planner`, `Security Reviewer`, `Reviewer`).
  - **Profile Floor (luật sàn bằng code):** tự ép giữ role khi trục $\ge 3$ hoặc `confidence < 0.5`:
    - `C >= 3` → `Planner` · `T >= 3` → `Analyst, Reviewer` · `S >= 3` → `Security Reviewer, Reviewer` · `A >= 3` → `Planner, Reviewer`.
  - **Late Gate:** sau Tester vòng 1, có thể cắt `Reviewer` khi test pass, patch nhỏ ($\le 1$ file, $\le 20$ dòng), không chạm path nhạy cảm và không bị Floor ép.
  - Fallback an toàn về đủ danh mục khi Router lỗi.

### Slide 14 — 5.7 Điều phối đa tác nhân: 5.7.3 L3 Adaptive Collaboration & 5.7.4 L4 Adaptive Team Formation
- **5.7.3 L3 — Adaptive Collaboration:** 3 topology cấu hình được trên LangGraph:
  - `chain`: tuần tự + vòng `Coder–Tester` qua `Check / Limit` (phát hiện `coder_no_progress`).
  - `chain_review_loop`: Reviewer `REJECT` định tuyến phản hồi về `Planner` (lệch kiến trúc/phạm vi) hoặc `Coder` (lỗi cục bộ), giới hạn `max_review_rounds`.
  - `star`: mọi role báo cáo về `Hub`; `Hub` (`rules`/`llm`) chọn role kế tiếp trong tập hợp lệ `hub_options()`, giới hạn `max_dispatches`.
- **5.7.4 L4 — Adaptive Team Formation:**
  - `Team Lead` lập đội có **vai trò mới phát sinh theo 3 khuôn mẫu** (`Advisor`, `Specialist Reviewer`, `Coder`) và điều chỉnh đội hình trước mỗi vòng dựa trên kết quả vừa quan sát.
  - Nguyên tắc: **LLM đề xuất — Code kiểm duyệt (`Formation Policy`)**; cấm loại người đang chặn; `PASS` vẫn do code tính.
  - *Trạng thái:* đã hoàn thiện bản thiết kế & cài đặt kiểm chứng bằng LLM giả (sẵn sàng đánh giá LLM thật ở ĐATN).

### Slide 15 — 5.7.5 So sánh bốn mức điều phối (`L1–L4`)

| Tiêu chí | L1 Fixed | L2 Adaptive Routing | L3 Adaptive Collaboration | L4 Team Formation *(ĐATN)* |
|---|---|---|---|---|
| **Biến tự do** | Không có (cố định) | Kích hoạt/lược bỏ vai trò | Topology, vòng phản hồi, điều phối Hub | Thêm/bớt/thay vai trò mới theo khuôn |
| **Vai trò** | 5 vai trò cố định | Tập con 6 vai trò (+ Security Reviewer) | 5 vai trò lõi + Hub | Lõi + Team Lead + vai trò mới phát sinh |
| **Cấu trúc đồ thị** | Tuyến tính có vòng cố định | Tuyến tính lược bỏ + Late Gate | `chain` / `chain_review_loop` / `star` | Động theo đội hình từng vòng |
| **Chi phí kỳ vọng** | Thấp nhất | Thấp – Trung bình | Trung bình | Cao nhất |
| **Phù hợp với** | Task đơn giản (`max <= 2, sum <= 6`) | Task trung bình / cần rà soát chọn lọc | Task rủi ro cao (`max >= 4` hoặc `sum >= 12`) | Bài toán phức tạp cần chuyên gia phát sinh |

---

## Phần III — Cài đặt, Giao diện & Kiểm thử (Chương 6 mới) *(Slide 16–18 · ~3 phút)*

### Slide 16 — 6.1 Tổ chức mã nguồn & 6.2 Hiện thực các cơ chế quan trọng
- **Cấu trúc gói `src/raac/` (phụ thuộc 1 chiều sạch):** `orchestration/` → `pre_executor/`, `ra/`, `collaboration/`, `harness/`, `llm/`, `registry/`, `tui/`, `webui/`, `common/`.
- **Ngăn xếp công nghệ:** Python $\ge 3.11$ (ghim cứng 52 gói trong `requirements.lock`), LangGraph, Pydantic v2 strict, HTTPX (async/SSE), SQLite WAL, Textual, Docker SDK, Pytest, Ruff.
- **3 điểm cài đặt trọng tâm:**
  1. Hàm thuần `controller.decide()` + cổng duyệt `SHA-256` (`gate.py`).
  2. Task Gate an toàn (`parse_test_command()` → `argv`, chạy trực tiếp không qua shell).
  3. Tối ưu thực thi: SQLite WAL + `redact_checked()` 1 lượt + `edit_file` ghi nhiều tệp cùng lượt ($\le 8$ tệp).

### Slide 17 — 6.3 Giao diện vận hành & Công cụ quan sát (`CLI · TUI · WebUI · Trace Viewer`)
- **4 công cụ dùng chung trạng thái `.raac/`** (chuyển qua lại liền mạch):
  1. **CLI (`raac-orch`):** chạy thực nghiệm đối chứng (`--force-level`, `--topology`, `--auto-approve`, `--retry-failed`, `status`, `reset`).
  2. **TUI (`raac-orch tui` trên Textual):** bảng DAG, thanh tách bạch token `Macro | RA | Micro`, hộp thoại `ApprovalModal` & `TaskFailureModal`.
  3. **WebUI — RAAC Studio (`raac.webui`):** giao diện web cục bộ trọn vòng đời không thêm dependency (`http.server` + HTML/CSS/JS), có **đồ thị MAS trực tiếp (live graph)**, xem `Context / Đầu vào / Bàn giao` từng role, duyệt lệnh trực tiếp và quản lý `.env` tự dò placeholder thiếu.
  4. **Web Trace Viewer (`trace_web.py`):** giao diện chỉ-đọc phân tích topology, timeline gọi LLM/tool và so sánh thay đổi bộ nhớ Coder (`memory diff`).
- *Hình ảnh gợi ý:* 2 ảnh chụp màn hình thật (**RAAC Studio live graph** + **Trace Viewer / TUI**).

### Slide 18 — 6.4 Kiểm thử tự động (Đơn vị & Tích hợp)
- **Phương pháp:** HTTP/SSE mock cho LLM kết hợp thực thi tệp, `git diff` và chạy lệnh thật trên thư mục tạm (xác minh hành vi đầu–cuối không phụ thuộc API trả phí).
- **Phạm vi kiểm thử (127 tệp test Python + Node tests):**
  - `tests/pre_executor/` *(7 tệp)*: 4 flow Macro, cổng duyệt `SHA-256`, `context_slice`, TUI duyệt.
  - `tests/ra/` *(1 tệp)*: chấm 4 trục, schema, cache, đồng bộ rubric.
  - `tests/orchestration/` *(11 tệp · 55 test)*: Controller RAAC v1, snapshot lọc secret, Task Gate chặn shell injection, checkpoint/resume, CLI/TUI.
  - `tests/mas/` & `tests/unit/` *(101 tệp)*: Layer 1 lifecycle/WAL, Context Files & Summary, Registry, L1–L4 Engine, SSE streaming, Reasoning/DecisionClient.
  - `tests/webui/`, `tests/integration/` & Node tests: RAAC Studio API, Trace Viewer, redaction, memory diff.
- *(Điền tổng số test pass thực tế sau khi chạy `pytest` trước ngày bảo vệ).*

---

## Phần IV — Đánh giá Thực nghiệm & Demo *(Slide 19–21 · ~3.5 phút)*

### Slide 19 — Thiết lập thực nghiệm & Thí nghiệm 1: Độ tin cậy Requirement Analyzer (`Q1 / H1`)
- **4 nguyên tắc kiểm soát công bằng & tái lập:**
  1. Tắt RAG, reset short-term memory sau mỗi `run_id`.
  2. Đóng băng đầu vào Macro (`SHA-256`) dùng chung rồi nhân bản sang 4 nhánh đối chứng.
  3. Tách bạch chi phí 3 tầng: `Macro | RA | Micro`.
  4. Đóng băng cấu hình & phiên bản (`make freeze`).
- **Kết quả Thí nghiệm 1** *(gán nhãn mù 3 thành viên + 3 lần chạy lặp)*: Bảng 4 trục (`C, T, S, A`) gồm `Run-to-run Exact Match (%)`, `Human α / QWK`, `AI–Human MAE`, `Adj₁ (lệch ≤ 1)` và `Spearman ρ / QWK`. *(Điền số liệu thực tế).*

### Slide 20 — Thí nghiệm 2 (Đối chứng 3 dự án Greenfield · `Q2 / H2`) & Thí nghiệm 3 (Hiệu năng Core & Ngữ cảnh)
- **Thí nghiệm 2 — Đối chứng `all-L1 / all-L2 / all-L3 / RAAC v1` trên 3 dự án tăng dần độ khó:**
  - **P1:** *Personal Expense & Budget Tracker* (`CLI + SQLite`, 6–7 task — kiểm chứng tiết kiệm token `L1/L2`).
  - **P2:** *Study Room Booking REST API* (`FastAPI + JWT/RBAC`, 8–10 task — phân hóa độ khó).
  - **P3:** *Mini Issue Tracker & Workflow Engine* (`FastAPI + State Machine + Audit + HMAC Webhook`, 10–12 task — áp lực cao `C, S, A`).
  - Kèm biểu đồ biên **Pareto** (`Task Pass %` vs `Micro Tokens`) và phân tích khấu hao $C_{\text{macro}}/N$.
- **Thí nghiệm 3 — Hiệu năng kỹ thuật Core & Ngữ cảnh *(số liệu thực đo)*:**
  - **Context Compaction** *(offline trên 3 vết đầy đủ)*: giảm **14.2% – 27.3%** token biểu diễn (vết 32 call giảm hơn `175.000` token ước lượng).
  - **Tối ưu Tracing & Checkpoint** *(replay 3.056 sự kiện / 312 checkpoint ~120 KB)*:
    - Dung lượng `llm.jsonl` giảm **52.0%** (`16.91 MB → 8.12 MB`).
    - Thời gian ghi 312 checkpoint SQLite WAL nhanh hơn **6.8×** (`31.43s → 4.57s`).

### Slide 21 — Demo thực tế / Case Study
> **Phiếu chấm:** Điểm thưởng (**tối đa +10 điểm**)

- **Demo trực tiếp (2–3 phút) trên RAAC Studio (WebUI)** *(kèm video dự phòng)*:
  1. Chuỗi Macro: `request → Clarify → BA → SA → PM (DAG)` + cổng duyệt `SHA-256`.
  2. Chấm Requirement Profile `(C, T, S, A)` kèm bằng chứng → `RAAC v1` chọn mức & xuất lý do.
  3. Chạy MAS quan sát **live graph** + mở xem `Context / Handoff` từng role + `Task Gate PASS`.
  4. Minh chứng sản phẩm thật chạy được (ví dụ ứng dụng Fullstack **DevSprout**: Spring Boot 3.5 + React/Vite + PostgreSQL + VNPay/Resend, `270/270` backend test pass).

---

## Phần V — Kết luận & Kế hoạch Giai đoạn Kế tiếp *(Slide 22–24 · ~2 phút)*

### Slide 22 — Kết luận & Hạn chế hiện tại
- **4 Kết quả đạt được** *(khớp 100% mục tiêu Slide 3)*:
  1. Hoàn thiện Kiến trúc Hai tầng Macro–Micro có cổng duyệt `SHA-256` & cắt lát ngữ cảnh tất định.
  2. Chuẩn hóa Rubric 4 trục v1.0 & Requirement Analyzer (`raac.ra`).
  3. Xây dựng **Kiến trúc Core dùng chung**, hệ thống **Quản lý ngữ cảnh** (`Context Files + LLM Summary`) & **Điều phối đa tác nhân** `L1–L3` (+ thiết kế & cài đặt mock `L4`).
  4. Tích hợp Orchestration `RAAC v1`, Task Gate an toàn, 4 giao diện (`CLI / TUI / WebUI / Trace Viewer`) & đánh giá thực nghiệm.
- **4 Hạn chế trung thực:**
  1. `L4` mới kiểm chứng bằng LLM giả, chưa đưa vào auto-select của Controller.
  2. Chưa có tự động nâng mức khi lỗi tại runtime (`Auto-Escalation`).
  3. Ngưỡng luật `RAAC v1` còn thiết lập thủ công, chưa học từ dữ liệu Oracle.
  4. Thực nghiệm ĐACN mới tập trung Greenfield, chưa đánh giá quy mô lớn trên Brownfield (`SWE-bench`).

### Slide 23 — Kế hoạch giai đoạn kế tiếp (Đồ án Tốt nghiệp)
> **Phiếu chấm:** Câu 5 — Lập kế hoạch giai đoạn kế tiếp (**10 điểm** — đầy đủ 4 cột: Thời gian · Nội dung · Nhân sự · Kết quả mong đợi)

| Giai đoạn / Thời gian | Nội dung công việc chính | Nhân sự phụ trách | Kết quả mong đợi (Deliverables) |
|---|---|---|---|
| **Tuần 1–4** | Đánh giá & hiệu chỉnh `L4 Adaptive Team Formation` với LLM thật; hoàn thiện `Formation Policy` | Lư Chấn Vũ *(chính)*, Nguyễn Minh Tuấn *(hỗ trợ)* | Bộ benchmark L4 thực tế + báo cáo lợi ích biên `L4 vs L3` |
| **Tuần 5–8** | Xây dựng tập dữ liệu Oracle (phân tích Pareto) & huấn luyện **`RAAC v2` (Learned Controller)** | Nguyễn Phú Vinh *(chính)*, Lư Chấn Vũ *(hỗ trợ)* | Tập nhãn Oracle chuẩn hóa + mô hình phân loại nhẹ thay thế luật tĩnh |
| **Tuần 9–12** | Thiết kế Runtime Monitor & **`RAAC v3` (Runtime Auto-Escalation)**; kiểm chứng `Q3 / H3` | Nguyễn Minh Tuấn *(chính)*, cả nhóm tích hợp | Cơ chế tự nâng mức khi phát hiện lỗi/rủi ro lúc chạy + số liệu `Q3 / H3` |
| **Tuần 13–16** | Mở rộng đánh giá đối chứng **Brownfield (`benchmark105-v1` / SWE-bench)** trong Docker sandbox; hoàn thiện luận văn | Cả nhóm *(Vũ, Vinh, Tuấn)* | Bộ kết quả thực nghiệm Greenfield + Brownfield hoàn chỉnh & báo cáo ĐATN |

### Slide 24 — Cảm ơn & Q&A
- **Thông điệp chốt:** *"RAAC kết nối trực tiếp Kỹ thuật Yêu cầu tường minh với Điều phối Đa tác nhân thích ứng — cân bằng Chất lượng, Chi phí và Khả năng giải trình."*
- Kính mời quý Thầy/Cô trong Hội đồng đặt câu hỏi.

---

## 5 Slide Backup *(Dành cho phần Hỏi đáp Q&A)*

- **Backup B1 — Công thức đánh giá & Quy trình gán nhãn mù Thí nghiệm 1:** Công thức `MAE`, `Adj₁`, `QWK`, `Spearman ρ`, `Krippendorff's α` và quy trình 3 thành viên gán nhãn độc lập lấy trung vị.
- **Backup B2 — Chi tiết 13 vai trò trong Agent Registry (`v0.27.2`):** Đầu vào, đầu ra JSON Schema, điều kiện `tests_passed()`, `review_approved()`, phân loại `failure_scope` (`none / product / generated_test / test_harness`) và điều kiện lặp từng level.
- **Backup B3 — Thuật toán `run_pipeline` (Thuật toán 1) & An toàn Task Gate:** Giả mã vòng lặp Macro → Micro, kiểm tra `tasks_sha256` khi resume và cơ chế `parse_test_command()` chặn toán tử shell nguy hiểm.
- **Backup B4 — Kiến trúc LLM Client tách tầng (`ReasoningClient` vs `DecisionClient`):** `NineRouterProvider` (SSE streaming UTF-8, ghép delta tool-call, retry `InvalidStream`) và `NaceAIProvider` (SystemOne cho Router/Hub/RA, fallback an toàn khi thiếu API key).
- **Backup B5 — Cơ chế `Context Files` (`.raac/context/`) & `LLM Context Summary (T4)`:** Định dạng JSON có chỉ mục dòng của `context_files.py` và điểm cắt `summary_cut()` luôn nằm tại assistant turn để bảo toàn trọn vẹn Prompt Cache.
