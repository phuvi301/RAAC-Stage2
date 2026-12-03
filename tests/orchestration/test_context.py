from pathlib import Path

from raac.orchestration.context import (
    build_micro_prompt,
    build_micro_task_artifact,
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


def test_build_micro_task_artifact_flattens_acs_strips_noise_and_hides_secrets():
    tasks_data = {
        "global_tech_stack": {"language": {"name": "Python", "version": "3.11"}},
        "global_runtime_contract": {"test_framework": "pytest", "test_command": "pytest -q"},
    }
    task = {
        "id": "T2",
        "title": "User login",
        "kind": "feature",
        "goal": "Implement POST /login",
        "depends_on": ["T1"],
        "target_paths": ["src/auth/"],
        "verification_scope": "Unit + auth tests",
        "integration_notes": "Use DB pool from T1",
        "profile": [2, 2, 4, 2],
        "rationale": "Should not leak into micro task artifact",
        "context_slice": {
            "features": [{"id": "F-1", "name": "Auth"}],
            "manual_checks": [{"id": "MC-1", "description": "Visual check"}],
            "functional_requirements": [
                {
                    "id": "FR-1",
                    "description": "Login",
                    "priority": "high",
                    "source": {"ref": "request", "quote": "raw quote"},
                    "acceptance_criteria": [
                        {"id": "FR-1.AC1", "given": "valid user", "when": "POST /login", "then": "200 token"}
                    ],
                }
            ],
            "non_functional_requirements": [
                {
                    "id": "NFR-1",
                    "category": "security",
                    "requirement": "Hash passwords",
                    "metric": "argon2id",
                    "source": {"ref": "request", "quote": "secure"},
                }
            ],
            "external_integrations": [
                {
                    "id": "INT-1",
                    "name": "SMTP",
                    "purpose": "Send alerts",
                    "failure_behavior": "log and continue",
                    "source": {"ref": "request", "quote": "email"},
                }
            ],
            "modules": [{"id": "MOD-1", "name": "auth"}],
            "files": [{"path": "src/auth/service.py", "purpose": "login"}],
            "api_contracts": [{"id": "API-1", "signature": "POST /api/login"}],
            "data_models": [{"id": "DM-1", "name": "User"}],
            "global_constraints": [
                {"id": "CON-1", "category": "security", "rule": "Hash with argon2", "source": {"ref": "Q1", "quote": "argon2"}}
            ],
            "security_architecture": {"auth_strategy": "JWT"},
            "relevant_assumptions": [{"text": "Email is lowercase"}],
            "relevant_open_questions": [{"id": "OQ-1", "text": "Token TTL?"}],
        },
    }
    handoff = HandoffNote(
        task_id="T1", title="Bootstrap", level="L1", mas_run_id="chain-1",
        changed_files=["src/db.py"], diff_stat="1 file changed", verdict="PASS",
        gate_summary="pytest passed", created_at="2026-11-28T00:00:00+00:00",
    )
    toolchain = {
        "selected": {"python": {"version": "3.11.8", "home": "/usr/local/python311"}},
        "missing": [{"tool": "node", "required": ">=18"}],
        "commands": {"test_command": "pytest -q"},
        "env": {"PYTHONHOME": "/usr/local/python311"},
        "path_prepend": ["/usr/local/python311/bin"],
    }
    env_check = {
        "required": ["JWT_SECRET", "DB_PASS"],
        "provided": {"JWT_SECRET": "super-secret-value-never-leak"},
    }
    artifact = build_micro_task_artifact(
        task,
        tasks_data,
        repo_snapshot={
            "file_count": 2,
            "truncated": False,
            "tree": ["src/db.py", "README.md"],
            "existing_target_files": ["src/auth/__init__.py"],
            "missing_target_paths": ["src/auth/login.py"],
        },
        dependency_handoffs=[handoff],
        toolchain=toolchain,
        env_check=env_check,
    )
    assert artifact["id"] == "T2"
    assert artifact["acceptance_criteria"] == [
        {"id": "FR-1.AC1", "fr_id": "FR-1", "given": "valid user", "when": "POST /login", "then": "200 token"}
    ]
    assert artifact["functional_requirements"] == [{"id": "FR-1", "description": "Login", "priority": "high"}]
    assert artifact["non_functional_requirements"] == [
        {"id": "NFR-1", "category": "security", "requirement": "Hash passwords", "metric": "argon2id"}
    ]
    assert artifact["external_integrations"] == [
        {"id": "INT-1", "name": "SMTP", "purpose": "Send alerts", "failure_behavior": "log and continue"}
    ]
    assert artifact["global_contract"] == {
        "tech_stack": tasks_data["global_tech_stack"],
        "runtime_contract": tasks_data["global_runtime_contract"],
        "constraints": [{"id": "CON-1", "category": "security", "rule": "Hash with argon2"}],
        "api_contracts": [{"id": "API-1", "signature": "POST /api/login"}],
        "data_models": [{"id": "DM-1", "name": "User"}],
        "modules": [{"id": "MOD-1", "name": "auth"}],
        "files": [{"path": "src/auth/service.py", "purpose": "login"}],
        "security_architecture": {"auth_strategy": "JWT"},
    }
    assert artifact["toolchain"]["selected"] == {"python": {"version": "3.11.8", "bin": "/usr/local/python311"}}
    assert artifact["toolchain"]["missing"] == [{"tool": "node", "required": ">=18"}]
    assert artifact["toolchain"]["test_command"] == "pytest -q"
    assert "configure_env" not in artifact["toolchain"]
    assert artifact["toolchain"]["required_env_vars"] == {"JWT_SECRET": "present", "DB_PASS": "missing"}
    assert artifact["assumptions"] == [{"text": "Email is lowercase"}]
    assert artifact["open_questions"] == [{"id": "OQ-1", "text": "Token TTL?"}]
    assert artifact["existing_target_files"] == ["src/auth/__init__.py"]
    assert artifact["missing_target_paths"] == ["src/auth/login.py"]
    assert artifact["dependency_handoffs"][0]["task_id"] == "T1"

    import json as _json
    serialized = _json.dumps(artifact)
    assert "super-secret-value-never-leak" not in serialized
    assert "raw quote" not in serialized
    assert "README.md" not in serialized
    assert "Visual check" not in serialized
    for forbidden_key in ("tree", "manual_checks", "features", "source", "profile", "rationale"):
        assert f'"{forbidden_key}":' not in serialized
