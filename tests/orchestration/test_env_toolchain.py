"""Orchestration: biến môi trường bắt buộc (chặn trước RA, CLI hỏi, giá trị không vào prompt), toolchain trên máy
trong prompt Environment, Task Gate chạy với env đã dò."""

import asyncio
import os
from pathlib import Path

import pytest

from raac.orchestration import cli, envvars
from raac.orchestration.gate import TaskGateResult
from raac.orchestration.runner import MissingEnvError, run_single_task
from raac.orchestration.store import OrchestrationArtifacts
from raac.ra.cli import RaArtifacts
from test_runner import _seed_approved_macro

DETECTED = {"detected_at": "now", "platform": "test", "tools": {
    "python": [{"bin": "/py/bin", "executable": "/py/bin/python", "version": "3.12.1", "source": "PATH"}],
    "java": [], "maven": [], "gradle": [], "node": [], "npm": [], "git": [], "docker": []}}


def needs_secret(workspace: Path) -> None:
    (workspace / "src/main/resources").mkdir(parents=True, exist_ok=True)
    (workspace / "src/main/resources/application.yml").write_text("pw: ${DB_PASSWORD}\nurl: ${DB_URL:x}\n",
                                                                  encoding="utf-8")


async def fake_ra(workspace, task_id, **kwargs):
    store = RaArtifacts(workspace)
    data = store.read_json("requirement_profile.json") or {"profiles": {}}
    data["profiles"][task_id] = {"task_id": task_id, "profile": [1, 1, 1, 1], "summary": "s", "inputs": {}}
    store.write_json("requirement_profile.json", data)


def test_missing_required_env_stops_before_ra(tmp_path, monkeypatch):
    monkeypatch.delenv("DB_PASSWORD", raising=False)
    _seed_approved_macro(tmp_path)
    needs_secret(tmp_path)
    ra_calls = []

    async def counting_ra(workspace, task_id, **kwargs):
        ra_calls.append(task_id)
    with pytest.raises(MissingEnvError, match="DB_PASSWORD"):
        asyncio.run(run_single_task(tmp_path, "T1", run_ra=counting_ra, detect=lambda: DETECTED))
    assert ra_calls == []  # không tốn token RA khi còn thiếu biến


def test_prompt_has_machine_environment_and_names_only_and_gate_gets_env(tmp_path, monkeypatch):
    monkeypatch.delenv("DB_PASSWORD", raising=False)
    _seed_approved_macro(tmp_path)
    needs_secret(tmp_path)
    envvars.save_values(tmp_path, {"DB_PASSWORD": "bi-mat-123"})
    seen = {}

    async def fake_mas(workspace, requirement, topology="chain", approval_handler=None, *, level="L3", **kwargs):
        seen["prompt"], seen["env_during_mas"] = requirement, os.environ.get("DB_PASSWORD")
        seen["path_during_mas"] = os.environ.get("PATH", "")
        return {"run_id": "chain-1", "status": "completed", "verdict": "PASS", "diff": "", "usage": {}}

    async def fake_gate(workspace, runtime_contract, *, env=None, **kwargs):
        seen["gate_env"] = env
        return TaskGateResult(passed=True, command=["pytest"], exit_code=0, status="completed", summary="ok")

    result = asyncio.run(run_single_task(tmp_path, "T1", run_ra=fake_ra, run_mas=fake_mas, run_gate=fake_gate,
                                         detect=lambda: DETECTED))
    assert result["status"] == "passed"
    prompt = seen["prompt"]
    # Chỉ phiên bản + lệnh test; JAVA_HOME/PATH runner đã nạp sẵn nên không còn khối JSON env/configure_environment.
    assert "## Môi trường trên máy này" in prompt and "- python 3.12.1" in prompt
    assert '"PATH"' not in prompt and "configure_environment" not in prompt and "Profile" not in prompt
    assert "## Biến môi trường bắt buộc" in prompt and "`DB_PASSWORD`: đã có" in prompt and "bi-mat-123" not in prompt
    assert seen["env_during_mas"] == "bi-mat-123" and os.environ.get("DB_PASSWORD") is None  # chỉ tạm trong lúc chạy
    assert seen["path_during_mas"].startswith("/py/bin") and not os.environ.get("PATH", "").startswith("/py/bin")
    assert seen["gate_env"]["DB_PASSWORD"] == "bi-mat-123" and seen["gate_env"]["PATH"].startswith("/py/bin")
    store = OrchestrationArtifacts(tmp_path)
    assert store.read_text("prompts/T1.md") == prompt and store.read_json("toolchain.json")["path_prepend"] == ["/py/bin"]
    attempt = store.load_state().tasks["T1"].attempts[0]
    assert attempt.toolchain == {"python": "3.12.1"} and attempt.env_vars == {"provided": ["DB_PASSWORD"], "missing": []}
    assert "bi-mat-123" not in str(store.load_state().model_dump())


