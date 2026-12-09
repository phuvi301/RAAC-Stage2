"""Flow solution_architect -> role `solution_architect` (Solution Architect, tầng Macro).

Vào:  đặc tả BA đã duyệt (ba_spec.json) + request + Clarification + workspace_mode + local_toolchains (raac.toolchains)
      + góp ý; khi revise thêm bản nháp hiện tại.
Ra:   solution_architecture.json (+ .md): tech stack, file dự kiến ở trạng thái cuối (path, mục đích, module, loại),
      module MOD-n, data model DM-n, hợp đồng API-n, đặc tả tích hợp nhà cung cấp bên ngoài cho từng INT-n, kiến trúc
      bảo mật, runtime/test contract, ràng buộc CON-n (chỉ quyết định kiến trúc/convention mới, có `basis`), quyết định
      ADR-n.
Luật (bằng code, chỉ cấu trúc): id duy nhất; đường dẫn tương đối POSIX, file không trùng và trỏ module có thật; mọi
module có file; module chỉ phụ thuộc module có thật, không vòng; mọi F-n có module phụ trách; data model/API trỏ module
có thật, API trỏ FR-n có thật; mọi INT-n trong ba_spec có đặc tả nhà cung cấp/giao thức cụ thể trong
external_integrations (không dùng placeholder, trỏ module và env_vars có thật); `basis` của CON là ADR-n/NFR-n có thật
hoặc "request"; CON không cấp sẵn từ 2 số phiên bản migration trở lên (chỉ nêu quy tắc đánh số); NFR security được nêu trong security_architecture; env_vars và đặc tả tích hợp không chứa giá trị trông
như secret thật.
"""

import re

from .. import gate
from ..artifacts import Artifacts
from ..contracts import SolutionArchitectureOutput
from ..events import summarize_changes
from ..render import render_solution_architecture
from ._checks import duplicates, find_cycle, validate_relative_path, workspace_mode
from .base import run_role

FLOW = "solution_architect"
ROLE = "SolutionArchitect"
OUTPUT_FILE = "solution_architecture.json"
# Giá trị trông như khoá thật (OpenAI/Anthropic, GitHub, Google, AWS, Slack). Không chép giá trị vào thông điệp lỗi.
SECRET_LIKE = re.compile(r"(sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{8,}|github_pat_\w{8,}|AIza[0-9A-Za-z_-]{8,}"
                         r"|AKIA[0-9A-Z]{12,}|xox[abprs]-[\w-]{8,})")
EXACT_PATCH_VERSION = re.compile(r"^\d+\.\d+\.\d+(?:\.\d+)?$")
# Số phiên bản migration cụ thể (V1, V9, V2_1...) trong một CON-n: số thứ tự chỉ là dự kiến lúc lập kế hoạch và sẽ
# lệch khi các task chạy, nên ràng buộc chỉ được nêu quy tắc đánh số (vd. V{n} kế tiếp), không cấp sẵn từng số.
MIGRATION_VERSION_TOKEN = re.compile(r"(?<![\w{])V\d+(?:_\d+)*(?![\w}])")
PLACEHOLDER_PROVIDER = re.compile(
    r"^(tbd|todo|n/?a|none|unknown|chưa chọn|chưa xác định|tùy chọn|bất kỳ|generic|external service|"
    r"third[- ]party(?: service| provider)?|dịch vụ bên ngoài|nhà cung cấp bên ngoài)$",
    re.IGNORECASE,
)


def security_nfr_ids(ba_spec: dict) -> list[str]:
    return [nfr["id"] for nfr in ba_spec.get("non_functional_requirements", []) if nfr.get("category") == "security"]


