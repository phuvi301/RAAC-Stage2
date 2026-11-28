"""CLI của raac.micro: chạy từng task của tasks.json qua MAS (tầng Micro).

    python -m raac.micro run --workspace W --task T4 --level L2
    python -m raac.micro run --workspace W --all --level L2           (cả chuỗi theo execution_order)
    python -m raac.micro status --workspace W

Level chọn thủ công. --all chạy các task chưa passed ở cùng level, dừng ở task đầu tiên fail.
"""

import argparse
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

from . import envvars
from .task_run import LEVELS, MicroError, MissingEnvError, run_all, run_task, status_rows


def mas_runner(*, model=None, observe="terminal", approve="ask"):
    """Gọi MAS như `mas_cli run-local` và trả record (status, verdict, run_id, diff, usage)."""
    from raac.mas_cli import execute, terminal_approval

    async def approve_all(request):
        from raac.harness.layer1_lifecycle import ApprovalDecision
        return ApprovalDecision(**{key: request[key] for key in
                                  ("invocation_id", "revision", "operation_id", "arguments_hash")}, approve=True)

    async def run(workspace, requirement, level, topology=None):
        args = SimpleNamespace(command="run-local", workspace=str(workspace), prompt=requirement, level=level,
                               topology=topology, model=model, base_url=None, max_rounds=None, stream=True,
                               observe=observe)
        return await execute(args, approval_handler=approve_all if approve == "all" else terminal_approval,
                             return_record=True)
    return run


def _usage(usage: dict | None) -> str:
    if not usage:
        return "không có số liệu"
    return f"vào {usage.get('prompt_tokens', 0):,} / ra {usage.get('completion_tokens', 0):,}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m raac.micro", description="Chạy task của tasks.json qua MAS")
    commands = parser.add_subparsers(dest="command", required=True)
    sub = commands.add_parser("run", help="chạy một task qua MAS rồi qua Task Gate")
    sub.add_argument("--workspace", required=True, help="repo dự án (có .raac/pre_executor/tasks.json)")
    target = sub.add_mutually_exclusive_group(required=True)
    target.add_argument("--task", help="id task, ví dụ T4")
    target.add_argument("--all", action="store_true", help="chạy lần lượt mọi task chưa passed, dừng khi fail")
    sub.add_argument("--level", required=True, choices=LEVELS)
    sub.add_argument("--model", help="model cho lần chạy này (ghi đè configs/llm.yaml)")
    sub.add_argument("--observe", choices=["terminal", "web", "none"], default="terminal")
    sub.add_argument("--approve", choices=["ask", "all"], default="ask",
                     help="lệnh chạy/test của agent: hỏi từng lệnh (mặc định) hoặc tự duyệt hết")
    sub.add_argument("--force", action="store_true", help="chạy dù task phụ thuộc chưa passed")
    sub.add_argument("--no-gate", action="store_true", help="không chạy test_command sau MAS")
    sub.add_argument("--gate-timeout", type=int, default=1800, help="giây tối đa cho test_command")
    sub.add_argument("--allow-missing-env", action="store_true",
                     help="vẫn chạy dù thiếu biến môi trường bắt buộc (mặc định: dừng và hỏi)")
    sub = commands.add_parser("status", help="trạng thái các task")
    sub.add_argument("--workspace", required=True)
    return parser


def ask_missing_env(workspace: Path, read=None) -> None:
    """Thiếu biến bắt buộc: hỏi người dùng từng biến (biến dạng mật khẩu thì nhập ẩn), lưu vào .env của workspace.
    Không có terminal để hỏi (hoặc bỏ trống) thì ném MissingEnvError."""
    import getpass

    check = envvars.check(workspace)
    if not check["missing"]:
        return
    interactive = read is not None or sys.stdin.isatty()
    if not interactive:
        raise MissingEnvError(workspace, check["missing"], check["required"])
    print("Dự án cần các biến môi trường chưa có. Giá trị sẽ lưu vào "
          f"{Path(workspace).resolve() / '.env'} (đã thêm vào .gitignore).")
    values = {}
    for name in check["missing"]:
        prompt = f"  {name} (dùng ở {', '.join(check['required'][name])}): "
        values[name] = (read(prompt, envvars.is_secret(name)) if read
                        else (getpass.getpass(prompt) if envvars.is_secret(name) else input(prompt))).strip()
    envvars.save_values(workspace, values)
    still = envvars.check(workspace)["missing"]
    if still:
        raise MissingEnvError(workspace, still, check["required"])


def main(argv=None, *, mas=None, read=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    try:
        if not Path(args.workspace).is_dir():
            raise MicroError(f"Workspace không tồn tại: {args.workspace}")
        if args.command == "status":
            rows = status_rows(Path(args.workspace))
            if not rows:
                print("Chưa có tasks.json.")
            for row in rows:
                extra = f" · {row['level']} · {row['run_id']} · {row['attempts']} lần" if row["attempts"] else ""
                print(f"{row['id']:>4} {row['status']:<8} {row['title']}{extra}")
            return 0
        runner = mas or mas_runner(model=args.model, observe=args.observe, approve=args.approve)
        options = {"force": args.force, "gate": not args.no_gate, "gate_timeout": args.gate_timeout,
                   "allow_missing_env": args.allow_missing_env}
        workspace = Path(args.workspace)
        if not args.allow_missing_env:
            ask_missing_env(workspace, read=read)
        if args.all:
            results = asyncio.run(run_all(workspace, level=args.level, mas=runner, **options))
            for item in results:
                _print_result(item)
            if not results:
                print("Không còn task nào chưa passed.")
            return 0 if all(item["passed"] for item in results) else 1
        result = asyncio.run(run_task(workspace, args.task, args.level, mas=runner, **options))
    except MicroError as exc:
        print(f"Lỗi: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # lỗi trong MAS (9router, cấu hình, ...): task không được ghi vào progress.json
        print(f"Lỗi khi chạy MAS ({type(exc).__name__}: {exc}). Kiểm tra 9router/model rồi chạy lại.",
              file=sys.stderr)
        return 3
    _print_result(result)
    return 0 if result["passed"] else 1


def _print_result(result: dict) -> None:
    attempt = result["attempt"]
    gate = attempt["gate"]
    gate_text = (gate.get("skipped") and f"bỏ qua ({gate['skipped']})") or (
        f"`{gate['command']}` {'qua' if gate['passed'] else 'HỎNG'} (mã {gate['exit_code']})")
    print(f"{result['task_id']}: {'PASSED' if result['passed'] else 'FAILED'} ở {attempt['level']}")
    print(f"  MAS: {attempt['status']} · verdict {attempt['verdict']} · run {attempt['run_id']}")
    print(f"  Task Gate: {gate_text}")
    print(f"  File đã đổi: {len(attempt['files_changed'])} · token {_usage(attempt['usage'])}")
    print(f"  Requirement: {result['requirement_path']}")
    print(f"  Tiến độ: {result['progress_path']}")
    if attempt["run_id"]:
        print(f"  Log: python -m raac.mas_cli show-log --run-id {attempt['run_id']}")
