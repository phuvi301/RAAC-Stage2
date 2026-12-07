"""Unit tests confirming edit_file uses the strict single-file schema (path + content)."""

from __future__ import annotations

from pathlib import Path

import pytest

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
    workspace = WorkspaceTools(repo, LocalExecutor(LocalExecutionPolicy()), requirement="single edit test")
    return ToolOrchestrator(workspace), load_registry(ROOT / "registry"), repo


@pytest.mark.asyncio
async def test_edit_file_writes_single_file_and_rejects_batch_files_field(tmp_path: Path):
    orchestrator, registry, repo = _make_orchestrator(tmp_path)
    coder = registry.get("Coder")

    result = await orchestrator.execute(
        coder,
        "edit_file",
        {"path": "a.py", "content": "A = 1\n"},
        context={"run_id": "run-1"},
    )
    assert result["ok"] is True
    assert (repo / "a.py").read_text(encoding="utf-8") == "A = 1\n"

    rejected = await orchestrator.execute(
        coder,
        "edit_file",
        {"files": [{"path": "b.py", "content": "B = 2\n"}]},
        context={"run_id": "run-1"},
    )
    assert rejected["ok"] is False
    assert rejected["error_kind"] == "ValidationError"
    assert not (repo / "b.py").exists()


def test_edit_file_schema_is_single_file_strict_compatible():
    registry = load_registry(ROOT / "registry")
    orchestrator = ToolOrchestrator(WorkspaceTools)
    decls = {item["function"]["name"]: item["function"]["parameters"] for item in orchestrator.declarations(registry.get("Coder"))}
    edit_schema = decls["edit_file"]
    assert set(edit_schema["properties"]) == {"path", "content"}
    assert set(edit_schema["required"]) == {"path", "content"}
    assert edit_schema.get("additionalProperties") is False
