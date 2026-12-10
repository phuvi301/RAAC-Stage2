"""Large reports stay complete in handoffs and remain readable by reference."""

from copy import deepcopy
import json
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


def encoded_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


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


class ReportDetailTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from raac.registry.loader import LoadedRole
        self.registry = load_registry(Path(__file__).resolve().parents[3] / "registry")
        reviewer = self.registry.get("Reviewer")
        self.reviewer_with_ref = LoadedRole(
            spec=reviewer.spec.model_copy(update={"tools": [*reviewer.spec.tools, "read_tool_result"]}),
            system_prompt=reviewer.system_prompt,
            prompt_hash=reviewer.prompt_hash,
        )
        coder = self.registry.get("Coder")
        self.coder_with_ref = LoadedRole(
            spec=coder.spec.model_copy(update={"tools": [*coder.spec.tools, "read_tool_result"]}),
            system_prompt=coder.system_prompt,
            prompt_hash=coder.prompt_hash,
        )
        self.report = large_report()
        self.workspace = SimpleNamespace(run_tests=AsyncMock(return_value=self.report))
        self.tools = ToolOrchestrator(self.workspace)
        self.context = {"run_id": "one-run"}
        self.observed = await self.tools.execute(self.registry.get("Tester"), "run_tests", {}, context=self.context)
        self.reference = self.observed["result"]["observation_ref"]

    async def read(self, **args):
        return await self.tools.execute(self.reviewer_with_ref, "read_tool_result",
                                        {"observation_ref": self.reference, **args}, context=self.context)

    async def test_exact_case_and_traceback_can_be_read_by_pages_without_rerun(self):
        page = await self.read(path=["test_cases"], offset=500, limit=3)
        self.assertEqual(page["result"]["value"], self.report["test_cases"][500:503])
        self.assertEqual(page["result"]["total"], 969)
        self.assertEqual(page["result"]["next_offset"], 503)
        trace = self.report["results"][0]["details"]
        first = await self.read(path=["results", 0, "details"], limit=4000)
        second = await self.read(path=["results", 0, "details"], offset=4000, limit=4000)
        self.assertEqual(first["result"]["value"] + second["result"]["value"], trace)
        self.workspace.run_tests.assert_awaited_once()
        # Views and reads cannot mutate the stored observation.
        page["result"]["value"][0] = "changed"
        again = await self.read(path=["test_cases"], offset=500, limit=1)
        self.assertEqual(again["result"]["value"], [self.report["test_cases"][500]])

    async def test_cross_run_unknown_refs_and_roles_without_permission_are_rejected(self):
        role = self.reviewer_with_ref
        args = {"observation_ref": self.reference}
        self.assertFalse((await self.tools.execute(role, "read_tool_result", args, context={"run_id": "other"}))["ok"])
        self.assertFalse((await self.read(path=["results", -1]))["ok"])
        self.assertFalse((await self.read(path=["absent"]))["ok"])
        self.assertFalse((await self.tools.execute(self.registry.get("Analyst"), "read_tool_result", args, context=self.context))["ok"])

    async def test_a_wrong_path_says_what_exists_there_instead_of_a_generic_error(self):
        missing = await self.read(path=["summary_text"])
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["error_kind"], "UnknownObservation")
        self.assertIn("'summary_text' does not exist at the top level", missing["error"])
        self.assertIn("test_cases", missing["error"])
        past_end = await self.read(path=["test_cases", 5000])
        self.assertIn("indices 0 to 968", past_end["error"])
        plain = await self.read(path=["status", "x"])
        self.assertIn("no children", plain["error"])
        unknown = await self.tools.execute(self.reviewer_with_ref, "read_tool_result",
                                           {"observation_ref": "nope", "path": []}, context=self.context)
        self.assertEqual(unknown["error_kind"], "UnknownObservation")
        self.assertIn("observation_ref", unknown["error"])

    async def test_large_nested_values_return_bounded_explicit_preview(self):
        response = await self.read(path=["results"], limit=10)
        self.assertTrue(response["result"]["preview_only"])
        self.assertLess(encoded_size(response), 6500)
        self.assertEqual(response["result"]["next_offset"], 10)

    async def test_environment_collection_text_can_be_read_exactly_from_its_ref(self):
        verification = [{"exit_code": 0, "stdout": "selected-python"},
                        {"exit_code": 0, "stdout": "collection node\n" * 10000}]
        manager = SimpleNamespace(configure=AsyncMock(return_value={
            "ready": True, "status": "completed", "verification": verification}))
        self.workspace.environment = manager
        observed = await self.tools.execute(self.registry.get("Environment"), "configure_environment", {
            "python_executable": "selected-python", "test_command": ["python", "-m", "pytest"],
            "check_command": ["python", "--version"]}, context=self.context)
        reference = observed["result"]["observation_ref"]
        self.assertEqual(manager.observation_ref, reference)
        page = await self.tools.execute(self.coder_with_ref, "read_tool_result", {
            "observation_ref": reference, "path": ["verification", 1, "stdout"], "offset": 20, "limit": 100},
            context=self.context)
        self.assertEqual(page["result"]["value"], verification[1]["stdout"][20:120])
        self.assertEqual(page["result"]["total"], 160000)
        manager.configure.assert_awaited_once()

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
