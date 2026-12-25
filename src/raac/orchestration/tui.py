"""Unified Swarm Orchestrator Textual TUI cho raac.orchestration (Macro -> RA -> Micro)."""

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any, ClassVar

import yaml
from textual import on
from textual.app import App, ComposeResult
from textual.command import CommandPalette
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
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
from raac.pre_executor.runtime import PROJECT
from raac.pre_executor.tui import CSS as PRE_CSS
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
from .store import OrchestrationArtifacts, _sum_usage, macro_only_usage
from .tui_view import (
    TuiTelemetry,
    format_cache,
    format_elapsed,
    format_log_line,
    format_tokens,
    render_collab_divider,
    render_four_axis_profile,
    render_phase_badge,
    render_topology_diagram,
    resolve_palette,
)

FORCE_LEVEL_CHOICES = [
    ("Auto (RAAC v1)", "auto"),
    ("Force L1", "L1"),
    ("Force L2", "L2"),
    ("Force L3", "L3"),
    ("Force L4", "L4"),
]
APPROVAL_MODE_CHOICES = [
    ("Ask each time", "manual"),
    ("Auto approve", "auto"),
]

CSS = PRE_CSS + """
* {
    scrollbar-size: 1 1;
    scrollbar-color: $panel-lighten-2 45%;
    scrollbar-color-hover: $primary 75%;
    scrollbar-color-active: $primary;
    scrollbar-background: transparent;
    scrollbar-background-hover: transparent;
    scrollbar-background-active: transparent;
    scrollbar-corner-color: transparent;
}
Screen {
    background: $background;
    color: $text;
}
RequestScreen, QuestionScreen, MessageScreen {
    align: center middle;
    background: $background;
}
RequestScreen Header, DraftScreen Header {
    height: 2;
    background: $surface;
    color: $text;
    border-bottom: solid $panel-lighten-2;
}
#dialog, #modal {
    background: $surface;
    border: round $panel-lighten-2;
    padding: 1 2;
}
#dialog Label, #modal Label {
    color: $text;
    text-style: bold;
    margin-bottom: 1;
}
#request {
    height: 10;
    background: $background;
    color: $text;
    border: round $panel-lighten-2;
}
#request:focus {
    border: round $primary;
}
DraftScreen #draft {
    background: $background;
    border: round $panel-lighten-2;
}
DraftScreen #note, QuestionScreen #answer {
    background: $background;
    border: round $panel-lighten-2;
}
#dialog Button, #modal Button, DraftScreen .buttons Button {
    height: 1;
    min-width: 10;
    padding: 0 2;
    border: none;
}
ApprovalModal, TaskFailureModal { align: center middle; }
#modal { width: 82%; max-width: 100; height: auto; }
#modal-body { max-height: 16; margin: 1 0; }

CommandPalette {
    background: $background 65%;
}
CommandPalette > Vertical {
    margin-top: 2;
    background: $surface;
}
CommandPalette #--input {
    background: $surface;
    border: round $panel-lighten-2;
    padding: 0 1;
}
CommandPalette #--input.--list-visible {
    border-bottom: solid $panel-lighten-2;
}
CommandPalette SearchIcon {
    display: none;
}
CommandPalette CommandInput {
    background: $surface;
    color: $text;
    border: none;
}
CommandPalette #--input Button {
    height: 1;
    min-width: 5;
    border: none;
    background: transparent;
    color: $text-muted;
}
CommandPalette #--input Button:hover {
    background: $boost;
    color: $text;
}
CommandPalette #--results {
    background: $surface;
    border: round $panel-lighten-2;
    border-top: none;
}
CommandPalette CommandList {
    background: $surface;
    color: $text;
    border: none;
}
CommandPalette CommandList > .option-list--option-highlighted {
    background: $boost;
    color: $primary;
    text-style: bold;
}

#swarm-header {
    dock: top;
    height: 2;
    background: $surface;
    border-bottom: solid $panel-lighten-2;
    padding: 0 1;
}
#cmd-palette {
    min-width: 3;
    width: 3;
    height: 1;
    margin: 0 1 0 0;
    padding: 0;
    background: transparent;
    color: $text-muted;
    border: none;
}
#cmd-palette:hover, #cmd-palette:focus {
    background: $boost;
    color: $text;
}
#hdr-title {
    width: auto;
    color: $text;
    text-style: bold;
    padding: 0 1 0 0;
}
#hdr-phase {
    width: auto;
    color: $accent;
    text-style: bold;
    padding: 0 1;
}
#hdr-spacer { width: 1fr; }
#hdr-elapsed {
    width: auto;
    color: $text-muted;
    padding: 0 1;
}
#hdr-tokens {
    width: auto;
    color: $primary;
    text-style: bold;
    padding: 0 0 0 1;
}

#main-body {
    height: 1fr;
    padding: 0 1;
}
#flightdeck {
    width: 34;
    height: 1fr;
    background: $surface;
    border: round $panel-lighten-2;
    padding: 0 1;
    margin-right: 1;
}
.fd-title {
    color: $text-muted;
    text-style: bold;
    border-bottom: solid $panel-lighten-2;
}
.fd-block {
    height: auto;
    margin-bottom: 1;
}
.controls {
    width: 100%;
    height: auto;
    margin: 1 0;
}
.controls Select {
    width: 100%;
    height: 1;
    margin-top: 1;
}
.controls SelectCurrent {
    background: $panel;
    color: $text;
    border: none;
    padding: 0 1;
}
.controls SelectCurrent:hover,
.controls Select:focus > SelectCurrent {
    background: $boost;
}
.ctrl-buttons {
    width: 100%;
    height: 1;
}
.ctrl-buttons Button {
    min-width: 0;
    width: 1fr;
    height: 1;
    padding: 0 1;
    border: none;
}
#run-micro {
    margin-right: 1;
}
#stop-micro {
    margin-right: 0;
}

#phase-panels {
    width: 1fr;
    height: 1fr;
}
.panel {
    height: auto;
    background: $surface;
    border: round $panel-lighten-2;
    padding: 0 1;
    margin-bottom: 0;
}
.panel-title {
    color: $accent;
    text-style: bold;
}
#macro-checklist {
    height: auto;
    margin-bottom: 0;
}
#tasks {
    height: 5;
    background: $background;
}
#ra-body {
    height: auto;
}
#collab-divider {
    height: 1;
    content-align: center middle;
    color: $accent;
    background: $boost;
    margin-bottom: 0;
}
#micro-topology {
    height: auto;
    padding: 0 1;
    color: $primary;
}
#status-bar {
    height: 1;
    margin-top: 0;
}
#spinner {
    width: 4;
    height: 1;
    margin-right: 1;
    display: none;
    color: $warning;
}
#task-detail {
    width: 1fr;
    height: 1;
    color: $text-muted;
}
#micro-live {
    height: auto;
    color: $text-muted;
    padding-top: 0;
}
#panel-summary {
    display: none;
    border: round $success;
}
#summary-body {
    height: auto;
    margin: 1 0;
}

#fd-agents-scroll {
    height: auto;
    max-height: 5;
}
#session-log {
    height: 30%;
    min-height: 8;
    max-height: 13;
    background: $surface;
    border-top: solid $panel-lighten-2;
    padding: 0 1;
}
#prompt-bar {
    height: 1;
    margin-bottom: 0;
}
#toggle-prompt {
    min-width: 5;
    width: 5;
    height: 1;
    padding: 0;
    margin-right: 1;
    background: $panel;
    color: $primary;
    border: none;
}
#toggle-prompt:hover {
    background: $primary;
    color: $background;
}
#prompt-preview {
    width: 1fr;
    height: 1;
    color: $text-muted;
}
#prompt-full {
    display: none;
    height: 1fr;
    background: $background;
    border: round $primary;
    padding: 0 1;
}
#log {
    height: 1fr;
    background: $background;
    border: round $panel-lighten-2;
}
"""


