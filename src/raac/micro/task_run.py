"""Chạy một task của tasks.json qua MAS rồi qua Task Gate, ghi tiến độ vào <workspace>/.raac/micro/.

    progress.json            {"tasks": {Tn: {status, title, level, run_id, files_changed, attempts: [...]}}}
    <Tn>/requirement.md      requirement đã gửi cho MAS ở lần chạy gần nhất
    toolchain.json           môi trường dò trên máy trước lần chạy gần nhất (raac.toolchains.resolve)

Thứ tự một lần chạy:
1. Đọc tasks.json (flow project_manager phải đã approve và chưa bị sửa sau khi duyệt).
2. Các task trong depends_on phải đã passed (trừ khi force).
3. Dò toolchain trên máy và ghép với global_runtime_contract (raac.toolchains): đường dẫn, JAVA_HOME/..., thư mục
   thêm vào đầu PATH. Dựng requirement từ task + context_slice + bàn giao của task phụ thuộc + môi trường đó
   (requirement.render_requirement), để MAS Environment chỉ kiểm lại thay vì tự dò/tải.
4. Gọi MAS ở level người dùng chọn (L1/L2/L3) trên chính workspace.
5. Task Gate: MAS báo verdict PASS và global_runtime_contract.test_command chạy qua ở gốc workspace (regression cho
   cả các task trước), chạy với đúng môi trường đã dò (JAVA_HOME, PATH...). Không có test_command thì chỉ dựa vào
   verdict, và ghi rõ là bỏ qua.
"""

import asyncio
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from raac import toolchains

from . import envvars
from raac.pre_executor import gate as pe_gate
from raac.pre_executor.artifacts import Artifacts

from .requirement import render_requirement

LEVELS = ("L1", "L2", "L3")
OUTPUT_TAIL = 4000  # số ký tự cuối của output test_command giữ trong progress.json


class MicroError(ValueError):
    pass


class MissingEnvError(MicroError):
    """Thiếu biến môi trường bắt buộc: người dùng phải cung cấp (CLI hỏi, web có form) rồi chạy lại."""

    def __init__(self, workspace: Path, missing: list[str], required: dict[str, list[str]]):
        self.workspace, self.missing, self.required = Path(workspace), missing, required
        where = "; ".join(f"{name} (dùng ở {', '.join(required.get(name, []))})" for name in missing)
        super().__init__(f"Thiếu biến môi trường bắt buộc: {where}. Cung cấp giá trị trong {self.workspace / '.env'} "
                         "(dòng TÊN=giá trị) hoặc đặt biến môi trường rồi chạy lại.")


class MicroArtifacts(Artifacts):
    """<workspace>/.raac/micro/ (dùng lại cách ghi nguyên tử và .gitignore của pre_executor)."""

    def __init__(self, workspace: Path):
        super().__init__(workspace)
        self.folder = self.workspace / ".raac" / "micro"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_plan(sources: Artifacts) -> dict:
    state = pe_gate.state(sources, "project_manager")
    if state != "approved":
        raise MicroError(f"tasks.json chưa sẵn sàng (flow project_manager: {state}); chạy và approve project_manager "
                         "trước")
    return sources.read_json("tasks.json")


def find_task(plan: dict, task_id: str) -> dict:
    for task in plan.get("tasks", []):
        if task.get("id") == task_id:
            return task
    known = ", ".join(task.get("id", "?") for task in plan.get("tasks", []))
    raise MicroError(f"Không có task {task_id} trong tasks.json. Các task có: {known}")


def files_changed(diff: str | None) -> list[str]:
    """Đường dẫn file trong unified diff MAS trả về (dòng +++ b/...; file bị xóa lấy từ --- a/...)."""
    found = []
    for line in (diff or "").splitlines():
        match = re.match(r"^\+\+\+ b/(.+)$", line) or re.match(r"^--- a/(.+)$", line)
        if match and match.group(1) not in found:
            found.append(match.group(1).strip())
    return found


def handoffs(progress: dict, plan: dict, task: dict) -> list[dict]:
    titles = {item["id"]: item.get("title", "") for item in plan.get("tasks", [])}
    notes = []
    for dep in task.get("depends_on", []):
        entry = progress["tasks"].get(dep)
        if entry and entry.get("status") == "passed":
            notes.append({"id": dep, "title": titles.get(dep, ""), "level": entry.get("level"),
                          "files_changed": entry.get("files_changed", [])})
    return notes


def run_test_command(workspace: Path, command: str, timeout: int, env: dict | None = None) -> dict:
    """Chạy test_command ở gốc workspace với env đã dò; không ném lỗi, trả kết quả để ghi lại."""
    started = _now()
    try:
        done = subprocess.run(command, shell=True, cwd=workspace, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout, env=env)
        output = (done.stdout or "") + (done.stderr or "")
        return {"command": command, "exit_code": done.returncode, "passed": done.returncode == 0,
                "started_at": started, "output_tail": output[-OUTPUT_TAIL:]}
    except subprocess.TimeoutExpired:
        return {"command": command, "exit_code": None, "passed": False, "started_at": started,
                "output_tail": f"quá {timeout} giây"}


