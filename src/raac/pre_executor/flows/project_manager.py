"""Flow project_manager -> role `project_manager` (Project Manager, tầng Macro).

Vào:  đặc tả BA đã duyệt + solution_architecture.json đã duyệt + request + workspace_mode + góp ý; khi revise thêm bản
      nháp hiện tại (chỉ phần schema của model, bỏ phần do code tạo).
Ra:   tasks.json (+ tasks.md): DAG các task T1..Tn, mỗi task giữ một nhóm AC automated. Sau khi kiểm, CODE (không qua
      model) suy ra fr_ids/feature_ids của task từ AC, tính execution_order (topo, tái lập), cắt context_slice cho từng
      task từ BA + SA và chép nguyên global_tech_stack / global_runtime_contract.
PM KHÔNG chấm 4 điểm của Requirement Analyzer, không gán level hay risk (TaskSpec extra="forbid" chặn).
Luật (bằng code, chỉ cấu trúc): id/tiêu đề task duy nhất; depends_on trỏ task có thật, không tự trỏ, không vòng, có
task gốc; target_paths tương đối; id tham chiếu có thật; mỗi AC automated nằm ở đúng một task, AC manual không giao
cho task; mọi module có task.
"""

import heapq
import re
from pathlib import Path, PurePosixPath

from raac.harness.layer3_execution.tools.paths import ENV_TEMPLATE_FILES

from .. import gate
from ..artifacts import Artifacts
from ..contracts import ProjectManagerOutput, TaskSpec
from ..events import summarize_changes
from ..render import render_tasks
from ._checks import (
    duplicates,
    find_cycle,
    id_key,
    validate_relative_path,
    workspace_mode,
)
from .base import run_role
from .solution_architect import OUTPUT_FILE as SA_FILE
from .solution_architect import security_nfr_ids

FLOW = "project_manager"
ROLE = "ProjectManager"
OUTPUT_FILE = "tasks.json"
SCHEMA_VERSION = "tasks-v3"
SHARED_CONSTRAINT_CATEGORIES = ("architecture", "convention")  # áp dụng cho mọi task
SCHEMA_FILE = re.compile(
    r"(?:^|/)(?:schema\.(?:sql|prisma)|migrations?/(?:[^/]+/)*[^/]+\.sql)$",
    re.IGNORECASE,
)
_RUNNER_MANIFESTS = (
    ({"npm", "pnpm", "yarn"}, ("package.json",)),
    ({"mvn", "mvnw"}, ("pom.xml",)),
    ({"gradle", "gradlew"}, ("build.gradle", "build.gradle.kts")),
    ({"cargo"}, ("Cargo.toml",)),
    ({"go"}, ("go.mod",)),
)


def _required_test_manifests(sa_data: dict) -> list[str]:
    test_cmd = str((sa_data.get("runtime_contract") or {}).get("test_command") or "")
    if not test_cmd.strip() or "&&" in test_cmd:
        return []
    tokens = {
        Path(tok.strip("\"'")).name.lower().removesuffix(".cmd").removesuffix(".bat").removesuffix(".exe")
        for tok in test_cmd.split()
    }
    planned = [str(f.get("path") or "").strip("/") for f in sa_data.get("files") or [] if f.get("path")]
    required: list[str] = []
    for runners, filenames in _RUNNER_MANIFESTS:
        if not (tokens & runners):
            continue
        matched = [path for path in planned if Path(path).name in filenames]
        required.extend(matched or [filenames[0]])
    return list(dict.fromkeys(required))


def _covers_path(target_paths: list[str], path: str) -> bool:
    norm = path.strip("/")
    for target in target_paths:
        t = target.strip("/")
        if t in ("", ".") or t == norm or norm.startswith(t + "/"):
            return True
    return False


def _ids(items) -> set[str]:
    return {item["id"] for item in items or []}


def _acceptance(ba_spec: dict) -> dict[str, dict]:
    """FR-n.ACm -> {fr, ac} theo thứ tự gốc của BA."""
    return {ac["id"]: {"fr": fr, "ac": ac} for fr in ba_spec.get("functional_requirements", [])
            for ac in fr.get("acceptance_criteria", [])}


def _manual(ac: dict) -> bool:
    return ac.get("verification") == "manual"