def _load_token_limit() -> int:
    try:
        raw = yaml.safe_load((PROJECT / "configs/harness.yaml").read_text(encoding="utf-8-sig")) or {}
        limit = int(raw.get("token_limit") or 0)
        return limit if limit > 0 else 500_000
    except OSError:
        return 500_000


class _SafeCommandPalette(CommandPalette):
    """Tránh bug Textual 6.x: kéo chuột chọn chữ trong CommandPalette thiếu 'screen--selection'."""

    ALLOW_SELECT = False
    COMPONENT_CLASSES = CommandPalette.COMPONENT_CLASSES | {"screen--selection"}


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
                yield Button("L4", id="retry-l4", variant="warning")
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
            "retry-l4": ("retry", "L4"),
            "skip": ("skip", None),
            "stop": ("stop", None),
        }
        self.dismiss(mapping.get(event.button.id, ("stop", None)))


class OrchestrationApp(App):
    TITLE = "RAAC v1.0"
    CSS = CSS
    BINDINGS: ClassVar = [
        ("ctrl+p", "command_palette", "Palette"),
        ("ctrl+q", "quit", "Thoát"),
    ]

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
        self.active_stage = ""
        self.selected_task_id: str | None = None
        self.micro_worker = None
        self._busy = False
        self._summary_override = False
        self._prompt_expanded = False
        self._token_limit = _load_token_limit()
        self.telemetry = TuiTelemetry()
        self._activity_label: str = ""
        self._activity_started: float | None = None
        self._stream_chars: int = 0
        self._stream_kind: str = ""
        self._last_stream_ui: float = 0.0
        self._micro_lines: list[str] = []

    def compose(self) -> ComposeResult:
        with Horizontal(id="swarm-header"):
            yield Button("≡", id="cmd-palette", tooltip="Command Palette (Ctrl+P)")
            yield Static("RAAC v1.0", id="hdr-title")
            yield Static("[ MACRO ]", id="hdr-phase")
            yield Static("", id="hdr-spacer")
            yield Static("00:00", id="hdr-elapsed")
            yield Static("in 0 · out 0 · cache 0 · total 0/500k", id="hdr-tokens")

        with Horizontal(id="main-body"):
            with VerticalScroll(id="flightdeck"):
                yield Static("FLIGHTDECK", classes="fd-title")
                with Vertical(classes="controls"):
                    with Horizontal(classes="ctrl-buttons"):
                        yield Button("Run Micro", id="run-micro", variant="primary")
                        yield Button("Stop", id="stop-micro", variant="error", disabled=True)
                    yield Select(
                        FORCE_LEVEL_CHOICES,
                        value=self.force_level or "auto",
                        allow_blank=False,
                        compact=True,
                        id="force-level",
                    )
                    yield Select(
                        APPROVAL_MODE_CHOICES,
                        value="manual",
                        allow_blank=False,
                        compact=True,
                        id="approval-mode",
                    )
                yield Static("METRICS", classes="fd-title")
                yield Static("", id="fd-metrics", classes="fd-block")
                yield Static("PERMISSIONS", classes="fd-title")
                yield Static("", id="fd-gate", classes="fd-block")
                yield Static("AGENTS", classes="fd-title")
                with VerticalScroll(id="fd-agents-scroll"):
                    yield Static("", id="fd-agents")

            with VerticalScroll(id="phase-panels"):
                with Vertical(id="panel-summary", classes="panel"):
                    yield Static("RUN SUMMARY · COMPLETED", classes="panel-title")
                    yield Static("", id="summary-body")
                    yield Button("Xem chi tiết panels", id="toggle-summary")

                with Vertical(id="panel-macro", classes="panel"):
                    yield Static("1. MACRO (PLANNING)", classes="panel-title")
                    yield Static("", id="macro-checklist")
                    yield DataTable(id="tasks")

                with Vertical(id="panel-ra", classes="panel"):
                    yield Static("2. REQUIREMENT ANALYST (4-AXIS PROFILE)", classes="panel-title")
                    yield Static("", id="ra-body")

                yield Static(render_collab_divider(None), id="collab-divider")

                with Vertical(id="panel-micro", classes="panel"):
                    yield Static("4. MICRO (EXECUTION)", classes="panel-title")
                    yield Static(render_topology_diagram(None, None), id="micro-topology")
                    with Horizontal(id="status-bar"):
                        yield LoadingIndicator(id="spinner")
                        yield Static("Chọn task hoặc bấm Chạy Micro để bắt đầu.", id="task-detail", markup=False)
                    yield Static("Chờ tín hiệu Micro agent...", id="micro-live", markup=False)

        with Vertical(id="session-log"):
            with Horizontal(id="prompt-bar"):
                yield Button("[+]", id="toggle-prompt")
                yield Static("Prompt: (chưa có yêu cầu)", id="prompt-preview", markup=False)
            with VerticalScroll(id="prompt-full"):
                yield Static("", id="prompt-full-text", markup=False)
            yield RichLog(id="log", wrap=True, markup=True)
        yield Footer()

    def _main_screen(self):
        return self.screen_stack[0] if self.is_running and self.screen_stack else None

    def action_command_palette(self) -> None:
        if not self.use_command_palette or any(isinstance(scr, CommandPalette) for scr in self.screen_stack):
            return
        self.push_screen(_SafeCommandPalette(id="--command-palette"))

    async def push_screen_wait(self, screen, *args, **kwargs):
        while self.is_running and isinstance(self.screen, CommandPalette):
            await asyncio.sleep(0.1)
        return await super().push_screen_wait(screen, *args, **kwargs)

    def _current_log_phase(self) -> str:
        if self.phase == "macro":
            return "macro"
        if self.active_stage == "ra":
            return "ra"
        return "micro"

    def _palette(self) -> dict[str, str]:
        return resolve_palette(self.get_css_variables())

    def watch_theme(self, _old_theme: str, _new_theme: str) -> None:
        if self.is_running:
            self._refresh_dashboard()

    def write(self, text: str, *, phase: str | None = None, tag: str | None = None, raw: bool = False) -> None:
        screen = self._main_screen()
        if screen is not None:
            line = text if raw else format_log_line(
                phase or self._current_log_phase(), text, tag=tag, palette=self._palette()
            )
            screen.query_one("#log", RichLog).write(line)

    def _usage_totals(self) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
        macro = macro_only_usage(self.pre_artifacts)
        ra = RaArtifacts(self.workspace).usage_total()
        state = self.orch_store.load_state()
        attempts = [att.usage for rec in state.tasks.values() for att in rec.attempts] if state else ()
        return macro, ra, _sum_usage(attempts)

    def _is_completed(self, state) -> bool:
        return bool(state and state.tasks and all(r.status in {"passed", "skipped"} for r in state.tasks.values()))

    def _refresh_prompt_bar(self) -> None:
        screen = self._main_screen()
        if screen is None:
            return
        req = (self.pre_artifacts.request() or "").strip()
        one_line = " ".join(req.split())
        preview = f"Prompt: {one_line[:96]}{'…' if len(one_line) > 96 else ''}" if one_line else "Prompt: (chưa có yêu cầu)"
        screen.query_one("#prompt-preview", Static).update(preview)
        screen.query_one("#prompt-full-text", Static).update(req or "(chưa có yêu cầu)")

    def _refresh_macro_checklist(self, p: dict[str, str]) -> None:
        screen = self._main_screen()
        if screen is None:
            return
        labels = (
            ("clarify", "Clarifier"),
            ("business_analyst", "BA"),
            ("solution_architect", "SA"),
            ("project_manager", "PM"),
        )
        chips = []
        for flow, name in labels:
            st = macro_gate.state(self.pre_artifacts, flow)
            if self.phase == "macro" and self.active_stage == flow:
                chips.append(f"[bold {p['primary']}]{self.telemetry.spin_icon()} {name}[/bold {p['primary']}]")
            elif st == "approved":
                chips.append(f"[{p['success']}]✓ {name}[/{p['success']}]")
            elif st in {"draft", "stale"}:
                chips.append(f"[{p['warning']}]~ {name}[/{p['warning']}]")
            else:
                chips.append(f"[dim]· {name}[/dim]")
        screen.query_one("#macro-checklist", Static).update("   ".join(chips))

    def _refresh_ra_and_micro_panels(self, state, p: dict[str, str]) -> None:
        screen = self._main_screen()
        if screen is None:
            return
        tasks_data = self.pre_artifacts.read_json("tasks.json") or {}
        by_id = {t["id"]: t for t in tasks_data.get("tasks", [])}
        order = tasks_data.get("execution_order") or []
        tid = self.selected_task_id if self.selected_task_id in by_id else (order[0] if order else None)
        if state and not self.selected_task_id:
            for candidate in order:
                if candidate in state.tasks and state.tasks[candidate].status in {"running", "failed"}:
                    tid = candidate
                    break
        rec = state.tasks.get(tid) if (state and tid) else None
        ra_profiles = (RaArtifacts(self.workspace).read_json("requirement_profile.json") or {}).get("profiles", {})
        ra_entry = ra_profiles.get(tid) if tid else None
        profile = (rec.profile if rec and rec.profile else None) or (ra_entry.get("profile") if ra_entry else None)
        title = by_id.get(tid, {}).get("title", "") if tid else ""
        label = f"{tid} · {title}" if tid else "—"
        summary = (ra_entry or {}).get("summary", "")
        screen.query_one("#ra-body", Static).update(
            render_four_axis_profile(profile, task_label=label, summary=summary, palette=p)
        )
        decision = rec.decision if rec else None
        screen.query_one("#collab-divider", Static).update(render_collab_divider(decision, palette=p))
        lvl = (decision or {}).get("level")
        topo = (decision or {}).get("topology")
        screen.query_one("#micro-topology", Static).update(
            render_topology_diagram(lvl, topo, active_role=self.telemetry.active_role, palette=p)
        )
        live_text = "\n".join(self._micro_lines[-4:]) if self._micro_lines else "Chờ tín hiệu Micro agent..."
        screen.query_one("#micro-live", Static).update(live_text)

    def _refresh_dashboard(self) -> None:
        screen = self._main_screen()
        if screen is None:
            return
        p = self._palette()
        self.telemetry.spin_tick += 1
        macro, ra, micro = self._usage_totals()
        macro_tokens = (macro.get("prompt_tokens") or 0) + (macro.get("completion_tokens") or 0)
        ra_tokens = (ra.get("prompt_tokens") or 0) + (ra.get("completion_tokens") or 0)
        micro_tokens = (micro.get("prompt_tokens") or 0) + (micro.get("completion_tokens") or 0)
        micro_calls = micro.get("calls") or 0
        prompt_tokens = (
            (macro.get("prompt_tokens") or 0)
            + (ra.get("prompt_tokens") or 0)
            + (micro.get("prompt_tokens") or 0)
            + self.telemetry.live_input_tokens
        )
        output_tokens = (
            (macro.get("completion_tokens") or 0)
            + (ra.get("completion_tokens") or 0)
            + (micro.get("completion_tokens") or 0)
            + self.telemetry.live_output_tokens
        )
        cached_tokens = (
            (macro.get("cached_tokens") or 0)
            + (ra.get("cached_tokens") or 0)
            + (micro.get("cached_tokens") or 0)
            + self.telemetry.live_cached_tokens
        )
        input_tokens = prompt_tokens
        total_tokens = prompt_tokens + output_tokens
        state = self.orch_store.load_state()
        completed = self._is_completed(state)

        screen.query_one("#hdr-phase", Static).update(
            render_phase_badge(self.phase, self.active_stage, completed=completed)
        )
        screen.query_one("#hdr-elapsed", Static).update(format_elapsed(self.telemetry.elapsed_seconds()))
        screen.query_one("#hdr-tokens", Static).update(
            f"in {format_tokens(input_tokens)} · out {format_tokens(output_tokens)} "
            f"· cache {format_cache(cached_tokens)} · total {format_tokens(total_tokens)}/{format_tokens(self._token_limit)}"
        )

        lvl_sel = self._selected_force_level() or "auto"
        appr_sel = screen.query_one("#approval-mode", Select).value
        effort = 4 if (self._busy or self.telemetry.active_role) else (2 if self.phase == "macro" else 1)
        screen.query_one("#fd-metrics", Static).update(
            self.telemetry.render_metrics(
                mode=f"{lvl_sel}/{appr_sel}",
                effort_level=effort,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_tokens=cached_tokens,
                total_tokens=total_tokens,
                token_limit=self._token_limit,
                palette=p,
            )
        )
        screen.query_one("#fd-gate", Static).update(self.telemetry.render_gate(palette=p))
        screen.query_one("#fd-agents", Static).update(self.telemetry.render_agents(palette=p))
        self._refresh_macro_checklist(p)
        self._refresh_ra_and_micro_panels(state, p)

        show_summary = completed and not self._summary_override
        screen.query_one("#panel-summary").display = show_summary
        for panel_id in ("#panel-macro", "#panel-ra", "#collab-divider", "#panel-micro"):
            screen.query_one(panel_id).display = not show_summary
        if show_summary and state:
            passed = sum(1 for r in state.tasks.values() if r.status == "passed")
            skipped = sum(1 for r in state.tasks.values() if r.status == "skipped")
            screen.query_one("#summary-body", Static).update("\n".join([
                f"[{p['success']}]✓ Hoàn tất {passed}/{len(state.tasks)} task[/{p['success']}]"
                + (f" [{p['warning']}](skip {skipped})[/{p['warning']}]" if skipped else ""),
                f"[dim]Elapsed :[/dim] {format_elapsed(self.telemetry.elapsed_seconds())}",
                (f"[dim]Tokens  :[/dim] in {format_tokens(input_tokens)} · out {format_tokens(output_tokens)} "
                 f"· cache {format_cache(cached_tokens)} · total [{p['primary']}]{format_tokens(total_tokens)}[/{p['primary']}] "
                 f"(Macro {format_tokens(macro_tokens)} · RA {format_tokens(ra_tokens)} · Micro {format_tokens(micro_tokens)} / {micro_calls} calls)"),
                f"[dim]Cost    :[/dim] [{p['success']}]n/a[/{p['success']}]",
                (f"[dim]Tools   :[/dim] allowed={self.telemetry.perm_allowed}, denied={self.telemetry.perm_denied} "
                 f"(file={self.telemetry.tool_types['file']}, shell={self.telemetry.tool_types['shell']}, other={self.telemetry.tool_types['other']})"),
            ]))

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
        self._refresh_dashboard()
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
        tag = self.telemetry.record_trace(record)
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
            self.write(line, tag=tag)
            if self.phase == "micro":
                self._micro_lines.append(line)
                self._micro_lines = self._micro_lines[-12:]
        self._refresh_dashboard()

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
        self._refresh_prompt_bar()
        self._refresh_dashboard()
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
            self._refresh_prompt_bar()
            self.run_worker(self._macro_session(), exclusive=True)

    async def _run_macro_flow(self, flow: str, note: str | None = None) -> dict | None:
        while True:
            self.active_stage = flow
            self._start_activity(f"Macro · đang chạy {flow}")
            self.write(f"{flow}: đang chạy agent...", phase="macro")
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
                self.telemetry.reset_live_usage()
                self._stop_activity(f"Macro · {flow} đã hoàn tất.")
                self._refresh_dashboard()
                return result
            except Exception as exc:  # noqa: BLE001 -- keep UI responsive on runtime/provider errors
                self._stop_activity()
                detail = exc if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
                self.write(f"Lỗi: {detail}", phase="macro", tag="error")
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
                self.write(msg, phase="macro", tag="pass")
                return True
            history = clarify_flow.rounds(self.pre_artifacts)
            questions = history[-1]["questions"]
            for item in history[-1].get("coverage", []):
                if item["status"] in ("partial", "missing"):
                    self.write(
                        f"{CATEGORY_LABELS.get(item['category'], item['category'])}: "
                        f"{STATUS_LABELS.get(item['status'], item['status'])}",
                        phase="macro",
                    )
            for idx, question in enumerate(questions, start=1):
                answer = await self.push_screen_wait(QuestionScreen(question, idx, len(questions), len(history)))
                self.write(f"{question['id']}. {question['text']} → {answer}", phase="macro")
                clarify_flow.save_answers(self.pre_artifacts, {question["id"]: answer})

    async def _macro_draft(self, flow: str) -> bool:
        title, summary = DRAFT_TITLES[flow]
        state = macro_gate.state(self.pre_artifacts, flow)
        if state == "approved":
            self.write(f"{flow}: đã duyệt trước đó, bỏ qua.", phase="macro")
            return True
        if state == "missing" and await self._run_macro_flow(flow) is None:
            return False
        while True:
            md = self.pre_artifacts.read_text(macro_gate.APPROVED_FILE[flow].replace(".json", ".md")) or ""
            action, note = await self.push_screen_wait(
                DraftScreen(f"{title} (bản nháp): góp ý hoặc Approve", md)
            )
            if action == "feedback":
                self.write(f"{flow} · góp ý: {note}", phase="macro")
                if await self._run_macro_flow(flow, note) is None:
                    return False
            elif action == "approve":
                pre_cli._approve(flow, self.pre_artifacts, write=lambda t: self.write(t, phase="macro", tag="pass"))
                break
            else:
                return False
        data = self.pre_artifacts.read_json(macro_gate.APPROVED_FILE[flow])
        message = f"Đã duyệt {title.lower()}: {summary(data)}.\nKết quả: {self.pre_artifacts.path(macro_gate.APPROVED_FILE[flow])}"
        self.write(message, phase="macro", tag="pass")
        return True

    async def _macro_session(self) -> None:
        self._refresh_prompt_bar()
        self.write(f"Yêu cầu: {self.pre_artifacts.request() or ''}", phase="macro")
        if macro_gate.state(self.pre_artifacts, "clarify") != "approved" and not await self._macro_clarify():
            self.exit(0)
            return
        for flow, _next_label in DRAFT_FLOWS:
            if not await self._macro_draft(flow):
                self.exit(0)
                return
        self.active_stage = ""
        self._enter_micro()

    def _enter_micro(self) -> None:
        self.phase = "micro"
        self.active_stage = ""
        self._sync_phase_ui()
        self._set_status("Macro đã duyệt đủ 4 flow. Chọn task hoặc bấm Chạy Micro để bắt đầu.")
        self._reload_table()
        self._refresh_dashboard()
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
        self._sync_phase_ui()

    async def _approval_handler(self, request: dict[str, Any]) -> ApprovalDecision:
        screen = self._main_screen()
        mode = screen.query_one("#approval-mode", Select).value if screen is not None else "manual"
        if mode == "auto":
            approved = True
        else:
            self.telemetry.perm_pending += 1
            self._refresh_dashboard()
            approved = bool(await self.push_screen_wait(ApprovalModal(request)))
        self.telemetry.record_approval(approved)
        self._refresh_dashboard()
        return ApprovalDecision(
            invocation_id=request["invocation_id"],
            revision=request["revision"],
            operation_id=request["operation_id"],
            arguments_hash=request["arguments_hash"],
            approve=bool(approved),
        )

    def _on_task_event(self, event: dict[str, Any]) -> None:
        kind = event.get("event")
        tid = str(event.get("task_id", ""))
        if tid:
            self.selected_task_id = tid
        if kind == "task_ra_started":
            self.active_stage = "ra"
            self._start_activity(f"{tid} · đang chấm Requirement Profile (C,T,S,A)")
            self.write(f"{tid} Đang chấm Requirement Profile (C,T,S,A)...", phase="ra")
        elif kind == "task_ra_completed":
            self.telemetry.reset_live_usage()
        elif kind == "task_decided":
            dec = event["decision"]
            topo = str(dec.get("topology") or "fixed")
            rationale = str(dec.get("rationale") or "")
            self.write(f"{tid} Controller → {dec['level']} ({topo}): {rationale}", phase="ra", tag="pass")
        elif kind == "task_mas_started":
            self.active_stage = "mas"
            self._start_activity(f"{tid} · đang chạy MAS")
            self.write(f"{tid} Đang chạy MAS...", phase="micro")
        elif kind == "task_gate_started":
            self.active_stage = "gate"
            self._start_activity(f"{tid} · đang chạy Task Gate")
            self.write(f"{tid} Đang chạy Task Gate...", phase="micro", tag="gate")
        elif kind == "task_passed":
            self.telemetry.reset_live_usage()
            self.active_stage = ""
            self._stop_activity()
            self.write(f"{tid} PASS (run_id={event.get('mas_run_id')})", phase="micro", tag="pass")
        elif kind == "task_failed":
            self.telemetry.reset_live_usage()
            self.active_stage = ""
            self._stop_activity()
            self.write(f"{tid} FAIL: {event.get('error')}", phase="micro", tag="error")
        elif kind == "task_skipped":
            self.active_stage = ""
            self._stop_activity()
            self.write(f"{tid} SKIPPED", phase="micro", tag="gate")
        self._reload_table()
        self._refresh_dashboard()

    def _selected_force_level(self) -> str | None:
        screen = self._main_screen()
        val = screen.query_one("#force-level", Select).value if screen is not None else "auto"
        return None if val in (None, "auto") else str(val)

    def _start_micro_worker(self) -> None:
        if self._busy or self.phase != "micro":
            return
        self._summary_override = False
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
                    self.write(f"Hoàn tất toàn bộ DAG ({result['total_tasks']} task).", phase="micro", tag="pass")
                    break
                failed_tid = result.get("failed_task")
                if not failed_tid:
                    break
                action, chosen_level = await self.push_screen_wait(
                    TaskFailureModal(failed_tid, str(result.get("reason") or ""))
                )
                if action == "stop":
                    self.write(f"Đã dừng tại {failed_tid}.", phase="micro", tag="gate")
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
                        f"Retry {failed_tid} vẫn thất bại: {single.get('error')}", phase="micro", tag="error"
                    )
        except asyncio.CancelledError:
            self.write("Đã hủy phiên Micro; tiến trình đã lưu.", phase="micro", tag="gate")
        except Exception as exc:  # noqa: BLE001 -- surface runtime/state errors instead of failing silently
            msg = f"Lỗi Micro ({type(exc).__name__}): {exc}"
            self.write(msg, phase="micro", tag="error")
            await self.push_screen_wait(MessageScreen(msg, [("close", "Đóng")]))
        finally:
            self.active_stage = ""
            self._stop_activity()
            self._reload_table()
            self._refresh_dashboard()
            self._set_busy(False)
            self.micro_worker = None

    @on(Button.Pressed, "#cmd-palette")
    def _on_cmd_palette(self) -> None:
        self.action_command_palette()

    @on(Button.Pressed, "#toggle-prompt")
    def _on_toggle_prompt(self) -> None:
        self._prompt_expanded = not self._prompt_expanded
        screen = self._main_screen()
        if screen is not None:
            screen.query_one("#prompt-full").display = self._prompt_expanded
            screen.query_one("#log", RichLog).display = not self._prompt_expanded
            screen.query_one("#toggle-prompt", Button).label = "[-]" if self._prompt_expanded else "[+]"

    @on(Button.Pressed, "#toggle-summary")
    def _on_toggle_summary(self) -> None:
        self._summary_override = True
        self._refresh_dashboard()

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
        self.selected_task_id = tid
        state = self.orch_store.load_state()
        rec = state.tasks.get(tid) if state else None
        detail = self.query_one("#task-detail", Static)
        if not rec:
            detail.update(f"Task {tid}: chưa chạy.")
            self._refresh_dashboard()
            return
        rationale = (rec.decision or {}).get("rationale") or "Chưa có quyết định."
        gate_info = (rec.gate_result or {}).get("summary") or "—"
        err = f" | Error: {rec.error}" if rec.error else ""
        detail.update(f"{tid} [{rec.status}]: {rationale} | Gate: {gate_info}{err}")
        self._refresh_dashboard()


