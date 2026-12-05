from pathlib import Path

from raac.orchestration.context import (
    build_micro_prompt,
    extract_handoff,
    snapshot_repo,
    workspace_digests,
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
        ".env.example",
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

    snap = snapshot_repo(tmp_path, ["src/auth", ".env.example", "src/missing.py"])
    assert snap["tree"] == [".env.example", "src/app.py", "src/auth/service.py"]
    assert snap["existing_target_files"] == ["src/auth/service.py", ".env.example"]
    assert snap["missing_target_paths"] == ["src/missing.py"]
    for forbidden in (".raac", ".env.local", "server.key", "ca.pem", "id_rsa", ".git", ".venv", "node_modules", "__pycache__"):
        assert all(forbidden not in path for path in snap["tree"])
    assert ".env" not in snap["tree"]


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
            "external_integration_specs": [{
                "integration_id": "INT-1", "module_id": "MOD-1", "provider": "Twilio Programmable SMS",
                "protocol_or_sdk": "HTTPS REST API", "auth_method": "HTTP Basic Auth",
                "request_response_contract": "POST /Messages.json -> 201",
                "error_handling": "Timeout 5s", "env_vars": ["TWILIO_ACCOUNT_SID"],
                "test_strategy": "Mock HTTP server",
            }],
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
    assert "Twilio Programmable SMS" in prompt and "external_integration_specs" in prompt
    assert "src/db.py" in prompt and "T1" in prompt
    assert "JWT" in prompt
    assert len(prompt.encode("utf-8")) < 4 * 1024 * 1024
    assert "other entries are context" in prompt and "describe the final project" in prompt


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
    assert note.out_of_scope_files == []  # không có target_paths thì không phán xét
    scoped = extract_handoff({"id": "T2", "title": "User login", "target_paths": ["src/"]},
                             {"run_id": "chain-abc", "diff": diff}, decision, {"summary": ""})
    assert scoped.out_of_scope_files == ["tests/test_auth.py"]


def test_extract_handoff_captures_deleted_files_non_coder_changes_and_concise_notes(tmp_path: Path):
    for rel, body in (
        ("src/keep.py", "keep"),
        ("src/old.py", "old"),
        (".raac/orchestration/state.json", "{}"),
        (".env", "SECRET=1"),
    ):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")

    before = workspace_digests(tmp_path)
    assert set(before) == {"src/keep.py", "src/old.py"}

    (tmp_path / "src/old.py").unlink()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/generated_test.py").write_text("assert True\n", encoding="utf-8")
    after = workspace_digests(tmp_path)

    diff = (
        "--- a/old.py\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-old\n"
        "--- /dev/null\n"
        "+++ b/src/app.py\n"
        "@@ -0,0 +1 @@\n"
        "+x = 1\n"
    )
    decision = decide([1, 1, 1, 1], ControllerRules())
    note = extract_handoff(
        {"id": "T1", "title": "Cleanup"},
        {"run_id": "chain-1", "verdict": "PASS", "diff": diff, "coder_summary": "S" * 350, "stop_reason": "ignored"},
        decision,
        {"passed": True, "summary": "pytest passed"},
        before_digests=before,
        after_digests=after,
    )
    assert note.changed_files == ["src/app.py", "tests/generated_test.py"]
    assert note.deleted_files == ["old.py", "src/old.py"]
    assert "2 file(s) changed" in note.diff_stat and "2 deleted" in note.diff_stat
    assert len(note.notes) <= 300 and "S" * 100 in note.notes


def test_macro_acceptance_criteria_keep_macro_ids_and_only_the_task_criteria():
    from raac.orchestration.context import macro_acceptance_criteria

    task = {"context_slice": {"functional_requirements": [
        {"id": "FR-5", "description": "Hiển thị trạng thái.", "acceptance_criteria": [
            {"id": "FR-5.AC1", "given": "work 20/25", "when": "xem", "then": "thấy 20:00"}]}]}}
    assert macro_acceptance_criteria(task) == [
        {"id": "FR-5.AC1", "description": "Hiển thị trạng thái. Cho work 20/25, khi xem, thì thấy 20:00"}]
    assert macro_acceptance_criteria({}) == []


def test_prerequisite_retry_check_belongs_to_the_blocked_task():
    from raac.orchestration.context import macro_acceptance_criteria

    local = "Open each guest path directly. Run the frontend tests."
    retry = "On retry of the operations task, verify both decoded QR paths."
    parent = {"id": "T5", "context_slice": {"functional_requirements": [{
        "description": "Issue QR", "acceptance_criteria": [{"id": "FR-1.AC1"}],
    }]}}
    for fields in ({"verification_scope": f"{local} {retry}"},
                   {"verification_scope": local, "retry_verification": retry}):
        child = {"id": "T12", "prerequisite_for": "T5", **fields}
        data = {"tasks": [child, parent]}
        assert macro_acceptance_criteria(child, data) == [{"id": "AC-LOCAL", "description": local}]
        checks = macro_acceptance_criteria(parent, data)
        assert [item["id"] for item in checks] == ["FR-1.AC1", "AC-RETRY-T12"]
        assert checks[1]["description"] == retry
        args = dict(repo_snapshot={}, dependency_handoffs=[], decision=decide([2, 2, 4, 2], ControllerRules()))
        assert retry not in build_micro_prompt(child, data, **args)
        assert retry in build_micro_prompt(parent, data, **args)


def test_build_micro_prompt_scopes_multi_package_test_command_when_other_package_uncreated(tmp_path):
    from raac.orchestration.context import build_micro_prompt
    from raac.orchestration.gate import describe_task_test_command

    (tmp_path / "backend").mkdir()
    cmd = "mvn -B -f backend/pom.xml test && npm --prefix frontend test"
    tasks_data = {
        "global_tech_stack": {"language": {"name": "Java + JS"}},
        "global_runtime_contract": {"test_command": cmd},
    }
    toolchain = {"selected": {}, "missing": [], "mismatched": [], "commands": {"test_command": cmd}}
    decision = decide([2, 2, 2, 2], ControllerRules(), force_level="L3")

    # Backend-only task before frontend/ exists -> only backend test step is effective
    eff, skipped = describe_task_test_command(cmd, workspace=tmp_path, target_paths=["backend/src/main/java/App.java"])
    assert eff == "mvn -B -f backend/pom.xml test"
    assert skipped == ["frontend"]

    backend_task = {
        "id": "T2", "title": "Backend OTP", "kind": "feature", "goal": "OTP",
        "depends_on": ["T1"], "target_paths": ["backend/src/main/java/App.java"],
        "verification_scope": "Maven test", "context_slice": {},
    }
    prompt_be = build_micro_prompt(
        backend_task, tasks_data,
        repo_snapshot={"file_count": 1, "truncated": False, "tree": ["backend/pom.xml"],
                       "existing_target_files": [], "missing_target_paths": []},
        dependency_handoffs=[], decision=decision, toolchain=toolchain, workspace=tmp_path,
    )
    assert "Lệnh test hiệu lực cho task này: `mvn -B -f backend/pom.xml test`" in prompt_be
    assert "gói `frontend` chưa tồn tại" in prompt_be
    assert "không thay bằng lệnh chỉ chạy một phần dự án" not in prompt_be
    assert "automatically skip that uncreated package" in prompt_be

    # Frontend task targeting frontend/ -> full test command is required
    eff_fe, skipped_fe = describe_task_test_command(cmd, workspace=tmp_path, target_paths=["frontend/package.json"])
    assert eff_fe == cmd and skipped_fe == []

    frontend_task = {
        "id": "T5", "title": "Frontend UI", "kind": "feature", "goal": "UI",
        "depends_on": ["T1"], "target_paths": ["frontend/package.json"],
        "verification_scope": "Vitest + Maven", "context_slice": {},
    }
    prompt_fe = build_micro_prompt(
        frontend_task, tasks_data,
        repo_snapshot={"file_count": 1, "truncated": False, "tree": ["backend/pom.xml"],
                       "existing_target_files": [], "missing_target_paths": []},
        dependency_handoffs=[], decision=decision, toolchain=toolchain, workspace=tmp_path,
    )
    assert f"Lệnh test theo hợp đồng: `{cmd}`" in prompt_fe
    # Immutable Global Contract prefix remains identical across tasks for KV-cache
    assert prompt_be.split("# Task ", 1)[0] == prompt_fe.split("# Task ", 1)[0]
