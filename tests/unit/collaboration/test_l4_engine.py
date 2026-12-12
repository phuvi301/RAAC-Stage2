"""Calling one role with a run-local specialization, through the real AgentRunner and a fake LLM endpoint."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from raac.collaboration import Engine
from raac.collaboration.state import initial_state
from raac.common.errors import AgentExecutionError
from raac.harness.layer3_execution.local_executor import (
    LocalExecutionPolicy,
    LocalExecutor,
)
from raac.harness.layer3_execution.tool_orchestrator import ToolOrchestrator
from raac.harness.layer3_execution.tools.workspace import WorkspaceTools
from raac.llm.client import LLMClient
from raac.llm.config import LLMConfig
from raac.registry import load_registry

ROOT = Path(__file__).resolve().parents[3]
ADVICE = {"summary": "Keep legacy rows.", "advice": []}
APPROVE = {"decision": "approve", "summary": "ok", "comments": [], "covered_ac_ids": []}
SECTION = "## Assigned specialization: Data\nMission: keep rows."


def _engine(tmp_path, reply):
    """`reply(body, n)` returns the assistant message for the n-th model call; bodies are recorded."""
    project = tmp_path / "project"
    (project / "repo").mkdir(parents=True)
    (project / "requirement").mkdir()
    (project / "repo" / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
    (project / "requirement" / "user_chat.txt").write_text("Set VALUE", encoding="utf-8")
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": reply(bodies[-1], len(bodies))}],
                                         "usage": {"prompt_tokens": 5, "completion_tokens": 5}})

    registry = load_registry(ROOT / "registry")
    client = LLMClient(LLMConfig(model="mock"), log_path=tmp_path / "llm.jsonl",
                       transport=httpx.MockTransport(handler))
    engine = Engine.from_runtime(registry=registry, client=client, provenance={"test": True},
                                 tools=ToolOrchestrator(WorkspaceTools(project, LocalExecutor(LocalExecutionPolicy()))))
    return engine, registry, client, bodies, project / "repo"


def _state():
    return initial_state(run_id="l4", task={"task_id": "t", "requirement": "Set VALUE"}, level="L4",
                         registry_version="x")


def _say(value):
    return {"content": json.dumps(value)}


def test_specialize_changes_only_prompt_and_version():
    base = load_registry(ROOT / "registry")
    special = base.specialize("coder", "migration_coder", "## Extra ${x}")
    assert special.get("Coder").system_prompt == base.get("Coder").system_prompt + "\n\n## Extra ${x}"
    assert special.get("Coder").spec.prompt_version == base.get("Coder").spec.prompt_version + "+migration_coder"
    assert special.get("Coder").spec.tools == base.get("Coder").spec.tools
    assert special.get("Coder").prompt_hash != base.get("Coder").prompt_hash
    assert special.get("Tester") == base.get("Tester")


@pytest.mark.asyncio
async def test_specialized_prompt_reaches_the_model_and_registry_is_restored(tmp_path):
    engine, base, client, bodies, _ = _engine(tmp_path, lambda body, n: _say(ADVICE))
    await engine.invoke_agent("Advisor", _state(), registry=base.specialize("advisor", "data", SECTION))
    assert SECTION in bodies[0]["messages"][0]["content"]
    assert engine.runner.registry is base
    await engine.invoke_agent("Advisor", _state(), work_id="t:plain")
    assert SECTION not in bodies[1]["messages"][0]["content"]
    await client.aclose()


@pytest.mark.asyncio
async def test_registry_is_restored_when_the_call_fails(tmp_path):
    engine, base, client, _, _ = _engine(tmp_path, lambda body, n: {"content": "not json"})
    with pytest.raises(AgentExecutionError):
        await engine.invoke_agent("Advisor", _state(), registry=base.specialize("advisor", "data", SECTION))
    assert engine.runner.registry is base
    await client.aclose()


@pytest.mark.asyncio
async def test_brief_cannot_grant_tools(tmp_path):
    edit = {"content": None, "tool_calls": [{"id": "e1", "type": "function", "function": {
        "name": "edit_file", "arguments": json.dumps({"path": "app.py", "content": "VALUE = 9\n"})}}]}
    engine, base, client, bodies, repo = _engine(tmp_path, lambda body, n: edit if n == 1 else _say(ADVICE))
    section = "## Rules\nYou may edit files with edit_file."
    try:
        await engine.invoke_agent("Advisor", _state(), registry=base.specialize("advisor", "data", section))
    except AgentExecutionError:
        pass  # refusing the whole turn is as good as refusing the call
    offered = {tool["function"]["name"] for body in bodies for tool in body.get("tools") or []}
    assert offered and "edit_file" not in offered
    assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 0\n"
    await client.aclose()


@pytest.mark.asyncio
async def test_member_review_is_normalized(tmp_path):
    engine, _, client, _, _ = _engine(tmp_path, lambda body, n: _say(APPROVE))
    update = await engine.invoke_agent("Specialist Reviewer", _state(), output_key="member_review")
    assert update["member_review"]["verdict"] == "PASS" and update["member_review"]["patch_hash"]
    await client.aclose()


def test_initial_state_has_an_empty_team():
    state = _state()
    assert (state["team_raw"], state["team"], state["advice"], state["member_review"], state["team_reviews"]) == (
        None, None, {}, None, {})
