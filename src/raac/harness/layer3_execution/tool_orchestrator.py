"""Role-scoped file tools and local argv commands for MAS development."""

import asyncio
import hashlib
import json
import time
import uuid
from copy import deepcopy
from pathlib import PurePosixPath

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from raac.common.errors import WorkspaceIntegrityError

from .local_executor import execution_context
from .local_test_runner import normalize_pytest_report
from .tool_errors import ObservationLookupError, describe_tool_error
from .tools.paths import repo_path, safe_report_path
from .tools.workspace import EditConflictError


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    @field_validator("cwd", "report_path", check_fields=False)
    @classmethod
    def relative_path(cls, value, info):
        if value is not None:
            try:
                if info.field_name == "report_path":
                    safe_report_path(value)
                else:
                    repo_path(value, allow_root=info.field_name == "cwd")
            except ValueError:
                raise ValueError("Use a repository-relative path; cwd='.' means repository root (not /workspace)") from None
        return value


class ReadFile(Arguments):
    path: str
    start_line: int = Field(default=1, ge=1)
    end_line: int | None = Field(default=None, ge=1)


class TextEdit(Arguments):
    old_text: str = Field(min_length=1, max_length=2097152)
    new_text: str = Field(max_length=2097152)
    expected_occurrences: int = Field(default=1, ge=1, le=100)


class ReplaceText(Arguments):
    path: str
    old_text: str | None = Field(default=None, min_length=1, max_length=2097152)
    new_text: str | None = Field(default=None, max_length=2097152)
    expected_occurrences: int = Field(default=1, ge=1, le=100)
    edits: list[TextEdit] | None = Field(default=None, min_length=1, max_length=20)

    @model_validator(mode="after")
    def validate_single_or_multi(self):
        has_single = self.old_text is not None or self.new_text is not None
        has_multi = self.edits is not None
        if has_single and has_multi:
            raise ValueError("Provide either old_text/new_text or edits, not both")
        if has_multi:
            return self
        if self.old_text is None or self.new_text is None:
            raise ValueError("Provide both old_text and new_text, or provide an edits list")
        return self

    @classmethod
    def model_json_schema(cls, *args, **kwargs):
        return {
            "additionalProperties": False,
            "properties": {
                "path": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
                "expected_occurrences": {"type": "integer"},
                "edits": {
                    "type": "array",
                    "items": {
                        "additionalProperties": False,
                        "properties": {
                            "old_text": {"type": "string"},
                            "new_text": {"type": "string"},
                            "expected_occurrences": {"type": "integer"},
                        },
                        "required": ["old_text", "new_text"],
                        "type": "object",
                    },
                },
            },
            "required": ["path"],
            "type": "object",
        }


class FilePath(Arguments):
    path: str


class EditFileItem(Arguments):
    path: str
    content: str = Field(max_length=2097152)


class EditFile(Arguments):
    path: str | None = None
    content: str | None = Field(default=None, max_length=2097152)
    files: list[EditFileItem] | None = Field(default=None, min_length=1, max_length=8)

    @model_validator(mode="after")
    def single_or_batch(self):
        has_single = self.path is not None or self.content is not None
        has_batch = self.files is not None
        if has_single and has_batch:
            raise ValueError("Supply either path+content or files, not both")
        if has_single:
            if self.path is None or self.content is None:
                raise ValueError("Both path and content are required for a single file edit")
        elif not has_batch:
            raise ValueError("Supply path+content or files")
        else:
            seen: set[str] = set()
            for item in self.files:
                try:
                    key = str(repo_path(item.path))
                except ValueError:
                    key = PurePosixPath(item.path.replace("\\", "/")).as_posix()
                if key in seen:
                    raise ValueError(f"Duplicate path in files: {item.path}")
                seen.add(key)
        return self

    @classmethod
    def model_json_schema(cls, *args, **kwargs):
        return {
            "additionalProperties": False,
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "files": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 8,
                    "items": {
                        "additionalProperties": False,
                        "properties": {
                            "path": {"type": "string"},
                            "content": {"type": "string"},
                        },
                        "required": ["path", "content"],
                        "type": "object",
                    },
                },
            },
            "type": "object",
        }


