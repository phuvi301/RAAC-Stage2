"""Lệnh dòng lệnh cho raac.orchestration (Macro -> Micro RA -> Controller -> MAS -> Task Gate)."""

import argparse
import asyncio
import sys
from pathlib import Path

from raac.mas_cli import terminal_approval
from raac.pre_executor import gate as macro_gate
from raac.pre_executor.artifacts import FLOWS, Artifacts
from raac.pre_executor.flows.base import FlowError
from raac.pre_executor.runtime import PROJECT

from . import config as cfg_mod
from . import runner
from .store import OrchestrationArtifacts, OrchestrationStateError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m raac.orchestration", description="RAAC Macro-Micro Orchestrator")
    commands = parser.add_subparsers(dest="command", required=True)

    run_cmd = commands.add_parser("run", help="chạy vòng lặp Micro theo tasks.json['execution_order']")
    run_cmd.add_argument("--workspace", required=True)
    run_cmd.add_argument("--model", help="model ghi đè cho RA và Micro")
    run_cmd.add_argument("--force-level", choices=["L1", "L2", "L3", "L4"], help="ép level chạy đối chứng")
    run_cmd.add_argument("--always-run-ra", action="store_true",
                         help="vẫn chạy Requirement Analyzer dù đang dùng --force-level (phục vụ benchmark thu thập profile)")
    run_cmd.add_argument("--topology", choices=["chain", "chain_review_loop", "star"], help="topology khi chạy L3")
    run_cmd.add_argument("--hub", choices=["rules", "llm", "hybrid"], help="chế độ Hub khi chạy L3 star")
    run_cmd.add_argument("--auto-approve", action="store_true", help="tự duyệt tool/gate (benchmark/unattended)")
    run_cmd.add_argument("--retry-failed", action="store_true", help="chạy lại task đang failed")
    run_cmd.add_argument("--skip-task", action="append", default=[], help="bỏ qua task id (có thể truyền nhiều lần)")
    run_cmd.add_argument("--no-gate", action="store_true", help="bỏ qua Task Gate test_command")
    run_cmd.add_argument("--config", help="đường dẫn file orchestration.yaml tùy chỉnh")
    run_cmd.add_argument("--allow-missing-env", action="store_true",
                         help="vẫn chạy dù thiếu biến môi trường bắt buộc (mặc định: dừng và hỏi giá trị)")

    gate_cmd = commands.add_parser("gate", help="chạy lại riêng Task Gate cho task mà MAS đã PASS (không gọi lại MAS)")
    gate_cmd.add_argument("--workspace", required=True)
    gate_cmd.add_argument("--task", required=True, help="task id, ví dụ T1")
    gate_cmd.add_argument("--auto-approve", action="store_true", help="tự duyệt lệnh test")

    status_cmd = commands.add_parser("status", help="xem trạng thái Macro và Micro")
    status_cmd.add_argument("--workspace", required=True)

    reset_cmd = commands.add_parser("reset", help="xóa state orchestration hoặc reset một task")
    reset_cmd.add_argument("--workspace", required=True)
    reset_cmd.add_argument("--task", help="chỉ reset một task id, ví dụ T2")

    tui_cmd = commands.add_parser("tui", help="mở TUI trọn vòng đời Macro -> Micro")
    tui_cmd.add_argument("--workspace", required=True)
    prompts = tui_cmd.add_mutually_exclusive_group()
    prompts.add_argument("--prompt")
    prompts.add_argument("--prompt-file")
    tui_cmd.add_argument("--model")
    tui_cmd.add_argument("--force-level", choices=["L1", "L2", "L3", "L4"])
    tui_cmd.add_argument("--topology", choices=["chain", "chain_review_loop", "star"])
    return parser


def _print_event(event: dict) -> None:
    kind = event.get("event")
    tid = event.get("task_id", "")
    if kind == "task_ra_started":
        print(f"[{tid}] Đang chấm Requirement Profile (C, T, S, A)...", flush=True)
    elif kind == "task_ra_skipped":
        print(f"[{tid}] Bỏ qua Requirement Analyzer (đang ép {event.get('force_level')}).", flush=True)
    elif kind == "task_decided":
        dec = event["decision"]
        topo = f" ({dec['topology']})" if dec.get("topology") else ""
        print(f"[{tid}] Controller chọn {dec['level']}{topo}: {dec['rationale']}", flush=True)
    elif kind == "task_mas_started":
        print(f"[{tid}] Đang chạy MAS...", flush=True)
    elif kind == "task_gate_started":
        print(f"[{tid}] Đang chạy Task Gate...", flush=True)
    elif kind == "task_passed":
        print(f"[{tid}] PASS (run_id={event.get('mas_run_id')})", flush=True)
    elif kind == "task_prerequisite_created":
        print(
            f"[{tid}] Reviewer tạo task tiên quyết {event.get('prerequisite_task_id')} trước {tid}: "
            f"{event.get('title')} ({', '.join(event.get('target_paths') or [])})",
            flush=True,
        )
    elif kind == "task_prerequisite_rejected":
        print(f"[{tid}] Bỏ qua đề xuất task tiên quyết: {event.get('reason')}", file=sys.stderr, flush=True)
    elif kind == "task_failed":
        print(f"[{tid}] FAIL: {event.get('error')}", file=sys.stderr, flush=True)
    elif kind == "task_skipped":
        print(f"[{tid}] SKIPPED", flush=True)


