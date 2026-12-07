"""Hàm dùng chung cho test pre_executor."""

from copy import deepcopy

from raac.pre_executor.contracts import COVERAGE_CATEGORIES


def with_coverage(output):
    """Câu trả lời giả của Clarifier chưa có độ phủ thì điền độ phủ hợp lệ: nhóm được hỏi là partial, còn lại clear.
    Test về luật độ phủ tự ghi `coverage` nên không bị đụng tới."""
    if not isinstance(output, dict) or "complete" not in output or "coverage" in output:
        return output
    output = deepcopy(output)
    for question in output["questions"]:
        question.setdefault("category", "functional_scope")
    asked = {question["category"] for question in output["questions"]}
    output["coverage"] = [{"category": name, "status": "partial" if name in asked else "clear", "note": ""}
                          for name in COVERAGE_CATEGORIES]
    return output


# ---------------------------------------------------------------- SA / PM: đặc tả BA + kiến trúc mẫu đã duyệt

REQUEST = "Làm website bán quần áo: giỏ hàng, đặt hàng COD, admin quản lý đơn"


def _ac(frid, number, verification="automated"):
    return {"id": f"{frid}.AC{number}", "given": f"bối cảnh {frid}.AC{number}", "when": "thao tác",
            "then": f"kết quả {frid}.AC{number}", "verification": verification}


BA_SPEC = {
    "overview": {"summary": "Website bán quần áo", "product_goal": "Bán online", "target_users": ["khách lẻ"],
                 "platforms": ["web"], "scope": "giỏ hàng và đặt hàng COD"},
    "features": [
        {"id": "F-1", "name": "Giỏ hàng", "description": "thêm, sửa, xoá", "priority": "high",
         "why_priority": "khách cần chọn món trước khi đặt", "independent_test": "thêm và xoá món trong giỏ",
         "sources": ["request"]},
        {"id": "F-2", "name": "Đặt hàng", "description": "đặt và thanh toán COD", "priority": "medium",
         "why_priority": "tạo đơn để giao", "independent_test": "đặt một đơn COD thành công",
         "sources": ["request"]},
        {"id": "F-3", "name": "Quản lý đơn", "description": "admin xử lý đơn", "priority": "low",
         "why_priority": "xử lý đơn sau khi khách đặt", "independent_test": "admin đổi trạng thái đơn",
         "sources": ["request"]},
    ],
    "success_criteria": [
        {"id": "SC-1", "outcome": "khách hoàn tất đặt hàng COD nhanh", "metric": "dưới 3 phút mỗi đơn"},
    ],
    "key_entities": [
        {"id": "ENT-1", "name": "Order", "description": "đơn đặt hàng COD",
         "attributes": ["id", "status", "total"], "relations": ["chứa nhiều mặt hàng"]},
    ],
    "functional_requirements": [
        {"id": "FR-1", "feature_id": "F-1", "description": "thêm món", "priority": "high",
         "acceptance_criteria": [_ac("FR-1", 1), _ac("FR-1", 2)]},
        {"id": "FR-2", "feature_id": "F-1", "description": "xoá món", "priority": "high",
         "acceptance_criteria": [_ac("FR-2", 1), _ac("FR-2", 2, "manual")]},
        {"id": "FR-3", "feature_id": "F-2", "description": "đặt hàng", "priority": "medium",
         "acceptance_criteria": [_ac("FR-3", 1)]},
        {"id": "FR-4", "feature_id": "F-3", "description": "đổi trạng thái đơn", "priority": "low",
         "acceptance_criteria": [_ac("FR-4", 1)]},
    ],
    "non_functional_requirements": [
        {"id": "NFR-1", "category": "performance_efficiency", "requirement": "nhanh", "metric": "p95 < 2 s",
         "feature_ids": []},
        {"id": "NFR-2", "category": "security", "requirement": "chỉ admin xử lý đơn", "metric": "100% route admin",
         "feature_ids": ["F-3"]},
    ],
    "external_integrations": [{"id": "INT-1", "name": "Dịch vụ giao hàng", "purpose": "tính phí ship",
                               "failure_behavior": "dùng phí cố định", "feature_ids": ["F-2"]}],
    "user_flows": [
        {"id": "UF-1", "name": "Mua hàng", "actor": "khách lẻ", "feature_ids": ["F-1", "F-2"],
         "steps": ["thêm món vào giỏ", "xác nhận đặt hàng COD"]},
    ],
    "constraints": ["chỉ hỗ trợ COD ở bản đầu"],
    "out_of_scope": ["app mobile"],
    "open_questions": [{"id": "OQ-1", "text": "admin có cần xuất báo cáo?", "feature_ids": ["F-3"]},
                       {"id": "OQ-2", "text": "có voucher?", "feature_ids": []}],
}


