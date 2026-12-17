"""Role-scoped file tools and local argv commands for MAS development."""

import asyncio
import hashlib
import json
import time
import uuid
from pathlib import PurePosixPath
from typing import Literal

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
from .tool_errors import describe_tool_error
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
    expected_occurrences: int | None = Field(default=1, ge=1, le=100)

    @model_validator(mode="after")
    def default_occurrences(self):
        if self.expected_occurrences is None:
            self.expected_occurrences = 1
        return self


class ReplaceText(Arguments):
    path: str
    old_text: str | None = Field(default=None, min_length=1, max_length=2097152)
    new_text: str | None = Field(default=None, max_length=2097152)
    expected_occurrences: int | None = Field(default=1, ge=1, le=100)
    edits: list[TextEdit] | None = Field(default=None, min_length=1, max_length=20)

    @model_validator(mode="after")
    def validate_single_or_multi(self):
        if self.expected_occurrences is None:
            self.expected_occurrences = 1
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
                "old_text": {"type": ["string", "null"]},
                "new_text": {"type": ["string", "null"]},
                "expected_occurrences": {"type": ["integer", "null"]},
                "edits": {
                    "type": ["array", "null"],
                    "items": {
                        "additionalProperties": False,
                        "properties": {
                            "old_text": {"type": "string"},
                            "new_text": {"type": "string"},
                            "expected_occurrences": {"type": ["integer", "null"]},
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


class EditFile(FilePath):
    content: str = Field(max_length=2097152)


class ListFiles(Arguments):
    path: str = "."
    recursive: bool = True
    limit: int = Field(default=200, ge=1, le=2000)
    pattern: str | None = Field(default=None, min_length=1, max_length=256)

    @field_validator("path", mode="before")
    @classmethod
    def default_root_when_empty(cls, value):
        if value is None or (isinstance(value, str) and not value.strip()):
            return "."
        return value

    @field_validator("pattern", mode="before")
    @classmethod
    def empty_pattern_to_none(cls, value):
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @classmethod
    def model_json_schema(cls, *args, **kwargs):
        return {
            "additionalProperties": False,
            "properties": {
                "path": {"type": "string", "default": "."},
                "recursive": {"type": "boolean", "default": True},
                "limit": {"type": "integer", "default": 200},
                "pattern": {"type": ["string", "null"]},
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
    cwd: str | None = Field(default=None, description="Repository-relative directory; '.' is repository root.")
    env: dict[str, str] | None = None
    report_path: str | None = Field(default=None, description="Custom JUnit runner only: XML path relative to cwd. Pytest reports are managed outside the repository; omit this field.")


class RunCommand(Arguments):
    command: list[str] = Field(min_length=1, max_length=64)
    cwd: str = Field(default=".", description="Repository-relative directory; use '.', never /workspace.")
    env: dict[str, str] | None = None
    timeout_seconds: float | None = Field(default=None, gt=0, le=300)


class SearchRepo(Arguments):
    query: str = Field(min_length=1, max_length=256)


class Outline(Arguments):
    path: str


class ReadSymbol(Arguments):
    path: str
    symbol: str = Field(min_length=1, max_length=256)


SCHEMAS = {"read_file": ReadFile,
           "edit_file": EditFile, "search_repo": SearchRepo,
           "run_tests": RunTests, "list_files": ListFiles,
           "delete_file": FilePath, "run_command": RunCommand, "replace_text": ReplaceText,
           "outline": Outline, "read_symbol": ReadSymbol}
DESCRIPTIONS = {
    "list_files": "List repo-relative paths (optional glob pattern); excludes VCS, credentials, and caches.",
    "read_file": "Read a repository text file with an optional 1-based line range.",
    "search_repo": "Search repository text files recursively for a literal substring.",
    "outline": "Symbols of a TS/JS/Java/Python file (functions, classes/methods, types, tests) with line ranges, no bodies.",
    "read_symbol": "Read one symbol's source, named as in outline (Class.method, function or test title).",
    "edit_file": "Create or replace one repository text file (path+content); parent directories are created.",
    "replace_text": "Replace exact text (old_text+new_text or atomic edits list) in an existing file.",
    "delete_file": "Delete one repository file within role write permissions.",
    "run_tests": "Run tests using command argv, repository-relative cwd, and optional env; omit args to repeat. "
                 "A long result shows counts, failing tests and the output tail; full_report.path holds the rest.",
    "run_command": "Run a command argv in a repository-relative cwd with optional env and timeout.",
}


class ToolOrchestrator:
    def snapshot_runtime(self, *, refresh_workspace=True):
        from copy import deepcopy
        return {"version": 1, "workspace": self.workspace.snapshot_runtime(refresh=refresh_workspace),
                "evidence": deepcopy(self._evidence)}

    def restore_runtime(self, snapshot):
        from copy import deepcopy
        if snapshot.get("version") != 1:
            raise ValueError("resume_tool_runtime_version")
        self.workspace.restore_runtime(snapshot["workspace"])
        self._evidence = deepcopy(snapshot["evidence"])
        # Older snapshots may still carry an "observations" key (read_tool_result store, removed); ignore it.

    def __init__(self, workspace, *, timeout_seconds=90.0, trace=None):
        self.workspace = workspace
        self.timeout_seconds = timeout_seconds
        self.trace = trace
        self._evidence = {}

    @staticmethod
    def _sort_schema(value):
        if isinstance(value, dict):
            return {key: ToolOrchestrator._sort_schema(val) for key, val in sorted(value.items())}
        if isinstance(value, list):
            return [ToolOrchestrator._sort_schema(item) for item in value]
        return value

    def declarations(self, role, *, exclude_tools=()) -> list[dict]:
        excluded = set(exclude_tools or ())
        allowed_tools = [name for name in role.spec.tools if name not in excluded]
        unknown = set(allowed_tools) - SCHEMAS.keys()
        if unknown:
            raise ValueError("Role contains an unknown tool")
        declarations = [{"type": "function", "function": {
            "name": name, "description": DESCRIPTIONS[name],
            "parameters": SCHEMAS[name].model_json_schema(),
        }} for name in allowed_tools]
        maximum = self._command_timeout()
        if maximum is not None:
            for tool in declarations:
                schema = tool["function"]["parameters"]
                if tool["function"]["name"] == "run_command":
                    schema["properties"]["timeout_seconds"]["anyOf"][0]["maximum"] = maximum
        return self._sort_schema(declarations)

    def _command_timeout(self):
        policy = getattr(getattr(self.workspace, "executor", None), "policy", None)
        return getattr(policy, "timeout_seconds", None)

    async def execute(self, role, name: str, arguments: dict, *, context=None,
                      tool_call_id=None, origin="model", exclude_tools=()) -> dict:
        context = {**(context or {}), "agent_id": role.spec.id,
                   "tool_call_id": tool_call_id or uuid.uuid4().hex}
        details = {"tool_name": name, "origin": origin}
        started = time.perf_counter()
        mutating = (name not in {"read_file", "list_files", "search_repo", "outline", "read_symbol"}
                    and hasattr(self.workspace, "invalidate_runtime_snapshot"))
        if mutating:
            self.workspace.invalidate_runtime_snapshot()
        succeeded = False
        if self.trace:
            self.trace(context, "tool_call_started", **details, arguments=arguments)
        token = execution_context.set({**context, "tool_name": name})
        try:
            result = await self._execute(
                role, name, arguments, context=context, origin=origin, exclude_tools=exclude_tools
            )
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
            # Correlation id for this observation (used by role verdicts and the lifecycle evidence checks).
            result["result"]["observation_ref"] = uuid.uuid4().hex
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

    async def _execute(self, role, name: str, arguments: dict, *, context=None, origin="model", exclude_tools=()) -> dict:
        if name not in role.spec.tools or name in (exclude_tools or ()) or name not in SCHEMAS:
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
            if name in {"run_tests", "run_command"}:
                if hasattr(self.workspace, "active_role"):
                    self.workspace.active_role = role.spec.name
                data = await asyncio.wait_for(getattr(self.workspace, name)(**args), timeout)
            elif name in {"edit_file", "delete_file", "replace_text"}:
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
