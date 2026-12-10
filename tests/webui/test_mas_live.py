"""raac.webui.mas_live: graph role từ topology, trạng thái/token từng role đọc nối tiếp từ llm.jsonl."""

import json

from raac.webui.mas_live import MasLive, role_graph


def write(path, *events, partial=None):
    with path.open("a", encoding="utf-8") as handle:
        for event in events:
            handle.write(json.dumps(event) + "\n")
        if partial:
            handle.write(partial)


def test_role_graph_collapses_non_role_nodes():
    chain = role_graph("chain")
    assert [n["id"] for n in chain["nodes"]][:3] == ["hub", "analyst", "planner"]
    assert ["tester", "coder"] in chain["edges"] and ["tester", "reviewer"] in chain["edges"]  # qua nút check
    routed = role_graph("linear-routed")
    assert ["router", "coder"] in routed["edges"]


def test_live_status_tokens_and_incremental_reading(tmp_path):
    log = tmp_path / "chain-x" / "llm.jsonl"
    log.parent.mkdir()
    write(log, {"event": "run_started", "level": "L3", "decision": {"topology": "chain"}, "timestamp": "t0"},
          {"event": "agent_started", "agent_id": "analyst"},
          {"event": "llm_call", "agent_id": "analyst", "usage": {"prompt_tokens": 100, "completion_tokens": 5}},
          {"event": "tool_call_started", "agent_id": "analyst", "tool_name": "list_files"},
          {"event": "agent_completed", "agent_id": "analyst"},
          {"event": "agent_started", "agent_id": "planner"},
          partial='{"event": "llm_call", "agent_id": "planner"')  # dòng đang ghi dở
    live = MasLive(log)
    snap = live.snapshot()
    nodes = {n["id"]: n for n in snap["nodes"]}
    assert snap["level"] == "L3" and snap["topology"] == "chain" and snap["status"] == "running"
    assert nodes["analyst"]["status"] == "done" and nodes["analyst"]["prompt_tokens"] == 100
    assert nodes["analyst"]["last"] == "list_files" and nodes["planner"]["status"] == "running"
    assert nodes["planner"]["calls"] == 0 and snap["totals"]["calls"] == 1  # dòng dở chưa tính

    with log.open("a", encoding="utf-8") as handle:  # ghi nốt dòng dở rồi kết thúc
        handle.write(', "usage": {"prompt_tokens": 40, "completion_tokens": 2}}\n')
    write(log, {"event": "run_completed", "status": "completed", "stop_reason": "tests_and_review_passed"})
    snap = live.snapshot()
    nodes = {n["id"]: n for n in snap["nodes"]}
    assert nodes["planner"]["calls"] == 1 and nodes["planner"]["status"] == "done"
    assert snap["status"] == "completed" and snap["stop_reason"] == "tests_and_review_passed"
    assert snap["totals"] == {"prompt_tokens": 140, "completion_tokens": 7, "cached_tokens": 0, "calls": 2}
    assert snap["sequence"] == ["analyst", "planner"]


def test_l1_roles_match_by_role_name_and_l2_skipped_roles(tmp_path):
    log = tmp_path / "chain-y" / "llm.jsonl"
    log.parent.mkdir()
    write(log, {"event": "run_started", "level": "L1", "decision": {"topology": "fixed-workflow"}},
          {"event": "agent_started", "agent_id": "coder"})
    nodes = {n["id"]: n for n in MasLive(log).snapshot()["nodes"]}
    assert nodes["developer"]["status"] == "running"  # nút developer có role Coder
    log2 = tmp_path / "chain-z" / "llm.jsonl"
    log2.parent.mkdir()
    write(log2, {"event": "run_started", "level": "L2", "decision": {}},
          {"event": "agent_skipped", "agent_id": "analyst", "reason": "đơn giản"})
    snap = MasLive(log2).snapshot()
    assert snap["topology"] == "linear-routed" and {n["id"]: n for n in snap["nodes"]}["analyst"]["status"] == "skipped"