class ListFiles(Arguments):
    path: str = "."
    recursive: bool = True
    limit: int = Field(default=200, ge=1, le=2000)
    pattern: str | None = Field(default=None, min_length=1, max_length=256)

    @classmethod
    def model_json_schema(cls, *args, **kwargs):
        return {
            "additionalProperties": False,
            "properties": {
                "path": {"type": "string"},
                "recursive": {"type": "boolean"},
                "limit": {"type": "integer"},
                "pattern": {"type": "string"},
            },
            "type": "object",
        }


class RunTests(Arguments):
    @model_validator(mode="before")
    @classmethod
    def managed_pytest_report(cls, values):
        if isinstance(values, dict):
            command, report = normalize_pytest_report(values.get("command"), values.get("report_path"))
            return {**values, "command": command, "report_path": report}
        return values

    command: list[str] | None = Field(default=None, min_length=1, max_length=64)
    cwd: str | None = Field(default=None, description="Repo-relative directory; '.' is root.")
    env: dict[str, str] | None = None
    report_path: str | None = Field(default=None, description="Custom JUnit XML path relative to cwd; omit for pytest.")


class RunCommand(Arguments):
    command: list[str] = Field(min_length=1, max_length=64)
    cwd: str = Field(default=".", description="Repository-relative directory; use '.', never /workspace.")
    env: dict[str, str] | None = None
    timeout_seconds: float | None = Field(default=None, gt=0, le=300)


class ReadToolResult(Arguments):
    observation_ref: str = Field(min_length=1, max_length=128)
    path: list[str | int] = Field(default_factory=list, max_length=8)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=5, ge=1, le=4000)


class SearchRepo(Arguments):
    query: str = Field(min_length=1, max_length=256)


SCHEMAS = {"read_tool_result": ReadToolResult, "read_file": ReadFile, "edit_file": EditFile, "search_repo": SearchRepo,
           "run_tests": RunTests, "list_files": ListFiles,
           "delete_file": FilePath, "run_command": RunCommand,
           "replace_text": ReplaceText}
DESCRIPTIONS = {
    "read_tool_result": "Read an observed run_tests/run_command result from this run without executing it again. Supply observation_ref and path keys/indices, e.g. results / index 0 / details, summary, or stdout. offset/limit page list items (at most 10) or text characters (at most 4000). Nested large values return a preview; descend to the indicated field for exact text. Fields differ between reports; a wrong path returns the fields that exist there, so try an empty path first. Reports are historical, not proof current code passes.",
    "list_files": "List repo-relative paths (optional glob pattern); excludes VCS, credentials, and caches.",
    "read_file": "Read a repository text file with an optional 1-based line range.",
    "search_repo": "Search repository text files recursively for a literal substring.",
    "edit_file": "Create/replace one file (path+content) or up to 8 files (files=[{path,content}]).",
    "replace_text": "Replace exact text (old_text+new_text or atomic edits list) in an existing file.",
    "delete_file": "Delete one repository file within role write permissions.",
    "run_tests": "Run tests using command argv, repository-relative cwd, and optional env; omit args to repeat.",
    "run_command": "Run a command argv in a repository-relative cwd with optional env and timeout.",
}


