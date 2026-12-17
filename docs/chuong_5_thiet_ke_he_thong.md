# Chương 5. Thiết kế hệ thống RAAC

Chương này trình bày chi tiết thiết kế kiến trúc và cơ chế vận hành của hệ thống **RAAC** (*Requirement-Aware Multi-Level Adaptive Collaboration*). Trọng tâm của chương là giải thích **hệ thống được tổ chức như thế nào và các thành phần phối hợp hoạt động ra sao**, bao gồm: kiến trúc tổng thể hai tầng Macro–Micro (Mục 5.1), thiết kế Tầng 1 – Macro (Mục 5.2), Bộ phân tích yêu cầu Requirement Analyzer theo Rubric 4 trục (Mục 5.3), bộ điều phối Macro → Micro cùng bộ điều khiển RAAC v1 (Mục 5.4), kiến trúc Core dùng chung dựa trên khung Agent Harness 4 Layer (Mục 5.5), cơ chế quản lý ngữ cảnh và bảo toàn bộ nhớ đệm tiền tố (Mục 5.6), và kiến trúc điều phối đa tác nhân bốn mức L1–L4 (Mục 5.7). Chi tiết tổ chức mã nguồn, kỹ thuật cài đặt, giao diện vận hành và kết quả kiểm thử tự động được trình bày tiếp nối ở Chương 6.

---

## 5.1. Kiến trúc tổng thể Hai tầng Macro – Micro

Khi phát triển một hệ thống phần mềm mới từ đầu (*Greenfield*) bằng hệ thống đa tác nhân LLM, việc đưa trực tiếp một mô tả yêu cầu sản phẩm lớn vào một lượt chạy MAS đơn tầng dễ dẫn tới bùng nổ ngữ cảnh, trôi mục tiêu và mâu thuẫn kiến trúc giữa các tính năng. Ngược lại, nếu lặp lại toàn bộ quy trình phân tích nghiệp vụ và thiết kế kiến trúc cho từng tác vụ nhỏ sẽ gây lãng phí tài nguyên và thiếu một hợp đồng kiến trúc thống nhất xuyên suốt dự án.

Để giải quyết đồng thời bài toán **nhất quán kiến trúc ở cấp dự án** và bài toán **thích ứng tài nguyên ở cấp tác vụ**, hệ thống RAAC được tổ chức thành **hai tầng tách biệt về phạm vi và vòng đời** (Hình 5.1):

1. **Tầng 1 – Macro (`raac.pre_executor`, chạy một lần cho toàn dự án):** Tiếp nhận yêu cầu ban đầu bằng ngôn ngữ tự nhiên (`request.md`), thực thi tuần tự bốn luồng đặc tả chuyên biệt (`Clarifier → Business Analyst → Solution Architect → Project Manager`) có cổng phê duyệt khóa băm `SHA-256` để tạo ra **Hợp đồng Kiến trúc Toàn cục bất biến** (*Global Architecture Contract*) và **Đồ thị có hướng không chu trình (DAG)** gồm các tác vụ nhỏ $T_1, T_2, \dots, T_n$ kèm lát cắt ngữ cảnh tất định (`context_slice`).
2. **Tầng 2 – Micro (`raac.orchestration` + `raac.collaboration`, lặp theo thứ tự topo của DAG):** Đối với từng tác vụ $T_i$ theo thứ tự thực thi `execution_order`, hệ thống chụp trạng thái kho mã nguồn thực tế `repo_snapshot_{i-1}`, nạp ghi chú bàn giao (`HandoffNote`) từ các tác vụ tiền đề, gọi **Requirement Analyzer** chấm hồ sơ yêu cầu 4 trục $(C, T, S, A)$, sau đó **Adaptivity Controller (RAAC v1)** quyết định mức điều phối phù hợp (`L1 / L2 / L3`) để thực thi sinh mã trong một phiên `run_id` độc lập và kiểm định hồi quy tại **Task Gate**.

```mermaid
flowchart TB
    subgraph Macro["Tầng 1 — Macro (raac.pre_executor, chạy 1 lần / dự án + Cổng duyệt SHA-256)"]
        direction LR
        M1["1. Clarifier\n(clarification.json,\ncoverage.json)"] --> M2["2. Business Analyst\n(ba_spec.json)"]
        M2 --> M3["3. Solution Architect\n(solution_architecture.json)"]
        M3 --> M4["4. Project Manager\n(tasks.json + DAG)"]
    end

    M4 -->|"tasks.json đã duyệt (khóa SHA-256)"| S1

    subgraph Micro["Tầng 2 — Micro (Vòng lặp DAG theo execution_order, mỗi T_i chạy 1 run_id sạch)"]
        direction LR
        S1["Snapshot & Context\n(repo_{i-1} + handoffs)"] --> S2["Requirement Analyzer\n(4 trục C, T, S, A)"]
        S2 --> S3["Controller RAAC v1\n(raac-v1-rules)"]
        S3 --> L1["L1: Fixed Workflow"]
        S3 --> L2["L2: Adaptive Routing"]
        S3 --> L3["L3: Adaptive Collab."]
        S3 -.->|"Chế độ ép tay / ĐATN"| L4["L4: Team Formation"]
        L1 --> G["Task Gate\n(test_command)"]
        L2 --> G
        L3 --> G
        L4 -.-> G
        G -->|"PASS → lưu HandoffNote & tiếp T_{i+1}"| S1
    end
```
*Hình 5.1: Kiến trúc tổng thể Hai tầng Macro–Micro của hệ thống RAAC.*

### Ba nguyên tắc khóa cứng giữa hai tầng

Để ngăn chặn sự chồng lấn trách nhiệm giữa hai tầng và bảo vệ tính công bằng khi đối chứng các mức thích ứng, kiến trúc áp đặt ba nguyên tắc bất biến:

1. **Global Contract là chỉ-đọc (*Immutable*) ở Tầng Micro:** Toàn bộ ràng buộc kiến trúc (`CON-n`), giao diện công khai (`API-n`), mô hình dữ liệu dùng chung (`DM-n`), ngăn xếp công nghệ (`tech_stack`) và hợp đồng vận hành/kiểm thử (`runtime_contract`) được chốt một lần ở Tầng Macro và truyền xuống Tầng Micro dưới dạng hợp đồng chỉ-đọc. Các tác nhân ở tầng Micro không được tự ý thay đổi hợp đồng dùng chung làm phá vỡ các tác vụ phía sau.
2. **Cắt lát ngữ cảnh tất định bằng mã Python (*Deterministic Context Slicing*):** Tác nhân `ProjectManager` không tự sao chép lại nội dung đặc tả cho từng tác vụ (dễ thiếu sót hoặc sinh ảo giác) mà chỉ liệt kê danh sách mã định danh tham chiếu (`acceptance_criteria_ids`, `module_ids`, `api_contract_ids`, `data_model_ids`, `constraint_ids`, `nfr_ids`). Mã Python thuần ở bước hậu xử lý sẽ cắt đúng lát `context_slice` tương ứng.
3. **Bảo toàn không gian thích ứng của `L2–L4` nhờ phân tách cấp trừu tượng:** Tầng Macro giải quyết bài toán ở **cấp sản phẩm** (cần xây dựng cái gì, kiến trúc tổng thể nào, chia thành những tác vụ nào), trong khi các vai trò ở Tầng Micro (`Analyst`, `Planner`, `Coder`, `Tester`, `Reviewer`, `Security Reviewer`) làm việc hoàn toàn ở **cấp mã nguồn thực tế** trên kho mã `repo_{i-1}`. Nhờ ranh giới này, `L2` vẫn có thể lược bỏ động `Analyst` hoặc `Planner` đối với các tác vụ đơn giản, còn `L3/L4` kích hoạt đầy đủ hoặc mở rộng vai trò khi tác vụ có độ phức tạp hoặc rủi ro cao.

### Chuỗi truy vết artifact và phân tách ranh giới vai trò

Mọi thực thể sinh ra trong hệ thống đều mang định danh tường minh tạo thành chuỗi truy vết xuyên suốt từ yêu cầu gốc đến mã nguồn và kiểm thử (Bảng 5.1). Bảng 5.2 làm rõ ranh giới trách nhiệm giữa các cặp vai trò dễ gây nhầm lẫn giữa hai tầng.

| Tầng | Thành phần | Artifact đầu ra | Định danh & Nội dung cốt lõi |
|---|---|---|---|
| Macro | `Clarifier` | `clarification.json`, `coverage.json` | Câu hỏi `Q1..Qn` (kèm cờ `assumed`), độ phủ 10 nhóm Spec Kit. |
| Macro | `BusinessAnalyst` | `ba_spec.json` / `.md` | `F-n`, `SC-n`, `ENT-n`, `UF-n`, `FR-n`, `FR-n.ACm` (`automated`/`manual`), `NFR-n` (gắn `feature_ids`), `INT-n`, `OQ-n`. |
| Macro | `SolutionArchitect` | `solution_architecture.json` / `.md` | `TechStack`, danh sách tệp dự kiến, `MOD-n` (DAG), `DM-n`, `API-n`, `ExternalIntegrationSpec` cho từng `INT-n`, `SecurityArchitecture`, `RuntimeContract`, `CON-n`, `ADR-n`. |
| Macro | `ProjectManager` | `tasks.json` / `.md` | DAG tác vụ `T1..Tn`, `execution_order` (Kahn topo), `env_examples`, `startup_guides`, Global Contract và `context_slice`. |
| Micro | `RequirementAnalyzer` | `requirement_profile.json` / `.md` | Vector 4 điểm `(C, T, S, A)` thang 1–5 kèm `factors`, `evidence`, `confidence` cho từng $T_i$. |
| Micro | `AdaptivityController` | `level_decision` (trong `state.json`) | Mức chọn `L1/L2/L3`, topology, `rule_matched` và `rationale` giải trình được. |
| Micro | `MAS + Task Gate` | `repo_i`, `handoff_notes`, `state.json` | Bản vá mã nguồn, báo cáo kiểm thử, báo cáo rà soát, kết quả hồi quy `test_command` và `HandoffNote` cho tác vụ kế tiếp. |

