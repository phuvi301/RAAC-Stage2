"""raac.toolchains: dò JDK/Maven từ thư mục giả, so phiên bản, ghép với hợp đồng runtime, env để chạy lệnh."""

import os
from pathlib import Path

import pytest

from raac import toolchains as tc


def fake_jdk(root: Path, version: str, compiler=True) -> Path:
    home = root / f"jdk-{version}"
    (home / "bin").mkdir(parents=True)
    (home / "bin" / f"java{tc.EXE}").write_text("", encoding="utf-8")
    if compiler:
        (home / "bin" / f"javac{tc.EXE}").write_text("", encoding="utf-8")
    (home / "release").write_text(f'JAVA_VERSION="{version}"\n', encoding="utf-8")
    return home


def fake_maven(root: Path, version: str) -> Path:
    home = root / f"apache-maven-{version}"
    (home / "bin").mkdir(parents=True)
    (home / "bin" / ("mvn.cmd" if tc.WINDOWS else "mvn")).write_text("", encoding="utf-8")
    (home / "lib").mkdir()
    (home / "lib" / f"maven-core-{version}.jar").write_text("", encoding="utf-8")
    return home


@pytest.mark.parametrize("version, spec, expected", [
    ("21.0.13", "21 (LTS, JDK)", True), ("25.0.4", "21", False), ("3.11.2", ">=3.11", True),
    ("3.10.1", ">=3.11", False), ("24.21.0", "22.x LTS", False), ("3.9.16", "3.9.x", True),
    ("3.9.16", "~3.9", True), ("3.8.1", "~3.9", False), (None, "21", None), ("21", "", None),
])
def test_satisfies(version, spec, expected):
    assert tc.satisfies(version, spec) is expected


def test_detects_jdks_and_maven_from_home_folders(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    jdks = tmp_path / ".jdks"
    fake_jdk(jdks, "21.0.5")
    fake_jdk(jdks, "17.0.2", compiler=False)
    fake_maven(jdks, "3.9.9")
    monkeypatch.delenv("JAVA_HOME", raising=False)
    found = {item["version"]: item for item in tc.detect_java() if item["source"] == "~/.jdks"}
    assert found["21.0.5"]["has_compiler"] and not found["17.0.2"]["has_compiler"]
    maven = [item for item in tc.detect_maven() if item["source"] == "~/.jdks"]
    assert maven[0]["version"] == "3.9.9" and maven[0]["bin"].endswith("bin")


def test_resolve_prefers_matching_version_with_compiler_and_reports_gaps(tmp_path):
    detected = {"detected_at": "now", "platform": "test", "tools": {
        "java": [{"home": "/jbr", "bin": "/jbr/bin", "version": "25.0.4", "has_compiler": True, "source": "ide"},
                 {"home": "/jre21", "bin": "/jre21/bin", "version": "21.0.1", "has_compiler": False, "source": "x"},
                 {"home": "/jdk21", "bin": "/jdk21/bin", "version": "21.0.5", "has_compiler": True, "source": "y"}],
        "maven": [{"home": "/mvn", "bin": "/mvn/bin", "version": "3.9.16", "source": "ide"}],
        "node": [{"bin": "/node", "version": "24.1.0", "source": "PATH"}], "npm": [], "python": [],
        "gradle": [], "git": [], "docker": []}}
    contract = {"runtime_versions": {"JDK": "21 (LTS)", "maven": "3.9.x", "nodejs": "22.x", "python": ">=3.11"},
                "package_manager": "npm", "test_command": "npm test", "env_vars": {"JWT_SECRET": "giả"}}
    resolved = tc.resolve(contract, detected)
    assert resolved["selected"]["java"]["home"] == "/jdk21" and resolved["selected"]["java"]["matches"]
    assert resolved["env"] == {"JAVA_HOME": "/jdk21", "MAVEN_HOME": "/mvn"}
    assert resolved["path_prepend"] == ["/jdk21/bin", "/mvn/bin", "/node"]
    assert resolved["mismatched"] == [{"tool": "node", "required": "22.x", "available": ["24.1.0"]}]
    assert {m["tool"] for m in resolved["missing"]} == {"python", "npm"}
    assert resolved["commands"] == {"test_command": "npm test"} and resolved["contract_env_vars"]["JWT_SECRET"]


def test_environment_prepends_path_and_keeps_the_rest():
    env = tc.environment({"env": {"JAVA_HOME": "/jdk21"}, "path_prepend": ["/jdk21/bin"]},
                         base={"PATH": "/usr/bin", "OTHER": "1"})
    assert env["JAVA_HOME"] == "/jdk21" and env["OTHER"] == "1"
    assert env["PATH"].split(os.pathsep) == ["/jdk21/bin", "/usr/bin"]


def test_summary_hides_paths():
    detected = {"tools": {"java": [{"home": "/x", "bin": "/x/bin", "version": "21", "has_compiler": True,
                                    "source": "ide"}], "node": []}}
    assert tc.summary(detected) == {"java": [{"version": "21", "source": "ide", "has_compiler": True}], "node": []}
