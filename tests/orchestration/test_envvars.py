"""Unit tests for raac.orchestration.envvars and runner interactive env_handler."""

import json
import os
from pathlib import Path

import pytest

from raac.orchestration import envvars, runner
from raac.orchestration.config import OrchestrationConfig
from raac.pre_executor.artifacts import Artifacts
from raac.pre_executor.contracts import (
    BusinessAnalystOutput,
    ProjectManagerOutput,
    SolutionArchitectureOutput,
)
from raac.pre_executor.flows.project_manager import hydrate
from raac.pre_executor import gate as pe_gate

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pre_executor"))
from pe_helpers import BA_SPEC, pm_output, sa_output, with_coverage  # noqa: E402


def _make_approved_workspace(tmp_path: Path, *, env_vars: dict[str, str] | None = None) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    sources = Artifacts(ws)
    ba = BusinessAnalystOutput.model_validate(BA_SPEC).model_dump()
    sa_raw = sa_output()
    if env_vars is not None:
        sa_raw["runtime_contract"]["env_vars"] = env_vars
    sa = SolutionArchitectureOutput.model_validate(sa_raw).model_dump()
    plan = hydrate(ProjectManagerOutput.model_validate(pm_output()).model_dump(), ba, sa, "greenfield")
    sources.write_text("answers.md", "# Answers\n")
    sources.write_json("clarification.json", [{"id": "Q1", "answer": "ok"}])
    sources.write_json("ba_spec.json", ba)
    sources.write_json("solution_architecture.json", sa)
    sources.write_json("tasks.json", plan)
    for flow in ("clarify", "business_analyst", "solution_architect", "project_manager"):
        pe_gate.approve(sources, flow)
    return ws


def test_scan_required_templates_and_placeholders(tmp_path, monkeypatch):
    for key in ("APP_SECRET", "ESMS_API_KEY", "DB_PASS", "STRIPE_KEY", "LOCAL_TOKEN", "SERVER_PORT"):
        monkeypatch.delenv(key, raising=False)
    ws = tmp_path / "proj"
    (ws / "backend/src/main/resources").mkdir(parents=True)
    (ws / "backend/src/main/resources/application.yml").write_text(
        "contact:\n  secret: ${APP_SECRET}\nserver:\n  port: ${SERVER_PORT:8080}\n",
        encoding="utf-8",
    )
    (ws / "backend/src/test/resources").mkdir(parents=True)
    (ws / "backend/src/test/resources/application-test.yml").write_text(
        "ignored: ${TEST_ONLY_VAR}\n",
        encoding="utf-8",
    )
    (ws / "docker-compose.yml").write_text("env:\n  - DB_PASS=${DB_PASS:?required}\n", encoding="utf-8")
    (ws / ".env.example").write_text("# comment\n# COMMENTED_OUT=\nESMS_API_KEY=\nWITH_DEFAULT=abc\n", encoding="utf-8")
    (ws / "frontend").mkdir()
    (ws / "frontend/.env.sample").write_text('STRIPE_KEY=""\n', encoding="utf-8")
    (ws / "frontend/.env.template").write_text("export LOCAL_TOKEN=''\n", encoding="utf-8")

    req = envvars.scan_required(ws)
    assert set(req) == {"APP_SECRET", "DB_PASS", "ESMS_API_KEY", "LOCAL_TOKEN", "STRIPE_KEY"}
    assert "SERVER_PORT" not in req
    assert "TEST_ONLY_VAR" not in req
    assert "COMMENTED_OUT" not in req
    assert "WITH_DEFAULT" not in req