def check_against(ba_spec: dict, mode: str = "greenfield"):
    features = {feature["id"] for feature in ba_spec.get("features", [])}
    frs = {fr["id"] for fr in ba_spec.get("functional_requirements", [])}
    nfrs = {nfr["id"] for nfr in ba_spec.get("non_functional_requirements", [])}
    integrations = {item["id"] for item in ba_spec.get("external_integrations", [])}
    security = security_nfr_ids(ba_spec)

    def check(output: SolutionArchitectureOutput) -> list[str]:
        problems = duplicates("module id", [m.id for m in output.modules])
        components = output.runtime_contract.runnable_components
        problems += duplicates("runnable component", components)
        if output.runtime_contract.run_command.strip() and not components:
            problems.append("List the independently started components of run_command in runtime_contract.runnable_components")
        problems += duplicates("data model id", [d.id for d in output.data_models])
        problems += duplicates("API contract id", [a.id for a in output.api_contracts])
        problems += duplicates("external integration id", [e.integration_id for e in output.external_integrations])
        problems += duplicates("global constraint id", [c.id for c in output.global_constraints])
        problems += duplicates("decision id", [d.id for d in output.decisions])
        problems += duplicates("file path", [f.path for f in output.files])
        for label, item_path in ([(f"module {m.id}", m.path) for m in output.modules]
                                 + [(f"file {f.path}", f.path) for f in output.files]):
            error = validate_relative_path(item_path)
            if error:
                problems.append(f"{label}: {error}")

        modules = {m.id for m in output.modules}
        for file in output.files:
            if file.path.endswith("/"):
                problems.append(f"file {file.path} must be a file path, not a folder")
            if file.module_id and file.module_id not in modules:
                problems.append(f"file {file.path} points to unknown module {file.module_id}")
        with_files = {file.module_id for file in output.files}
        empty = [m.id for m in output.modules if m.id not in with_files]
        if empty:
            problems.append(f"modules {empty} have no file in `files`; list their main files")
        graph = {}
        for module in output.modules:
            if module.id in module.depends_on:
                problems.append(f"module {module.id} depends on itself")
            unknown = [dep for dep in module.depends_on if dep not in modules]
            if unknown:
                problems.append(f"module {module.id} depends on unknown modules {unknown}")
            graph[module.id] = [dep for dep in module.depends_on if dep != module.id]
            missing = [fid for fid in module.feature_ids if fid not in features]
            if missing:
                problems.append(f"module {module.id} refers to unknown features {missing}")
        cycle = find_cycle(graph)
        if cycle:
            problems.append("module dependency cycle " + " -> ".join(cycle))
        owned = {fid for module in output.modules for fid in module.feature_ids}
        problems += [f"feature {fid} is not owned by any module" for fid in sorted(features - owned)]

        for model in output.data_models:
            if model.module_id not in modules:
                problems.append(f"data model {model.id} refers to unknown module {model.module_id}")
        for contract in output.api_contracts:
            if contract.module_id not in modules:
                problems.append(f"API contract {contract.id} refers to unknown module {contract.module_id}")
            missing = [frid for frid in contract.fr_ids if frid not in frs]
            if missing:
                problems.append(f"API contract {contract.id} refers to unknown functional requirements {missing}")

        env_var_names = set(output.runtime_contract.env_vars)
        for spec in output.external_integrations:
            if spec.integration_id not in integrations:
                problems.append(
                    f"external integration {spec.integration_id} is not declared in ba_spec.external_integrations"
                )
            if spec.module_id not in modules:
                problems.append(
                    f"external integration {spec.integration_id} refers to unknown module {spec.module_id}"
                )
            if PLACEHOLDER_PROVIDER.fullmatch(spec.provider.strip()):
                problems.append(
                    f"external integration {spec.integration_id}.provider {spec.provider!r} is a placeholder: "
                    "choose and name a concrete external provider/service (or standard protocol)"
                )
            missing_env = [var for var in spec.env_vars if var not in env_var_names]
            if missing_env:
                problems.append(
                    f"external integration {spec.integration_id} lists env_vars {missing_env} not declared in "
                    "runtime_contract.env_vars"
                )
            for field_name in ("provider", "protocol_or_sdk", "auth_method", "request_response_contract",
                               "error_handling", "test_strategy"):
                if SECRET_LIKE.search(getattr(spec, field_name)):
                    problems.append(
                        f"external integration {spec.integration_id}.{field_name} looks like a real secret: "
                        "reference env_vars instead of giving a secret value"
                    )
        if integrations:
            covered_integrations = {spec.integration_id for spec in output.external_integrations}
            uncovered_integrations = sorted(integrations - covered_integrations)
            if uncovered_integrations:
                problems.append(
                    "external_integrations must specify a concrete provider and integration contract for "
                    f"{uncovered_integrations}"
                )

        decisions = {d.id for d in output.decisions}
        for constraint in output.global_constraints:
            if constraint.basis not in decisions | nfrs | {"request"}:
                problems.append(f"constraint {constraint.id} has basis {constraint.basis!r}: point it to an ADR-n, "
                                "an NFR-n or \"request\"; do not restate functional requirements as constraints")
            versions = set(MIGRATION_VERSION_TOKEN.findall(constraint.rule))
            if len(versions) >= 2:
                problems.append(f"constraint {constraint.id} pre-assigns migration version numbers "
                                f"{sorted(versions)}: numbering drifts as tasks run, so state only the rule "
                                "(for example: each change adds a new V{n}__description.sql with the next free n "
                                "and never edits an existing migration)")

        architecture = output.security_architecture
        missing = [nid for nid in architecture.nfr_ids if nid not in nfrs]
        if missing:
            problems.append(f"security_architecture refers to unknown NFRs {missing}")
        if security:
            uncovered = [nid for nid in security if nid not in architecture.nfr_ids]
            if uncovered:
                problems.append(f"security_architecture.nfr_ids must include the security NFRs {uncovered}")
            if not (architecture.auth_strategy.strip() or architecture.authorization_model.strip()
                    or architecture.sensitive_data_rules or architecture.trust_boundaries):
                problems.append("security NFRs exist: describe auth, authorization, sensitive data rules or trust "
                                "boundaries in security_architecture")
        for tool, version in output.runtime_contract.runtime_versions.items():
            if EXACT_PATCH_VERSION.fullmatch(version.strip()):
                major_minor = ".".join(version.strip().split(".")[:2])
                problems.append(
                    f"runtime_contract.runtime_versions[{tool!r}] pins exact patch version {version!r}; "
                    f"use a compatible range like '>={major_minor}' or '{major_minor}.x' instead"
                )
        for name, value in output.runtime_contract.env_vars.items():
            if SECRET_LIKE.search(value):
                problems.append(f"env var {name} looks like a real secret: describe it instead of giving a value")
        return problems
    return check