def test_allow_missing_env_runs_anyway(tmp_path, monkeypatch):
    monkeypatch.delenv("DB_PASSWORD", raising=False)
    _seed_approved_macro(tmp_path)
    needs_secret(tmp_path)

    async def fake_mas(workspace, requirement, **kwargs):
        return {"run_id": "chain-1", "status": "completed", "verdict": "PASS", "diff": "", "usage": {}}

    async def fake_gate(workspace, runtime_contract, **kwargs):
        return TaskGateResult(passed=True, command=["pytest"], exit_code=0, status="completed", summary="ok")
    asyncio.run(run_single_task(tmp_path, "T1", run_ra=fake_ra, run_mas=fake_mas, run_gate=fake_gate,
                                detect=lambda: DETECTED, allow_missing_env=True))
    attempt = OrchestrationArtifacts(tmp_path).load_state().tasks["T1"].attempts[0]
    assert attempt.env_vars["missing"] == ["DB_PASSWORD"]


def test_cli_asks_for_missing_values(tmp_path, monkeypatch):
    monkeypatch.delenv("DB_PASSWORD", raising=False)
    needs_secret(tmp_path)
    asked = []
    cli.ask_missing_env(tmp_path, read=lambda prompt, secret: asked.append((prompt.split(" (")[0].strip(), secret))
                        or "pw")
    assert asked == [("DB_PASSWORD", True)] and envvars.check(tmp_path)["missing"] == []
    other = tmp_path / "b"
    other.mkdir()
    needs_secret(other)
    with pytest.raises(MissingEnvError):
        cli.ask_missing_env(other, read=lambda prompt, secret: "")


def test_rerun_gate_only_after_mas_pass(tmp_path):
    from raac.orchestration.runner import rerun_gate

    _seed_approved_macro(tmp_path)
    mas_calls = []

    async def fake_mas(workspace, requirement, **kwargs):
        mas_calls.append(1)
        return {"run_id": "chain-x", "status": "completed", "verdict": "PASS", "diff": "", "usage": {}}

    async def failing_gate(workspace, runtime_contract, **kwargs):
        return TaskGateResult(passed=False, status="invalid_command", summary="test_command contains '&&'")

    async def passing_gate(workspace, runtime_contract, *, env=None, **kwargs):
        assert env and env["PATH"].startswith("/py/bin")
        return TaskGateResult(passed=True, command=["pytest"], exit_code=0, status="completed", summary="ok")
    asyncio.run(run_single_task(tmp_path, "T1", run_ra=fake_ra, run_mas=fake_mas, run_gate=failing_gate,
                                detect=lambda: DETECTED))
    store = OrchestrationArtifacts(tmp_path)
    assert store.load_state().tasks["T1"].status == "failed"
    outcome = asyncio.run(rerun_gate(tmp_path, "T1", run_gate=passing_gate, detect=lambda: DETECTED))
    record = store.load_state().tasks["T1"]
    assert outcome["status"] == "passed" and record.status == "passed" and record.error is None
    assert len(record.attempts) == 1 and record.attempts[0].gate_result["passed"] and mas_calls == [1]
    assert store.load_handoff("T1").task_id == "T1"
    with pytest.raises(ValueError, match="chưa có lần chạy MAS"):
        asyncio.run(rerun_gate(tmp_path, "T2", run_gate=passing_gate, detect=lambda: DETECTED))


def test_rerun_gate_refuses_when_mas_did_not_pass(tmp_path):
    from raac.orchestration.runner import rerun_gate

    _seed_approved_macro(tmp_path)

    async def failing_mas(workspace, requirement, **kwargs):
        return {"run_id": "chain-y", "status": "completed", "verdict": "FAIL", "diff": "", "usage": {}}
    asyncio.run(run_single_task(tmp_path, "T1", run_ra=fake_ra, run_mas=failing_mas, detect=lambda: DETECTED))
    with pytest.raises(ValueError, match="không PASS"):
        asyncio.run(rerun_gate(tmp_path, "T1", detect=lambda: DETECTED))
