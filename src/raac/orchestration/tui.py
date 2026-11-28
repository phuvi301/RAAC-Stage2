"""Unified Macro -> Micro Textual TUI cho raac.orchestration."""

import asyncio
import json
import time
from pathlib import Path
from typing import Any, ClassVar

from rich.markup import escape
from textual import on
from textual.app import App, ComposeResult
from textual.command import CommandPalette
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Label,
    LoadingIndicator,
    RichLog,
    Select,
    Static,
)

from raac.harness.layer1_lifecycle import ApprovalDecision
from raac.pre_executor import cli as pre_cli
from raac.pre_executor import events as pre_events
from raac.pre_executor import gate as macro_gate
from raac.pre_executor.artifacts import FLOWS, Artifacts
from raac.pre_executor.flows import clarify as clarify_flow
from raac.pre_executor.render import CATEGORY_LABELS, STATUS_LABELS
from raac.pre_executor.tui import (
    CSS as PRE_CSS,
)
from raac.pre_executor.tui import (
    DRAFT_FLOWS,
    DRAFT_TITLES,
    DraftScreen,
    MessageScreen,
    QuestionScreen,
    RequestScreen,
)
from raac.ra.cli import RaArtifacts
from raac.tui.state import redactor

from . import config as cfg_mod
from . import runner
from .store import OrchestrationArtifacts, macro_only_usage

FORCE_LEVEL_CHOICES = [
    ("Auto (RAAC v1)", "auto"),
    ("Force L1", "L1"),
    ("Force L2", "L2"),
    ("Force L3", "L3"),
]
APPROVAL_MODE_CHOICES = [
    ("Ask each time", "manual"),
    ("Auto approve (Full access)", "auto"),
]

CSS = PRE_CSS + """
ApprovalModal, TaskFailureModal { align: center middle; }
#modal { width: 82%; max-width: 100; height: auto; border: thick $primary; padding: 1 2; background: $surface; }
#modal-body { max-height: 16; margin: 1 0; }
.controls { height: auto; margin: 0 1; }
.controls Select { width: 26; margin-right: 1; }
.controls Button { margin-right: 1; }
#tasks { height: 10; margin: 0 1; }
#status-bar { height: 1; margin: 0 1; }
#spinner { width: 4; height: 1; margin-right: 1; display: none; }
#task-detail { width: 1fr; height: 1; color: $text-muted; }
#log { height: 1fr; margin: 0 1; border: round $primary; }
"""


class ApprovalModal(ModalScreen[bool]):
    """Xác nhận chạy lệnh/Gate khi chế độ approval đang là manual."""

    BINDINGS: ClassVar = [("escape", "dismiss(False)", "Deny")]

    def __init__(self, request: dict[str, Any]):
        super().__init__()
        self.request = redactor().redact(request)

    def compose(self) -> ComposeResult:
        role = self.request.get("role", "Agent")
        tool = self.request.get("tool", "tool")
        body = json.dumps(self.request.get("arguments") or {}, ensure_ascii=False, indent=2)
        with Vertical(id="modal"):
            yield Label(f"Phê duyệt thực thi: {role} / {tool}")
            with VerticalScroll(id="modal-body"):
                yield Static(body, markup=False)
            with Horizontal(classes="buttons"):
                yield Button("Approve once", id="approve", variant="success")
                yield Button("Deny", id="deny", variant="error")

    @on(Button.Pressed)
    def _choose(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "approve")


class TaskFailureModal(ModalScreen[tuple[str, str | None]]):
    """Hộp thoại xử lý lỗi task (RAAC v1 không tự escalate)."""

    BINDINGS: ClassVar = [("escape", "dismiss(('stop', None))", "Stop")]

    def __init__(self, task_id: str, error: str):
        super().__init__()
        self.task_id = task_id
        self.error = error

    def compose(self) -> ComposeResult:
        with Vertical(id="modal"):
            yield Label(f"Task {self.task_id} thất bại")
            yield Static(self.error or "MAS hoặc Task Gate thất bại.", id="modal-body", markup=False)
            with Horizontal(classes="buttons"):
                yield Button("Retry", id="retry", variant="primary")
                yield Button("L1", id="retry-l1")
                yield Button("L2", id="retry-l2")
                yield Button("L3", id="retry-l3", variant="warning")
            with Horizontal(classes="buttons"):
                yield Button("Skip task", id="skip")
                yield Button("Stop", id="stop", variant="error")

    @on(Button.Pressed)
    def _choose(self, event: Button.Pressed) -> None:
        mapping = {
            "retry": ("retry", None),
            "retry-l1": ("retry", "L1"),
            "retry-l2": ("retry", "L2"),
            "retry-l3": ("retry", "L3"),
            "skip": ("skip", None),
            "stop": ("stop", None),
        }
        self.dismiss(mapping.get(event.button.id, ("stop", None)))


