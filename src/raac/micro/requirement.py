"""Dựng requirement (markdown) cho MAS từ một task trong tasks.json của project_manager.

MAS chỉ nhận một chuỗi requirement. Chuỗi này được ghép bằng code (không qua model) từ task, `context_slice` của nó
(đã cắt sẵn theo id ở flow project_manager), `global_tech_stack`, `global_runtime_contract` và ghi chú bàn giao của
các task phụ thuộc đã chạy xong. Hợp đồng API, data model và ràng buộc toàn cục được ghi rõ là không được tự ý đổi.
"""

import json
import os

TITLE_KEYS = ("signature", "name", "rule", "situation", "requirement", "text", "description", "topic")
SKIP_KEYS = {"id", "feature_ids", "fr_ids", "integration_ids", "entity_ids", "nfr_ids"}


def _value(value) -> str:
    if isinstance(value, list):
        if value and all(isinstance(item, dict) for item in value):
            return "; ".join(", ".join(f"{k}={v}" for k, v in item.items() if v not in ("", None, [])) for item in value)
        return ", ".join(str(item) for item in value)
    if isinstance(value, dict):
        return ", ".join(f"{k}: {_value(v)}" for k, v in value.items() if v not in ("", None, [], {}))
    return str(value)


def _item(item) -> list[str]:
    """Một mục bất kỳ (API, data model, NFR, ...): dòng tiêu đề theo id + các trường còn lại."""
    if not isinstance(item, dict):
        return [f"- {item}"]
    title_key = next((key for key in TITLE_KEYS if item.get(key)), None)
    head = " · ".join(str(part) for part in (item.get("id"), item.get(title_key) if title_key else None) if part)
    lines = [f"- **{head or '(không tên)'}**"]
    for key, value in item.items():
        if key in SKIP_KEYS or key == title_key or value in ("", None, [], {}):
            continue
        lines.append(f"  - {key}: {_value(value)}")
    return lines


def _section(title: str, items) -> list[str]:
    if not items:
        return []
    lines = ["", f"## {title}", ""]
    for item in items:
        lines += _item(item)
    return lines


def _requirements(slice_: dict, wanted: list[str]) -> list[str]:
    """FR kèm AC. context_slice giữ nguyên cả FR; task chỉ phụ trách các AC trong acceptance_criteria_ids, AC còn lại
    thuộc task khác nên chỉ nêu id để agent không làm lấn sang."""
    frs = slice_.get("functional_requirements") or []
    if not frs:
        return []
    wanted_set = set(wanted)
    lines = ["", "## Yêu cầu chức năng và tiêu chí chấp nhận (task này phụ trách)", ""]
    for fr in frs:
        criteria = fr.get("acceptance_criteria", [])
        mine = [ac for ac in criteria if ac["id"] in wanted_set] if wanted_set else criteria
        others = [ac["id"] for ac in criteria if ac not in mine]
        lines.append(f"### {fr['id']}: {fr.get('description', '')}")
        for ac in mine:
            lines.append(f"- **{ac['id']}**: Given {ac['given']}; When {ac['when']}; Then {ac['then']}")
        if others:
            lines.append(f"- Không làm trong task này (thuộc task khác): {', '.join(others)}")
        lines.append("")
    return lines


