"""Lưu trạng thái orchestration, handoff notes và provenance tại <workspace>/.raac/orchestration/."""

import hashlib
import shutil
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from raac.common.provenance import collect_provenance
from raac.pre_executor.artifacts import FLOWS, Artifacts

TaskStatus = Literal["pending", "running", "passed", "failed", "skipped"]


class OrchestrationStateError(RuntimeError):
    """Raised when persisted orchestration state is incompatible with current tasks.json."""


class HandoffNote(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    title: str
    level: Literal["L1", "L2", "L3", "L4"]
    mas_run_id: str | None = None
    changed_files: list[str] = Field(default_factory=list)
    deleted_files: list[str] = Field(default_factory=list)
    out_of_scope_files: list[str] = Field(default_factory=list)  # sửa ngoài target_paths: chỉ ghi nhận, không fail
    diff_stat: str = ""
    verdict: str | None = None
    gate_summary: str = ""
    notes: str = ""
    created_at: str


class TaskAttempt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attempt: int
    started_at: str
    finished_at: str | None = None
    profile: list[int]
    decision: dict[str, Any]
    mas_run_id: str | None = None
    mas_status: str | None = None
    mas_verdict: str | None = None
    gate_result: dict[str, Any] | None = None
    usage: dict[str, Any] | None = None
    error: str | None = None
    toolchain: dict[str, Any] | None = None  # {tool: phiên bản} đã dùng (raac.toolchains)
    env_vars: dict[str, Any] | None = None  # {provided: [tên], missing: [tên]} — không có giá trị


class TaskRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    title: str
    kind: str
    depends_on: list[str] = Field(default_factory=list)
    prerequisite_for: str | None = None
    status: TaskStatus = "pending"
    profile: list[int] | None = None
    decision: dict[str, Any] | None = None
    mas_run_id: str | None = None
    gate_result: dict[str, Any] | None = None
    error: str | None = None
    attempts: list[TaskAttempt] = Field(default_factory=list)


class OrchestrationState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = "orchestration-state-v1"
    tasks_sha256: str
    execution_order: list[str]
    force_level: str | None = None
    started_at: str
    updated_at: str
    provenance: dict[str, Any]
    tasks: dict[str, TaskRecord]


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def build_orchestration_provenance(
    project: Path,
    registry,
    config_path: Path,
    effective: dict[str, Any],
) -> dict[str, Any]:
    candidates = [
        Path(config_path),
        project / "configs/ra.yaml",
        project / "configs/harness.yaml",
        project / "configs/llm.yaml",
    ]
    config_paths = list(dict.fromkeys(p for p in candidates if p.is_file()))
    return collect_provenance(project, registry, config_paths, effective)


def _sum_usage(items: Sequence[dict[str, Any] | None]) -> dict[str, int]:
    totals = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "calls": 0}
    for usage in items:
        if not isinstance(usage, dict):
            continue
        for key in ("prompt_tokens", "completion_tokens", "calls"):
            value = usage.get(key)
            if isinstance(value, int):
                totals[key] += value
        cached = usage.get("cached_tokens")
        if cached is None:
            cached = usage.get("observed_cached_tokens")
        if isinstance(cached, int) and cached > 0:
            totals["cached_tokens"] += cached
    return totals


def macro_only_usage(pre_artifacts: Artifacts) -> dict[str, int]:
    """Sum token usage strictly over Macro flows, excluding RA's 'analyze' dual-written entries."""
    by_flow = pre_artifacts.usage_by_flow()
    return _sum_usage([by_flow.get(flow) for flow in FLOWS])


