"""Pure state & ASCII rendering helpers cho Swarm Orchestrator TUI."""

from dataclasses import dataclass, field
from datetime import datetime
from time import monotonic
from typing import Any

from rich.markup import escape

FILE_TOOLS = frozenset({
    "read_file", "write_file", "edit_file",
    "replace_text", "list_files", "search_repo", "outline", "read_symbol",
    "delete_file", "create_file",
})
SHELL_TOOLS = frozenset({
    "run_command", "run_tests",
})
SPIN_FRAMES = ("|", "/", "-", "\\")

DEFAULT_PALETTE: dict[str, str] = {
    "primary": "#58a6ff",
    "accent": "#a371f7",
    "success": "#3fb950",
    "warning": "#f0883e",
    "error": "#f85149",
}


def resolve_palette(css_vars: dict[str, str] | None = None) -> dict[str, str]:
    """Trích bộ màu hex hợp lệ từ Textual theme variables cho Rich markup."""
    if not css_vars:
        return dict(DEFAULT_PALETTE)
    out = dict(DEFAULT_PALETTE)
    for key in DEFAULT_PALETTE:
        val = str(css_vars.get(key) or "").strip()
        if val.startswith("#"):
            out[key] = val
    return out


def classify_tool(tool_name: str) -> str:
    name = (tool_name or "").strip().lower()
    if name in FILE_TOOLS:
        return "file"
    if name in SHELL_TOOLS:
        return "shell"
    return "other"


def format_tokens(count: int) -> str:
    n = max(0, int(count or 0))
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.0f}k" if n >= 10_000 else f"{n / 1_000:.1f}k"
    return str(n)


def format_cache(count: int) -> str:
    # shortcut: totals merge "not reported" and a real 0, show 0 once the usage stores keep them apart.
    return format_tokens(count) if count else "—"


def format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    hrs, mins = divmod(mins, 60)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}" if hrs else f"{mins:02d}:{secs:02d}"


def render_bar(value: float, maximum: float, *, width: int = 5, filled: str = "▇", empty: str = "░") -> str:
    if maximum <= 0:
        return empty * width
    ratio = max(0.0, min(1.0, float(value) / float(maximum)))
    n_filled = round(ratio * width)
    return filled * n_filled + empty * (width - n_filled)


def render_phase_badge(phase: str, active_stage: str = "", *, completed: bool = False) -> str:
    if completed:
        return "[ COMPLETED ]"
    if phase == "macro":
        return f"[ MACRO · {active_stage.upper()} ]" if active_stage else "[ MACRO ]"
    if active_stage == "ra":
        return "[ MACRO → RA ]"
    return "[ RA → MICRO ]"


def render_four_axis_profile(
    profile: list[int] | None,
    *,
    task_label: str = "",
    summary: str = "",
    palette: dict[str, str] | None = None,
) -> str:
    p = palette or DEFAULT_PALETTE
    header = f"[bold]Task:[/bold] {escape(task_label or '—')}"
    if not profile or len(profile) != 4:
        return f"{header}\n[dim]Chưa có điểm Requirement Profile (C, T, S, A).[/dim]"
    c, t, s, a = profile
    axes = (
        ("Complexity", c),
        ("Arch Impact", a),
        ("Security", s),
        ("Testability", t),
    )
    lines = [header]
    for label, score in axes:
        color = p["error"] if score >= 4 else (p["warning"] if score == 3 else p["success"])
        bar = render_bar(score, 5, width=5, filled="▇", empty="░")
        lines.append(f"[dim]{label:<12}[/dim] [{color}]{bar}[/{color}] [bold]{score}/5[/bold]")
    if summary:
        lines.append(f"[dim]{escape(summary[:120])}[/dim]")
    return "\n".join(lines)


def render_collab_divider(decision: dict[str, Any] | None, *, palette: dict[str, str] | None = None) -> str:
    p = palette or DEFAULT_PALETTE
    if not decision:
        return f"[bold {p['accent']}]── COLLABORATION LEVEL: [ PENDING ] ──[/bold {p['accent']}]"
    lvl = str(decision.get("level") or "?")
    topo = decision.get("topology")
    tag = f"{lvl} · {str(topo).upper()}" if topo else {
        "L1": "L1 · FIXED",
        "L2": "L2 · ROUTING",
        "L3": "L3 · HIGH SYNC",
        "L4": "L4 · TEAM FORMATION",
    }.get(lvl, lvl)
    return f"[bold {p['accent']}]━━━ COLLABORATION LEVEL: [ {escape(tag)} ] ━━━[/bold {p['accent']}]"


