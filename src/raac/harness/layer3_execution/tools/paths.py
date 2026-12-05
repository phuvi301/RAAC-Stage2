"""Repository-relative paths shared by file tools, patches and local commands."""

from pathlib import PurePosixPath, PureWindowsPath
import re


EXCLUDED_DIRS = {".git", ".hg", ".svn", ".raac", ".venv", "venv", "node_modules", "__pycache__",
                 ".pytest_cache", ".mypy_cache", ".ruff_cache", ".idea",
                 # Written by matplotlib's image-comparison tests whenever they run; never source.
                 "result_images",
                 # setuptools downloads setup_requires eggs here while an image is built; never source.
                 ".eggs"}
SECRET_FILES = {".npmrc", ".pypirc", ".netrc", "id_rsa", "id_ed25519"}
NODE_MODULES_BACKUP = re.compile(r"node_modules\.(?:pre-t\d+|bak|backup|old)", re.I)
ENV_TEMPLATE_FILES = {".env.example", ".env.sample", ".env.template"}
WINDOWS_DEVICES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                   *(f"lpt{i}" for i in range(1, 10))}


def is_secret_file(name: str) -> bool:
    """Block real secret/dotenv files while allowing non-secret templates like .env.example."""
    lower = name.lower()
    if lower in SECRET_FILES or lower.endswith((".pem", ".key")):
        return True
    if lower == ".env" or (lower.startswith(".env.") and lower not in ENV_TEMPLATE_FILES):
        return True
    return False


def excluded_runtime_name(name: str) -> bool:
    """Reserve hidden local Python installations, venvs and their installers.

    Match version suffixes narrowly so source such as .python-tools and
    venv_helpers.py remains part of the repository.
    """
    return bool(re.fullmatch(r"\.(?:venv|python)(?:[-_]?\d+(?:[._-]\d+)*)?", name, re.I)
                or re.fullmatch(r"\.python-\d+\.\d+\.\d+-installer\.exe", name, re.I))


def excluded_directory(name: str) -> bool:
    return (name.lower() in EXCLUDED_DIRS or excluded_runtime_name(name)
            or NODE_MODULES_BACKUP.fullmatch(name) is not None)


def repo_path(name: str, *, allow_root=False) -> str:
    if not isinstance(name, str) or not name or any(ord(char) < 32 for char in name):
        raise ValueError("Invalid repository path")
    name = name.replace("\\", "/")
    if allow_root and name == ".":
        return name
    parts = name.split("/")
    if (PurePosixPath(name).is_absolute() or PureWindowsPath(name).drive
            or any(part in {"", ".", ".."} or ":" in part or part.rstrip(". ") != part
                   or part.split(".")[0].lower() in WINDOWS_DEVICES for part in parts)):
        raise ValueError("Use a relative path inside repo")
    if any(excluded_directory(part) or is_secret_file(part) for part in parts):
        raise ValueError("Credential or excluded path")
    return "/".join(parts)


def test_path(name: str) -> bool:
    path = PurePosixPath(name)
    dir_parts = [part.lower() for part in path.parts[:-1]]
    stem = path.stem
    stem_lower = stem.lower()
    return (
        any(
            part in {"test", "tests", "__tests__", "spec", "specs"}
            or part.endswith((".test", ".tests", ".spec", ".specs"))
            for part in dir_parts
        )
        or path.name.startswith("test_")
        or stem_lower.endswith(("_test", "_spec"))
        or ".test." in path.name.lower()
        or ".spec." in path.name.lower()
        or (len(stem) > 4 and stem.endswith(("Test", "Spec")))
        or (len(stem) > 5 and stem.endswith("Tests"))
    )
