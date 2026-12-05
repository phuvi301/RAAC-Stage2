"""Dò toolchain đã cài trên máy (Java, Maven, Gradle, Node, npm/pnpm/yarn/bun, Python/uv, Go, Rust/Cargo, .NET, PHP/Composer, Ruby/Bundler, Dart/Flutter, git, Docker) bằng code, không gọi model.

Dùng ở hai chỗ:
- pre_executor/solution_architect: đưa danh sách đã có vào đầu vào để SA ưu tiên phiên bản sẵn có.
- webui: ghép với global_runtime_contract (resolve) để hiển thị trạng thái toolchain trên máy.

Đường dẫn ở đây chỉ đúng trên máy này nên không ghi vào hợp đồng kiến trúc (solution_architecture.json).
Ưu tiên đọc file (JDK `release`, tên jar maven-core) thay vì chạy lệnh; lệnh `--version` có timeout ngắn.
"""

import glob
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

WINDOWS = sys.platform == "win32"
EXE = ".exe" if WINDOWS else ""
# Các tool phổ biến dò trực tiếp qua PATH: (tên chuẩn, (tên lệnh thử theo thứ tự...), đối số lấy phiên bản)
PATH_TOOL_SPECS: tuple[tuple[str, tuple[str, ...], list[str]], ...] = (
    ("npm", ("npm",), ["--version"]),
    ("pnpm", ("pnpm",), ["--version"]),
    ("yarn", ("yarn",), ["--version"]),
    ("bun", ("bun",), ["--version"]),
    ("python", ("python", "python3"), ["--version"]),
    ("uv", ("uv",), ["--version"]),
    ("go", ("go",), ["version"]),
    ("cargo", ("cargo",), ["--version"]),
    ("rustc", ("rustc",), ["--version"]),
    ("dotnet", ("dotnet",), ["--version"]),
    ("php", ("php",), ["--version"]),
    ("composer", ("composer",), ["--version"]),
    ("ruby", ("ruby",), ["--version"]),
    ("bundle", ("bundle",), ["--version"]),
    ("dart", ("dart",), ["--version"]),
    ("flutter", ("flutter",), ["--version"]),
    ("git", ("git",), ["--version"]),
    ("docker", ("docker",), ["--version"]),
)
TOOLS = ("java", "maven", "gradle", "node", *(name for name, _, _ in PATH_TOOL_SPECS))
ALIASES = {
    "jdk": "java",
    "openjdk": "java",
    "mvn": "maven",
    "nodejs": "node",
    "node.js": "node",
    "python3": "python",
    "golang": "go",
    "rust": "rustc",
    "csharp": "dotnet",
    "c#": "dotnet",
    ".net": "dotnet",
    "dotnet-sdk": "dotnet",
    "bundler": "bundle",
    "rubygems": "ruby",
}
HOME_VARS = {"java": "JAVA_HOME", "maven": "MAVEN_HOME", "gradle": "GRADLE_HOME"}
COMPANION_TOOLS = {
    "pnpm": "node",
    "yarn": "node",
    "cargo": "rustc",
    "composer": "php",
    "bundle": "ruby",
    "flutter": "dart",
}


def _home() -> Path:
    return Path(os.environ.get("USERPROFILE") or os.environ.get("HOME") or Path.home())


