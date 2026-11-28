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
    assert [n["id"] for n in chain["nodes"]][:3] == ["environment", "hub", "analyst"]
    assert ["tester", "coder"] in chain["edges"] and ["tester", "reviewer"] in chain["edges"]  # qua nút check
    routed = role_graph("linear-routed")
    assert ["router", "coder"] in routed["edges"]


def test_live_status_tokens_and_incremental_reading(tmp_path):
    log = tmp_path / "chain-x" / "llm.jsonl"
    log.parent.mkdir()
    write(log, {"event": "run_started", "level": "L3", "decision": {"topology": "chain"}, "timestamp": "t0"},
          {"event": "agent_started", "agent_id": "environment"},
          {"event": "llm_call", "agent_id": "environment", "usage": {"prompt_tokens": 100, "completion_tokens": 5}},
          {"event": "tool_call_started", "agent_id": "environment", "tool_name": "configure_environment"},
          {"event": "agent_completed", "agent_id": "environment"},
          {"event": "agent_started", "agent_id": "analyst"},
          partial='{"event": "llm_call", "agent_id": "analyst"')  # dòng đang ghi dở
    live = MasLive(log)
    snap = live.snapshot()
    nodes = {n["id"]: n for n in snap["nodes"]}
    assert snap["level"] == "L3" and snap["topology"] == "chain" and snap["status"] == "running"
    assert nodes["environment"]["status"] == "done" and nodes["environment"]["prompt_tokens"] == 100
    assert nodes["environment"]["last"] == "configure_environment" and nodes["analyst"]["status"] == "running"
    assert nodes["analyst"]["calls"] == 0 and snap["totals"]["calls"] == 1  # dòng dở chưa tính

    with log.open("a", encoding="utf-8") as handle:  # ghi nốt dòng dở rồi kết thúc
        handle.write(', "usage": {"prompt_tokens": 40, "completion_tokens": 2}}\n')
    write(log, {"event": "run_completed", "status": "completed", "stop_reason": "tests_and_review_passed"})
    snap = live.snapshot()
    nodes = {n["id"]: n for n in snap["nodes"]}
    assert nodes["analyst"]["calls"] == 1 and nodes["analyst"]["status"] == "done"
    assert snap["status"] == "completed" and snap["stop_reason"] == "tests_and_review_passed"
    assert snap["totals"] == {"prompt_tokens": 140, "completion_tokens": 7, "calls": 2}
    assert snap["sequence"] == ["environment", "analyst"]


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