def test_scan_contract_status_save_and_delete_no_secret_leak(tmp_path, monkeypatch):
    for key in ("APP_SECRET", "ESMS_API_KEY", "CUSTOM_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    ws = _make_approved_workspace(
        tmp_path,
        env_vars={
            "APP_SECRET": "Bí mật ký HMAC phía máy chủ.",
            "ESMS_API_KEY": "Khóa API eSMS.vn.",
            "JAVA_HOME": "Thư mục JDK 21",
            "PATH": "Đường dẫn hệ thống",
        },
    )
    (ws / "backend/src/main/resources").mkdir(parents=True)
    (ws / "backend/src/main/resources/application.yml").write_text("app:\n  secret: ${APP_SECRET}\n", encoding="utf-8")

    contract = envvars.scan_contract(ws)
    assert contract == {
        "APP_SECRET": "Bí mật ký HMAC phía máy chủ.",
        "ESMS_API_KEY": "Khóa API eSMS.vn.",
    }

    st = envvars.status(ws)
    assert st["missing"] == ["APP_SECRET"]
    assert st["descriptions"]["APP_SECRET"] == "Bí mật ký HMAC phía máy chủ."
    assert st["descriptions"]["ESMS_API_KEY"] == "Khóa API eSMS.vn."
    assert st["secret"]["APP_SECRET"] is True
    assert st["secret"]["ESMS_API_KEY"] is True
    assert st["custom_keys"] == []

    saved = envvars.save_values(ws, {"APP_SECRET": "super-secret-value-123", "CUSTOM_TOKEN": "tok-xyz"})
    assert saved == ["APP_SECRET", "CUSTOM_TOKEN"]
    assert ".env" in (ws / ".gitignore").read_text(encoding="utf-8").splitlines()

    st2 = envvars.status(ws)
    assert st2["missing"] == []
    assert st2["provided"]["APP_SECRET"] == ".env"
    assert st2["custom_keys"] == ["CUSTOM_TOKEN"]
    assert "super-secret-value-123" not in json.dumps(st2)
    assert "tok-xyz" not in json.dumps(st2)

    removed = envvars.delete_keys(ws, ["CUSTOM_TOKEN"])
    assert removed == ["CUSTOM_TOKEN"]
    st3 = envvars.status(ws)
    assert st3["custom_keys"] == []
    assert st3["provided"]["APP_SECRET"] == ".env"


@pytest.mark.asyncio
async def test_runner_env_handler_pauses_and_resumes_mid_pipeline(tmp_path, monkeypatch):
    monkeypatch.delenv("MID_PIPELINE_SECRET", raising=False)
    ws = _make_approved_workspace(tmp_path, env_vars={"MID_PIPELINE_SECRET": "Bí mật sinh ở T1, dùng ở T2"})
    cfg = OrchestrationConfig()
    cfg.task_gate.run_test_command = False

    observed_t2_env = []
    handler_calls = []
    events = []

    async def fake_mas(workspace, requirement, topology="chain", approval_handler=None, *, level="L3", **_kwargs):
        if not (workspace / "backend/src/main/resources/application.yml").exists():
            # T1 creates an application.yml requiring MID_PIPELINE_SECRET for subsequent tasks.
            (workspace / "backend/src/main/resources").mkdir(parents=True, exist_ok=True)
            (workspace / "backend/src/main/resources/application.yml").write_text(
                "secret: ${MID_PIPELINE_SECRET}\n", encoding="utf-8",
            )
        else:
            observed_t2_env.append(os.environ.get("MID_PIPELINE_SECRET"))
        return {
            "run_id": "chain-mid-env",
            "status": "completed",
            "verdict": "PASS",
            "diff": "+++ b/app.py\n",
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }

    async def env_handler(workspace, env_check, *, task_id=""):
        handler_calls.append((task_id, list(env_check["missing"])))
        envvars.save_values(workspace, {"MID_PIPELINE_SECRET": "filled-live-on-web"})

    res = await runner.run_pipeline(
        ws,
        config=cfg,
        force_level="L1",
        auto_approve=True,
        run_mas=fake_mas,
        env_handler=env_handler,
        on_task_event=events.append,
    )
    assert res["status"] == "completed"
    assert res["completed_tasks"] == ["T1", "T2", "T3", "T4"]
    assert handler_calls == [("T2", ["MID_PIPELINE_SECRET"])]
    assert observed_t2_env == ["filled-live-on-web"] * 3
    assert any(ev.get("event") == "task_env_required" and ev.get("task_id") == "T2" for ev in events)
    assert "MID_PIPELINE_SECRET" not in os.environ