def derived_scope(task: dict, ba_spec: dict) -> tuple[list[str], list[str]]:
    """(fr_ids, feature_ids) của task, suy từ acceptance_criteria_ids theo thứ tự gốc của BA."""
    wanted = set(task.get("acceptance_criteria_ids", []))
    frs = [fr for fr in ba_spec.get("functional_requirements", [])
           if any(ac["id"] in wanted for ac in fr.get("acceptance_criteria", []))]
    return [fr["id"] for fr in frs], list(dict.fromkeys(fr["feature_id"] for fr in frs))


def _scoped(items, features: set[str]) -> list:
    """Mục toàn cục (không có feature_ids; chuỗi kiểu cũ) hoặc gắn với một feature của task."""
    kept = []
    for item in items or []:
        scope = item.get("feature_ids") if isinstance(item, dict) else None
        if not scope or set(scope) & features:
            kept.append(item)
    return kept


def _text(item) -> str:
    return item["text"] if isinstance(item, dict) else str(item)


def check_against(ba_spec: dict, sa_data: dict, mode: str = "greenfield"):
    acceptance = _acceptance(ba_spec)
    automated = [ac_id for ac_id, item in acceptance.items() if not _manual(item["ac"])]
    modules = [module["id"] for module in sa_data.get("modules", [])]
    references = (("acceptance_criteria_ids", "acceptance criteria", set(acceptance)),
                  ("nfr_ids", "NFRs", _ids(ba_spec.get("non_functional_requirements"))),
                  ("module_ids", "modules", set(modules)),
                  ("api_contract_ids", "API contracts", _ids(sa_data.get("api_contracts"))),
                  ("data_model_ids", "data models", _ids(sa_data.get("data_models"))),
                  ("constraint_ids", "global constraints", _ids(sa_data.get("global_constraints"))))

    required_manifests = _required_test_manifests(sa_data) if mode == "greenfield" else []
    test_cmd = str((sa_data.get("runtime_contract") or {}).get("test_command") or "")

    def check(output: ProjectManagerOutput) -> list[str]:
        tasks = output.tasks
        known = {task.id for task in tasks}
        problems = duplicates("task id", [task.id for task in tasks])
        problems += duplicates("task title", [task.title.strip().lower() for task in tasks])
        runtime = sa_data.get("runtime_contract") or {}
        for field, required in (("env_examples", runtime.get("env_vars", {})),
                                ("startup_guides", runtime.get("runnable_components", []))):
            owners = [key for task in tasks for key in getattr(task, field)]
            problems += duplicates(field, owners)
            for missing in sorted(set(required) - set(owners)):
                problems.append(f"Assign {missing} in {field} to the task that introduces it")
            for task in tasks:
                for key, path in getattr(task, field).items():
                    error = validate_relative_path(path)
                    if error:
                        problems.append(f"{task.id} {field}: {error}")
                    if field == "env_examples" and (key not in required or PurePosixPath(path).name
                                                     not in ENV_TEMPLATE_FILES):
                        problems.append(f"{task.id}: use a declared runtime variable and a dotenv example for {key}")
                    if field == "startup_guides" and required and key not in required:
                        problems.append(f"{task.id}: unknown runnable component {key}")

        graph = {}
        for task in tasks:
            if task.id in task.depends_on:
                problems.append(f"task {task.id} depends on itself")
            unknown = [dep for dep in task.depends_on if dep not in known]
            if unknown:
                problems.append(f"task {task.id} depends on unknown tasks {unknown}")
            graph[task.id] = [dep for dep in task.depends_on if dep != task.id]
        cycle = find_cycle(graph)
        if cycle:
            problems.append("task dependency cycle " + " -> ".join(cycle))
        roots = [task for task in tasks if not task.depends_on]
        if not roots:
            problems.append("at least one task must have no dependencies")
        elif required_manifests:
            first_root = min(roots, key=lambda task: id_key(task.id))
            for manifest in required_manifests:
                if not _covers_path(first_root.target_paths, manifest):
                    problems.append(
                        f"greenfield task {first_root.id} runs first with test_command {test_cmd!r} "
                        f"and must include {manifest!r} in target_paths"
                    )

        holders: dict[str, list[str]] = {}
        for task in tasks:
            for target in task.target_paths:
                error = validate_relative_path(target)
                if error:
                    problems.append(f"task {task.id} target_paths: {error}")
            for field, label, allowed in references:
                unknown = [value for value in getattr(task, field) if value not in allowed]
                if unknown:
                    problems.append(f"task {task.id} refers to unknown {label} {unknown}")
            for ac_id in task.acceptance_criteria_ids:
                holders.setdefault(ac_id, []).append(task.id)
        problems += [f"acceptance criterion {ac_id} is manual-only: do not assign it to a task (it stays a manual "
                     f"check), remove it from {ids}" for ac_id, ids in holders.items()
                     if ac_id in acceptance and _manual(acceptance[ac_id]["ac"])]
        problems += [f"acceptance criterion {ac_id} is assigned to several tasks {ids}: keep it in exactly one"
                     for ac_id, ids in holders.items() if len(ids) > 1]
        problems += [f"acceptance criterion {ac_id} is not covered by any task" for ac_id in automated
                     if ac_id not in holders]
        covered_modules = {mid for task in tasks for mid in task.module_ids}
        problems += [f"module {mid} is not covered by any task" for mid in modules if mid not in covered_modules]

        # Kiểm tra tính test được theo thứ tự DAG: API phục vụ FR của task không được chỉ xuất hiện ở task sau.
        if not cycle and all(dep in known for task in tasks for dep in task.depends_on):
            by_id = {task.id: task for task in tasks}
            available_apis: dict[str, set[str]] = {}

            def _apis_for(tid: str) -> set[str]:
                if tid not in available_apis:
                    t = by_id[tid]
                    apis = set(t.api_contract_ids)
                    for dep in t.depends_on:
                        if dep != tid:
                            apis |= _apis_for(dep)
                    available_apis[tid] = apis
                return available_apis[tid]

            for tid in by_id:
                _apis_for(tid)

            assigned_apis = {aid for task in tasks for aid in task.api_contract_ids}
            fr_to_apis: dict[str, set[str]] = {}
            for api in sa_data.get("api_contracts") or []:
                aid = api.get("id")
                if not aid or aid not in assigned_apis:
                    continue
                for fr_id in api.get("fr_ids") or []:
                    fr_to_apis.setdefault(fr_id, set()).add(aid)

            fr_holders: dict[str, list[str]] = {}
            for task in tasks:
                task_frs = list(dict.fromkeys(
                    acceptance[ac_id]["fr"]["id"]
                    for ac_id in task.acceptance_criteria_ids
                    if ac_id in acceptance and not _manual(acceptance[ac_id]["ac"])
                ))
                for fr_id in task_frs:
                    fr_holders.setdefault(fr_id, []).append(task.id)
                    apis_for_fr = fr_to_apis.get(fr_id)
                    if apis_for_fr and not (apis_for_fr & available_apis[task.id]):
                        problems.append(
                            f"task {task.id} owns ACs of {fr_id}, but none of its API contracts "
                            f"{sorted(apis_for_fr)} are available in {task.id} or its dependencies; "
                            "move those ACs to a task after those APIs exist or add depends_on/api_contract_ids"
                        )

            for fr_id, apis_for_fr in fr_to_apis.items():
                owner_tasks = fr_holders.get(fr_id)
                if not owner_tasks:
                    continue
                reachable_for_fr = set().union(*(available_apis[tid] for tid in owner_tasks))
                missing_apis = sorted(apis_for_fr - reachable_for_fr)
                if missing_apis:
                    problems.append(
                        f"{fr_id} depends on API contracts {missing_apis} that are not available in any task "
                        f"owning its ACs ({owner_tasks}); move cross-cutting ACs of {fr_id} to a later task "
                        "where those APIs exist"
                    )
        return problems
    return check


