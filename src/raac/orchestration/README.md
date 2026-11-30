# `raac.orchestration` — Bộ điều phối Macro → Micro (RAAC v1)

Package độc lập ngang hàng với `raac.pre_executor`, `raac.ra` và `raac.collaboration`, nối quy trình đầu-cuối từ đặc tả Macro (`tasks.json`) sang vòng lặp Micro (`T_i` theo `execution_order`).

## Luồng thực thi mỗi task `T_i`

1. Kiểm tra đủ 4 flow của `raac.pre_executor` đã `approved` và kiểm tra SHA-256 của `tasks.json`.
2. Gọi `raac.ra` chấm `(Complexity, Testability, Security, Architecture Impact)` nếu chưa có hoặc đã `stale`.
3. `controller.decide()` ánh xạ 4 trục theo ngưỡng trong `configs/orchestration.yaml` (mặc định `L3` dùng `topology="star"`, `hub_mode="llm"`), hoặc theo `--force-level L1|L2|L3`.
4. Chụp `repo_snapshot_{i-1}` (loại `.raac/`, `.env*`, key/secret), nạp `handoff_notes` từ `depends_on` và dựng prompt có Global Contract bất biến.
5. Chạy một `run_id` MAS sạch qua `mas_cli.run_local`, kiểm tra `global_runtime_contract.test_command` ở Task Gate, lưu state/handoff tại `<workspace>/.raac/orchestration/` (khi lỗi sẽ dừng và lưu checkpoint, **không auto-escalate** trong RAAC v1).

## Môi trường máy và biến môi trường

- Trước mỗi task, runner kiểm **biến môi trường bắt buộc**, tức placeholder `${TÊN}` không có mặc định trong
  `src/main/**/application*.yml|properties`, `docker-compose*.yml`, `.env.example` (`envvars.py`). Thiếu biến thì dừng
  **trước khi chạy RA** (`MissingEnvError`). CLI `run` hỏi từng giá trị (biến bí mật nhập ẩn) rồi lưu vào
  `<workspace>/.env`, đồng thời thêm `.env` vào `.gitignore`. Muốn vẫn chạy khi thiếu thì dùng `--allow-missing-env`.
- Toolchain trên máy được dò bằng code (`raac.toolchains`) và ghép với `global_runtime_contract`, ghi vào
  `.raac/orchestration/toolchain.json`. Prompt gửi MAS có thêm hai mục:
  - **"Môi trường trên máy này"**: đường dẫn JDK/Maven/Node…, khối `env` JSON có PATH đầy đủ, `check_command`, lời dặn
    Environment chỉ kiểm phiên bản và không chạy test (khớp prompt `environment.md`);
  - **"Biến môi trường bắt buộc"**: chỉ tên biến, không có giá trị.
- MAS nhận giá trị `.env` **tạm thời** trong lúc chạy. Task Gate chạy `test_command` với `JAVA_HOME`/PATH đã dò cộng
  giá trị `.env`.
- Prompt đã gửi được lưu ở `.raac/orchestration/prompts/<Tn>.md`. Mỗi lần chạy trong `state.json` ghi thêm
  `toolchain` (phiên bản đã dùng) và `env_vars` (chỉ tên biến có hoặc thiếu).

## Task Gate

- `test_command` được chạy **không qua shell**. Lệnh có `&&` (ví dụ `./mvnw -B test && npm --prefix frontend test`)
  được tách thành các bước, chạy lần lượt và dừng ở bước đầu tiên fail. Các toán tử khác (`;`, `|`, `>`, `$(...)`…) vẫn
  bị từ chối.
- Trên Windows, `./mvnw` và `./gradlew` tự đổi sang `mvnw.cmd` / `gradlew.bat` nếu repo có hai file này.
- MAS đã PASS mà chỉ Task Gate fail (do lệnh, môi trường, timeout…) thì chạy lại **riêng Task Gate**, không gọi lại MAS:
  `raac-orch gate --workspace <repo> --task T1`, hoặc nút "Chạy lại Gate" trên web. Kết quả ghi đè vào lần chạy cuối;
  pass thì task thành passed và lưu ghi chú bàn giao.

## Lệnh CLI / TUI

Sau khi cài editable (`pip install -e ".[tui]"`), có thể dùng trực tiếp `raac-orch` (tương đương `python -m raac.orchestration`):

```bash
raac-orch tui    --workspace <repo> [--prompt "..." | --prompt-file request.md] [--model ...] [--force-level L1|L2|L3] [--topology star|chain|chain_review_loop]
raac-orch run    --workspace <repo> [--force-level L1|L2|L3] [--topology star|chain|chain_review_loop] [--auto-approve] [--retry-failed] [--no-gate] [--allow-missing-env]
raac-orch gate   --workspace <repo> --task T1 [--auto-approve]
raac-orch status --workspace <repo>
raac-orch reset  --workspace <repo> [--task T2]
```

## Ranh giới

- Chiều phụ thuộc một chiều: `orchestration -> pre_executor, ra, mas_cli, collaboration`.
- Không chỉnh sửa `src/raac/ra/` (`repo_snapshot_{i-1}` và `handoff_notes` được truyền vào prompt tầng Micro).
- `textual` được import lười chỉ khi chạy `tui` (CLI `run`/`status`/`reset` chạy được không cần extra `.[tui]`).
