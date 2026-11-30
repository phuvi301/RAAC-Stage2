"""Prompt Micro dạng markdown cô đọng: hợp đồng đủ cột DM/API/CON, bỏ `reason`, lọc security, không Profile/PATH."""

from raac.collaboration.levels.l3_collaboration.chain_handoff import extract_immutable_contract
from raac.orchestration.context import build_micro_prompt, needs_security_architecture
from raac.orchestration.controller import ControllerRules, decide

TASKS = {
    "global_tech_stack": {
        "language": {"name": "Java", "version_constraint": "21", "reason": "LÝ-DO-DÀI không cần cho code"},
        "libraries": [{"name": "Spring Web", "version_constraint": "3.5.x", "reason": "LÝ-DO-DÀI"}],
    },
    "global_runtime_contract": {"runtime_versions": {"Maven": ">=3.9"}, "test_command": "mvn -B test"},
}


def task(kind="bootstrap", nfrs=(), apis=()):
    return {
        "id": "T1", "title": "Khung", "kind": kind, "goal": "Dựng khung", "depends_on": [],
        "target_paths": ["server/"], "verification_scope": "mvn test chạy được",
        "context_slice": {
            "data_models": [{"id": "DM-1", "name": "User", "module_id": "MOD-1", "description": "bảng users",
                             "fields": [{"name": "email", "field_type": "VARCHAR(254)", "constraints": "unique | lower"},
                                        {"name": "display_name", "field_type": "VARCHAR(50)", "constraints": "1-50"}],
                             "relations": ["1-n Membership"]}],
            "global_constraints": [{"id": "CON-8", "category": "data", "rule": "Không sửa migration đã có"}],
            "api_contracts": list(apis), "non_functional_requirements": list(nfrs),
            "security_architecture": {"auth_strategy": "Session JDBC + CSRF"},
            "files": [{"path": "server/pom.xml", "purpose": "POM", "module_id": "MOD-1", "kind": "config"}],
        },
    }


def prompt(t):
    return build_micro_prompt(t, TASKS, repo_snapshot={"file_count": 0, "tree": []}, dependency_handoffs=[],
                              decision=decide([3, 2, 2, 4], ControllerRules()),
                              profile_entry={"summary": "PROFILE-SUMMARY"})


def test_contract_is_markdown_with_every_column_and_no_reason():
    text = prompt(task())
    contract = extract_immutable_contract(text)
    assert contract and contract.startswith("## Hợp đồng toàn cục (IMMUTABLE")
    assert "| email | VARCHAR(254) | unique \\| lower |" in contract and "| display_name | VARCHAR(50) | 1-50 |" in contract
    assert "relations: 1-n Membership" in contract and "CON-8" in contract and "`server/pom.xml`" in contract
    assert "- language: Java (21)" in contract and "Spring Web (3.5.x)" in contract and "LÝ-DO-DÀI" not in text
    assert "```json" not in text and "PROFILE-SUMMARY" not in text and "Profile" not in text


def test_security_architecture_only_for_security_nfr_or_auth_api():
    assert "Session JDBC + CSRF" not in prompt(task())  # bootstrap không có NFR bảo mật hay API auth
    with_nfr = task("feature", nfrs=[{"id": "NFR-2", "category": "security", "requirement": "kiểm quyền"}])
    with_api = task("feature", apis=[{"id": "API-1", "signature": "POST /api/v1/auth/login"}])
    assert needs_security_architecture(with_nfr) and "Session JDBC + CSRF" in prompt(with_nfr)
    assert needs_security_architecture(with_api) and "Session JDBC + CSRF" in prompt(with_api)