def sa_output(**changes):
    data = {
        "summary": "Web app Python một khối",
        "tech_stack": {"language": {"name": "Python", "version_constraint": ">=3.11", "reason": "đội quen"},
                       "backend_framework": {"name": "FastAPI", "version_constraint": "", "reason": "nhẹ"},
                       "frontend_framework": None, "database": {"name": "SQLite", "reason": "đủ cho bản đầu"},
                       "libraries": [{"name": "pydantic", "reason": "kiểm dữ liệu"}]},
        "files": [{"path": "pyproject.toml", "purpose": "cấu hình dự án", "kind": "config"},
                  {"path": "src/shop/core/db.py", "purpose": "kết nối SQLite", "module_id": "MOD-1"},
                  {"path": "src/shop/cart/api.py", "purpose": "API giỏ hàng", "module_id": "MOD-2"},
                  {"path": "src/shop/orders/service.py", "purpose": "đặt hàng", "module_id": "MOD-3"},
                  {"path": "tests/test_cart.py", "purpose": "test giỏ hàng", "module_id": "MOD-2", "kind": "test"}],
        "modules": [
            {"id": "MOD-1", "name": "core", "path": "src/shop/core", "responsibility": "cấu hình, db"},
            {"id": "MOD-2", "name": "cart", "path": "src/shop/cart", "responsibility": "giỏ hàng",
             "feature_ids": ["F-1"], "depends_on": ["MOD-1"]},
            {"id": "MOD-3", "name": "orders", "path": "src/shop/orders", "responsibility": "đơn hàng",
             "feature_ids": ["F-2", "F-3"], "depends_on": ["MOD-1", "MOD-2"]},
        ],
        "data_models": [{"id": "DM-1", "name": "Order", "module_id": "MOD-3", "description": "đơn",
                         "fields": [{"name": "id", "field_type": "int", "constraints": "primary key"}]}],
        "api_contracts": [{"id": "API-1", "module_id": "MOD-2", "kind": "http", "signature": "POST /cart/items",
                           "purpose": "thêm món", "fr_ids": ["FR-1"]},
                          {"id": "API-2", "module_id": "MOD-3", "kind": "http", "signature": "POST /orders",
                           "purpose": "đặt hàng", "fr_ids": ["FR-3"]}],
        "external_integrations": [{
            "integration_id": "INT-1",
            "module_id": "MOD-3",
            "provider": "Giao Hàng Nhanh (GHN) Shipping API",
            "protocol_or_sdk": "HTTPS REST API v2 qua httpx",
            "auth_method": "Header Token (GHN_API_TOKEN) và ShopId (GHN_SHOP_ID)",
            "request_response_contract": "POST /shiip/public-api/v2/shipping-order/fee (JSON to_district_id, weight) -> HTTP 200 code=200 trả data.total",
            "error_handling": "Timeout 3 s; lỗi 4xx/5xx/mạng hoặc thiếu cấu hình thì rơi về phí ship cố định theo BA",
            "env_vars": ["GHN_API_TOKEN", "GHN_SHOP_ID"],
            "test_strategy": "Dùng httpx.MockTransport cho adapter GHN và fake shipping client trong unit test đơn hàng",
        }],
        "security_architecture": {"auth_strategy": "session cookie cho admin", "authorization_model": "role admin",
                                  "nfr_ids": ["NFR-2"]},
        "runtime_contract": {"runtime_versions": {"python": ">=3.11"}, "package_manager": "pip",
                             "install_command": "pip install -e .[dev]", "test_framework": "pytest",
                             "test_command": "python -m pytest -q",
                             "env_vars": {"SHOP_DB": "đường dẫn file SQLite",
                                          "GHN_API_TOKEN": "Token API của Giao Hàng Nhanh (không ghi giá trị thật)",
                                          "GHN_SHOP_ID": "Mã cửa hàng trên GHN"}},
        "global_constraints": [{"id": "CON-1", "category": "architecture", "rule": "module chỉ gọi nhau qua API công khai",
                                "basis": "ADR-1"},
                               {"id": "CON-2", "category": "security", "rule": "route admin phải kiểm quyền",
                                "basis": "NFR-2"},
                               {"id": "CON-3", "category": "testing", "rule": "test không gọi mạng", "basis": "ADR-1"}],
        "decisions": [{"id": "ADR-1", "topic": "Kiểu kiến trúc", "decision": "modular monolith",
                       "rationale": "đơn giản"}],
        "open_assumptions": ["chưa chốt cổng thanh toán online"],
    }
    data.update(changes)
    return data


