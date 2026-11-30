"""envvars: quét placeholder bắt buộc, đọc/ghi .env (gitignore), chỉ đưa giá trị vào os.environ tạm thời."""

import os

from raac.orchestration import envvars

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


def test_dotenv_values_are_exported_only_temporarily(tmp_path, monkeypatch):
    monkeypatch.delenv("ONLY_DOTENV", raising=False)
    (tmp_path / ".env").write_text("ONLY_DOTENV=1\n", encoding="utf-8")
    with envvars.exported(tmp_path) as added:
        assert added == ["ONLY_DOTENV"] and os.environ["ONLY_DOTENV"] == "1"
    assert "ONLY_DOTENV" not in os.environ
    assert envvars.environment(tmp_path, base={"PATH": "x"}) == {"PATH": "x", "ONLY_DOTENV": "1"}