def _fmt_node(name: str, active_role: str | None, p: dict[str, str]) -> str:
    active = bool(active_role and active_role.lower().replace("_", "") == name.lower().replace("_", ""))
    if active:
        return f"[bold {p['primary']}][* {name}][/bold {p['primary']}]"
    return f"[dim][{name}][/dim]"


def render_topology_diagram(
    level: str | None,
    topology: str | None,
    active_role: str | None = None,
    *,
    palette: dict[str, str] | None = None,
) -> str:
    p = palette or DEFAULT_PALETTE
    if not level:
        return "[dim]Chưa kích hoạt Micro topology.[/dim]"
    n = lambda role: _fmt_node(role, active_role, p)
    if level == "L1":
        return f"{n('Analyst')} → {n('Planner')} → {n('Coder')} → {n('Tester')} → {n('Reviewer')}"
    if level == "L2":
        return f"{n('Router')} → {n('Analyst')} | {n('Planner')} | {n('Coder')} | {n('Tester')} | {n('Reviewer')}"
    if level == "L4":
        return (
            f"{n('Team Lead')} → {n('Analyst')} | {n('Planner')} | {n('Advisor')} → {n('Coder')} → {n('Tester')}\n"
            f"   → {n('Security Reviewer')} | {n('Specialist Reviewer')} → {n('Reviewer')} ↺ {n('Team Lead')}"
        )
    if topology == "star":
        return (
            f"            {n('Hub')}\n"
            f"   ↔ {n('Analyst')}  ↔ {n('Planner')}  ↔ {n('Coder')}\n"
            f"   ↔ {n('Tester')}   ↔ {n('Reviewer')}"
        )
    if topology == "chain_review_loop":
        return f"{n('Analyst')} → {n('Planner')} ↔ {n('Coder')} → {n('Tester')} → {n('Reviewer')}"
    return f"{n('Analyst')} → {n('Planner')} → {n('Coder')} → {n('Tester')} → {n('Reviewer')}"


def format_log_line(
    phase: str,
    text: str,
    *,
    tag: str | None = None,
    palette: dict[str, str] | None = None,
) -> str:
    p = palette or DEFAULT_PALETTE
    phase_colors = {"macro": p["accent"], "ra": p["primary"], "micro": p["warning"], "system": "dim"}
    tag_colors = {
        "tool_call": p["primary"],
        "reasoning": p["accent"],
        "gate": p["warning"],
        "error": p["error"],
        "pass": p["success"],
    }
    ts = datetime.now().strftime("%H:%M:%S")
    p_key = phase if phase in phase_colors else "system"
    p_color = phase_colors[p_key]
    parts = [f"[dim]{ts}[/dim]", f"[{p_color}][{p_key}][/{p_color}]"]
    if tag and tag in tag_colors:
        t_color = tag_colors[tag]
        parts.append(f"[bold {t_color}][{tag}][/bold {t_color}]")
    parts.append(escape(text))
    return " ".join(parts)


