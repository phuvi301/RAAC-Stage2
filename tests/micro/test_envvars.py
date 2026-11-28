"""Biến môi trường bắt buộc: quét placeholder, đọc/ghi .env, chặn chạy khi thiếu, CLI hỏi, giá trị không vào requirement."""

import asyncio

import pytest

from raac.micro import cli, envvars
from raac.micro.task_run import MissingEnvError, run_task
from test_task_run import DETECTED, FakeMas, passing_tests, progress, workspace

APP_YML = """spring:
  datasource:
    url: ${DB_URL:jdbc:postgresql://localhost:5432/app}
    password: ${DB_PASSWORD}
app:
  admin:
    email: ${ADMIN_EMAIL:}
  jwt: ${JWT_SECRET:?must be set}
"""


def project(ws):
    (ws / "src/main/resources").mkdir(parents=True, exist_ok=True)
    (ws / "src/main/resources/application.yml").write_text(APP_YML, encoding="utf-8")
    (ws / "src/test/resources").mkdir(parents=True, exist_ok=True)
    (ws / "src/test/resources/application-test.yml").write_text("x: ${ONLY_IN_TEST}\n", encoding="utf-8")
    (ws / "docker-compose.yml").write_text("services:\n  db:\n    environment:\n      PW: ${POSTGRES_PASSWORD}\n",
                                           encoding="utf-8")
    return ws


def test_scan_finds_placeholders_without_default_outside_tests(tmp_path):
    required = envvars.scan_required(project(tmp_path))
    assert set(required) == {"DB_PASSWORD", "JWT_SECRET", "POSTGRES_PASSWORD"}  # DB_URL/ADMIN_EMAIL có mặc định
    assert required["DB_PASSWORD"] == ["src/main/resources/application.yml"]


def test_check_reads_env_and_dotenv_and_save_merges_and_ignores(tmp_path):
    ws = project(tmp_path)
    (ws / ".env").write_text("# cũ\nDB_PASSWORD=old\nOTHER=1\n", encoding="utf-8")
    result = envvars.check(ws, environ={"JWT_SECRET": "s"})
    assert result["provided"] == {"DB_PASSWORD": ".env", "JWT_SECRET": "env"} and result["missing"] == ["POSTGRES_PASSWORD"]
    assert envvars.save_values(ws, {"DB_PASSWORD": "mới có dấu cách", "POSTGRES_PASSWORD": "pg", "bad-name": "x"}) == [
        "DB_PASSWORD", "POSTGRES_PASSWORD"]
    assert envvars.read_dotenv(ws / ".env") == {"DB_PASSWORD": "mới có dấu cách", "OTHER": "1", "POSTGRES_PASSWORD": "pg"}
    assert ".env" in (ws / ".gitignore").read_text(encoding="utf-8").splitlines()
    envvars.save_values(ws, {"OTHER": "2"})
    assert (ws / ".gitignore").read_text(encoding="utf-8").splitlines().count(".env") == 1
    assert envvars.is_secret("DB_PASSWORD") and not envvars.is_secret("DB_URL")


def run(ws, **kwargs):
    kwargs.setdefault("test_runner", passing_tests)
    return asyncio.run(run_task(ws, "T1", "L2", mas=kwargs.pop("mas", FakeMas()), detect=lambda: DETECTED, **kwargs))


def test_run_task_stops_when_missing_and_keeps_values_out_of_the_requirement(tmp_path, monkeypatch):
    ws = project(workspace(tmp_path))
    for name in ("DB_PASSWORD", "JWT_SECRET", "POSTGRES_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(MissingEnvError) as error:
        run(ws)
    assert error.value.missing == ["DB_PASSWORD", "JWT_SECRET", "POSTGRES_PASSWORD"] and "src/main" in str(error.value)
    envvars.save_values(ws, {"DB_PASSWORD": "bi-mat-123", "JWT_SECRET": "jwt-xyz", "POSTGRES_PASSWORD": "pg-456"})
    mas = FakeMas()
    run(ws, mas=mas)
    requirement = mas.calls[0][1]
    assert "## Biến môi trường bắt buộc" in requirement and "`DB_PASSWORD`: đã có" in requirement
    assert "bi-mat-123" not in requirement and "bi-mat-123" not in str(progress(ws))
    assert progress(ws)["T1"]["attempts"][0]["env_vars"]["provided"] == ["DB_PASSWORD", "JWT_SECRET", "POSTGRES_PASSWORD"]
    assert passing_tests.env["DB_PASSWORD"] == "bi-mat-123"  # Task Gate nhận giá trị
    allowed = run(project(workspace(tmp_path / "b")), allow_missing_env=True)
    assert allowed["attempt"]["env_vars"]["missing"] == ["DB_PASSWORD", "JWT_SECRET", "POSTGRES_PASSWORD"]


def test_cli_asks_for_missing_values_and_saves_them(tmp_path, capsys, monkeypatch):
    ws = project(workspace(tmp_path))
    for name in ("DB_PASSWORD", "JWT_SECRET", "POSTGRES_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    asked = []

    def read(prompt, secret):
        asked.append((prompt.split(" (")[0].strip(), secret))
        return "gia-tri"
    cli.ask_missing_env(ws, read=read)
    assert asked == [("DB_PASSWORD", True), ("JWT_SECRET", True), ("POSTGRES_PASSWORD", True)]
    assert envvars.check(ws)["missing"] == []
    ws2 = project(workspace(tmp_path / "b"))
    with pytest.raises(MissingEnvError):
        cli.ask_missing_env(ws2, read=lambda prompt, secret: "")  # bỏ trống thì vẫn báo thiếu


def test_dotenv_values_are_exported_only_while_mas_runs(tmp_path, monkeypatch):
    import os

    monkeypatch.delenv("ONLY_DOTENV", raising=False)
    (tmp_path / ".env").write_text("ONLY_DOTENV=1\n", encoding="utf-8")
    with envvars.exported(tmp_path) as added:
        assert added == ["ONLY_DOTENV"] and os.environ["ONLY_DOTENV"] == "1"
    assert "ONLY_DOTENV" not in os.environ
