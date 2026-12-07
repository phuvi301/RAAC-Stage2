"""Execute MAS development commands directly on the laptop in the real repo."""

import asyncio
import codecs
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .tools.paths import repo_path, safe_report_path

execution_context = ContextVar("local_execution_context", default=None)


class LocalExecutionPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["local"] = "local"
    timeout_seconds: float = Field(default=60.0, gt=0, le=300)
    max_output_bytes: int = Field(default=131072, ge=1024, le=1048576)
    max_report_bytes: int = Field(default=16777216, ge=1024, le=67108864)
    allow_skipped_tests: bool = True  # skipped tests do not fail a suite that has really run and passed


class OutputLimitError(RuntimeError):
    pass


class _GateOutput:
    """Drain a gate stream while retaining bounded head/tail and a diagnostic line."""

    def __init__(self, limit):
        self.limit = limit
        self.head = bytearray()
        self.tail = bytearray()
        self.count = 0
        self.partial = b""
        self.diagnostic = ""
        self.priority = 0

    def append(self, chunk):
        self.count += len(chunk)
        split = min(len(chunk), self.limit - len(self.head))
        self.head.extend(chunk[:split])
        self.tail.extend(chunk[split:])
        del self.tail[:max(0, len(self.tail) - self.limit)]
        lines = (self.partial + chunk).split(b"\n")
        self.partial = lines.pop()[-4096:]
        for line in lines:
            self.inspect(line)

    def inspect(self, line):
        for priority, marker in ((3, b"FATAL:"), (2, b"Caused by:"), (1, b"[ERROR]")):
            offset = line.find(marker)
            if offset >= 0 and priority > self.priority:
                self.priority = priority
                self.diagnostic = line[offset:offset + 500].decode("utf-8", "replace").strip()
                break

    def text(self):
        self.inspect(self.partial)
        marker = b"\n[... output truncated ...]\n" if self.count > len(self.head) + len(self.tail) else b""
        return (self.head + marker + self.tail).decode("utf-8", "replace")


