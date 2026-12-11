"""Handoff shaping: the global contract and repository listing reach roles as read-only files; the rest stays inline."""

import json
from pathlib import Path
from types import SimpleNamespace

from raac.harness.layer2_core.context_files import CONTEXT_FILE_ROLES, externalize_request
from raac.harness.layer2_core.prompt_hydrator import hydrate_messages, serialize_task_message
from raac.harness.layer3_execution.tools.workspace import WorkspaceTools
from raac.registry import load_registry

ROOT = Path(__file__).resolve().parents[3]
CONTRACT_REF = {"path": ".raac/context/T1/global_contract.json", "sha256": "x",
                "sections": {"data_models": {"lines": [2, 4], "count": 1, "index": {"DM-1 User": 3}}}}


def _request(round_number=2, report=None):
    return {
        "run_id": "run-1", "task_id": "T1", "work_id": "T1", "round": round_number,
        "repository_files": ["app.py", "tests/test_app.py"], "repository_listing_truncated": False,
        "artifacts": {
            "task": {"id": "T1", "goal": "Fix app", "global_contract_file": dict(CONTRACT_REF)},
            "spec": {"acceptance_criteria": ["AC1 works"]}, "plan": {"steps": [{"id": 1}]},
            "test_report": report or {"failed": 1},
        },
    }


def test_contract_reference_and_listing_become_files_while_spec_and_plan_stay_inline(tmp_path: Path):
    request = _request()
    externalize_request(request, tmp_path, "coder")
    assert request["context_files"] == {"global_contract": CONTRACT_REF}
    assert "global_contract_file" not in request["artifacts"]["task"]
    assert set(request["artifacts"]) == {"task", "spec", "plan", "test_report"}
    listing = request["repository_files"]
    assert listing["count"] == 2 and listing["truncated"] is False and "repository_listing_truncated" not in request
    assert (tmp_path / listing["path"]).read_text(encoding="utf-8") == "app.py\ntests/test_app.py\n"
    # Roles outside the task chain keep everything inline.
    untouched = _request()
    externalize_request(untouched, tmp_path, "requirement_analyzer")
    assert untouched == _request()
    assert CONTEXT_FILE_ROLES == {"analyst", "planner", "coder", "tester", "reviewer", "security_reviewer"}


def test_rounds_share_the_prefix_up_to_the_round_reports(tmp_path: Path):
    first, second = _request(), _request(3, {"failed": 0})
    externalize_request(first, tmp_path, "tester")
    externalize_request(second, tmp_path, "tester")
    one, two = serialize_task_message(first), serialize_task_message(second)
    assert one.index('"context_files"') < one.index('"artifacts"')
    assert one[:one.index('"test_report"')] == two[:two.index('"test_report"')]


def test_guidance_tells_roles_to_read_each_entry_only_when_a_step_needs_it(tmp_path: Path):
    registry = load_registry(ROOT / "registry")
    request = _request()
    externalize_request(request, tmp_path, "coder")
    system = hydrate_messages(registry.get("Coder"), request)[0]["content"]
    assert "Do not read the contract up front" in system and "index maps an entry" in system
    assert "data_models entry before writing that entity" in system and "repository_files.path" in system
    plain = hydrate_messages(registry.get("Coder"), {"run_id": "r", "artifacts": {}})[0]["content"]
    assert "context_files.global_contract" not in plain


def test_roles_read_context_files_through_read_file_only(tmp_path: Path):
    request = _request()
    externalize_request(request, tmp_path, "reviewer")
    tools = WorkspaceTools(tmp_path, SimpleNamespace(), requirement="task")
    assert tools.read_file(request["repository_files"]["path"])["content"].startswith("app.py")
    assert not [entry for entry in tools.list_files()["files"] if entry["path"].startswith(".raac")]
    assert tools.search_repo("tests/test_app.py")["matches"] == []
    assert json.dumps(request).count("AC1 works") == 1
