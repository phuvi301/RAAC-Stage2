from raac.orchestration.tui_view import (
    TuiTelemetry,
    classify_tool,
    format_elapsed,
    format_log_line,
    format_tokens,
    render_bar,
    render_collab_divider,
    render_four_axis_profile,
    render_phase_badge,
    render_topology_diagram,
)


def test_render_bars_and_formatters():
    assert render_bar(3, 5, width=5, filled="▇", empty="░") == "▇▇▇░░"
    assert render_bar(0, 5, width=5, filled="▇", empty="░") == "░░░░░"
    assert render_bar(5, 5, width=5, filled="▇", empty="░") == "▇▇▇▇▇"
    assert format_tokens(142_000) == "142k"
    assert format_tokens(5_000_000) == "5.0M"
    assert format_elapsed(125) == "02:05"
    assert classify_tool("read_file") == "file"
    assert classify_tool("run_tests") == "shell"
    assert classify_tool("custom_mcp") == "other"


def test_four_axis_collab_and_topology_diagrams():
    ra_text = render_four_axis_profile([4, 2, 5, 3], task_label="T1 · Auth", summary="High security")
    assert "▇▇▇▇░" in ra_text and "▇▇▇▇▇" in ra_text and "4/5" in ra_text and "5/5" in ra_text
    assert "L3 · STAR" in render_collab_divider({"level": "L3", "topology": "star"})
    assert "PENDING" in render_collab_divider(None)
    star = render_topology_diagram("L3", "star", active_role="Coder")
    assert "Hub" in star and "* Coder" in star
    l1 = render_topology_diagram("L1", None, active_role="Planner")
    assert "* Planner" in l1 and "Reviewer" in l1 and "Architect" not in l1
    assert "L4 · TEAM FORMATION" in render_collab_divider({"level": "L4", "topology": None})
    l4 = render_topology_diagram("L4", None, active_role="Specialist Reviewer")
    assert "Team Lead" in l4 and "* Specialist Reviewer" in l4 and "* Reviewer" not in l4


def test_telemetry_tracks_agents_tools_permissions_and_ttft():
    tel = TuiTelemetry()
    tel.record_trace({"event": "agent_started", "role": "Coder"})
    assert tel.agents["Coder"] == "active" and tel.active_role == "Coder"

    tel.record_trace({"event": "llm_request", "role": "Coder", "turn": 1})
    tel.record_trace({"event": "llm_output_delta", "role": "Coder", "delta": "hi"})
    assert tel.last_ttft_ms is not None and tel.last_ttft_ms >= 0

    tag = tel.record_trace({"event": "tool_call_started", "role": "Coder", "tool_name": "edit_file"})
    assert tag == "tool_call" and tel.tool_types["file"] == 1 and tel.perm_allowed == 1

    tel.record_trace({"event": "approval_requested", "role": "Coder", "tool": "run_tests"})
    assert tel.perm_pending == 1
    tel.record_approval(False)
    assert tel.perm_pending == 0 and tel.perm_denied == 1

    tel.record_trace({"event": "agent_completed", "role": "Coder"})
    assert tel.agents["Coder"] == "done" and tel.active_role is None
    assert "✓" in tel.render_agents() and "Coder" in tel.render_agents()
    assert "Allowed:[/dim] 1" in tel.render_gate() and "Denied : 1" in tel.render_gate()
    assert "effort" in tel.render_metrics(mode="auto/manual", effort_level=3, total_tokens=1000, token_limit=10000)
    assert "cache  [/dim] —" in tel.render_metrics(mode="auto", effort_level=1, total_tokens=1000, token_limit=10000)

    tel.record_trace({
        "event": "llm_call",
        "role": "Coder",
        "usage": {"prompt_tokens": 2000, "completion_tokens": 500, "cached_tokens": 1200},
    })
    assert (tel.live_input_tokens, tel.live_output_tokens, tel.live_cached_tokens) == (2000, 500, 1200)
    metrics = tel.render_metrics(
        mode="auto/manual",
        effort_level=3,
        input_tokens=2000,
        output_tokens=500,
        cached_tokens=1200,
        total_tokens=2500,
        token_limit=10000,
    )
    assert metrics.index("input") < metrics.index("output") < metrics.index("cache") < metrics.index("total")
    assert "input  [/dim] 2.0k" in metrics
    assert "1.2k (60%)" in metrics
    assert "2.5k[/#58a6ff]/10k" in metrics
    tel.reset_live_usage()
    assert (tel.live_input_tokens, tel.live_output_tokens, tel.live_cached_tokens) == (0, 0, 0)


def test_format_log_line_escapes_brackets_and_keeps_tags():
    line = format_log_line("micro", "bad [/red] bracket", tag="error")
    assert "[micro]" in line and "[error]" in line and "\\[/red]" in line
    assert render_phase_badge("macro", "ba") == "[ MACRO · BA ]"
    assert render_phase_badge("micro", "mas") == "[ RA → MICRO ]"
    assert render_phase_badge("micro", "", completed=True) == "[ COMPLETED ]"
