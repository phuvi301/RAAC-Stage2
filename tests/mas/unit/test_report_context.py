"""Large test reports stay complete in handoffs and keep their runtime observation_ref."""

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import unittest

from raac.collaboration.levels.l3_collaboration.chain_handoff import prepare_role_request
from raac.harness.layer3_execution.tool_orchestrator import ToolOrchestrator
from raac.registry.loader import load_registry


def large_report():
    names = ["test_weighted.py::test_case_" + str(i) + "[" + "parameter" * 10 + "]" for i in range(969)]
    return {"status": "failed", "tests_run": 969, "failed": 6, "skipped": 2,
            "test_cases": names, "tests_to_run": names,
            "results": [{"test": name, "status": "failed" if i < 6 else "skipped" if i >= 967 else "passed",
                         "details": ("AssertionError: expected aligned values\n" + "trace " * 1000) if i < 6 else ""}
                        for i, name in enumerate(names)],
            "summary": "collection/test detail\n" * 2000,
            "verdict": "fail", "patch_hash": "current-patch", "covered_ac_ids": ["AC1", "AC2"],
            "blocking_issues": ["Six observed failures"],
            "execution": {"exit_code": 1, "command": ["python", "-m", "pytest"], "cwd": "."}}


class ReportHandoffTests(unittest.TestCase):
    def test_handoff_keeps_one_environment_copy_and_resolves_existing_references(self):
        env = {"status": "ready", "verification": [{"stdout": "node " * 30000}],
               "observation_ref": "env-id", "configuration": {"cwd": "."}}
        report = large_report()
        request = {"environment_report": env, "artifacts": {"environment_report": deepcopy(env), "test_report": report},
                   "incoming_message": {"environment": deepcopy(env), "content": deepcopy(report)}}
        original = deepcopy(request)
        view = prepare_role_request(request, role="Coder")
        self.assertNotIn("environment_report", view["artifacts"])
        self.assertEqual(view["incoming_message"]["environment_ref"], "environment_report")
        self.assertEqual(view["incoming_message"]["content_ref"], "artifacts.test_report")
        # Reports are handed over unclipped (no compaction): every case and the full streams survive.
        self.assertEqual(view["artifacts"]["test_report"], report)
        self.assertEqual(view["environment_report"], env)
        self.assertNotIn("report_context", view["artifacts"]["test_report"])
        self.assertEqual(request, original)


class ReportRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.registry = load_registry(Path(__file__).resolve().parents[3] / "registry")
        self.report = large_report()
        self.workspace = SimpleNamespace(run_tests=AsyncMock(return_value=self.report))
        self.tools = ToolOrchestrator(self.workspace)
        self.context = {"run_id": "one-run"}
        self.observed = await self.tools.execute(self.registry.get("Tester"), "run_tests", {}, context=self.context)
        self.reference = self.observed["result"]["observation_ref"]

    async def test_runtime_ref_and_full_results_survive_chain_report_conversion(self):
        from raac.collaboration.levels.l3_collaboration.chain_state import execution_report
        wire = {"covered_ac_ids": self.report["covered_ac_ids"], "failure_scope": "product",
                "notes": self.report["blocking_issues"]}
        runtime = {key: self.observed["result"][key] for key in
                   ("tests_run", "failed", "skipped", "status", "summary", "test_cases", "results", "observation_ref")}
        report = execution_report(wire, runtime, "current-patch").model_dump()
        self.assertEqual(report["observation_ref"], self.reference)
        self.assertEqual(len(report["results"]), 969)
        self.assertEqual(len(report["test_cases"]), 969)
        view = prepare_role_request({"artifacts": {"test_report": report}}, role="Reviewer")
        self.assertEqual(view["artifacts"]["test_report"]["observation_ref"], self.reference)
        self.assertEqual(len(view["artifacts"]["test_report"]["results"]), 969)
        self.assertEqual(len(report["results"]), 969)