def _print_status(workspace: Path) -> None:
    pre = Artifacts(workspace)
    states = macro_gate.status(pre)
    print("Macro (pre_executor):")
    for flow in FLOWS:
        print(f"  - {flow}: {states[flow]}")
    store = OrchestrationArtifacts(workspace)
    state = store.load_state()
    if state is None:
        print("Micro (orchestration): chưa chạy")
        return
    print(f"Micro (tasks_sha256={state.tasks_sha256[:12]}...):")
    for tid in state.execution_order:
        rec = state.tasks[tid]
        lvl = (rec.decision or {}).get("level") or "-"
        prof = ",".join(map(str, rec.profile)) if rec.profile else "-"
        print(f"  - {tid} [{rec.status}] level={lvl} profile=({prof}) title={rec.title}")


def _prepare_tui_prompt(workspace: Path, prompt: str | None, prompt_file: str | None) -> None:
    text = Path(prompt_file).read_text(encoding="utf-8-sig") if prompt_file else prompt
    if not text or not text.strip():
        return
    pre = Artifacts(workspace)
    stored = pre.request()
    cleaned = text.strip()
    if stored and stored != cleaned:
        raise ValueError(
            "Workspace này đã có yêu cầu khác (.raac/pre_executor/request.md); "
            "dùng workspace khác hoặc xóa thư mục đó để bắt đầu lại"
        )
    if not stored:
        pre.save_request(cleaned)


def _launch_tui(workspace: Path, **kwargs) -> int:
    try:
        import textual  # noqa: F401

        from .tui import run_tui
    except ModuleNotFoundError as exc:
        if exc.name != "textual":
            raise
        print('Install the TUI extra: python -m pip install -e ".[tui]"', file=sys.stderr)
        return 2
    return run_tui(workspace, **kwargs)


def ask_missing_env(workspace: Path, read=None) -> None:
    """Thiếu biến môi trường bắt buộc: hỏi từng biến (biến dạng mật khẩu nhập ẩn) rồi lưu vào <workspace>/.env
    (đã thêm vào .gitignore). Không có terminal để hỏi, hoặc bỏ trống, thì ném MissingEnvError."""
    import getpass

    from . import envvars

    check = envvars.check(workspace)
    if not check["missing"]:
        return
    if read is None and not sys.stdin.isatty():
        raise runner.MissingEnvError(workspace, check["missing"], check["required"])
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
        raise runner.MissingEnvError(workspace, still, check["required"])


def main(argv=None, *, run_pipeline_fn=None, run_tui_fn=None, read=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    workspace = Path(args.workspace)
    try:
        if not workspace.is_dir():
            raise ValueError(f"Workspace không tồn tại: {workspace}")
        if args.command == "status":
            _print_status(workspace)
            return 0
        if args.command == "reset":
            OrchestrationArtifacts(workspace).reset(task_id=args.task)
            print("Đã reset orchestration" + (f" task {args.task}" if args.task else "") + f" tại {workspace}")
            return 0
        if args.command == "gate":
            outcome = asyncio.run(runner.rerun_gate(
                workspace, args.task, approval_handler=None if args.auto_approve else terminal_approval,
                auto_approve=args.auto_approve))
            gate_info = outcome["gate"]
            print(f"[{args.task}] {outcome['status'].upper()}: {gate_info.get('summary')}")
            if gate_info.get("stdout_tail") and outcome["status"] != "passed":
                print(gate_info["stdout_tail"][-2000:])
            return 0 if outcome["status"] == "passed" else 1
        if args.command == "tui":
            _prepare_tui_prompt(workspace, args.prompt, args.prompt_file)
            launcher = run_tui_fn or _launch_tui
            return launcher(workspace, model=args.model, force_level=args.force_level, topology=args.topology)

        cfg_path = Path(args.config) if args.config else PROJECT / "configs/orchestration.yaml"
        cfg = cfg_mod.load_config(cfg_path)
        if args.no_gate:
            cfg.task_gate.run_test_command = False
        if not args.allow_missing_env:
            ask_missing_env(workspace, read=read)
        pipeline = run_pipeline_fn or runner.run_pipeline
        extra = {}
        if args.allow_missing_env:
            extra["allow_missing_env"] = True
        if args.always_run_ra:
            extra["always_run_ra"] = True
        result = asyncio.run(pipeline(
            workspace,
            **extra,
            config=cfg,
            config_path=cfg_path,
            force_level=args.force_level,
            topology=args.topology,
            hub_mode=args.hub,
            model=args.model,
            retry_failed=args.retry_failed,
            skip_tasks=tuple(args.skip_task),
            approval_handler=None if args.auto_approve else terminal_approval,
            auto_approve=args.auto_approve,
            on_task_event=_print_event,
        ))
        print(f"Summary: {result['summary_path']}")
        return 0 if result.get("status") == "completed" else 1
    except KeyboardInterrupt:
        return 130
    except (ValueError, macro_gate.GateError, FlowError, OrchestrationStateError, OSError) as exc:
        print(f"Lỗi: {exc}", file=sys.stderr)
        return 2
