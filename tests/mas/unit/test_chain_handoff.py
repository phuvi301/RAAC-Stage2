"""Chain controls role visibility independently of the runtime."""

from copy import deepcopy
import json
import unittest

from raac.collaboration.levels.l3_collaboration.chain_handoff import prepare_role_request


class ChainHandoffTests(unittest.TestCase):
    def test_handoff_views_keep_contracts_and_authoritative_task_data_without_mutating_audit(self):
        plan = {"steps": [{"id": "S1", "ac_ids": ["AC1"], "target": "src/service.py::run",
                           "approach": "IMPLEMENTATION_ONLY " * 100, "complexity": "O(n)",
                           "risks": ["Boundary overflow"]}],
                "interface_contracts": {"result": "Return a sorted list"}, "covered_ac_ids": ["AC1"]}
        request = {"requirement": "Keep the ENTIRE user chat", "constraints": ["No new dependencies"],
                   "acceptance_criteria": [{"id": "AC1", "description": "Exact inherited AC"}],
                   "artifacts": {"spec": {"summary": "Compatibility facts", "acceptance_criteria": [
                       {"id": "AC1", "description": "Exact inherited AC"}], "constraints": ["Preserve API"]},
                       "plan": plan, "patch": "full diff", "patch_hash": "revision",
                       "test_report": {"blocking_issues": ["Unresolved boundary"]},
                       "coder_evidence": [{"exit_code": 1}], "coder_summary": "Known blocker"},
                   "incoming_message": {"from": "Planner", "content": plan}}
        original = deepcopy(request)
        coder = prepare_role_request(request, role="Coder")
        tester = prepare_role_request(request, role="Tester")
        reviewer = prepare_role_request(request, role="Reviewer")
        self.assertEqual(coder["artifacts"]["plan"], plan)
        self.assertEqual(tester["artifacts"]["plan"], {"interface_contracts": plan["interface_contracts"]})
        self.assertNotIn("IMPLEMENTATION_ONLY", json.dumps(tester))
        self.assertEqual(reviewer["artifacts"]["plan"]["decisions"][0]["risks"], ["Boundary overflow"])
        self.assertEqual(reviewer["artifacts"]["plan"]["decisions"][0]["complexity"], "O(n)")
        self.assertNotIn("steps", reviewer["artifacts"]["plan"])
        for view in (coder, tester, reviewer):
            for field in ("constraints", "acceptance_criteria"):
                self.assertEqual(view[field], original[field])
            for artifact in ("spec", "test_report", "coder_evidence", "coder_summary", "patch_hash", "patch"):
                self.assertEqual(view["artifacts"][artifact], original["artifacts"][artifact])
            self.assertEqual(view["incoming_message"]["content_ref"], "artifacts.plan")
        self.assertNotIn("requirement", coder)
        self.assertNotIn("requirement", tester)
        self.assertEqual(reviewer["requirement"], original["requirement"])
        self.assertEqual(request, original)
        self.assertLess(len(json.dumps(tester)), len(json.dumps(coder)) // 2)

    def test_hydrated_task_message_keeps_chain_visibility(self):
        from pathlib import Path
        from raac.registry.loader import load_registry
        from raac.harness.layer2_core.prompt_hydrator import hydrate_messages
        role = load_registry(Path(__file__).resolve().parents[3] / "registry").get("Tester")
        request = {"requirement": "Keep task", "artifacts": {"plan": {"steps": [
            {"id": "S1", "ac_ids": ["AC1"], "target": "service", "approach": "Design choice"}],
            "interface_contracts": {}}}}
        prepared = prepare_role_request(request, role="Tester")
        raw = json.loads(hydrate_messages(role, prepared)[1]["content"])
        self.assertEqual(raw, prepared)
        self.assertEqual(raw["artifacts"]["plan"], {"interface_contracts": {}})
        for recipient in ("Coder", "Tester", "Reviewer"):
            view = prepare_role_request(request, role=recipient)
            self.assertEqual(prepare_role_request(view, role=recipient), view)

    def test_legacy_review_plan_is_preserved_when_decisions_cannot_be_projected(self):
        request = {"artifacts": {"plan": {"approach": "Legacy design", "steps": ["Inspect risk"]}}}
        self.assertEqual(prepare_role_request(request, role="Reviewer"), request)

    def test_raw_chat_only_reaches_analyst_and_reviewer(self):
        from pathlib import Path
        from raac.registry.loader import load_registry
        from raac.harness.layer2_core.prompt_hydrator import hydrate_messages
        registry = load_registry(Path(__file__).resolve().parents[3] / "registry")
        spec = {"summary": "Implement add", "acceptance_criteria": [
            {"id": "AC1", "description": "Return mathematical sum"}],
            "constraints": ["O(1)"], "interface_contracts": {"add": "add(a: int, b: int) -> int"}}
        request = {"requirement": "RAW_CHAT_ONLY_MARKER", "artifacts": {"spec": spec},
                   "incoming_message": {"from": "caller", "content": "RAW_CHAT_ONLY_MARKER",
                                        "requirement": "RAW_CHAT_ONLY_MARKER", "requirement_ref": "requirement"}}
        original = deepcopy(request)
        for recipient in ("Analyst", "Planner", "Coder", "Tester", "Reviewer"):
            with self.subTest(role=recipient):
                messages = hydrate_messages(registry.get(recipient), prepare_role_request(request, role=recipient))
                payload = json.loads(messages[1]["content"])
                self.assertEqual(payload["artifacts"]["spec"], spec)
                if recipient in {"Analyst", "Reviewer"}:
                    self.assertEqual(payload["requirement"], "RAW_CHAT_ONLY_MARKER")
                else:
                    self.assertNotIn("RAW_CHAT_ONLY_MARKER", json.dumps(payload))
                    self.assertNotIn("requirement", payload)
                    self.assertEqual(payload["incoming_message"]["content_ref"], "artifacts.spec")
                    self.assertEqual(payload["incoming_message"]["requirement_ref"], "artifacts.spec")
        self.assertEqual(request, original)

    def test_role_selection_is_idempotent_and_does_not_leave_missing_requirement_references(self):
        request = {"requirement": "raw chat", "incoming_message": {
            "from": "caller", "requirement": "raw chat", "content_ref": "requirement"}}
        original = deepcopy(request)
        for recipient in ("Analyst", "Planner", "Coder", "Tester", "Reviewer"):
            view = prepare_role_request(request, role=recipient)
            self.assertEqual(prepare_role_request(view, role=recipient), view)
            if recipient not in {"Analyst", "Reviewer"}:
                self.assertEqual(view, {"incoming_message": {"from": "caller"}})
        self.assertEqual(request, original)

    def test_tester_uses_changed_file_references_while_reviewer_keeps_full_patch(self):
        patch = "full source diff\n" * 1000
        request = {"requirement": "Full user task", "repository_changes": [
            {"path": "src/app.py", "deleted": False}, {"path": "old.py", "deleted": True}],
            "artifacts": {"patch": patch, "patch_hash": "revision", "spec": {"acceptance_criteria": ["AC1"]}},
            "incoming_message": {"from": "Coder", "patch": patch, "patch_hash": "revision"}}
        tester = prepare_role_request(request, role="Tester")
        self.assertNotIn("patch", tester["artifacts"])
        self.assertEqual(tester["artifacts"]["patch_hash"], "revision")
        self.assertEqual(tester["artifacts"]["spec"], request["artifacts"]["spec"])
        self.assertEqual(tester["incoming_message"]["patch_ref"], "artifacts.patch_context")
        self.assertEqual(tester["repository_changes"], request["repository_changes"])
        self.assertEqual(prepare_role_request(request, role="Reviewer")["artifacts"]["patch"], patch)
        without_paths = {**request, "repository_changes": []}
        self.assertEqual(prepare_role_request(without_paths, role="Tester")["artifacts"]["patch"], patch)

    def test_task_artifact_is_single_source_of_truth_across_all_roles(self):
        task_artifact = {
            "id": "T1",
            "title": "Login",
            "goal": "Implement login",
            "acceptance_criteria": [
                {"id": "FR-1.AC1", "fr_id": "FR-1", "given": "user", "when": "login", "then": "token"}
            ],
            "global_contract": {"constraints": [{"id": "CON-1", "category": "security", "rule": "argon2"}]},
        }
        plan = {
            "steps": [{"id": 1, "description": "Add handler", "files": ["src/auth.py"], "ac_ids": ["FR-1.AC1"]}],
            "interface_contracts": {"login": "POST /login"},
        }
        markdown_req = (
            "# Task T1: Login\n\n"
            "## Immutable Global Contract (READ-ONLY)\n"
            "Do not use this markdown copy\n\n"
            "## Scoped Requirements\nRaw markdown"
        )
        request = {
            "requirement": markdown_req,
            "artifacts": {
                "task": deepcopy(task_artifact),
                "ac_catalog": {"FR-1.AC1": "duplicate AC"},
                "plan": deepcopy(plan),
            },
            "incoming_message": {
                "from": "orchestrator",
                "requirement": markdown_req,
                "content": markdown_req,
                "requirement_ref": "requirement",
            },
        }
        original = deepcopy(request)
        for role in ("Analyst", "Planner", "Coder", "Tester", "Reviewer", "Hub", "Router"):
            for keep_req in (False, True):
                with self.subTest(role=role, keep_requirement=keep_req):
                    view = prepare_role_request(request, role=role, keep_requirement=keep_req)
                    self.assertNotIn("requirement", view)
                    self.assertNotIn("immutable_contract", view["artifacts"])
                    self.assertNotIn("ac_catalog", view["artifacts"])
                    self.assertEqual(view["artifacts"]["task"], task_artifact)
                    self.assertEqual(view["incoming_message"]["requirement_ref"], "artifacts.task")
                    self.assertEqual(view["incoming_message"]["content_ref"], "artifacts.task")
                    self.assertNotIn("requirement", view["incoming_message"])
                    self.assertNotIn("content", view["incoming_message"])
                    self.assertEqual(prepare_role_request(view, role=role, keep_requirement=keep_req), view)
                    if role == "Tester":
                        self.assertEqual(view["artifacts"]["plan"], {"interface_contracts": {"login": "POST /login"}})
                        self.assertNotIn("steps", view["artifacts"]["plan"])
        self.assertEqual(request, original)

    def test_task_view_drops_flattened_acs_and_derivable_target_paths_without_touching_state(self):
        task = {
            "id": "T2",
            "acceptance_criteria": [{"id": "FR-1.AC1", "given": "g", "when": "w", "then": "t"}],
            "target_paths": ["src/a.js", "tests/a.spec.js"],
            "existing_target_files": ["src/a.js"],
            "missing_target_paths": ["tests/a.spec.js"],
        }
        request = {
            "acceptance_criteria": [{"id": "FR-1.AC1", "description": "g, w, t"}],
            "task_artifact": deepcopy(task),
            "artifacts": {"task": deepcopy(task)},
            "incoming_message": {"from": "Hub", "acceptance_criteria_ref": "acceptance_criteria"},
        }
        original = deepcopy(request)
        for role in ("Analyst", "Planner", "Coder", "Tester", "Reviewer"):
            with self.subTest(role=role):
                view = prepare_role_request(request, role=role)
                self.assertNotIn("acceptance_criteria", view)
                self.assertNotIn("task_artifact", view)
                self.assertEqual(view["artifacts"]["task"]["acceptance_criteria"], task["acceptance_criteria"])
                self.assertNotIn("target_paths", view["artifacts"]["task"])
                self.assertEqual(view["incoming_message"]["acceptance_criteria_ref"],
                                 "artifacts.task.acceptance_criteria")
        self.assertEqual(request, original)  # graph state keeps every field

        # A directory target expands to files, so target_paths carries scope the lists do not: keep it.
        scoped = {**task, "target_paths": ["src/board/", "tests/a.spec.js"],
                  "existing_target_files": ["src/board/x.js"]}
        view = prepare_role_request({"artifacts": {"task": scoped}}, role="Coder")
        self.assertEqual(view["artifacts"]["task"]["target_paths"], ["src/board/", "tests/a.spec.js"])
        # Without task acceptance criteria the top-level ones are the only copy: keep them.
        no_acs = {**task, "acceptance_criteria": []}
        view = prepare_role_request({"acceptance_criteria": [{"id": "AC-SETUP-1"}], "artifacts": {"task": no_acs}},
                                    role="Coder")
        self.assertEqual(view["acceptance_criteria"], [{"id": "AC-SETUP-1"}])

    def test_task_artifact_without_acs_keeps_explicit_ac_catalog_and_legacy_fallback_still_works(self):
        task_no_acs = {"id": "T0", "acceptance_criteria": [], "global_contract": {}}
        req = {
            "requirement": "raw",
            "artifacts": {"task": task_no_acs, "ac_catalog": {"AC1": "kept"}},
        }
        view = prepare_role_request(req, role="Coder")
        self.assertNotIn("requirement", view)
        self.assertEqual(view["artifacts"]["ac_catalog"], {"AC1": "kept"})

        legacy_req = {
            "requirement": "# T1\n\n## Immutable Global Contract (READ-ONLY)\nKeep DM-1\n\n## Other\nx",
            "artifacts": {"ac_catalog": {"AC1": "legacy"}},
        }
        self.assertEqual(prepare_role_request(legacy_req, role="Analyst")["requirement"], legacy_req["requirement"])
        reviewer_no_spec = prepare_role_request(legacy_req, role="Reviewer")
        self.assertEqual(reviewer_no_spec["requirement"], legacy_req["requirement"])
        self.assertIn("Keep DM-1", reviewer_no_spec["artifacts"]["immutable_contract"])