class OrchestrationApp(App):
    TITLE = "RAAC Orchestration (Macro → Micro)"
    CSS = CSS
    BINDINGS: ClassVar = [("ctrl+q", "quit", "Thoát")]

    def __init__(
        self,
        workspace: Path,
        *,
        config: cfg_mod.OrchestrationConfig | None = None,
        model: str | None = None,
        force_level: str | None = None,
        topology: str | None = None,
        open_macro_runtime=None,
        run_ra=None,
        run_mas=None,
        run_gate=None,
        auto_start_micro: bool = False,
    ):
        super().__init__()
        self.workspace = Path(workspace).resolve()
        self.config = config or cfg_mod.load_config()
        self.model = model
        self.force_level = force_level
        self.topology = topology
        self.open_macro_runtime = open_macro_runtime
        self.run_ra = run_ra
        self.run_mas = run_mas
        self.run_gate = run_gate
        self.auto_start_micro = auto_start_micro
        self.pre_artifacts = Artifacts(self.workspace)
        self.orch_store = OrchestrationArtifacts(self.workspace)
        self.phase = "micro" if all(macro_gate.state(self.pre_artifacts, f) == "approved" for f in FLOWS) else "macro"
        self.micro_worker = None
        self._busy = False
        self._activity_label: str = ""
        self._activity_started: float | None = None
        self._stream_chars: int = 0
        self._stream_kind: str = ""
        self._last_stream_ui: float = 0.0

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(classes="controls"):
            yield Select(FORCE_LEVEL_CHOICES, value=self.force_level or "auto", allow_blank=False, id="force-level")
            yield Select(APPROVAL_MODE_CHOICES, value="manual", allow_blank=False, id="approval-mode")
            yield Button("Chạy Micro", id="run-micro", variant="primary")
            yield Button("Dừng", id="stop-micro", variant="error", disabled=True)
        yield DataTable(id="tasks")
        with Horizontal(id="status-bar"):
            yield LoadingIndicator(id="spinner")
            yield Static("Chọn task hoặc bấm Chạy Micro để bắt đầu.", id="task-detail", markup=False)
        yield RichLog(id="log", wrap=True, markup=True)
        yield Footer()

    def _main_screen(self):
        return self.screen_stack[0] if self.is_running and self.screen_stack else None

    def action_command_palette(self) -> None:
        if any(isinstance(scr, CommandPalette) for scr in self.screen_stack):
            return
        super().action_command_palette()

    async def push_screen_wait(self, screen, *args, **kwargs):
        while self.is_running and isinstance(self.screen, CommandPalette):
            await asyncio.sleep(0.1)
        return await super().push_screen_wait(screen, *args, **kwargs)

    def write(self, text: str) -> None:
        screen = self._main_screen()
        if screen is not None:
            screen.query_one("#log", RichLog).write(text)

    def _refresh_usage_title(self) -> None:
        macro = macro_only_usage(self.pre_artifacts)
        ra = RaArtifacts(self.workspace).usage_total()
        state = self.orch_store.load_state()
        micro_calls = 0
        micro_tokens = 0
        if state:
            for rec in state.tasks.values():
                for att in rec.attempts:
                    u = att.usage or {}
                    micro_calls += u.get("calls") or 0
                    micro_tokens += (u.get("prompt_tokens") or 0) + (u.get("completion_tokens") or 0)
        macro_tokens = (macro.get("prompt_tokens") or 0) + (macro.get("completion_tokens") or 0)
        ra_tokens = (ra.get("prompt_tokens") or 0) + (ra.get("completion_tokens") or 0)
        self.sub_title = (
            f"Phase: {self.phase} | Macro: {macro_tokens:,} tok ({macro.get('calls', 0)}) | "
            f"RA: {ra_tokens:,} tok ({ra.get('calls', 0)}) | "
            f"Micro: {micro_tokens:,} tok ({micro_calls})"
        )

    def _start_activity(self, label: str) -> None:
        self._activity_label = label
        self._activity_started = time.monotonic()
        self._stream_chars = 0
        self._stream_kind = ""
        self._render_activity()

    def _stop_activity(self, idle_text: str | None = None) -> None:
        self._activity_label = ""
        self._activity_started = None
        self._stream_chars = 0
        self._stream_kind = ""
        screen = self._main_screen()
        if screen is not None:
            screen.query_one("#spinner", LoadingIndicator).display = False
            if idle_text is not None:
                screen.query_one("#task-detail", Static).update(idle_text)

    def _render_activity(self) -> None:
        if not self._activity_label or self._activity_started is None:
            return
        screen = self._main_screen()
        if screen is None:
            return
        elapsed = int(time.monotonic() - self._activity_started)
        extra = ""
        if self._stream_chars > 0:
            kind = "gọi tool" if self._stream_kind == "tool" else "sinh nội dung"
            extra = f" · đang {kind} ({self._stream_chars:,} ký tự)"
        screen.query_one("#spinner", LoadingIndicator).display = True
        screen.query_one("#task-detail", Static).update(f"{self._activity_label}{extra} · {elapsed}s")

    def on_trace(self, record: dict[str, Any]) -> None:
        event = record.get("event")
        role = record.get("role") or "Agent"
        if event == "llm_request":
            turn = record.get("turn", "?")
            self._start_activity(f"{role} · đang chờ model trả lời (lượt {turn})")
        elif event == "llm_stream_started":
            if not self._activity_label:
                self._start_activity(f"{role} · đang nhận phản hồi từ model")
            else:
                self._render_activity()
        elif event in ("llm_output_delta", "llm_tool_call_delta"):
            delta = record.get("delta") or record.get("text") or ""
            self._stream_chars += len(delta)
            self._stream_kind = "tool" if event == "llm_tool_call_delta" else "output"
            now = time.monotonic()
            if now - self._last_stream_ui >= 0.25:
                self._last_stream_ui = now
                self._render_activity()
            return
        elif event == "tool_call_started":
            tool_name = record.get("tool_name", "tool")
            self._start_activity(f"{role} · đang chạy tool {tool_name}")
        elif event == "agent_started":
            self._start_activity(f"{role} · đang khởi động")
        line = pre_events.describe(record)
        if line:
            safe = escape(line)
            self.write(f"[dim]{safe}[/dim]" if line.startswith("   ") else safe)

    def _sync_phase_ui(self) -> None:
        screen = self._main_screen()
        if screen is None:
            return
        in_micro = self.phase == "micro"
        screen.query_one(".controls").display = in_micro
        screen.query_one("#tasks", DataTable).display = in_micro
        screen.query_one("#force-level", Select).disabled = (not in_micro) or self._busy
        screen.query_one("#run-micro", Button).disabled = (not in_micro) or self._busy
        screen.query_one("#stop-micro", Button).disabled = (not in_micro) or (not self._busy)

    def _set_status(self, text: str) -> None:
        screen = self._main_screen()
        if screen is not None:
            screen.query_one("#task-detail", Static).update(text)

    def on_mount(self) -> None:
        table = self.query_one("#tasks", DataTable)
        table.add_columns("Task", "Title", "Kind", "Profile (C,T,S,A)", "Level", "Status", "Run ID")
        table.cursor_type = "row"
        self.set_interval(1.0, self._render_activity)
        self._sync_phase_ui()
        self._refresh_usage_title()
        if self.phase == "micro":
            self._enter_micro()
        else:
            self._set_status("Đang chạy pha Macro (Clarify → BA → SA → PM)... Vui lòng chờ agent tạo bản nháp.")
            if self.pre_artifacts.request():
                self.run_worker(self._macro_session(), exclusive=True)
            else:
                self.push_screen(RequestScreen(), self._request_entered)

    def _request_entered(self, text: str | None) -> None:
        if text:
            self.pre_artifacts.save_request(text)
            self.run_worker(self._macro_session(), exclusive=True)

    async def _run_macro_flow(self, flow: str, note: str | None = None) -> dict | None:
        while True:
            self._start_activity(f"Macro · đang chạy {flow}")
            self.write(f"[bold cyan]{flow}: đang chạy agent...[/bold cyan]")
            try:
                result = await pre_cli._run_flow(
                    flow,
                    self.pre_artifacts,
                    note=note,
                    open_runtime=self.open_macro_runtime,
                    write=lambda _t: None,
                    model=self.model,
                    event_handler=self.on_trace,
                )
                self._stop_activity(f"Macro · {flow} đã hoàn tất.")
                self._refresh_usage_title()
                return result
            except Exception as exc:  # noqa: BLE001 -- keep UI responsive on runtime/provider errors
                self._stop_activity()
                detail = exc if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
                self.write(f"[red]Lỗi: {detail}[/red]")
                choice = await self.push_screen_wait(
                    MessageScreen(f"Lỗi: {detail}", [("retry", "Thử lại"), ("quit", "Thoát")])
                )
                if choice != "retry":
                    return None

    async def _macro_clarify(self) -> bool:
        while True:
            result = await self._run_macro_flow("clarify")
            if result is None:
                return False
            if result["status"] == "done":
                coverage = ", ".join(
                    f"{STATUS_LABELS.get(st, st)}: {cnt}" for st, cnt in result.get("coverage", {}).items()
                )
                msg = (
                    f"Làm rõ xong sau {result['round']} vòng ({result['reason']}).\n"
                    f"{result['answered']} câu trả lời, {result['assumed']} câu giả định.\n"
                    + (f"Độ phủ: {coverage}" if coverage else "")
                )
                self.write(msg)
                choice = await self.push_screen_wait(
                    MessageScreen(msg, [("next", "Tiếp: Business Analyst"), ("close", "Đóng")])
                )
                return choice == "next"
            history = clarify_flow.rounds(self.pre_artifacts)
            questions = history[-1]["questions"]
            for item in history[-1].get("coverage", []):
                if item["status"] in ("partial", "missing"):
                    self.write(
                        f"[yellow]{CATEGORY_LABELS.get(item['category'], item['category'])}: "
                        f"{STATUS_LABELS.get(item['status'], item['status'])}[/yellow]"
                    )
            for idx, question in enumerate(questions, start=1):
                answer = await self.push_screen_wait(QuestionScreen(question, idx, len(questions), len(history)))
                self.write(f"{question['id']}. {question['text']} → [b]{answer}[/b]")
                clarify_flow.save_answers(self.pre_artifacts, {question["id"]: answer})

    async def _macro_draft(self, flow: str, next_label: str) -> bool:
        title, summary = DRAFT_TITLES[flow]
        state = macro_gate.state(self.pre_artifacts, flow)
        if state == "approved":
            self.write(f"[dim]{flow}: đã duyệt trước đó, bỏ qua.[/dim]")
            return True
        if state == "missing" and await self._run_macro_flow(flow) is None:
            return False
        while True:
            md = self.pre_artifacts.read_text(macro_gate.APPROVED_FILE[flow].replace(".json", ".md")) or ""
            action, note = await self.push_screen_wait(
                DraftScreen(f"{title} (bản nháp): góp ý hoặc Approve", md)
            )
            if action == "feedback":
                self.write(f"{flow} · góp ý: {note}")
                if await self._run_macro_flow(flow, note) is None:
                    return False
            elif action == "approve":
                pre_cli._approve(flow, self.pre_artifacts, write=self.write)
                break
            else:
                return False
        data = self.pre_artifacts.read_json(macro_gate.APPROVED_FILE[flow])
        message = f"Đã duyệt {title.lower()}: {summary(data)}.\nKết quả: {self.pre_artifacts.path(macro_gate.APPROVED_FILE[flow])}"
        self.write(message)
        return await self.push_screen_wait(MessageScreen(message, [("next", next_label), ("close", "Đóng")])) == "next"

    async def _macro_session(self) -> None:
        self.write(f"[b]Yêu cầu:[/b] {escape(self.pre_artifacts.request() or '')}")
        if macro_gate.state(self.pre_artifacts, "clarify") != "approved" and not await self._macro_clarify():
            self.exit(0)
            return
        for flow, next_label in DRAFT_FLOWS:
            label = next_label or "Tiếp: Micro Orchestration"
            if not await self._macro_draft(flow, label):
                self.exit(0)
                return
        self._enter_micro()

    def _enter_micro(self) -> None:
        self.phase = "micro"
        self._sync_phase_ui()
        self._set_status("Macro đã duyệt đủ 4 flow. Chọn task hoặc bấm Chạy Micro để bắt đầu.")
        self._reload_table()
        self._refresh_usage_title()
        if self.auto_start_micro:
            self._start_micro_worker()

    def _reload_table(self) -> None:
        screen = self._main_screen()
        if screen is None:
            return
        table = screen.query_one("#tasks", DataTable)
        table.clear()
        tasks_data = self.pre_artifacts.read_json("tasks.json") or {}
        state = self.orch_store.load_state()
        by_id = {t["id"]: t for t in tasks_data.get("tasks", [])}
        order = tasks_data.get("execution_order") or []
        for tid in order:
            t = by_id.get(tid, {})
            rec = state.tasks.get(tid) if state else None
            prof = ",".join(map(str, rec.profile)) if rec and rec.profile else "—"
            dec = rec.decision if rec else None
            lvl = dec.get("level", "—") if dec else "—"
            if dec and dec.get("topology"):
                lvl = f"{lvl} ({dec['topology']})"
            status = rec.status if rec else "pending"
            run_id = (rec.mas_run_id or "—") if rec else "—"
            table.add_row(tid, t.get("title", tid), t.get("kind", ""), prof, lvl, status, run_id, key=tid)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        screen = self._main_screen()
        if screen is None:
            return
        screen.query_one("#force-level", Select).disabled = busy
        screen.query_one("#run-micro", Button).disabled = busy
        screen.query_one("#stop-micro", Button).disabled = not busy

    async def _approval_handler(self, request: dict[str, Any]) -> ApprovalDecision:
        screen = self._main_screen()
        mode = screen.query_one("#approval-mode", Select).value if screen is not None else "manual"
        approved = True if mode == "auto" else await self.push_screen_wait(ApprovalModal(request))
        return ApprovalDecision(
            invocation_id=request["invocation_id"],
            revision=request["revision"],
            operation_id=request["operation_id"],
            arguments_hash=request["arguments_hash"],
            approve=bool(approved),
        )

    def _on_task_event(self, event: dict[str, Any]) -> None:
        kind = event.get("event")
        tid = escape(str(event.get("task_id", "")))
        if kind == "task_ra_started":
            self._start_activity(f"{tid} · đang chấm Requirement Profile (C,T,S,A)")
            self.write(f"{tid} Đang chấm Requirement Profile (C,T,S,A)...")
        elif kind == "task_decided":
            dec = event["decision"]
            topo = escape(str(dec.get("topology") or "fixed"))
            rationale = escape(str(dec.get("rationale") or ""))
            self.write(f"{tid} Controller → {dec['level']} ({topo}): {rationale}")
        elif kind == "task_mas_started":
            self._start_activity(f"{tid} · đang chạy MAS")
            self.write(f"{tid} Đang chạy MAS...")
        elif kind == "task_gate_started":
            self._start_activity(f"{tid} · đang chạy Task Gate")
            self.write(f"{tid} Đang chạy Task Gate...")
        elif kind == "task_passed":
            self._stop_activity()
            self.write(f"[green]{tid} PASS[/green] (run_id={escape(str(event.get('mas_run_id')))})")
        elif kind == "task_failed":
            self._stop_activity()
            self.write(f"[red]{tid} FAIL: {escape(str(event.get('error')))}[/red]")
        elif kind == "task_skipped":
            self._stop_activity()
            self.write(f"[yellow]{tid} SKIPPED[/yellow]")
        self._reload_table()
        self._refresh_usage_title()

    def _selected_force_level(self) -> str | None:
        screen = self._main_screen()
        val = screen.query_one("#force-level", Select).value if screen is not None else "auto"
        return None if val in (None, "auto") else str(val)

    def _start_micro_worker(self) -> None:
        if self._busy or self.phase != "micro":
            return
        self._set_busy(True)
        self.micro_worker = self.run_worker(self._micro_session(), exclusive=True)

    async def _micro_session(self) -> None:
        skip_tasks: list[str] = []
        retry_failed = False
        try:
            while True:
                result = await runner.run_pipeline(
                    self.workspace,
                    config=self.config,
                    force_level=self._selected_force_level(),
                    topology=self.topology,
                    model=self.model,
                    retry_failed=retry_failed,
                    skip_tasks=tuple(skip_tasks),
                    approval_handler=self._approval_handler,
                    event_handler=self.on_trace,
                    on_task_event=self._on_task_event,
                    run_ra=self.run_ra,
                    run_mas=self.run_mas,
                    run_gate=self.run_gate,
                )
                retry_failed = False
                skip_tasks = []
                if result["status"] == "completed":
                    self.write(f"[green]Hoàn tất toàn bộ DAG ({result['total_tasks']} task).[/green]")
                    break
                failed_tid = result.get("failed_task")
                if not failed_tid:
                    break
                action, chosen_level = await self.push_screen_wait(
                    TaskFailureModal(failed_tid, str(result.get("reason") or ""))
                )
                if action == "stop":
                    self.write(f"[yellow]Đã dừng tại {escape(str(failed_tid))}.[/yellow]")
                    break
                if action == "skip":
                    skip_tasks = [failed_tid]
                    continue
                single = await runner.run_single_task(
                    self.workspace,
                    failed_tid,
                    config=self.config,
                    force_level=chosen_level or self._selected_force_level(),
                    topology=self.topology,
                    model=self.model,
                    approval_handler=self._approval_handler,
                    event_handler=self.on_trace,
                    on_task_event=self._on_task_event,
                    run_ra=self.run_ra,
                    run_mas=self.run_mas,
                    run_gate=self.run_gate,
                )
                if single["status"] != "passed":
                    self.write(
                        f"[red]Retry {escape(str(failed_tid))} vẫn thất bại: {escape(str(single.get('error')))}[/red]"
                    )
        except asyncio.CancelledError:
            self.write("[yellow]Đã hủy phiên Micro; tiến trình đã lưu.[/yellow]")
        except Exception as exc:  # noqa: BLE001 -- surface runtime/state errors instead of failing silently
            msg = f"Lỗi Micro ({type(exc).__name__}): {exc}"
            self.write(f"[red]{escape(msg)}[/red]")
            await self.push_screen_wait(MessageScreen(msg, [("close", "Đóng")]))
        finally:
            self._stop_activity()
            self._reload_table()
            self._refresh_usage_title()
            self._set_busy(False)
            self.micro_worker = None

    @on(Button.Pressed, "#run-micro")
    def _on_run_micro(self) -> None:
        self._start_micro_worker()

    @on(Button.Pressed, "#stop-micro")
    def _on_stop_micro(self) -> None:
        if self.micro_worker is not None:
            self.micro_worker.cancel()

    @on(DataTable.RowSelected, "#tasks")
    def _on_row_selected(self, event: DataTable.RowSelected) -> None:
        tid = str(event.row_key.value)
        state = self.orch_store.load_state()
        rec = state.tasks.get(tid) if state else None
        detail = self.query_one("#task-detail", Static)
        if not rec:
            detail.update(f"Task {tid}: chưa chạy.")
            return
        rationale = (rec.decision or {}).get("rationale") or "Chưa có quyết định."
        gate_info = (rec.gate_result or {}).get("summary") or "—"
        err = f" | Error: {rec.error}" if rec.error else ""
        detail.update(f"{tid} [{rec.status}]: {rationale} | Gate: {gate_info}{err}")


def run_tui(
    workspace: Path,
    *,
    model: str | None = None,
    force_level: str | None = None,
    topology: str | None = None,
) -> int:
    OrchestrationApp(
        workspace,
        model=model,
        force_level=force_level,
        topology=topology,
    ).run()
    return 0
