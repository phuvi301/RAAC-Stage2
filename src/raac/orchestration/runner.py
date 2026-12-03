"""Vòng lặp điều phối Macro -> RA -> Controller -> MAS (L1/L2/L3) -> Task Gate."""

import asyncio
import inspect
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from raac import mas_cli, toolchains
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
    workspace_digests,
)
from .controller import decide
from .gate import TaskGateResult, mas_test_spec, run_task_gate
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
    context_compaction: bool | None = None,
) -> dict[str, Any]:
    """context_compaction: bật/tắt cắt context của harness cho lần chạy MAS này (None = theo configs/harness.yaml)."""
    tid = str(task["id"])
    rec = state.tasks[tid]
    effective_model = model or cfg.model or None
    effective_ra_model = ra_model or effective_model

    # Biến môi trường bắt buộc: kiểm trước cả RA để không tốn token khi còn thiếu.
    env_check = envvars.check(workspace)
    if env_check["missing"] and not allow_missing_env:
        raise MissingEnvError(workspace, env_check["missing"], env_check["required"])

    ra_store = RaArtifacts(workspace)
    ra_data = (ra_store.read_json("requirement_profile.json") or {}).get("profiles", {})
    profile_entry = ra_data.get(tid)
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
        ra_data = (ra_store.read_json("requirement_profile.json") or {}).get("profiles", {})
        profile_entry = ra_data.get(tid)
        if profile_entry is None:
            raise RuntimeError(f"Requirement Analyzer did not save profile for task {tid}")
    _emit(on_task_event, "task_ra_completed", task_id=tid, profile=profile_entry["profile"])

    decision = decide(
        profile_entry["profile"],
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
    )
    task_artifact = build_micro_task_artifact(
        task, tasks_data, repo_snapshot=snap, dependency_handoffs=handoffs,
        toolchain=resolved, env_check=env_check,
    )
    store.write_text(f"prompts/{tid}.md", prompt)
    attempt_extra = {
        "toolchain": {tool: item.get("version") for tool, item in resolved["selected"].items()},
        "env_vars": {"provided": sorted(env_check["provided"]), "missing": env_check["missing"]},
    }

    started_at = utc_now_iso()
    attempt_no = len(rec.attempts) + 1
    rec.status = "running"
    rec.profile = list(decision.profile)
    rec.decision = decision.model_dump()
    rec.error = None
    store.save_state(state)

    _emit(on_task_event, "task_mas_started", task_id=tid, level=decision.level, topology=decision.topology)
    mas_fn = run_mas or mas_cli.run_local
    gate_fn = run_gate or run_task_gate

    mas_record: dict[str, Any] = {}
    gate_res: TaskGateResult | None = None
    before_digests = workspace_digests(workspace)
    mas_extra = _accepted_kwargs(mas_fn, {
        "test_spec": mas_test_spec(
            tasks_data.get("global_runtime_contract"), workspace, target_paths=task.get("target_paths"),
        ),
        "context_enabled": context_compaction,
        "role_models": dict(role_models) if role_models else None,
        "acceptance_criteria": macro_acceptance_criteria(task),
        "task_artifact": task_artifact,
        "requirement_profile": profile_entry,
    })
    try:
        with envvars.exported(workspace, toolchain=resolved):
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
        gate_extra = _accepted_kwargs(gate_fn, {
            "env": toolchains.environment(resolved, envvars.environment(workspace)),
            "target_paths": task.get("target_paths"),
        })
        gate_res = await gate_fn(
            workspace,
            tasks_data.get("global_runtime_contract") or {},
            config=cfg.task_gate,
            approval_handler=approval_handler,
            task_id=tid,
            **gate_extra,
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

        after_digests = workspace_digests(workspace)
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
        rec.status = "failed"
        rec.mas_run_id = mas_record.get("run_id") or rec.mas_run_id
        rec.error = "cancelled"
        rec.attempts.append(TaskAttempt(
            attempt=attempt_no, started_at=started_at, finished_at=utc_now_iso(),
            profile=decision.profile, decision=decision.model_dump(),
            mas_run_id=mas_record.get("run_id"), mas_status="cancelled",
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
        rec.status = "failed"
        rec.mas_run_id = mas_record.get("run_id") or rec.mas_run_id
        rec.error = err
        rec.attempts.append(TaskAttempt(
            attempt=attempt_no, started_at=started_at, finished_at=utc_now_iso(),
            profile=decision.profile, decision=decision.model_dump(),
            mas_run_id=mas_record.get("run_id"), mas_status=mas_record.get("status") or "error",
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
    context_compaction: bool | None = None,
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
        detect=detect, allow_missing_env=allow_missing_env, context_compaction=context_compaction,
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
    context_compaction: bool | None = None,
    project: Path = PROJECT,
) -> dict[str, Any]:
    root, cfg, pre, tasks_data, store, state = _prepare(
        workspace, config=config, config_path=config_path, force_level=force_level,
        project=project, enforce_provenance=True,
    )
    by_id = {str(item["id"]): item for item in tasks_data.get("tasks", [])}
    effective_approval = approval_handler or (auto_approve_handler if auto_approve else None)
    skip_set = set(skip_tasks)

    _emit(on_task_event, "pipeline_started", execution_order=list(state.execution_order))
    for tid in state.execution_order:
        rec = state.tasks[tid]
        if rec.status in {"passed", "skipped"}:
            continue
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
            detect=detect, allow_missing_env=allow_missing_env, context_compaction=context_compaction,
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
