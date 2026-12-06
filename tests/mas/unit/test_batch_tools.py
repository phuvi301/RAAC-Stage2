"""Removed batch/environment tools stay absent from Registry/SCHEMAS; region edits and evidence remain intact."""

import hashlib
from pathlib import Path
import tempfile
import unittest

from raac.harness.layer3_execution.local_executor import LocalExecutionPolicy, LocalExecutor
from raac.harness.layer3_execution.tool_orchestrator import SCHEMAS, ToolOrchestrator
from raac.harness.layer3_execution.tools.workspace import WorkspaceTools
from raac.registry.loader import load_registry


PROJECT = Path(__file__).resolve().parents[3]
REMOVED_TOOLS = {
    "read_files",
    "run_commands",
    "edit_files",
    "replace_texts",
    "apply_patch",
    "update_memory",
    "configure_environment",
    "provision_environment",
}


class ToolCleanupAndEditTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name)
        self.repo = self.project / "repo"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "tests").mkdir()
        (self.project / "requirement").mkdir()
        (self.project / "requirement/user_chat.txt").write_text("Fix this project")
        (self.repo / "src/main.py").write_text("one\ntwo\nthree\nfour\n")
        (self.repo / "tests/test_main.py").write_text("expected = 5\nunchanged = True\n")
        executor = LocalExecutor(LocalExecutionPolicy(timeout_seconds=4.0))
        self.workspace = WorkspaceTools(self.project, executor)
        self.events = []
        self.tools = ToolOrchestrator(
            self.workspace,
            timeout_seconds=8,
            trace=lambda context, event, **data: self.events.append({**context, "event": event, **data}),
        )
        self.registry = load_registry(PROJECT / "registry")
        self.coder = self.registry.get("Coder")
        self.tester = self.registry.get("Tester")
        self.context = {"agent_call_id": "coder-call", "llm_call_id": "llm-call"}

    async def test_removed_tools_and_environment_role_absent_from_registry_and_schemas(self):
        self.assertNotIn("environment", self.registry.roles)
        self.assertFalse(REMOVED_TOOLS & set(SCHEMAS))
        self.assertFalse(REMOVED_TOOLS & set(self.registry.tools))
        for role_id in self.registry.roles:
            loaded = self.registry.get(role_id)
            self.assertFalse(REMOVED_TOOLS & set(loaded.spec.tools), role_id)
            declared = {item["function"]["name"] for item in self.tools.declarations(loaded)}
            self.assertFalse(REMOVED_TOOLS & declared, role_id)

    async def test_removed_tools_are_rejected_at_execution(self):
        for name in sorted(REMOVED_TOOLS):
            result = await self.tools.execute(self.coder, name, {})
            self.assertFalse(result["ok"])
            self.assertEqual(result["error_kind"], "ToolNotAllowed")

    async def test_tester_region_edit_updates_exact_text_without_touching_coder_paths(self):
        response = await self.tools.execute(
            self.tester,
            "replace_text",
            {"path": "tests/test_main.py", "old_text": "expected = 5", "new_text": "expected = 3"},
        )
        self.assertTrue(response["ok"])
        self.assertEqual(response["result"]["replacements"], 1)
        self.assertEqual((self.repo / "tests/test_main.py").read_text(), "expected = 3\nunchanged = True\n")
        self.assertIn("tests/test_main.py", self.workspace.tester_paths)
        self.assertNotIn("tests/test_main.py", self.workspace.coder_paths)

    async def test_ambiguous_or_stale_edits_do_not_write_anything(self):
        self.workspace.edit_file(role="Tester", path="tests/test_main.py", content="same\nsame\n")
        original = (self.repo / "tests/test_main.py").read_bytes()
        for old, matches in (("same", 2), ("missing", 0)):
            result = await self.tools.execute(
                self.tester,
                "replace_text",
                {"path": "tests/test_main.py", "old_text": old, "new_text": "new"},
            )
            self.assertEqual(result["error_kind"], "EditConflict")
            self.assertEqual(result["matches"], matches)
            self.assertEqual((self.repo / "tests/test_main.py").read_bytes(), original)

    async def test_tester_region_edit_cannot_touch_implementation_or_coder_owned_test(self):
        self.workspace.edit_file(role="Coder", path="tests/test_main.py", content="coder_owned = True\n")
        for path, old in (("src/main.py", "one"), ("tests/test_main.py", "coder_owned"), ("../outside", "old")):
            result = await self.tools.execute(
                self.tester, "replace_text", {"path": path, "old_text": old, "new_text": "bad"}
            )
            self.assertFalse(result["ok"])
        self.assertEqual((self.repo / "src/main.py").read_text(), "one\ntwo\nthree\nfour\n")

    async def test_evidence_is_observed_scoped_and_marks_checks_stale_after_code_changes(self):
        self.workspace.edit_file(role="Coder", path="src/main.py", content="value = 1\n")
        await self.tools.execute(
            self.coder,
            "run_command",
            {"command": ["python", "-c", "print('actual smoke')"]},
            context=self.context,
        )
        patch_hash = lambda: hashlib.sha256(
            (self.workspace.baseline_ref + "\0" + self.workspace.current_patch()).encode()
        ).hexdigest()
        evidence = self.tools.execution_evidence(self.context, patch_hash())
        self.assertEqual(len(evidence), 1)
        self.assertIn("actual smoke", evidence[0]["stdout"])
        self.assertTrue(evidence[0]["matches_final_patch"])
        self.workspace.edit_file(role="Coder", path="src/main.py", content="value = 2\n")
        self.assertFalse(self.tools.execution_evidence(self.context, patch_hash())[0]["matches_final_patch"])
        self.assertEqual(self.tools.execution_evidence({"agent_call_id": "next-invocation"}, patch_hash()), [])

    async def test_large_evidence_is_bounded_and_retains_only_latest_eight_receipts(self):
        for index in range(12):
            self.tools._record_evidence(
                {**self.context, "tool_call_id": str(index)},
                "run_command",
                {},
                {
                    "ok": True,
                    "result": {
                        "command": ["arg" * 1000] * 64,
                        "stdout": "x" * 10000,
                        "stderr": "y" * 10000,
                        "status": "completed",
                        "exit_code": 0,
                    },
                },
            )
        evidence = self.tools.execution_evidence(self.context, "unused")
        self.assertEqual([item["tool_call_id"] for item in evidence], [str(index) for index in range(4, 12)])
        self.assertTrue(all(len(item["stdout"]) <= 300 and len(item["stderr"]) <= 500 for item in evidence))
        self.assertTrue(all(sum(map(len, item["command"])) <= 480 and item["command_shortened"] for item in evidence))
