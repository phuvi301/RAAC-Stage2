"""Vòng lặp điều phối Macro -> RA -> Controller -> MAS (L1/L2/L3/L4) -> Task Gate."""

import asyncio
import inspect
import os
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from raac import mas_cli, toolchains
from raac.collaboration.levels import PROFILE_LEVELS
from raac.harness.layer1_lifecycle import ApprovalDecision
from raac.pre_executor.artifacts import Artifacts
from raac.pre_executor.runtime import PROJECT
from raac.ra import analyze as ra_analyze
from raac.ra.cli import RaArtifacts, run_analyze
from raac.registry.loader import load_registry

from . import envvars
from .config import OrchestrationConfig, load_config
from .context import (
    build_micro_prompt,
    build_micro_task_artifact,
    extract_handoff,
    macro_acceptance_criteria,
    snapshot_repo,
    workspace_digest_hash,
    workspace_digests,
)
from .controller import decide
from .gate import (
    TaskGateResult,
    active_step_subdirs,
    mas_test_spec,
    run_task_gate,
    should_run_full_regression,
    try_reuse_tester_gate,
)
from .store import (
    OrchestrationArtifacts,
    OrchestrationState,
    TaskAttempt,
    build_orchestration_provenance,
    macro_only_usage,
    sha256_file,
    utc_now_iso,
)


class MissingEnvError(ValueError):
    """Thiếu biến môi trường bắt buộc (placeholder không mặc định trong cấu hình dự án): người dùng phải cung cấp
    (CLI hỏi, web có form) trong <workspace>/.env hoặc biến môi trường rồi chạy lại."""

    def __init__(self, workspace: Path, missing: list[str], required: dict[str, list[str]]):
        self.workspace, self.missing, self.required = Path(workspace), missing, required
        where = "; ".join(f"{name} (dùng ở {', '.join(required.get(name, []))})" for name in missing)
        super().__init__(f"Thiếu biến môi trường bắt buộc: {where}. Cung cấp giá trị trong {self.workspace / '.env'} "
                         "(dòng TÊN=giá trị) hoặc đặt biến môi trường rồi chạy lại.")