def local_toolchains() -> dict:
    """Toolchain đã cài trên máy (raac.toolchains, dò bằng code): SA ưu tiên phiên bản sẵn có. Lỗi dò thì để trống."""
    try:
        from raac import toolchains

        return toolchains.summary(toolchains.detect_all(max_age=300))
    except Exception:  # noqa: BLE001 -- không có thông tin máy thì SA vẫn chạy như trước
        return {}


async def run(artifacts: Artifacts, runtime, config, *, note: str | None = None) -> dict:
    gate.require_runnable(artifacts, FLOW)
    ba_spec = artifacts.read_ba_spec()
    mode = workspace_mode(artifacts.workspace)
    if note:
        artifacts.add_feedback(FLOW, note)
    current = artifacts.read_json(OUTPUT_FILE)
    payload = {"request": artifacts.request(), "clarification": artifacts.read_json("clarification.json") or [],
               "ba_spec": ba_spec, "workspace_mode": mode, "user_feedback": artifacts.feedback_history(FLOW),
               "local_toolchains": local_toolchains()}
    if note and current:
        payload["current_draft"] = current  # sửa tiếp trên bản nháp, giữ phần người dùng không yêu cầu đổi
    output = await run_role(runtime, FLOW, ROLE, SolutionArchitectureOutput, payload, check_against(ba_spec, mode),
                            retries=config.max_flow_retries)
    data = output.model_dump()
    artifacts.write_json(OUTPUT_FILE, data)
    path = artifacts.write_text("solution_architecture.md", render_solution_architecture(data))
    gate.invalidate_from(artifacts, FLOW)
    changes = summarize_changes(current, data, FLOW)
    return {"status": "draft", "run_id": runtime.run_id, "path": str(path), "changes": changes,
            "workspace_mode": mode,
            "message": (f"solution_architect: bản nháp {data['tech_stack']['language']['name']}, "
                        f"{len(data['modules'])} module, {len(data['data_models'])} data model, "
                        f"{len(data['api_contracts'])} hợp đồng API, {len(data['global_constraints'])} ràng buộc "
                        f"({mode}). Xem: {path}\n"
                        + (f"  Thay đổi so với bản trước ({len(changes)}):\n" + "\n".join(f"    {line}" for line in changes)
                           + "\n" if changes else "")
                        + "  Góp ý: revise solution_architect --workspace ... --note \"...\" "
                          "| vừa ý: approve solution_architect")}
