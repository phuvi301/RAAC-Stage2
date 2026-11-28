# raac.micro: chạy task qua MAS (tầng Micro)

Lấy từng task trong `tasks.json` (đầu ra đã duyệt của flow project_manager), dựng requirement, gọi MAS, rồi kiểm
bằng Task Gate. Đây là tầng Micro trong `docs/two_tier_architecture_and_proposal_eval.md`.

Level chọn thủ công (`L1|L2|L3`). `--all` chạy lần lượt các task chưa passed theo `execution_order` ở cùng level,
dừng ở task đầu tiên fail. Chưa có chọn level tự động hay tự nâng level.

L1 cần role core `architect` trong registry; nhánh đã xoá role đó thì chạy L1 sẽ fail ngay.

## Chạy

```powershell
python -m raac.micro run --workspace W --task T1 --level L2
```

```powershell
python -m raac.micro run --workspace W --all --level L2
```

```powershell
python -m raac.micro status --workspace W
```

`W` là repo dự án, chính là workspace đã chạy pre_executor (có `.raac/pre_executor/tasks.json`). MAS sửa code trực
tiếp trong `W`.

Tuỳ chọn của `run`:

- `--task Tn` hoặc `--all`, và `--level L1|L2|L3`: bắt buộc.
- `--approve ask|all`: lệnh chạy/test của agent. `ask` (mặc định) hỏi từng lệnh ở terminal như `mas_cli run-local`;
  `all` tự duyệt hết.
- `--observe terminal|web|none`: xem agent làm gì, giống MAS.
- `--model`: đổi model cho lần chạy.
- `--force`: chạy dù task phụ thuộc chưa passed. Lần chạy đó được ghi lại trong `forced_with_pending`.
- `--no-gate`: không chạy `test_command` sau MAS.
- `--gate-timeout`: số giây tối đa cho `test_command`, mặc định 1800.

Mã thoát:

- `0`: task passed.
- `1`: task failed.
- `2`: lỗi đầu vào (tasks.json chưa duyệt, task không có, task phụ thuộc chưa xong...).
- `3`: MAS lỗi (9router, cấu hình...).

## Biến môi trường bắt buộc

Trước mỗi lần chạy, `envvars.py` quét cấu hình của repo để tìm biến bắt buộc. Nguồn quét:
`src/main/**/application*.yml|yaml|properties`, `docker-compose*.yml`, `.env.example`. Biến bắt buộc là placeholder
`${TÊN}` hoặc `${TÊN:?...}`, tức là không có giá trị mặc định; cấu hình trong `src/test` không tính.

- Giá trị được lấy từ biến môi trường hoặc file `<workspace>/.env` (`TÊN=giá trị`).
- Thiếu biến thì **dừng**:
  - CLI hỏi từng biến (biến có PASS/SECRET/TOKEN/KEY thì nhập ẩn) rồi lưu vào `.env`;
  - không có terminal để hỏi thì báo lỗi, liệt kê tên biến và file dùng nó.
- `--allow-missing-env` để vẫn chạy khi thiếu.
- `.env` được tự thêm vào `.gitignore`.
- Giá trị đưa cho Task Gate và tạm thời cho MAS trong lúc chạy, **không** ghi vào requirement, log hay
  `progress.json`; những chỗ đó chỉ có tên biến và trạng thái có/thiếu.

## Một lần chạy

1. Đọc `tasks.json`. Flow project_manager phải ở trạng thái approved: chưa duyệt hoặc sửa sau khi duyệt đều bị
   từ chối.
2. Các task trong `depends_on` phải đã passed trong `progress.json`.
3. Dựng requirement bằng code (`requirement.py`), không gọi model. Nội dung gồm:
   - goal, vùng mã dự kiến chạm;
   - FR kèm AC dạng Given/When/Then. Chỉ giữ AC của task; AC khác của cùng FR được ghi là thuộc task khác;
   - chức năng, BR, EC, NFR, tích hợp ngoài;
   - hợp đồng kiến trúc ghi rõ là không được tự ý đổi: module, API, data model, ràng buộc, kiến trúc bảo mật;
   - tech stack, runtime contract, `verification_scope`;
   - ghi chú tích hợp, giả định, câu hỏi còn mở;
   - bàn giao từ task phụ thuộc: level đã chạy và các file đã đổi.
4. Dò toolchain trên máy (`raac.toolchains`, chạy bằng code, khoảng 1 giây) và ghép với `global_runtime_contract`.
   Kết quả ghi vào `.raac/micro/toolchain.json`, gồm:
   - bản được chọn cho từng runtime (ưu tiên bản khớp phiên bản, JDK có `javac`);
   - `JAVA_HOME`/`MAVEN_HOME` và các thư mục thêm vào đầu PATH;
   - danh sách thiếu và lệch.

   Requirement có thêm phần "Môi trường trên máy này": Environment của MAS chỉ kiểm lại, không tự dò hay tải bản
   khác, chỉ thêm vào đầu PATH, và dùng đúng `test_command` của hợp đồng.
5. Gọi MAS (`raac.mas_cli.execute`, như `run-local`) ở level đã chọn.
6. Task Gate: MAS phải báo `verdict` PASS, và `global_runtime_contract.test_command` chạy qua ở gốc workspace,
   với đúng môi trường đã dò (`JAVA_HOME`, PATH).
   Lệnh này chạy toàn bộ test, nên kiểm luôn regression của các task trước. Nếu tasks.json không có
   `test_command` thì chỉ dựa vào verdict, và ghi lại là đã bỏ qua.

## Đầu ra

Ghi trong `W/.raac/micro/`:

- `progress.json`: `{"tasks": {Tn: {...}}}`. Mỗi task gồm:
  - `status` (passed/failed), `level`, `run_id`, `files_changed`, `updated_at`;
  - `attempts`: mọi lần chạy, mỗi lần có level, run_id, status, verdict, stop_reason, thời gian, usage, file đã đổi,
    kết quả gate (lệnh, mã thoát, đoạn cuối output).
- `<Tn>/requirement.md`: requirement đã gửi cho MAS ở lần chạy gần nhất.

Log đầy đủ của MAS nằm ở `results/<run_id>/`. Xem bằng:

```powershell
python -m raac.mas_cli show-log --run-id <run_id>
```
