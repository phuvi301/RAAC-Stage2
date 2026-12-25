"""Reusable single-agent lifecycle with durable safe-boundary resume."""

import asyncio
import hashlib
import json
import sys
import time
import traceback
import uuid
from copy import deepcopy
from pathlib import Path

from raac.common.agent_contracts import (
    OutputFormatError,
    RoleHandoff,
    derive_ac_catalog,
    parse_role_output,
    planner_covers_criteria,
)
from raac.common.errors import (
    AgentExecutionError,
    RunGuardError,
    WorkspaceSnapshotError,
)
from raac.harness.layer2_core.context_metrics import encoded, estimate_tokens, prefix_reuse, request_metrics
from raac.harness.layer2_core.context_summary import (
    load_summary_prompt,
    summary_cut,
    summary_message,
    summary_policy,
)
from raac.harness.layer2_core.context_files import (
    CONTEXT_FILE_ROLES,
    externalize_request,
    externalize_test_report,
    refresh_repo_map,
    role_context_dir,
)
from raac.harness.layer2_core.prompt_hydrator import hydrate_messages
from raac.llm.client import CompletionFormatError, has_dsml_tool_call
from raac.registry.output_formats import validate_unified_diff

from .approval import AgentPaused, ApprovalDecision, validate_approval
from .checkpoint import CheckpointStore, LifecycleError, digest
from .event_loop import build_event_loop
from .state_machine import transition


