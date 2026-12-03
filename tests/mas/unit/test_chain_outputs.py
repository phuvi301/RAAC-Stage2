"""Slim 5-role wire contracts and JSON parsing across Chain and Registry."""
from copy import deepcopy
import json
import unittest

import raac.common.agent_contracts as contracts
from raac.collaboration.levels.l3_collaboration.chain_state import (
    AnalystOutput,
    CoderOutput,
    JSON_OUTPUT_MODELS,
    OutputFormatError,
    PlannerOutput,
    ReviewerOutput,
    RoleHandoff,
    TesterOutput,
    parse_role_output,
    role_output_model,
)
from raac.registry import parse_role_output as parse_registry_output


class ChainOutputTests(unittest.TestCase):
    def setUp(self):
        self.outputs = {
            "analyst": {
                "code_context": [
                    {"path": "app.py", "symbol": "add", "note": "Target function"}
                ],
                "conflicts": [],
                "assumptions": [
                    {
                        "question": "Handle floats?",
                        "assumption": "Support numeric addition",
                        "affects_behavior": True,
                    }
                ],
                "acceptance_criteria": ["add(2, 3) returns 5"],
                "constraints": [],
            },
            "planner": {
                "steps": [
                    {
                        "id": 1,
                        "description": "Implement add",
                        "files": ["app.py"],
                        "ac_ids": ["AC1"],
                    }
                ],
                "interface_contracts": {"add": "add(a, b)"},
            },
            "coder": {
                "summary": "Implemented add in app.py",
                "blockers": [],
            },
            "tester": {
                "covered_ac_ids": ["AC1"],
                "failure_scope": "none",
                "notes": ["Verified add(2, 3)"],
            },
            "reviewer": {
                "decision": "approve",
                "summary": "Reviewed",
                "comments": [],
                "covered_ac_ids": ["AC1"],
            },
        }
        self.patch = "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+new\n"

    def test_registry_api_and_chain_share_json_contract(self):
        for role, payload in self.outputs.items():
            original = deepcopy(payload)
            reg_parsed = parse_registry_output(role, json.dumps(payload)).model_dump()
            for name in (role, role.title()):
                for value in (payload, json.dumps(payload)):
                    with self.subTest(role=name, encoding=type(value).__name__):
                        parsed = parse_role_output(name, value)
                        self.assertIsInstance(parsed, role_output_model(name))
                        self.assertEqual(parsed.model_dump(), reg_parsed)
            self.assertEqual(payload, original)

    def test_coder_uses_json_contract(self):
        self.assertIn("coder", JSON_OUTPUT_MODELS)
        parsed = parse_role_output("Coder", {"summary": "saved"})
        self.assertIsInstance(parsed, CoderOutput)
        self.assertEqual(parsed.summary, "saved")
        self.assertEqual(parsed.blockers, [])
        self.assertEqual(role_output_model("Coder").model_json_schema()["type"], "object")
        for invalid in (
            self.patch,
            "",
            {"blockers": ["missing summary"]},
            {"summary": "saved", "patch": self.patch},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(OutputFormatError):
                parse_role_output("coder", invalid)

    def test_deleted_bloated_schemas_are_removed(self):
        for name in (
            "Requirement",
            "UserFlow",
            "PlanPhase",
            "TestStrategy",
            "StepExecutionRecord",
            "IssueResolutionRecord",
            "DeveloperOutput",
            "AcceptanceResult",
            "ReviewCategory",
        ):
            with self.subTest(symbol=name):
                self.assertFalse(hasattr(contracts, name))

    def test_unknown_role_does_not_fall_back(self):
        for role in ("manager", "", None):
            with self.subTest(role=role), self.assertRaises(OutputFormatError):
                parse_role_output(role, self.outputs["analyst"])

    def test_json_roles_reject_non_objects_and_extra_fields(self):
        for value in ("bad JSON", "[]", "null", [], None):
            with self.subTest(value=value), self.assertRaises(OutputFormatError):
                parse_role_output("analyst", value)
        with self.assertRaises(OutputFormatError):
            parse_role_output("planner", "```json\n{}\n```")
        for role, payload in self.outputs.items():
            with self.subTest(role=role), self.assertRaises(OutputFormatError):
                parse_role_output(role, {**payload, "unexpected_extra": "x"})

    def test_analyst_slim_contract(self):
        empty = parse_role_output("analyst", {})
        self.assertIsInstance(empty, AnalystOutput)
        self.assertEqual(empty.code_context, [])
        self.assertEqual(empty.acceptance_criteria, [])
        with self.assertRaises(OutputFormatError):
            parse_role_output("analyst", {"code_context": [{"path": "app.py"}]})

    def test_planner_keeps_consecutive_integer_ids_and_nonempty_files(self):
        valid = {
            "steps": [
                self.outputs["planner"]["steps"][0],
                {
                    "id": 2,
                    "description": "Test add",
                    "files": ["tests/test_add.py"],
                    "ac_ids": ["AC1"],
                },
            ]
        }
        parsed = parse_role_output("planner", valid)
        self.assertIsInstance(parsed, PlannerOutput)
        self.assertEqual(parsed.steps[1].id, 2)
        for steps in (
            [],
            [{**valid["steps"][0], "id": "1"}],
            [{**valid["steps"][0], "id": 2}],
            [valid["steps"][0], valid["steps"][0]],
            [valid["steps"][0], {**valid["steps"][1], "id": 3}],
            [{**valid["steps"][0], "files": []}],
        ):
            with self.subTest(steps=steps), self.assertRaises(OutputFormatError):
                parse_role_output("planner", {"steps": steps})

    def test_tester_slim_contract_has_no_verdict_and_validates_failure_scope(self):
        parsed = parse_role_output(
            "tester",
            {"covered_ac_ids": [], "failure_scope": "product", "notes": ["check failed"]},
        )
        self.assertIsInstance(parsed, TesterOutput)
        self.assertEqual(parsed.failure_scope, "product")
        for bad in (
            {"failure_scope": "unknown"},
            {"failure_scope": "coverage"},
            {**self.outputs["tester"], "verdict": "pass"},
            {**self.outputs["tester"], "results": [{"test": "t", "status": "passed"}]},
            {**self.outputs["tester"], "blocking_issues": ["bug"]},
        ):
            with self.subTest(bad=bad), self.assertRaises(OutputFormatError):
                parse_role_output("tester", bad)

    def test_reviewer_requires_blocker_for_request_changes_and_forbids_on_approve(self):
        invalid = [
            {"decision": "request_changes", "summary": "No blocker", "comments": []},
            {
                "decision": "request_changes",
                "summary": "Minor only",
                "comments": [{"severity": "minor", "message": "Style"}],
            },
            {
                "decision": "approve",
                "summary": "Unsafe",
                "comments": [{"severity": "blocker", "message": "Unsafe input"}],
            },
            {"decision": "reject", "summary": "Old enum", "comments": []},
            {
                "decision": "approve",
                "summary": "Old field",
                "comments": [],
                "stop": True,
            },
        ]
        for payload in invalid:
            with self.subTest(payload=payload), self.assertRaises(OutputFormatError):
                parse_role_output("reviewer", payload)

        approved = parse_role_output(
            "reviewer",
            {
                "decision": "approve",
                "summary": "Looks good",
                "comments": [{"file": "app.py", "line": 2, "severity": "minor", "message": "Optional cleanup"}],
            },
        )
        self.assertIsInstance(approved, ReviewerOutput)
        self.assertEqual(approved.comments[0].line, 2)

        changes = parse_role_output(
            "reviewer",
            {
                "decision": "request_changes",
                "summary": "Fix bug",
                "comments": [{"file": "app.py", "line": 2, "severity": "blocker", "message": "Wrong output"}],
            },
        )
        self.assertEqual(changes.decision, "request_changes")

    def test_runtime_counts_and_revision_cannot_be_authored_in_wire_json(self):
        for role in ("tester", "reviewer"):
            for key, value in (("patch_hash", "forged"), ("runtime", {"tests_run": 999})):
                with self.subTest(role=role, key=key), self.assertRaises(OutputFormatError):
                    parse_role_output(role, {**self.outputs[role], key: value})
        self.assertIsInstance(RoleHandoff(self.patch, {"execution_evidence": []}), RoleHandoff)

    def test_error_identifies_field_without_echoing_raw_value(self):
        payload = {"steps": [{"id": "SENSITIVE_OUTPUT_VALUE", "description": "Implement", "files": ["a.py"]}]}
        with self.assertRaises(OutputFormatError) as caught:
            parse_role_output("planner", json.dumps(payload))
        self.assertIn("steps.0.id", str(caught.exception))
        self.assertNotIn("SENSITIVE_OUTPUT_VALUE", str(caught.exception))
