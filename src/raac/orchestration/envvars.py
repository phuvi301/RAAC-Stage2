"""Biến môi trường bắt buộc của dự án đích: tìm, kiểm, lưu giá trị người dùng cung cấp.

- Biến bắt buộc = placeholder không có giá trị mặc định trong file cấu hình của repo:
  `${NAME}` hoặc `${NAME:?...}` trong src/main/**/application*.yml|yaml|properties, docker-compose*.yml, .env.example
  (`${NAME:default}` có mặc định nên không bắt buộc). Cấu hình test (src/test) không tính.
- Giá trị lấy từ biến môi trường của tiến trình hoặc file `.env` ở gốc workspace (KEY=VALUE).
- Giá trị người dùng nhập được ghi vào `.env`; `.gitignore` của workspace được thêm dòng `.env` nếu chưa có.
  Giá trị không bao giờ đi vào requirement, log hay progress.json: ở đó chỉ ghi tên biến.
"""

import os
import re
from contextlib import contextmanager
from pathlib import Path

PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:[^}]*)?\}")
SKIP_DIRS = {".git", ".raac", "node_modules", "target", "build", "dist", ".venv", "venv", "__pycache__", "test",
             "tests"}
SECRET_WORDS = ("PASS", "SECRET", "TOKEN", "KEY", "CREDENTIAL")


def _config_files(workspace: Path):
    root = Path(workspace)
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts[:-1]) or not path.is_file():
            continue
        name = path.name.lower()
        if (name.startswith("application") and name.endswith((".yml", ".yaml", ".properties"))
                and "src" in rel.parts and "main" in rel.parts) \
                or (name.startswith("docker-compose") and name.endswith((".yml", ".yaml"))) \
                or name == ".env.example":
            yield path


def scan_required(workspace: Path) -> dict[str, list[str]]:
    """{TÊN: [file dùng nó]} cho các biến bắt buộc (không có mặc định)."""
    root = Path(workspace)
    required: dict[str, list[str]] = {}
    for path in _config_files(root):
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.name == ".env.example":  # KEY= (để trống) trong file mẫu = cần điền
            for line in text.splitlines():
                match = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*$", line)
                if match:
                    required.setdefault(match.group(1), []).append(rel)
            continue
        for match in PLACEHOLDER.finditer(text):
            name, default = match.group(1), match.group(2)
            if default is None or default.startswith(":?"):
                if rel not in required.setdefault(name, []):
                    required[name].append(rel)
    return dict(sorted(required.items()))


def read_dotenv(path: Path) -> dict[str, str]:
    values = {}
    if not Path(path).is_file():
        return values
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def check(workspace: Path, environ: dict | None = None) -> dict:
    """{required: {TÊN: [file]}, provided: {TÊN: 'env'|'.env'}, missing: [TÊN]} — không chứa giá trị."""
    environ = os.environ if environ is None else environ
    required = scan_required(workspace)
    dotenv = read_dotenv(Path(workspace) / ".env")
    provided, missing = {}, []
    for name in required:
        if environ.get(name):
            provided[name] = "env"
        elif dotenv.get(name):
            provided[name] = ".env"
        else:
            missing.append(name)
    return {"required": required, "provided": provided, "missing": missing}


def is_secret(name: str) -> bool:
    return any(word in name.upper() for word in SECRET_WORDS)


def save_values(workspace: Path, values: dict[str, str]) -> list[str]:
    """Ghi/gộp vào <workspace>/.env, giữ các dòng khác; đảm bảo .gitignore có `.env`. Trả tên đã lưu."""
    clean = {k: str(v) for k, v in values.items() if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k) and str(v) != ""}
    if not clean:
        return []
    path = Path(workspace) / ".env"
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    done = set()
    for index, line in enumerate(lines):
        key = line.split("=", 1)[0].strip().removeprefix("export ").strip() if "=" in line else None
        if key in clean:
            lines[index] = f"{key}={_quote(clean[key])}"
            done.add(key)
    lines += [f"{key}={_quote(value)}" for key, value in clean.items() if key not in done]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ignore = Path(workspace) / ".gitignore"
    existing = ignore.read_text(encoding="utf-8").splitlines() if ignore.is_file() else []
    if not any(line.strip() in (".env", "/.env") for line in existing):
        ignore.write_text("\n".join([*existing, ".env"]).lstrip("\n") + "\n", encoding="utf-8")
    return sorted(clean)


def _quote(value: str) -> str:
    return f'"{value}"' if re.search(r"\s|#|=", value) and '"' not in value else value


def environment(workspace: Path, base: dict | None = None) -> dict:
    """Env để chạy lệnh: env hiện có + giá trị trong .env (không ghi đè biến đã đặt)."""
    result = dict(os.environ if base is None else base)
    for key, value in read_dotenv(Path(workspace) / ".env").items():
        result.setdefault(key, value)
    return result


@contextmanager
def exported(workspace: Path, extra: dict[str, str] | None = None, *, toolchain: dict | None = None):
    """Tạm đưa giá trị .env (chỉ biến chưa đặt) và biến bổ sung (vd. JAVA_HOME/MAVEN_HOME/PATH từ toolchain) vào
    os.environ trong lúc MAS chạy, rồi khôi phục nguyên trạng: không để lẫn sang lần chạy khác trong cùng tiến trình."""
    values = read_dotenv(Path(workspace) / ".env")
    added = [key for key in values if key not in os.environ]
    for key in added:
        os.environ[key] = values[key]
    overrides = dict(extra or {})
    if toolchain:
        overrides.update(toolchain.get("env") or {})
        if toolchain.get("path_prepend"):
            path_key = next((k for k in os.environ if k.upper() == "PATH"), "PATH")
            overrides[path_key] = os.pathsep.join([*toolchain["path_prepend"], os.environ.get(path_key, "")])
    previous: dict[str, str | None] = {}
    for key, value in overrides.items():
        actual = next((existing for existing in os.environ if existing.upper() == key.upper()), key) if os.name == "nt" else key
        previous[actual] = os.environ.get(actual)
        os.environ[actual] = value
    try:
        yield added
    finally:
        for key, old in previous.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        for key in added:
            if key not in previous:
                os.environ.pop(key, None)