*Bảng 5.1: Chuỗi artifact và định danh truy vết xuyên suốt giữa Tầng Macro và Tầng Micro.*

| Cặp vai trò | Tầng Macro (`pre_executor`, cấp sản phẩm) | Tầng Micro (`L1–L4`, cấp mã nguồn cho $T_i$) |
|---|---|---|
| **BA vs Micro Analyst** | Chốt **WHAT** ở cấp nghiệp vụ: tính năng `F-n`, luồng `UF-n`, yêu cầu `FR-n` và kịch bản `FR-n.ACm`. Không soi chi tiết cấu trúc mã. | Chốt **WHERE & CODE CONTEXT**: đọc `repo_{i-1}` để neo đường dẫn/symbol thực tế (`code_context`), phát hiện xung đột với code từ $T_1 \dots T_{i-1}$ (`conflicts`) và ghi giả định cục bộ (`assumptions`). |
| **SA vs Micro Design** | Chốt **Global Contract bất biến**: ngăn xếp công nghệ, tách gói BE/FE, ranh giới `MOD-n`, `DM-n`, `API-n`, đặc tả tích hợp ngoài, `CON-n`, `ADR-n`. | Chốt **Local Design trong $T_i$**: tổ chức lớp, hàm nội bộ và cách tích hợp vào mã hiện có mà không phá vỡ bất kỳ hợp đồng toàn cục nào. |
| **PM vs Micro Planner** | Phân rã DAG tác vụ $T_1 \dots T_n$ phủ 100% AC `automated` và `MOD-n`, tách bạch tác vụ BE/FE, bảo đảm tính kiểm thử được tại thời điểm chạy $T_i$. | Lập kế hoạch 1–6 bước cài đặt mức tệp cho `Coder` (`steps[].files`, `steps[].ac_ids` phủ 100% AC của $T_i$, chữ ký cục bộ `interface_contracts` nếu cần); không lập bước tạo tệp test (do `Tester` sở hữu). |

*Bảng 5.2: Phân tách ranh giới trách nhiệm giữa các cặp vai trò Tầng Macro và Tầng Micro.*

---

## 5.2. Thiết kế Tầng 1 — Macro (`raac.pre_executor`)

### 5.2.1. Chuỗi bốn luồng đặc tả nối tiếp (`Clarifier → BA → SA → PM`)

Tầng Macro vận hành tuần tự bốn luồng độc lập, lưu trữ toàn bộ trạng thái và artifact tại `<workspace>/.raac/pre_executor/`. Mọi luồng đều hỗ trợ hai chế độ kho mã nguồn (`workspace_mode`): `greenfield` (kho mã rỗng) và `brownfield` (kho mã đã có tệp — khi đó tác nhân sử dụng các công cụ chỉ-đọc `list_files`, `search_repo`, `read_file` để đối chiếu hiện trạng trước khi đề xuất).

1. **Clarifier (`clarify`):** Quét yêu cầu ban đầu (`request.md`) theo **10 nhóm độ phủ** chuẩn Spec Kit (`functional_scope`, `domain_data`, `ux_flow`, `quality_attributes`, `integrations`, `edge_cases`, `constraints`, `terminology`, `completion_signals`, `open_items`), đánh giá trạng thái từng nhóm thuộc tập `{clear, partial, missing, not_applicable, deferred}`. Ở mỗi vòng (tối đa `max_clarify_rounds = 5` vòng), tác nhân đặt tối đa 5 câu hỏi có tác động lớn nhất tới sản phẩm (ưu tiên trắc nghiệm 2–5 lựa chọn kèm `default_answer` khuyến nghị và giải thích `why`), không lặp lại câu đã hỏi và không đi sâu vào chi tiết thư viện/framework. Luồng chỉ đánh dấu `complete = true` khi không còn nhóm `missing` và các luồng lõi/vòng đời dữ liệu đã đủ rõ. Hỗ trợ cả chế độ hỏi đáp tương tác lẫn chế độ tự động chấp nhận khuyến nghị (`--auto-assume`).
2. **Business Analyst (`business_analyst`):** Chuyển đổi `request` và kết quả làm rõ thành đặc tả nghiệp vụ đầy đủ `ba_spec.json` chỉ tập trung vào **cái gì (WHAT)** mà không chọn công nghệ. Cấu trúc đặc tả kết hợp EARS (cho mô tả `FR-n`), Gherkin Given/When/Then (cho `FR-n.ACm`) và chuẩn chất lượng ISO/IEC 25010 (cho `NFR-n` kèm `compliance`). Mọi quy tắc nghiệp vụ và trường hợp biên đều được viết thành `AC` gắn trực tiếp vào `FR-n`, đồng thời phân loại rõ `verification ∈ {automated, manual}` để chỉ các tiêu chí kiểm thử tự động được giao cho đội kỹ thuật ở bước sau. Các mục `NFR-n`, `INT-n` và `OQ-n` (tối đa 5 câu hỏi mở) đều được gắn `feature_ids` để phục vụ cắt lát ngữ cảnh.
3. **Solution Architect (`solution_architect`):** Dựa trên `ba_spec` đã duyệt và danh sách công cụ đã cài sẵn trên máy đích (`local_toolchains`), chốt một lần cho toàn sản phẩm: ngăn xếp công nghệ (`tech_stack`), danh sách tệp dự kiến ở trạng thái cuối (`files`), đồ thị mô-đun không chu trình (`MOD-n`), mô hình dữ liệu dùng chung (`DM-n`), hợp đồng giao diện (`API-n`), kiến trúc bảo mật (`security_architecture`), ràng buộc kiến trúc (`CON-n` gắn `basis`), quyết định kiến trúc (`ADR-n`) và hợp đồng vận hành/kiểm thử (`runtime_contract` gồm `runtime_versions` dạng dải tương thích, `runnable_components`, `env_vars`, `test_command`). Với các hệ thống có cả backend và frontend, thiết kế bắt buộc tách riêng hai gói độc lập, chọn một bộ UI kit thống nhất, đặc tả cấu trúc thư mục test chuẩn mực (*idiomatic*) và chỉ định nhà cung cấp cụ thể cùng chiến lược mock test không gọi mạng thật cho mọi tích hợp ngoài `INT-n`.
4. **Project Manager (`project_manager`):** Phân rã công việc thành đồ thị DAG các tác vụ `T1..Tn` sao cho mỗi tác vụ là một lát cắt gắn kết có thể triển khai và kiểm thử độc lập trong một phiên agent. Các quy tắc thiết kế trọng yếu gồm: (i) **mỗi AC `automated` thuộc về đúng một tác vụ**, AC `manual` không giao cho tác vụ nào; (ii) **mọi `MOD-n` xuất hiện trong ít nhất một tác vụ**; (iii) **khả năng kiểm thử tại thời điểm làm tác vụ** — mọi AC giao cho $T_i$ phải kiểm chứng được end-to-end chỉ bằng các mô-đun/API đã tồn tại trong $T_i$ và các tổ tiên `depends_on` (tránh deadlock phạm vi); (iv) **tách bạch tác vụ Backend và Frontend** thành các cặp tương ứng; (v) gán đầy đủ `env_examples` và `startup_guides` cho tác vụ đầu tiên đưa chúng vào hệ thống; và (vi) **không chấm điểm độ khó hay chọn mức điều phối** (nhiệm vụ này thuộc về `RequirementAnalyzer` và `Controller`).

### 5.2.2. Cơ chế Cổng duyệt khóa băm `SHA-256` và Kiểm tra toàn vẹn