def task(tid, kind="feature", deps=(), **fields):
    data = {"id": tid, "title": f"Task {tid}", "kind": kind, "goal": f"mục tiêu {tid}", "depends_on": list(deps),
            "module_ids": ["MOD-1"], "target_paths": ["src/shop"], "verification_scope": "pytest cho task"}
    data.update(fields)
    return data


def pm_tasks():
    return [
        task("T1", "bootstrap", module_ids=["MOD-1"], target_paths=["src/shop/core", "tests"], constraint_ids=["CON-3"],
             env_examples={"SHOP_DB": ".env.example"}),
        task("T2", deps=["T1"], acceptance_criteria_ids=["FR-1.AC1", "FR-1.AC2", "FR-2.AC1"],
             module_ids=["MOD-2"], api_contract_ids=["API-1"], target_paths=["src/shop/cart"],
             open_assumptions=["giới hạn 10 món áp dụng mỗi giỏ"]),
        task("T3", deps=["T2"], acceptance_criteria_ids=["FR-3.AC1"],
             nfr_ids=["NFR-1"], module_ids=["MOD-3"], api_contract_ids=["API-2"], data_model_ids=["DM-1"],
             target_paths=["src/shop/orders"], env_examples={"GHN_API_TOKEN": ".env.example", "GHN_SHOP_ID": ".env.example"}),
        task("T4", deps=["T3"], acceptance_criteria_ids=["FR-4.AC1"],
             nfr_ids=["NFR-2"], module_ids=["MOD-3"], constraint_ids=["CON-2"], target_paths=["src/shop/orders"]),
    ]


def pm_output(tasks=None, **changes):
    data = {"summary": "Bốn task theo lát cắt dọc", "tasks": tasks if tasks is not None else pm_tasks(),
            "open_questions": []}
    data.update(changes)
    return data


def approve_ba_spec(artifacts, data=None):
    """Ghi thẳng các file đã duyệt của clarify + business_analyst rồi approve gate (không chạy agent)."""
    import hashlib
    from datetime import UTC, datetime

    artifacts.save_request(REQUEST)
    artifacts.write_text("answers.md", "# Làm rõ yêu cầu\n")
    artifacts.write_json("clarification.json", [])
    artifacts.write_json("ba_spec.json", data or BA_SPEC)
    approvals = {}
    for flow, filename in (("clarify", "answers.md"), ("business_analyst", "ba_spec.json")):
        approvals[flow] = {"sha256": hashlib.sha256(artifacts.path(filename).read_bytes()).hexdigest(),
                           "approved_at": datetime.now(UTC).isoformat(timespec="seconds")}
    artifacts.write_json("approvals.json", approvals)
    return artifacts