@dataclass
class TuiTelemetry:
    """Theo dõi metrics, gate/permissions và danh sách agent cho Flightdeck."""

    started_at: float = field(default_factory=monotonic)
    request_started_at: float | None = None
    last_ttft_ms: float | None = None
    perm_allowed: int = 0
    perm_pending: int = 0
    perm_denied: int = 0
    tool_types: dict[str, int] = field(default_factory=lambda: {"file": 0, "shell": 0, "other": 0})
    agents: dict[str, str] = field(default_factory=dict)  # role -> active | done | failed | idle
    active_role: str | None = None
    spin_tick: int = 0
    live_input_tokens: int = 0
    live_output_tokens: int = 0
    live_cached_tokens: int = 0

    def reset_live_usage(self) -> None:
        self.live_input_tokens = 0
        self.live_output_tokens = 0
        self.live_cached_tokens = 0

    def elapsed_seconds(self) -> float:
        return monotonic() - self.started_at

    def spin_icon(self) -> str:
        return SPIN_FRAMES[self.spin_tick % len(SPIN_FRAMES)]

    def record_trace(self, record: dict[str, Any]) -> str | None:
        """Cập nhật telemetry từ trace event; trả về event tag nổi bật nếu có."""
        event = record.get("event")
        role = str(record.get("role") or "").strip()

        if event == "agent_started" and role:
            self.agents[role] = "active"
            self.active_role = role
        elif event == "agent_completed" and role:
            self.agents[role] = "done"
            if self.active_role == role:
                self.active_role = None
        elif event == "agent_failed" and role:
            self.agents[role] = "failed"
            if self.active_role == role:
                self.active_role = None
            return "error"
        elif event == "llm_request":
            self.request_started_at = monotonic()
            if role:
                self.agents[role] = "active"
                self.active_role = role
        elif event in ("llm_output_delta", "llm_tool_call_delta", "llm_call"):
            if self.request_started_at is not None:
                self.last_ttft_ms = (monotonic() - self.request_started_at) * 1000.0
                self.request_started_at = None
            if event == "llm_call":
                usage = record.get("usage")
                if isinstance(usage, dict):
                    prompt = usage.get("prompt_tokens")
                    completion = usage.get("completion_tokens")
                    if type(prompt) is int and prompt >= 0:
                        self.live_input_tokens += prompt
                    if type(completion) is int and completion >= 0:
                        self.live_output_tokens += completion
                    cached = usage.get("cached_tokens")
                    if cached is None and isinstance(usage.get("prompt_tokens_details"), dict):
                        cached = usage["prompt_tokens_details"].get("cached_tokens")
                    if type(cached) is int and cached >= 0:
                        self.live_cached_tokens += cached
                if record.get("error"):
                    return "error"
        elif event == "llm_public_summary":
            return "reasoning"
        elif event == "tool_call_started":
            tool_name = str(record.get("tool_name") or "")
            self.tool_types[classify_tool(tool_name)] += 1
            self.perm_allowed += 1
            return "tool_call"
        elif event == "approval_requested":
            self.perm_pending += 1
            return "gate"
        return None

    def record_approval(self, approved: bool) -> None:
        if self.perm_pending > 0:
            self.perm_pending -= 1
        if approved:
            self.perm_allowed += 1
        else:
            self.perm_denied += 1

    def render_metrics(
        self,
        *,
        mode: str,
        effort_level: int,
        total_tokens: int,
        token_limit: int,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_tokens: int = 0,
        palette: dict[str, str] | None = None,
    ) -> str:
        p = palette or DEFAULT_PALETTE
        effort_bar = render_bar(effort_level, 4, width=4, filled="▮", empty="▯")
        ctx_bar = render_bar(total_tokens, token_limit, width=8, filled="▰", empty="▱")
        pct = min(100, int((total_tokens / token_limit) * 100)) if token_limit > 0 else 0
        cache_pct = (
            f" ({round(cached_tokens * 100 / input_tokens)}%)"
            if cached_tokens > 0 and input_tokens > 0
            else ""
        )
        ttft = f"{self.last_ttft_ms / 1000:.1f}s" if self.last_ttft_ms is not None else "-"
        return "\n".join([
            f"[dim]effort [/dim] [{p['primary']}]{effort_bar}[/{p['primary']}]",
            f"[dim]mode   [/dim] {escape(mode)}",
            f"[dim]context[/dim] [{p['primary']}]{ctx_bar}[/{p['primary']}] {pct}%",
            f"[dim]ttft   [/dim] {ttft}",
            f"[dim]input  [/dim] {format_tokens(input_tokens)}",
            f"[dim]output [/dim] {format_tokens(output_tokens)}",
            f"[dim]cache  [/dim] {format_cache(cached_tokens)}{cache_pct}",
            f"[dim]total  [/dim] [{p['primary']}]{format_tokens(total_tokens)}[/{p['primary']}]/{format_tokens(token_limit)}",
        ])

    def render_gate(self, *, palette: dict[str, str] | None = None) -> str:
        p = palette or DEFAULT_PALETTE
        pending = (
            f"[{p['warning']}]? Pending: {self.perm_pending}[/{p['warning']}]"
            if self.perm_pending else f"[dim]? Pending:[/dim] {self.perm_pending}"
        )
        denied = (
            f"[{p['error']}]× Denied : {self.perm_denied}[/{p['error']}]"
            if self.perm_denied else f"[dim]× Denied :[/dim] {self.perm_denied}"
        )
        return "\n".join([
            pending,
            f"[dim]+ Allowed:[/dim] {self.perm_allowed}",
            denied,
            (f"[dim]file:{self.tool_types['file']}  shell:{self.tool_types['shell']}  "
             f"other:{self.tool_types['other']}[/dim]"),
        ])

    def render_agents(self, *, palette: dict[str, str] | None = None) -> str:
        p = palette or DEFAULT_PALETTE
        active = sum(1 for st in self.agents.values() if st == "active")
        total = len(self.agents)
        lines = [f"[dim]Running:[/dim] {active}/{total}"]
        if not self.agents:
            lines.append("[dim]· (chưa có agent)[/dim]")
            return "\n".join(lines)
        spin = self.spin_icon()
        for role, status in self.agents.items():
            if status == "active":
                lines.append(f"[bold {p['primary']}]{spin} {escape(role)}[/bold {p['primary']}]")
            elif status == "done":
                lines.append(f"[dim]✓[/dim] {escape(role)}")
            elif status == "failed":
                lines.append(f"[{p['error']}]× {escape(role)}[/{p['error']}]")
            else:
                lines.append(f"[dim]· {escape(role)}[/dim]")
        return "\n".join(lines)