def _accepted_kwargs(fn, extra: dict[str, Any]) -> dict[str, Any]:
    """Chỉ truyền các kwarg bổ sung mà callable nhận (giữ tương thích với mock/fake đơn giản trong test)."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return extra
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return extra
    return {k: v for k, v in extra.items() if k in params}


def _prior_task_files(store: OrchestrationArtifacts, state: OrchestrationState, current_task_id: str) -> set[str]:
    """Tập file đã được các task trước đó tạo/sửa/xóa để nhận diện thay đổi có rủi ro hồi quy."""
    prior_ids = [
        tid for tid in state.execution_order
        if tid != current_task_id and state.tasks[tid].status == "passed"
    ]
    files: set[str] = set()
    for note in store.load_handoffs(prior_ids):
        files.update(note.changed_files)
        files.update(note.deleted_files)
    return files


def _changed_files_between(before: Mapping[str, str], after: Mapping[str, str]) -> list[str]:
    changed = {p for p, h in after.items() if before.get(p) != h}
    changed.update(p for p in before if p not in after)
    return sorted(changed)


def _dirty_files_since_last_full_gate(
    store: OrchestrationArtifacts,
    state: OrchestrationState,
    current_task_id: str,
    current_changed: Sequence[str],
) -> list[str]:
    """Hợp các file đã đổi từ sau lần full-gate toàn bộ gói gần nhất (dùng cho mốc `periodic_every_N`)."""
    dirty: set[str] = set(current_changed)
    order = state.execution_order
    pos = order.index(current_task_id) if current_task_id in order else len(order)
    for prev_id in reversed(order[:pos]):
        rec = state.tasks.get(prev_id)
        if rec is None or rec.status != "passed":
            continue
        gr = rec.gate_result or {}
        summary = str(gr.get("summary") or "")
        ran_all_existing = (
            gr.get("passed") is True
            and "bỏ qua gói không đổi" not in summary
            and (
                gr.get("status") == "completed"
                or (gr.get("status") == "reused_from_tester" and "full-suite" in summary)
            )
        )
        if ran_all_existing:
            break
        note = store.load_handoff(prev_id)
        if note is not None:
            dirty.update(note.changed_files)
            dirty.update(note.deleted_files)
    return sorted(dirty)


async def _evaluate_task_gate(
    workspace: Path,
    task: dict[str, Any],
    runtime_contract: dict[str, Any],
    mas_record: dict[str, Any],
    store: OrchestrationArtifacts,
    state: OrchestrationState,
    cfg: OrchestrationConfig,
    *,
    before_digests: Mapping[str, str],
    initial_mas_subs: set[str | None] | None,
    gate_fn,
    gate_environment: dict[str, str],
    approval_handler,
) -> tuple[TaskGateResult, dict[str, str]]:
    """Tái sử dụng kết quả Tester nếu đủ điều kiện, ngược lại chạy Task Gate với lọc gói & chính sách hồi quy."""
    tid = str(task["id"])
    after_digests = workspace_digests(workspace)
    changed_files = _changed_files_between(before_digests, after_digests)
    prior_files = _prior_task_files(store, state, tid)
    task_index = state.execution_order.index(tid) if tid in state.execution_order else 0
    full_suite_required, all_packages, gate_reason = should_run_full_regression(
        cfg.task_gate,
        task_kind=str(task.get("kind") or "feature"),
        task_index=task_index,
        total_tasks=len(state.execution_order),
        changed_files=changed_files,
        prior_files=prior_files,
    )
    gate_changed_files = (
        _dirty_files_since_last_full_gate(store, state, tid, changed_files)
        if gate_reason.startswith("periodic_every_")
        else changed_files
    )
    reused = try_reuse_tester_gate(
        workspace,
        runtime_contract,
        mas_record,
        workspace_sha256=workspace_digest_hash(after_digests),
        config=cfg.task_gate,
        full_suite_required=full_suite_required,
        all_packages=all_packages,
        target_paths=task.get("target_paths"),
        changed_files=gate_changed_files,
        initial_mas_subs=initial_mas_subs,
    )
    if reused is not None:
        return reused, after_digests

    gate_extra = _accepted_kwargs(gate_fn, {
        "env": gate_environment,
        "target_paths": task.get("target_paths"),
        "changed_files": gate_changed_files,
        "full_regression": all_packages,
    })
    gate_res = await gate_fn(
        workspace,
        runtime_contract,
        config=cfg.task_gate,
        approval_handler=approval_handler,
        task_id=tid,
        **gate_extra,
    )
    return gate_res, workspace_digests(workspace)


async def auto_approve_handler(request: dict[str, Any]) -> ApprovalDecision:
    return ApprovalDecision(
        invocation_id=request["invocation_id"],
        revision=request["revision"],
        operation_id=request["operation_id"],
        arguments_hash=request["arguments_hash"],
        approve=True,
    )


def _emit(callback: Callable[[dict[str, Any]], None] | None, event: str, **payload: Any) -> None:
    if callback is not None:
        callback({"event": event, **payload})


async def _ensure_required_env(
    workspace: Path,
    *,
    task_id: str,
    allow_missing_env: bool = False,
    env_handler=None,
    on_task_event=None,
) -> dict[str, Any]:
    """Kiểm tra biến môi trường bắt buộc; nếu thiếu và có `env_handler` (vd. WebUI) thì tạm dừng chờ người dùng điền."""
    env_check = envvars.check(workspace)
    if env_check["missing"] and not allow_missing_env:
        if env_handler is not None:
            _emit(
                on_task_event,
                "task_env_required",
                task_id=task_id,
                missing=list(env_check["missing"]),
                required=dict(env_check["required"]),
            )
            res = env_handler(workspace, env_check, task_id=task_id)
            if inspect.isawaitable(res):
                await res
            env_check = envvars.check(workspace)
        if env_check["missing"]:
            raise MissingEnvError(workspace, env_check["missing"], env_check["required"])
    return env_check


def _write_summary(workspace: Path, store: OrchestrationArtifacts, state: OrchestrationState,
                   pre_artifacts: Artifacts) -> Path:
    return store.write_summary(
        state,
        macro_usage=macro_only_usage(pre_artifacts),
        ra_usage=RaArtifacts(workspace).usage_total(),
    )


def _prepare(
    workspace: Path,
    *,
    config: OrchestrationConfig | None,
    config_path: Path | None,
    force_level: str | None,
    project: Path,
    enforce_provenance: bool,
    allow_config_changes: bool = False,
) -> tuple[Path, OrchestrationConfig, Artifacts, dict[str, Any], OrchestrationArtifacts, OrchestrationState]:
    root = Path(workspace).resolve()
    effective_cfg_path = Path(config_path) if config_path else (project / "configs/orchestration.yaml")
    cfg = config or load_config(effective_cfg_path)
    pre = Artifacts(root)
    ra_analyze.require_macro_approved(pre)
    tasks_path = pre.path("tasks.json")
    tasks_data = pre.read_json("tasks.json")
    if tasks_data is None:
        raise ValueError(f"Chưa có tasks.json trong {pre.folder}")
    if not isinstance(tasks_data, dict):
        raise TypeError(f"tasks.json phải là JSON object trong {pre.folder}")

    tasks_sha = sha256_file(tasks_path)
    registry = load_registry(project / "registry")
    effective = {
        "orchestration": cfg.model_dump(),
        "force_level": force_level,
        "tasks_sha256": tasks_sha,
    }
    provenance = build_orchestration_provenance(project, registry, effective_cfg_path, effective)
    store = OrchestrationArtifacts(root)
    state = store.init_or_load(
        tasks_data, tasks_sha, provenance, force_level=force_level, enforce_provenance=enforce_provenance,
        allow_config_changes=allow_config_changes,
    )
    return root, cfg, pre, tasks_data, store, state


async def _execute_task(
    workspace: Path,
    task: dict[str, Any],
    tasks_data: dict[str, Any],
    pre: Artifacts,
    store: OrchestrationArtifacts,
    state: OrchestrationState,
    cfg: OrchestrationConfig,
    *,
    force_level: str | None = None,
    topology: str | None = None,
    hub_mode: str | None = None,
    model: str | None = None,
    ra_model: str | None = None,
    role_models: Mapping[str, str] | None = None,
    approval_handler=None,
    event_handler=None,
    on_task_event=None,
    run_ra=None,
    run_mas=None,
    run_gate=None,
    detect=None,
    allow_missing_env: bool = False,
    env_handler=None,
    always_run_ra: bool = False,
) -> dict[str, Any]:
    """always_run_ra: vẫn gọi Requirement Analyzer khi ép L1/L3; L2/L4 luôn chạy RA (cần profile)."""
    tid = str(task["id"])
    rec = state.tasks[tid]
    effective_model = model or cfg.model or None
    effective_ra_model = ra_model or effective_model

    # Biến môi trường bắt buộc: kiểm trước cả RA để không tốn token khi còn thiếu (hoặc chờ WebUI điền).
    env_check = await _ensure_required_env(
        workspace,
        task_id=tid,
        allow_missing_env=allow_missing_env,
        env_handler=env_handler,
        on_task_event=on_task_event,
    )

    ra_store = RaArtifacts(workspace)
    ra_data = (ra_store.read_json("requirement_profile.json") or {}).get("profiles", {})
    existing_entry = ra_data.get(tid)
    fresh_entry = existing_entry if (existing_entry is not None and not ra_analyze.stale(pre, existing_entry, tid)) else None

    if force_level is not None and force_level not in PROFILE_LEVELS and not always_run_ra:
        # Đang ép level: không đốt token gọi LLM RA; nếu đã có profile còn mới trên đĩa thì tái sử dụng miễn phí.
        profile_entry = fresh_entry
        _emit(on_task_event, "task_ra_skipped", task_id=tid, force_level=force_level, reason="force_level")
    else:
        profile_entry = existing_entry
        if profile_entry is None or ra_analyze.stale(pre, profile_entry, tid):
            _emit(on_task_event, "task_ra_started", task_id=tid)
            ra_fn = run_ra or (lambda ws, t_id, **kw: run_analyze(ws, t_id, observe="none", write=lambda _: None, **kw))
            try:
                await ra_fn(workspace, tid, model=effective_ra_model)
            except asyncio.CancelledError:
                rec.status = "failed"
                rec.error = "cancelled"
                store.save_state(state)
                _write_summary(workspace, store, state, pre)
                _emit(on_task_event, "task_failed", task_id=tid, error="cancelled", mas_run_id=rec.mas_run_id)
                raise
            except Exception as exc:
                missing = f"{type(exc).__name__}: {exc}"
            else:
                ra_data = (ra_store.read_json("requirement_profile.json") or {}).get("profiles", {})
                profile_entry = ra_data.get(tid)
                missing = None if profile_entry is not None else "Requirement Analyzer saved no profile"
            if missing is not None:
                # No profile, no run: L2/L4 pick roles from it and the controller picks the level from it.
                err = f"requirement_profile_missing: {missing}"
                rec.status = "failed"
                rec.error = err
                store.save_state(state)
                _write_summary(workspace, store, state, pre)
                _emit(on_task_event, "task_failed", task_id=tid, error=err, mas_run_id=rec.mas_run_id)
                return {"task_id": tid, "status": "failed", "error": err}
        _emit(on_task_event, "task_ra_completed", task_id=tid, profile=profile_entry["profile"])

    decision = decide(
        profile_entry["profile"] if profile_entry is not None else None,
        cfg.controller,
        force_level=force_level,
        topology_override=topology,
        hub_mode_override=hub_mode,
    )
    _emit(on_task_event, "task_decided", task_id=tid, decision=decision.model_dump())

    snap = snapshot_repo(
        workspace,
        task.get("target_paths") or [],
        max_tree_entries=cfg.snapshot.max_tree_entries,
        max_target_files=cfg.snapshot.max_target_files,
    )
    handoffs = store.load_handoffs(task.get("depends_on") or [])
    resolved = toolchains.resolve(tasks_data.get("global_runtime_contract") or {},
                                  detect() if detect else toolchains.detect_all(max_age=60))
    store.write_json("toolchain.json", resolved)
    prompt = build_micro_prompt(
        task, tasks_data, repo_snapshot=snap, dependency_handoffs=handoffs,
        decision=decision, profile_entry=profile_entry, toolchain=resolved, env_check=env_check,
        workspace=workspace,
    )
    task_artifact = build_micro_task_artifact(
        task, tasks_data, repo_snapshot=snap, dependency_handoffs=handoffs,
        toolchain=resolved, env_check=env_check, context_dir=workspace,
    )
    store.write_text(f"prompts/{tid}.md", prompt)
    attempt_extra = {
        "toolchain": {tool: item.get("version") for tool, item in resolved["selected"].items()},
        "env_vars": {"provided": sorted(env_check["provided"]), "missing": env_check["missing"]},
    }

    started_at = utc_now_iso()
    attempt_no = len(rec.attempts) + 1
    rec.status = "running"
    rec.profile = list(decision.profile) or None
    rec.decision = decision.model_dump()
    rec.error = None
    store.save_state(state)

    _emit(on_task_event, "task_mas_started", task_id=tid, level=decision.level, topology=decision.topology)
    mas_fn = run_mas or mas_cli.run_local
    gate_fn = run_gate or run_task_gate

    mas_record: dict[str, Any] = {}
    gate_res: TaskGateResult | None = None
    started_run_id: list[str] = []

    def _capture_run(info: dict) -> None:
        rid = info.get("run_id") if isinstance(info, dict) else None
        if rid:
            started_run_id.append(str(rid))

    before_digests = workspace_digests(workspace)
    runtime_contract = tasks_data.get("global_runtime_contract") or {}
    initial_mas_subs = active_step_subdirs(runtime_contract, workspace, target_paths=task.get("target_paths"))
    mas_extra = _accepted_kwargs(mas_fn, {
        "test_spec": mas_test_spec(
            runtime_contract, workspace, target_paths=task.get("target_paths"),
        ),
        "role_models": dict(role_models) if role_models else None,
        "acceptance_criteria": macro_acceptance_criteria(task, tasks_data),
        "run_handler": _capture_run,
        "task_artifact": task_artifact,
        "requirement_profile": profile_entry,
    })
    try:
        with envvars.exported(workspace, toolchain=resolved):
            gate_environment = dict(os.environ)
            mas_record = await mas_fn(
                workspace,
                prompt,
                topology=decision.topology or "chain",
                approval_handler=approval_handler,
                level=decision.level,
                stream=bool(event_handler),
                event_handler=event_handler,
                model=effective_model,
                hub=decision.hub_mode,
                **mas_extra,
            )
        mas_ok = mas_record.get("status") == "completed" and mas_record.get("verdict") == "PASS"
        if not mas_ok:
            err = str(mas_record.get("stop_reason") or mas_record.get("status") or "mas_failed")
            rec.status = "failed"
            rec.mas_run_id = mas_record.get("run_id")
            rec.error = err
            rec.attempts.append(TaskAttempt(
                attempt=attempt_no, started_at=started_at, finished_at=utc_now_iso(),
                profile=decision.profile, decision=decision.model_dump(),
                mas_run_id=mas_record.get("run_id"), mas_status=mas_record.get("status"),
                mas_verdict=mas_record.get("verdict"), gate_result=None,
                usage=mas_record.get("usage"), error=err, **attempt_extra,
            ))
            store.save_state(state)
            _write_summary(workspace, store, state, pre)
            _emit(on_task_event, "task_failed", task_id=tid, error=err, mas_run_id=rec.mas_run_id)
            return {"task_id": tid, "status": "failed", "error": err, "decision": decision.model_dump()}

        _emit(on_task_event, "task_gate_started", task_id=tid)
        gate_res, after_digests = await _evaluate_task_gate(
            workspace,
            task,
            runtime_contract,
            mas_record,
            store,
            state,
            cfg,
            before_digests=before_digests,
            initial_mas_subs=initial_mas_subs,
            gate_fn=gate_fn,
            gate_environment=gate_environment,
            approval_handler=approval_handler,
        )
        gate_dict = gate_res.model_dump()
        rec.mas_run_id = mas_record.get("run_id")
        rec.gate_result = gate_dict
        if not gate_res.passed:
            err = gate_res.summary or "task_gate_failed"
            rec.status = "failed"
            rec.error = err
            rec.attempts.append(TaskAttempt(
                attempt=attempt_no, started_at=started_at, finished_at=utc_now_iso(),
                profile=decision.profile, decision=decision.model_dump(),
                mas_run_id=mas_record.get("run_id"), mas_status=mas_record.get("status"),
                mas_verdict=mas_record.get("verdict"), gate_result=gate_dict,
                usage=mas_record.get("usage"), error=err, **attempt_extra,
            ))
            store.save_state(state)
            _write_summary(workspace, store, state, pre)
            _emit(on_task_event, "task_failed", task_id=tid, error=err, mas_run_id=rec.mas_run_id)
            return {"task_id": tid, "status": "failed", "error": err, "decision": decision.model_dump()}

        note = extract_handoff(
            task, mas_record, decision, gate_dict,
            before_digests=before_digests, after_digests=after_digests,
        )
        store.save_handoff(note)
        rec.status = "passed"
        rec.error = None
        rec.attempts.append(TaskAttempt(
            attempt=attempt_no, started_at=started_at, finished_at=utc_now_iso(),
            profile=decision.profile, decision=decision.model_dump(),
            mas_run_id=mas_record.get("run_id"), mas_status=mas_record.get("status"),
            mas_verdict=mas_record.get("verdict"), gate_result=gate_dict,
            usage=mas_record.get("usage"), error=None, **attempt_extra,
        ))
        store.save_state(state)
        _write_summary(workspace, store, state, pre)
        _emit(on_task_event, "task_passed", task_id=tid, level=decision.level, mas_run_id=rec.mas_run_id)
        return {"task_id": tid, "status": "passed", "mas_run_id": rec.mas_run_id, "decision": decision.model_dump()}
    except asyncio.CancelledError:
        run_id = mas_record.get("run_id") or (started_run_id[-1] if started_run_id else None)
        rec.status = "failed"
        rec.mas_run_id = run_id or rec.mas_run_id
        rec.error = "cancelled"
        rec.attempts.append(TaskAttempt(
            attempt=attempt_no, started_at=started_at, finished_at=utc_now_iso(),
            profile=decision.profile, decision=decision.model_dump(),
            mas_run_id=run_id, mas_status="cancelled",
            mas_verdict=mas_record.get("verdict"),
            gate_result=gate_res.model_dump() if gate_res else None,
            usage=mas_record.get("usage"), error="cancelled", **attempt_extra,
        ))
        store.save_state(state)
        _write_summary(workspace, store, state, pre)
        _emit(on_task_event, "task_failed", task_id=tid, error="cancelled", mas_run_id=rec.mas_run_id)
        raise
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        run_id = mas_record.get("run_id") or (started_run_id[-1] if started_run_id else None)
        rec.status = "failed"
        rec.mas_run_id = run_id or rec.mas_run_id
        rec.error = err
        rec.attempts.append(TaskAttempt(
            attempt=attempt_no, started_at=started_at, finished_at=utc_now_iso(),
            profile=decision.profile, decision=decision.model_dump(),
            mas_run_id=run_id, mas_status=mas_record.get("status") or "error",
            mas_verdict=mas_record.get("verdict"),
            gate_result=gate_res.model_dump() if gate_res else None,
            usage=mas_record.get("usage"), error=err, **attempt_extra,
        ))
        store.save_state(state)
        _write_summary(workspace, store, state, pre)
        _emit(on_task_event, "task_failed", task_id=tid, error=err, mas_run_id=rec.mas_run_id)
        raise


def _result_payload(status: str, state: OrchestrationState, store: OrchestrationArtifacts, *,
                    failed_task: str | None = None, reason: str | None = None) -> dict[str, Any]:
    completed = [tid for tid in state.execution_order if state.tasks[tid].status == "passed"]
    return {
        "status": status,
        "failed_task": failed_task,
        "reason": reason,
        "completed_tasks": completed,
        "total_tasks": len(state.execution_order),
        "state_path": str(store.path(store.STATE_FILE)),
        "summary_path": str(store.path(store.SUMMARY_FILE)),
    }


async def run_single_task(
    workspace: Path,
    task_id: str,
    *,
    config: OrchestrationConfig | None = None,
    config_path: Path | None = None,
    force_level: str | None = None,
    topology: str | None = None,
    hub_mode: str | None = None,
    model: str | None = None,
    ra_model: str | None = None,
    role_models: Mapping[str, str] | None = None,
    approval_handler=None,
    auto_approve: bool = False,
    event_handler=None,
    on_task_event=None,
    run_ra=None,
    run_mas=None,
    run_gate=None,
    detect=None,
    allow_missing_env: bool = False,
    env_handler=None,
    always_run_ra: bool = False,
    project: Path = PROJECT,
) -> dict[str, Any]:
    root, cfg, pre, tasks_data, store, state = _prepare(
        workspace, config=config, config_path=config_path, force_level=force_level,
        project=project, enforce_provenance=False,
    )
    by_id = {str(item["id"]): item for item in tasks_data.get("tasks", [])}
    if task_id not in by_id or task_id not in state.tasks:
        raise ValueError(f"Không tìm thấy task {task_id} trong tasks.json")
    effective_approval = approval_handler or (auto_approve_handler if auto_approve else None)
    return await _execute_task(
        root, by_id[task_id], tasks_data, pre, store, state, cfg,
        force_level=force_level, topology=topology, hub_mode=hub_mode,
        model=model, ra_model=ra_model, role_models=role_models,
        approval_handler=effective_approval, event_handler=event_handler, on_task_event=on_task_event,
        run_ra=run_ra, run_mas=run_mas, run_gate=run_gate,
        detect=detect, allow_missing_env=allow_missing_env, env_handler=env_handler,
        always_run_ra=always_run_ra,
    )


async def run_pipeline(
    workspace: Path,
    *,
    config: OrchestrationConfig | None = None,
    config_path: Path | None = None,
    force_level: str | None = None,
    topology: str | None = None,
    hub_mode: str | None = None,
    model: str | None = None,
    ra_model: str | None = None,
    role_models: Mapping[str, str] | None = None,
    retry_failed: bool = False,
    allow_config_changes: bool = False,
    skip_tasks: Sequence[str] = (),
    approval_handler=None,
    auto_approve: bool = False,
    event_handler=None,
    on_task_event=None,
    run_ra=None,
    run_mas=None,
    run_gate=None,
    detect=None,
    allow_missing_env: bool = False,
    env_handler=None,
    always_run_ra: bool = False,
    project: Path = PROJECT,
) -> dict[str, Any]:
    root, cfg, pre, tasks_data, store, state = _prepare(
        workspace, config=config, config_path=config_path, force_level=force_level,
        project=project, enforce_provenance=True,
        allow_config_changes=allow_config_changes,
    )
    effective_approval = approval_handler or (auto_approve_handler if auto_approve else None)
    skip_set = set(skip_tasks)

    _emit(on_task_event, "pipeline_started", execution_order=list(state.execution_order))
    while True:
        by_id = {str(item["id"]): item for item in tasks_data.get("tasks", [])}
        tid = next(
            (item_id for item_id in state.execution_order if state.tasks[item_id].status not in {"passed", "skipped"}),
            None,
        )
        if tid is None:
            break
        rec = state.tasks[tid]
        if tid in skip_set:
            rec.status = "skipped"
            rec.error = None
            store.save_state(state)
            _write_summary(root, store, state, pre)
            _emit(on_task_event, "task_skipped", task_id=tid)
            continue
        blocked = [dep for dep in rec.depends_on if dep in state.tasks and state.tasks[dep].status == "failed"]
        if blocked:
            summary_path = _write_summary(root, store, state, pre)
            _ = summary_path
            res = _result_payload("failed", state, store, failed_task=blocked[0], reason="blocked_by_dependency")
            _emit(on_task_event, "pipeline_finished", **res)
            return res
        if rec.status == "failed" and not retry_failed:
            _write_summary(root, store, state, pre)
            res = _result_payload("failed", state, store, failed_task=tid, reason="stopped_on_failed_task")
            _emit(on_task_event, "pipeline_finished", **res)
            return res

        outcome = await _execute_task(
            root, by_id[tid], tasks_data, pre, store, state, cfg,
            force_level=force_level, topology=topology, hub_mode=hub_mode,
            model=model, ra_model=ra_model, role_models=role_models,
            approval_handler=effective_approval, event_handler=event_handler, on_task_event=on_task_event,
            run_ra=run_ra, run_mas=run_mas, run_gate=run_gate,
            detect=detect, allow_missing_env=allow_missing_env, env_handler=env_handler,
            always_run_ra=always_run_ra,
        )
        if outcome["status"] != "passed":
            res = _result_payload("failed", state, store, failed_task=tid, reason=outcome.get("error"))
            _emit(on_task_event, "pipeline_finished", **res)
            return res

    _write_summary(root, store, state, pre)
    res = _result_payload("completed", state, store)
    _emit(on_task_event, "pipeline_finished", **res)
    return res


async def rerun_gate(
    workspace: Path,
    task_id: str,
    *,
    config: OrchestrationConfig | None = None,
    config_path: Path | None = None,
    approval_handler=None,
    auto_approve: bool = False,
    run_gate=None,
    detect=None,
    env_handler=None,
    allow_missing_env: bool = False,
    on_task_event=None,
    project: Path = PROJECT,
) -> dict[str, Any]:
    """Chạy lại riêng Task Gate cho task có lần chạy MAS gần nhất đã PASS (vd. gate lỗi cấu hình/môi trường), không
    gọi lại MAS. Kết quả gate ghi đè vào lần chạy đó; pass thì task thành passed và lưu ghi chú bàn giao (diff lấy từ
    results/<run_id>/result.json nếu có)."""
    import json

    from .controller import LevelDecision

    root, cfg, pre, tasks_data, store, state = _prepare(
        workspace, config=config, config_path=config_path, force_level=None,
        project=project, enforce_provenance=False,
    )
    rec = state.tasks.get(task_id)
    if rec is None or not rec.attempts:
        raise ValueError(f"Task {task_id} chưa có lần chạy MAS nào")
    attempt = rec.attempts[-1]
    if attempt.mas_status != "completed" or attempt.mas_verdict != "PASS":
        raise ValueError(f"Lần chạy MAS gần nhất của {task_id} không PASS ({attempt.mas_verdict or attempt.mas_status}); "
                         "phải chạy lại cả task")
    task = next((item for item in tasks_data.get("tasks", []) if str(item.get("id")) == task_id), None)
    if task is None:
        raise ValueError(f"Không tìm thấy task {task_id} trong tasks.json")
    if env_handler is not None:
        await _ensure_required_env(
            root,
            task_id=task_id,
            allow_missing_env=allow_missing_env,
            env_handler=env_handler,
            on_task_event=on_task_event,
        )
    resolved = toolchains.resolve(tasks_data.get("global_runtime_contract") or {},
                                  detect() if detect else toolchains.detect_all(max_age=60))
    effective_approval = approval_handler or (auto_approve_handler if auto_approve else None)
    gate_fn = run_gate or run_task_gate
    gate_extra = _accepted_kwargs(gate_fn, {
        "env": toolchains.environment(resolved, envvars.environment(root)),
        "target_paths": task.get("target_paths"),
    })
    gate_res = await gate_fn(
        root, tasks_data.get("global_runtime_contract") or {}, config=cfg.task_gate,
        approval_handler=effective_approval, task_id=task_id,
        **gate_extra,
    )
    gate_dict = gate_res.model_dump()
    attempt.gate_result, attempt.finished_at = gate_dict, utc_now_iso()
    rec.gate_result = gate_dict
    if gate_res.passed:
        record = {"run_id": attempt.mas_run_id, "verdict": attempt.mas_verdict, "diff": ""}
        result_file = project / "results" / str(attempt.mas_run_id) / "result.json"
        if attempt.mas_run_id and result_file.is_file():
            record.update({k: v for k, v in json.loads(result_file.read_text(encoding="utf-8")).items()
                           if k in ("diff", "stop_reason")})
        store.save_handoff(extract_handoff(task, record, LevelDecision.model_validate(attempt.decision), gate_dict))
        rec.status, rec.error, attempt.error = "passed", None, None
    else:
        rec.status = "failed"
        rec.error = attempt.error = gate_res.summary or "task_gate_failed"
    store.save_state(state)
    _write_summary(root, store, state, pre)
    return {"task_id": task_id, "status": rec.status, "gate": gate_dict, "mas_run_id": attempt.mas_run_id}


L3_RESUME_ORDER = ("analyst", "planner", "coder", "tester", "reviewer")


def _load_source_run_artifacts(run_id: str, results_dir: Path) -> dict[str, Any]:
    """Đọc dữ liệu các role đã hoàn tất của một run L3 từ result.json và/hoặc llm.jsonl (hỗ trợ cả run bị Stop)."""
    import json

    run_dir = Path(results_dir) / run_id
    result_file = run_dir / "result.json"
    log_file = run_dir / "llm.jsonl"
    if not result_file.is_file() and not log_file.is_file():
        raise ValueError(f"Không tìm thấy dữ liệu của run {run_id}")

    data: dict[str, Any] = {
        "level": None, "topology": None, "status": None, "verdict": None, "stop_reason": None,
        "spec": None, "ac_catalog": None, "plan": None,
        "patch": None, "patch_hash": None, "diff": "",
        "coder_evidence": [], "coder_summary": None, "coder_report": None, "repository_changes": [],
        "test_report": None, "review_report": None,
        "completed_roles": set(), "last_started_role": None, "failed_role": None,
    }
    if result_file.is_file():
        try:
            raw = json.loads(result_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if isinstance(raw, dict):
            for key in ("level", "topology", "status", "verdict", "stop_reason", "spec", "ac_catalog", "plan",
                        "patch", "patch_hash", "coder_evidence", "coder_summary", "coder_report",
                        "repository_changes", "test_report", "review_report"):
                if raw.get(key) is not None:
                    data[key] = raw[key]
            data["diff"] = str(raw.get("diff") or raw.get("patch") or "")
            if data["spec"] is not None:
                data["completed_roles"].add("analyst")
            if data["plan"] is not None:
                data["completed_roles"].add("planner")
            if data["patch"] is not None or data["coder_summary"] is not None or data["coder_report"] is not None:
                data["completed_roles"].add("coder")
            if data["test_report"] is not None:
                data["completed_roles"].add("tester")
            if data["review_report"] is not None:
                data["completed_roles"].add("reviewer")
            err_obj = raw.get("error")
            if isinstance(err_obj, dict) and err_obj.get("node"):
                data["failed_role"] = str(err_obj["node"])

    if log_file.is_file():
        try:
            with log_file.open("rb") as fh:
                for raw_line in fh:
                    if not (b'"run_started"' in raw_line or b'"agent_started"' in raw_line
                            or b'"agent_completed"' in raw_line or b'"agent_failed"' in raw_line
                            or b'"run_completed"' in raw_line or b'"run_cancelled"' in raw_line):
                        continue
                    try:
                        ev = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    kind = ev.get("event")
                    if kind == "run_started":
                        data["level"] = data["level"] or ev.get("level")
                        dec = ev.get("decision") or {}
                        data["topology"] = data["topology"] or dec.get("topology")
                    elif kind == "agent_started":
                        aid = ev.get("agent_id")
                        if aid in L3_RESUME_ORDER:
                            data["last_started_role"] = aid
                    elif kind == "agent_failed":
                        aid = ev.get("agent_id")
                        if aid in L3_RESUME_ORDER:
                            data["failed_role"] = aid
                    elif kind == "agent_completed":
                        aid = ev.get("agent_id")
                        out = ev.get("output")
                        if aid in L3_RESUME_ORDER:
                            data["completed_roles"].add(aid)
                            if data["last_started_role"] == aid:
                                data["last_started_role"] = None
                        if aid == "analyst" and isinstance(out, dict) and data["spec"] is None:
                            data["spec"] = out
                        elif aid == "planner" and isinstance(out, dict) and data["plan"] is None:
                            data["plan"] = out
                        elif aid == "coder" and out is not None:
                            if data["coder_report"] is None and isinstance(out, dict):
                                data["coder_report"] = out
                            if data["coder_summary"] is None:
                                data["coder_summary"] = (out.get("summary") if isinstance(out, dict)
                                                         else str(out)[:400]) or "Coder completed in prior run"
                        elif aid == "tester" and isinstance(out, dict) and data["test_report"] is None:
                            data["test_report"] = out
                        elif aid == "reviewer" and isinstance(out, dict) and data["review_report"] is None:
                            data["review_report"] = out
                    elif kind == "run_completed":
                        data["status"] = data["status"] or ev.get("status")
                        data["stop_reason"] = data["stop_reason"] or ev.get("stop_reason")
                    elif kind == "run_cancelled":
                        data["status"] = data["status"] or "cancelled"
        except OSError:
            pass
    return data


def inspect_l3_resume_options(run_id: str, *, results_dir: Path | None = None) -> dict[str, Any]:
    """Liệt kê các role có đủ đầu vào để chạy tiếp/chạy lại từ run L3 và đề xuất role chạy tiếp hợp lý nhất."""
    base = Path(results_dir) if results_dir is not None else (PROJECT / "results")
    try:
        data = _load_source_run_artifacts(run_id, base)
    except ValueError:
        return {"resumable_roles": [], "recommended_resume": None}
    if data.get("level") and data["level"] != "L3":
        return {"resumable_roles": [], "recommended_resume": None}

    has_spec = data["spec"] is not None
    has_plan = has_spec and data["plan"] is not None
    has_code = has_plan and ("coder" in data["completed_roles"] or data["patch"] is not None or data["coder_summary"] is not None)
    has_test = has_code and data["test_report"] is not None

    resumable = ["analyst"]
    if has_spec:
        resumable.append("planner")
    if has_plan:
        resumable.append("coder")
    if has_code:
        resumable.append("tester")
    if has_test:
        resumable.append("reviewer")

    recommended: str | None = None
    status = data.get("status")
    review_rep = data.get("review_report") if isinstance(data.get("review_report"), dict) else {}
    rejected = (
        data.get("verdict") == "REJECT"
        or review_rep.get("verdict") == "REJECT"
        or (review_rep.get("decision") not in (None, "approve", "approve_with_known_failures"))
    )
    if status != "completed" or rejected:
        test_rep = data.get("test_report") or {}
        if data.get("stop_reason") == "test_execution_error" and test_rep.get("failure_scope") == "product" and "coder" in resumable:
            recommended = "coder"
        elif data.get("last_started_role") in resumable:
            recommended = data["last_started_role"]
        elif data.get("failed_role") in resumable:
            recommended = data["failed_role"]
        elif rejected and "coder" in resumable:
            recommended = "coder"
        else:
            for role in L3_RESUME_ORDER:
                if role in resumable and role not in data["completed_roles"]:
                    recommended = role
                    break
            if recommended is None and "tester" in resumable:
                recommended = "tester"
    return {"resumable_roles": resumable, "recommended_resume": recommended}


def extract_l3_resume_state(
    run_id: str,
    entry_node: str,
    *,
    results_dir: Path | None = None,
    task: dict[str, Any] | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Tạo gói `resume_from` cho `mas_cli.run_local` để bắt đầu đồ thị L3 tại `entry_node`."""
    from raac.collaboration.levels.l3_collaboration.chain_state import execution_report

    if entry_node not in L3_RESUME_ORDER:
        raise ValueError(f"Role không hợp lệ để chạy lại/chạy tiếp: {entry_node!r} (chọn: {', '.join(L3_RESUME_ORDER)})")
    base = Path(results_dir) if results_dir is not None else (PROJECT / "results")
    data = _load_source_run_artifacts(run_id, base)
    if data.get("level") and data["level"] != "L3":
        raise ValueError(f"Chỉ hỗ trợ chạy tiếp từng role cho run L3 (run {run_id} là {data['level']})")

    idx = L3_RESUME_ORDER.index(entry_node)
    state: dict[str, Any] = {}
    if note and str(note).strip():
        state["hub_note"] = str(note).strip()

    if idx >= 1:  # planner, coder, tester, reviewer cần spec + ac_catalog
        if data["spec"] is None:
            raise ValueError(f"Run {run_id} chưa có đầu ra của Analyst (spec) nên chưa thể bắt đầu từ {entry_node}")
        state["spec"] = data["spec"]
        ac_catalog = data["ac_catalog"]
        if not ac_catalog:
            macro_acs = macro_acceptance_criteria(task) if task else []
            if macro_acs:
                ac_catalog = {item["id"]: item["description"] for item in macro_acs}
            else:
                ac_catalog = {f"AC{i}": text for i, text in enumerate(data["spec"].get("acceptance_criteria") or [], 1)}
        state["ac_catalog"] = ac_catalog

    if idx >= 2:  # coder, tester, reviewer cần plan
        if data["plan"] is None:
            raise ValueError(f"Run {run_id} chưa có đầu ra của Planner (plan) nên chưa thể bắt đầu từ {entry_node}")
        state["plan"] = data["plan"]

    if entry_node in {"planner", "coder"}:
        # Chạy lại Planner/Coder trên vòng mới (round_number=0 -> Coder vào round 1) nhưng giữ ngữ cảnh lỗi cũ nếu có.
        state["round_number"] = 0
        if data["patch"] is not None:
            state["patch"] = data["patch"]
        if data["patch_hash"] is not None:
            state["patch_hash"] = data["patch_hash"]
        if data["coder_report"] is not None:
            state["coder_report"] = data["coder_report"]
        if data["test_report"] is not None:
            state["test_report"] = data["test_report"]
        if data["review_report"] is not None:
            state["review_feedback"] = data["review_report"]

    if idx >= 3:  # tester, reviewer cần kết quả từ Coder
        if "coder" not in data["completed_roles"] and data["patch"] is None and data["coder_summary"] is None:
            raise ValueError(f"Run {run_id} chưa có đầu ra của Coder nên chưa thể bắt đầu từ {entry_node}")
        state["round_number"] = 1
        state["patch"] = data["patch"] if data["patch"] is not None else (data["diff"] or "")
        if data["patch_hash"]:
            state["patch_hash"] = data["patch_hash"]
        state["coder_evidence"] = data["coder_evidence"] or []
        state["coder_summary"] = data["coder_summary"] or "Code changes from prior run"
        state["coder_report"] = data["coder_report"]
        state["repository_changes"] = data["repository_changes"] or []

    if idx >= 4:  # reviewer cần test_report hợp lệ của Tester
        if data["test_report"] is None:
            raise ValueError(f"Run {run_id} chưa có báo cáo Tester nên chưa thể bắt đầu từ reviewer")
        tr = dict(data["test_report"])
        if "patch_hash" not in tr or "status" not in tr or "tests_run" not in tr:
            ph = state.get("patch_hash") or "resumed"
            tr = execution_report(tr, {}, ph).model_dump()
        state["test_report"] = tr
        state["tests_passed"] = tr.get("status") == "passed" and tr.get("verdict") == "pass"
        state["rounds_completed"] = 1

    return {
        "source_run_id": run_id,
        "entry_node": entry_node,
        "state": state,
        "prior_diff": data["diff"] or (data["patch"] or ""),
        "topology": data["topology"],
    }


