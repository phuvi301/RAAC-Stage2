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
    parse_role_output,
)
from raac.common.coder_report import (
    looks_like_diff,
    parse_coder_report,
    render_coder_report,
)
from raac.common.errors import (
    AgentExecutionError,
    RunGuardError,
    WorkspaceSnapshotError,
)
from raac.harness.layer2_core.context_manager import (
    CONCISE_VERSION,
    RoleContextPolicy,
    compact_tools,
    compact_transcript_message,
    find_active_read_in_messages,
    mask_old_observations,
    prepare_messages,
)
from raac.harness.layer2_core.context_metrics import estimate_tokens, request_metrics
from raac.harness.layer2_core.memory.short_term import (
    ShortTermMemory,
    ShortTermMemoryPolicy,
    action_receipt,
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
        context_policy: RoleContextPolicy | None = None,
        memory_policy: ShortTermMemoryPolicy | None = None,
        auto_approve: bool = True,
        approval_handler=None,
        approval_tools: frozenset[str] | None = None,
        role_model_refs: dict[str, str] | None = None,
        l3_coder_max_extra_calls: int = 10,
        l3_coder_extension_step: int = 5,
    ):
        self.role_model_refs = dict(role_model_refs or {})
        self.l3_coder_max_extra_calls = max(0, int(l3_coder_max_extra_calls))
        self.l3_coder_extension_step = max(1, int(l3_coder_extension_step))
        client.config.resolve_role_models(
            {role.id: self._model_ref(role) for role in registry.roles.values()}
        )
        self.registry, self.client, self.tools = registry, client, tools
        self.provenance = provenance
        self.token_limit = token_limit
        self.context_policy = context_policy or RoleContextPolicy()
        self.memory_policy = memory_policy or ShortTermMemoryPolicy()
        self._memory_sessions = {}
        self.auto_approve = auto_approve
        self.approval_handler = approval_handler
        self.approval_tools = approval_tools
        self.checkpoints = CheckpointStore(client.log_path.parent / "lifecycle.sqlite3")
        self._active_states = {}
        # (run, work, role) -> the role's most recent turn, handed to its next turn as previous_attempt.
        self._last_transcripts = {}
        # (run_id, task_id, work_id) -> saved Coder conversation for append-only continuation across retry rounds.
        self._coder_sessions = {}

    def _model_ref(self, role_spec) -> str:
        return self.role_model_refs.get(role_spec.id, role_spec.model.ref)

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
        return hydrate_messages(role, request, compact=False)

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
        return usage["usage_complete"] and (
            self.token_limit is None or usage["total_tokens"] < self.token_limit
        )

    def _check_budget(self, request):
        usage = self.client.usage.snapshot(run_id=request["run_id"])
        if not usage["usage_complete"]:
            raise RunGuardError("usage_unavailable")
        if self.token_limit is not None and usage["total_tokens"] >= self.token_limit:
            raise RunGuardError("budget_exceeded")

    def _keep_transcript(self, state):
        """Keep the role's full conversation for its next turn and, with content tracing on, write it to disk."""
        context, request = state["context"], state["request"]
        transcript = {
            "version": 1, "run_id": request["run_id"], "work_id": request.get("work_id"),
            "role": context["role"], "round": request.get("round", 0),
            "status": state["status"], "turns": state["turn"], "agent_call_id": context["agent_call_id"],
            "messages": self.client.trace.redact(deepcopy(state["messages"])),
        }
        key = (request["run_id"], request.get("work_id"), context["role"])
        self._last_transcripts[key] = transcript
        if not self.client.trace_content:
            return
        folder = self.client.log_path.parent / "memory"
        folder.mkdir(parents=True, exist_ok=True)
        name = f"{context['role'].lower()}-r{transcript['round']}-{context['agent_call_id'][:12]}.transcript.json"
        (folder / name).write_text(json.dumps(transcript, ensure_ascii=False, indent=1), encoding="utf-8")

    def _stored_transcript(self, request, role_name):
        """The newest transcript of this role written for the same run and work, if any."""
        folder = self.client.log_path.parent / "memory"
        newest = None
        for path in folder.glob(f"{role_name.lower()}-r*.transcript.json") if folder.is_dir() else ():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if data.get("run_id") != request["run_id"] or data.get("work_id") != request.get("work_id"):
                continue
            rank = (data.get("round", 0), path.stat().st_mtime)
            if newest is None or rank > newest[0]:
                newest = (rank, data)
        return newest[1] if newest else None

    def _previous_attempt(self, request, role_name):
        """Newest messages of this role's previous turn within the token budget (chars / 4); older ones are counted."""
        budget = self.memory_policy.previous_attempt_tokens
        if not budget:
            return None
        if role_name == "Coder" and self.memory_policy.enabled:
            budget = min(budget, 2500)
        transcript = self._last_transcripts.get((request["run_id"], request.get("work_id"), role_name))
        if transcript is None:
            transcript = self._stored_transcript(request, role_name)  # a fresh runner, e.g. after a resume
        if transcript is None:
            return None
        history = transcript["messages"][2:]  # the system prompt and the task message are sent again anyway
        call_names = {}
        for msg in history:
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                for call in msg.get("tool_calls") or ():
                    if isinstance(call, dict) and call.get("id"):
                        call_names[call["id"]] = (call.get("function") or {}).get("name", "unknown")
        compacted = [
            compact_transcript_message(
                msg,
                tool_name=call_names.get(msg.get("tool_call_id"), "unknown") if isinstance(msg, dict) else "unknown",
            )
            for msg in history
        ]
        model_name = self._model_name(self.registry.get(role_name).spec) if role_name in self.registry.roles or any(r.role == role_name for r in self.registry.roles.values()) else None
        kept, used = [], 0
        for message in reversed(compacted):
            size = estimate_tokens(message, model=model_name)
            if used + size > budget:
                break
            kept.append(message)
            used += size
        kept.reverse()
        return {"round": transcript["round"], "status": transcript["status"], "turns": transcript["turns"],
                "omitted_earlier_messages": len(history) - len(kept), "estimated_tokens": used,
                "messages": kept}

    def _remember(self, context, kind, **data):
        memory = self._memory_sessions.get(context.get("agent_call_id"))
        if memory is None:
            return
        metrics = memory.append(
            kind,
            round_number=context.get("round", 0),
            snapshot_transform=action_receipt if kind != "working_notes" else None,
            **data,
        )
        # Memory is an audit artifact even when full LLM content tracing is off.
        self.client.trace.emit(context, event="memory_saved", **metrics)
        if metrics["compacted"]:
            self.client.trace.emit(
                context, event="memory_compacted", memory=memory.view(), **metrics
            )
        return metrics

    def _write_working_notes(self, context, notes):
        metrics = self._remember(context, "working_notes", notes=notes)
        return {
            "saved": True,
            "revision": metrics["revision"],
            "notes": metrics["stored_entry"]["notes"],
        }

    async def _perform_tool(self, role, name, arguments, *, context, **kwargs):
        try:
            observation = await self.tools.execute(
                role, name, arguments, context=context,
                exclude_tools=self._excluded_tools(role), **kwargs
            )
        except (Exception, asyncio.CancelledError) as exc:
            self._remember(
                context,
                "tool",
                tool=name,
                tool_call_id=kwargs.get("tool_call_id"),
                arguments=arguments,
                observation={"ok": False, "error_kind": type(exc).__name__},
            )
            raise
        self._remember(
            context,
            "tool",
            tool=name,
            tool_call_id=kwargs.get("tool_call_id"),
            arguments=arguments,
            observation=observation,
        )
        return observation

    def _file_matches(self, path, digest):
        try:
            workspace = self.tools.workspace
            text = workspace._read(workspace._path(path))
            return hashlib.sha256(text.encode()).hexdigest() == digest
        except (OSError, ValueError, UnicodeError):
            return False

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
        if name == "Coder" and self.memory_policy.enabled:
            identity = {
                key: context[key]
                for key in (
                    "run_id",
                    "task_id",
                    "work_id",
                    "scope",
                    "agent_id",
                    "registry_version",
                    "prompt_version",
                    "prompt_hash",
                )
            }
            identity["baseline_ref"] = request.get(
                "baseline_ref", self.tools.workspace.baseline_ref
            )
            memory = ShortTermMemory(
                self.client.log_path.parent / "memory",
                identity,
                self.memory_policy,
                redact=self.client.trace.redact,
            )
            if memory.revision:
                request["role_memory"] = memory.view()
                self.client.trace.emit(
                    context,
                    event="memory_loaded",
                    path=str(memory.path),
                    revision=memory.revision,
                    memory=request["role_memory"],
                )
            self._memory_sessions[context["agent_call_id"]] = memory
            if self.context_policy.enabled:
                self.tools.bind_memory(
                    context,
                    lambda notes, call_context: self._write_working_notes(
                        call_context, notes
                    ),
                )
            report = request.get("artifacts", {}).get("test_report") or {}
            self._remember(
                context,
                "round_started",
                feedback={
                    key: report[key]
                    for key in ("status", "tests_run", "failed", "blocking_issues")
                    if key in report
                },
            )
        artifacts = request.get("artifacts") if isinstance(request.get("artifacts"), dict) else {}
        # Coder có role_memory + previous_coder_report, Tester có previous_test_round (test đã sinh + ca fail):
        # không gửi lặp transcript vòng trước.
        summarized = ((name == "Coder" and request.get("role_memory"))
                      or (name == "Tester" and artifacts.get("previous_test_round")))
        if name != "Hub" and self.memory_policy.enabled and not summarized:
            previous = self._previous_attempt(request, name)
            if previous is not None:
                request["previous_attempt"] = previous
        self.client.trace_event(context, "agent_started", request=request)
        try:
            output = await self._run(role, request, context)
            if isinstance(output, RoleHandoff):
                self._remember(
                    context,
                    "handoff",
                    summary=output.runtime.get("summary"),
                    repository_changes=output.runtime.get("repository_changes", []),
                    patch_hash=hashlib.sha256(
                        (
                            request.get(
                                "baseline_ref", self.tools.workspace.baseline_ref
                            )
                            + "\0"
                            + str(output.output)
                        ).encode()
                    ).hexdigest(),
                )
        except AgentPaused:
            raise
        except (Exception, asyncio.CancelledError) as exc:
            self._remember(
                context,
                "failure",
                error_kind=type(exc).__name__,
                code=getattr(exc, "code", getattr(exc, "reason", None)),
            )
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
        finally:
            self.tools.unbind_memory(context)
            self._memory_sessions.pop(context["agent_call_id"], None)
        self.client.trace_event(
            context,
            "agent_completed",
            output=output.output if isinstance(output, RoleHandoff) else output,
            runtime=output.runtime if isinstance(output, RoleHandoff) else {},
        )
        return output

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
                "context": self.context_policy.model_dump(),
                "memory": self.memory_policy.model_dump(),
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
            saved_memory = state.get("memory")
            if saved_memory:
                memory = ShortTermMemory(
                    self.client.log_path.parent / "memory",
                    saved_memory["identity"],
                    self.memory_policy,
                    redact=self.client.trace.redact,
                )
                if memory.view() != saved_memory:
                    raise LifecycleError("resume_memory_mismatch")
                self._memory_sessions[invocation_id] = memory
                if self.context_policy.enabled:
                    self.tools.bind_memory(
                        context, lambda notes, ctx: self._write_working_notes(ctx, notes)
                    )
            try:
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
            finally:
                self.tools.unbind_memory(context)
                self._memory_sessions.pop(invocation_id, None)

    def _save(self, state):
        started = time.perf_counter()
        state["runtime"] = self.tools.snapshot_runtime(refresh_workspace=False)
        state["usage"] = self.client.usage.export_run(state["run_id"])
        memory = self._memory_sessions.get(state["invocation_id"])
        state["memory"] = memory.view() if memory else None
        snapshot_done = time.perf_counter()
        import base64

        def semantic(value):
            if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
                try:
                    return semantic(json.loads(value))
                except ValueError:
                    pass
            if isinstance(value, dict):
                return {key: semantic(item) for key, item in value.items()}
            if isinstance(value, list):
                return [semantic(item) for item in value]
            return value

        baseline = state["runtime"]["workspace"]["baseline_files"]
        cached = getattr(self, "_baseline_redaction", None)
        if (cached is None or cached[0] != baseline or cached[1] != self.client.trace.secrets
                or cached[3] != state["run_id"]):
            text = {name: base64.b64decode(data).decode("utf-8", errors="replace")
                    for name, data in baseline.items()}
            clean = semantic(self.client.trace.redact(text)) == semantic(text)
            cached = (dict(baseline), self.client.trace.secrets, clean, state["run_id"])
            self._baseline_redaction = cached
        runtime = state["runtime"]
        probe = deepcopy({**state, "runtime": {**runtime, "workspace": {
            key: value for key, value in runtime["workspace"].items() if key != "baseline_files"
        }}})
        safe = self.client.trace.redact(probe)
        changed = not cached[2] or semantic(safe) != semantic(probe)
        if changed:
            state["resumable"] = False
            safe["runtime"]["workspace"]["baseline_files"] = {}
            safe["resumable"] = False
        else:
            safe = probe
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
            "last_extension_edit_count": self.tools.workspace.code_edit_count,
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
            max_possible_calls = role_spec.max_llm_calls + (
                self.l3_coder_max_extra_calls
                if role_spec.name == "Coder" and state["context"].get("level") == "L3"
                else 0
            )
            async with asyncio.timeout(timeout):
                result = await build_event_loop(self).ainvoke(
                    state,
                    {
                        "recursion_limit": 16 * max_possible_calls + 32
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
            latest = self._active_states.pop(identifier, None)
            if latest is not None:
                try:
                    self._keep_transcript(latest)
                except (OSError, TypeError, ValueError):
                    pass  # The transcript is an aid; it never changes the role's outcome.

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
        """Trần lượt gọi hiện tại; riêng Coder ở L3 được gia hạn tối đa +l3_coder_max_extra_calls nếu có tiến triển ghi file mới."""
        effective_max = int(state.get("call_budget", role.spec.max_llm_calls))
        if (
            role.spec.name == "Coder"
            and call_context.get("level") == "L3"
            and self.l3_coder_max_extra_calls > 0
            and state["turn"] >= effective_max
        ):
            edits = self.tools.workspace.code_edit_count
            prev_edits = int(state.get("last_extension_edit_count", state.get("code_edits_before", 0)))
            used_extra = int(state.get("call_extensions", 0))
            if edits > prev_edits and used_extra < self.l3_coder_max_extra_calls:
                grant = min(self.l3_coder_extension_step, self.l3_coder_max_extra_calls - used_extra)
                effective_max += grant
                state["call_budget"] = effective_max
                state["call_extensions"] = used_extra + grant
                state["last_extension_edit_count"] = edits
                self.client.trace_event(
                    call_context,
                    "coder_budget_extended",
                    added_calls=grant,
                    new_max_llm_calls=effective_max,
                    total_extra_calls=state["call_extensions"],
                    code_edit_count=edits,
                    previous_edit_count=prev_edits,
                )
        return effective_max

    async def _reason(self, state):
        role, request, context = (
            self.registry.get(state["context"]["role"]),
            state["request"],
            state["context"],
        )
        turn = state["turn"] + 1
        state["turn"] = turn
        call_context = state["call_context"] = {**context, "turn": turn}
        effective_max = self._effective_call_budget(state, role, call_context)
        if turn > effective_max:
            raise AgentExecutionError("agent_call_limit")
        messages = state["messages"]
        tail_notes: list[str] = []
        # Giữ messages[0] (system) và messages[1] (user_init) bất biến 100% suốt vòng đời activation để giữ KV-cache.
        # Mọi trạng thái động (working_notes mới cập nhật, cảnh báo gần hết lượt, tiến độ Coder, gần deadline <120s)
        # chỉ được nối vào tin nhắn `[Harness note]` ở cuối `prepared` (không sửa prefix).
        memory = self._memory_sessions.get(state["invocation_id"])
        if memory:
            notes = next(
                (
                    item
                    for item in memory.entries
                    if item.get("kind") == "working_notes"
                ),
                None,
            )
            initial_rev = state.setdefault("initial_memory_revision", memory.revision if turn == 1 else 0)
            if notes and memory.revision > initial_rev:
                tail_notes.append(
                    "Active working_notes (updated in this activation, rev "
                    f"{memory.revision}): "
                    + json.dumps(notes["notes"], ensure_ascii=False, separators=(",", ":"), sort_keys=True)
                )
        preparation_started = time.perf_counter()
        raw_declarations = self.tools.declarations(role, exclude_tools=self._excluded_tools(role))
        prepared, metrics = prepare_messages(
            messages, self.context_policy, file_validator=self._file_matches
        )
        if metrics["after_chars"] < metrics["before_chars"]:
            self.client.trace_event(call_context, "context_compacted", **metrics)
        remaining = effective_max - turn
        handoff_turn = effective_max - (role.spec.name in {"Analyst", "Tester"})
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
        final_call = remaining == 0 or (role.spec.name in {"Analyst", "Tester"} and remaining == 1)
        if final_call:
            tail_notes.append(
                f"This {'final' if remaining == 0 else 'handoff'} call has no tools (tool_choice=none). Return the required output now: "
                + (
                    "a plain-text STEP/ISSUE/NOTES handoff report; saved files supply the patch."
                    if role.spec.name == "Coder"
                    else "one concise complete JSON object using observed results; avoid repeated explanations and do not claim unexecuted tests passed."
                )
            )
            self.client.trace_event(
                call_context, "agent_final_call", max_llm_calls=effective_max,
                repair_call_reserved=remaining > 0,
            )
        if tail_notes:
            prepared.append({"role": "user", "content": "[Harness note]\n" + "\n".join(tail_notes)})
        declarations = raw_declarations
        if self.context_policy.enabled:
            declarations = compact_tools(declarations)
        # Giữ nguyên `tools_schema` cả ở lượt final_call (chỉ tắt bằng tool_choice="none") để bảo toàn KV-cache.
        effective_tools = declarations
        effective_tool_choice = "none" if (final_call and effective_tools) else "auto"
        model_name = self._model_name(role.spec)
        call_context["context_metrics"] = {
            "before": request_metrics(messages, raw_declarations, model=model_name),
            "after": request_metrics(prepared, effective_tools, model=model_name),
            "preparation_ms": round((time.perf_counter() - preparation_started) * 1000, 3),
            "policy": self.context_policy.model_dump(),
            "concise_version": CONCISE_VERSION if self.context_policy.concise_output else None,
        }
        state["inflight"] = {"kind": "llm", "turn": turn}
        self._save(state)
        try:
            completion = await self.client.complete(
                prepared,
                context=call_context,
                tools=effective_tools,
                tool_choice=effective_tool_choice,
                allow_empty=role.spec.name == "Coder",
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

    async def _decide(self, state):
        message, context = state["message"], state["call_context"]
        completion_error = state.pop("completion_error", None)
        if completion_error:
            self._recover_output(state, completion_error,
                                 ("Tools are unavailable. Return the required handoff JSON, no DSML. "
                                  if state["turn"] >= self.registry.get(context["role"]).spec.max_llm_calls - (context["role"] in {"Analyst", "Tester"})
                                  else "Use native tool_calls while tools are available; otherwise return the required handoff. ") +
                                 "The prior completion had an invalid format or was empty/cut off. Return a complete replacement. "
                                 "Preserve all required fields and acceptance criteria; avoid repeated explanations.")
            return
        if message.get("content"):
            self._remember(context, "assistant", content=message["content"])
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
            maximum = int(state.get("call_budget", self.registry.get(context["role"]).spec.max_llm_calls))
            if state["turn"] == maximum or (context["role"] in {"Analyst", "Tester"} and state["turn"] == maximum - 1):
                raise AgentExecutionError("agent_call_limit")
            if not isinstance(calls, list) or len(calls) > 8:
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
            role = context["role"]
            try:
                parse_role_output(role, content)
            except OutputFormatError as exc:
                if has_dsml_tool_call(content):
                    maximum = self.registry.get(role).spec.max_llm_calls
                    handoff = state["turn"] >= maximum - (role in {"Analyst", "Tester"})
                    detail = ("Tools are unavailable. Return the required handoff JSON using observed results; no tool calls or DSML."
                              if handoff else "Use native tool_calls while tools are available, never DSML text. Otherwise return the required handoff.")
                    self._recover_output(state, "invalid_tool_call_format", detail)
                elif role == "Coder" and (
                    self.tools.workspace.code_edit_count != state["code_edits_before"]
                    or self.tools.workspace.coder_paths
                    or (not looks_like_diff(content) and not content.lstrip().startswith(("{", "[", "```")))
                ):
                    # Reports and no-op retries finalize the saved workspace
                    # patch. Unsaved malformed diffs/JSON still need recovery.
                    state["phase"] = "finalize"
                else:
                    self._recover_output(state, "invalid_output", str(exc))
                return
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
        try:
            arguments = json.loads(function["arguments"])
        except (ValueError, KeyError, TypeError) as exc:
            detail = f"Invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}" if isinstance(exc, json.JSONDecodeError) else "Tool arguments must be a JSON object"
            observation = {"ok": False, "error": detail}
            self._remember(
                context,
                "tool",
                tool=function.get("name"),
                arguments=function.get("arguments"),
                observation=observation,
            )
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
        state.update(observation=observation, phase="observe")

    async def _observe(self, state):
        call = state["calls"][state["tool_index"]]
        observation = state.pop("observation")
        fn = call.get("function") if isinstance(call, dict) else None
        if (
            self.context_policy.enabled
            and isinstance(fn, dict)
            and fn.get("name") == "read_file"
            and isinstance(observation, dict)
            and observation.get("ok")
        ):
            data = observation.get("result")
            if isinstance(data, dict) and isinstance(data.get("content"), str) and len(data["content"]) > 240:
                try:
                    req_args = json.loads(fn.get("arguments") or "{}")
                except (ValueError, TypeError):
                    req_args = {}
                path = data.get("path") or req_args.get("path")
                start_line = int(req_args.get("start_line") or 1)
                end_line = req_args.get("end_line")
                sha = hashlib.sha256(data["content"].encode("utf-8")).hexdigest()
                if path and find_active_read_in_messages(state["messages"], path, start_line, end_line, sha):
                    observation = {
                        "ok": True,
                        "result": {
                            "path": path,
                            "start_line": start_line,
                            **({"end_line": end_line} if end_line is not None else {}),
                            "unchanged": True,
                            "already_in_context": True,
                            "sha256": sha,
                            "note": "File content is unchanged and already present in an earlier message above.",
                        },
                    }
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

    def _continue_testing(self, state, code, detail):
        self._guard(state)
        if state["turn"] >= self.registry.get("Tester").spec.max_llm_calls:
            raise AgentExecutionError(code)
        state["messages"].extend([
            {"role": "assistant", "content": state["message"].get("content") or ""},
            {"role": "user", "content": detail},
        ])
        state["phase"] = "reason"
        self.client.trace_event(state["call_context"], "tester_handoff_incomplete", code=code)

    async def _finalize_output(self, state):
        context = state["context"]
        role = self.registry.get(context["role"])
        name, request = role.spec.name, state["request"]
        message, call_context = state["message"], state["call_context"]
        code_edits_before = state["code_edits_before"]
        environment_revision = state["environment_revision"]
        content = message.get("content") or ""
        if name == "Coder":
            saved_edits = self.tools.workspace.code_edit_count != code_edits_before
            rebuild_reason = None
            try:
                patch = validate_unified_diff(content)
            except ValueError:
                claims_diff = looks_like_diff(content)
                if claims_diff and not saved_edits and not self.tools.workspace.coder_paths:
                    # A patch was announced but nothing was saved and nothing can be rebuilt.
                    raise AgentExecutionError("invalid_coder_patch") from None
                # The final message is the handoff report, not the patch. File
                # tools already saved the authoritative changes, in this turn
                # or an earlier one, so a broken hunk or prose never discards
                # them. The workspace patch is generated and validated below.
                patch = ""
                if saved_edits:
                    rebuild_reason = "invalid_model_diff"
                elif claims_diff:
                    rebuild_reason = "no_new_edits"
            if not saved_edits and not patch and self.tools.workspace.coder_paths:
                rebuild_reason = "no_new_edits"
            if not saved_edits and patch:
                try:
                    selected, already_applied = self.tools.workspace.select_coder_patch(
                        patch, git_cwds=self.tools.git_diff_directories(call_context)
                    )
                except ValueError:
                    raise AgentExecutionError("invalid_coder_patch") from None
                if selected != patch:
                    self.client.trace_event(
                        call_context,
                        "coder_patch_rebased",
                        source="observed_git_worktree",
                    )
                patch = selected
                if already_applied:
                    # A retry may repeat a Git HEAD diff for code already on
                    # disk. Verify its new side; never reapply that old base.
                    rebuild_reason = "already_applied_diff"
                else:
                    if hasattr(self.tools.workspace, "invalidate_runtime_snapshot"):
                        self.tools.workspace.invalidate_runtime_snapshot()
                    try:
                        self.tools.workspace.apply_patch(patch=patch, base="baseline")
                    except (ValueError, PermissionError, OSError):
                        raise AgentExecutionError("invalid_coder_patch") from None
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
            if rebuild_reason:
                self.client.trace_event(
                    call_context,
                    "coder_patch_rebuilt",
                    source="workspace",
                    reason=rebuild_reason,
                    patch_hash=final_hash,
                    model_patch_chars=len(content),
                    patch_chars=len(patch),
                )
            plan = (request.get("artifacts") or {}).get("plan")
            step_ids = [
                step["id"]
                for step in (plan.get("steps", []) if isinstance(plan, dict) else [])
                if isinstance(step, dict) and isinstance(step.get("id"), int)
            ]
            report = None if looks_like_diff(content) else parse_coder_report(content, step_ids)
            account = render_coder_report(report) if report and (report["structured"] or report["notes"]) else ""
            return RoleHandoff(
                patch,
                {
                    # The Coder's own account when it gave one; otherwise the framework's fact.
                    "summary": account
                    or ("Workspace changes saved" if patch else "No workspace changes"),
                    "step_report": report if report and report["structured"] else None,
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
        output = parse_role_output(name, content).model_dump()
        if name == "Tester":
            if self.tools.workspace.test_spec is None:
                self._continue_testing(state, "missing_test_command",
                    "Inspect the project's test framework and call run_tests(command=[...], cwd='.', env=...). "
                    "No suite has been selected. Do not guess a framework or report unobserved results.")
                return None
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
            catalog = request.get("artifacts", {}).get("ac_catalog", {})
            # An AC the Tester explicitly reported (e.g. untested: manual-only) is accounted for; only silent omissions loop.
            reported = set(output["covered_ac_ids"]) | {item["ac_id"] for item in output.get("acceptance_results", [])}
            missing = set(catalog) - reported
            if observed["status"] == "passed" and missing:
                self._continue_testing(state, "incomplete_test_coverage",
                    "The selected suite passed, but AC coverage is incomplete. Missing IDs: "
                    + ", ".join(sorted(missing))
                    + ". Add independent development tests and run_tests for these criteria before handing off. "
                    "Do not invent coverage or weaken criteria. If implementation fails, report the observed failure. "
                    "blocking_issues contains actionable unresolved problems only, never passing test counts.")
                return None
            # When the runner emits structured per-test results (e.g. pytest/JUnit), use them.
            # When the runner returns raw stdout (report_mode == "raw_stdout"), preserve the
            # Tester LLM's parsed results/test list while still enforcing observed exit status.
            raw_stdout_mode = observed.get("report_mode") == "raw_stdout" and not observed.get("results")
            if raw_stdout_mode and output.get("results"):
                results = list(output["results"])
                if observed["status"] != "passed" and not any(
                    item.get("status") in {"failed", "error"} for item in results
                ):
                    results.append({
                        "test": "<observed test execution>",
                        "status": observed["status"],
                        "details": observed["summary"],
                    })
                tests_to_run = output.get("tests_to_run") or [
                    item["test"] for item in results if item.get("test")
                ] or ["<observed test execution>"]
            else:
                results = observed.get("results") or [
                    {
                        "test": "<observed test execution>",
                        "status": observed["status"],
                        "details": observed["summary"],
                    }
                ]
                tests_to_run = observed["test_cases"] or [
                    "<observed test execution>"
                ]
            output["results"] = results
            output["tests_to_run"] = tests_to_run
            output["verdict"] = (
                "fail"
                if observed["status"] != "passed"
                or any(item["status"] in {"failed", "error"}
                       for item in results + output.get("runtime_test_results", []))
                or any(item["status"] in {"failed", "error", "untested"}
                       for item in output.get("acceptance_results", []))
                else "pass"
            )
            if observed["status"] != "passed":
                output["blocking_issues"].append("Observed local tests did not pass")
            output = parse_role_output(name, output).model_dump()
            if raw_stdout_mode and output["results"]:
                llm_failed = sum(1 for item in output["results"] if item["status"] in {"failed", "error"})
                llm_skipped = sum(1 for item in output["results"] if item["status"] == "skipped")
                runtime = {
                    "status": "passed" if (observed["status"] == "passed" and llm_failed == 0) else observed["status"],
                    "tests_run": len(output["results"]),
                    "failed": max(1, llm_failed) if observed["status"] != "passed" else llm_failed,
                    "skipped": llm_skipped,
                    "test_cases": [item["test"] for item in output["results"]],
                    "summary": observed["summary"],
                }
            else:
                runtime = {
                    key: observed[key]
                    for key in ("status", "tests_run", "failed", "test_cases", "summary")
                }
                runtime.update(
                    {
                        key: observed[key]
                        for key in ("skipped", "expected_failures")
                        if key in observed
                    }
                )
            runtime["observation_ref"] = observed.get("observation_ref")
            runtime["summary"] = runtime["summary"] or "Observed local test execution"
            runtime["patch_hash"] = request["artifacts"]["patch_hash"]
            return RoleHandoff(output, runtime)
        if name == "Reviewer":
            return RoleHandoff(
                output, {"patch_hash": request["artifacts"]["patch_hash"]}
            )
        return output
