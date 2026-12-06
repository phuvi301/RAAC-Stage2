"""Verify batch wrapper tools (read_files, run_commands, edit_files, replace_texts) are removed.

Native parallel tool_calls in a single LLM turn replace them without duplicating tool schemas.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from raac.harness.layer3_execution.tool_orchestrator import SCHEMAS, ToolOrchestrator
from raac.registry.loader import load_registry

ROOT = Path(__file__).resolve().parents[3]
REMOVED_BATCH_TOOLS = {"read_files", "run_commands", "edit_files", "replace_texts"}


def test_batch_wrapper_tools_absent_from_registry_and_schemas():
    registry = load_registry(ROOT / "registry")
    assert not (REMOVED_BATCH_TOOLS & set(SCHEMAS))
    assert not (REMOVED_BATCH_TOOLS & set(registry.tools))
    tools = ToolOrchestrator(SimpleNamespace())
    for role_id in registry.roles:
        loaded = registry.get(role_id)
        assert not (REMOVED_BATCH_TOOLS & set(loaded.spec.tools)), role_id
        declared = {item["function"]["name"] for item in tools.declarations(loaded)}
        assert not (REMOVED_BATCH_TOOLS & declared), role_id


@pytest.mark.asyncio
async def test_batch_wrapper_tools_are_rejected_at_execution():
    registry = load_registry(ROOT / "registry")
    tools = ToolOrchestrator(SimpleNamespace())
    coder = registry.get("Coder")
    for name in sorted(REMOVED_BATCH_TOOLS):
        result = await tools.execute(coder, name, {})
        assert result["ok"] is False
        assert result["error_kind"] == "ToolNotAllowed"
