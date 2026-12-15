# Hướng dẫn & Đặc tả `raac.orchestration` (Macro → Micro, RAAC v1)

Tài liệu nền tảng: [two_tier_architecture_and_proposal_eval.md](two_tier_architecture_and_proposal_eval.md) · [architecture.md](architecture.md) · [tui.md](tui.md)

`raac.orchestration` là package điều phối độc lập ngang hàng với `raac.pre_executor`, `raac.ra` và `raac.collaboration`. Nó nối hai tầng **Macro** (`tasks.json` đã duyệt) và **Micro** (vòng lặp thực thi từng task `T_i` theo `execution_order` với **RAAC v1 rule-based controller**, **Task Gate**, **checkpoint/resume** và **TUI trọn vòng đời Macro → Micro**).

---

## 1. Kiến trúc & Chiều phụ thuộc

```text
raac.orchestration
  ├── đọc tasks.json + kiểm Macro gate     ──► raac.pre_executor  (không sửa)
  ├── chấm 4 trục (C, T, S, A) khi cần     ──► raac.ra            (không sửa)
  ├── ánh xạ rule-based RAAC v1            ──► raac.orchestration.controller
  ├── chụp repo_snapshot + ghép prompt     ──► raac.orchestration.context
  ├── thực thi T_i (1 run_id sạch / task)  ──► raac.mas_cli.run_local → raac.collaboration (L1/L2/L3/L4)
  └── kiểm regression (test_command)       ──► raac.orchestration.gate → LocalExecutor
```

### Luồng xử lý cho từng task $T_i$ trong `tasks.json["execution_order"]`

```mermaid
flowchart LR
    M["Macro Approved\n(tasks.json)"] --> CHK["Kiểm gate + tasks_sha256\n+ provenance"]
    CHK --> RA["raac.ra\n(dùng cache nếu chưa stale)"]
    RA -->|"[C, T, S, A]"| CTRL["Rule-based Controller\n(RAAC v1)"]
    CTRL -->|"L1 / L2 / L3(star)"| CTX["snapshot_repo + handoffs\n→ Micro prompt"]
    CTX --> MAS["mas_cli.run_local\n(run_id mới)"]
    MAS -->|"status=completed & verdict=PASS"| GATE["Task Gate\n(test_command)"]
    GATE -->|"exit 0"| PASS["Lưu handoff + state=passed\n→ task kế tiếp"]
    MAS -->|"fail / lỗi / hủy"| STOP["Lưu state=failed\n→ dừng chờ người dùng"]
    GATE -->|"fail / denied / invalid"| STOP
```

**Ranh giới bắt buộc:**
- Chiều phụ thuộc hoàn toàn một chiều; `pre_executor`, `ra`, `collaboration` không import `orchestration`.
- `src/raac/ra/` giữ nguyên không chỉnh sửa; `repo_snapshot_{i-1}` và `dependency_handoffs` chỉ được đưa vào prompt của tầng Micro (`L1/L2/L3`).
- Mỗi task $T_i$ chạy trong một `run_id` MAS độc lập để reset short-term memory theo từng task (tắt RAG).

---

## 2. Cấu trúc module (`src/raac/orchestration/`)

