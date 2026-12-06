"""Biến môi trường bắt buộc của dự án đích: tìm, kiểm, lưu giá trị người dùng cung cấp.

- Biến bắt buộc = placeholder không có giá trị mặc định trong file cấu hình của repo:
  `${NAME}` hoặc `${NAME:?...}` trong src/main/**/application*.yml|yaml|properties, docker-compose*.yml,
  và các dòng để trống (`KEY=`, `KEY=""`, `KEY=''`) trong `.env.example`/`.env.sample`/`.env.template`/`.env.local.example`
  (`${NAME:default}` có mặc định nên không bắt buộc). Cấu hình test (src/test) không tính.
- Mô tả và danh sách biến khai báo ở hợp đồng kiến trúc lấy từ `.raac/pre_executor/tasks.json`
  (`global_runtime_contract.env_vars`) hoặc `solution_architecture.json` (`runtime_contract.env_vars`).
- Giá trị lấy từ biến môi trường của tiến trình hoặc file `.env` ở gốc workspace (KEY=VALUE).
- Giá trị người dùng nhập được ghi vào `.env`; `.gitignore` của workspace được thêm dòng `.env` nếu chưa có.
  Giá trị không bao giờ đi vào requirement, log, API response hay progress.json: ở đó chỉ ghi tên biến.
"""

import json
import os
import re
from contextlib import contextmanager
from pathlib import Path

PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:[^}]*)?\}")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
BLANK_TEMPLATE_LINE_RE = re.compile(r"""^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:""|'')?\s*(?:#.*)?$""")
TEMPLATE_FILENAMES = frozenset({".env.example", ".env.sample", ".env.template", ".env.local.example"})
TOOLCHAIN_ENV_KEYS = frozenset({"JAVA_HOME", "MAVEN_HOME", "GRADLE_HOME", "NODE_HOME", "PATH"})
SKIP_DIRS = {".git", ".raac", "node_modules", "target", "build", "dist", ".venv", "venv", "__pycache__", "test",
             "tests"}
SECRET_WORDS = ("PASS", "SECRET", "TOKEN", "KEY", "CREDENTIAL", "PRIVATE", "AUTH", "JWT")


def _config_files(workspace: Path):
    root = Path(workspace)
    if not root.is_dir():
        return
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts[:-1]) or not path.is_file():
            continue
        name = path.name.lower()
        if (name.startswith("application") and name.endswith((".yml", ".yaml", ".properties"))
                and "src" in rel.parts and "main" in rel.parts) \
                or (name.startswith("docker-compose") and name.endswith((".yml", ".yaml"))) \
                or name in TEMPLATE_FILENAMES:
            yield path


def scan_required(workspace: Path) -> dict[str, list[str]]:
    """{TÊN: [file dùng nó]} cho các biến bắt buộc (không có mặc định)."""
    root = Path(workspace)
    required: dict[str, list[str]] = {}
    for path in _config_files(root):
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.name.lower() in TEMPLATE_FILENAMES:  # KEY= (để trống) trong file mẫu = cần điền
            for line in text.splitlines():
                if line.lstrip().startswith("#"):
                    continue
                match = BLANK_TEMPLATE_LINE_RE.match(line)
                if match:
                    if rel not in required.setdefault(match.group(1), []):
                        required[match.group(1)].append(rel)
            continue
        for match in PLACEHOLDER.finditer(text):
            name, default = match.group(1), match.group(2)
            if default is None or default.startswith(":?"):
                if rel not in required.setdefault(name, []):
                    required[name].append(rel)
    return {k: sorted(v) for k, v in sorted(required.items())}


def scan_contract(workspace: Path) -> dict[str, str]:
    """Đọc {TÊN: mô tả} các biến ứng dụng khai báo trong hợp đồng runtime (tasks.json hoặc solution_architecture.json).
    Bỏ các biến toolchain của máy (JAVA_HOME, MAVEN_HOME, PATH...) vì đã được tự động nạp."""
    root = Path(workspace)
    candidates = (
        (root / ".raac/pre_executor/tasks.json", "global_runtime_contract"),
        (root / ".raac/pre_executor/solution_architecture.json", "runtime_contract"),
    )
    for path, field in candidates:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        contract = data.get(field)
        if not isinstance(contract, dict):
            continue
        env_map = contract.get("env_vars")
        if not isinstance(env_map, dict):
            continue
        cleaned: dict[str, str] = {}
        for raw_key, raw_desc in env_map.items():
            key = str(raw_key or "").strip()
            if not key or not ENV_KEY_RE.fullmatch(key) or key.upper() in TOOLCHAIN_ENV_KEYS:
                continue
            cleaned[key] = str(raw_desc or "").strip()
        return dict(sorted(cleaned.items()))
    return {}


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


def status(workspace: Path, environ: dict | None = None) -> dict:
    """Trạng thái đầy đủ phục vụ WebUI (tuyệt đối không trả giá trị thật):
    - required/provided/missing: như check() (biến bắt buộc trong config repo)
    - contract/contract_provided: biến khai báo ở hợp đồng kiến trúc (tasks.json / solution_architecture.json)
    - custom_keys: biến khác đang có trong <workspace>/.env
    - descriptions: mô tả từng biến lấy từ hợp đồng kiến trúc
    - secret: {TÊN: bool} cho mọi biến hiển thị
    - dotenv: đường dẫn tuyệt đối tới <workspace>/.env
    """
    environ = os.environ if environ is None else environ
    root = Path(workspace)
    base = check(root, environ=environ)
    dotenv = read_dotenv(root / ".env")
    contract = scan_contract(root)
    contract_provided: dict[str, str] = {}
    for name in contract:
        if environ.get(name):
            contract_provided[name] = "env"
        elif dotenv.get(name):
            contract_provided[name] = ".env"
    known = set(base["required"]) | set(contract)
    custom_keys = sorted(k for k in dotenv if k not in known and ENV_KEY_RE.fullmatch(k))
    all_names = sorted(known | set(custom_keys))
    return {
        **base,
        "contract": contract,
        "contract_provided": contract_provided,
        "custom_keys": custom_keys,
        "descriptions": {name: contract[name] for name in all_names if contract.get(name)},
        "secret": {name: is_secret(name) for name in all_names},
        "dotenv": str(root / ".env"),
    }


def save_values(workspace: Path, values: dict[str, str]) -> list[str]:
    """Ghi/gộp vào <workspace>/.env, giữ các dòng khác; đảm bảo .gitignore có `.env`. Trả tên đã lưu."""
    clean = {
        k.strip(): str(v)
        for k, v in values.items()
        if isinstance(k, str) and ENV_KEY_RE.fullmatch(k.strip())
        and str(v) != "" and not any(ch in str(v) for ch in ("\r", "\n", "\0"))
    }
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


def delete_keys(workspace: Path, keys: list[str] | set[str]) -> list[str]:
    """Xóa các khóa chỉ định khỏi <workspace>/.env, giữ nguyên dòng khác và comment. Trả tên đã xóa."""
    targets = {k.strip() for k in keys if isinstance(k, str) and ENV_KEY_RE.fullmatch(k.strip())}
    if not targets:
        return []
    path = Path(workspace) / ".env"
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    kept: list[str] = []
    removed: set[str] = set()
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.removeprefix("export ").split("=", 1)[0].strip()
            if key in targets:
                removed.add(key)
                continue
        kept.append(line)
    if removed:
        path.write_text(("\n".join(kept) + "\n") if kept else "", encoding="utf-8")
    return sorted(removed)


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
