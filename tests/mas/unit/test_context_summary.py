"""T4 summary fallback: a role request over the token trigger gets its old middle replaced by one summary."""

import json
from pathlib import Path

import httpx
import pytest

from raac.harness.layer1_lifecycle import AgentRunner
from raac.harness.layer2_core.context_summary import (
    SUMMARY_HEADER,
    load_summary_prompt,
    summary_cut,
    summary_policy,
)
from raac.harness.layer3_execution.local_executor import LocalExecutionPolicy, LocalExecutor
from raac.harness.layer3_execution.tool_orchestrator import ToolOrchestrator
from raac.harness.layer3_execution.tools.workspace import WorkspaceTools
from raac.llm.client import LLMClient
from raac.llm.config import LLMConfig
from raac.registry.loader import load_registry

ROOT = Path(__file__).resolve().parents[3]
SPEC = {
    "code_context": [{"path": "value.py", "symbol": "VALUE", "note": "Read source"}],
    "conflicts": [],
    "assumptions": [],
    "acceptance_criteria": ["Read the source"],
    "constraints": [],
}


def tool_call(call_id, name, arguments):
    return {"tool_calls": [{"id": call_id, "type": "function",
                            "function": {"name": name, "arguments": json.dumps(arguments)}}]}


def runner_for(tmp_path, replies, context_summary):
    project = tmp_path / "project"
    (project / "repo").mkdir(parents=True)
    (project / "requirement").mkdir()
    (project / "repo/value.py").write_text("VALUE = 1\n", newline="")
    (project / "requirement/user_chat.txt").write_text("Read source")
    seen = []

    def respond(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": replies.pop(0)}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 2}})

    client = LLMClient(LLMConfig(model="fixture"), log_path=tmp_path / "results/run-one/llm.jsonl",
                       transport=httpx.MockTransport(respond), trace_content=True)
    workspace = WorkspaceTools(project, LocalExecutor(LocalExecutionPolicy()))
    runner = AgentRunner(load_registry(ROOT / "registry"), client, ToolOrchestrator(workspace), provenance={},
                         context_summary=context_summary)
    return runner, client, seen


def request():
    return {"run_id": "run-one", "task_id": "task-one", "work_id": "task-one", "scope": "task", "round": 0,
            "artifacts": {}, "incoming_message": {"from": "caller"}}


def events(tmp_path, name):
    lines = (tmp_path / "results/run-one/llm.jsonl").read_text(encoding="utf-8").splitlines()
    return [event for event in map(json.loads, lines) if event.get("event") == name]


def test_policy_is_off_without_config_and_validates_values():
    assert summary_policy(None) is None
    assert summary_policy({"enabled": False, "trigger_tokens": 10}) is None
    policy = summary_policy({"trigger_tokens": 300000, "keep_recent_turns": 3})
    assert (policy.trigger_tokens, policy.keep_recent_turns) == (300000, 3)
    with pytest.raises(ValueError):
        summary_policy({"trigger_tokens": 0})


def test_cut_keeps_head_and_whole_recent_turns():
    head = [{"role": "system", "content": "s"}, {"role": "user", "content": "task"}]
    turn = lambda n: [{"role": "assistant", "tool_calls": [{"id": f"c{n}"}]},  # noqa: E731
                      {"role": "tool", "tool_call_id": f"c{n}", "content": "x"}]
    messages = head + turn(1) + turn(2) + turn(3)
    assert summary_cut(messages, 3) is None  # nothing older than the kept turns
    assert summary_cut(messages, 2) == 4  # starts at the assistant of turn 2, never at a tool result
    assert messages[summary_cut(messages, 1)]["role"] == "assistant"


def test_summary_prompt_lives_in_the_registry_with_fixed_sections():
    prompt = load_summary_prompt(ROOT / "registry")
    for section in ("## Goal and progress", "## Files", "## Commands and tests", "## Decisions",
                    "## Remaining work", "## Open risks"):
        assert section in prompt
    assert "update it" in prompt and "do not call tools" in prompt
    # The contract file stays readable: the summary names the entries and lines, never copies their content.
    assert "Do not summarize or copy what you read from the global contract file" in prompt


@pytest.mark.asyncio
async def test_over_the_trigger_the_old_middle_is_replaced_by_a_cache_friendly_summary(tmp_path):
    replies = [
        tool_call("call-1", "list_files", {}),
        tool_call("call-2", "read_file", {"path": "value.py"}),
        {"content": "## Goal and progress\nListed files, read value.py (VALUE = 1)."},
        {"content": json.dumps(SPEC)},
    ]
    runner, client, seen = runner_for(tmp_path, replies, {"trigger_tokens": 1, "keep_recent_turns": 1})
    try:
        await runner("Analyst", request())
    finally:
        await client.aclose()
    before, summary_request, after = seen[1], seen[2], seen[3]
    # The summary call is the unchanged conversation plus one instruction: same prefix, tools kept, no tool use.
    assert summary_request["messages"][:-1] == before["messages"] + summary_request["messages"][len(before["messages"]):-1]
    assert summary_request["messages"][-1]["content"].startswith("[Context summary request]")
    assert summary_request["tools"] == before["tools"] and summary_request["tool_choice"] == "none"
    # The next role call: system + task + summary + the last turn (assistant read_file with its tool result).
    messages = after["messages"]
    assert messages[:2] == before["messages"][:2]
    assert messages[2]["role"] == "user" and messages[2]["content"].startswith(SUMMARY_HEADER)
    assert "VALUE = 1" in messages[2]["content"]
    assert messages[3]["tool_calls"][0]["function"]["name"] == "read_file"
    assert messages[4]["role"] == "tool"
    assert not any(m.get("tool_calls") and m["tool_calls"][0]["function"]["name"] == "list_files" for m in messages)
    [event] = events(tmp_path, "context_summarized")
    assert event["replaced_messages"] == 2 and event["kept_recent_messages"] == 2
    archive = json.loads(Path(event["archive"]).read_text(encoding="utf-8"))
    assert archive["replaced"][0]["tool_calls"][0]["function"]["name"] == "list_files"


@pytest.mark.asyncio
async def test_a_failed_summary_keeps_the_full_history_and_the_role_continues(tmp_path):
    replies = [
        tool_call("call-1", "list_files", {}),
        tool_call("call-2", "read_file", {"path": "value.py"}),
        {"content": ""},  # empty summary
        {"content": json.dumps(SPEC)},
    ]
    runner, client, seen = runner_for(tmp_path, replies, {"trigger_tokens": 1, "keep_recent_turns": 1})
    try:
        await runner("Analyst", request())
    finally:
        await client.aclose()
    assert seen[3]["messages"] == seen[1]["messages"] + seen[3]["messages"][len(seen[1]["messages"]):]
    assert not any(str(m.get("content", "")).startswith(SUMMARY_HEADER) for m in seen[3]["messages"])
    assert events(tmp_path, "context_summary_failed") and not events(tmp_path, "context_summarized")


@pytest.mark.asyncio
async def test_below_the_trigger_nothing_is_summarized(tmp_path):
    replies = [
        tool_call("call-1", "list_files", {}),
        tool_call("call-2", "read_file", {"path": "value.py"}),
        {"content": json.dumps(SPEC)},
    ]
    runner, client, seen = runner_for(tmp_path, replies, {"trigger_tokens": 300000, "keep_recent_turns": 1})
    try:
        await runner("Analyst", request())
    finally:
        await client.aclose()
    assert len(seen) == 3 and not events(tmp_path, "context_summarized")