async def run_task(workspace: Path, task_id: str, level: str, *, mas, force=False, gate=True, gate_timeout=1800,
                   test_runner=run_test_command, detect=None, topology=None, allow_missing_env=False) -> dict:
    """mas(workspace, requirement, level) -> record của MAS (status, verdict, run_id, diff, usage, ...)."""
    if level not in LEVELS:
        raise MicroError(f"Level phải là một trong {', '.join(LEVELS)}")
    workspace = Path(workspace).resolve()
    sources, store = Artifacts(workspace), MicroArtifacts(workspace)
    plan = load_plan(sources)
    task = find_task(plan, task_id)
    progress = store.read_json("progress.json") or {"tasks": {}}
    pending = [dep for dep in task.get("depends_on", [])
               if (progress["tasks"].get(dep) or {}).get("status") != "passed"]
    if pending and not force:
        raise MicroError(f"{task_id} phụ thuộc {', '.join(pending)} chưa passed; chạy các task đó trước "
                         "(hoặc thêm --force)")

    env_check = envvars.check(workspace)
    if env_check["missing"] and not allow_missing_env:
        raise MissingEnvError(workspace, env_check["missing"], env_check["required"])
    contract = plan.get("global_runtime_contract") or {}
    resolved = toolchains.resolve(contract, detect() if detect else toolchains.detect_all(max_age=60))
    store.write_json("toolchain.json", resolved)
    requirement = render_requirement(task, plan, handoffs(progress, plan, task), resolved, env_check)
    store.write_text(f"{task_id}/requirement.md", requirement)
    started = _now()
    with envvars.exported(workspace):  # giá trị .env cho các lệnh MAS chạy, gỡ ra khi xong
        record = await (mas(workspace, requirement, level, topology=topology) if topology
                        else mas(workspace, requirement, level))
    verdict = record.get("verdict")
    gate_result = None
    command = contract.get("test_command", "")
    if gate and verdict == "PASS" and command:
        gate_result = await asyncio.to_thread(test_runner, workspace, command, gate_timeout,
                                              toolchains.environment(resolved, envvars.environment(workspace)))
    passed = verdict == "PASS" and (gate_result is None or gate_result["passed"])

    attempt = {"level": level, "topology": topology, "run_id": record.get("run_id"), "status": record.get("status"), "verdict": verdict,
               "stop_reason": record.get("stop_reason"), "started_at": started, "finished_at": _now(),
               "usage": record.get("usage"), "files_changed": files_changed(record.get("diff")),
               "gate": gate_result or {"skipped": "MAS không PASS" if verdict != "PASS" else
                                       ("tắt bằng --no-gate" if not gate else "tasks.json không có test_command")},
               "forced_with_pending": pending,
               "env_vars": {"provided": sorted(env_check["provided"]), "missing": env_check["missing"]},
               "toolchain": {tool: item.get("version") for tool, item in resolved["selected"].items()}}
    entry = progress["tasks"].get(task_id) or {"title": task["title"], "attempts": []}
    entry["attempts"].append(attempt)
    entry.update(status="passed" if passed else "failed", level=level, run_id=attempt["run_id"],
                 files_changed=attempt["files_changed"] or entry.get("files_changed", []), updated_at=attempt["finished_at"])
    progress["tasks"][task_id] = entry
    store.write_json("progress.json", progress)
    return {"task_id": task_id, "passed": passed, "attempt": attempt,
            "requirement_path": str(store.path(f"{task_id}/requirement.md")),
            "progress_path": str(store.path("progress.json"))}


def status_rows(workspace: Path) -> list[dict]:
    """Mọi task theo execution_order kèm trạng thái trong progress.json (chưa chạy = pending)."""
    workspace = Path(workspace).resolve()
    sources, store = Artifacts(workspace), MicroArtifacts(workspace)
    plan = sources.read_json("tasks.json") or {}
    progress = (store.read_json("progress.json") or {"tasks": {}})["tasks"]
    by_id = {task["id"]: task for task in plan.get("tasks", [])}
    order = plan.get("execution_order") or list(by_id)
    rows = []
    for task_id in order:
        entry = progress.get(task_id) or {}
        rows.append({"id": task_id, "title": by_id.get(task_id, {}).get("title", ""),
                     "status": entry.get("status", "pending"), "level": entry.get("level"),
                     "run_id": entry.get("run_id"), "attempts": len(entry.get("attempts", []))})
    return rows


# ---------------------------------------------------------------- chạy cả chuỗi
async def run_all(workspace: Path, *, level: str, mas, log=print, **options) -> list[dict]:
    """Chạy lần lượt các task chưa passed theo execution_order ở cùng một level; dừng ở task đầu tiên fail."""
    workspace = Path(workspace).resolve()
    plan = load_plan(Artifacts(workspace))
    progress = (MicroArtifacts(workspace).read_json("progress.json") or {"tasks": {}})["tasks"]
    order = plan.get("execution_order") or [task["id"] for task in plan.get("tasks", [])]
    results = []
    for task_id in order:
        if (progress.get(task_id) or {}).get("status") == "passed":
            continue
        log(f"▶ {task_id}")
        result = await run_task(workspace, task_id, level, mas=mas, **options)
        results.append(result)
        if not result["passed"]:
            log(f"Dừng: {task_id} fail")
            break
    return results
