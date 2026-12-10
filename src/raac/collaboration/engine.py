"""Shared LangGraph engine for collaboration-level orchestration."""
from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from raac.common.agent_contracts import (
    ROLE_OUTPUT_MODELS,
    RoleHandoff,
    role_output_model,
)
from raac.common.errors import AgentExecutionError
from raac.harness.layer1_lifecycle import AgentRunner

from .graph_builder import build_graph
from .handoff import prepare_role_request
from .role_verdicts import (
    build_review_report,
    build_test_report,
    compute_patch_hash,
    derive_ac_catalog,
    error_kind,
)
from .state import CollaborationState, initial_state


@dataclass(frozen=True)
class EngineResult:
    run_id: str
    state: CollaborationState
    resumed: bool = False

    @property
    def result(self):
        return self.state.get("result")


class Engine:
    """Run a level graph while keeping its checkpoint scope separate from Layer 1."""

    def __init__(self, *, registry, runner: AgentRunner | None = None, checkpointer=None,
                 logger=None, log_path: str | Path | None = None) -> None:
        self.registry = registry
        self.runner = runner
        self.checkpointer = checkpointer
        self.logger = logger
        self.log_path = Path(log_path) if log_path else None
        if self.log_path:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.events: list[dict[str, Any]] = []

    @classmethod
    def from_runtime(cls, *, registry, client, tools, provenance: dict[str, Any],
                     checkpointer=None, logger=None, log_path: str | Path | None = None,
                     **runner_options):
        """Create an Engine backed by the real LLM client and tool runtime.

        ``tools`` is normally a ``ToolOrchestrator`` backed by a local or Docker
        workspace. AgentRunner remains the owner of model-call caps, approvals,
        lifecycle checkpoints and resume safety.
        """
        runner = AgentRunner(registry, client, tools, provenance=provenance, **runner_options)
        return cls(registry=registry, runner=runner, checkpointer=checkpointer,
                   logger=logger, log_path=log_path)

    def _log(self, event: dict[str, Any]) -> None:
        self.events.append(dict(event))
        if self.log_path:
            with self.log_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
        if self.logger:
            self.logger(dict(event))

    @staticmethod
    def _task_value(task, key: str, default=None):
        if isinstance(task, dict):
            return task.get(key, default)
        return getattr(task, key, default)

    @staticmethod
    def _output_value(output):
        if hasattr(output, "output"):
            output = output.output
        if hasattr(output, "model_dump"):
            return output.model_dump(mode="json")
        return output

    def _require_runner(self):
        if self.runner is None:
            raise RuntimeError("Engine requires an AgentRunner; use Engine.from_runtime or pass runner")
        return self.runner

    async def invoke_agent(self, role: str, state: CollaborationState, *, incoming_message=None,
                           artifacts: Mapping[str, Any] | None = None, output_key: str | None = None,
                           registry=None, work_id: str | None = None):
        """Invoke one Registry role through Layer 1 and return state updates.

        The runner performs the real LLM request and any model-requested tools.
        Its tool orchestrator is therefore the only path to workspace/sandbox I/O.
        ``registry`` (see ``Registry.specialize``) applies to this call only; ``work_id`` keeps
        the memory of members sharing one role apart.
        """
        runner = self._require_runner()
        task = state["task"]
        task_id = self._task_value(task, "task_id", self._task_value(task, "id", state["run_id"]))
        baseline_ref = (
            self._task_value(task, "baseline_ref", None)
            or getattr(getattr(getattr(runner, "tools", None), "workspace", None), "baseline_ref", "")
            or ""
        )
        patch_text = state.get("patch") if isinstance(state.get("patch"), str) else ""
        patch_hash = state.get("patch_hash") or compute_patch_hash(patch_text, baseline_ref)
        analysis = state.get("analysis")
        fixed = self._task_value(task, "acceptance_criteria", None) or []
        task_artifact = self._task_value(task, "task_artifact", None)
        ac_catalog = state.get("ac_catalog") or derive_ac_catalog(analysis, fixed, task_artifact)
        # Graph state stays in LangGraph. Roles receive only the artifacts their level
        # selects; a copy of the whole state repeated every handoff on every model turn.
        merged_artifacts: dict[str, Any] = {
            "patch_hash": patch_hash,
            "ac_catalog": ac_catalog,
        }
        if isinstance(task_artifact, Mapping):
            merged_artifacts["task"] = task_artifact
        if analysis is not None:
            merged_artifacts["spec"] = analysis
        if artifacts:
            merged_artifacts.update(artifacts)
        request: dict[str, Any] = {
            "run_id": state["run_id"],
            "task_id": task_id,
            "work_id": work_id or task_id,
            "scope": "task",
            "level": state.get("level", "unknown"),
            "round": state.get("rounds", 0),
            "requirement": state.get("requirement", ""),
            "output_format": "json",
            "artifacts": merged_artifacts,
            "repository_changes": list(state.get("repository_changes") or []),
            "incoming_message": incoming_message or {"from": "engine", "content": state.get("requirement", "")},
        }
        if role.lower() in ROLE_OUTPUT_MODELS:
            request["output_schema"] = role_output_model(role).model_json_schema()
        # Same handoff view as L3. Without a spec (L2 may skip the Analyst) the raw
        # requirement is the only task statement, so it must stay visible unless task_artifact replaces it.
        request = prepare_role_request(
            request,
            role=role,
            keep_requirement=(analysis is None and not isinstance(task_artifact, Mapping)),
        )
        self._log({"event": "agent_call_started", "agent_id": role, "run_id": state["run_id"],
                   "level": state.get("level")})
        base_registry = getattr(runner, "registry", None)
        try:
            if registry is not None:
                # shortcut: swaps the shared runner's registry, safe only while members run one at a time.
                runner.registry = registry
            raw = await runner(role, request)
            runtime = dict(raw.runtime) if isinstance(raw, RoleHandoff) else {}
            output = self._output_value(raw)
            if output_key == "test_results":
                try:
                    output = build_test_report(output, runtime, patch_hash).model_dump()
                except (ValueError, TypeError, KeyError) as exc:
                    raise AgentExecutionError("invalid_output") from exc
            elif output_key in {"review", "security_review", "member_review"}:
                try:
                    output = build_review_report(output, runtime, patch_hash).model_dump()
                except (ValueError, TypeError, KeyError) as exc:
                    raise AgentExecutionError("invalid_output") from exc
        except Exception as exc:
            self._log({"event": "agent_call_failed", "agent_id": role, "run_id": state["run_id"],
                       "error": error_kind(exc)})
            raise
        finally:
            if registry is not None:
                runner.registry = base_registry
        self._log({"event": "agent_call_completed", "agent_id": role, "run_id": state["run_id"],
                   "level": state.get("level")})
        update: dict[str, Any] = {
            "agent_outputs": [{"role": role, "output": output}],
            "messages": [{"from": role, "content": output}],
        }
        if role.lower() == "coder" or output_key == "patch":
            if isinstance(output, Mapping):
                new_patch = str(runtime.get("patch") or "")
                coder_rep = dict(output)
            else:
                new_patch = output if isinstance(output, str) else ""
                coder_rep = {
                    "summary": str(runtime.get("summary") or ""),
                    "blockers": list(runtime.get("blockers") or []),
                }
            update["coder_report"] = coder_rep
            update["repository_changes"] = list(runtime.get("repository_changes") or [])
            update["patch_hash"] = compute_patch_hash(new_patch, baseline_ref)
            if output_key:
                update[output_key] = new_patch
        elif output_key == "analysis":
            if fixed and not isinstance(task_artifact, Mapping) and isinstance(output, Mapping):
                # Caller-fixed criteria (Macro) are the contract: the Analyst may not add or drop any.
                output = {**output, "acceptance_criteria": [item["description"] for item in fixed]}
                update["agent_outputs"] = [{"role": role, "output": output}]
            update["ac_catalog"] = derive_ac_catalog(output, fixed, task_artifact)
            update[output_key] = output
        elif output_key:
            update[output_key] = output
        return update

    async def execute_tool(self, role: str, state: CollaborationState, tool_name: str,
                           arguments: dict[str, Any], *, tool_call_id: str | None = None):
        """Execute a declared role tool through ToolOrchestrator/sandbox."""
        runner = self._require_runner()
        loaded_role = self.registry.get(role)
        context = {"run_id": state["run_id"],
                   "task_id": self._task_value(state["task"], "task_id", self._task_value(state["task"], "id", state["run_id"])),
                   "work_id": state["run_id"], "scope": "task", "level": state.get("level", "unknown"),
                   "agent_id": loaded_role.spec.id, "registry_version": self.registry.version,
                   "provenance": getattr(runner, "provenance", {})}
        self._log({"event": "tool_call_started", "agent_id": role, "tool": tool_name,
                   "run_id": state["run_id"]})
        try:
            observation = await runner.tools.execute(loaded_role, tool_name, arguments,
                                                     context=context, tool_call_id=tool_call_id,
                                                     origin="engine")
        except Exception as exc:
            self._log({"event": "tool_call_failed", "agent_id": role, "tool": tool_name,
                       "run_id": state["run_id"], "error": type(exc).__name__})
            raise
        self._log({"event": "tool_call_completed", "agent_id": role, "tool": tool_name,
                   "run_id": state["run_id"]})
        return {"tool_observations": [{"role": role, "tool": tool_name,
                                        "observation": observation}],
                "messages": [{"from": role, "tool": tool_name, "observation": observation}]}

    async def run(self, *, run_id: str, task: Any, level, config: Mapping[str, Any] | None = None,
                  resume: bool = False, interrupt_after: list[str] | None = None) -> EngineResult:
        config = {**(config or {}), "engine": self}
        level_name = getattr(level, "name", config.get("level", "unknown"))
        initial = initial_state(run_id=run_id, task=task, level=level_name,
                                registry_version=self.registry.version)
        graph = build_graph(level, task=task, registry=self.registry, config=config,
                            checkpointer=self.checkpointer, logger=self._log)
        # Feedback loops revisit nodes; size the step budget from the level's round cap.
        rounds = config.get("hard_max_rounds") or config.get("max_rounds") or 1
        invoke_config = {"configurable": {"thread_id": run_id},
                         "recursion_limit": 8 * int(rounds) + 16}
        options = {"config": invoke_config}
        if interrupt_after:
            options["interrupt_after"] = interrupt_after
        self._log({"event": "run_resumed" if resume else "run_started", "run_id": run_id,
                   "level": level_name, "registry_version": self.registry.version})
        state = await graph.ainvoke(None if resume else initial, **options)
        if state.get("status") == "running":
            state = {**state, "status": "completed"}
        self._log({"event": "run_completed", "run_id": run_id, "level": level_name,
                   "status": state.get("status", "completed")})
        return EngineResult(run_id, state, resumed=resume)