# ---------------------------------------------------------------- hydrate bằng code

def execution_order(tasks: list[dict]) -> list[str]:
    """Thứ tự topo (Kahn) tái lập: luôn lấy task sẵn sàng có số thứ tự nhỏ nhất. Giả định DAG đã được kiểm."""
    pending = {task["id"]: set(task["depends_on"]) for task in tasks}
    dependents: dict[str, list[str]] = {tid: [] for tid in pending}
    for tid, deps in pending.items():
        for dep in deps:
            dependents[dep].append(tid)
    ready = [id_key(tid) for tid, deps in pending.items() if not deps]
    heapq.heapify(ready)
    order = []
    while ready:
        _, tid = heapq.heappop(ready)
        order.append(tid)
        for nxt in dependents[tid]:
            pending[nxt].discard(tid)
            if not pending[nxt]:
                heapq.heappush(ready, id_key(nxt))
    return order


def _pick(items, wanted) -> list[dict]:
    wanted = set(wanted)
    return [item for item in items or [] if item.get("id") in wanted]


def _covers(target: str, path: str) -> bool:
    """target_paths phủ path (đúng file, thư mục cha; "" hoặc "." = toàn workspace)."""
    prefix = str(target).replace("\\", "/").strip().rstrip("/")
    return prefix in ("", ".") or path == prefix or path.startswith(prefix + "/")