class ToolOrchestrator:
    def snapshot_runtime(self, *, refresh_workspace=True):
        from copy import deepcopy
        return {"version": 1, "workspace": self.workspace.snapshot_runtime(refresh=refresh_workspace),
                "evidence": deepcopy(self._evidence),
                "observations": [[run, ref, value] for (run, ref), value in self._observations.items()]}

    def restore_runtime(self, snapshot):
        from copy import deepcopy
        if snapshot.get("version") != 1:
            raise ValueError("resume_tool_runtime_version")
        self.workspace.restore_runtime(snapshot["workspace"])
        self._evidence = deepcopy(snapshot["evidence"])
        self._observations = {(run, ref): deepcopy(value) for run, ref, value in snapshot["observations"]}

    def __init__(self, workspace, *, timeout_seconds=90.0, trace=None):
        self.workspace = workspace
        self.timeout_seconds = timeout_seconds
        self.trace = trace
        self._evidence = {}
        self._observations = {}
        self._memory_writers = {}

    def bind_memory(self, context, writer):
        self._memory_writers[(context.get("run_id"), context.get("agent_call_id"))] = writer

    def unbind_memory(self, context):
        self._memory_writers.pop((context.get("run_id"), context.get("agent_call_id")), None)

    def declarations(self, role) -> list[dict]:
        unknown = set(role.spec.tools) - SCHEMAS.keys()
        if unknown:
            raise ValueError("Role contains an unknown tool")
        declarations = [{"type": "function", "function": {
            "name": name, "description": DESCRIPTIONS[name],
            "parameters": SCHEMAS[name].model_json_schema(),
        }} for name in role.spec.tools]
        maximum = self._command_timeout()
        if maximum is not None:
            for tool in declarations:
                schema = tool["function"]["parameters"]
                if tool["function"]["name"] == "run_command":
                    schema["properties"]["timeout_seconds"]["anyOf"][0]["maximum"] = maximum
        return declarations

    def _command_timeout(self):
        policy = getattr(getattr(self.workspace, "executor", None), "policy", None)
        return getattr(policy, "timeout_seconds", None)

    async def execute(self, role, name: str, arguments: dict, *, context=None,
                      tool_call_id=None, origin="model") -> dict:
        context = {**(context or {}), "agent_id": role.spec.id,
                   "tool_call_id": tool_call_id or uuid.uuid4().hex}
        details = {"tool_name": name, "origin": origin}
        started = time.perf_counter()
        mutating = (name not in {"read_file", "list_files", "search_repo", "read_tool_result"}
                    and hasattr(self.workspace, "invalidate_runtime_snapshot"))
        if mutating:
            self.workspace.invalidate_runtime_snapshot()
        succeeded = False
        if self.trace:
            self.trace(context, "tool_call_started", **details, arguments=arguments)
        token = execution_context.set({**context, "tool_name": name})
        try:
            result = await self._execute(role, name, arguments, context=context)
            succeeded = True
        except (Exception, asyncio.CancelledError) as exc:
            if self.trace:
                self.trace(context, "tool_call_failed", **details, error_kind=type(exc).__name__,
                           latency_ms=round((time.perf_counter() - started) * 1000, 3))
            raise
        finally:
            execution_context.reset(token)
            if mutating and (not succeeded or getattr(self.workspace, "_verified_command_snapshot", None) is None):
                self.workspace.invalidate_runtime_snapshot()
        if name in {"run_tests", "run_command"} and result.get("ok") and context.get("run_id"):
            reference = uuid.uuid4().hex
            result["result"]["observation_ref"] = reference
            self._observations[(context["run_id"], reference)] = deepcopy(result["result"])
        if role.spec.name == "Coder" and name in {"run_command", "run_tests"}:
            self._record_evidence(context, name, arguments, result)
        if self.trace:
            self.trace(context, "tool_call_completed", **details, observation=result,
                       latency_ms=round((time.perf_counter() - started) * 1000, 3))
        return result

    @staticmethod
    def _succeeded(observation):
        data = observation.get("result", {})
        return bool(observation.get("ok") and data.get("status") not in {"error", "failed"}
                    and data.get("exit_code", 0) in (None, 0))

    def _record_evidence(self, context, name, arguments, observation):
        """Keep bounded observations from real execution, never model claims."""
        key = context.get("agent_call_id")
        if not key:
            return
        data = observation.get("result", {})
        execution = data.get("execution", data)
        command = data.get("command") or execution.get("command") or arguments.get("command") or []
        # Inline scripts are kept in the audit; handoffs carry a short preview/hash.
        rendered = json.dumps(command, ensure_ascii=False)
        preview, remaining = [], 480
        for part in command:
            if remaining <= 0:
                break
            clipped = str(part)[:min(160, remaining)]
            preview.append(clipped)
            remaining -= len(clipped)
        entry = {"tool": name, "tool_call_id": context["tool_call_id"], "command": preview,
                 "code_edit_count": self.workspace.code_edit_count,
                 "command_sha256": hashlib.sha256(rendered.encode()).hexdigest(),
                 "command_shortened": preview != command,
                 "cwd": execution.get("cwd") or arguments.get("cwd") or data.get("cwd") or ".",
                 "status": data.get("status", "error"), "exit_code": execution.get("exit_code"),
                 "stdout": str(execution.get("stdout", ""))[:300],
                 "stderr": str(execution.get("stderr", ""))[:500],
                 "summary": str(data.get("summary") or observation.get("error", ""))[:300]}
        entry["output_shortened"] = any(len(str(execution.get(k, ""))) > limit for k, limit in (("stdout", 300), ("stderr", 500))) or len(str(data.get("summary", ""))) > 300
        for field in ("tests_run", "failed"):
            if field in data:
                entry[field] = data[field]
        try:
            started = time.perf_counter()
            current = getattr(self.workspace, "_verified_command_snapshot", None)
            patch = self.workspace.current_patch() if current is None else self.workspace._patch_from_snapshot(current)
            entry["patch_hash"] = hashlib.sha256((self.workspace.baseline_ref + "\0" + patch).encode()).hexdigest()
            if self.trace:
                self.trace(context, "evidence_timing", latency_ms=round((time.perf_counter() - started) * 1000, 3))
        except (OSError, ValueError):
            entry["patch_hash"] = None
        self._evidence.setdefault(key, []).append(entry)
        self._evidence[key] = self._evidence[key][-8:]

    def git_diff_directories(self, context):
        entries = self._evidence.get(context.get("agent_call_id"), [])
        return [entry["cwd"] for entry in entries
                if entry.get("status") == "completed" and entry.get("exit_code") == 0
                and len(entry.get("command", [])) > 1
                and entry["command"][0].replace("\\", "/").rsplit("/", 1)[-1].lower() in {"git", "git.exe"}
                and entry["command"][1] == "diff"]

    def execution_evidence(self, context, final_patch_hash):
        entries = self._evidence.get(context.get("agent_call_id"), [])[-8:]
        return [{**entry, "matches_final_patch": entry["patch_hash"] == final_patch_hash}
                for entry in entries]

    def coder_progress(self, context):
        entries = self._evidence.get(context.get("agent_call_id"), [])[-3:]
        latest_hash = entries[-1].get("patch_hash") if entries else None
        return [{"tool_call_id": entry["tool_call_id"], "status": entry["status"],
                 "exit_code": entry.get("exit_code"),
                 "matches_current_revision": bool(latest_hash and entry.get("patch_hash") == latest_hash
                     and entry.get("code_edit_count") == self.workspace.code_edit_count)}
                for entry in entries]

    def _read_tool_result(self, args, context):
        value = self._observations.get((context.get("run_id"), args["observation_ref"]))
        if value is None:
            raise ObservationLookupError(
                "Unknown observation_ref in this run. Use the observation_ref printed inside a run_tests or "
                "run_command result you were given.")
        walked = []
        for component in args["path"]:
            if (
                isinstance(value, dict) and isinstance(component, str) and component in value
                or isinstance(value, list) and type(component) is int and 0 <= component < len(value)
            ):
                value = value[component]
            else:
                where = "/".join(str(part) for part in walked) or "the top level"
                if isinstance(value, dict):
                    keys = [key for key in value if isinstance(key, str)][:30]
                    available = "fields " + ", ".join(keys)
                elif isinstance(value, list):
                    available = f"indices 0 to {len(value) - 1}" if value else "an empty list"
                else:
                    available = "no children (it is a plain value; read it with an empty path)"
                raise ObservationLookupError(
                    f"{component!r} does not exist at {where}. Available there: {available}.")
            walked.append(component)
        offset, limit = args["offset"], args["limit"]
        total, next_offset = None, None
        if isinstance(value, (str, list)):
            total = len(value)
            limit = min(limit, 10) if isinstance(value, list) else limit
            value = value[offset:offset + limit]
            if offset + len(value) < total:
                next_offset = offset + len(value)
        # Exact strings use an offset; large nested values are explicit previews.
        rendered = json.dumps(value, ensure_ascii=False)
        preview = len(rendered) > 5000 and not isinstance(value, str)
        return {"observation_ref": args["observation_ref"], "path": args["path"],
                "offset": offset, "total": total, "next_offset": next_offset,
                "preview_only": preview,
                "value": rendered[:4000] if preview else deepcopy(value),
                "note": "Descend using path keys/indices for exact fields." if preview else "Historical observed data; no execution performed."}

    def _edit_files(self, role, items: list[dict]) -> dict:
        results = []
        for item in items:
            try:
                written = self.workspace.edit_file(role=role.spec.name, path=item["path"], content=item["content"])
                results.append({"ok": True, "path": written["path"], "sha256": written["sha256"]})
            except (ValueError, PermissionError, OSError) as exc:
                results.append({"ok": False, "path": item["path"], **describe_tool_error(exc)})
        succeeded = [entry["path"] for entry in results if entry["ok"]]
        failed = len(results) - len(succeeded)
        if failed == len(results):
            first = results[0]
            return {"ok": False, "error": first["error"], "error_kind": first["error_kind"],
                    "files": results, "paths": [], "requested": len(results), "completed": 0, "failed": failed}
        return {"ok": True, "result": {
            "files": results, "paths": succeeded, "requested": len(results),
            "completed": len(succeeded), "failed": failed,
            "status": "completed" if failed == 0 else "failed",
        }}

    async def _execute(self, role, name: str, arguments: dict, *, context=None) -> dict:
        if name not in role.spec.tools or name not in SCHEMAS:
            return {"ok": False, "error": "Tool is not allowed for this role", "error_kind": "ToolNotAllowed"}
        try:
            args = SCHEMAS[name].model_validate(arguments).model_dump()
            if name == "run_command":
                maximum = self._command_timeout()
                if maximum is not None and args["timeout_seconds"] is not None and args["timeout_seconds"] > maximum:
                    return {"ok": False, "error_kind": "TimeoutPolicyExceeded",
                            "error": f"timeout_seconds must be <= {maximum}; omit it to use the configured timeout.",
                            "max_timeout_seconds": maximum}
            timeout = self.timeout_seconds
            if name == "read_tool_result":
                data = self._read_tool_result(args, context or {})
            elif name in {"run_tests", "run_command"}:
                if hasattr(self.workspace, "active_role"):
                    self.workspace.active_role = role.spec.name
                data = await asyncio.wait_for(getattr(self.workspace, name)(**args), timeout)
            elif name == "edit_file":
                if args["files"] is not None:
                    return self._edit_files(role, args["files"])
                data = self.workspace.edit_file(role=role.spec.name, path=args["path"], content=args["content"])
            elif name in {"delete_file", "replace_text"}:
                data = getattr(self.workspace, name)(role=role.spec.name, **args)
            else:
                data = getattr(self.workspace, name)(**args)
            return {"ok": True, "result": data}
        except TimeoutError:
            return {"ok": False, "error": "Tool timeout", "error_kind": "TimeoutError"}
        except ValidationError as exc:
            return {"ok": False, "error": "Invalid tool arguments", "error_kind": "ValidationError",
                    "validation_errors": exc.errors(include_input=False, include_context=False, include_url=False)}
        except EditConflictError as exc:
            err = {
                "ok": False, "error_kind": "EditConflict", "matches": exc.actual,
                "expected_occurrences": exc.expected,
                "error": "No file was written. Re-read the current region and provide an exact, unambiguous old_text.",
            }
            if exc.edit_index is not None:
                err["edit_index"] = exc.edit_index
                err["error"] = f"Conflict at edits[{exc.edit_index}]. No file was written. Re-read the current region and fix that edit."
            return err
        except WorkspaceIntegrityError as exc:
            return {"ok": False, "error_kind": "WorkspaceIntegrityError", "path": exc.path,
                    "error": str(exc), "violation": "unauthorized_repository_mutation"}
        except (ValueError, PermissionError, OSError) as exc:
            return {"ok": False, **describe_tool_error(exc)}