def test_handoffs_of_one_role_in_order(tmp_path):
    from raac.webui.mas_live import handoffs

    log = tmp_path / "chain-h" / "llm.jsonl"
    log.parent.mkdir()
    write(log, {"event": "agent_completed", "agent_id": "planner", "round": 0, "timestamp": "t1",
                "output": {"steps": ["a"]}},
          {"event": "agent_completed", "agent_id": "coder", "output": {"patch": "x"}},
          {"event": "agent_failed", "agent_id": "planner", "round": 1, "error_kind": "invalid_output"},
          {"event": "agent_completed", "agent_id": "planner", "round": 2, "output": {"steps": ["b"]}})
    found = handoffs(log, "Planner")
    assert [item["status"] for item in found] == ["done", "failed", "done"]
    assert found[0]["output"] == {"steps": ["a"]} and found[1]["error"] == {"error_kind": "invalid_output"}
    assert handoffs(log, "tester") == []
    snap = MasLive(log).snapshot()
    assert {n["id"]: n["agent"] for n in snap["nodes"]}["planner"] == "planner"



def test_inputs_are_the_first_request_of_each_activation(tmp_path):
    from raac.webui.mas_live import inputs

    log = tmp_path / "chain-i" / "llm.jsonl"
    log.parent.mkdir()

    def request(call, text):
        return {"event": "llm_request", "agent_id": "coder", "agent_call_id": call, "round": 1, "timestamp": "t",
                "request": {"model": "m", "messages": [{"role": "system", "content": "SYS"},
                                                       {"role": "user", "content": json.dumps({"artifacts": {"plan": text}})}]}}
    write(log, request("a", "p1"), request("a", "p1-turn2"), request("b", "p2"),
          {**request("c", "x"), "agent_id": "tester"})
    found = inputs(log, "Coder")
    assert [item["input"]["artifacts"]["plan"] for item in found] == ["p1", "p2"]  # lượt sau cùng lần kích hoạt bỏ qua
    assert found[0]["system"] == "SYS" and found[0]["model"] == "m" and found[0]["input_chars"] > 10


