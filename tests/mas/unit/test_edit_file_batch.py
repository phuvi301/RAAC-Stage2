"""Unit tests for multi-file batch support in edit_file, context compaction, and memory receipts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from raac.harness.layer2_core.context_manager import (
    RoleContextPolicy,
    compact_transcript_message,
    prepare_messages,
)
from raac.harness.layer2_core.memory.short_term import _summarize, action_receipt
from raac.harness.layer3_execution.local_executor import (
    LocalExecutionPolicy,
    LocalExecutor,
)
from raac.harness.layer3_execution.tool_orchestrator import ToolOrchestrator
from raac.harness.layer3_execution.tools.workspace import WorkspaceTools
from raac.registry import load_registry

ROOT = Path(__file__).resolve().parents[3]


def _make_orchestrator(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "existing.py").write_text("x = 1\n", encoding="utf-8")
    workspace = WorkspaceTools(repo, LocalExecutor(LocalExecutionPolicy()), requirement="batch edit test")
    return ToolOrchestrator(workspace), load_registry(ROOT / "registry"), repo


@pytest.mark.asyncio
async def test_edit_file_batch_writes_multiple_files_in_one_call(tmp_path: Path):
    orchestrator, registry, repo = _make_orchestrator(tmp_path)
    coder = registry.get("Coder")

    result = await orchestrator.execute(
        coder,
        "edit_file",
        {
            "files": [
                {"path": "a.py", "content": "A = 1\n"},
                {"path": "pkg/b.py", "content": "B = 2\n"},
                {"path": "existing.py", "content": "x = 2\n"},
            ]
        },
        context={"run_id": "run-1"},
    )

    assert result["ok"] is True
    data = result["result"]
    assert data["status"] == "completed"
    assert data["requested"] == 3
    assert data["completed"] == 3
    assert data["failed"] == 0
    assert data["paths"] == ["a.py", "pkg/b.py", "existing.py"]
    assert (repo / "a.py").read_text(encoding="utf-8") == "A = 1\n"
    assert (repo / "pkg/b.py").read_text(encoding="utf-8") == "B = 2\n"
    assert (repo / "existing.py").read_text(encoding="utf-8") == "x = 2\n"


@pytest.mark.asyncio
async def test_edit_file_batch_reports_partial_and_total_failures_without_hiding_valid_writes(tmp_path: Path):
    orchestrator, registry, repo = _make_orchestrator(tmp_path)
    coder = registry.get("Coder")

    partial = await orchestrator.execute(
        coder,
        "edit_file",
        {
            "files": [
                {"path": "ok.py", "content": "OK = True\n"},
                {"path": ".env", "content": "SECRET=1\n"},
            ]
        },
        context={"run_id": "run-1"},
    )
    assert partial["ok"] is True
    assert partial["result"]["status"] == "failed"
    assert partial["result"]["completed"] == 1
    assert partial["result"]["failed"] == 1
    assert partial["result"]["paths"] == ["ok.py"]
    assert partial["result"]["files"][0]["ok"] is True
    assert partial["result"]["files"][1]["ok"] is False
    assert (repo / "ok.py").read_text(encoding="utf-8") == "OK = True\n"
    assert not (repo / ".env").exists()

    all_failed = await orchestrator.execute(
        coder,
        "edit_file",
        {"files": [{"path": ".env", "content": "SECRET=1\n"}]},
        context={"run_id": "run-1"},
    )
    assert all_failed["ok"] is False
    assert all_failed["completed"] == 0
    assert all_failed["failed"] == 1


@pytest.mark.asyncio
async def test_edit_file_batch_rejects_invalid_combinations_and_duplicates(tmp_path: Path):
    orchestrator, registry, _ = _make_orchestrator(tmp_path)
    coder = registry.get("Coder")

    for bad_args in (
        {},
        {"path": "a.py"},
        {"content": "only content"},
        {"path": "a.py", "content": "1", "files": [{"path": "b.py", "content": "2"}]},
        {"files": []},
        {"files": [{"path": "a.py", "content": "1"}, {"path": "./a.py", "content": "2"}]},
        {"files": [{"path": f"f{i}.py", "content": "x"} for i in range(9)]},
    ):
        res = await orchestrator.execute(coder, "edit_file", bad_args, context={"run_id": "run-1"})
        assert res["ok"] is False, bad_args
        assert res["error_kind"] == "ValidationError", bad_args


def test_context_compaction_and_memory_receipt_handle_batch_edit_file():
    payload = {
        "files": [
            {"path": "a.py", "content": "A = 'secret-free body'\n"},
            {"path": "b.py", "content": "B = 42\n"},
        ]
    }
    observation = {
        "ok": True,
        "result": {
            "files": [
                {"ok": True, "path": "a.py", "sha256": "aaa"},
                {"ok": True, "path": "b.py", "sha256": "bbb"},
            ],
            "paths": ["a.py", "b.py"],
            "requested": 2,
            "completed": 2,
            "failed": 0,
            "status": "completed",
        },
    }

    assistant_msg = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call-1",
                "type": "function",
                "function": {"name": "edit_file", "arguments": json.dumps(payload)},
            }
        ],
    }
    compacted_msg = compact_transcript_message(assistant_msg)
    compacted_args = json.loads(compacted_msg["tool_calls"][0]["function"]["arguments"])
    assert "content" not in compacted_args["files"][0]
    assert compacted_args["files"][0]["content_chars"] == len("A = 'secret-free body'\n")
    assert "content_sha256" in compacted_args["files"][0]

    # prepare_messages with recent_tool_turns=0 compacts turn 1 and synthesizes written files into role_file_context
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "task"},
        assistant_msg,
        {"role": "tool", "tool_call_id": "call-1", "content": json.dumps(observation)},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call-2", "type": "function", "function": {"name": "list_files", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call-2", "content": json.dumps({"ok": True, "result": {"files": []}})},
    ]
    prepared, _ = prepare_messages(messages, RoleContextPolicy(enabled=True, recent_tool_turns=1))
    context_msgs = [m["content"] for m in prepared if m["role"] == "user" and "role_file_context" in m["content"]]
    assert context_msgs
    ctx = json.loads(context_msgs[0])
    ctx_paths = {item["path"] for item in ctx["role_file_context"]}
    assert ctx_paths == {"a.py", "b.py"}

    entry = {
        "sequence": 1,
        "round": 1,
        "kind": "tool",
        "tool": "edit_file",
        "tool_call_id": "call-1",
        "arguments": payload,
        "observation": observation,
    }
    summary = _summarize({}, entry)
    assert summary["changed_files"] == ["a.py", "b.py"]
    receipt = action_receipt(entry)
    assert "content" not in receipt["arguments"]["files"][0]
    assert receipt["observation"]["result"]["paths"] == ["a.py", "b.py"]