class OrchestrationArtifacts(Artifacts):
    """Lưu state.json, summary.md và handoffs/ trong <workspace>/.raac/orchestration/."""

    STATE_FILE = "state.json"
    SUMMARY_FILE = "summary.md"

    def __init__(self, workspace: Path):
        super().__init__(workspace)
        self.folder = self.workspace / ".raac" / "orchestration"

    def load_state(self) -> OrchestrationState | None:
        raw = self.read_json(self.STATE_FILE)
        return OrchestrationState.model_validate(raw) if raw is not None else None

    def save_state(self, state: OrchestrationState) -> Path:
        state.updated_at = utc_now_iso()
        return self.write_json(self.STATE_FILE, state.model_dump(mode="json"))

    def init_or_load(
        self,
        tasks_data: dict[str, Any],
        tasks_sha256: str,
        provenance: dict[str, Any],
        *,
        force_level: str | None = None,
        enforce_provenance: bool = False,
        allow_config_changes: bool = False,
    ) -> OrchestrationState:
        existing = self.load_state()
        if existing is not None:
            if existing.tasks_sha256 != tasks_sha256:
                raise OrchestrationStateError(
                    "tasks.json đã thay đổi so với lần chạy trước; "
                    "chạy `python -m raac.orchestration reset --workspace <repo>` trước khi chạy lại."
                )
            if enforce_provenance and (
                existing.provenance.get("registry_version") != provenance.get("registry_version")
                or (not allow_config_changes and existing.provenance.get("configs") != provenance.get("configs"))
                or existing.force_level != force_level
            ):
                raise OrchestrationStateError(
                    "Cấu hình, registry hoặc force_level đã thay đổi so với lần chạy trước; "
                    "chạy `python -m raac.orchestration reset --workspace <repo>` trước khi chạy lại."
                )
            return existing

        order = list(tasks_data.get("execution_order") or [])
        by_id = {str(item["id"]): item for item in tasks_data.get("tasks", [])}
        now = utc_now_iso()
        records = {
            tid: TaskRecord(
                task_id=tid,
                title=by_id[tid].get("title", tid),
                kind=by_id[tid].get("kind", "feature"),
                depends_on=list(by_id[tid].get("depends_on") or []),
                prerequisite_for=by_id[tid].get("prerequisite_for"),
            )
            for tid in order
            if tid in by_id
        }
        state = OrchestrationState(
            tasks_sha256=tasks_sha256,
            execution_order=[tid for tid in order if tid in records],
            force_level=force_level,
            started_at=now,
            updated_at=now,
            provenance=provenance,
            tasks=records,
        )
        self.save_state(state)
        return state

    def save_handoff(self, note: HandoffNote) -> Path:
        return self.write_json(f"handoffs/{note.task_id}.json", note.model_dump(mode="json"))

    def load_handoff(self, task_id: str) -> HandoffNote | None:
        raw = self.read_json(f"handoffs/{task_id}.json")
        return HandoffNote.model_validate(raw) if raw is not None else None

    def load_handoffs(self, task_ids: Sequence[str]) -> list[HandoffNote]:
        notes: list[HandoffNote] = []
        for tid in task_ids:
            note = self.load_handoff(tid)
            if note is not None:
                notes.append(note)
        return notes

    def reset(self, task_id: str | None = None) -> None:
        if task_id is None:
            for name in (self.STATE_FILE, self.SUMMARY_FILE):
                target = self.path(name)
                if target.is_file():
                    target.unlink()
            handoffs_dir = self.path("handoffs")
            if handoffs_dir.is_dir():
                shutil.rmtree(handoffs_dir)
            return

        state = self.load_state()
        if state is None:
            raise OrchestrationStateError("Chưa có state orchestration để reset task.")
        if task_id not in state.tasks:
            raise ValueError(f"Không tìm thấy task {task_id} trong orchestration state.")
        old = state.tasks[task_id]
        state.tasks[task_id] = TaskRecord(
            task_id=old.task_id,
            title=old.title,
            kind=old.kind,
            depends_on=list(old.depends_on),
            prerequisite_for=old.prerequisite_for,
        )
        handoff_path = self.path(f"handoffs/{task_id}.json")
        if handoff_path.is_file():
            handoff_path.unlink()
        self.save_state(state)

    def write_summary(
        self,
        state: OrchestrationState,
        *,
        macro_usage: dict[str, Any] | None = None,
        ra_usage: dict[str, Any] | None = None,
    ) -> Path:
        micro_usage = _sum_usage([attempt.usage for rec in state.tasks.values() for attempt in rec.attempts])
        macro = _sum_usage([macro_usage])
        ra = _sum_usage([ra_usage])
        lines = [
            "# RAAC Orchestration Summary",
            "",
            f"- `tasks_sha256`: `{state.tasks_sha256}`",
            f"- `force_level`: `{state.force_level or 'none'}`",
            f"- `registry_version`: `{state.provenance.get('registry_version', '?')}`",
            f"- `updated_at`: `{state.updated_at}`",
            "",
            "## Tasks",
            "",
            "| Task | Status | Profile (C,T,S,A) | Level / Topology | Rule | MAS Run ID | Gate |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for tid in state.execution_order:
            rec = state.tasks[tid]
            prof = ",".join(map(str, rec.profile)) if rec.profile else "—"
            dec = rec.decision or {}
            lvl = dec.get("level") or "—"
            if dec.get("topology"):
                lvl = f"{lvl} ({dec['topology']})"
            rule = dec.get("rule_matched") or "—"
            last = rec.attempts[-1] if rec.attempts else None
            run_id = rec.mas_run_id or (last.mas_run_id if last else None) or "—"
            gate = rec.gate_result if rec.gate_result is not None else (last.gate_result if last else None)
            if gate is None:
                gate_info = "—"
            elif gate.get("skipped"):
                gate_info = "SKIPPED"
            else:
                gate_info = "PASS" if gate.get("passed") else "FAIL"
            lines.append(f"| {tid} | {rec.status} | {prof} | {lvl} | {rule} | {run_id} | {gate_info} |")

        lines.extend([
            "",
            "## Token Usage (Macro vs RA vs Micro)",
            "",
            f"- **Macro (`pre_executor`):** prompt {macro['prompt_tokens']:,} / completion {macro['completion_tokens']:,} ({macro['calls']} calls)",
            f"- **RA (`raac.ra`):** prompt {ra['prompt_tokens']:,} / completion {ra['completion_tokens']:,} ({ra['calls']} calls)",
            f"- **Micro (`collaboration`):** prompt {micro_usage['prompt_tokens']:,} / completion {micro_usage['completion_tokens']:,} ({micro_usage['calls']} calls)",
            "",
        ])
        return self.write_text(self.SUMMARY_FILE, "\n".join(lines))