class LocalExecutor:
    def __init__(self, policy: LocalExecutionPolicy):
        self.policy = policy
        self.environment = None
        self.trace = None

    def resolve_command(self, command, root, environment, *, cwd="."):
        if (not isinstance(command, list) or not 1 <= len(command) <= 64
                or any(not isinstance(arg, str) or "\0" in arg or len(arg) > 4096 for arg in command)
                or not command[0]):
            raise ValueError("Command must be a nonempty argv list")
        command = list(command)
        root = Path(root)
        directory = root / cwd
        # Prefer this project's virtualenv, then the interpreter running MAS.
        # This also avoids the Windows Store alias for bare 'python'.
        if command[0].lower() in {"python", "python3", "python.exe"}:
            candidates = [base / name / subpath for base in (directory, root)
                          for name in (".venv", "venv")
                          for subpath in ("Scripts/python.exe", "bin/python")]
            selected = (self.environment or {}).get("python_executable")
            command[0] = selected or str(next((path for path in candidates if path.is_file()), Path(sys.executable)))
        elif self.environment and self.environment.get("python_executable") and command[0] == sys.executable:
            command[0] = self.environment["python_executable"]
        elif not Path(command[0]).is_absolute():
            local = (directory / command[0]).absolute()
            if local.is_file() or "/" in command[0] or "\\" in command[0]:
                # Windows CreateProcess does not search executable paths relative
                # to the child's cwd. Resolve before spawn, including missing
                # paths so diagnostics identify the actual attempted file.
                command[0] = str(local)
            else:
                command[0] = shutil.which(command[0], path=environment.get("PATH")) or command[0]
        return command

    @staticmethod
    async def _stop(process):
        # Stop the process tree as well as the parent when timeout/cancellation happens.
        if os.name == "nt":
            if process.returncode is None:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill", "/PID", str(process.pid), "/T", "/F",
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                await killer.wait()
                await LocalExecutor._close_transport(killer)
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        await process.wait()

    @staticmethod
    async def _close_transport(process):
        # Process.wait() can finish before Windows pipe callbacks. asyncio has
        # no public Process.close(); close its owned transport before loop exit.
        transport = getattr(process, "_transport", None)
        if transport is not None:
            transport.close()
            await asyncio.sleep(0)

    @staticmethod
    def _apply_windows_java_defaults(environment: dict[str, str], command: list[str]) -> None:
        """On Windows, keep Maven/Gradle/Java runs consistent across MAS and Task Gate:
        - Avoid legacy JVM timezone IDs like Asia/Saigon rejected by PostgreSQL 17.
        - Avoid Testcontainers/docker-java failing against newer Docker Desktop API floors."""
        if sys.platform != "win32" or not command:
            return
        head = Path(str(command[0])).stem.lower()
        joined = " ".join(str(part).lower() for part in command[:4])
        is_java_tool = head in {"mvn", "mvnw", "java", "gradle", "gradlew"} or (
            head in {"cmd", "powershell", "pwsh"} and any(tok in joined for tok in ("mvn", "mvnw", "gradle", "gradlew"))
        )
        if not is_java_tool:
            return
        opts = environment.get("JAVA_TOOL_OPTIONS", "").strip()
        additions = []
        if "-Duser.timezone=" not in opts:
            additions.append("-Duser.timezone=UTC")
        if "-Dapi.version=" not in opts:
            additions.append("-Dapi.version=1.44")
        if additions:
            environment["JAVA_TOOL_OPTIONS"] = f"{opts} {' '.join(additions)}".strip()
        environment.setdefault("DOCKER_API_VERSION", "1.44")

    async def run_command(self, root: Path, *, command, cwd=".", env=None, timeout_seconds=None, unlimited=False,
                          capture_gate_output=False):
        root = Path(root).resolve()
        relative = repo_path(cwd, allow_root=True)
        directory = (root / relative).resolve()
        if not directory.is_relative_to(root) or not directory.is_dir():
            raise ValueError("Command cwd must be an existing directory inside repo")
        environment = {**os.environ, **(self.environment or {}).get("env", {})}
        for key, value in (env or {}).items():
            if not key or "=" in key or "\0" in key or not isinstance(value, str) or "\0" in value:
                raise ValueError("Invalid command environment")
            environment[key] = value
        environment.setdefault("PYTHONIOENCODING", "utf-8")
        self._apply_windows_java_defaults(environment, command)
        resolved = self.resolve_command(command, root, environment, cwd=cwd)
        timeout = None if unlimited else self.policy.timeout_seconds if timeout_seconds is None else timeout_seconds
        if not unlimited and (not isinstance(timeout, (int, float)) or not 0 < timeout <= self.policy.timeout_seconds):
            raise ValueError("Command timeout exceeds execution policy")
        started = time.perf_counter()
        result = {"mode": "local", "command": resolved, "cwd": str(directory),
                  "exit_code": None, "stdout": "", "stderr": "", "status": "error"}
        options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        try:
            process = await asyncio.create_subprocess_exec(
                *resolved, cwd=directory, env=environment, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **options)
        except OSError as error:
            return {**result, "error_kind": type(error).__name__,
                    "summary": "Cannot start command on laptop: " + str(error)}
        outputs = {"stdout": bytearray(), "stderr": bytearray()}
        gate_streams = {key: _GateOutput(self.policy.max_output_bytes // 4) for key in outputs} if capture_gate_output else {}

        async def read(stream, name):
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            pending = ""
            context = execution_context.get() or {}

            def emit(final=False):
                nonlocal pending
                if not self.trace:
                    pending = ""
                    return
                # Keep incomplete lines/credentials until they can be redacted as a unit.
                end = len(pending) if final else pending.rfind("\n") + 1
                if not final and "-----BEGIN" in pending:
                    end = min(end, pending.index("-----BEGIN"))
                if not final:
                    for secret in self.trace.secrets:
                        for length in range(1, min(len(secret), len(pending) + 1)):
                            if pending.endswith(secret[:length]):
                                end = min(end, len(pending) - length)
                        position = pending.find(secret)
                        while position >= 0:
                            if position < end < position + len(secret):
                                end = position
                            position = pending.find(secret, position + 1)
                if end:
                    self.trace.emit(context, event="command_output", stream=name, text=pending[:end])
                    pending = pending[end:]

            try:
                while chunk := await stream.read(8192):
                    if gate_streams:
                        gate_streams[name].append(chunk)
                        continue
                    remaining = self.policy.max_output_bytes - sum(map(len, outputs.values()))
                    accepted = chunk[:max(0, remaining)]
                    outputs[name].extend(accepted)
                    pending += decoder.decode(accepted)
                    emit()
                    if len(chunk) > remaining:
                        raise OutputLimitError
            finally:
                pending += decoder.decode(b"", final=True)
                emit(final=True)

        tasks = [asyncio.create_task(read(process.stdout, "stdout")),
                 asyncio.create_task(read(process.stderr, "stderr")), asyncio.create_task(process.wait())]
        combined = asyncio.gather(*tasks)
        try:
            await asyncio.wait_for(combined, timeout)
            result.update(exit_code=process.returncode, status="completed",
                          summary="Local command completed")
        except (TimeoutError, OutputLimitError) as error:
            result.update(error_kind=type(error).__name__,
                          summary="Local command timeout" if isinstance(error, TimeoutError) else "Local command output limit exceeded")
        finally:
            try:
                if process.returncode is None or any(not task.done() for task in tasks):
                    await self._stop(process)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await asyncio.gather(combined, return_exceptions=True)
                await self._close_transport(process)
        result.update({name: data.decode("utf-8", errors="replace") for name, data in outputs.items()})
        if gate_streams:
            result.update({name: stream.text() for name, stream in gate_streams.items()})
            if process.returncode and result["status"] == "completed":
                cause = max(gate_streams.values(), key=lambda stream: stream.priority).diagnostic
                result["summary"] = cause or f"Command exited with code {process.returncode}"
        result["duration_ms"] = round((time.perf_counter() - started) * 1000, 3)
        return result

    async def run_tests(self, root: Path, *, command, cwd=".", env=None, report_path=None, unlimited=False,
                        allow_exit_code_fallback=False):
        from .local_test_runner import normalize_pytest_report

        command, report_path = normalize_pytest_report(command, report_path)
        # Run the trusted report helper in a separate local process so imports,
        # sys.path and test code cannot corrupt the MAS Python process itself.
        effective_env = dict(env or {})
        environment = {**os.environ, **effective_env}
        self._apply_windows_java_defaults(environment, command)
        for key in ("JAVA_TOOL_OPTIONS", "DOCKER_API_VERSION"):
            if key in environment and environment[key] != os.environ.get(key):
                effective_env[key] = environment[key]
        command = self.resolve_command(command, Path(root), environment, cwd=cwd)
        if report_path is not None:
            safe_report_path(report_path)
        with tempfile.TemporaryDirectory(prefix="raac-local-report-") as temporary:
            observed_report = Path(temporary) / "observed-report.json"
            specification = {"observed_report_path": str(observed_report), "workspace_root": str(Path(root).resolve()), "command": command,
                             "cwd": cwd, "env": effective_env, "report_path": report_path,
                             "default_report_path": str(Path(temporary) / "junit.xml"),
                             "allow_skipped_tests": self.policy.allow_skipped_tests,
                             "allow_exit_code_fallback": bool(allow_exit_code_fallback)}
            helper_python = command[0] if re.fullmatch(r"python(?:3(?:\.\d+)?)?(?:\.exe)?", Path(command[0]).name, re.IGNORECASE) else sys.executable
            observed = await self.run_command(root, command=[helper_python, "-I", "-B",
                str(Path(__file__).with_name("local_test_runner.py")), json.dumps(specification)], cwd=cwd, unlimited=unlimited)
            report = None
            if (observed_report.is_file() and not observed_report.is_symlink()
                    and observed_report.resolve().parent == Path(temporary).resolve()
                    and observed_report.stat().st_size <= self.policy.max_report_bytes):
                try:
                    report = json.loads(observed_report.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    pass
        failure = {"status": "error", "tests_run": 0, "failed": 0, "test_cases": [],
                   "summary": observed["summary"], "execution": observed}
        if observed["status"] != "completed":
            return failure
        try:
            if not isinstance(report, dict):
                raise TypeError("Missing or oversized structured test report")
            if (type(report.get("tests_run")) is not int or report["tests_run"] < 0
                    or type(report.get("failed")) is not int or not 0 <= report["failed"] <= report["tests_run"]
                    or not isinstance(report.get("test_cases"), list)):
                raise ValueError("Invalid test execution report")
            skipped, expected = report.get("skipped", 0), report.get("expected_failures", 0)
            if (type(skipped) is not int or type(expected) is not int
                    or not 0 <= expected <= skipped <= report["tests_run"] - report["failed"]):
                raise ValueError("Invalid skipped/expected failure counts")
        except (ValueError, TypeError):
            return {**failure, "summary": "No reliable local test report; inspect stdout/stderr"}
        if report["tests_run"] == 0:
            report["status"] = "error"
        elif observed["exit_code"] != 0 or report["failed"] or report.get("status") != "passed":
            report["status"] = "failed"
        return {**report, "execution": observed}