| File | Trách nhiệm |
| --- | --- |
| `configs/orchestration.yaml` | Cấu hình versioned (`orchestration-v1`): ngưỡng controller `raac-v2-rules`, topology mặc định L3, giới hạn snapshot, cấu hình Task Gate |
| `config.py` | Schema Pydantic nghiêm (`extra="forbid"`) + validator khóa `l1_max_axis < l3_min_max_axis`, `l1_max_sum < l3_min_sum` và `l4_min_axis >= l3_min_max_axis` (L4 luôn nằm trên L3) |
| `controller.py` | Hàm thuần `decide(profile, rules, ...)` trả về `LevelDecision` kèm `rule_matched` và `rationale` diễn giải được |
| `store.py` | `OrchestrationArtifacts` lưu tại `<workspace>/.raac/orchestration/`, kiểm `tasks_sha256`/provenance khi resume, `macro_only_usage()`, xuất `summary.md` |
| `context.py` | `snapshot_repo()` (lọc `.raac/`, `.env*`, key/secret, `.git/`, `.venv/`), `build_micro_prompt()` (Global Contract read-only), `extract_handoff()` |
| `gate.py` | `parse_test_command()` (chặn toán tử shell ngoài ngoặc, newline, `$(`, backtick) và `run_task_gate()` qua `LocalExecutor` |
| `runner.py` | `run_pipeline()` và `run_single_task()`, quản lý vòng lặp DAG, checkpoint khi fail/cancel/exception |
| `cli.py` / `__main__.py` | Giao diện dòng lệnh `python -m raac.orchestration {tui,run,status,reset}` (import lười `textual`) |
| `tui.py` | `OrchestrationApp` Textual trọn vòng đời Macro → Micro, `ApprovalModal`, `TaskFailureModal` |

---

## 3. Rule-based Adaptivity Controller (RAAC v1)

Cấu hình mặc định trong `configs/orchestration.yaml`:

```yaml
version: orchestration-v1
model: ""
controller:
  version: raac-v2-rules
  l1_max_axis: 2
  l1_max_sum: 6
  l3_min_max_axis: 4
  l3_min_sum: 12
  l4_min_axis: 4
  l4_min_high_axes: 2
  l3_topology: star
  l3_hub_mode: llm
snapshot:
  max_tree_entries: 200
  max_target_files: 30
task_gate:
  run_test_command: true
  test_timeout_seconds: 120.0
  max_output_tail_chars: 4000
```

Quy tắc ánh xạ từ bộ 4 điểm `(C, T, S, A)` (mỗi trục `1..5` cùng chiều tăng độ khó/rủi ro), xét từ trên xuống, dòng đầu tiên khớp quyết định level:

| Điều kiện | Level | Topology / Hub | `rule_matched` |
| --- | --- | --- | --- |
| Truyền `--force-level L1\|L2\|L3\|L4` | Level được ép | Theo `topology_override` hoặc `star` nếu `L3` | `forced_override` |
| `max(C,T,S,A) <= l1_max_axis` **và** `sum <= l1_max_sum` | **`L1`** | `None` | `l1_simple` |
| Ít nhất `l4_min_high_axes` trục đạt `>= l4_min_axis` (mặc định 2 trục ≥ 4) | **`L4`** | `None` | `l4_multi_axis` |
| `max(C,T,S,A) >= l3_min_max_axis` **hoặc** `sum >= l3_min_sum` | **`L3`** | Mặc định **`star`** (`hub_mode: llm`) | `l3_high_risk` |
| Các trường hợp còn lại | **`L2`** | `None` | `l2_moderate` |

- Đầu vào sai độ dài, ngoài đoạn `1..5` hoặc sai kiểu (`bool`, `str`) bị từ chối ngay bằng `ValueError`.
- Dùng `--force-level L1|L2|L3` để chạy đối chứng cùng một `tasks.json` đóng băng (`Frozen Macro + all-L1/L2/L3` so với `RAAC`).
- Ép `L1`/`L3` thì bỏ qua Requirement Analyzer (trừ `--always-run-ra`). Ép `L2`/`L4` thì RA **luôn** chấm task trước (dùng lại điểm còn mới trên đĩa), vì hai mức này chọn role theo điểm RA. RA lỗi hoặc không lưu điểm thì task `failed` với lỗi `requirement_profile_missing` và không agent nào chạy; quy tắc này áp cả khi chạy tự động.

---

## 4. Ngữ cảnh Micro, Task Gate & Xử lý lỗi

