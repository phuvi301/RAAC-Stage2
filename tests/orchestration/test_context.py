from pathlib import Path

from raac.orchestration.context import (
    build_micro_prompt,
    extract_handoff,
    snapshot_repo,
)
from raac.orchestration.controller import ControllerRules, decide
from raac.orchestration.store import HandoffNote


def test_snapshot_repo_handles_empty_greenfield_workspace(tmp_path: Path):
    snap = snapshot_repo(tmp_path, ["src/app.py", "tests/"])
    assert snap["file_count"] == 0
    assert snap["truncated"] is False
    assert snap["tree"] == []
    assert snap["existing_target_files"] == []
    assert snap["missing_target_paths"] == ["src/app.py", "tests/"]


def test_snapshot_repo_excludes_raac_secrets_and_ignored_dirs(tmp_path: Path):
    for rel in (
        "src/app.py",
        "src/auth/service.py",
        ".raac/pre_executor/tasks.json",
        ".env",
        ".env.local",
        "keys/server.key",
        "certs/ca.pem",
        "id_rsa",
        ".git/config",
        ".venv/bin/python",
        "node_modules/pkg/index.js",
        "__pycache__/app.cpython-312.pyc",
    ):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf-8")

    snap = snapshot_repo(tmp_path, ["src/auth", "src/missing.py"])
    assert snap["tree"] == ["src/app.py", "src/auth/service.py"]
    assert snap["existing_target_files"] == ["src/auth/service.py"]
    assert snap["missing_target_paths"] == ["src/missing.py"]
    for forbidden in (".raac", ".env", "server.key", "ca.pem", "id_rsa", ".git", ".venv", "node_modules", "__pycache__"):
        assert all(forbidden not in path for path in snap["tree"])


def test_snapshot_repo_truncates_deterministically(tmp_path: Path):
    for idx in range(10):
        (tmp_path / f"f{idx:02d}.py").write_text("x", encoding="utf-8")
    snap = snapshot_repo(tmp_path, ["."], max_tree_entries=4)
    assert snap["file_count"] == 10
    assert snap["truncated"] is True
    assert snap["tree"] == ["f00.py", "f01.py", "f02.py", "f03.py"]


def test_build_micro_prompt_includes_immutable_contract_slice_snapshot_and_handoffs():
    tasks_data = {
        "global_tech_stack": {"language": {"name": "Python", "version": "3.11"}},
        "global_runtime_contract": {"test_framework": "pytest", "test_command": "pytest -q"},
    }
    task = {
        "id": "T2", "title": "User login", "kind": "feature", "goal": "Implement POST /login",
        "depends_on": ["T1"], "target_paths": ["src/auth/"], "verification_scope": "Unit + auth tests",
        "integration_notes": "Use DB pool from T1",
        "context_slice": {
            "features": [{"id": "F-1", "name": "Auth"}],
            "functional_requirements": [{"id": "FR-1", "description": "Login", "acceptance_criteria": []}],
            "business_rules": [], "edge_cases": [], "non_functional_requirements": [],
            "modules": [{"id": "MOD-1", "name": "auth"}],
            "api_contracts": [{"id": "API-1", "signature": "POST /api/login"}],
            "data_models": [{"id": "DM-1", "name": "User"}],
            "global_constraints": [{"id": "CON-1", "category": "security", "rule": "Hash with argon2"}],
            "security_architecture": {"auth_strategy": "JWT"},
            "external_integrations": [], "relevant_assumptions": [], "relevant_open_questions": [],
        },
    }
    handoff = HandoffNote(
        task_id="T1", title="Bootstrap", level="L1", mas_run_id="chain-1",
        changed_files=["src/db.py"], diff_stat="1 file changed", verdict="PASS",
        gate_summary="pytest passed", created_at="2026-11-28T00:00:00+00:00",
    )
    decision = decide([2, 2, 4, 2], ControllerRules())
    prompt = build_micro_prompt(
        task, tasks_data,
        repo_snapshot={"file_count": 1, "truncated": False, "tree": ["src/db.py"],
                       "existing_target_files": [], "missing_target_paths": ["src/auth/"]},
        dependency_handoffs=[handoff], decision=decision,
        profile_entry={"profile": [2, 2, 4, 2], "summary": "Security-sensitive login"},
    )
    assert "T2" in prompt and "POST /api/login" in prompt and "CON-1" in prompt
    assert "IMMUTABLE" in prompt.upper() or "READ-ONLY" in prompt.upper()
    assert "src/db.py" in prompt and "T1" in prompt
    assert "JWT" in prompt
    assert len(prompt.encode("utf-8")) < 4 * 1024 * 1024


def test_extract_handoff_parses_unified_diff_files():
    diff = (
        "diff --git a/src/auth.py b/src/auth.py\n"
        "--- a/src/auth.py\n"
        "+++ b/src/auth.py\n"
        "@@ -1 +1,2 @@\n"
        "+def login(): pass\n"
        "--- /dev/null\n"
        "+++ b/tests/test_auth.py\n"
        "@@ -0,0 +1 @@\n"
        "+def test_login(): assert True\n"
    )
    decision = decide([2, 2, 2, 1], ControllerRules())
    note = extract_handoff(
        {"id": "T2", "title": "User login"},
        {"run_id": "chain-abc", "verdict": "PASS", "diff": diff},
        decision,
        {"passed": True, "summary": "pytest passed (exit 0)"},
    )
    assert note.task_id == "T2" and note.level == "L2" and note.mas_run_id == "chain-abc"
    assert note.changed_files == ["src/auth.py", "tests/test_auth.py"]
    assert "2 file" in note.diff_stat