def shared_schema_files(sa_data: dict) -> list[str]:
    """File lược đồ/migration dùng chung trong SA (vd. db/migration/V1__schema.sql, schema.prisma)."""
    return [f["path"] for f in sa_data.get("files") or [] if SCHEMA_FILE.search(str(f.get("path", "")))]


def touches_shared_schema(task: dict, sa_data: dict) -> bool:
    files = shared_schema_files(sa_data)
    return any(_covers(target, path) for target in task.get("target_paths") or [] for path in files)


def context_data_models(task: dict, sa_data: dict) -> list[dict]:
    """Data model task cần thấy: id PM liệt kê + model thuộc module của task; task chạm file lược đồ/migration dùng
    chung thì nhận mọi data model (một migration chứa bảng của nhiều miền; thiếu DM là task bị kẹt)."""
    models = sa_data.get("data_models") or []
    if touches_shared_schema(task, sa_data):
        return list(models)
    wanted, modules = set(task.get("data_model_ids") or []), set(task.get("module_ids") or [])
    return [model for model in models if model.get("id") in wanted or model.get("module_id") in modules]


def context_feature_ids(task: dict, ba_spec: dict, sa_data: dict) -> list[str]:
    """Feature làm bối cảnh: suy từ AC; task không giữ AC (vd. frontend ghép cặp) thì suy từ FR của API task dùng,
    không có API thì theo module. Chỉ là bối cảnh, không thêm FR/AC phải làm."""
    _, feature_ids = derived_scope(task, ba_spec)
    if feature_ids:
        return feature_ids
    owner = {fr["id"]: fr["feature_id"] for fr in ba_spec.get("functional_requirements", [])}
    found = {owner[frid] for api in _pick(sa_data.get("api_contracts"), task.get("api_contract_ids") or [])
             for frid in api.get("fr_ids") or [] if frid in owner}
    if not found:
        found = {fid for module in _pick(sa_data.get("modules"), task.get("module_ids") or [])
                 for fid in module.get("feature_ids") or []}
    return [feature["id"] for feature in ba_spec.get("features", []) if feature["id"] in found]


def build_context_slice(task: dict, ba_spec: dict, sa_data: dict) -> dict:
    """Việc phải làm của task (FR chỉ kèm đúng AC của task) + bối cảnh cần thiết; giữ nguyên văn và thứ tự BA/SA."""
    wanted = set(task.get("acceptance_criteria_ids", []))
    fr_ids, _ = derived_scope(task, ba_spec)
    feature_ids = context_feature_ids(task, ba_spec, sa_data)
    features = set(feature_ids)
    selected_frs, manual_checks = [], []
    for fr in ba_spec.get("functional_requirements", []):
        if fr["id"] not in fr_ids:
            continue
        selected_frs.append({**fr, "acceptance_criteria": [ac for ac in fr["acceptance_criteria"] if ac["id"] in wanted]})
        manual_checks += [ac for ac in fr["acceptance_criteria"] if _manual(ac)]
    task_nfrs = _pick(ba_spec.get("non_functional_requirements"), task["nfr_ids"])
    constraints = [item for item in sa_data.get("global_constraints", [])
                   if item["id"] in task["constraint_ids"] or item["category"] in SHARED_CONSTRAINT_CATEGORIES]
    architecture = sa_data.get("security_architecture") or {}
    security_nfrs = set(security_nfr_ids(ba_spec)) | set(architecture.get("nfr_ids", []))
    scoped_security = {fid for nfr in ba_spec.get("non_functional_requirements", [])
                       if nfr.get("category") == "security" for fid in nfr.get("feature_ids") or []}
    touches_security = (bool(security_nfrs & set(task["nfr_ids"]))
                        or any(item["category"] == "security" for item in constraints)
                        or bool(scoped_security & features))
    scoped_integrations = _scoped(ba_spec.get("external_integrations"), features)
    scoped_integration_ids = {item["id"] for item in scoped_integrations if isinstance(item, dict) and item.get("id")}
    task_modules = set(task["module_ids"])
    integration_specs = [
        spec for spec in sa_data.get("external_integrations") or []
        if spec.get("integration_id") in scoped_integration_ids or spec.get("module_id") in task_modules
    ]
    scoped_flows = [flow for flow in ba_spec.get("user_flows") or []
                    if features & set(flow.get("feature_ids") or [])]
    return {
        "features": _pick(ba_spec.get("features"), feature_ids),
        "functional_requirements": selected_frs,
        "user_flows": scoped_flows,
        "manual_checks": [*manual_checks, *(nfr for nfr in task_nfrs if _manual(nfr))],
        "non_functional_requirements": [nfr for nfr in task_nfrs if not _manual(nfr)],
        "modules": _pick(sa_data.get("modules"), task["module_ids"]),
        "files": [f for f in sa_data.get("files") or [] if f.get("module_id") in task_modules],
        "api_contracts": _pick(sa_data.get("api_contracts"), task["api_contract_ids"]),
        "data_models": context_data_models(task, sa_data),
        "global_constraints": constraints,
        "security_architecture": architecture if touches_security and architecture else None,
        "external_integrations": scoped_integrations,
        "external_integration_specs": integration_specs,
        "constraints": list(ba_spec.get("constraints") or []),
        "relevant_assumptions": list(task["open_assumptions"]),
        "relevant_open_questions": [_text(item) for item in _scoped(ba_spec.get("open_questions"), features)],
    }