### Prompt gửi tầng Micro (`build_micro_prompt`)
Mỗi lượt chạy $T_i$ nhận prompt có cấu trúc cố định:
1. Metadata task (`id`, `title`, `kind`, `goal`, `depends_on`, `target_paths`, `verification_scope`, `integration_notes`).
2. **Immutable Global Contract (READ-ONLY):** `global_tech_stack`, `global_runtime_contract`, `global_constraints` (`CON-n`), `api_contracts` (`API-n`), `data_models` (`DM-n`), `modules` (`MOD-n`), `security_architecture`. Prompt chỉ thị rõ không tự sửa hợp đồng dùng chung.
3. **Scoped Requirements:** lát cắt `context_slice` của riêng $T_i$ (`features`, `FR/AC`, `BR`, `EC`, `NFR`, `INT`, `assumptions`, `open_questions`).
4. **Workspace Snapshot (`repo_snapshot_{i-1}`):** cây đường dẫn tương đối POSIX đã lọc sạch `.raac/`, `.env*`, `*.key`, `*.pem`, `id_rsa`, `.git/`, `.venv/`, `node_modules/`, `__pycache__/`.
5. **Dependency Handoffs:** `HandoffNote` của các task trong `depends_on` (`changed_files` gồm cả file do Tester/lệnh tạo, `deleted_files`, `diff_stat`, `verdict`, kết quả gate và ghi chú tóm tắt `notes` ≤ 300 ký tự).

### Task Gate & Chính sách thất bại (RAAC v1 — không auto-escalate)
- Sau khi MAS kết thúc với `status == "completed"` và `verdict == "PASS"`, Task Gate tách `global_runtime_contract.test_command` thành `argv` và chạy trực tiếp qua `LocalExecutor` (không gọi shell).
- Mọi toán tử shell ngoài ngoặc (`;`, `&`, `&&`, `|`, `||`, `>`, `<`, `2>&1`, `&>`, `<<<`), newline ngoài ngoặc, `$(` và backtick đều bị từ chối với `status="invalid_command"`.
- Trong CLI (không có `--auto-approve`) và TUI (chế độ `Ask each time`), lệnh Task Gate yêu cầu phê duyệt như lệnh tool của MAS.
- Khi MAS fail, gặp exception, bị hủy (`CancelledError`) hoặc Task Gate fail: orchestrator **không tự escalate** sang level cao hơn; nó lưu trạng thái `failed` + `TaskAttempt` vào `state.json`, cập nhật `summary.md` và dừng ngay để không chạy dây chuyền các task phụ thuộc trên mã nguồn hỏng.

---

## 5. Lưu trữ bền vững, Provenance & Resume

Toàn bộ dữ liệu orchestration nằm trong `<workspace>/.raac/orchestration/` (được `.raac/.gitignore` tự động loại khỏi git repo đích):

- `state.json`: `schema_version`, `tasks_sha256`, `execution_order`, `force_level`, `provenance` (`registry_version`, `registry_snapshot`, `configs` chứa version + SHA-256 của `configs/orchestration.yaml` hoặc file `--config`, `configs/ra.yaml`, `configs/harness.yaml`, `configs/llm.yaml`, cùng `effective_config` không chứa secret) và lịch sử `attempts` từng task.
- `handoffs/<task_id>.json`: `HandoffNote` cho các task phụ thuộc phía sau.
- `summary.md`: bảng tổng hợp DAG và bảng **Token Usage tách riêng 3 tầng** (`Macro` chỉ cộng 4 flow của `pre_executor`, `RA` lấy từ `.raac/ra/usage.json` không cộng trùng vào Macro, `Micro` cộng từ các `TaskAttempt`).

**Khóa an toàn khi resume:** `run_pipeline()` kiểm tra `tasks_sha256`, `registry_version`, hash các file config và `force_level` khớp với `state.json`. Nếu đã thay đổi, hệ thống dừng với `OrchestrationStateError` và yêu cầu chạy `reset` thay vì trộn hai cấu hình vào cùng một run.