async def resume_task_from_role(
    workspace: Path,
    task_id: str,
    *,
    source_run_id: str,
    entry_node: str,
    config: OrchestrationConfig | None = None,
    config_path: Path | None = None,
    topology: str | None = None,
    hub_mode: str | None = None,
    model: str | None = None,
    role_models: Mapping[str, str] | None = None,
    approval_handler=None,
    auto_approve: bool = False,
    event_handler=None,
    on_task_event=None,
    run_mas=None,
    run_gate=None,
    detect=None,
    allow_missing_env: bool = False,
    env_handler=None,
    note: str | None = None,
    results_dir: Path | None = None,
    project: Path = PROJECT,
) -> dict[str, Any]:
    """Chạy tiếp hoặc chạy lại một task L3 bắt đầu từ `entry_node`, tái sử dụng đầu ra các role trước của `source_run_id`."""
    from .controller import LevelDecision

    root, cfg, pre, tasks_data, store, state = _prepare(
        workspace, config=config, config_path=config_path, force_level=None,
        project=project, enforce_provenance=False,
    )
    by_id = {str(item["id"]): item for item in tasks_data.get("tasks", [])}
    if task_id not in by_id or task_id not in state.tasks:
        raise ValueError(f"Không tìm thấy task {task_id} trong tasks.json")
    task = by_id[task_id]
    rec = state.tasks[task_id]

    env_check = await _ensure_required_env(
        root,
        task_id=task_id,
        allow_missing_env=allow_missing_env,
        env_handler=env_handler,
        on_task_event=on_task_event,
    )

    resume_from = extract_l3_resume_state(
        source_run_id, entry_node, results_dir=results_dir or (project / "results"), task=task, note=note,
    )
    effective_topology = topology or resume_from.get("topology") or (rec.decision or {}).get("topology") or "chain"
    effective_hub = hub_mode or ((rec.decision or {}).get("hub_mode") if effective_topology == "star" else None)
    effective_model = model or cfg.model or None

    resolved = toolchains.resolve(tasks_data.get("global_runtime_contract") or {},
                                  detect() if detect else toolchains.detect_all(max_age=60))
    store.write_json("toolchain.json", resolved)

    prompt_file = store.path(f"prompts/{task_id}.md")
    if prompt_file.is_file():
        prompt = prompt_file.read_text(encoding="utf-8")
    else:
        snap = snapshot_repo(root, task.get("target_paths") or [],
                             max_tree_entries=cfg.snapshot.max_tree_entries,
                             max_target_files=cfg.snapshot.max_target_files)
        handoffs = store.load_handoffs(task.get("depends_on") or [])
        ra_data = (RaArtifacts(root).read_json("requirement_profile.json") or {}).get("profiles", {})
        profile_entry = ra_data.get(task_id)
        decision_obj = decide(
            (profile_entry or {}).get("profile") or rec.profile or [3, 3, 3, 3],
            cfg.controller, force_level="L3", topology_override=effective_topology, hub_mode_override=effective_hub,
        )
        prompt = build_micro_prompt(
            task, tasks_data, repo_snapshot=snap, dependency_handoffs=handoffs,
            decision=decision_obj, profile_entry=profile_entry, toolchain=resolved, env_check=env_check,
            workspace=root,
        )
        store.write_text(f"prompts/{task_id}.md", prompt)

    decision_dict = dict(rec.decision or decide(
        rec.profile or [3, 3, 3, 3], cfg.controller,
        force_level="L3", topology_override=effective_topology, hub_mode_override=effective_hub,
    ).model_dump())
    decision_dict["level"] = "L3"
    decision_dict["topology"] = effective_topology
    decision_dict["hub_mode"] = effective_hub

    attempt_extra = {
        "toolchain": {tool: item.get("version") for tool, item in resolved["selected"].items()},
        "env_vars": {"provided": sorted(env_check["provided"]), "missing": env_check["missing"]},
    }
    started_at = utc_now_iso()
    attempt_no = len(rec.attempts) + 1
    rec.status = "running"
    rec.decision = decision_dict
    rec.error = None
    store.save_state(state)

    _emit(on_task_event, "task_mas_started", task_id=task_id, level="L3", topology=effective_topology,
          entry_node=entry_node, source_run_id=source_run_id)
    effective_approval = approval_handler or (auto_approve_handler if auto_approve else None)
    mas_fn = run_mas or mas_cli.run_local
    gate_fn = run_gate or run_task_gate

    mas_record: dict[str, Any] = {}
    gate_res: TaskGateResult | None = None
    started_run_id: list[str] = []

    def _capture_run(info: dict) -> None:
        rid = info.get("run_id") if isinstance(info, dict) else None
        if rid:
            started_run_id.append(str(rid))

    before_digests = workspace_digests(root)
    runtime_contract = tasks_data.get("global_runtime_contract") or {}
    initial_mas_subs = active_step_subdirs(runtime_contract, root, target_paths=task.get("target_paths"))
    mas_extra = _accepted_kwargs(mas_fn, {
        "test_spec": mas_test_spec(
            runtime_contract, root, target_paths=task.get("target_paths"),
        ),
        "role_models": dict(role_models) if role_models else None,
        "acceptance_criteria": macro_acceptance_criteria(task, tasks_data),
        "resume_from": resume_from,
        "run_handler": _capture_run,
    })
    try:
        with envvars.exported(root, toolchain=resolved):
            gate_environment = dict(os.environ)
            mas_record = await mas_fn(
                root, prompt, topology=effective_topology,
                approval_handler=effective_approval, level="L3",
                stream=bool(event_handler), event_handler=event_handler,
                model=effective_model, hub=effective_hub, **mas_extra,
            )
        mas_ok = mas_record.get("status") == "completed" and mas_record.get("verdict") == "PASS"
        if not mas_ok:
            err = str(mas_record.get("stop_reason") or mas_record.get("status") or "mas_failed")
            rec.status = "failed"
            rec.mas_run_id = mas_record.get("run_id") or rec.mas_run_id
            rec.error = err
            rec.attempts.append(TaskAttempt(
                attempt=attempt_no, started_at=started_at, finished_at=utc_now_iso(),
                profile=rec.profile or decision_dict["profile"], decision=decision_dict,
                mas_run_id=mas_record.get("run_id"), mas_status=mas_record.get("status"),
                mas_verdict=mas_record.get("verdict"), gate_result=None,
                usage=mas_record.get("usage"), error=err, **attempt_extra,
            ))
            store.save_state(state)
            _write_summary(root, store, state, pre)
            _emit(on_task_event, "task_failed", task_id=task_id, error=err, mas_run_id=rec.mas_run_id)
            return {"task_id": task_id, "status": "failed", "error": err, "decision": decision_dict,
                    "mas_run_id": rec.mas_run_id}

        _emit(on_task_event, "task_gate_started", task_id=task_id)
        gate_res, after_digests = await _evaluate_task_gate(
            root,
            task,
            runtime_contract,
            mas_record,
            store,
            state,
            cfg,
            before_digests=before_digests,
            initial_mas_subs=initial_mas_subs,
            gate_fn=gate_fn,
            gate_environment=gate_environment,
            approval_handler=effective_approval,
        )
        gate_dict = gate_res.model_dump()
        rec.mas_run_id = mas_record.get("run_id")
        rec.gate_result = gate_dict
        if not gate_res.passed:
            err = gate_res.summary or "task_gate_failed"
            rec.status = "failed"
            rec.error = err
            rec.attempts.append(TaskAttempt(
                attempt=attempt_no, started_at=started_at, finished_at=utc_now_iso(),
                profile=rec.profile or decision_dict["profile"], decision=decision_dict,
                mas_run_id=mas_record.get("run_id"), mas_status=mas_record.get("status"),
                mas_verdict=mas_record.get("verdict"), gate_result=gate_dict,
                usage=mas_record.get("usage"), error=err, **attempt_extra,
            ))
            store.save_state(state)
            _write_summary(root, store, state, pre)
            _emit(on_task_event, "task_failed", task_id=task_id, error=err, mas_run_id=rec.mas_run_id)
            return {"task_id": task_id, "status": "failed", "error": err, "decision": decision_dict,
                    "mas_run_id": rec.mas_run_id}

        note_obj = extract_handoff(
            task, mas_record, LevelDecision.model_validate(decision_dict), gate_dict,
            before_digests=before_digests, after_digests=after_digests,
        )
        store.save_handoff(note_obj)
        rec.status = "passed"
        rec.error = None
        rec.attempts.append(TaskAttempt(
            attempt=attempt_no, started_at=started_at, finished_at=utc_now_iso(),
            profile=rec.profile or decision_dict["profile"], decision=decision_dict,
            mas_run_id=mas_record.get("run_id"), mas_status=mas_record.get("status"),
            mas_verdict=mas_record.get("verdict"), gate_result=gate_dict,
            usage=mas_record.get("usage"), error=None, **attempt_extra,
        ))
        store.save_state(state)
        _write_summary(root, store, state, pre)
        _emit(on_task_event, "task_passed", task_id=task_id, level="L3", mas_run_id=rec.mas_run_id)
        return {"task_id": task_id, "status": "passed", "mas_run_id": rec.mas_run_id, "decision": decision_dict}
    except asyncio.CancelledError:
        run_id = mas_record.get("run_id") or (started_run_id[-1] if started_run_id else None)
        rec.status = "failed"
        rec.mas_run_id = run_id or rec.mas_run_id
        rec.error = "cancelled"
        rec.attempts.append(TaskAttempt(
            attempt=attempt_no, started_at=started_at, finished_at=utc_now_iso(),
            profile=rec.profile or decision_dict["profile"], decision=decision_dict,
            mas_run_id=run_id, mas_status="cancelled",
            mas_verdict=mas_record.get("verdict"),
            gate_result=gate_res.model_dump() if gate_res else None,
            usage=mas_record.get("usage"), error="cancelled", **attempt_extra,
        ))
        store.save_state(state)
        _write_summary(root, store, state, pre)
        _emit(on_task_event, "task_failed", task_id=task_id, error="cancelled", mas_run_id=rec.mas_run_id)
        raise
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        run_id = mas_record.get("run_id") or (started_run_id[-1] if started_run_id else None)
        rec.status = "failed"
        rec.mas_run_id = run_id or rec.mas_run_id
        rec.error = err
        rec.attempts.append(TaskAttempt(
            attempt=attempt_no, started_at=started_at, finished_at=utc_now_iso(),
            profile=rec.profile or decision_dict["profile"], decision=decision_dict,
            mas_run_id=run_id, mas_status=mas_record.get("status") or "error",
            mas_verdict=mas_record.get("verdict"),
            gate_result=gate_res.model_dump() if gate_res else None,
            usage=mas_record.get("usage"), error=err, **attempt_extra,
        ))
        store.save_state(state)
        _write_summary(root, store, state, pre)
        _emit(on_task_event, "task_failed", task_id=task_id, error=err, mas_run_id=rec.mas_run_id)
        raise