Trước khi bản nháp của bất kỳ luồng Macro nào được trình người dùng phê duyệt, hệ thống chạy bộ kiểm định tất định bằng mã Python (`_checks.py`) để kiểm tra hàng loạt ràng buộc cấu trúc và nghiệp vụ: tính duy nhất của mã định danh, không tồn tại tham chiếu treo, đường dẫn tệp tương đối dạng POSIX (không chứa `\` hay `..`), không có chu trình phụ thuộc trong `MOD-n` và `T1..Tn` (`find_cycle`), độ phủ 100% AC `automated` và mô-đun, cũng như sự khớp nhất của `env_vars` tích hợp ngoài. Nếu vi phạm, hệ thống tự động đưa danh sách `rule_violations` cùng `previous_output` cho tác nhân sửa lại trong giới hạn `max_flow_retries = 2` lần.

```mermaid
stateDiagram-v2
    [*] --> missing : Chưa chạy flow
    missing --> draft : Sinh bản nháp hợp lệ qua _checks.py
    draft --> draft : Người dùng góp ý (revise + user_feedback)
    draft --> approved : Người dùng Approve (ghi SHA-256 vào approvals.json)
    approved --> stale : File artifact bị chỉnh sửa thủ công (lệch SHA-256)
    approved --> draft : Chạy lại flow hoặc flow đứng trước bị sửa (invalidate_from)
    stale --> approved : Kiểm tra & Approve lại
```
*Hình 5.2: Máy trạng thái Cổng duyệt khóa băm `SHA-256` cho từng luồng Tầng Macro.*

Cơ chế cổng duyệt (`gate.py`) thực thi hai bảo đảm mạnh:
- **Khóa điều kiện tiên quyết:** Một luồng chỉ được phép chạy (`can_run`) khi toàn bộ các luồng đứng trước đều ở trạng thái `approved` và mã băm `SHA-256` hiện tại của tệp artifact khớp đúng với giá trị lưu trong `approvals.json`.
- **Tự động vô hiệu hóa dây chuyền (`invalidate_from`):** Khi người dùng yêu cầu chỉnh sửa hoặc chạy lại một luồng trước (ví dụ sửa `ba_spec.json`), cổng duyệt lập tức hủy trạng thái duyệt của chính luồng đó và mọi luồng đứng sau (`solution_architect`, `project_manager`), ngăn chặn tuyệt đối việc chạy Tầng Micro trên bộ đặc tả không nhất quán. Khi duyệt bước cuối cùng (`project_manager`), cổng duyệt tự động đảm bảo kho mã có `.gitignore` chuẩn và khởi tạo repo Git (`ensure_git_repo`) nếu chưa có, giúp Tầng Micro tách bản vá sạch khỏi thư mục build/phụ thuộc.

### 5.2.3. Cắt lát ngữ cảnh tất định (*Deterministic Context Slicing*)

Sau khi bản nháp `ProjectManagerOutput` vượt qua mọi kiểm định, bước hậu xử lý bằng mã Python tính thứ tự thực thi tất định `execution_order` theo thuật toán sắp xếp topo Kahn (ưu tiên theo chỉ số số học của ID tác vụ để bảo đảm tái lập), tự suy ra `feature_ids` và `fr_ids` từ `acceptance_criteria_ids`, đồng thời trích xuất lát cắt `context_slice` gọn nhẹ từ `ba_spec.json` và `solution_architecture.json` cho từng tác vụ $T_i$. Cách tiếp cận này bảo đảm **độ chính xác 100%** (không lệ thuộc khả năng sao chép của LLM) và cắt giảm đáng kể dung lượng ngữ cảnh đưa xuống `RequirementAnalyzer` cũng như Tầng Micro.

---

## 5.3. Thiết kế Requirement Analyzer (`raac.ra`) và Rubric 4 trục v1.0

### 5.3.1. Cơ chế phân tích Just-in-Time và Ranh giới trực giao 4 trục

**Requirement Analyzer (`raac.ra`)** đóng vai trò cầu nối trực tiếp giữa Kỹ thuật Yêu cầu và Điều phối Đa tác nhân thích ứng. Khác với các hệ thống chấm độ khó bằng một nhãn đơn lẻ (*dễ / trung bình / khó*), RAAC biểu diễn đặc trưng mỗi tác vụ $T_i$ bằng một vector bốn chiều trực giao theo **Rubric chính thức v1.0 (`RAAC_Official_4Axis_Rubric_v1.0.md`)**:

$$\mathbf{r}_i = (C_i, T_i, S_i, A_i) \in \{1, 2, 3, 4, 5\}^4$$

Toàn bộ bốn trục đều được định nghĩa **cùng chiều tăng dần mức độ khó hoặc rủi ro** (1 = rất thấp, 5 = rất cao) và có ranh giới tách biệt rõ ràng (Bảng 5.3) để ngăn hiện tượng một trục cao kéo các trục khác lên theo. Đặc biệt, trục **Testability (`T`)** đo lường *độ khó khi kiểm chứng tác vụ đã được hiện thực đúng và đủ* (khả năng quan sát, tái lập, phụ thuộc ngoài, tính bất định, test oracle), hoàn toàn tách biệt với *độ khó kỹ thuật khi cài đặt* của trục **Complexity (`C`)**.

| Trục (`1–5`) | Câu hỏi cốt lõi | Nhóm yếu tố đánh giá chuẩn (`AXIS_FACTORS`) | Ranh giới loại trừ |
|---|---|---|---|
| **Complexity (`C`)** | Khó về kỹ thuật/tổ chức để hiện thực đúng đến đâu? | `scope_of_impact`, `io_complexity`, `business_logic`, `dependencies`, `actors_flows`, `integration`, `concurrency`, `data_entities`, `nfr_interaction`, `technical_uncertainty`, `domain_knowledge`, `compliance` | Không tính độ khó kiểm thử, rủi ro bảo mật, tác động kiến trúc. |
| **Testability (`T`)** | Khó để kiểm chứng đã đúng và đủ đến đâu? (`1` = dễ tự động hóa tất định → `5` = thiếu oracle / bất định cao) | `measurability`, `weak_phrases`, `acceptance_criteria`, `observability`, `reproducibility`, `test_dependencies`, `determinism`, `test_space`, `subjectivity`, `test_oracle`, `test_tooling` | Không tính độ khó cài đặt, rủi ro bảo mật. |
| **Security (`S`)** | Tác động đến bảo mật, quyền truy cập, dữ liệu nhạy cảm và bề mặt tấn công đến đâu? | `data_sensitivity`, `attack_surface`, `authentication`, `authorization`, `data_integrity`, `privacy`, `threat_exposure`, `auditability`, `trust_boundaries`, `compliance`, `cia_impact`, `security_control` | Không tính độ phức tạp cài đặt hoặc tác động kiến trúc thuần túy. |
| **Architecture Impact (`A`)** | Thay đổi cấu trúc, ranh giới mô-đun, hợp đồng API/DB và khả năng đảo ngược đến đâu? | `system_structure`, `system_boundary`, `data_architecture`, `integration_middleware`, `deployment_infra`, `quality_attributes`, `crosscutting`, `architectural_decision`, `business_value_risk`, `stakeholder_impact`, `reversibility` | Không tính công sức lập trình hoặc rủi ro bảo mật thuần túy. |

*Bảng 5.3: Tóm tắt Rubric 4 trục chính thức v1.0 (`RAAC_Official_4Axis_Rubric_v1.0`).*

Về thiết kế vận hành, `RequirementAnalyzer` hoạt động theo mô hình **Just-in-Time không sử dụng công cụ đọc tệp (`tools: []`)**: toàn bộ văn bản Rubric được nhúng cố định trong system prompt (đồng bộ tự động bằng lệnh `sync-rubric`) nhằm tối ưu hóa bộ nhớ đệm tiền tố (*prompt prefix cache*) giữa các tác vụ, còn dữ liệu đầu vào chỉ gồm lát cắt `task`, `dependencies`, `spec_context` và `architecture_context` đã trích xuất sẵn. Kết quả phân tích được lưu cache tại `.raac/ra/requirement_profile.json` kèm dấu vết đầu vào và tự động đánh dấu cũ (*stale*) để chấm lại nếu đặc tả hoặc kiến trúc thay đổi.

### 5.3.2. Hợp đồng đầu ra và Kiểm tra tính hợp lệ

Đầu ra của `RequirementAnalyzer` phải thỏa mãn lược đồ Pydantic nghiêm ngặt (`RequirementProfileOutput`, `extra="forbid"`): mỗi trục là một đối tượng `AxisScore` bắt buộc có `score` (số nguyên trong $[1, 5]$), `factors` (ít nhất 1 khóa hợp lệ thuộc đúng danh sách `AXIS_FACTORS` của chính trục đó — ngăn mô hình gán nhầm yếu tố chéo trục), `evidence` (dẫn chứng cụ thể nêu mã yêu cầu, thực thể hoặc mô-đun) và `confidence` (độ tin cậy trong $[0.0, 1.0]$). Trường `task_id` không để mô hình tự điền mà do mã nguồn gán khi lưu nhằm tránh sai lệch định danh. Khi đầu ra vi phạm schema hoặc sai trục yếu tố, hệ thống kích hoạt cơ chế chạy lại kèm `rule_violations` trong giới hạn `max_flow_retries = 2` (cấu hình tại `configs/ra.yaml`).

---

## 5.4. Thiết kế Orchestration và Adaptivity Controller RAAC v1

### 5.4.1. Bộ điều khiển dựa trên luật (`raac-v1-rules`)

Bộ điều khiển thích ứng **RAAC v1** (`raac.orchestration.controller`) được thiết kế dưới dạng một **hàm thuần tất định** `decide(profile, rules, force_level, topology_override, hub_mode_override)` ánh xạ trực tiếp vector 4 trục $(C, T, S, A)$ sang quyết định điều phối `LevelDecision`. Cấu hình ngưỡng được phiên bản hóa tại `configs/orchestration.yaml` (`controller.version = raac-v1-rules`) và được Pydantic kiểm định chặt điều kiện bất biến `l1_max_axis < l3_min_max_axis` và `l1_max_sum < l3_min_sum` để bảo đảm các vùng quyết định hoàn toàn rời nhau (Bảng 5.4).

| Điều kiện đầu vào | Mức chọn | Topology / Hub mặc định | Mã luật (`rule_matched`) |
|---|---|---|---|
| Truyền cờ đối chứng `--force-level` | Theo cờ ép (`L1/L2/L3/L4`) | Theo `topology_override` (nếu `L3`, mặc định `star` / `llm`) | `forced_override` |
| $\max(C,T,S,A) \le 2$ **và** $C+T+S+A \le 6$ | **L1** | `fixed-workflow` | `l1_simple` |
| $\max(C,T,S,A) \ge 4$ **hoặc** $C+T+S+A \ge 12$ | **L3** | `star` (`hub_mode: llm`) | `l3_high_risk` |
| Các trường hợp còn lại | **L2** | `linear-routed` | `l2_moderate` |

*Bảng 5.4: Bảng luật ánh xạ từ Requirement Profile `(C, T, S, A)` sang mức điều phối trong RAAC v1.*

Mọi quyết định trả về đều đi kèm đầy đủ `profile`, `profile_max`, `profile_sum`, `rule_matched`, `rationale` (chuỗi diễn giải bằng ngôn ngữ tự nhiên) và `controller_version`, đáp ứng trực tiếp yêu cầu **tính giải thích (*Explainability*)**. Ngoài ra, khi cờ `--force-level` được bật mà không cần hồ sơ 4 trục, hệ thống cho phép bỏ qua bước gọi `RequirementAnalyzer` để tiết kiệm chi phí trong các kịch bản chạy đối chứng cố định (`all-L1`, `all-L2`, `all-L3`).

### 5.4.2. Vòng lặp thực thi DAG, Micro Prompt, Task Gate và Chính sách dừng an toàn

Vòng lặp điều phối trọn vòng đời Macro → Micro (`run_pipeline`) được mô tả hình thức tại Thuật toán 5.1, tích hợp bốn cơ chế bảo vệ kỹ thuật quan trọng:

1. **Snapshot kho mã nguồn thông minh và Micro Prompt có cấu trúc (`context.py`):** Trước khi kích hoạt MAS cho tác vụ $T_i$, hàm `snapshot_repo()` quét cây tệp hiện có (loại bỏ `.raac/`, tệp bí mật `.env*`/`*.key`/`*.pem` và thư mục build/cache), phân loại các tệp đích đã tồn tại (`existing_target_files`) so với chưa tạo (`missing_target_paths`), đồng thời **tự động phát hiện các tệp migration đánh số** (ví dụ Flyway `V12__*.sql` hay `0003_*.sql`) để báo `next_free_version`, tránh đụng độ số phiên bản giữa các tác vụ liên tiếp. Kết hợp cùng `HandoffNote` của các tác vụ tiền đề trong `depends_on`, cơ chế này khắc phục hiện tượng *kế hoạch bị lạc hậu (Plan Staleness)*.
2. **Task Gate kiểm định hồi quy không gọi shell (`gate.py`):** Sau khi MAS kết thúc với `status = completed` và `verdict = PASS`, Task Gate phân tích chuỗi `global_runtime_contract.test_command` thành các bước độc lập theo toán tử `&&` nằm ngoài dấu ngoặc (cho phép chuỗi kiểm thử đa gói như `cd backend && mvn test && cd ../frontend && npm test`), sau đó `parse_test_command()` tách từng bước thành mảng tham số `argv` và thực thi trực tiếp qua `LocalExecutor` mà **không gọi shell**. Mọi toán tử hoặc ký tự nguy hiểm ngoài ngoặc (`;`, `|`, `<`, `>`, `$(`, backtick, xuống dòng không bọc ngoặc) đều bị từ chối với trạng thái `invalid_command`. Trên Windows, hệ thống tự động ánh xạ wrapper `./mvnw → mvnw.cmd` và `./gradlew → gradlew.bat` khi kho mã hỗ trợ.
3. **Kiểm tra biến môi trường trước thực thi (`envvars.py`):** Trước khi chạy tác vụ, hệ thống quét các placeholder biến môi trường thiếu giá trị mặc định trong cấu hình dự án và đối chiếu với `.env` của workspace (được loại trừ khỏi log/requirement) để yêu cầu người dùng bổ sung kịp thời.
4. **Chính sách dừng an toàn và Khóa toàn vẹn `resume` (`store.py`):** Nếu MAS hoặc Task Gate thất bại, bộ điều phối không tiếp tục chạy các tác vụ phụ thuộc trên nền mã nguồn hỏng mà lưu đầy đủ `TaskAttempt` vào `.raac/orchestration/state.json`, cập nhật báo cáo `summary.md` (tách bạch chi phí 3 lớp `Macro | RA | Micro`) và dừng an toàn. Khi người dùng chạy tiếp (`resume`), hệ thống đối chiếu `tasks_sha256`, `registry/VERSION`, mã băm các tệp cấu hình hiệu lực và `force_level`; bất kỳ sai lệch nào đều bị chặn để bảo đảm tính nhất quán thực nghiệm.

```text
Thuật toán 5.1: Vòng lặp điều phối Macro → Micro (run_pipeline trong RAAC v1)
--------------------------------------------------------------------------------
Đầu vào : Workspace đã duyệt Macro (tasks.json, approvals.json),
          cấu hình orchestration.yaml, cờ tùy chọn force_level
Đầu ra  : Trạng thái hoàn tất DAG (state.json), mã nguồn cập nhật và summary.md

1. Kiểm tra cổng duyệt Macro (SHA-256), tasks_sha256 và provenance cấu hình
   (chặn với OrchestrationStateError nếu phát hiện lệch khi resume).
2. Với mỗi tác vụ T_i theo thứ tự topo trong tasks.json["execution_order"]:
   a. Nếu T_i đã ở trạng thái passed hoặc nằm trong danh sách skip -> tiếp tục T_{i+1}.
   b. Kiểm tra điều kiện tiên quyết: mọi tác vụ trong T_i.depends_on phải đã passed.
   c. profile_i  <- RA.analyze(T_i)             // Dùng cache nếu chưa stale -> (C, T, S, A)
   d. decision_i <- Controller.decide(profile_i, rules, force_level)
   e. snapshot   <- snapshot_repo(workspace)    // Lọc .raac/, .env*, secret; dò migrations
   f. prompt_i   <- build_micro_prompt(T_i, GlobalContract, context_slice_i,
                                       snapshot, handoff_notes)
   g. mas_res    <- run_local(prompt_i, decision_i)  // Tạo run_id mới, reset memory
   h. Nếu mas_res.status == "completed" VÀ mas_res.verdict == "PASS":
        gate_res <- run_task_gate(global_runtime_contract.test_command)
        Nếu gate_res.passed == True:
            Trích xuất & lưu HandoffNote của T_i;
            Cập nhật state.json (passed) và summary.md (Macro | RA | Micro);
            Tiếp tục T_{i+1}.
   i. Ghi nhận TaskAttempt thất bại vào state.json, cập nhật summary.md và dừng an toàn;
      Trả về FAILED.
3. Trả về COMPLETED.
```

---

## 5.5. Kiến trúc Core dùng chung và Agent Harness 4 Layer

### 5.5.1. Tổng quan Agent Harness 4 Layer và Tách biệt Trạng thái

Nhằm vận hành tin cậy nhiều vai trò tác nhân trên nhiều mức điều phối khác nhau mà vẫn bảo đảm tính tái lập và kiểm soát an toàn, RAAC áp dụng nguyên lý **tách biệt hoàn toàn hai lớp trạng thái**:
- **Trạng thái điều phối liên tác nhân (*Collaboration State*):** Thuộc `Collaboration Engine` trên LangGraph (trình bày ở Mục 5.7), quản lý luồng chuyển giao giữa các vai trò, vòng lặp phản hồi và phán quyết tổng thể của phiên chạy.
- **Trạng thái vòng đời nội bộ từng tác nhân (*Agent Harness 4 Layer*):** Bọc quanh từng lần kích hoạt (*activation*) của một tác nhân đơn lẻ, được tổ chức thành bốn tầng chức năng (Hình 5.3) và ánh xạ trực tiếp sang các thành phần Core dùng chung:
  - **Layer 1 – Interface & Lifecycle (`layer1_lifecycle/`):** Quản lý vòng lặp thực thi nội bộ, máy trạng thái 6 trạng thái, điểm khôi phục SQLite WAL và cổng phê duyệt (trình bày tại Mục 5.5.2 và 5.5.6).
  - **Layer 2 – Intelligence Core (`layer2_core/`):** Quản lý ghép prompt động, ngoại hóa tệp ngữ cảnh, đo lường ngữ cảnh, bộ nhớ ngắn hạn cô lập và tóm tắt lịch sử bảo toàn bộ nhớ đệm (tách thành mục độc lập tại **Mục 5.6**).
  - **Layer 3 – Execution & Security (`layer3_execution/`):** Điều phối gọi công cụ, thực thi cục bộ hoặc sandbox, bộ lọc guardrails và kiểm soát chi phí/thời hạn (trình bày tại Mục 5.5.4).
  - **Layer 4 – Protocol Connectors (`layer4_connectors/`):** Cung cấp giao diện mở rộng ngoại vi gồm giao diện chuẩn `base.py`, bộ điều hợp `mcp_client.py` tối thiểu khi cần công cụ ngoài và `a2a_connector.py` giữ ở mức stub để không mở rộng phạm vi giao thức trong giai đoạn ĐACN.

```mermaid
flowchart TB
    CE["Collaboration Engine (LangGraph — src/raac/collaboration/)\nĐiều phối liên tác nhân: L1 Fixed · L2 Routing · L3 (chain / review_loop / star) · L4 Team Formation\nTrạng thái cộng tác riêng (CollaborationState / ChainState)"]
    L1["Layer 1 — Interface & Lifecycle (Mục 5.5.2, 5.5.6)\nAgentRunner (Reason–Decide–Act–Observe–Finalize) · StateMachine 6 trạng thái · SQLite WAL Checkpoint · Approval Gate"]
    L2["Layer 2 — Intelligence Core (Mục 5.6 — Quản lý ngữ cảnh)\nPromptHydrator · Context Files (.raac/context/) · Context Metrics · Short-term Memory · LLM Context Summary (T4) · RAG/Long-term (tắt/stub)"]
    L3["Layer 3 — Execution & Security (Mục 5.5.4)\nToolOrchestrator · LocalExecutor / DockerSandbox / WASM (stub) · Guardrails (Secret Redaction) · CostControl (Budget / Call Cap / Deadline)"]
    L4["Layer 4 — Protocol Connectors\nGiao diện mở rộng ngoại vi: base.py · mcp_client.py (tối thiểu) · a2a_connector.py (stub)"]
    CORE["Dịch vụ Core ngang hàng (Mục 5.5.3, 5.5.5)\nLLM Client tách Reasoning/Decision · Agent Registry (VERSION) · JSONLTrace & Provenance"]

    CE <--> L1
    L1 <--> L2
    L2 <--> L3
    L3 <--> L4
    L1 -.-> CORE
    L2 -.-> CORE
    L3 -.-> CORE
```
*Hình 5.3: Kiến trúc Agent Harness 4 Layer bọc quanh từng tác nhân, tách biệt với Collaboration Engine và nối với các dịch vụ Core dùng chung.*

### 5.5.2. Agent Lifecycle *(Layer 1)*

Mỗi lần một vai trò được kích hoạt, `AgentRunner` thực thi một đồ thị vòng lặp LangGraph riêng (`event_loop.py`) gồm năm pha tuần tự có điều kiện: **`reason → decide → act → observe → finalize`**. Pha hiện tại được lưu bền vững vào checkpoint, cho phép khôi phục đúng điểm dừng mà không thực thi lại các công cụ đã có biên nhận (*receipt*).

Song song với năm pha thực thi là máy trạng thái hữu hạn `StateMachine` (`state_machine.py`) gồm đúng **6 trạng thái**: `IDLE`, `PLANNING`, `EXECUTING_TOOL`, `WAITING_HUMAN_APPROVAL`, `FAILED` và `COMPLETED`. Mọi chuyển trạng thái đều đi qua bảng cạnh hợp lệ (`EDGES`); chuyển trạng thái bất hợp lệ bị từ chối với `InvalidTransition` và ghi nhận sự kiện `lifecycle_transition_rejected`.

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> PLANNING
    PLANNING --> EXECUTING_TOOL : Tool tự động / auto-approve
    PLANNING --> WAITING_HUMAN_APPROVAL : Tool cần người dùng duyệt
    WAITING_HUMAN_APPROVAL --> EXECUTING_TOOL : Được chấp thuận
    WAITING_HUMAN_APPROVAL --> FAILED : Từ chối / Hủy
    EXECUTING_TOOL --> PLANNING : Observe xong, còn lượt
    EXECUTING_TOOL --> FAILED : Lỗi thực thi / Guard
    PLANNING --> COMPLETED : Output hợp lệ qua finalize
    PLANNING --> FAILED : Quá max_llm_calls / Budget / Deadline / Lỗi output
    COMPLETED --> [*]
    FAILED --> [*]
```
*Hình 5.4: Máy trạng thái 6 trạng thái của Layer 1 Agent Lifecycle.*

Để tăng độ ổn định trước các phản hồi lỗi định dạng từ LLM, pha `decide` tích hợp **cơ chế phục hồi lỗi đầu ra có giới hạn**: nếu mô hình trả về JSON sai lược đồ, phản hồi rỗng/bị cắt cụt hoặc chèn đánh dấu giả công cụ (DSML) trong khi công cụ bị vô hiệu hóa ở lượt bàn giao, hệ thống cấp tối đa **1 lượt sửa lỗi** trong cùng lần kích hoạt (dùng chung ngân sách token, trần `max_llm_calls` và `deadline`), không bao giờ thực thi đánh dấu giả công cụ. Khi còn lượt cuối, hệ thống chủ động tắt gọi công cụ (`tool_choice = "none"`) để buộc tác nhân trả JSON bàn giao đúng hợp đồng.

### 5.5.3. LLM Client và Model Routing

Phân hệ giao tiếp mô hình (`src/raac/llm/`) được tách thành hai lớp khách hàng chuyên biệt trên nền chung `BaseModelClient`:
- **`ReasoningClient`:** Phục vụ các tác nhân suy luận và sinh mã chuyên sâu (`Analyst`, `Planner`, `Coder`, `Tester`, `Reviewer`, `Security Reviewer` và 4 vai trò Macro). Mặc định kết nối `NineRouterProvider` (chuẩn OpenAI Chat Completions), hỗ trợ đọc luồng SSE UTF-8 tăng dần (`stream=True` cho TUI/WebUI và `stream=False` cho CLI/benchmark), ghép delta tham số tool-call theo chỉ mục và chỉ phát ra lệnh gọi công cụ sau khi nhận đầy đủ tín hiệu kết thúc hợp lệ cùng thống kê `usage`.
- **`DecisionClient`:** Phục vụ các nút ra quyết định có cấu trúc (`Router`, `Hub`, `RequirementAnalyzer`, `Team Lead`), hỗ trợ kết nối `NaceAIProvider` (giao thức SystemOne kèm adapter chuyển đổi ngữ cảnh động theo danh mục vai trò). Khi cấu hình tier `decision` để trống hoặc thiếu API key riêng, hàm `LLMConfig.effective_decision()` tự động lùi an toàn về cấu hình `reasoning` (`fallback_to_reasoning = True`) thay vì gây lỗi xác thực HTTP 401.

Ngoài định tuyến theo tier, hệ thống hỗ trợ **model profile theo từng vai trò** (`configs/llm.yaml`): mỗi vai trò trong Registry tham chiếu `default` hoặc một profile đặt tên (ví dụ `analyst`, `coder`, `reviewer`) kế thừa `temperature`/`max_tokens` nhưng vẫn dùng chung bộ đếm ngân sách toàn phiên chạy. Ba lớp bảo vệ chạy xuyên suốt mọi lời gọi LLM gồm:
1. **Usage Guard (`usage.py`):** Cộng dồn `prompt_tokens`, `completion_tokens` và `cached_tokens` tách biệt theo `(run_id, agent_id, level)`; nếu một lượt gọi kết thúc mà thiếu dữ liệu `usage` hợp lệ, cờ `usage_complete` chuyển `False` và hệ thống chặn các lời gọi tiếp theo để tránh sai lệch hạch toán thực nghiệm.
2. **Retry & Backoff có kiểm soát:** Tự động thử lại có khoảng chờ với lỗi HTTP tạm thời (`408`, `429`, `5xx`), đồng thời có chính sách retry riêng có giới hạn cho lỗi luồng không hoàn chỉnh (`StreamFormatError` / `InvalidStream` hoặc banner lỗi tạm thời từ upstream).
3. **Bắt buộc lọc bí mật:** Mọi khóa API (`SecretStr`) đều được gom qua `all_secrets()` để nạp vào bộ lọc bí mật của tầng ghi vết.

### 5.5.4. Tool Execution, Guardrails và Approval *(Layer 3)*

Mọi tương tác của tác nhân với hệ thống tệp và tiến trình đều đi qua `ToolOrchestrator`:
- **Phân quyền công cụ theo vai trò:** Chỉ các công cụ khai báo trong tệp vai trò của Registry mới được phơi bày và cho phép thực thi (các vai trò đọc như `Analyst`, `Planner`, `Reviewer`, `Security Reviewer`, `Router` chỉ có `list_files`, `search_repo`, `read_file`; riêng `Coder` và `Tester` có thêm `edit_file`, `replace_text`, `delete_file`, `run_command`, `run_tests`; `Hub` và `RequirementAnalyzer` không có công cụ nào).
- **Bảo vệ đường dẫn và thực thi an toàn:** Mọi thao tác đọc/ghi đều chuẩn hóa đường dẫn trong ranh giới workspace, chặn truy cập tệp bí mật (`.env*`, khóa riêng) và thư mục nội bộ `.raac/`. Hệ thống hỗ trợ `LocalExecutor` có giới hạn thời gian và `DockerSandbox` cho kịch bản cần cô lập container (trong khi `wasm_sandbox.py` giữ ở mức stub giao diện).
- **Guardrails và Kiểm soát chi phí (`CostControl`):** Áp dụng đồng thời ba ngưỡng cứng độc lập: tổng ngân sách token của toàn run (`token_limit`), trần số lượt gọi LLM cho từng lần kích hoạt (`max_llm_calls`, ví dụ `Coder` = 25, `Tester` = 15, `Reviewer` = 8), và giới hạn thời gian tường (`wall deadline` / `agent_timeout_seconds`).
- **Cổng phê duyệt (`Approval Gate`):** Trước khi thực thi các công cụ có tác động hệ thống (như `run_command`, `run_tests` hoặc ghi tệp khi bật chế độ kiểm soát), tác nhân chuyển sang trạng thái `WAITING_HUMAN_APPROVAL` gắn với định danh, mã băm lệnh và phiên bản trạng thái. Hỗ trợ hai chế độ: duyệt tương tác trên TUI/WebUI (`Ask each time`) và tự duyệt (`Auto-approve`) cho thực nghiệm tự động.

### 5.5.5. Agent Registry và Handoff

Toàn bộ danh mục **13 vai trò** (6 vai trò core thực thi, 2 vai trò core điều phối `Router`/`Hub`, 4 vai trò `pre_executor`, và 1 vai trò `RequirementAnalyzer`) cùng danh mục công cụ (`registry/tools.yaml`) và các tệp prompt (`registry/prompts/`) được quản lý tập trung dưới phiên bản `registry/VERSION` (hiện tại `0.27.2`). Bộ nạp `registry/loader.py` kiểm định nghiêm ngặt toàn bộ YAML bằng Pydantic strict và sinh bản chụp cấu hình kèm mã băm `SHA-256` cho mỗi phiên chạy.

Thiết kế bàn giao tuân thủ nguyên tắc **tách biệt dữ liệu không tin cậy từ LLM với dữ liệu quan sát tin cậy của runtime (`RoleHandoff`)**:
- **Wire output của mô hình:** Được kiểm định nghiêm ngặt theo hợp đồng JSON riêng từng vai trò (`AnalystOutput`, `PlannerOutput`, `CoderOutput`, `TesterOutput`, `ReviewerOutput`, `RouterOutput`, `HubOutput`), chỉ cho phép trích xuất đối tượng JSON hợp lệ cuối cùng nếu mô hình kèm lời dẫn và từ chối mọi trường dư thừa (`extra="forbid"`).
- **Metadata thực thi của runtime:** Bản vá mã nguồn (`patch`), mã băm bản vá (`patch_hash = SHA256(baseline_ref || "\0" || patch)`), danh sách tệp thay đổi (`repository_changes`) và kết quả chạy kiểm thử thực tế (`status`, `tests_run`, `failed`, `skipped`, `results`) đều do **runtime trích xuất trực tiếp từ workspace và tiến trình `run_tests`**, không bao giờ tin vào lời khai bằng chữ của mô hình.
- **Bộ phán quyết tất định dùng chung (`role_verdicts.py`):** Mọi mức điều phối `L1–L4` dùng chung hai vị từ kiểm định bằng mã nguồn:
  - `tests_passed()` trả về `True` **khi và chỉ khi** `status == "passed"`, `tests_run > 0`, `failed == 0`, `tests_run > skipped` và `patch_hash` khớp bản vá hiện tại.
  - `review_approved()` trả về `PASS` **khi và chỉ khi** `decision == "approve"`, không có nhận xét mức `blocker`, `patch_hash` không bị cũ (*stale*), và (với `Reviewer`) tập `covered_ac_ids` phủ đủ 100% danh mục `ac_catalog`.
  - Cả phiên chạy chỉ đạt `verdict = PASS` khi đồng thời thỏa mãn `tests_passed()` **và** `review_approved()` — phán quyết `approve` của Reviewer không bao giờ ghi đè được kiểm thử thất bại.

### 5.5.6. Checkpoint, Logging và Provenance

- **Checkpoint phân tầng (`checkpoint.py`):** Lưu trạng thái từng bước của Layer 1 vào cơ sở dữ liệu SQLite (`lifecycle.sqlite3`) ở chế độ **WAL** (`Write-Ahead Logging`, `synchronous=NORMAL`) tách biệt theo `run_id`, cho phép khôi phục ngay giữa một phiên kích hoạt agent mà không mất lịch sử công cụ hay biên nhận thực thi.
- **Ghi vết có cấu trúc và lọc bí mật 1 lượt (`tracing.py`):** Mọi sự kiện vòng đời, gọi LLM, gọi công cụ, phán quyết và bộ nhớ đều được ghi dạng JSON Lines (`llm.jsonl`). Trước khi ghi đĩa hoặc đẩy sang giao diện quan sát, toàn bộ tải trọng đi qua bộ lọc `redact_checked()` (biên dịch sẵn biểu thức chính quy, duyệt 1 lượt tránh `deepcopy` tốn kém). Các sự kiện tần suất cao (như `llm_stream_delta`, `checkpoint_timing`, `tool_call_*`) được lược bỏ phần lặp lại metadata `provenance` và nối về lời gọi gốc qua `llm_call_id`, giúp giảm mạnh dung lượng log.
- **Truy vết nguồn gốc (*Provenance*) và đóng băng thực nghiệm:** Mọi bản ghi kết quả đều đóng dấu `registry/VERSION`, phiên bản prompt từng vai trò, mã băm các tệp cấu hình hiệu lực và bản chụp cấu hình đã loại sạch bí mật. Cơ chế `make freeze` tạo ảnh chụp bất biến làm chuẩn đối chiếu cho mọi lần chạy thực nghiệm và ngăn trộn phiên bản khi `resume`.

---

## 5.6. Quản lý Ngữ cảnh *(Layer 2 — Intelligence Core)*

Trong các hệ thống đa tác nhân tương tác nhiều lượt trên kho mã nguồn thật, chi phí token đầu vào chiếm phần lớn tổng chi phí thực thi và có xu hướng tăng theo cấp số nhân nếu ngữ cảnh thay đổi vị trí tiền tố làm hỏng bộ nhớ đệm của nhà cung cấp LLM (*Provider KV / Prefix Cache*). Do đó, Layer 2 được thiết kế chuyên biệt quanh bốn cơ chế sau (Hình 5.5):

```mermaid
flowchart LR
    REQ["Role Request\n(task, global_contract,\nrepo_files, round state)"] --> CF["5.6.2 Context Files\nTách global_contract & repo_files\nra .raac/context/ (chỉ-đọc, có index)"]
    CF --> PH["5.6.1 Prompt Hydration\nSắp xếp 3 tầng ổn định:\nTier 1 (bất biến) -> Tier 2 (artifacts)\n-> Tier 3 (round state)"]
    PH --> CM["5.6.3 Context Metrics\nĐo 5 nhóm token theo họ model\n& tỉ lệ prefix_reuse"]
    CM -->|"<= trigger_tokens"| LLM["Gửi LLM\n(Giữ nguyên prefix -> ăn Prompt Cache)"]
    CM -->|"> trigger_tokens"| CS["5.6.4 LLM Context Summary (T4)\nGiữ head (2 msg) + keep_recent_turns\nTóm tắt đoạn giữa bằng chính model role"]
    CS --> LLM
```
*Hình 5.5: Đường ống chuẩn bị ngữ cảnh, ngoại hóa tệp chỉ-đọc và tóm tắt bảo toàn bộ nhớ đệm tiền tố.*

### 5.6.1. Prompt Hydration và Bộ nhớ ngắn hạn

Mô-đun `prompt_hydrator.py` lắp ráp chuỗi thông điệp gửi LLM theo hai nguyên tắc cốt lõi:
1. **Ranh giới tin cậy tường minh:** Thông điệp hệ thống (`msg[0]`) ghép prompt vai trò từ Registry cùng chỉ dẫn khung bảo mật xác định rõ chỉ `system message`, khai báo công cụ và ghi chú runtime `[Harness note]` là chỉ thị tin cậy; toàn bộ văn bản yêu cầu, tệp kho mã và đầu ra công cụ chỉ là dữ liệu. Đồng thời khuyến khích gộp song song các lệnh gọi công cụ độc lập trong cùng một lượt (tối đa 16 lời gọi/lượt) để giảm số vòng gọi LLM.
2. **Tuần tự hóa tất định theo ba tầng ổn định (`serialize_task_message`) để tối ưu KV-Cache:** Thông điệp nhiệm vụ (`msg[1]`) được sắp xếp khóa từ phần bất biến nhất tới phần thay đổi theo vòng:
   - *Tầng 1 (Bất biến suốt run):* `immutable_contract` (được nhấc lên đầu tiên), định danh `run_id / task_id / work_id`, `output_schema`, `execution_environment`, `context_files`.
   - *Tầng 2 (`artifacts` ổn định dần):* `task → ac_catalog → spec → plan`, xếp trước các báo cáo theo vòng.
   - *Tầng 3 (Trạng thái biến động cuối cùng):* `round`, `incoming_message`, `repository_files`.
   Nhờ bố cục này, giữa các lượt gọi trong cùng một lần kích hoạt, `msg[1]` bất biến từng byte; và giữa các vòng lặp lại của cùng một vai trò, phần đầu dài nhất của yêu cầu vẫn trùng khớp hoàn toàn để tận dụng Prompt Cache.

Song song đó, **bộ nhớ ngắn hạn (`short_term.py`)** cô lập theo đúng `(run_id, task_id, work_id, agent_id, baseline_ref, prompt_version)` và được **đặt lại hoàn toàn sau mỗi `run_id`**. Riêng vai trò `Coder` hỗ trợ `working_notes` (ghi nhận kết luận, giả thuyết đã loại trừ và bước kế tiếp trong giới hạn ngắn) kèm nhật ký bất biến (*journal*) để khi lặp sang vòng sửa lỗi, `Coder` nhớ ngay những gì đã kiểm chứng mà không phải đọc lại toàn bộ lịch sử thô. Bộ nhớ dài hạn (`long_term.py`) và bộ truy xuất (`retriever.py` / RAG) được giữ ở mức giao diện stub và **chủ động tắt** trong thực nghiệm để loại trừ rò rỉ tri thức giữa các lần chạy.

### 5.6.2. Global Contract và Context Files (`.raac/context/`)

Với các dự án vừa và lớn, `global_contract` và danh sách tệp kho mã (`repository_files`) có thể chiếm hàng chục nghìn ký tự nhưng mỗi vai trò ở từng lượt chỉ cần tra cứu một phần nhỏ. Mô-đun `context_files.py` ngoại hóa hai khối dữ liệu lớn này ra các tệp JSON chỉ-đọc trong `.raac/context/<run_id>/<work_id>/` cho các vai trò thuộc chuỗi thực thi (`analyst`, `planner`, `coder`, `tester`, `reviewer`, `security_reviewer`):
- Tệp được xuất theo định dạng tất định mỗi khóa cấp cao hoặc mỗi phần tử danh sách nằm trên một dòng, trả về cho thông điệp nhiệm vụ một **tham chiếu gọn** gồm `path`, mã băm `sha256`, tổng số dòng `lines` và bảng chỉ mục theo mục `sections` (ghi rõ khoảng dòng `[start, end]` và số phần tử `count`).
- Tác nhân chỉ cần đọc đúng khoảng dòng liên quan bằng `read_file` khi cần, trong khi các artifact cốt lõi dùng ở mọi lượt (`spec`, `plan`, báo cáo vòng) vẫn giữ trực tiếp trong thông điệp.
- Thư mục `.raac/context/` luôn bị loại khỏi `snapshot_repo`, `patch`, `list_files` và `search_repo`, và chỉ ghi lại đĩa khi nội dung thay đổi nên giữ nguyên hoàn toàn tiền tố cho bộ nhớ đệm.

### 5.6.3. Context Metrics

Mô-đun `context_metrics.py` cung cấp hệ đo lường kích thước biểu diễn không chứa nội dung nhạy cảm (*content-free metrics*) trước mỗi lời gọi LLM:
- Phân tách kích thước (`chars`, `bytes`, `estimated_tokens`) thành **5 nhóm thông điệp**: `system`, `task_handoff`, `assistant_history`, `tool_results`, `synthesized_context`, cộng thêm nhóm `tool_schemas` và `total`.
- Áp dụng **hệ số ký tự/token hiệu chỉnh theo họ mô hình** (`chars_per_token_for_model`: `2.1` cho Claude/Anthropic trên mã nguồn và tiếng Việt, `3.5` cho GPT/Codex, `3.2` cho Gemini, và `4.0` cho chuẩn mặc định/mock `json-chars-div4-v1`).
- Đo trực tiếp hai chỉ số tái sử dụng ngữ cảnh: `repeated_representation_bytes` (lượng byte biểu diễn lặp lại giữa các lượt) và **`prefix_reuse()`** (tìm kiếm nhị phân độ dài tiền tố byte trùng khớp ngay từ byte đầu tiên giữa lượt trước và lượt hiện tại), cho phép chẩn đoán chính xác nguyên nhân ăn/trượt Prompt Cache.

### 5.6.4. Nén biểu diễn và LLM Context Summary (`T4 Fallback`)

Hệ thống kết hợp hai tầng kiểm soát độ dài hội thoại nhằm cân bằng giữa việc giữ nguyên bằng chứng kỹ thuật và tránh chạm trần cửa sổ ngữ cảnh:

1. **Nén biểu diễn không mất dữ liệu gốc (*Compaction + `observation_ref`*):** Layer 1 luôn bảo toàn nguyên vẹn toàn bộ kết quả quan sát gốc (stdout/stderr, danh sách test) và gắn mã tham chiếu `observation_ref`. Khi bật chính sách nén biểu diễn, chỉ phần trình bày đưa vào lịch sử hội thoại được rút gọn, còn tác nhân có thể đọc phân trang lại bản gốc bất cứ lúc nào thông qua công cụ `read_tool_result` (chỉ đọc trong đúng `run_id`, không thực thi lại lệnh).
2. **Tóm tắt lịch sử bằng LLM bảo toàn Cache (`context_summary.py` — cơ chế T4):** Khi tổng kích thước ước lượng của yêu cầu (`messages + tool_schemas`) vượt ngưỡng `trigger_tokens` (mặc định `300.000` token), hệ thống giữ nguyên `HEAD_MESSAGES = 2` (gồm `system prompt` và `task message`) cùng `keep_recent_turns` lượt gần nhất (mặc định `3`), và thay toàn bộ đoạn lịch sử cũ ở giữa bằng đúng một khối `[Context summary]`. Hai điểm thiết kế then chốt của cơ chế này là:
   - **An toàn cấu trúc gọi công cụ (`summary_cut`):** Điểm cắt luôn rơi chính xác vào đầu một thông điệp `assistant`, bảo đảm không bao giờ tách rời một `tool_call` khỏi các `tool_result` tương ứng.
   - **Tận dụng trọn vẹn Prompt Cache:** Lệnh yêu cầu tóm tắt được nối trực tiếp vào cuối cuộc hội thoại nguyên bản và gửi tới **chính mô hình của vai trò đó** — toàn bộ lịch sử cũ đều nằm trong Prompt Cache của nhà cung cấp, chỉ câu lệnh tóm tắt và đoạn tóm tắt sinh ra là token mới. Nếu hội thoại tiếp tục dài ra về sau, lượt tóm tắt kế tiếp sẽ cập nhật trực tiếp lên `[Context summary]` trước đó thay vì tóm tắt lại từ đầu.

---

## 5.7. Kiến trúc Điều phối Đa tác nhân (`Collaboration Engine`)

Phân hệ `src/raac/collaboration/` xây dựng bốn mức điều phối theo **Thang thích ứng đa mức (`L1–L4`)** trên cùng một bộ hợp đồng vai trò, cùng bộ phán quyết `role_verdicts.py` và cùng khung Agent Harness, tạo cơ sở so sánh công bằng lợi ích biên giữa các mức.

### 5.7.1. L1 — Fixed Workflow (`l1_fixed.py`)

Mức **L1** triển khai một quy trình cố định hoàn toàn (`topology: fixed-workflow`, phiên bản `l1-fixed-v4`) với đúng **5 vai trò cố định** ánh xạ tới Registry: `Requirement Analyst (Analyst) → Planner → Developer (Coder) → Tester → Code Reviewer (Reviewer)`.
- `Requirement Analyst` và `Planner` chạy đúng một lần; nếu kế hoạch không phủ đủ 100% `ac_catalog`, đồ thị dừng ngay với lỗi `incomplete_plan`.
- Cụm `Developer → Tester → Code Reviewer` lặp tối đa `max_rounds = 2` vòng (mỗi vòng tương ứng một bản vá của Developer):
  - Sau `Tester`: nếu kiểm thử thất bại do lỗi mã nguồn sản phẩm (kể cả lỗi thực thi `status = error` có `failure_scope = product`) và chưa hết `max_rounds` → gửi phản hồi rút gọn quay về `Developer`; nếu kiểm thử đạt, hoặc hết vòng, hoặc thất bại thuộc phía test (`failure_scope ∈ {generated_test, test_harness}`) → chuyển sang `Code Reviewer` (tránh đẩy sai lỗi của bộ test về `Developer`).
  - Sau `Code Reviewer`: dừng sớm với `PASS` khi cả `tests_passed` và `review_approved` đều đạt; nếu bị từ chối và còn vòng (không gắn cờ `reject_final`/`stop`) → quay về `Developer`; nếu hết vòng → kết thúc với `REJECT`.

### 5.7.2. L2 — Adaptive Routing (`l2_routing.py`)

Mức **L2** (`topology: linear-routed`, phiên bản `l2-routing-v2`) giữ cố định thứ tự luồng và chính sách vòng lặp như L1, nhưng bổ sung quyền **bật hoặc lược bỏ động các vai trò tùy chọn** từ danh mục 6 vai trò: `Analyst → Planner → Coder → Tester → Security Reviewer → Reviewer`. Trong đó `Coder` và `Tester` là **hai vai trò bắt buộc**, còn `Security Reviewer` là vai trò rà soát chuyên biệt chỉ tập trung vào lỗ hổng bảo mật (để trống `covered_ac_ids`).

Ba cơ chế bảo vệ bằng mã nguồn giúp L2 vừa tiết kiệm chi phí vừa không bỏ sót rủi ro:
1. **Profile Floor (Luật sàn theo hồ sơ 4 trục):** Dựa trên `requirement_profile`, nếu điểm trục đạt ngưỡng (`min_score = 3`) **hoặc** độ tin cậy thấp (`confidence < 0.5`), hệ thống ép buộc giữ các vai trò tương ứng kể cả khi LLM Router lỡ lược bỏ (ghi nhận `floor_overrides`): `C ≥ 3 → Planner`; `T ≥ 3 → Analyst, Reviewer`; `S ≥ 3 → Security Reviewer, Reviewer`; `A ≥ 3 → Planner, Reviewer`.
2. **Late Gate (Cổng cắt muộn sau Tester vòng 1):** Khi `late_gate.enabled = true`, nếu ở vòng 1 mọi kiểm thử đều đạt, bản vá đủ nhỏ ($\le 1$ tệp và $\le 20$ dòng thay đổi), không chạm các đường dẫn nhạy cảm (`auth`, `security`, `crypto`, `permission`, `token`, `password`, `secret`) và `Reviewer` không bị ép bởi Profile Floor → hệ thống cắt bỏ `Reviewer` ngay tại vòng đó để kết thúc sớm với `tests_passed_no_review`.
3. **Fallback an toàn về danh mục đầy đủ:** Nếu lời gọi `Router` gặp lỗi hoặc vi phạm lược đồ `RouterOutput`, hệ thống tự động lùi về chạy đủ toàn bộ danh mục 6 vai trò (`source = fallback_l1`) và ghi vết `routing_fallback`.

### 5.7.3. L3 — Adaptive Collaboration (`l3_collaboration/`)

Mức **L3** giữ danh mục vai trò lõi nhưng mở rộng quyền tự do sang **cấu trúc đồ thị giao tiếp (topology)** và **cơ chế lặp phản hồi đa tầng**, hỗ trợ ba topology cấu hình được trong `configs/levels/l3_collaboration.yaml`:

1. **`chain` (`max_rounds = 3`):** Quy trình tuyến tính có hai nút điều khiển tất định `Check` và `Limit` sau `Tester`. Nếu kiểm thử chưa đạt, `Limit` chỉ cho lặp về `Coder` khi còn vòng, không phải lỗi phía test (`test_side_failure`) và bản vá có tiến triển mới (nếu bản vá vòng sau giống hệt vòng trước → đánh dấu `coder_stalled` / `coder_no_progress` và chuyển thẳng sang `Reviewer` để tránh lặp vô ích).
2. **`chain_review_loop` (`max_rounds = 3` mỗi chu kỳ, `max_review_rounds = 2`):** Mở rộng `chain` bằng vòng phản hồi từ `Reviewer`. Khi `Reviewer` từ chối và còn ngân sách `review_rounds`, hàm `choose_review_feedback_target()` tự động phân tích phản hồi để **định tuyến thông minh**:
   - Quay về **`Planner`** khi phát hiện dấu hiệu lệch cấp kế hoạch/kiến trúc (`category == architecture_consistency`, thiếu bao phủ yêu cầu toàn cục không gắn tệp, hoặc chứa tín hiệu `replan`, `module boundary`, `wrong file layout`, `contract mismatch`, `target_paths`).
   - Quay về **`Coder`** (mặc định) cho các lỗi triển khai cục bộ, bảo mật hoặc trường hợp biên; đồng thời đặt lại bộ đếm `review_cycle_rounds = 0`.
3. **`star` (`hub.mode ∈ {rules, llm}`, `max_dispatches = 12`):** Mọi vai trò lõi sau khi hoàn thành đều báo cáo về nút trung tâm **`Hub`**. Hàm thuần `hub_options()` tính danh sách các vai trò hợp lệ (`allowed`) dựa trên những artifact đã có trong trạng thái cùng một lựa chọn mặc định theo luật — bảo đảm `Hub` LLM không thể gọi vai trò khi thiếu đầu vào tiên quyết hay kéo dài vô hạn. Nếu `Hub` chọn lại `Analyst` hoặc `Planner`, hệ thống đánh dấu `spec_changed`/`plan_changed` và vô hiệu hóa các kết quả test/review cũ; nếu `Hub` trả sai hợp đồng hoặc vượt `allowed`, hệ thống lùi an toàn về lựa chọn mặc định theo luật.

### 5.7.4. L4 — Adaptive Team Formation (`l4_team_formation.py` & `l4_team_policy.py`)

Mức **L4** là bậc cao nhất trong thang thích ứng, bổ sung quyền **tự hình thành đội nhóm mới phát sinh theo đặc thù tác vụ và tái cấu trúc đội hình giữa các vòng**. Khi thiết kế L4, nhóm đã cân nhắc ba phương án tạo vai trò mới:
- *Phương án A (Kho dự bị viết sẵn):* Ổn định nhưng khó phân biệt về bản chất với L2 có danh mục lớn hơn.
- *Phương án B (Tạo vai trò theo khuôn mẫu — **Được chọn**):* Nút `Team Lead` viết phần chuyên môn hóa (*specialization brief* gồm `title`, `mission`, `guidance`), còn **khuôn mẫu (*template*) cố định quyền công cụ, lược đồ đầu ra và vị trí trong đồ thị** — vừa thể hiện đúng năng lực hình thành vai trò phát sinh của L4, vừa bảo toàn hoàn toàn nguyên tắc không để LLM tự tạo graph hay tự cấp quyền tool.
- *Phương án C (Tự do hoàn toàn):* LLM tự định nghĩa quyền công cụ và luồng chạy — rủi ro mất kiểm soát và vi phạm ràng buộc an toàn thực nghiệm.

Theo đó, thiết kế L4 (`l4-team-formation-v1`, `max_rounds = 3`, `max_new_roles = 3`) vận hành theo nguyên tắc **LLM đề xuất — Code kiểm duyệt (`Formation Policy`)**:
- **Ba khuôn mẫu vai trò mở rộng (`TEMPLATES`):** `Advisor` (tư vấn chỉ-đọc), `Specialist Reviewer` (rà soát chuyên sâu một khía cạnh như bảo mật, hiệu năng hoặc hợp đồng dữ liệu) và `Coder` (thay thế lập trình viên theo chuyên môn mới; tại một thời điểm luôn chỉ có đúng một `Coder` hoạt động để tránh xung đột gộp bản vá). Chuyên môn được chèn qua `render_brief()` với quy tắc khóa cứng: *chỉ thu hẹp trọng tâm, không bao giờ ghi đè luật Registry, công cụ, hợp đồng đầu ra hay tiêu chí AC*.
- **Năm kiểm định bắt buộc bằng mã nguồn (`check_team_decision`):** Từ chối mọi quyết định của `Team Lead` vi phạm một trong các bất biến sau: (1) dừng trước khi chạy vòng đầu (`stop_before_first_round`); (2) vượt trần số vai trò mới (`new_role_limit > 3`); (3) sửa đổi nội dung brief của vai trò đã tạo (`brief_changed`); (4) **loại bỏ thành viên đang chặn (`blocking_member_removed`)** — ngăn `Team Lead` "sa thải" Reviewer vừa báo lỗi để ép đạt; (5) thiếu vai trò bắt buộc theo `ProfileFloor` (`profile_role_missing`) hoặc gọi lại `Analyst` mà không gọi lại `Planner` (`planner_not_rerun`).
- **Phạm vi giai đoạn ĐACN:** L4 đã được hoàn thiện đặc tả thiết kế và cài đặt kiểm chứng bằng LLM giả lập (`l4_team_formation.py`, `l4_team_policy.py`), tách biệt hoàn toàn để không làm thay đổi hành vi của `L1–L3`. Việc tích hợp L4 vào bộ điều khiển tự động và đánh giá quy mô lớn bằng LLM thật thuộc kế hoạch giai đoạn Đồ án Tốt nghiệp.

### 5.7.5. So sánh bốn mức điều phối (`L1–L4`)

Hình 5.6 minh họa sự tiến hóa về cấu trúc đồ thị trạng thái qua bốn mức, và Bảng 5.5 tổng hợp so sánh đầy đủ các thuộc tính kỹ thuật của bốn mức điều phối trong hệ thống RAAC.

```mermaid
flowchart LR
    subgraph L1["L1 — Fixed Workflow"]
        direction LR
        A1[Analyst] --> P1[Planner] --> C1[Coder] --> T1[Tester] --> R1[Reviewer]
        T1 -.->|"fail (<=2 vòng)"| C1
        R1 -.->|"reject (<=2 vòng)"| C1
    end

    subgraph L2["L2 — Adaptive Routing"]
        direction LR
        RT[Router + Floor] -.-> A2[Analyst?]
        RT -.-> P2[Planner?]
        RT --> C2[Coder*] --> T2[Tester*]
        T2 -.->|"Late Gate"| SR2[SecRev?]
        SR2 -.-> R2[Reviewer?]
    end

    subgraph L3["L3 — Adaptive Collaboration (Star)"]
        direction TB
        H((Hub\nrules/llm)) <--> S_A[Analyst]
        H <--> S_P[Planner]
        H <--> S_C[Coder]
        H <--> S_T[Tester]
        H <--> S_R[Reviewer]
    end

    subgraph L4["L4 — Team Formation"]
        direction LR
        TL["Team Lead +\nFormation Policy"] -->|"Lập / Đổi đội\n(<=3 vai trò mới)"| TM["Core + Template\n(Advisor / SpecRev / Coder)"]
        TM -.->|"Sau mỗi vòng chưa đạt"| TL
    end
```
*Hình 5.6: So sánh trực quan cấu trúc đồ thị điều phối bốn mức L1, L2, L3 (minh họa topology `star`) và L4.*

| Tiêu chí so sánh | L1 — Fixed Workflow | L2 — Adaptive Routing | L3 — Adaptive Collaboration | L4 — Adaptive Team Formation *(ĐATN)* |
|---|---|---|---|---|
| **Biến tự do** | Không có (cố định hoàn toàn) | Bật / lược bỏ vai trò tùy chọn | Topology (`chain` / `review_loop` / `star`), số vòng phản hồi, điều phối `Hub` | Thêm, bớt, thay vai trò mới phát sinh theo khuôn mẫu giữa các vòng |
| **Danh mục vai trò** | 5 vai trò lõi cố định | Tập con 6 vai trò (bắt buộc `Coder`, `Tester`; có `Security Reviewer`) | 5 vai trò lõi + nút điều phối `Hub` | Vai trò lõi + `Team Lead` + tối đa 3 vai trò mới (`Advisor`, `Specialist Reviewer`, `Coder`) |
| **Cơ chế ra quyết định** | Luật cứng theo cạnh đồ thị | `Router` (`DecisionClient`) + `Profile Floor` + `Late Gate` | `Check/Limit`, định tuyến phản hồi `Reviewer` hoặc `Hub` (`hub_options()`) | `Team Lead` đề xuất + `Formation Policy` kiểm duyệt 5 bất biến bằng code |
| **Giới hạn vòng lặp mặc định** | `max_rounds = 2` | `max_rounds = 2` | `max_rounds = 3`, `max_review_rounds = 2`, `max_dispatches = 12` | `max_rounds = 3`, `max_new_roles = 3` |
| **Cơ chế an toàn & Fallback** | Chặn báo cáo stale, phân tách `test_side_failure` | Fallback về đủ 6 vai trò khi Router lỗi; Floor không thể bị ghi đè | Chặn `coder_no_progress`; Hub lỗi tự lùi về luật mặc định | Cấm loại thành viên đang chặn; giữ `ProfileFloor`; đội mặc định khi vi phạm |
| **Chi phí kỳ vọng** | Thấp nhất | Thấp – Trung bình | Trung bình – Cao | Cao nhất |
| **Điều kiện kích hoạt trong RAAC v1** | $\max \le 2$ và $\text{sum} \le 6$ | Vùng trung bình còn lại | $\max \ge 4$ hoặc $\text{sum} \ge 12$ | Chỉ kích hoạt qua `--force-level L4` (kiểm chứng mock trong ĐACN) |

*Bảng 5.5: Ma trận so sánh bốn mức điều phối đa tác nhân L1–L4 trong hệ thống RAAC.*
