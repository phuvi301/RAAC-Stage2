import json
from pathlib import Path

from raac.orchestration.context import (
    build_micro_prompt,
    build_micro_task_artifact,
    extract_handoff,
    schema_migrations,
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
    assert "planned values, not contract rules" in prompt and "next_free_version" in prompt
    assert "finish every change that does not depend on it" in prompt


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
    # FR-1 is restated by its acceptance criteria, so it is not repeated as prose.
    assert "functional_requirements" not in artifact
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
    assert "test_command" not in artifact["toolchain"]
    assert "configure_env" not in artifact["toolchain"]
    assert artifact["toolchain"]["missing_env_vars"] == ["DB_PASS"]
    assert artifact["assumptions"] == [{"text": "Email is lowercase"}]
    assert "open_questions" not in artifact
    assert artifact["existing_target_files"] == ["src/auth/__init__.py"]
    assert artifact["missing_target_paths"] == ["src/auth/login.py"]
    assert artifact["dependency_handoffs"][0]["task_id"] == "T1"
    assert set(artifact["dependency_handoffs"][0]) <= {"task_id", "title", "verdict", "changed_files", "deleted_files"}

    import json as _json
    serialized = _json.dumps(artifact)
    assert "super-secret-value-never-leak" not in serialized
    assert "raw quote" not in serialized
    assert "README.md" not in serialized
    assert "Visual check" not in serialized
    for forbidden_key in ("tree", "manual_checks", "features", "source", "profile", "rationale"):
        assert f'"{forbidden_key}":' not in serialized


def test_task_artifact_includes_setup_and_retry_acs_matching_ac_catalog():
    from raac.collaboration.handoff import prepare_role_request
    from raac.common.agent_contracts import derive_ac_catalog
    from raac.orchestration.context import macro_acceptance_criteria

    tasks_data = {"tasks": []}
    task = {
        "id": "T2",
        "title": "UI & README",
        "kind": "feature",
        "goal": "Build UI",
        "depends_on": ["T1"],
        "target_paths": ["index.html", "README.md"],
        "verification_scope": "Open index.html",
        "startup_guides": {"App": "README.md"},
        "context_slice": {
            "functional_requirements": [{
                "id": "FR-1",
                "description": "Init state",
                "acceptance_criteria": [{"id": "FR-1.AC1", "given": "fresh", "when": "open", "then": "25:00"}],
            }],
        },
    }
    artifact = build_micro_task_artifact(
        task, tasks_data, repo_snapshot={}, dependency_handoffs=[],
    )
    fixed = macro_acceptance_criteria(task, tasks_data)
    catalog = derive_ac_catalog(None, fixed=fixed, task_artifact=artifact)
    assert [ac["id"] for ac in artifact["acceptance_criteria"]] == ["FR-1.AC1", "AC-SETUP-1"]
    assert set(derive_ac_catalog(None, task_artifact=artifact)) == set(catalog)
    assert derive_ac_catalog(None, task_artifact=artifact)["AC-SETUP-1"] == catalog["AC-SETUP-1"]

    # handoff must keep ac_catalog if any ID in ac_catalog is missing from task_artifact
    partial_task = {**artifact, "acceptance_criteria": [artifact["acceptance_criteria"][0]]}
    req = prepare_role_request(
        {"artifacts": {"task": partial_task, "ac_catalog": catalog}, "incoming_message": {"from": "Analyst"}},
        role="Planner",
    )
    assert req["artifacts"]["ac_catalog"] == catalog


def test_setup_checks_group_multiple_env_vars_by_example_file():
    from raac.orchestration.context import macro_acceptance_criteria

    task = {
        "id": "T1",
        "title": "Backend setup",
        "env_examples": {
            "DB_HOST": ".env.example",
            "DB_PORT": ".env.example",
            "DB_PASS": ".env.example",
            "FRONTEND_API": "frontend/.env.example",
        },
        "startup_guides": {"Backend": "README.md"},
        "context_slice": {},
    }
    acs = macro_acceptance_criteria(task, {"tasks": [task]})
    assert [ac["id"] for ac in acs] == ["AC-SETUP-1", "AC-SETUP-2", "AC-SETUP-3"]
    assert "DB_HOST, DB_PORT, DB_PASS" in acs[0]["description"]
    assert ".env.example" in acs[0]["description"]
    assert "FRONTEND_API" in acs[1]["description"]
    assert "frontend/.env.example" in acs[1]["description"]
    assert "README.md" in acs[2]["description"]


def test_snapshot_repo_reports_existing_migrations_and_next_free_version(tmp_path: Path):
    migration_dir = tmp_path / "backend/src/main/resources/db/migration"
    migration_dir.mkdir(parents=True)
    for name in ("V1__common.sql", "V9__video_link_grants.sql", "V10__viewers.sql", "V12__payout.sql", "notes.txt"):
        (migration_dir / name).write_text("-- x\n", encoding="utf-8")
    snap = snapshot_repo(tmp_path, ["backend/"], max_tree_entries=2)
    assert snap["truncated"] is True  # vẫn đọc đủ migration dù cây bị cắt
    assert snap["schema_migrations"] == [{
        "directory": "backend/src/main/resources/db/migration",
        "existing": ["V1__common.sql", "V9__video_link_grants.sql", "V10__viewers.sql", "V12__payout.sql"],
        "next_free_version": "V13",
    }]


def test_schema_migrations_keeps_zero_padding_and_skips_non_migration_dirs():
    paths = ["db/migrations/0001_init.sql", "db/migrations/0002_users.sql", "src/V5__fake.sql", "README.md"]
    assert schema_migrations(paths) == [{
        "directory": "db/migrations",
        "existing": ["0001_init.sql", "0002_users.sql"],
        "next_free_version": "0003",
    }]
    assert schema_migrations(["src/app.py"]) == []


def test_snapshot_without_migrations_has_no_schema_key(tmp_path: Path):
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    assert "schema_migrations" not in snapshot_repo(tmp_path, ["app.py"])


def _contract_task():
    return {"id": "T1", "target_paths": ["backend/auth/"], "context_slice": {
        "files": [{"path": "backend/auth/AuthService.java", "purpose": "login"},
                  {"path": "backend/common/Errors.java", "purpose": "errors"},
                  {"path": "web/src/App.tsx", "purpose": "shell"}],
        "data_models": [{"id": "DM-1", "name": "User"}],
        "global_constraints": [{"id": "CON-1", "category": "security", "rule": "hash passwords"}]}}


def test_whole_contract_goes_to_a_context_file_with_a_section_index(tmp_path: Path):
    note = HandoffNote(task_id="T0", title="Base", level="L3", changed_files=["backend/common/Errors.java"],
                       created_at="2026-12-11T00:00:00Z")
    artifact = build_micro_task_artifact(_contract_task(), {"global_tech_stack": {"language": "java"}},
                                         repo_snapshot={}, dependency_handoffs=[note], context_dir=tmp_path)
    # Nothing of the contract stays inline; the reference says where each section is and what it holds.
    assert "global_contract" not in artifact
    ref = artifact["global_contract_file"]
    assert ref["path"] == ".raac/context/T1/global_contract.json"
    assert list(ref["sections"]["constraints"]["index"]) == ["CON-1"]
    assert list(ref["sections"]["data_models"]["index"]) == ["DM-1 User"]
    # files: only this task's target paths get their own line; the rest stay reachable through the section range.
    assert ref["sections"]["files"]["count"] == 3
    assert list(ref["sections"]["files"]["index"]) == ["backend/auth/AuthService.java"]
    text = (tmp_path / ref["path"]).read_text(encoding="utf-8")
    lines = text.splitlines()
    for section in ("constraints", "data_models", "files"):
        for key, line in ref["sections"][section]["index"].items():
            assert key.split(" ")[0] in lines[line - 1]  # each index entry points at exactly its own line
    full = json.loads(text)
    assert full["tech_stack"] == {"language": "java"} and len(full["files"]) == 3
    lines = text.splitlines()
    start, end = ref["sections"]["files"]["lines"]
    assert lines[start - 1] == '"files":[' and lines[end - 1].startswith("]")
    assert json.loads("[" + "".join(lines[start:end - 1]) + "]")[2]["path"] == "web/src/App.tsx"
    # Deterministic: rebuilding (next round or retry) gives the same bytes and the same reference.
    again = build_micro_task_artifact(_contract_task(), {"global_tech_stack": {"language": "java"}},
                                      repo_snapshot={}, dependency_handoffs=[note], context_dir=tmp_path)
    assert again["global_contract_file"] == ref
    # Without a workspace (previews, tests) the contract stays fully inline.
    plain = build_micro_task_artifact(_contract_task(), {}, repo_snapshot={}, dependency_handoffs=[])
    assert "global_contract_file" not in plain and len(plain["global_contract"]["files"]) == 3


def test_roles_read_the_contract_file_but_never_edit_or_list_it(tmp_path: Path):
    from types import SimpleNamespace

    from raac.harness.layer3_execution.tools.workspace import WorkspaceTools

    artifact = build_micro_task_artifact(_contract_task(), {}, repo_snapshot={}, dependency_handoffs=[],
                                         context_dir=tmp_path)
    ref = artifact["global_contract_file"]
    tools = WorkspaceTools(tmp_path, SimpleNamespace(), requirement="task")
    start, end = ref["sections"]["files"]["lines"]
    part = tools.read_file(ref["path"], start_line=start, end_line=end)
    assert part["path"] == ref["path"] and "web/src/App.tsx" in part["content"]
    assert tools.read_file(ref["path"].replace("/", "\\"))["total_lines"] == ref["lines"]
    for bad in (".raac/context/../orchestration/state.json", ".raac/context/", ".raac/orchestration/state.json"):
        try:
            tools.read_file(bad)
        except (ValueError, OSError):
            continue
        raise AssertionError(bad)
    try:
        tools.edit_file(role="Coder", path=ref["path"], content="{}")
    except ValueError:
        pass
    else:
        raise AssertionError("contract file must be read-only")
    assert not [entry for entry in tools.list_files()["files"] if entry["path"].startswith(".raac")]


def test_task_artifact_keeps_prose_only_for_frs_without_acceptance_criteria():
    task = {"id": "T9", "title": "t", "context_slice": {"functional_requirements": [
        {"id": "FR-1", "description": "covered", "acceptance_criteria": [
            {"id": "FR-1.AC1", "given": "g", "when": "w", "then": "t"}]},
        {"id": "FR-2", "description": "uncovered", "priority": "low"},
    ]}}
    artifact = build_micro_task_artifact(task, {}, repo_snapshot={}, dependency_handoffs=[])
    assert artifact["functional_requirements"] == [{"id": "FR-2", "description": "uncovered", "priority": "low"}]


def test_spec_constraints_reach_every_role():
    from raac.collaboration.handoff import prepare_role_request

    rule = "Row 1 of the fixed map: .B.B.B.B.B.B."
    task = {"id": "T1", "title": "t", "context_slice": {"constraints": [rule]}}
    artifact = build_micro_task_artifact(task, {}, repo_snapshot={}, dependency_handoffs=[])
    for role in ("Analyst", "Planner", "Coder", "Tester", "Reviewer"):
        assert rule in str(prepare_role_request({"artifacts": {"task": artifact}}, role=role)), role
