"""Context metrics match the wire request, tool observations stay readable by reference, and config changes block resume."""

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from test_lifecycle_loop import FINAL, make_runner, request, tool

from raac.benchmark.harness_config import load_harness
from raac.harness.layer2_core.context_metrics import request_metrics
from raac.harness.layer3_execution.tool_orchestrator import ToolOrchestrator
from raac.registry import load_registry

ROOT = Path(__file__).resolve().parents[3]


def observation(**updates):
    return {"ok": True, "result": {"command": ["python", "-m", "pytest"], "status": "completed",
            "exit_code": 0, "stdout": "\x1b[32m" + ("." * 80 + "\n") * 30 + "\x1b[0m\n\n\n30 passed — đúng 日本語\n", "stderr": "", **updates}}


@pytest.mark.asyncio
async def test_command_results_keep_observation_ref_and_read_tool_result_is_gone():
    from raac.harness.layer3_execution.tool_orchestrator import DESCRIPTIONS, SCHEMAS
    from raac.registry.loader import LoadedRole

    registry = load_registry(ROOT / "registry")
    assert "read_tool_result" not in SCHEMAS and "read_tool_result" not in DESCRIPTIONS
    assert "read_tool_result" not in registry.tools
    coder = registry.get("Coder")
    raw = observation()["result"]
    workspace = SimpleNamespace(run_command=AsyncMock(return_value=raw),
        snapshot_runtime=lambda **kwargs: {}, restore_runtime=lambda snapshot: None)
    tools = ToolOrchestrator(workspace)
    result = await tools.execute(coder, "run_command", {"command": ["python", "-m", "pytest"]},
                                 context={"run_id": "one"})
    # observation_ref stays as a correlation id; the full raw output is in the result itself.
    assert result["result"]["observation_ref"] and result["result"]["stdout"] == raw["stdout"]
    with_removed = LoadedRole(
        spec=coder.spec.model_copy(update={"tools": [*coder.spec.tools, "read_tool_result"]}),
        system_prompt=coder.system_prompt, prompt_hash=coder.prompt_hash)
    with pytest.raises(ValueError, match="unknown tool"):
        tools.declarations(with_removed)
    denied = await tools.execute(with_removed, "read_tool_result", {"observation_ref": "x"}, context={"run_id": "one"})
    assert denied["ok"] is False and denied["error_kind"] == "ToolNotAllowed"


@pytest.mark.asyncio
@pytest.mark.parametrize("trace_content", [True, False])
async def test_http_lifecycle_metrics_match_wire_and_keep_usage(tmp_path, trace_content):
    _, harness = load_harness(ROOT, {})
    runner, client, seen = make_runner(tmp_path, [{"tool_calls": [tool()]}, {"content": json.dumps(FINAL)}],
        token_limit=harness["token_limit"])
    client.trace_content = trace_content
    try:
        assert (await runner("Analyst", request()))["acceptance_criteria"] == FINAL["acceptance_criteria"]
        events = [json.loads(line) for line in client.log_path.read_text().splitlines()]
        metrics = [event for event in events if event["event"] == "context_metrics"]
        assert len(metrics) == len(seen) == 2
        assert metrics[0]["repeated_representation_bytes"] == 0
        assert metrics[1]["repeated_representation_bytes"] > 0
        # Second call of the same activation repeats the first request as its leading text.
        assert metrics[0]["prefix_reuse"]["scope"] == "none"
        assert metrics[1]["prefix_reuse"]["scope"] == "same_activation"
        assert 0 < metrics[1]["prefix_reuse"]["shared_chars"] <= metrics[1]["prefix_reuse"]["request_chars"]
        assert metrics[1]["prefix_reuse"]["ratio"] > 0.5
        for event, wire in zip(metrics, seen):
            assert event["after"] == request_metrics(wire["messages"], wire.get("tools", []))
            assert "policy" not in event
            assert "VALUE = 1" not in json.dumps(event)
            assert event["llm_call_id"]
        usage = client.usage.snapshot(run_id="run-one")
        assert usage["total_tokens"] == 24 and usage["cached_tokens"] is None
        assert not usage["cache_usage_complete"]
    finally:
        await client.aclose()


def test_common_prefix_length_and_prefix_reuse_report_counts_only():
    from raac.harness.layer2_core.context_metrics import common_prefix_length, prefix_reuse

    assert common_prefix_length("abcdef", "abcxyz") == 3
    assert common_prefix_length("", "abc") == 0 and common_prefix_length("abc", "abc") == 3
    report = prefix_reuse("secret-prefix-A", "secret-prefix-B", scope="previous_activation")
    assert report == {"scope": "previous_activation", "shared_chars": 14, "request_chars": 15, "ratio": 0.9333}
    assert prefix_reuse(None, "x", scope="same_activation")["scope"] == "none"
    assert "secret" not in json.dumps(report)


def test_metrics_are_read_only_and_do_not_leak_content():
    messages = [{"role": "system", "content": "private source"}]
    original = deepcopy(messages)
    metrics = request_metrics(messages, [])
    assert messages == original and "private source" not in json.dumps(metrics)
    assert metrics["estimator"] == "json-chars-div4-v1"


def test_invalid_harness_rejected_before_workspace(tmp_path):
    config = yaml.safe_load((ROOT / "configs/harness.yaml").read_text())
    config["context"] = {"enabled": True, "max_tool_output_chars": 8000}  # removed section: unknown keys are rejected
    path = tmp_path / "harness.yaml"
    path.write_text(yaml.safe_dump(config))
    with pytest.raises(ValueError):
        load_harness(ROOT, {"harness_config": str(path)})
    assert load_harness(ROOT, {})[0] == ROOT / "configs/harness.yaml"


@pytest.mark.asyncio
async def test_lifecycle_resume_rejects_changed_runner_config(tmp_path):
    from raac.harness.layer1_lifecycle.approval import AgentPaused
    from raac.harness.layer1_lifecycle.checkpoint import LifecycleError

    runner, client, seen = make_runner(tmp_path, [{"tool_calls": [tool()]}], auto_approve=False)
    try:
        with pytest.raises(AgentPaused) as paused:
            await runner("Analyst", request())
        runner.token_limit = 4096
        with pytest.raises(LifecycleError, match="config"):
            await runner.resume(paused.value.invocation_id)
        assert len(seen) == 1
    finally:
        await client.aclose()