def _toolchain(resolved: dict) -> list[str]:
    """Môi trường đã dò trên máy (raac.toolchains.resolve): Environment chỉ kiểm lại, không dò hay tải lại."""
    lines = ["", "## Môi trường trên máy này (đã dò sẵn bằng code)", "",
             "Dùng đúng các bản đã cài dưới đây; không tự tìm hay tải bản khác khi đã có bản dùng được. Chỉ kiểm "
             "phiên bản (một lần run_commands), KHÔNG chạy bộ test hay build đầy đủ: việc đó của Tester và bước kiểm "
             "cuối. Đặt biến môi trường chỉ qua tham số `env`, không dùng `cmd /c set ...` hay `set \"PATH=...\"`."]
    for tool, item in (resolved.get("selected") or {}).items():
        state = {True: "khớp", False: "LỆCH", None: "chưa so được"}[item.get("matches")]
        required = f", hợp đồng yêu cầu {item['required']} ({state})" if item.get("required") else ""
        lines.append(f"- {tool} {item.get('version') or '?'}{required}: `{item.get('home') or item.get('bin')}`")
    if resolved.get("env"):
        lines += ["", "Biến môi trường:", *[f"- {key}=`{value}`" for key, value in resolved["env"].items()]]
    if resolved.get("path_prepend"):
        lines += ["", "Thêm vào đầu PATH:", *[f"- `{folder}`" for folder in resolved["path_prepend"]]]
    for item in resolved.get("missing") or []:
        lines.append(f"- Chưa cài {item['tool']} (cần {item['required'] or 'bản bất kỳ'}): hỏi trước khi tải về.")
    for item in resolved.get("mismatched") or []:
        lines.append(f"- {item['tool']} trên máy là {', '.join(v or '?' for v in item['available'])}, hợp đồng ghi "
                     f"{item['required']}: dùng bản có sẵn nếu vẫn chạy được, nếu không thì báo lại.")
    command = (resolved.get("commands") or {}).get("test_command")
    if command:
        lines += ["", f"Lệnh test theo hợp đồng: `{command}`. Dùng đúng lệnh này làm `test_command` (dạng tương đương "
                      "trên hệ điều hành hiện tại), không thay bằng lệnh chỉ chạy một phần dự án."]
    env = configure_env(resolved)
    if env:
        lines += ["", "Gọi `configure_environment` một lần với `env` dưới đây, chép nguyên (PATH đã gồm thư mục công cụ "
                      "ở đầu và PATH hiện có của máy; harness thay cả PATH bằng giá trị này):", "", "```json",
                  json.dumps(env, ensure_ascii=False, indent=2), "```"]
        check = check_command(resolved)
        if check:
            lines += ["", "`check_command` gợi ý (chỉ kiểm phiên bản):", "", "```json",
                      json.dumps(check, ensure_ascii=False), "```"]
    return lines


VERSION_FLAGS = {"java": "java -version", "maven": "mvn -v", "gradle": "gradle -v", "node": "node --version",
                 "npm": "npm --version", "python": "python --version"}


def configure_env(resolved: dict) -> dict:
    """`env` cho configure_environment: JAVA_HOME/MAVEN_HOME... + PATH đầy đủ (thư mục công cụ ở đầu, PATH hiện có
    phía sau), vì harness ghi đè cả PATH bằng giá trị trong env. Không chứa giá trị bí mật (.env không đưa vào)."""
    if not resolved.get("env") and not resolved.get("path_prepend"):
        return {}
    current = os.environ.get("PATH", "")
    parts = [*resolved.get("path_prepend", []), *[part for part in current.split(os.pathsep) if part]]
    seen, path = set(), []
    for part in parts:
        if part.lower() not in seen:
            seen.add(part.lower())
            path.append(part)
    return {**(resolved.get("env") or {}), "PATH": os.pathsep.join(path)}


def check_command(resolved: dict) -> list[str] | None:
    checks = [VERSION_FLAGS[tool] for tool in resolved.get("selected") or {} if tool in VERSION_FLAGS]
    if not checks:
        return None
    joined = " && ".join(checks)
    return ["cmd", "/c", joined] if os.name == "nt" else ["sh", "-c", joined]