def test_live_context_metrics_and_turn_by_turn_context_trace(tmp_path):
    from raac.webui.mas_live import context_trace

    log = tmp_path / "chain-ctx" / "llm.jsonl"
    log.parent.mkdir()
    write(
        log,
        {"event": "run_started", "level": "L3", "decision": {"topology": "chain"}, "timestamp": "t0"},
        {"event": "agent_started", "agent_id": "coder", "agent_call_id": "act1", "round": 1},
        {
            "event": "context_metrics", "agent_id": "coder", "agent_call_id": "act1", "llm_call_id": "c1",
            "round": 1, "turn": 1, "timestamp": "t1", "model_settings": {"model": "cc/claude-opus-5-5"},
            "policy": {"enabled": True},
            "before": {"total": {"chars": 12000, "estimated_tokens": 3000}},
            "after": {
                "total": {"chars": 10000, "estimated_tokens": 2500},
                "groups": {"system": {"chars": 2000}, "task_handoff": {"chars": 7000},
                           "assistant_history": {"chars": 0}, "tool_results": {"chars": 0},
                           "synthesized_context": {"chars": 0}},
                "tool_schemas": {"chars": 1000},
            },
        },
        {
            "event": "llm_request", "agent_id": "coder", "agent_call_id": "act1", "llm_call_id": "c1",
            "round": 1, "turn": 1, "timestamp": "t1",
            "request": {
                "model": "cc/claude-opus-5-5",
                "messages": [{"role": "system", "content": "SYS"}, {"role": "user", "content": "{\"task\":\"T1\"}"}],
                "tools": [{"type": "function", "function": {"name": "edit_file"}}],
            },
        },
        {
            "event": "llm_call", "agent_id": "coder", "agent_call_id": "act1", "llm_call_id": "c1",
            "round": 1, "turn": 1, "status": 200, "latency_ms": 1200, "requested_model": "cc/claude-opus-5-5",
            "usage": {"prompt_tokens": 2600, "completion_tokens": 400},
        },
        # Lượt 2 đang chạy (chưa có llm_call) -> status="streaming" và có delta_chars
        {
            "event": "context_metrics", "agent_id": "coder", "agent_call_id": "act1", "llm_call_id": "c2",
            "round": 1, "turn": 2, "timestamp": "t2", "model_settings": {"model": "cc/claude-opus-5-5"},
            "policy": {"enabled": True},
            "before": {"total": {"chars": 45000, "estimated_tokens": 11250}},
            "after": {
                "total": {"chars": 28000, "estimated_tokens": 7000},
                "groups": {"system": {"chars": 2000}, "task_handoff": {"chars": 7000},
                           "assistant_history": {"chars": 3000}, "tool_results": {"chars": 15000},
                           "synthesized_context": {"chars": 0}},
                "tool_schemas": {"chars": 1000},
            },
        },
        {
            "event": "llm_request", "agent_id": "coder", "agent_call_id": "act1", "llm_call_id": "c2",
            "round": 1, "turn": 2, "timestamp": "t2",
            "request": {
                "model": "cc/claude-opus-5-5",
                "messages": [
                    {"role": "system", "content": "SYS"},
                    {"role": "user", "content": "{\"task\":\"T1\"}"},
                    {"role": "assistant", "content": "", "tool_calls": [
                        {"id": "tc1", "type": "function", "function": {"name": "run_command", "arguments": "{\"command\":[\"mvn\",\"test\"]}"}}
                    ]},
                    {"role": "tool", "tool_call_id": "tc1", "content": "{\"ok\":true,\"result\":{\"stdout\":\"ok\"}}"},
                ],
                "tools": [{"type": "function", "function": {"name": "run_command"}}],
            },
        },
    )
    snap = MasLive(log).snapshot()
    coder_node = {n["id"]: n for n in snap["nodes"]}["coder"]
    assert coder_node["context"]["turn"] == 2
    assert coder_node["context"]["chars"] == 28000
    assert coder_node["context"]["before_chars"] == 45000
    assert coder_node["context"]["groups"]["tool_results"] == 15000
    assert "compaction_enabled" not in coder_node["context"]  # old logs may still carry "policy"; it is ignored

    trace = context_trace(log, "Coder")
    assert trace["turn_count"] == 2 and trace["selected_index"] == 1
    t1, t2 = trace["turns"]
    assert t1["before_chars"] == 12000 and t1["after_chars"] == 10000
    assert t1["prompt_tokens"] == 2600 and t1["delta_chars"] is None
    assert t2["status"] == "streaming" and t2["delta_chars"] == 18000
    assert "saved_chars" not in t1 and "compaction_enabled" not in t1
    assert "run_command(mvn test)" in t2["last_action"]
    assert [m["role"] for m in trace["messages"]] == ["system", "user", "assistant", "tool"]
    assert "run_command" in trace["messages"][2]["label"] and "run_command" in trace["messages"][3]["label"]

    earlier = context_trace(log, "coder", turn_index=0)
    assert earlier["selected_index"] == 0 and len(earlier["messages"]) == 2


def test_l4_run_shows_its_team_graph(tmp_path):
    log = tmp_path / "chain-l4" / "llm.jsonl"
    log.parent.mkdir()
    write(log, {"event": "run_started", "level": "L4", "decision": {"topology": "team-formation"}},
          {"event": "agent_started", "agent_id": "team_lead"}, {"event": "agent_completed", "agent_id": "team_lead"},
          {"event": "agent_started", "agent_id": "advisor"})
    snap = MasLive(log).snapshot()
    nodes = {n["id"]: n for n in snap["nodes"]}
    assert snap["topology"] == "team-formation"
    assert nodes["team_lead"]["status"] == "done" and nodes["advisor"]["status"] == "running"
    assert nodes["specialist_reviewer"]["status"] == "idle" and ["tester", "team_lead"] in snap["edges"]
