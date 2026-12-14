# `raac.orchestration` — Bộ điều phối Macro → Micro (RAAC v1)

Package độc lập ngang hàng với `raac.pre_executor`, `raac.ra` và `raac.collaboration`, nối quy trình đầu-cuối từ đặc tả Macro (`tasks.json`) sang vòng lặp Micro (`T_i` theo `execution_order`).

## Luồng thực thi mỗi task `T_i`

1. Kiểm tra đủ 4 flow của `raac.pre_executor` đã `approved` và kiểm tra SHA-256 của `tasks.json`.
2. Gọi `raac.ra` chấm `(Complexity, Testability, Security, Architecture Impact)` nếu chưa có hoặc đã `stale`.
3. `controller.decide()` ánh xạ 4 trục sang L1–L4 theo ngưỡng trong `configs/orchestration.yaml` (L4 khi ít nhất 2 trục ≥ 4; mặc định `L3` dùng `topology="star"`, `hub_mode="llm"`), hoặc theo `--force-level L1|L2|L3|L4`.
4. Chụp `repo_snapshot_{i-1}` (loại `.raac/`, `.env*`, key/secret), nạp `handoff_notes` từ `depends_on` và dựng prompt có Global Contract bất biến.
5. Chạy một `run_id` MAS sạch qua `mas_cli.run_local`, kiểm tra `global_runtime_contract.test_command` ở Task Gate, lưu state/handoff tại `<workspace>/.raac/orchestration/` (khi lỗi sẽ dừng và lưu checkpoint, **không auto-escalate** trong RAAC v1).

## Lệnh CLI / TUI

Sau khi cài editable (`pip install -e ".[tui]"`), có thể dùng trực tiếp `raac-orch` (tương đương `python -m raac.orchestration`):

```bash
raac-orch tui    --workspace <repo> [--prompt "..." | --prompt-file request.md] [--model ...] [--force-level L1|L2|L3|L4] [--topology star|chain|chain_review_loop]
raac-orch run    --workspace <repo> [--force-level L1|L2|L3|L4] [--topology star|chain|chain_review_loop] [--auto-approve] [--retry-failed] [--no-gate]
raac-orch status --workspace <repo>
raac-orch reset  --workspace <repo> [--task T2]
```

## Ranh giới

- Chiều phụ thuộc một chiều: `orchestration -> pre_executor, ra, mas_cli, collaboration`.
- Không chỉnh sửa `src/raac/ra/` (`repo_snapshot_{i-1}` và `handoff_notes` được truyền vào prompt tầng Micro).
- `textual` được import lười chỉ khi chạy `tui` (CLI `run`/`status`/`reset` chạy được không cần extra `.[tui]`).