---

## 6. Cách sử dụng CLI & TUI

### CLI (`python -m raac.orchestration`)

CLI không yêu cầu cài extra `.[tui]` (`textual` chỉ được import khi gọi subcommand `tui`).

```bash
# 1. Chạy vòng lặp Micro trên workspace đã duyệt Macro
python -m raac.orchestration run --workspace <repo>

# Chạy đối chứng cố định level / tự duyệt lệnh / bỏ Task Gate
python -m raac.orchestration run --workspace <repo> --force-level L3 --topology star --hub llm --auto-approve
python -m raac.orchestration run --workspace <repo> --retry-failed --skip-task T1 --no-gate

# 2. Xem trạng thái cả Macro (4 flow) và Micro (DAG)
python -m raac.orchestration status --workspace <repo>

# 3. Reset toàn bộ trạng thái Micro hoặc chỉ 1 task (không xóa artifact Macro)
python -m raac.orchestration reset --workspace <repo>
python -m raac.orchestration reset --workspace <repo> --task T2
```

Mã thoát CLI: `0` hoàn tất / OK · `1` pipeline dừng do có task `failed` · `2` lỗi đầu vào / Macro chưa approve / lệch `tasks_sha256` hoặc config / thiếu `textual` · `130` hủy bằng `Ctrl+C`.

### TUI trọn vòng đời Macro → Micro

Cần cài extra `textual`: `python -m pip install -e ".[tui]"`.

```bash
python -m raac.orchestration tui --workspace <repo> [--prompt "..." | --prompt-file request.md] [--model ...] [--force-level L1|L2|L3] [--topology star|chain|chain_review_loop]
```

- **Pha 1 (Macro):** Nếu 4 flow `clarify → business_analyst → solution_architect → project_manager` chưa được duyệt hết, TUI tự tái dùng các màn hình của `raac.pre_executor.tui` (bỏ qua flow đã duyệt trước đó). Ngay sau khi duyệt `project_manager` và bấm **Tiếp: Micro Orchestration**, TUI chuyển thẳng sang Pha 2 mà không cần thoát.
- **Pha 2 (Micro):**
  - Bảng `DataTable` hiển thị toàn bộ `execution_order`, điểm `(C,T,S,A)`, level/topology, trạng thái và `run_id`.
  - Thanh điều khiển cho phép chọn `Auto (RAAC v1)` / `Force L1|L2|L3`, chuyển chế độ phê duyệt `Ask each time` ↔ `Auto approve`, bấm **Chạy Micro** hoặc **Dừng** (hủy an toàn và giữ checkpoint).
  - Hộp thoại `ApprovalModal` duyệt lệnh shell/Task Gate khi ở chế độ `Ask each time`.
  - Hộp thoại `TaskFailureModal` khi task lỗi cho phép người dùng chọn: **Retry**, **L1**, **L2**, **L3** (chạy lại task đó với level chọn tay rồi tiếp tục DAG), **Skip task**, hoặc **Stop**.
  - Thanh tiêu đề phụ hiển thị tách bạch token `Macro | RA | Micro`.

---

## 7. Phạm vi hiện tại & Giới hạn

- **Đã kiểm chứng offline:** 55 unit/integration/TUI test trong `tests/orchestration/` (mock RA/MAS + chạy thật `LocalExecutor` ở Task Gate + Textual pilot) cùng hồi quy `tests/ra/`, `tests/pre_executor/`, `tests/unit/registry/test_registry_loader.py`.
- **Chưa thuộc phạm vi RAAC v1:** tự động escalate `L1/L2 → L3` khi fail (Giai đoạn 4 / ĐATN), nghiệm thu L4 với model thật (controller đã tự chọn L4 từ 2026-12-14 với ngưỡng tạm, chờ hiệu chỉnh), và chạy benchmark end-to-end với model thật qua `9router`.