def hydrate(output: dict, ba_spec: dict, sa_data: dict, mode: str) -> dict:
    order = execution_order(output["tasks"])
    tasks = {}
    for task in output["tasks"]:
        fr_ids, feature_ids = derived_scope(task, ba_spec)
        paths = list(task["target_paths"])
        for path in [*task.get("env_examples", {}).values(), *task.get("startup_guides", {}).values()]:
            if path not in paths:
                paths.append(path)
        tasks[task["id"]] = {**task, "target_paths": paths, "fr_ids": fr_ids, "feature_ids": feature_ids}
    return {
        "schema_version": SCHEMA_VERSION,
        "summary": output["summary"],
        "workspace_mode": mode,
        "execution_order": order,
        "global_tech_stack": sa_data["tech_stack"],
        "global_runtime_contract": sa_data["runtime_contract"],
        "tasks": [{**tasks[tid], "context_slice": build_context_slice(tasks[tid], ba_spec, sa_data)} for tid in order],
        "open_questions": output["open_questions"],
    }


def model_part(data: dict | None) -> dict | None:
    """Chỉ phần do model viết (schema ProjectManagerOutput/TaskSpec): bỏ context_slice, execution_order, global_*."""
    if not data:
        return None
    part = {key: data[key] for key in ProjectManagerOutput.model_fields if key in data}
    part["tasks"] = [{key: task[key] for key in TaskSpec.model_fields if key in task} for task in data.get("tasks", [])]
    return part


def _for_diff(data: dict | None) -> dict | None:
    if not data:
        return None
    return {**model_part(data), "execution_order": data.get("execution_order", [])}


async def run(artifacts: Artifacts, runtime, config, *, note: str | None = None) -> dict:
    gate.require_runnable(artifacts, FLOW)
    ba_spec = artifacts.read_ba_spec()
    sa_data = artifacts.read_json(SA_FILE)
    mode = workspace_mode(artifacts.workspace)
    if note:
        artifacts.add_feedback(FLOW, note)
    current = artifacts.read_json(OUTPUT_FILE)
    payload = {"request": artifacts.request(), "ba_spec": ba_spec, "solution_architecture": sa_data,
               "workspace_mode": mode, "user_feedback": artifacts.feedback_history(FLOW)}
    if note and current:
        payload["current_draft"] = model_part(current)  # không gửi lại phần do code tạo (tiết kiệm token, tránh copy)
    output = await run_role(runtime, FLOW, ROLE, ProjectManagerOutput, payload, check_against(ba_spec, sa_data, mode),
                            retries=config.max_flow_retries)
    data = hydrate(output.model_dump(), ba_spec, sa_data, mode)
    artifacts.write_json(OUTPUT_FILE, data)
    path = artifacts.write_text("tasks.md", render_tasks(data))
    gate.invalidate_from(artifacts, FLOW)
    changes = summarize_changes(_for_diff(current), _for_diff(data), FLOW)
    return {"status": "draft", "run_id": runtime.run_id, "path": str(path), "changes": changes,
            "tasks": len(data["tasks"]), "execution_order": data["execution_order"],
            "message": (f"project_manager: bản nháp {len(data['tasks'])} task "
                        f"({mode}). Thứ tự: {' → '.join(data['execution_order'])}. Xem: {path}\n"
                        + (f"  Thay đổi so với bản trước ({len(changes)}):\n" + "\n".join(f"    {line}" for line in changes)
                           + "\n" if changes else "")
                        + "  Góp ý: revise project_manager --workspace ... --note \"...\" "
                          "| vừa ý: approve project_manager")}