def _program_files() -> list[Path]:
    return [Path(p) for p in {os.environ.get("ProgramFiles", r"C:\Program Files"),
                              os.environ.get("ProgramW6432", r"C:\Program Files"),
                              os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")} if p]


def _globs(patterns) -> list[Path]:
    found = []
    for pattern in patterns:
        found += [Path(p) for p in glob.glob(str(pattern))]
    return found


def _run_version(command: list[str], timeout: float = 8) -> str | None:
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=timeout, encoding="utf-8",
                              errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"(\d+\.\d+(?:\.\d+)?)", (done.stdout or "") + (done.stderr or ""))
    return match.group(1) if match else None


# ---------------------------------------------------------------- Java
def _java_version(home: Path) -> str | None:
    release = home / "release"
    if release.is_file():
        match = re.search(r'JAVA_VERSION="([^"]+)"', release.read_text(encoding="utf-8", errors="replace"))
        if match:
            return match.group(1)
    java = home / "bin" / f"java{EXE}"
    return _run_version([str(java), "-version"]) if java.is_file() else None


def _java_homes() -> list[tuple[Path, str]]:
    home, candidates = _home(), []
    if os.environ.get("JAVA_HOME"):
        candidates.append((Path(os.environ["JAVA_HOME"]), "JAVA_HOME"))
    on_path = shutil.which("java")
    if on_path:
        candidates.append((Path(on_path).resolve().parent.parent, "PATH"))
    if WINDOWS:
        for root in _program_files():
            for vendor in ("Java", "Eclipse Adoptium", "Microsoft", "Zulu", "Amazon Corretto", "BellSoft",
                           "Semeru", "OpenJDK", "AdoptOpenJDK"):
                candidates += [(p, f"Program Files/{vendor}") for p in _globs([root / vendor / "*"])]
            candidates += [(p, "JetBrains IDE (jbr)") for p in _globs([root / "JetBrains" / "*" / "jbr"])]
            candidates += [(p, "Android Studio (jbr)") for p in _globs([root / "Android" / "Android Studio" / "jbr"])]
        candidates += [(p, "scoop") for p in _globs([home / "scoop" / "apps" / "*jdk*" / "current",
                                                     home / "scoop" / "apps" / "*java*" / "current"])]
        candidates += _registry_java()
    else:
        candidates += [(p, "/usr/lib/jvm") for p in _globs(["/usr/lib/jvm/*"])]
        candidates += [(p, "macOS") for p in _globs(["/Library/Java/JavaVirtualMachines/*/Contents/Home"])]
        candidates += [(p, "sdkman") for p in _globs([home / ".sdkman" / "candidates" / "java" / "*"])]
    candidates += [(p, "~/.jdks") for p in _globs([home / ".jdks" / "*"]) if "maven" not in p.name.lower()]
    candidates += [(p, "VS Code Java") for p in _globs([home / ".vscode" / "extensions" / "redhat.java-*" / "jre" / "*"])]
    return candidates


def _registry_java() -> list[tuple[Path, str]]:
    try:
        import winreg
    except ImportError:
        return []
    found = []
    for key_path in (r"SOFTWARE\JavaSoft\JDK", r"SOFTWARE\JavaSoft\Java Development Kit",
                     r"SOFTWARE\Eclipse Adoptium\JDK", r"SOFTWARE\Microsoft\JDK"):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as key:
                for index in range(winreg.QueryInfoKey(key)[0]):
                    name = winreg.EnumKey(key, index)
                    for sub in (name, f"{name}\\hotspot\\MSI"):
                        try:
                            with winreg.OpenKey(key, sub) as child:
                                for value in ("JavaHome", "Path"):
                                    try:
                                        found.append((Path(winreg.QueryValueEx(child, value)[0]), "registry"))
                                    except OSError:
                                        pass
                        except OSError:
                            pass
        except OSError:
            continue
    return found


def detect_java() -> list[dict]:
    result, seen = [], set()
    for home, source in _java_homes():
        try:
            home = home.resolve()
        except OSError:
            continue
        java = home / "bin" / f"java{EXE}"
        if str(home).lower() in seen or not java.is_file():
            continue
        seen.add(str(home).lower())
        result.append({"home": str(home), "bin": str(home / "bin"), "version": _java_version(home),
                       "has_compiler": (home / "bin" / f"javac{EXE}").is_file(), "source": source})
    return result


# ---------------------------------------------------------------- Maven / Gradle
def _maven_version(home: Path) -> str | None:
    jars = sorted((home / "lib").glob("maven-core-*.jar"))
    match = re.search(r"maven-core-(\d+(?:\.\d+)*)", jars[0].name) if jars else None
    return match.group(1) if match else None


def detect_maven() -> list[dict]:
    home, candidates = _home(), []
    for var in ("MAVEN_HOME", "M2_HOME"):
        if os.environ.get(var):
            candidates.append((Path(os.environ[var]), var))
    on_path = shutil.which("mvn")
    if on_path:
        candidates.append((Path(on_path).resolve().parent.parent, "PATH"))
    if WINDOWS:
        for root in _program_files():
            candidates += [(p, "JetBrains IDE (Maven kèm theo)") for p in _globs([
                root / "JetBrains" / "*" / "plugins" / "maven-plugin" / "lib" / "maven3",
                root / "JetBrains" / "*" / "plugins" / "maven" / "lib" / "maven3"])]
            candidates += [(p, "Program Files") for p in _globs([root / "apache-maven-*", root / "Maven" / "*"])]
        candidates += [(p, "scoop") for p in _globs([home / "scoop" / "apps" / "maven" / "current"])]
    else:
        candidates += [(p, "sdkman") for p in _globs([home / ".sdkman" / "candidates" / "maven" / "*"])]
        candidates += [(p, "system") for p in _globs(["/usr/share/maven", "/opt/homebrew/opt/maven/libexec",
                                                      "/usr/local/opt/maven/libexec"])]
    candidates += [(p, "~/.jdks") for p in _globs([home / ".jdks" / "apache-maven-*"])]
    candidates += [(p, "Maven Wrapper cache") for p in _globs([home / ".m2" / "wrapper" / "dists" / "*" / "*" / "apache-maven-*",
                                                              home / ".m2" / "wrapper" / "dists" / "*" / "apache-maven-*"])]
    result, seen = [], set()
    for path, source in candidates:
        script = path / "bin" / ("mvn.cmd" if WINDOWS else "mvn")
        if str(path).lower() in seen or not script.is_file():
            continue
        seen.add(str(path).lower())
        result.append({"home": str(path), "bin": str(path / "bin"), "version": _maven_version(path), "source": source})
    return result


def detect_gradle() -> list[dict]:
    on_path = shutil.which("gradle")
    if not on_path:
        return []
    bin_dir = Path(on_path).resolve().parent
    return [{"home": str(bin_dir.parent), "bin": str(bin_dir), "version": None, "source": "PATH"}]


# ---------------------------------------------------------------- Node / npm / Python / git / Docker
def _from_path(name: str, version_args: list[str], source="PATH") -> list[dict]:
    executable = shutil.which(name)
    if not executable:
        return []
    command = ["cmd", "/c", name, *version_args] if WINDOWS and executable.lower().endswith((".cmd", ".bat")) \
        else [executable, *version_args]
    return [{"bin": str(Path(executable).parent), "executable": executable, "version": _run_version(command),
             "source": source}]


def detect_node() -> list[dict]:
    found = _from_path("node", ["--version"])
    home = _home()
    roots = [Path(os.environ["NVM_HOME"])] if os.environ.get("NVM_HOME") else []
    roots += [home / "AppData" / "Roaming" / "nvm"] if WINDOWS else [home / ".nvm" / "versions" / "node"]
    known = {item["bin"].lower() for item in found}
    for folder in _globs([root / "v*" for root in roots]):
        node = folder / f"node{EXE}" if WINDOWS else folder / "bin" / "node"
        if node.is_file() and str(node.parent).lower() not in known:
            found.append({"bin": str(node.parent), "executable": str(node), "version": folder.name.lstrip("v"),
                          "source": "nvm"})
    return found


_CACHE: dict = {}


def detect_all(max_age: float = 0) -> dict:
    """Dò mọi tool. max_age > 0: dùng lại kết quả dò trong vòng max_age giây (tránh dò lặp trong một tiến trình)."""
    import time

    cached = _CACHE.get("value")
    if max_age and cached and time.monotonic() - _CACHE["at"] < max_age:
        return cached
    value = _detect_all()
    _CACHE.update(value=value, at=time.monotonic())
    return value


def _detect_from_specs() -> dict[str, list[dict]]:
    found: dict[str, list[dict]] = {}
    for canonical, candidates, version_args in PATH_TOOL_SPECS:
        items: list[dict] = []
        for binary in candidates:
            items = _from_path(binary, version_args)
            if items:
                break
        found[canonical] = items
    return found


def _detect_all() -> dict:
    tools = {
        "java": detect_java(),
        "maven": detect_maven(),
        "gradle": detect_gradle(),
        "node": detect_node(),
        **_detect_from_specs(),
    }
    return {
        "detected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "platform": sys.platform,
        "tools": tools,
    }


def summary(detected: dict) -> dict:
    """Bản gọn cho đầu vào của model: mỗi tool các phiên bản sẵn có và nguồn (không cần đường dẫn đầy đủ)."""
    return {tool: [{"version": item.get("version"), "source": item.get("source"),
                    **({"has_compiler": item["has_compiler"]} if "has_compiler" in item else {})}
                   for item in items] for tool, items in detected["tools"].items()}


# ---------------------------------------------------------------- ghép với hợp đồng runtime
def _numbers(text: str | None) -> tuple[int, ...]:
    match = re.search(r"(\d+(?:\.\d+)*)", text or "")
    return tuple(int(part) for part in match.group(1).split(".")) if match else ()


def satisfies(version: str | None, spec: str | None) -> bool | None:
    """True/False nếu so được; None nếu thiếu phiên bản. '>=3.11' so >=; '21', '22.x', '^22', '~3.9' so cùng nhánh."""
    have, want = _numbers(version), _numbers(spec)
    if not have or not want:
        return None
    if spec.strip().startswith(">="):
        return have[:len(want)] >= want
    if spec.strip().startswith(">"):
        return have[:len(want)] > want
    if spec.strip().startswith("~") and len(want) >= 2:
        return have[:2] == want[:2]
    return have[0] == want[0]


def _canonical(name: str) -> str:
    key = name.strip().lower()
    return ALIASES.get(key, key)


def resolve(contract: dict | None, detected: dict) -> dict:
    """Chọn cho mỗi runtime trong hợp đồng một bản đã cài (khớp phiên bản thì ưu tiên, JDK có javac thì ưu tiên),
    sinh env (JAVA_HOME, MAVEN_HOME, ...) và danh sách thư mục cần thêm vào đầu PATH; ghi rõ cái thiếu và cái lệch."""
    contract = contract or {}
    wanted = {_canonical(name): spec for name, spec in (contract.get("runtime_versions") or {}).items()}
    manager = _canonical(str(contract.get("package_manager") or ""))
    if manager in TOOLS and manager not in wanted:
        wanted[manager] = ""
    if "maven" in wanted or "gradle" in wanted or any("mvn" in str(contract.get(key) or "")
                                                       for key in ("test_command", "build_command")):
        wanted.setdefault("java", "")
        if any("mvn" in str(contract.get(key) or "") for key in ("test_command", "build_command", "install_command")):
            wanted.setdefault("maven", "")
    detected_tools = detected.get("tools") or {}
    for tool in list(wanted):
        companion = COMPANION_TOOLS.get(tool)
        if companion and companion in detected_tools:
            wanted.setdefault(companion, "")
    selected, missing, mismatched, env, path_prepend = {}, [], [], {}, []
    for tool, spec in wanted.items():
        items = (detected.get("tools") or {}).get(tool)
        if items is None:
            continue
        if not items:
            missing.append({"tool": tool, "required": spec})
            continue

        def rank(item):
            ok = satisfies(item.get("version"), spec)
            return (ok is True, item.get("has_compiler", True), _numbers(item.get("version")))
        best = max(items, key=rank)
        matches = satisfies(best.get("version"), spec) if spec else True
        selected[tool] = {**best, "required": spec, "matches": matches}
        if matches is False:
            mismatched.append({"tool": tool, "required": spec, "available": [i.get("version") for i in items]})
        if tool in HOME_VARS and best.get("home"):
            env[HOME_VARS[tool]] = best["home"]
        if best.get("bin") and best["bin"] not in path_prepend:
            path_prepend.append(best["bin"])
    return {"detected_at": detected.get("detected_at"), "platform": detected.get("platform"), "selected": selected,
            "env": env, "path_prepend": path_prepend, "missing": missing, "mismatched": mismatched,
            "commands": {key: contract.get(key) for key in ("install_command", "build_command", "run_command",
                                                            "test_command") if contract.get(key)},
            "contract_env_vars": contract.get("env_vars") or {}}


def environment(resolved: dict, base: dict | None = None) -> dict:
    """Biến môi trường để chạy lệnh: env hiện có + JAVA_HOME/... + PATH có thêm các thư mục đã chọn ở đầu."""
    result = dict(os.environ if base is None else base)
    result.update(resolved.get("env") or {})
    key = next((k for k in result if k.upper() == "PATH"), "PATH")
    result[key] = os.pathsep.join([*resolved.get("path_prepend", []), result.get(key, "")])
    return result