class AgentRunner:
    def __init__(
        self,
        registry,
        client,
        tools,
        *,
        provenance: dict,
        token_limit: int | None = 50000,
        auto_approve: bool = True,
        approval_handler=None,
        approval_tools: frozenset[str] | None = None,
        role_model_refs: dict[str, str] | None = None,
        l3_coder_max_extra_calls: int = 10,
        l3_coder_extension_step: int = 5,
        l3_tester_max_extra_calls: int = 6,
        l3_tester_extension_step: int = 3,
        max_tool_calls_per_turn: int = 16,
        context_summary: dict | None = None,
    ):
        # T4: harness `context.summary` (None or enabled: false = never summarize).
        self.summary_policy = summary_policy(context_summary)
        self._summary_prompt: str | None = None
        self.role_model_refs = dict(role_model_refs or {})
        self.l3_coder_max_extra_calls = max(0, int(l3_coder_max_extra_calls))
        self.l3_coder_extension_step = max(1, int(l3_coder_extension_step))
        self.l3_tester_max_extra_calls = max(0, int(l3_tester_max_extra_calls))
        self.l3_tester_extension_step = max(1, int(l3_tester_extension_step))
        self.max_tool_calls_per_turn = max(1, int(max_tool_calls_per_turn))
        self.registry, self.client, self.tools = registry, client, tools  # _model_ref đọc self.client
        client.config.resolve_role_models(
            {role.id: self._model_ref(role) for role in registry.roles.values()}
        )
        self.provenance = provenance
        self.token_limit = token_limit
        self.auto_approve = auto_approve
        self.approval_handler = approval_handler
        self.approval_tools = approval_tools
        self.checkpoints = CheckpointStore(client.log_path.parent / "lifecycle.sqlite3")
        self._active_states = {}
        # (run_id, task_id, work_id) -> saved Coder conversation for append-only continuation across retry rounds.
        self._coder_sessions = {}
        # (run_id, work_id, role) -> (agent_call_id, encoded last request): prefix-reuse metric only.
        self._last_requests = {}

    def _model_ref(self, role_spec) -> str:
        ref = self.role_model_refs.get(role_spec.id, role_spec.model.ref)
        role_ref = getattr(getattr(self.client, "config", None), "role_ref", None)
        return role_ref(role_spec.id, ref) if callable(role_ref) else ref

    def _excluded_tools(self, role) -> set[str]:
        return set()

    @staticmethod
    def _coder_session_key(request: dict) -> tuple:
        return (request.get("run_id"), request.get("task_id"), request.get("work_id"))

    @staticmethod
    def _coder_plan_hashes(request: dict) -> tuple[str, str]:
        artifacts = request.get("artifacts") if isinstance(request.get("artifacts"), dict) else {}
        return digest(artifacts.get("plan")), digest(artifacts.get("spec"))

    @staticmethod
    def _coder_followup_message(request: dict) -> dict:
        artifacts = request.get("artifacts") if isinstance(request.get("artifacts"), dict) else {}
        payload = {
            "session_continuation": (
                "Continuing your previous Coder session in the same run (plan unchanged). "
                "Address the new feedback below directly without re-reading unchanged files unnecessarily."
            ),
            "round": request.get("round"),
            "max_rounds": request.get("max_rounds"),
        }
        if request.get("round_in_cycle") is not None:
            payload["round_in_cycle"] = request["round_in_cycle"]
        incoming = request.get("incoming_message")
        if incoming:
            payload["incoming_message"] = incoming
        for key in ("test_report", "review_report", "hub_note"):
            if artifacts.get(key) is not None:
                payload[key] = artifacts[key]
        if request.get("repository_changes"):
            payload["repository_changes"] = request["repository_changes"]
        return {
            "role": "user",
            "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
        }

    def _build_initial_messages(self, role, request: dict, context: dict) -> list[dict]:
        if role.spec.name == "Coder":
            key = self._coder_session_key(request)
            saved = self._coder_sessions.get(key)
            if saved:
                plan_hash, spec_hash = self._coder_plan_hashes(request)
                model_name = self._model_name(role.spec)
                msgs = saved.get("messages") or []
                valid_tail = len(msgs) >= 2 and msgs[-1].get("role") == "assistant" and not msgs[-1].get("tool_calls")
                if (
                    valid_tail
                    and saved.get("plan_hash") == plan_hash
                    and saved.get("spec_hash") == spec_hash
                    and saved.get("prompt_hash") == context.get("prompt_hash")
                    and saved.get("model") == model_name
                ):
                    continued = [*deepcopy(msgs), self._coder_followup_message(request)]
                    self.client.trace_event(
                        context,
                        "coder_session_continued",
                        previous_messages=len(msgs),
                        previous_round=saved.get("round"),
                        new_round=request.get("round"),
                    )
                    return continued
                # Plan/spec/model changed: drop stale session and start fresh.
                self._coder_sessions.pop(key, None)
        return hydrate_messages(role, request)

    def _save_coder_session(self, result: dict) -> None:
        context = result.get("context") or {}
        if context.get("role") != "Coder":
            return
        request = result.get("request") or {}
        msgs = deepcopy(result.get("messages") or [])
        if len(msgs) < 2:
            return
        final_msg = result.get("message") if isinstance(result.get("message"), dict) else None
        if (
            final_msg is not None
            and not final_msg.get("tool_calls")
            and (msgs[-1].get("role") != "assistant" or msgs[-1].get("tool_calls"))
        ):
            msgs.append({"role": "assistant", "content": str(final_msg.get("content") or "")})
        if msgs[-1].get("role") != "assistant" or msgs[-1].get("tool_calls"):
            return
        plan_hash, spec_hash = self._coder_plan_hashes(request)
        role_spec = self.registry.get("Coder").spec
        self._coder_sessions[self._coder_session_key(request)] = {
            "messages": msgs,
            "plan_hash": plan_hash,
            "spec_hash": spec_hash,
            "prompt_hash": context.get("prompt_hash"),
            "model": self._model_name(role_spec),
            "round": request.get("round"),
        }

    def _model_name(self, role_spec) -> str | None:
        try:
            return self.client.config.resolve_model(self._model_ref(role_spec)).model
        except ValueError:
            return None

    def role_timeout(self, name, default):
        timeout = self.registry.get(name).spec.timeout_seconds
        return default if timeout == "inherit" else timeout

    def budget_guard(self, state: dict) -> bool:
        usage = self.client.usage.snapshot(run_id=state["work"]["run_id"])
        return self.client.usage.can_continue(state["work"]["run_id"]) and (
            self.token_limit is None or usage["total_tokens"] < self.token_limit
        )

    def _check_budget(self, request):
        usage = self.client.usage.snapshot(run_id=request["run_id"])
        if not self.client.usage.can_continue(request["run_id"]):
            raise RunGuardError("usage_unavailable")
        if self.token_limit is not None and usage["total_tokens"] >= self.token_limit:
            raise RunGuardError("budget_exceeded")

    async def _perform_tool(self, role, name, arguments, *, context, **kwargs):
        return await self.tools.execute(
            role, name, arguments, context=context,
            exclude_tools=self._excluded_tools(role), **kwargs
        )

    async def __call__(self, name: str, request: dict) -> dict | str | RoleHandoff:
        with self.checkpoints.lock(request["run_id"]):
            previous = self.checkpoints.latest_run(request["run_id"])
            if previous:
                if previous.get("inflight") or previous["status"] not in {
                    "COMPLETED",
                    "FAILED",
                }:
                    raise LifecycleError("lifecycle_requires_resume")
                self.client.usage.restore_run(request["run_id"], previous["usage"])
                self._restore_trace_sequence()
            return await self._start(name, request)

    async def _start(self, name: str, request: dict) -> dict | str | RoleHandoff:
        self.tools.workspace.invalidate_runtime_snapshot()
        role = self.registry.get(name)
        request = deepcopy(request)
        context = {
            "run_id": request["run_id"],
            "task_id": request["task_id"],
            "work_id": request["work_id"],
            "scope": request["scope"],
            "level": request.get("level", "L3"),
            "agent_id": role.spec.id,
            "registry_version": self.registry.version,
            "prompt_version": role.spec.prompt_version,
            "prompt_hash": role.prompt_hash,
            "provenance": self.provenance,
            "model_ref": self._model_ref(role.spec),
            "role": name,
            "round": request.get("round", 0),
            "topology": request.get("topology"),
            "topology_version": request.get("topology_version"),
            "agent_call_id": uuid.uuid4().hex,
            "unlimited_timeout": False,
        }
        try:
            listing = self.tools.workspace.list_files(limit=200)
        except WorkspaceSnapshotError as exc:
            self.client.trace_event(
                context,
                "agent_failed",
                error_kind=type(exc).__name__,
                code=exc.code,
                stage="workspace_preflight",
            )
            raise
        request["repository_files"] = [entry["path"] for entry in listing["files"]]
        request["repository_listing_truncated"] = listing["truncated"]
        docker_mode = (
            getattr(self.tools.workspace, "execution_mode", "local") == "docker"
        )
        # Handoff shaping: the contract and repository listing become read-only files under .raac/context/.
        if not docker_mode and "read_file" in role.spec.tools:
            externalize_request(request, self.tools.workspace.project, role.spec.id)
        default_python = (
            self.tools.workspace.python_candidates()[0]
            if docker_mode
            else sys.executable
        )
        request["execution_environment"] = {
            "mode": "docker" if docker_mode else "local",
            "platform": "linux" if docker_mode else sys.platform,
            "repo_dir": str(self.tools.workspace.root),
            "python_executable": (
                self.tools.workspace.environment.configuration or {}
            ).get("python_executable", default_python),
            "prepared": deepcopy(self.tools.workspace.environment.configuration),
        }
        if docker_mode:
            request["execution_environment"]["policy"] = (
                "Prebuilt offline container; verify its installed runtime. No host access or dependency downloads."
            )
            request["execution_environment"]["benchmark_contract"] = (
                "implementation-only-v1: Coder edits implementation only; never create, edit or delete test files, "
                "including via shell or final patch. Tester creates separate NEW development test files only, "
                "never edits baseline tests or implementation. All roles may read existing tests. "
                "Coder candidate excludes Tester development tests. This benchmark contract overrides local demo test-edit guidance."
            )
        self.client.trace_event(context, "agent_started", request=request)
        try:
            output = await self._run(role, request, context)
        except AgentPaused:
            raise
        except (Exception, asyncio.CancelledError) as exc:
            frames = [
                {
                    "file": Path(frame.filename).name,
                    "line": frame.lineno,
                    "function": frame.name,
                }
                for frame in traceback.extract_tb(exc.__traceback__)
            ]
            self.client.trace_event(
                context,
                "agent_failed",
                error_kind=type(exc).__name__,
                code=exc.code
                if isinstance(exc, AgentExecutionError)
                else (exc.reason if isinstance(exc, RunGuardError) else None),
                stack=frames,
            )
            raise
        if not docker_mode and role.spec.id in ("coder", "tester"):
            self._refresh_repo_map(request, context)
        self.client.trace_event(
            context,
            "agent_completed",
            output=output.output if isinstance(output, RoleHandoff) else output,
            runtime=output.runtime if isinstance(output, RoleHandoff) else {},
        )
        return output

    def _refresh_repo_map(self, request: dict, context: dict) -> None:
        """Rebuild the task's repo map after a Coder/Tester turn, focused on the task targets and changed files."""
        reference = (request.get("context_files") or {}).get("repo_map")
        if not isinstance(reference, dict):
            return
        workspace = self.tools.workspace
        task = (request.get("artifacts") or {}).get("task") or {}
        targets = task.get("target_paths") or [
            *(task.get("existing_target_files") or []), *(task.get("missing_target_paths") or [])]
        changed = sorted({*getattr(workspace, "coder_paths", ()), *getattr(workspace, "tester_paths", ())})
        focus = [str(item.get("path") if isinstance(item, dict) else item) for item in targets] + changed
        rebuilt = refresh_repo_map(workspace.project, workspace.root, reference, focus)
        if rebuilt is not None:
            self.client.trace_event(context, "repo_map_refreshed", path=rebuilt["path"],
                                    changed=rebuilt["sha256"] != reference.get("sha256"),
                                    files_shown=rebuilt["files_shown"], files_total=rebuilt["files_total"],
                                    focus_paths=len(focus))

    def _emit(self, state, **event):
        self.client.trace.emit(state["context"], **event)

    def _transition(self, state, target):
        transition(state, target, lambda **event: self._emit(state, **event))

    def _compatibility(self):
        # Include current code and registry, rather than trusting stale caller provenance.
        root = Path(__file__).resolve().parents[4]
        source = hashlib.sha256()
        for path in sorted((root / "src").rglob("*.py")):
            source.update(str(path.relative_to(root)).encode())
            source.update(path.read_bytes())
        return digest(
            {
                "source": source.hexdigest(),
                "registry": self.registry.snapshot(),
                "provenance": self.provenance,
                "llm": self.client.config.model_dump(mode="json"),
                "configs": {
                    str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in sorted((root / "configs").rglob("*.yaml"))
                },
                "log": str(self.client.log_path.resolve()),
                "token_limit": self.token_limit,
                "auto_approve": self.auto_approve,
                "approval_tools": sorted(self.approval_tools) if self.approval_tools is not None else None,
            }
        )

    def _restore_trace_sequence(self):
        maximum = self.client.trace.sequence
        if self.client.log_path.exists():
            with self.client.log_path.open(encoding="utf-8") as stream:
                for line in stream:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        raise LifecycleError("resume_trace_incomplete") from None
                    sequence = event.get("sequence")
                    if type(sequence) is not int or sequence < 1:
                        raise LifecycleError("resume_trace_invalid")
                    maximum = max(maximum, sequence)
        self.client.trace.sequence = maximum

    async def resume(
        self, invocation_id: str, *, approval: ApprovalDecision | None = None
    ) -> dict | str | RoleHandoff:
        state = self.checkpoints.load(invocation_id)
        with self.checkpoints.lock(state["run_id"]):
            state = self.checkpoints.load(invocation_id)
            if (
                state.get("compatibility") != self._compatibility()
                or state["context"].get("agent_call_id") != invocation_id
                or state["request"].get("run_id") != state["run_id"]
                or state["context"].get("run_id") != state["run_id"]
            ):
                raise LifecycleError("resume_identity_or_config_mismatch")
            if state.get("inflight"):
                raise LifecycleError("resume_unsafe_inflight")
            if not state.get("resumable"):
                raise LifecycleError("resume_redacted_payload")
            if state["status"] == "FAILED":
                raise LifecycleError("resume_terminal_failure")
            self.checkpoints.require_latest(state)
            if approval is not None:
                validate_approval(state, approval)
            self.tools.restore_runtime(state["runtime"])
            self.client.usage.restore_run(state["run_id"], state["usage"])
            self._restore_trace_sequence()
            if state["status"] == "COMPLETED":
                stored = state["result"]
                return (
                    RoleHandoff(stored["output"], stored["runtime"])
                    if stored["handoff"]
                    else stored["output"]
                )
            self._guard(state)
            context = state["context"]
            if approval is not None:
                if not approval.approve:
                    self._transition(state, "FAILED")
                    state["error"] = "approval_rejected"
                    self._save(state)
                    raise LifecycleError("approval_rejected")
                state["approved_operation"] = state["pending_approval"]
            self._emit(state, event="lifecycle_resumed", revision=state["revision"])
            result = await self._drive(state)
            self.client.trace_event(
                context,
                "agent_completed",
                output=result.output if isinstance(result, RoleHandoff) else result,
                runtime=result.runtime if isinstance(result, RoleHandoff) else {},
            )
            return result

    def _save(self, state):
        started = time.perf_counter()
        state["runtime"] = self.tools.snapshot_runtime(refresh_workspace=False)
        state["usage"] = self.client.usage.export_run(state["run_id"])
        snapshot_done = time.perf_counter()
        import base64

        baseline = state["runtime"]["workspace"]["baseline_files"]
        cached = getattr(self, "_baseline_redaction", None)
        if (cached is None or cached[0] != baseline or cached[1] != self.client.trace.secrets
                or cached[3] != state["run_id"]):
            text = {name: base64.b64decode(data).decode("utf-8", errors="replace")
                    for name, data in baseline.items()}
            _, baseline_changed = self.client.trace.redact_checked(text)
            cached = (dict(baseline), self.client.trace.secrets, not baseline_changed, state["run_id"])
            self._baseline_redaction = cached
        runtime = state["runtime"]
        probe_view = {
            **state,
            "runtime": {
                **runtime,
                "workspace": {
                    key: value
                    for key, value in runtime["workspace"].items()
                    if key != "baseline_files"
                },
            },
        }
        safe, probe_changed = self.client.trace.redact_checked(probe_view)
        changed = not cached[2] or probe_changed
        if changed:
            state["resumable"] = False
            safe["runtime"]["workspace"]["baseline_files"] = {}
            safe["resumable"] = False
        else:
            safe["runtime"]["workspace"]["baseline_files"] = dict(baseline)
        redaction_done = time.perf_counter()
        metrics = self.checkpoints.save(safe)
        state["revision"] = safe["revision"]
        self._emit(state, event="checkpoint_timing", phase=state["phase"], revision=state["revision"],
                   snapshot_ms=round((snapshot_done - started) * 1000, 3),
                   redact_ms=round((redaction_done - snapshot_done) * 1000, 3),
                   total_ms=round((time.perf_counter() - started) * 1000, 3), **(metrics or {}))

    async def _run(self, role, request, context):
        executor_deadline = getattr(self.tools.workspace.executor, "deadline", None)
        deadline = request.get("deadline_at")
        effective = self.provenance.get("effective_config", {})
        defaults = effective.get("chain_limits", effective.get("harness", {}))
        role_timeout = self.role_timeout(
            role.spec.name, defaults.get("agent_timeout_seconds")
        )
        if role_timeout is not None:
            role_deadline = time.time() + role_timeout
            deadline = (
                min(deadline, role_deadline) if deadline is not None else role_deadline
            )
        if executor_deadline is not None:
            executor_wall_deadline = time.time() + executor_deadline - time.monotonic()
            deadline = (
                min(deadline, executor_wall_deadline)
                if deadline is not None
                else executor_wall_deadline
            )
        state = {
            "invocation_id": context["agent_call_id"],
            "run_id": request["run_id"],
            "revision": 0,
            "context": context,
            "request": request,
            "status": "IDLE",
            "phase": "reason",
            "turn": 0,
            "call_budget": role.spec.max_llm_calls,
            "call_extensions": 0,
            "last_extension_edit_count": (
                getattr(self.tools.workspace, "test_edit_count", 0)
                if role.spec.name == "Tester"
                else self.tools.workspace.code_edit_count
            ),
            "messages": self._build_initial_messages(role, request, context),
            "code_edits_before": self.tools.workspace.code_edit_count,
            "environment_revision": self.tools.workspace.environment.revision,
            "compatibility": self._compatibility(),
            "deadline_at": deadline,
            "inflight": None,
            "receipts": {},
            "resumable": True,
            "pending_approval": None,
            "approved_operation": None,
        }
        self._transition(state, "PLANNING")
        self._save(state)
        return await self._drive(state)

    async def _drive(self, state):
        identifier = state["invocation_id"]
        self._active_states[identifier] = state
        try:
            timeout = (
                None
                if state["deadline_at"] is None
                else max(0, state["deadline_at"] - time.time())
            )
            role_spec = self.registry.get(state["context"]["role"]).spec
            extra_budget = (
                self.l3_coder_max_extra_calls
                if role_spec.name == "Coder" and state["context"].get("level") == "L3"
                else self.l3_tester_max_extra_calls
                if role_spec.name == "Tester" and state["context"].get("level") == "L3"
                else 0
            )
            max_possible_calls = role_spec.max_llm_calls + extra_budget
            async with asyncio.timeout(timeout):
                result = await build_event_loop(self).ainvoke(
                    state,
                    {
                        "recursion_limit": (2 * self.max_tool_calls_per_turn + 8) * max_possible_calls + 32
                    },
                )
            self._save_coder_session(result)
            stored = result["result"]
            return (
                RoleHandoff(stored["output"], stored["runtime"])
                if stored["handoff"]
                else stored["output"]
            )
        except AgentPaused:
            raise
        except (Exception, asyncio.CancelledError) as exc:
            latest = self._active_states[identifier]
            if latest["status"] not in {"FAILED", "COMPLETED"}:
                self._transition(latest, "FAILED")
                latest["error"] = getattr(
                    exc, "code", getattr(exc, "reason", type(exc).__name__)
                )
                # Preserve the original failure if the workspace was destroyed by cancellation.
                try:
                    self._save(latest)
                except (OSError, ValueError, TimeoutError):
                    pass
            raise
        finally:
            self._active_states.pop(identifier, None)

    def _guard(self, state):
        self._check_budget(state["request"])
        if state["deadline_at"] is not None and time.time() >= state["deadline_at"]:
            raise TimeoutError("Lifecycle deadline exceeded")

    async def _step(self, state, phase):
        self._active_states[state["invocation_id"]] = state
        self._guard(state)
        await getattr(self, "_" + phase)(state)
        if phase != "reason":
            self._save(state)
        return state

    def _effective_call_budget(self, state, role, call_context) -> int:
        """Trần lượt gọi hiện tại; Coder (+10, bước +5) và Tester (+6, bước +3) ở L3 được gia hạn nếu có tiến triển ghi file mới."""
        effective_max = int(state.get("call_budget", role.spec.max_llm_calls))
        if call_context.get("level") != "L3":
            return effective_max
        handoff_turn = effective_max - 1 if effective_max >= 3 else effective_max
        if state["turn"] < handoff_turn:
            return effective_max
        if role.spec.name == "Coder" and self.l3_coder_max_extra_calls > 0:
            edits = self.tools.workspace.code_edit_count
            max_extra, step = self.l3_coder_max_extra_calls, self.l3_coder_extension_step
            event_name, count_key = "coder_budget_extended", "code_edit_count"
        elif role.spec.name == "Tester" and self.l3_tester_max_extra_calls > 0:
            edits = getattr(self.tools.workspace, "test_edit_count", 0)
            max_extra, step = self.l3_tester_max_extra_calls, self.l3_tester_extension_step
            event_name, count_key = "tester_budget_extended", "test_edit_count"
        else:
            return effective_max
        prev_edits = int(state.get("last_extension_edit_count", state.get("code_edits_before", 0)))
        used_extra = int(state.get("call_extensions", 0))
        if edits > prev_edits and used_extra < max_extra:
            grant = min(step, max_extra - used_extra)
            effective_max += grant
            state["call_budget"] = effective_max
            state["call_extensions"] = used_extra + grant
            state["last_extension_edit_count"] = edits
            self.client.trace_event(
                call_context,
                event_name,
                added_calls=grant,
                new_max_llm_calls=effective_max,
                total_extra_calls=state["call_extensions"],
                previous_edit_count=prev_edits,
                **{count_key: edits},
            )
        return effective_max

    def _prefix_reuse(self, context, tools, messages):
        """Shared leading text with this role's previous request on the same work (same or previous activation).

        Tools come first, as providers place them before the messages."""
        key = (context.get("run_id"), context.get("work_id") or context.get("task_id"), context.get("role"))
        current = encoded([tools, messages])
        previous_call, previous = self._last_requests.get(key, (None, None))
        scope = "same_activation" if previous_call == context.get("agent_call_id") else "previous_activation"
        self._last_requests[key] = (context.get("agent_call_id"), current)
        return prefix_reuse(previous, current, scope=scope)

    async def _reason(self, state):
        role, context = (
            self.registry.get(state["context"]["role"]),
            state["context"],
        )
        turn = state["turn"] + 1
        state["turn"] = turn
        call_context = state["call_context"] = {**context, "turn": turn}
        effective_max = self._effective_call_budget(state, role, call_context)
        if turn > effective_max:
            raise AgentExecutionError("agent_call_limit")
        model_name = self._model_name(role.spec)
        raw_declarations = self.tools.declarations(role, exclude_tools=self._excluded_tools(role))
        if self.summary_policy is not None:
            await self._summarize_if_needed(state, role, call_context, raw_declarations, model_name)
        messages = state["messages"]
        tail_notes: list[str] = []
        # Giữ messages[0] (system) và messages[1] (user_init) bất biến 100% suốt vòng đời activation để giữ KV-cache.
        # Mọi trạng thái động (cảnh báo gần hết lượt, tiến độ Coder, gần deadline <120s)
        # chỉ được nối vào tin nhắn `[Harness note]` ở cuối `prepared` (không sửa prefix).
        preparation_started = time.perf_counter()
        # Model nhận nguyên vẹn lịch sử (không cắt/nén); bản sao nông chỉ để nối `[Harness note]` mà không sửa state.
        prepared = list(messages)
        remaining = effective_max - turn
        handoff_turn = effective_max - 1 if effective_max >= 3 else effective_max
        tool_turns_left = max(0, handoff_turn - turn)
        if 0 < tool_turns_left <= 2:
            tail_notes.append(
                f"Prepare to hand off: {tool_turns_left} tool-enabled model call(s) remain including this call. "
                f"Tools will be unavailable starting at call {handoff_turn}. "
                "Stop broad exploration. Use remaining tools only for essential missing evidence, "
                "then return the required handoff from observed results. Report uncertainties and "
                "unfinished checks as blockers; do not invent results. Do not emit DSML to bypass unavailable tools."
            )
        if role.spec.name == "Tester" and tool_turns_left > 0:
            if self.tools.workspace.test_spec is None:
                tail_notes.append(
                    "No test suite has been selected. Prioritize identifying the repository's native test command "
                    "and calling run_tests(command=[...], cwd='.', env={}) while tools are available. "
                    "run_command probes and Coder evidence do not select your test suite. "
                    "Choose a focused suite covering the acceptance criteria before optional exploration; "
                    "do not guess a framework or weaken assertions to obtain a pass."
                )
            elif tool_turns_left <= 2:
                tail_notes.append(
                    "A test suite is selected. Prioritize running it on any updated tests via run_tests, "
                    "then hand off observed failures, coverage gaps and blockers. Avoid unrelated probes."
                )
        if role.spec.name == "Coder":
            seconds = None if state["deadline_at"] is None else max(0, int(state["deadline_at"] - time.time()))
            deadline_near = seconds is not None and seconds < 120
            # Chỉ đính kèm Runtime progress khi sắp hết lượt (<= 3 lượt còn lại) hoặc sắp chạm deadline (<120s)
            # để tránh chèn message tạm ở cuối mọi lượt làm vỡ prefix cache của Coder.
            if remaining <= 2 or deadline_near:
                progress = {
                    "calls_left_including_this": remaining + 1,
                    "max_llm_calls": effective_max,
                    "evidence": self.tools.coder_progress(context),
                    "code_edit_count": self.tools.workspace.code_edit_count,
                }
                if context.get("level") == "L3" and self.l3_coder_max_extra_calls > 0:
                    used_extra = int(state.get("call_extensions", 0))
                    progress["extra_calls_used"] = used_extra
                    progress["extra_calls_available"] = max(0, self.l3_coder_max_extra_calls - used_extra)
                if deadline_near:
                    progress["deadline_near"] = True
                progress_line = (
                    "Runtime progress: "
                    + json.dumps(progress, ensure_ascii=False, sort_keys=True)
                    + " Hand off after adequate successful smoke checks. Expand checks or reverse an edit only for new failure, feedback or concrete risk."
                )
                if deadline_near:
                    progress_line += " Deadline is near (<120s remaining): prioritize a truthful handoff and state unfinished checks."
                tail_notes.append(progress_line)
        if remaining <= 1:
            tail_notes.append(
                f"You have {remaining + 1} model call(s) left including this call. "
                "Prioritize a truthful structured handoff. Report unfinished work and blockers."
            )
        final_call = turn >= handoff_turn
        if final_call:
            if not state.get("output_recoveries"):
                tail_notes.append(
                    f"This {'final' if remaining == 0 else 'handoff'} call has no tools (tool_choice=none). "
                    "Return one concise complete JSON object matching output_schema using observed evidence only; "
                    "avoid repeated explanations and do not claim unexecuted tests passed."
                )
            self.client.trace_event(
                call_context,
                "agent_final_call",
                max_llm_calls=effective_max,
                repair_call_reserved=remaining > 0,
            )
        if tail_notes:
            prepared.append({"role": "user", "content": "[Harness note]\n" + "\n".join(tail_notes)})
        # Giữ nguyên `tools_schema` cả ở lượt final_call (chỉ tắt bằng tool_choice="none") để bảo toàn KV-cache.
        effective_tools = raw_declarations
        effective_tool_choice = "none" if (final_call and effective_tools) else "auto"
        call_context["context_metrics"] = {
            "before": request_metrics(messages, raw_declarations, model=model_name),
            "after": request_metrics(prepared, effective_tools, model=model_name),
            "preparation_ms": round((time.perf_counter() - preparation_started) * 1000, 3),
            "prefix_reuse": self._prefix_reuse(context, effective_tools, prepared),
        }
        state["inflight"] = {"kind": "llm", "turn": turn}
        self._save(state)
        try:
            completion = await self.client.complete(
                prepared,
                context=call_context,
                tools=effective_tools,
                tool_choice=effective_tool_choice,
                allow_empty=False,
                model_ref=self._model_ref(role.spec),
            )
        except CompletionFormatError as exc:
            call_context["llm_call_id"] = exc.call_id
            state.update(message={"role": "assistant", "content": exc.content}, completion_error=exc.code)
        else:
            call_context["llm_call_id"] = completion.call_id
            state.update(message=completion.message, completion_error=None)
        state.update(inflight=None, phase="decide")
        self._save(state)
        self._guard(state)

    async def _summarize_if_needed(self, state, role, call_context, tools, model_name) -> None:
        """T4: when the request exceeds `trigger_tokens`, replace the old middle of `state["messages"]` with a summary.

        The summary call sends the unchanged conversation (same model, tools and order) plus the summary instruction at
        the end, so the provider's prompt cache covers the history. It does not count as a role turn. On any failure
        the role continues with its full history."""
        policy = self.summary_policy
        messages = state["messages"]
        tokens = estimate_tokens({"messages": messages, "tools": tools}, model=model_name)
        if tokens <= policy.trigger_tokens:
            return
        cut = summary_cut(messages, policy.keep_recent_turns)
        if cut is None:
            return
        trace = {"tokens_before": tokens, "trigger_tokens": policy.trigger_tokens,
                 "replaced_messages": cut - 2, "kept_recent_messages": len(messages) - cut}
        summary_context = {**call_context, "purpose": "context_summary"}
        try:
            if self._summary_prompt is None:
                self._summary_prompt = load_summary_prompt()
            completion = await self.client.complete(
                [*messages, {"role": "user", "content": self._summary_prompt}],
                context=summary_context,
                tools=tools,
                tool_choice="none" if tools else "auto",
                allow_empty=False,
                model_ref=self._model_ref(role.spec),
            )
            text = str(completion.message.get("content") or "").strip()
            if not text:
                raise ValueError("empty summary")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a failed summary must never stop the role
            self.client.trace_event(call_context, "context_summary_failed", **trace,
                                    error=f"{type(exc).__name__}: {exc}"[:500])
            return
        archive = self.client.log_path.parent / "context_summaries" / (
            f"{call_context.get('agent_call_id', 'agent')}-turn{call_context.get('turn')}.json")
        archive.parent.mkdir(parents=True, exist_ok=True)
        archive.write_text(json.dumps({"replaced": messages[2:cut], "summary": text}, ensure_ascii=False, indent=1),
                           encoding="utf-8")
        state["messages"] = [*messages[:2], summary_message(text), *messages[cut:]]
        self.client.trace_event(
            call_context, "context_summarized", **trace,
            tokens_after=estimate_tokens({"messages": state["messages"], "tools": tools}, model=model_name),
            summary_chars=len(text), summary_llm_call_id=completion.call_id, archive=str(archive))

    def _validate_contract(
        self, role_name: str, content: str, state: dict
    ) -> tuple[dict | None, tuple[str, str] | None]:
        max_calls = int(state.get("call_budget", self.registry.get(role_name).spec.max_llm_calls))
        handoff_turn = max_calls - 1 if max_calls >= 3 else max_calls
        try:
            model = parse_role_output(role_name, content)
        except OutputFormatError as exc:
            if has_dsml_tool_call(content):
                detail = (
                    "Tools are unavailable. Return one JSON object matching output_schema; no tool calls or DSML."
                    if state["turn"] >= handoff_turn
                    else "Use native tool_calls while tools are available, never DSML text. Otherwise return one JSON object matching output_schema."
                )
                return None, ("invalid_tool_call_format", detail)
            return None, ("invalid_output", str(exc))
        parsed = model.model_dump()
        artifacts = state["request"].get("artifacts") or {}
        catalog = artifacts.get("ac_catalog") or derive_ac_catalog(
            artifacts.get("spec"), task_artifact=artifacts.get("task")
        )
        if role_name == "Planner":
            if catalog and not planner_covers_criteria(parsed, catalog):
                return None, (
                    "invalid_output",
                    f"steps[].ac_ids must cover all acceptance criteria exactly: {sorted(catalog)}",
                )
        elif role_name == "Tester":
            if self.tools.workspace.test_spec is None:
                return None, (
                    "missing_test_command",
                    "No test suite was selected. Inspect the repo and call run_tests(command=[...], cwd='.', env={}) before handing off.",
                )
            if catalog and not set(parsed["covered_ac_ids"]).issubset(catalog):
                return None, (
                    "invalid_output",
                    f"covered_ac_ids contains unknown IDs; allowed: {sorted(catalog)}",
                )
        elif role_name == "Reviewer":
            if catalog and not set(parsed["covered_ac_ids"]).issubset(catalog):
                return None, (
                    "invalid_output",
                    f"covered_ac_ids contains unknown IDs; allowed: {sorted(catalog)}",
                )
            if (
                catalog
                and parsed["decision"] == "approve"
                and set(parsed["covered_ac_ids"]) != set(catalog)
            ):
                return None, (
                    "invalid_output",
                    f"Approving review must cover all acceptance criteria in covered_ac_ids: {sorted(catalog)}",
                )
        return parsed, None

    async def _decide(self, state):
        message, context = state["message"], state["call_context"]
        max_calls = int(state.get("call_budget", self.registry.get(context["role"]).spec.max_llm_calls))
        handoff_turn = max_calls - 1 if max_calls >= 3 else max_calls
        completion_error = state.pop("completion_error", None)
        if completion_error:
            self._recover_output(
                state,
                completion_error,
                ("Tools are unavailable. Return the required handoff JSON, no DSML. "
                 if state["turn"] >= handoff_turn
                 else "Use native tool_calls while tools are available; otherwise return the required handoff. ")
                + "The prior completion had an invalid format or was empty/cut off. Return a complete replacement. "
                "Preserve all required fields and acceptance criteria; avoid repeated explanations.",
            )
            return
        calls = message.get("tool_calls") or []
        for call in calls if isinstance(calls, list) else ():
            # A tool without parameters may arrive with empty arguments (streamed calls send no argument delta).
            # That is `{}`: an empty string is not JSON, would be refused here, and the provider rejects it with
            # HTTP 400 when this assistant message is sent back on the next turn.
            function = call.get("function") if isinstance(call, dict) else None
            if isinstance(function, dict) and isinstance(function.get("arguments"), str) \
                    and not function["arguments"].strip():
                function["arguments"] = "{}"
        if calls:
            if state["turn"] >= handoff_turn:
                raise AgentExecutionError("agent_call_limit")
            if not isinstance(calls, list) or len(calls) > 64:
                raise AgentExecutionError("too_many_tool_calls")
            state["messages"].append(
                {
                    "role": "assistant",
                    "content": message.get("content"),
                    "tool_calls": calls,
                }
            )
            state.update(calls=calls, tool_index=0, phase="act")
        else:
            content = message.get("content") or ""
            parsed, error = self._validate_contract(context["role"], content, state)
            if error is not None:
                self._recover_output(state, *error)
                return
            state["validated_output"] = parsed
            state["phase"] = "finalize"

    def _recover_output(self, state, code, detail):
        self._guard(state)
        context = state["call_context"]
        detail = self.client.trace.redact(detail)[:1200]
        self.client.trace_event(context, "output_invalid", code=code, detail=detail)
        if state.get("output_recoveries", 0) or state["turn"] >= int(state.get("call_budget", self.registry.get(context["role"]).spec.max_llm_calls)):
            self.client.trace_event(context, "output_recovery_failed", code=code)
            raise AgentExecutionError(code)
        state["output_recoveries"] = 1
        if state["message"].get("content"):
            state["messages"].append({"role": "assistant", "content": state["message"]["content"]})
        state["messages"].append(
            {"role": "user", "content": "Correct the response format once using the required output_schema. "
             "Use only observed evidence; do not repeat completed operations. " + detail})
        state["phase"] = "reason"
        self.client.trace_event(context, "output_recovery_started", code=code)

    async def _execute_tool(self, role, name, arguments, *, context, **kwargs):
        state = self._active_states[context["agent_call_id"]]
        identifier = kwargs.get("tool_call_id")
        operation_id = (
            f"turn:{context['turn']}:{state['tool_index']}:{identifier}"
            if identifier
            else f"finalize:{state['turn']}:" + kwargs.get("origin", "adapter") + ":" + name
        )
        operation = {
            "id": operation_id,
            "name": name,
            "arguments_hash": digest(arguments),
        }
        receipt = state["receipts"].get(operation_id)
        if receipt is not None:
            if receipt["operation"] != operation:
                raise LifecycleError("operation_identity_mismatch")
            return deepcopy(receipt["observation"])
        self._guard(state)
        requires_approval = not self.auto_approve and (self.approval_tools is None or name in self.approval_tools)
        if requires_approval and state.get("approved_operation") != operation:
            if state["status"] != "WAITING_HUMAN_APPROVAL":
                self._transition(state, "WAITING_HUMAN_APPROVAL")
                state["pending_approval"] = operation
                self._save(state)
                self._emit(
                    state,
                    event="lifecycle_paused",
                    revision=state["revision"],
                    operation=operation,
                )
            if self.approval_handler is None:
                raise AgentPaused(state["invocation_id"], state["revision"], "approval_required")
            decision = await self.approval_handler({
                "invocation_id": state["invocation_id"], "revision": state["revision"],
                "operation_id": operation_id, "arguments_hash": operation["arguments_hash"],
                "role": role.spec.name, "tool": name, "arguments": deepcopy(arguments),
                "workspace": str(self.tools.workspace.root),
            })
            validate_approval(state, decision)
            if not decision.approve:
                raise LifecycleError("approval_rejected")
            self._guard(state)

        state["approved_operation"] = state["pending_approval"] = None
        self._transition(state, "EXECUTING_TOOL")
        state["inflight"] = operation
        self._save(state)
        observation = await self._perform_tool(
            role, name, arguments, context={**context, "operation_id": operation_id}, **kwargs
        )
        state["receipts"][operation_id] = {
            "operation": operation,
            "observation": observation,
        }
        state["inflight"] = None
        self._transition(state, "PLANNING")
        self._save(state)
        return observation

    async def _act(self, state):
        call = state["calls"][state["tool_index"]]
        if (
            not isinstance(call, dict)
            or not isinstance(call.get("id"), str)
            or not call["id"]
            or call.get("type") != "function"
            or not isinstance(call.get("function"), dict)
        ):
            raise AgentExecutionError("invalid_tool_call")
        function, context = call["function"], state["call_context"]
        if state["tool_index"] >= self.max_tool_calls_per_turn:
            observation = {
                "ok": False,
                "error_kind": "ToolBatchLimitExceeded",
                "error": (
                    f"Per-turn tool batch limit ({self.max_tool_calls_per_turn}) reached; "
                    "previous calls in this turn succeeded — re-issue this call in the next turn."
                ),
            }
            self.client.trace_event(
                context,
                "tool_batch_limit_exceeded",
                tool_call_id=call["id"],
                tool_name=function.get("name"),
                tool_index=state["tool_index"],
                max_tool_calls_per_turn=self.max_tool_calls_per_turn,
            )
            state.update(observation=observation, phase="observe")
            return
        try:
            arguments = json.loads(function["arguments"])
        except (ValueError, KeyError, TypeError) as exc:
            detail = f"Invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}" if isinstance(exc, json.JSONDecodeError) else "Tool arguments must be a JSON object"
            observation = {"ok": False, "error": detail}
            self.client.trace_event(
                context,
                "tool_arguments_invalid",
                tool_call_id=call["id"],
                tool_name=function.get("name"),
                arguments=function.get("arguments"),
                observation=observation,
            )
        else:
            observation = await self._execute_tool(
                self.registry.get(context["role"]),
                function.get("name"),
                arguments,
                context=context,
                tool_call_id=call["id"],
            )
            if (
                function.get("name") == "run_tests"
                and isinstance(observation, dict)
                and observation.get("ok")
                and isinstance(observation.get("result"), dict)
            ):
                state["last_test_run"] = {
                    "code_edits": self.tools.workspace.code_edit_count,
                    "test_edits": getattr(self.tools.workspace, "test_edit_count", 0),
                    "test_spec": deepcopy(self.tools.workspace.test_spec),
                    "result": deepcopy(observation["result"]),
                }
        state.update(observation=observation, phase="observe")

    def _test_run_view(self, state, call, observation):
        """Model-facing copy of a run_tests observation: failing tests and the output tail, with the full report in
        a read-only `.raac/context/` file. `last_test_run`, the runtime report and the trace keep the full result."""
        function = call.get("function") or {}
        role = self.registry.get(state["context"]["role"])
        if (
            function.get("name") != "run_tests"
            or not observation.get("ok")
            or not isinstance(observation.get("result"), dict)
            or role.spec.id not in CONTEXT_FILE_ROLES
            or "read_file" not in role.spec.tools
            or getattr(self.tools.workspace, "execution_mode", "local") == "docker"
        ):
            return observation
        context = state["context"]
        try:
            view = externalize_test_report(
                observation["result"],
                self.tools.workspace.project,
                role_context_dir(context.get("run_id"), context.get("work_id"), role.spec.id) + "/tests",
                f"{call['id']}.json",
            )
        except OSError:
            return observation
        return observation if view is observation["result"] else {**observation, "result": view}

    async def _observe(self, state):
        call = state["calls"][state["tool_index"]]
        observation = self._test_run_view(state, call, state.pop("observation"))
        state["messages"].append(
            {
                "role": "tool",
                "tool_call_id": call["id"],
                "content": json.dumps(observation, ensure_ascii=False, sort_keys=True),
            }
        )
        state["tool_index"] += 1
        state["phase"] = (
            "act" if state["tool_index"] < len(state["calls"]) else "reason"
        )

    async def _finalize(self, state):
        output = await self._finalize_output(state)
        if output is None:
            return
        handoff = isinstance(output, RoleHandoff)
        state["result"] = {
            "handoff": handoff,
            "output": output.output if handoff else output,
            "runtime": output.runtime if handoff else {},
        }
        self._transition(state, "COMPLETED")
        state["phase"] = "done"

    async def _finalize_output(self, state):
        context = state["context"]
        role = self.registry.get(context["role"])
        name, request = role.spec.name, state["request"]
        message, call_context = state["message"], state["call_context"]
        environment_revision = state["environment_revision"]
        content = message.get("content") or ""
        output = (
            deepcopy(state["validated_output"])
            if state.get("validated_output") is not None
            else parse_role_output(name, content).model_dump()
        )
        if name == "Coder":
            stage = "workspace_diff"
            try:
                patch = self.tools.workspace.current_patch()
                stage = "diff_validation"
                if patch:
                    patch = validate_unified_diff(patch)
            except (ValueError, OSError) as exc:
                self.client.trace_event(
                    call_context, "coder_patch_failed", stage=stage,
                    error_kind=type(exc).__name__, detail=str(exc),
                )
                raise AgentExecutionError("patch_generation_failed") from exc
            final_hash = hashlib.sha256(
                (self.tools.workspace.baseline_ref + "\0" + patch).encode()
            ).hexdigest()
            return RoleHandoff(
                output,
                {
                    "patch": patch,
                    "patch_hash": final_hash,
                    "summary": output["summary"],
                    "blockers": list(output.get("blockers") or []),
                    "execution_evidence": self.tools.execution_evidence(
                        context, final_hash
                    ),
                    "repository_changes": [
                        {
                            "path": path,
                            "deleted": not (self.tools.workspace.root / path).is_file(),
                        }
                        for path in sorted(self.tools.workspace.coder_paths)
                    ],
                },
            )
        if name == "Tester":
            last = state.get("last_test_run")
            fresh = (
                isinstance(last, dict)
                and last.get("code_edits") == self.tools.workspace.code_edit_count
                and last.get("test_edits") == getattr(self.tools.workspace, "test_edit_count", 0)
                and last.get("test_spec") == self.tools.workspace.test_spec
                and self.tools.workspace.test_spec is not None
            )
            if fresh:
                observed = deepcopy(last["result"])
            else:
                checked = await self._execute_tool(
                    role, "run_tests", {}, context=call_context, origin="adapter_validation"
                )
                observed = (
                    checked["result"]
                    if checked["ok"]
                    else {
                        "status": "error",
                        "tests_run": 0,
                        "failed": 0,
                        "test_cases": [],
                        "summary": checked["error"],
                    }
                )
            results = observed.get("results") or [
                {
                    "test": "<observed test execution>",
                    "status": observed["status"]
                    if observed.get("status") in {"passed", "failed", "error", "skipped"}
                    else "error",
                    "details": observed.get("summary", ""),
                }
            ]
            runtime = {
                key: observed[key]
                for key in ("status", "tests_run", "failed", "test_cases", "summary")
            }
            runtime.update(
                {
                    key: observed[key]
                    for key in ("skipped", "expected_failures", "report_mode")
                    if key in observed
                }
            )
            runtime["results"] = results
            runtime["observation_ref"] = observed.get("observation_ref")
            runtime["generated_tests"] = sorted(getattr(self.tools.workspace, "tester_paths", ()))
            runtime["summary"] = runtime["summary"] or "Observed local test execution"
            runtime["patch_hash"] = (request.get("artifacts") or {}).get("patch_hash", "")
            return RoleHandoff(output, runtime)
        if name == "Reviewer":
            return RoleHandoff(
                output, {"patch_hash": (request.get("artifacts") or {}).get("patch_hash", "")}
            )
        return output