def render_requirement(task: dict, plan: dict, handoffs: list[dict], toolchain: dict | None = None,
                       env_check: dict | None = None) -> str:
    """task: một mục trong plan["tasks"] (có context_slice); plan: tasks.json; handoffs: ghi chú của task phụ thuộc;
    toolchain: kết quả raac.toolchains.resolve trên máy chạy (None = không có phần môi trường)."""
    slice_ = task.get("context_slice") or {}
    runtime = plan.get("global_runtime_contract") or {}
    lines = [f"# {task['id']}: {task['title']}", "",
             f"Loại task: {task.get('kind', '')}. Dự án: {plan.get('summary', '')}", "",
             "## Mục tiêu", "", task.get("goal", ""), ""]
    if task.get("target_paths"):
        lines += ["## Vùng mã dự kiến chạm", "", *[f"- `{path}`" for path in task["target_paths"]], ""]
    lines += _requirements(slice_, task.get("acceptance_criteria_ids") or [])
    lines += _section("Chức năng liên quan", slice_.get("features"))
    lines += _section("Quy tắc nghiệp vụ", slice_.get("business_rules"))
    lines += _section("Trường hợp biên", slice_.get("edge_cases"))
    lines += _section("Yêu cầu phi chức năng", slice_.get("non_functional_requirements"))
    lines += _section("Tích hợp ngoài", slice_.get("external_integrations"))

    lines += ["", "## Hợp đồng kiến trúc (không được tự ý đổi)", "",
              "Các module, hợp đồng API, data model và ràng buộc dưới đây đã được duyệt cho toàn dự án. Hiện thực đúng "
              "theo chúng; nếu thấy không thể làm đúng thì báo xung đột thay vì tự đổi public API hay lược đồ dữ liệu."]
    lines += _section("Module", slice_.get("modules"))
    files = slice_.get("files") or []
    if files:
        lines += ["", "## File dự kiến của các module này", "",
                  "Theo cấu trúc mức file của kiến trúc; tạo hoặc sửa đúng các đường dẫn này khi task cần, thêm file "
                  "khác nếu thật sự cần và giữ đúng quy ước.",
                  *[f"- `{f['path']}` ({f.get('kind', 'source')}, {f.get('module_id') or 'gốc'}): {f['purpose']}"
                    for f in files]]
    lines += _section("Hợp đồng API", slice_.get("api_contracts"))
    lines += _section("Data model", slice_.get("data_models"))
    lines += _section("Ràng buộc toàn cục", slice_.get("global_constraints"))
    security = slice_.get("security_architecture")
    if security:
        lines += ["", "## Kiến trúc bảo mật", "", *[f"- {key}: {_value(value)}" for key, value in security.items()
                                                    if value not in ("", None, [], {})]]
    if plan.get("global_tech_stack"):
        lines += ["", "## Tech stack", "", *[f"- {key}: {_value(value)}" for key, value in plan["global_tech_stack"].items()
                                             if value not in ("", None, [], {})]]
    if runtime:
        lines += ["", "## Runtime và kiểm thử", "", *[f"- {key}: {_value(value)}" for key, value in runtime.items()
                                                      if value not in ("", None, [], {})]]

    if toolchain:
        lines += _toolchain(toolchain)
    if env_check and env_check.get("required"):
        provided = env_check.get("provided") or {}
        lines += ["", "## Biến môi trường bắt buộc", "",
                  "Các biến dưới đây đã được người dùng cung cấp trong môi trường chạy (giá trị không ghi ở đây, không "
                  "in ra log, không ghi vào code hay file commit):",
                  *[f"- `{name}`: " + ("đã có" if name in provided else "CHƯA CÓ") for name in env_check["required"]]]
    lines += ["", "## Kiểm chứng", "", task.get("verification_scope", "")]
    if runtime.get("test_command"):
        lines += ["", f"Sau task này, `{runtime['test_command']}` ở thư mục gốc phải chạy qua, kể cả test của các task "
                      "trước (regression)."]
    if task.get("integration_notes"):
        lines += ["", "## Ghi chú tích hợp", "", task["integration_notes"]]
    notes = [*(slice_.get("relevant_assumptions") or []), *(task.get("open_assumptions") or [])]
    if notes:
        lines += ["", "## Giả định", "", *[f"- {note}" for note in dict.fromkeys(notes)]]
    if slice_.get("relevant_open_questions"):
        lines += ["", "## Câu hỏi còn mở (không tự quyết thay)", "",
                  *[f"- {question}" for question in slice_["relevant_open_questions"]]]
    if handoffs:
        lines += ["", "## Bàn giao từ task trước", ""]
        for handoff in handoffs:
            files = ", ".join(f"`{path}`" for path in handoff.get("files_changed", [])[:40]) or "(không rõ)"
            lines.append(f"- {handoff['id']} ({handoff.get('title', '')}): đã xong ở {handoff.get('level')}, "
                         f"file đã đổi: {files}")
    return "\n".join(line for line in lines if line is not None).strip() + "\n"
