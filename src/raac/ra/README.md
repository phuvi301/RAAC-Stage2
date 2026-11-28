# raac.ra: Requirement Analyzer

Chấm một task (lấy từ `tasks.json`) theo RAAC 4-Axis Rubric v1.0 trước khi đưa vào MAS. Có bốn trục, mỗi trục
từ 1 đến 5: C (complexity), T (testability), S (security), A (architecture_impact).

## Chạy

```bash
python -m raac.ra analyze --workspace W --task T3
```

```bash
python -m raac.ra show --workspace W
```

```bash
python -m raac.ra sync-rubric
```

- `--model`: đổi model cho lần chạy này. Mặc định lấy `model` trong `configs/ra.yaml`; để trống thì dùng model của
  role trong registry.
- `--observe terminal|web|none`: xem agent gọi tool gì, giống bên MAS.

Đọc từ `W/.raac/pre_executor/`, đầu ra đã duyệt của pre_executor (bắt buộc mọi flow Macro tới `project_manager` ở trạng thái `approved`, kiểm qua `gate`):

- `tasks.json` (flow project_manager): chọn task theo `--task`. Báo lỗi và liệt kê các task đang có nếu không tìm
  thấy id. Gửi các trường của task (goal, kind, id FR/AC/EC/NFR, id MOD/API/DM/CON, target_paths,
  verification_scope...), bỏ `context_slice`.
- `ba_spec.json` (flow business_analyst) & `solution_architecture.json` (flow solution_architect): phần liên quan
  được cắt bằng code qua `project_manager.build_context_slice` (cùng chuẩn với `tasks.json`) rồi tách thành
  `spec_context` (chỉ FR/AC của task, feature, BR, EC của task, user flow, NFR của task/feature, thực thể mà task
  chạm qua data model hoặc module, tích hợp ngoài/giả định/câu hỏi mở theo phạm vi, ràng buộc) và
  `architecture_context` (`summary`, `tech_stack`, `runtime_contract`, `MOD/DM/API/CON` của task,
  `security_architecture`, `decisions`). Role không có tool (`tools: []`), chấm trực tiếp trong 1 lượt gọi LLM.
- Báo lỗi nếu task trỏ tới AC, FR, feature, EC, NFR, MOD, API, DM hoặc CON không có trong `ba_spec.json` /
  `solution_architecture.json`.
- Rubric: các mục 2 đến 7 của `registry/prompts/requirement_analyzer/RAAC_Official_4Axis_Rubric_v1.0.md`, nằm ở cuối
  system prompt của role (không gửi trong `artifacts`). System prompt giống hệt nhau giữa các task, nên nếu provider
  có prompt cache thì phần này được cache khi chấm liên tiếp. `artifacts` chỉ còn danh sách khóa factor của từng trục.
  Sửa file rubric xong thì chạy `python -m raac.ra sync-rubric` để chép lại vào prompt; `analyze` báo lỗi nếu hai bên
  lệch nhau.

## Đầu ra

Ghi vào `W/.raac/ra/`:

- `requirement_profile.json`: dạng `{"profiles": {task_id: ...}}`. Mỗi lần chạy chỉ thêm hoặc thay mục của task đó.
  Mỗi mục gồm:
  - `task_id` (code gán, model không ghi để khỏi nhầm với task_id của harness);
  - bốn trục, mỗi trục có `score`, `factors`, `evidence`, `confidence`;
  - `profile` [C, T, S, A], `summary`;
  - `checks` (cảnh báo mềm), `rubric_version`, `run_id`;
  - `inputs` (hash của task, spec_context, architecture_context, rubric_version, prompt), `analyzed_at`;
  - `human` (để trống, dành cho người chấm lại).
- `requirement_profile.md`: bảng tổng hợp và chi tiết từng task (sắp theo thứ tự số `T1, T2, ..., T10`).

`show` đánh dấu `(đầu vào đã đổi: nên chấm lại)` khi Macro gate mất duyệt hoặc `inputs` (kể cả rubric/prompt) đổi.

## Luật

Vi phạm luật thì agent được chạy lại kèm danh sách lỗi, tối đa `max_flow_retries` lần:

- Factor phải thuộc đúng trục.

Cảnh báo mềm (chỉ ghi chú, không chặn):

- `testability` thấp trong khi mô tả có từ mơ hồ, hoặc task không có AC (trừ task `bootstrap`/`hardening` hay đã có
  `verification_scope`).
- `security` = 1 trong khi có từ khóa bảo mật.
- `architecture_impact` = 1 trong khi có dấu hiệu đổi kiến trúc hoặc có `api_contract_ids`/`data_model_ids`.

## Hạ tầng

Dùng lại runtime của pre_executor với `level="RA"`, `topology="requirement_analyzer"`, provenance ghi thêm hash của
`configs/ra.yaml` và file rubric. Role `requirement_analyzer` (group `ra`) nằm ở `registry/roles/ra/`, prompt ở
`registry/prompts/ra/requirement_analyzer.md`. Mỗi lần `analyze` chạy với `work_id` riêng
(`<task>:analyze:<id task>:<mã ngẫu nhiên>`), nên `previous_attempt` của harness chỉ chứa lượt vừa rồi khi chạy lại vì
vi phạm luật, không lẫn lượt chấm task khác hay lần chấm cũ của chính task đó.

## Chưa làm

- Ánh xạ profile sang L1/L2/L3.
- Chấm nhiều lần để lấy đồng thuận.
- Nhãn người chấm và đo độ đồng thuận (kappa).
- TUI.
- Đoạn system chung của harness (viết cho Coder/Tester) vẫn được gửi kèm, khoảng 3k ký tự.