def _should_skip_win32_key(key: str, vk_code: int, ctrl_state: int) -> bool:
    """Giữ nguyên ký tự Unicode từ bộ gõ tiếng Việt (UniKey/EVKey/Telex) kể cả khi bật NumLock/CapsLock/Shift."""
    if not key or key == "\x00":
        return True
    # Chỉ bỏ qua sự kiện vk=0 khi giữ Ctrl/Alt (0x000F) kèm ký tự ASCII; không chặn ký tự Unicode (>=128).
    return bool(vk_code == 0 and (ctrl_state & 0x000F) and ord(key) < 128)


def _patch_windows_ime_input() -> None:
    """Sửa bug Textual win32 EventMonitor làm rơi ký tự Unicode từ UniKey/EVKey khi NumLock/CapsLock bật."""
    if sys.platform != "win32":
        return
    try:
        from ctypes import byref, wintypes

        from textual.drivers import win32
    except Exception:  # noqa: BLE001 -- never break startup on non-standard environments
        return
    if getattr(win32.EventMonitor, "_raac_ime_patched", False):
        return

    class _ImeEventMonitor(win32.EventMonitor):
        _raac_ime_patched = True

        def run(self) -> None:
            exit_requested = self.exit_event.is_set
            parser = win32.XTermParser(debug=win32.constants.DEBUG)
            try:
                read_count = wintypes.DWORD(0)
                h_in = win32.GetStdHandle(win32.STD_INPUT_HANDLE)
                input_records = (win32.INPUT_RECORD * 1024)()
                read_console = win32.KERNEL32.ReadConsoleInputW
                keys: list[str] = []
                while not exit_requested():
                    for event in parser.tick():
                        self.process_event(event)
                    if win32.wait_for_handles([h_in], 100) is None:
                        continue
                    read_console(h_in, byref(input_records), 1024, byref(read_count))
                    del keys[:]
                    new_size = None
                    for rec in input_records[: read_count.value]:
                        if rec.EventType == 0x0001:
                            ke = rec.Event.KeyEvent
                            if ke.bKeyDown and not _should_skip_win32_key(
                                ke.uChar.UnicodeChar, ke.wVirtualKeyCode, ke.dwControlKeyState
                            ):
                                keys.append(ke.uChar.UnicodeChar * max(1, ke.wRepeatCount))
                        elif rec.EventType == 0x0004:
                            size = rec.Event.WindowBufferSizeEvent.dwSize
                            new_size = (size.X, size.Y)
                    if keys:
                        decoded = "".join(keys).encode("utf-16", "surrogatepass").decode("utf-16")
                        for event in parser.feed(decoded):
                            self.process_event(event)
                    if new_size is not None:
                        self.on_size_change(*new_size)
            except Exception as error:  # noqa: BLE001 -- match Textual's EventMonitor error handling
                self.app.log.error(f"EVENT MONITOR ERROR: {error}")

    win32.EventMonitor = _ImeEventMonitor


def run_tui(
    workspace: Path,
    *,
    model: str | None = None,
    force_level: str | None = None,
    topology: str | None = None,
) -> int:
    _patch_windows_ime_input()
    OrchestrationApp(
        workspace,
        model=model,
        force_level=force_level,
        topology=topology,
    ).run()
    return 0
