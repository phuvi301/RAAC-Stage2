"""Repository tools: preserve the project's layout and edit its real workspace."""

# Lớp này nhận PROJECT/repo/ và PROJECT/requirement/user_chat.txt.
# Bên trong repo là cây thư mục thật của phần mềm, không có tên source cố định.
# File tools và lệnh phát triển chạy trên laptop; phạm vi hiện tại không có sandbox.
# Baseline là snapshot đầu run trong RAM; current là nội dung repo hiện tại.

import ast
import difflib  # So sánh các dòng văn bản để sinh unified diff nhiều file.
import base64
from copy import deepcopy
import hashlib  # Tính SHA-256 để định danh nội dung file và baseline.
import json  # Chuyển manifest thành JSON trước khi tính hash tổng.
import re
import warnings
import os  # Duyệt cây thư mục bằng os.walk().
import subprocess  # Hỏi git những file untracked bị .gitignore loại (chỉ đọc).
from pathlib import Path  # Biểu diễn đường dẫn, ghép path và đọc/ghi file.

from .patching import apply_repo_patch, apply_tool_patch, rebase_repo_patch  # Áp patch vào dữ liệu trong RAM, chưa ghi ổ đĩa.
# excluded_directory: thư mục bỏ qua; repo_path: kiểm tra tên; test_path: đoán file test theo tên.
from . import code_outline  # outline/read_symbol: symbol theo tree-sitter (TS/JS) hoặc ast (Python).
from .paths import (
    CONTEXT_DIR,
    excluded_artifact_file,
    excluded_directory,
    excluded_runtime_name,
    repo_path,
    safe_report_path,
    test_path,
    workspace_digest_hash,
    workspace_digests,
)
from raac.common.errors import PatchFormatError, WorkspaceSnapshotError, RejectedEditError


SAFE_EXTRA_TEST_FLAGS = frozenset({
    "-q", "--quiet", "--silent", "-s", "-v", "--verbose", "-B", "--batch-mode",
    "--no-color", "--color", "--",
})
SAFE_EXTRA_TEST_VALUE_FLAGS = frozenset({
    "--reporter", "--reporters", "--outputFile", "--output-file",
    "--junitxml", "--junit-xml", "--test-reporter", "--color",
})
_SHELL_WRAPPERS = frozenset({"cmd", "sh", "bash", "zsh", "powershell", "pwsh"})


def _command_extends_base(command: list[str], base_command: list[str]) -> bool:
    """True khi COMMAND chạy cùng suite với BASE_COMMAND, chỉ thêm/bớt cờ output/reporter vô hại (không thu hẹp suite)."""
    from ..local_test_runner import _command_executable_stem

    if command[1:] == base_command[1:]:
        return True
    if _command_executable_stem(command) in _SHELL_WRAPPERS:
        return False
    cmd_args, base_args = command[1:], base_command[1:]
    bi, i = 0, 0
    while i < len(cmd_args):
        arg = cmd_args[i]
        if not isinstance(arg, str):
            return False
        while (
            bi < len(base_args)
            and base_args[bi] != arg
            and base_args[bi] in SAFE_EXTRA_TEST_FLAGS
            and base_args[bi] != "--"
            and base_args[bi] not in cmd_args[i:]
        ):
            bi += 1
        if bi < len(base_args) and arg == base_args[bi]:
            bi += 1
            i += 1
            continue
        if arg in SAFE_EXTRA_TEST_FLAGS:
            i += 1
            continue
        if arg.startswith("--") and "=" in arg and arg.split("=", 1)[0] in SAFE_EXTRA_TEST_VALUE_FLAGS:
            i += 1
            continue
        if arg in SAFE_EXTRA_TEST_VALUE_FLAGS and i + 1 < len(cmd_args):
            i += 2
            continue
        return False
    while bi < len(base_args) and base_args[bi] in SAFE_EXTRA_TEST_FLAGS and base_args[bi] != "--":
        bi += 1
    return bi == len(base_args)


def extends_test_spec(spec, base):
    """True khi SPEC là lệnh test BASE (cùng cwd, cùng chương trình) chỉ thêm/bớt cờ output/reporter vô hại hoặc env."""
    from ..local_test_runner import _command_executable_stem

    if not isinstance(spec, dict) or not isinstance(base, dict):
        return False
    command, base_command = spec.get("command"), base.get("command")
    if not isinstance(command, list) or not isinstance(base_command, list) or not base_command:
        return False
    norm = lambda value: (value or ".").replace("\\", "/").rstrip("/") or "."
    if norm(spec.get("cwd")) != norm(base.get("cwd")):
        return False
    if _command_executable_stem(command) != _command_executable_stem(base_command):
        return False
    if not _command_extends_base(command, base_command):
        return False
    env, base_env = spec.get("env") or {}, base.get("env") or {}
    if any(env.get(key) != value for key, value in base_env.items()):
        return False
    return base.get("report_path") is None or spec.get("report_path") in (None, base.get("report_path"))


def same_test_runner(spec, base):
    """True khi SPEC dùng cùng cwd và cùng executable stem với BASE (kể cả lệnh scoped vào 1 file/module test)."""
    from ..local_test_runner import _command_executable_stem

    if not isinstance(spec, dict) or not isinstance(base, dict):
        return False
    command, base_command = spec.get("command"), base.get("command")
    if not isinstance(command, list) or not isinstance(base_command, list) or not command or not base_command:
        return False
    norm = lambda value: (value or ".").replace("\\", "/").rstrip("/") or "."
    return norm(spec.get("cwd")) == norm(base.get("cwd")) and (
        _command_executable_stem(command) == _command_executable_stem(base_command)
    )


def _compile_glob(pattern: str) -> tuple[re.Pattern[str], bool]:
    """Biên dịch glob POSIX (`*`, `?`, `[...]`, `**`) thành regex tương thích Python 3.11+."""
    if not isinstance(pattern, str):
        raise ValueError("Invalid glob pattern")
    cleaned = pattern.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or len(cleaned) > 256 or cleaned.startswith("/") or "\0" in cleaned:
        raise ValueError("Invalid glob pattern")
    if ".." in cleaned.split("/"):
        raise ValueError("Invalid glob pattern")
    match_path = "/" in cleaned
    out: list[str] = ["^"]
    i, n = 0, len(cleaned)
    while i < n:
        if cleaned[i:i + 3] == "**/":
            out.append("(?:.+/)?")
            i += 3
        elif cleaned[i:i + 2] == "**":
            out.append(".*")
            i += 2
        elif cleaned[i] == "*":
            out.append("[^/]*")
            i += 1
        elif cleaned[i] == "?":
            out.append("[^/]")
            i += 1
        elif cleaned[i] == "[":
            end = i + 1
            if end < n and cleaned[end] in {"!", "^"}:
                end += 1
            if end < n and cleaned[end] == "]":
                end += 1
            while end < n and cleaned[end] != "]":
                end += 1
            if end >= n:
                out.append(re.escape("["))
                i += 1
            else:
                body = cleaned[i + 1:end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                body = body.replace("\\", "\\\\")
                out.append(f"[{body}]")
                i = end + 1
        else:
            out.append(re.escape(cleaned[i]))
            i += 1
    out.append("$")
    return re.compile("".join(out)), match_path


class EditConflictError(ValueError):
    """Exact-match edit rejected before writing; the caller must re-read."""

    def __init__(self, actual, expected, *, edit_index: int | None = None):
        self.actual = actual
        self.expected = expected
        self.edit_index = edit_index
        suffix = f" at edits[{edit_index}]" if edit_index is not None else ""
        super().__init__(f"Text match count differs from expected_occurrences{suffix}")


class WorkspaceTools:
    # Đây là giới hạn tài nguyên của tool, không phải quy ước cấu trúc project.
    max_file_bytes = 4 * 1024 * 1024  # Tối đa 4 MiB cho từng file.
    max_repo_bytes = 64 * 1024 * 1024  # Tối đa 64 MiB cho các file trong snapshot.
    max_files = 10000  # Tối đa 10.000 file sau khi loại trừ cache/credential.

    def invalidate_runtime_snapshot(self):
        self._checkpoint_fingerprint = None
        self._verified_command_snapshot = None

    def snapshot_runtime(self, *, refresh=True):
        """Explicit JSON state for same-workspace resume; never executor objects."""
        container = getattr(self.executor, "container", None)
        identity = {"mode": getattr(self, "execution_mode", "local"), "root": str(self.root),
                    "container": getattr(container, "id", None), "requirement": self.requirement}
        fingerprint = getattr(self, "_checkpoint_fingerprint", None)
        if refresh or fingerprint is None:
            current = None if refresh else getattr(self, "_verified_command_snapshot", None)
            if current is None:
                current = self._snapshot()
            current_modes = getattr(self, "current_modes", {})
            fingerprint = hashlib.sha256(json.dumps([
                (name, hashlib.sha256(data).hexdigest(), current_modes.get(name))
                for name, data in sorted(current.items())]).encode()).hexdigest()
            self._checkpoint_fingerprint = fingerprint
        cached = getattr(self, "_encoded_baseline", None)
        if cached is None or cached[0] != self.baseline_files:
            cached = (dict(self.baseline_files), {name: base64.b64encode(data).decode()
                                                for name, data in self.baseline_files.items()})
            self._encoded_baseline = cached
        return {"version": 1, "identity": identity, "fingerprint": fingerprint,
                "baseline_ref": self.baseline_ref,
                "baseline_files": dict(cached[1]),
                "coder_paths": sorted(self.coder_paths), "tester_paths": sorted(self.tester_paths),
                "code_edit_count": self.code_edit_count, "test_edit_count": self.test_edit_count,
                "test_spec": deepcopy(self.test_spec),
                "contract_test_spec": deepcopy(getattr(self, "contract_test_spec", None)),
                "environment": {name: deepcopy(getattr(self.environment, name, None)) for name in
                    ("configuration", "verification", "revision", "ready", "smoke_report", "observation_ref")},
                "executor_environment": deepcopy(getattr(self.executor, "environment", None)),
                "docker": {name: deepcopy(getattr(self, name, None)) for name in
                    ("baseline_modes", "setup_generated_paths", "integrity_error", "active_role")
                    if name != "setup_generated_paths"},
                "setup_generated_paths": sorted(getattr(self, "setup_generated_paths", set()))}

    def restore_runtime(self, snapshot):
        """Validate actual content before restoring bookkeeping, never rewrite source."""
        current = self.snapshot_runtime()
        if (snapshot.get("version") != 1 or snapshot.get("identity") != current["identity"]
                or snapshot.get("fingerprint") != current["fingerprint"]):
            raise ValueError("resume_workspace_mismatch")
        encoded = snapshot["baseline_files"]
        if not isinstance(encoded, dict) or len(encoded) > self.max_files:
            raise ValueError("resume_baseline_limit")
        baseline = {}
        for name, data in encoded.items():
            repo_path(name)
            if not isinstance(data, str) or len(data) > (self.max_file_bytes + 2) * 4 // 3:
                raise ValueError("resume_baseline_limit")
            baseline[name] = base64.b64decode(data, validate=True)
        if any(len(data) > self.max_file_bytes for data in baseline.values()) or sum(map(len, baseline.values())) > self.max_repo_bytes:
            raise ValueError("resume_baseline_limit")
        for key in ("coder_paths", "tester_paths", "setup_generated_paths"):
            for name in snapshot[key]:
                repo_path(name)
        if type(snapshot["code_edit_count"]) is not int or snapshot["code_edit_count"] < 0:
            raise ValueError("resume_runtime_invalid")
        self.baseline_files = baseline
        self.baseline_ref = snapshot["baseline_ref"]
        self.coder_paths, self.tester_paths = set(snapshot["coder_paths"]), set(snapshot["tester_paths"])
        self.code_edit_count, self.test_spec = snapshot["code_edit_count"], deepcopy(snapshot["test_spec"])
        self.test_edit_count = int(snapshot.get("test_edit_count", 0))
        if "contract_test_spec" in snapshot:
            self.contract_test_spec = deepcopy(snapshot["contract_test_spec"])
        for name in ("configuration", "verification", "revision", "ready", "smoke_report", "observation_ref"):
            setattr(self.environment, name, deepcopy(snapshot["environment"][name]))
        if self.executor is not None:
            self.executor.environment = deepcopy(snapshot["executor_environment"])
        if getattr(self, "execution_mode", "local") == "docker":
            for name in ("baseline_modes", "integrity_error", "active_role"):
                value = snapshot["docker"].get(name)
                if value is not None:
                    setattr(self, name, deepcopy(value))
            self.setup_generated_paths = set(snapshot["setup_generated_paths"])

    # project là thư mục cha chứa repo/ và requirement/; executor chạy lệnh local.
    def __init__(self, project: Path, executor, *, requirement: str | None = None):
        self.project = Path(project).resolve()
        self.executor = executor
        self.in_place = requirement is not None
        self._skipped_large_files: dict[str, int] = {}
        if requirement is None:
            self.root = self._checked_path(self.project / "repo", self.project)         # Ghép PROJECT/repo rồi kiểm tra path/symlink; đây là gốc codebase.
            requirements = self._checked_path(self.project / "requirement", self.project)# Requirement nằm ngoài repo nhưng vẫn thuộc thư mục project đã chọn.

            # Thiếu cấu trúc đầu vào thì dừng, không phục hồi từ kết quả run cũ.
            if not self.root.is_dir() or not requirements.is_dir():
                raise ValueError("Project must contain repo/ and requirement/ directories")
            user_chat = self._checked_path(requirements / "user_chat.txt", self.project)
            self.requirement_files = {"requirement/user_chat.txt": user_chat}
            # Đọc yêu cầu UTF-8, có kiểm tra giới hạn dung lượng; thiếu file sẽ báo lỗi.
            self.requirement = self._read(user_chat)
        else:
            self.root = self.project
            if not self.root.is_dir():
                raise ValueError("Workspace must be an existing directory")
            if not isinstance(requirement, str) or len(requirement.encode("utf-8")) > self.max_file_bytes:
                raise ValueError("Invalid or oversized requirement")
            self.requirement = requirement
            self.requirement_files = {}
        # strip() chỉ dùng kiểm tra rỗng; nội dung gốc trong self.requirement không đổi.
        if not self.requirement.strip():
            raise ValueError("Requirements must not be empty")
        # Chụp repo đầu run vào RAM: {đường_dẫn_tương_đối: bytes}, gồm cả binary asset.
        self.baseline_files = self._snapshot()

        # Hai set ghi nhận đường dẫn mỗi role đã sửa/xóa; tên không bị lưu trùng.
        self.coder_paths = set()
        self.tester_paths = set()
        # Đếm thao tác Coder/Tester thành công, không phải số file khác nhau.
        self.code_edit_count = 0
        self.test_edit_count = 0
        self.test_spec = None
        self.contract_test_spec = None
        self.last_passed_test = None
        from ..environment import EnvironmentManager
        self.environment = EnvironmentManager(self)

        # Sắp xếp tên ổn định rồi tạo danh sách (tên file, SHA-256 nội dung).
        manifest = [(name, hashlib.sha256(data).hexdigest()) for name, data in sorted(self.baseline_files.items())]
        # Hash cả manifest lẫn yêu cầu: đổi code hoặc requirement đều đổi định danh.
        # json.dumps tạo chuỗi; \0 phân cách hai phần; encode tạo bytes cho SHA-256.
        # hexdigest() trả chuỗi hex; tiền tố snapshot: nói rõ loại baseline.
        self.baseline_ref = "snapshot:" + hashlib.sha256(
            (json.dumps(manifest) + "\0" + self.requirement).encode("utf-8")).hexdigest()

    @staticmethod
    def _checked_path(path: Path, boundary: Path) -> Path:
        if not path.is_relative_to(boundary):
            raise ValueError("Path is outside workspace")
        # Duyệt ngược từ file/thư mục đích tới giới hạn để kiểm tra từng thành phần.
        current = path
        while current != boundary:
            if current.is_symlink() or getattr(current, "is_junction", lambda: False)():
                raise ValueError("Source file symlinks/path escapes are not allowed")
            current = current.parent
        # Sau resolve, đích thực tế cũng phải còn nằm trong giới hạn.
        if not path.resolve().is_relative_to(boundary):
            raise ValueError("Path is outside workspace")
        # Trả path đã kiểm tra; thao tác này không khóa filesystem trước thay đổi đồng thời.
        return path

    # Dấu * buộc allow_root phải truyền bằng tên, ví dụ allow_root=True.
    def _path(self, name: str, *, allow_root=False) -> Path:
        # Chuẩn hóa tên tương đối; chặn absolute path, .., credential và tên bị loại trừ.
        name = repo_path(name, allow_root=allow_root)
        # '.' là chính repo; tên khác ghép dưới repo. Boundary kiểm tra là project,
        # còn repo_path và cách ghép self.root giới hạn đường dẫn tool trong repo/.
        return self._checked_path(self.root if name == "." else self.root / name, self.project)

    # classmethod nhận lớp qua cls để dùng giới hạn max_file_bytes của lớp.
    @classmethod
    def _read(cls, path: Path) -> str:
        # stat().st_size là dung lượng byte trên filesystem, kiểm tra trước khi đọc.
        if path.stat().st_size > cls.max_file_bytes:
            raise ValueError("File exceeds size limit")
        # UTF-8-sig đọc UTF-8 và bỏ BOM đầu file nếu có; binary không decode được sẽ lỗi.
        return path.read_text(encoding="utf-8-sig")

    # File sinh ra khi cài đặt (build/, *.pyd, .c do Cython sinh, egg-info) nằm trong .gitignore.
    # Đó không phải source: agent không sửa chúng và chúng có thể làm repo phình gấp đôi sau khi cài.
    # Repo git có thể nằm ở thư mục con của repo/ (vd repo/astropy), nên tìm .git sâu tối đa 2 cấp.
    # Không có git hoặc git lỗi thì trả tập rỗng: snapshot quay về hành vi cũ, không đoán.
    def _git_ignored(self) -> set[str]:
        key = lambda path: os.path.normcase(os.path.normpath(str(path)))  # noqa: E731
        roots = []
        for directory, dirs, names in os.walk(self.root, followlinks=False):
            if ".git" in dirs or ".git" in names:
                roots.append(Path(directory))
            depth = len(Path(directory).relative_to(self.root).parts)
            dirs[:] = [name for name in dirs if name != ".git" and not excluded_directory(name)] if depth < 2 else []
        ignored = set()
        for root in roots:
            try:
                done = subprocess.run(
                    ["git", "-C", str(root), "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"],
                    capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
            except (OSError, subprocess.SubprocessError):
                continue
            if done.returncode:
                continue
            for item in done.stdout.decode("utf-8", errors="replace").split("\0"):
                if item:
                    ignored.add(key(root / item.rstrip("/")))
        return ignored

    # Mỗi lần gọi đọc lại repo hiện tại; baseline_files chỉ được gán lúc khởi tạo.
    def _snapshot(self) -> dict[str, bytes]:
        ignored = self._git_ignored()
        ignore_key = lambda path: os.path.normcase(os.path.normpath(str(path)))  # noqa: E731
        # files chứa snapshot; total đếm tổng byte của các file được chọn.
        files, total = {}, 0
        # os.walk trả thư mục hiện tại, danh sách thư mục con và tên file.
        # followlinks=False không tự duyệt vào symlink thư mục.
        for directory, dirs, names in os.walk(self.root, followlinks=False):
            # Chỉ giữ các thư mục con hợp lệ để os.walk đi tiếp.
            kept = []
            # Sắp xếp giúp thứ tự xử lý ổn định giữa các lần chạy.
            for name in sorted(dirs):
                # So tên không phân biệt hoa/thường với danh sách cache/VCS bị loại trừ.
                if excluded_directory(name):
                    continue
                # Tạo Path thư mục con rồi kiểm tra symlink/junction/path escape.
                candidate = Path(directory) / name
                # Thư mục bị .gitignore loại (build/, egg-info...) không thuộc snapshot.
                if ignore_key(candidate) in ignored:
                    continue
                self._checked_path(candidate, self.project)
                # Thư mục qua kiểm tra được giữ lại cho bước duyệt đệ quy.
                kept.append(name)
            # Sửa list tại chỗ để điều khiển os.walk; 'dirs = kept' không có tác dụng này.
            dirs[:] = kept
            # Duyệt các file của thư mục hiện tại theo thứ tự tên.
            for name in sorted(names):
                # Ghép đường dẫn đầy đủ tới file.
                path = Path(directory) / name
                # File untracked bị .gitignore loại (.pyd, .c sinh ra...) không thuộc snapshot.
                if ignore_key(path) in ignored:
                    continue
                # Bỏ qua file artifact binary/media/DB/archive không phải source code.
                if excluded_artifact_file(name):
                    continue
                # Chuyển thành tên dưới repo, dùng '/' nhất quán cả trên Windows.
                relative = path.relative_to(self.root).as_posix()
                try:
                    # Áp quy tắc tên file chung, gồm loại credential và đường dẫn cấm.
                    repo_path(relative)
                except ValueError:
                    # File bị loại trừ không được đọc hoặc đưa vào snapshot.
                    continue
                # Kiểm tra đích filesystem trước khi đọc dữ liệu.
                self._checked_path(path, self.project)
                # Lấy kích thước file theo byte.
                size = path.stat().st_size
                if size > self.max_file_bytes:
                    if self.in_place:
                        self._skipped_large_files[relative] = size
                        continue
                    raise WorkspaceSnapshotError("workspace_file_too_large", f"{relative} ({size} bytes)")
                # Cộng file hiện tại trước khi kiểm tra tổng dung lượng.
                if len(files) >= self.max_files or total + size > self.max_repo_bytes:
                    if self.in_place:
                        self._skipped_large_files[relative] = size
                        continue
                    raise WorkspaceSnapshotError("workspace_snapshot_limit", f"{relative} (files={len(files)}, bytes={total + size})")
                total += size
                # Đọc nguyên bytes để giữ được cả source, test và binary asset.
                files[relative] = path.read_bytes()
        # Snapshot nằm trong RAM, không tạo thư mục workspace hoặc artifact kết quả.
        return files

    # property cho phép dùng workspace.readable thay vì workspace.readable().
    @property
    def readable(self):
        # set(dict) lấy các key: tên file trong snapshot hiện tại, không lấy nội dung.
        # Có thể gồm binary; không đảm bảo tất cả đều đọc được bằng read_file().
        return set(self._snapshot())

    # Hàm chỉ kiểm tra quyền; chạy hết không lỗi nghĩa là cho phép ghi/xóa.
    def _can_write(self, role, name):
        # Các role Analyst/Planner/Reviewer không có quyền ghi ở lớp này.
        if role not in {"Coder", "Tester"}:
            raise PermissionError("Read-only role")
        # Tester bị chặn nếu file đã được Coder chạm vào, hoặc file có từ baseline
        # nhưng không thuộc tester_paths và không được nhận diện là test theo tên.
        # File hoàn toàn mới được phép tạo; hàm này không phân tích nó có thật là test.
        if role == "Tester" and (name in self.coder_paths or (
                name in self.baseline_files and name not in self.tester_paths and not test_path(name))):
            raise PermissionError("Tester may add tests or update existing test files, not implementation")
        if name in self.baseline_files:
            # Thử decode dữ liệu cũ; lỗi Unicode sẽ chặn ghi/xóa binary baseline.
            self.baseline_files[name].decode("utf-8-sig")

    # Chuyển baseline bytes sang văn bản để tạo hoặc áp patch văn bản.
    def _baseline_text(self):
        result = {}
        for name, data in self.baseline_files.items():
            try:
                # Bỏ BOM và chuẩn hóa CRLF Windows thành LF để so sánh nhất quán.
                result[name] = data.decode("utf-8-sig").replace("\r\n", "\n")
            except UnicodeError:
                # File không decode được vẫn còn trong baseline_files, chỉ không có ở result.
                continue
        return result

    # Sinh diff tổng hợp từ đầu run tới hiện tại, chỉ cho các đường dẫn Coder chạm vào.
    def current_patch(self) -> str:
        current = self._snapshot()
        return self._patch_from_snapshot(current)

    def _patch_from_snapshot(self, current):
        # Thu từng mảnh diff rồi nối thành một patch nhiều file.
        chunks = []
        for name in sorted(self.coder_paths):
            # .get() trả None nếu file không có ở baseline hoặc đã bị xóa hiện tại.
            before = self.baseline_files.get(name)
            after = current.get(name)
            # Coder có thể sửa rồi phục hồi nguyên bản; trường hợp đó không có diff.
            if before == after:
                continue
            # Chuyển dữ liệu cũ/mới thành văn bản LF; phía không có file dùng chuỗi rỗng.
            old = before.decode("utf-8-sig").replace("\r\n", "\n") if before is not None else ""
            new = after.decode("utf-8-sig").replace("\r\n", "\n") if after is not None else ""
            # a/ là phía trước, b/ là phía sau; /dev/null biểu thị không tồn tại trong diff.
            # Đây là ký hiệu định dạng, không truy cập thiết bị /dev/null trên host.
            old_name = f"a/{name}" if before is not None else "/dev/null"
            new_name = f"b/{name}" if after is not None else "/dev/null"
            # Tách dòng có giữ newline, tạo unified diff với header tên file hai phía.
            lines = list(difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True),
                                            fromfile=old_name, tofile=new_name))
            if not lines:
                # Tạo/xóa file rỗng không sinh diff nội dung; dùng hunk rỗng parser hỗ trợ.
                lines = [f"--- {old_name}\n", f"+++ {new_name}\n", "@@ -0,0 +0,0 @@\n"]
            # Dòng không có newline cuối cần marker riêng để parser tái dựng đúng nội dung.
            chunks.extend(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines)
        # Ghép các file thành một chuỗi; không đổi code thì kết quả có thể là ''.
        patch = "".join(chunks)
        if patch:
            # Tự kiểm chứng: áp patch vừa tạo vào baseline trong RAM.
            checked = apply_repo_patch(self._baseline_text(), patch)
            for name, content in checked.items():
                # So kết quả tái dựng với file hiện tại, cùng cách chuẩn hóa xuống dòng.
                actual = current.get(name)
                if (actual.decode("utf-8-sig").replace("\r\n", "\n") if actual is not None else None) != content:
                    raise ValueError("Generated patch does not match saved files")
        # Ví dụ Coder sửa 1→2 rồi 2→3, patch trả về thể hiện baseline 1→current 3.
        return patch


    def patch_matches_current(self, patch: str) -> bool:
        """Recognize an already-applied diff without writing or trusting its old baseline."""
        try:
            current = {}
            for name, data in self._snapshot().items():
                try:
                    current[name] = data.decode("utf-8-sig").replace("\r\n", "\n")
                except UnicodeError:
                    continue
            undone = apply_repo_patch(current, patch, reverse=True)
            for name in set(undone) - self.coder_paths:
                # A previous run's changes may already be the entire new run's
                # baseline. Recognize them as no-op, without attributing them to
                # this Coder or accepting unrelated external modifications.
                data = self.baseline_files.get(name)
                baseline = data.decode("utf-8-sig").replace("\r\n", "\n") if data is not None else None
                if current.get(name) != baseline:
                    return False
            before = dict(current)
            for name, content in undone.items():
                if content is None:
                    before.pop(name, None)
                else:
                    before[name] = content
            replayed = apply_repo_patch(before, patch)
            return all(current.get(name) == content for name, content in replayed.items())
        except (ValueError, OSError):
            return False

    def select_coder_patch(self, patch, *, git_cwds=()):
        """Return a uniquely applicable patch, or a verified already-saved no-op."""
        candidates = [patch]
        for cwd in git_cwds:
            directory = Path(cwd).resolve()
            if not directory.is_relative_to(self.root):
                continue
            while directory.is_relative_to(self.root):
                if (directory / ".git").exists():
                    prefix = directory.relative_to(self.root).as_posix()
                    if prefix != ".":
                        rebased = rebase_repo_patch(patch, prefix)
                        if rebased not in candidates:
                            candidates.append(rebased)
                    break
                if directory == self.root:
                    break
                directory = directory.parent
        for candidate in candidates:
            if self.patch_matches_current(candidate):
                return candidate, True
        applicable = []
        for candidate in candidates:
            try:
                changes = apply_repo_patch(self._baseline_text(), candidate)
                for name in changes:
                    self._path(name)
                    self._can_write("Coder", name)
            except (ValueError, OSError, UnicodeError):
                continue
            applicable.append(candidate)
        if len(applicable) != 1:
            raise ValueError("Coder patch has no unique validated workspace base")
        return applicable[0], False

    def python_candidates(self, limit=20):
        """Discover local runtime paths without scanning packages or running code.

        Candidates are hints only; Environment must verify startup/imports/tests.
        Ignore symlink/junction directories and preserve executable symlink identity.
        """
        candidates = []
        for directory, dirs, _ in os.walk(self.root, followlinks=False):
            kept = []
            for name in sorted(dirs):
                path = Path(directory) / name
                if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
                    continue
                if excluded_runtime_name(name) or name.lower() == "venv":
                    for relative in ("Scripts/python.exe", "bin/python", "python.exe", "bin/python3"):
                        executable = path / relative
                        if executable.is_file():
                            candidates.append(str(executable.absolute()))
                            if len(candidates) >= limit:
                                return candidates
                            break
                elif not excluded_directory(name):
                    kept.append(name)
            dirs[:] = kept
        return candidates

    # Liệt kê đường dẫn và dung lượng các file trong repo; hỗ trợ chọn thư mục, đệ quy, lọc glob `pattern`, giới hạn kết quả.
    def list_files(self, path=".", recursive=True, limit=200, pattern=None):
        parent = self._path(path, allow_root=True)
        if not parent.is_dir():
            raise ValueError("Not a repository directory")
        matcher = _compile_glob(pattern) if pattern is not None else None
        prefix = "" if path == "." else repo_path(path) + "/"
        entries = []
        # Shallow files first: a truncated listing must still show the repository root (setup.py, tox.ini...).
        for name, data in sorted(self._snapshot().items(), key=lambda item: (item[0].count("/"), item[0])):
            if not name.startswith(prefix):
                continue
            rel = name[len(prefix):]
            if not recursive and "/" in rel:
                continue
            if matcher is not None:
                regex, match_path = matcher
                if match_path:
                    if not (regex.match(rel) or (prefix and regex.match(name))):
                        continue
                else:
                    if not regex.match(rel.rsplit("/", 1)[-1]):
                        continue
            entries.append({"path": name, "bytes": len(data)})
        result = {"files": entries[:limit], "total": len(entries), "truncated": len(entries) > limit}
        if pattern is not None:
            result["pattern"] = pattern
        return result

    def _context_file(self, path: str):
        """Read-only task context written by the harness (`.raac/context/...`, e.g. global_contract_file.path).

        Lives under the project's .raac/, which every other tool excludes, so it never enters snapshots or patches.
        Returns (resolved path, normalized name), or None for ordinary repository paths."""
        if not isinstance(path, str):
            return None
        name = path.replace("\\", "/")
        prefix = CONTEXT_DIR + "/"
        if not name.startswith(prefix):
            return None
        rest = name[len(prefix):]
        if not rest or any(part in {"", ".", ".."} for part in rest.split("/")) or ":" in rest:
            raise ValueError("Invalid task context path")
        boundary = self.project / CONTEXT_DIR
        return self._checked_path(boundary / rest, boundary), prefix + rest

    # Đọc nội dung file hoặc một khoảng dòng.
    # Start_line/end_line dùng số dòng từ 1; end_line=None nghĩa là tới hết file.
    def read_file(self, path: str, start_line=1, end_line=None) -> dict:
        # User chat đã nằm trong request của role; file tools chỉ truy cập repo/, trừ context chỉ-đọc .raac/context/.
        context = self._context_file(path)
        target, name = context if context else (self._path(path), None)
        # Đọc văn bản có kiểm tra dung lượng, rồi tách dòng và giữ ký tự xuống dòng.
        text = self._read(target)
        lines = text.splitlines(keepends=True)
        # Từ chối dòng bắt đầu < 1 hoặc kết thúc nằm trước bắt đầu.
        if start_line < 1 or (end_line is not None and end_line < start_line):
            raise ValueError("Invalid line range")
        # Python đánh index từ 0, slice không lấy phần tử cuối: dòng 10–20 là [9:20].
        content = "".join(lines[start_line - 1:end_line])
        # Cắt tối đa 131072 ký tự (không phải byte); total_lines đếm toàn bộ file.
        return {"path": name or repo_path(path), "content": content[:131072], "total_lines": len(lines),
                "truncated": len(content) > 131072}

    # Danh sách symbol (hàm, class, method, type, describe/it) kèm khoảng dòng, thay cho đọc nguyên file.
    def outline(self, path: str) -> dict:
        data = self.read_file(path)
        return code_outline.outline(data["path"], data["content"])

    # Chỉ đọc thân một symbol (`Class.method`, `function`, tiêu đề test); không khớp thì trả danh sách ứng viên.
    def read_symbol(self, path: str, symbol: str) -> dict:
        data = self.read_file(path)
        found, candidates = code_outline.find_symbol(data["path"], data["content"], symbol)
        if found is None:
            return {"path": data["path"], "symbol": symbol, "found": False,
                    "candidates": candidates, "total_lines": data["total_lines"]}
        lines = data["content"].splitlines(keepends=True)
        return {"path": data["path"], "symbol": symbol, "found": True, "start_line": found.start,
                "end_line": found.end, "total_lines": data["total_lines"],
                "content": "".join(lines[found.start - 1:found.end])}

    # Tìm chuỗi trong các file văn bản, trả tên file và số dòng.
    # Tìm hàm, class, API hoặc nơi sử dụng một thành phần.
    def search_repo(self, query: str) -> dict:
        # Query phải có nội dung và không dài quá 256 ký tự.
        if not query or len(query) > 256:
            raise ValueError("Query must contain 1..256 characters")
        matches = []
        for name, data in sorted(self._snapshot().items()):
            try:
                # Chỉ tìm trong file decode được thành văn bản UTF-8.
                content = data.decode("utf-8-sig")
            except UnicodeError:
                continue
            # Nội dung chứa null thường là binary; quy tắc đơn giản này bỏ qua nó.
            if "\0" in content:
                continue
            # enumerate(..., 1) cung cấp số dòng bắt đầu từ 1.
            for number, line in enumerate(content.splitlines(), 1):
                # casefold() so sánh Unicode không phân biệt hoa/thường.
                if query.casefold() in line.casefold():
                    # Mỗi kết quả giữ tên file, số dòng và tối đa 500 ký tự dòng đó.
                    matches.append({"path": name, "line": number, "text": line[:500]})
                    # Chạm 100 kết quả thì dừng; không kiểm tra có kết quả thứ 101 không.
                    if len(matches) == 100:
                        return {"matches": matches, "truncated": True}
        # Duyệt xong mà chưa chạm ngưỡng thì kết quả không bị cắt.
        return {"matches": matches, "truncated": False}

    # Model output sometimes leaks its own tool-call markup into file content.
    _TOOL_MARKUP = re.compile(r"to=functions\.|<\|(?:im_start|im_end|endoftext)\|>")

    @staticmethod
    def _python_error_line(source: str):
        """None when the text parses as Python, otherwise the 1-based line of the syntax error."""
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                ast.parse(source)
        except SyntaxError as exc:
            return exc.lineno or 1
        except ValueError:  # null bytes
            return 1
        return None

    def _check_write(self, name: str, target, content: str):
        """Refuse a write that makes the file worse: new tool markup, or Python that no longer parses.

        Only changes introduced by this write count: markup or broken syntax already present in the
        current file (for example a Python 2 fixture) does not block an edit.
        """
        try:
            previous = self._read(target) if target.exists() else None
        except (OSError, ValueError, UnicodeError):
            previous = None
        if len(self._TOOL_MARKUP.findall(content)) > len(self._TOOL_MARKUP.findall(previous or "")):
            raise RejectedEditError("tool_markup", name)
        if name.endswith(".py"):
            line = self._python_error_line(content)
            if line is not None and (previous is None or self._python_error_line(previous) is None):
                raise RejectedEditError("invalid_python", name, line)

    # Tạo file mới hoặc ghi đè toàn bộ nội dung file thật trong repo.
    def edit_file(self, *, role: str, path: str, content: str) -> dict:
        # Chuẩn hóa tên, kiểm tra đường dẫn thật, rồi kiểm tra quyền role.
        name = repo_path(path)
        target = self._path(name)
        self._can_write(role, name)
        # Encode để kiểm tra byte thực tế, không chỉ số ký tự Unicode.
        if len(content.encode("utf-8")) > self.max_file_bytes:
            raise ValueError("File exceeds size limit")
        # Từ chối nội dung làm file tệ hơn (markup của tool, Python không parse được); không ghi gì.
        self._check_write(name, target, content)
        # Tạo toàn bộ thư mục cha còn thiếu; thư mục đã tồn tại không gây lỗi.
        target.parent.mkdir(parents=True, exist_ok=True)
        # Kiểm tra lại path sau bước tạo thư mục.
        self._path(name)
        # Ghi đè file thật trong repo. newline='\n' tránh tự đổi LF sang CRLF trên Windows.
        # Giới hạn tổng repo được kiểm tra ở snapshot, chưa kiểm tra trước mỗi lần ghi.
        target.write_text(content, encoding="utf-8", newline="\n")
        if role == "Coder":
            # Một file sửa nhiều lần tăng bộ đếm nhiều lần nhưng set chỉ giữ một tên.
            self.code_edit_count += 1
            self.coder_paths.add(name)
        else:
            # _can_write đã loại các role khác, nên nhánh này thuộc Tester.
            self.test_edit_count += 1
            self.tester_paths.add(name)
        # Observation trả tên file và hash nội dung vừa ghi, không trả lại toàn bộ code.
        return {"path": name, "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest()}

    def replace_text(self, *, role, path, old_text=None, new_text=None, expected_occurrences=1, edits=None):
        """Sửa 1 hoặc nhiều vùng văn bản khớp chính xác trong cùng một file (atomic theo từng file)."""
        name = repo_path(path)
        target = self._path(name)
        self._can_write(role, name)
        # File test có tên riêng được phép sửa nếu chính Tester đã tạo trước đó.
        if role == "Tester" and name not in self.tester_paths and not test_path(name):
            raise PermissionError("Tester can replace text only in test files")
        if edits is not None:
            if old_text is not None or new_text is not None:
                raise ValueError("Provide either edits or old_text/new_text, not both")
            if not isinstance(edits, list) or not edits or len(edits) > 20:
                raise ValueError("edits must contain 1..20 edit entries")
            edit_list = []
            for item in edits:
                if not isinstance(item, dict):
                    raise ValueError("Each edit must be an object with old_text and new_text")
                o_text = item.get("old_text")
                n_text = item.get("new_text")
                exp = item.get("expected_occurrences", 1)
                if not isinstance(o_text, str) or not o_text or not isinstance(n_text, str):
                    raise ValueError("Each edit requires nonempty old_text and string new_text")
                if type(exp) is not int or not 1 <= exp <= 100:
                    raise ValueError("expected_occurrences must be an integer in 1..100")
                edit_list.append((o_text, n_text, exp))
        else:
            if not isinstance(old_text, str) or not old_text or not isinstance(new_text, str) or type(expected_occurrences) is not int or not 1 <= expected_occurrences <= 100:
                raise ValueError("Specify nonempty old_text and a positive exact match count")
            edit_list = [(old_text, new_text, expected_occurrences)]

        before = self._read(target)
        working = before
        total_replacements = 0
        multi = edits is not None
        for idx, (o_text, n_text, exp) in enumerate(edit_list):
            actual = working.count(o_text)
            if actual != exp:
                raise EditConflictError(actual, exp, edit_index=idx if multi else None)
            working = working.replace(o_text, n_text)
            total_replacements += actual
        result = self.edit_file(role=role, path=name, content=working)
        payload = {
            **result,
            "replacements": total_replacements,
            "before_sha256": hashlib.sha256(before.encode("utf-8")).hexdigest(),
        }
        if multi:
            payload["edits_applied"] = len(edit_list)
        return payload

    # Xóa một file cụ thể sau khi kiểm tra quyền.
    def delete_file(self, *, role: str, path: str):
        # Kiểm tra tên và quyền trước khi thực hiện thao tác filesystem.
        name = repo_path(path)
        self._can_write(role, name)
        # unlink() xóa file thật; file không tồn tại sẽ gây lỗi.
        self._path(name).unlink()
        if role == "Coder":
            # Ghi nhận cả thao tác xóa để current_patch() sinh diff tương ứng.
            self.code_edit_count += 1
            self.coder_paths.add(name)
        else:
            self.test_edit_count += 1
            self.tester_paths.add(name)
        # Trả xác nhận xóa thành công.
        return {"path": name, "deleted": True}

    # Áp unified diff để thêm/sửa/xóa nhiều file. Mặc định dựa trên code hiện tại.
    def apply_patch(self, patch: str, base="current") -> dict:
        if base not in {"current", "baseline"}:
            raise ValueError("Unknown patch base")
        if base == "baseline":
            # Dùng nội dung đầu run, không lấy thay đổi đã ghi sau đó làm nguồn patch.
            source = self._baseline_text()
        else:
            source = {}
            for name, data in self._snapshot().items():
                try:
                    # Tạo bản văn bản của snapshot hiện tại, bỏ file không decode được.
                    source[name] = data.decode("utf-8-sig").replace("\r\n", "\n")
                except UnicodeError:
                    continue
        # Parser tính toàn bộ kết quả trong RAM: {tên: nội_dung_mới_hoặc_None}.
        # None nghĩa là xóa; chuỗi rỗng nghĩa là giữ/tạo một file rỗng.
        try:
            changes = apply_tool_patch(source, patch)
        except ValueError as exc:
            # The parser's sentence tells the model what to fix instead of a generic refusal.
            raise PatchFormatError(str(exc)) from None
        # Vòng 1 kiểm tra toàn bộ đường dẫn/quyền/kích thước trước khi ghi file đầu tiên.
        for name, content in changes.items():
            self._path(name)
            # Đây là patch Coder; lớp tool orchestrator quản lý role nào được gọi tool.
            self._can_write("Coder", name)
            if content is not None and len(content.encode("utf-8")) > self.max_file_bytes:
                raise ValueError("File exceeds size limit")
            if content is not None:
                # Kiểm tra mọi file trước khi ghi file đầu tiên, để patch hỏng không ghi dở.
                self._check_write(name, self._path(name), content)
        # Vòng 2 mới thực hiện ghi. Chưa có rollback nếu lỗi ổ đĩa giữa nhiều lần ghi.
        for name, content in changes.items():
            if content is None:
                # Patch xóa file: chỉ gọi delete_file nếu file hiện tại còn tồn tại.
                if self._path(name).exists():
                    self.delete_file(role="Coder", path=name)
            else:
                # Patch thêm/sửa file dùng lại edit_file để kiểm tra và ghi nhận thay đổi.
                self.edit_file(role="Coder", path=name, content=content)
        # Trả các đường dẫn trong patch theo thứ tự ổn định.
        return {"paths": sorted(changes)}

    # Agent dùng tool này để chạy code, build hoặc kiểm tra runtime trên laptop.
    # cwd được kiểm tra trong repo; đây không phải cơ chế cách ly tiến trình.
    async def run_command(self, *, command, cwd=".", env=None, timeout_seconds=None, unlimited=False):
        directory = self._path(cwd, allow_root=True)
        if not directory.is_dir():
            raise ValueError("Command cwd is not a repository directory")
        return await self.executor.run_command(self.root, command=command, cwd=cwd,
                                               env=env, timeout_seconds=timeout_seconds, **({"unlimited": True} if unlimited else {}))

    def default_test_spec(self):
        """Cấu hình `run_tests({})` chạy lại: lệnh hợp đồng, trừ khi lệnh gần nhất là chính lệnh đó có thêm cờ.

        Tester thường chạy lệnh hợp đồng kèm reporter/env/report_path (ví dụ `npm test -- --reporter=line,junit`).
        Lần chạy kiểm chứng phải lặp lại đúng cấu hình đó để đọc được báo cáo, nhưng vẫn không được thay suite
        hợp đồng bằng một lệnh hẹp hơn.
        """
        contract = getattr(self, "contract_test_spec", None)
        current = self.test_spec
        if contract is None:
            return current
        if current is not None and extends_test_spec(current, contract):
            return current
        return contract

    # async/await cho phép chờ tiến trình local mà không chặn toàn bộ event loop.
    # command là argv, cwd tính từ repo, env bổ sung cho môi trường tiến trình local;
    # report_path là báo cáo test mà runner đọc. require_generated là tham số cũ,
    # còn giữ cho tương thích nhưng hiện không được dùng trong thân hàm.
    async def run_tests(self, *, command=None, cwd=None, env=None, report_path=None, require_generated=True, unlimited=False):
        from ..local_test_runner import normalize_pytest_report

        command, report_path = normalize_pytest_report(command, report_path)
        contract = getattr(self, "contract_test_spec", None)
        spec = ({"command": command, "cwd": cwd or ".", "env": env or {}, "report_path": report_path}
                if command is not None else self.default_test_spec())
        if spec is None:
            return {"status": "error", "tests_run": 0, "failed": 0, "test_cases": [],
                    "summary": "Inspect repo and select run_tests(command=[...], cwd=...). No test command was selected."}
        directory = self._path(spec["cwd"], allow_root=True)
        if not directory.is_dir():
            raise ValueError("Test cwd is not a repository directory")
        if spec.get("report_path") is not None:
            raw_report = safe_report_path(spec["report_path"])
            self._checked_path(directory / raw_report, self.root)
        argv = spec["command"]
        if not isinstance(argv, list) or not argv or not argv[0] or any(
                not isinstance(arg, str) or "\0" in arg for arg in argv):
            raise ValueError("Test command must be a nonempty argv list")
        if any(not isinstance(k, str) or not k or "=" in k or "\0" in k
               or not isinstance(v, str) or "\0" in v for k, v in spec["env"].items()):
            raise ValueError("Invalid test environment")
        self.test_spec = spec
        extra = {"unlimited": True} if unlimited else {}
        matches_contract = contract is not None and all(spec.get(key) == contract.get(key)
                                                        for key in ("command", "cwd", "env", "report_path"))
        same_runner = contract is not None and (matches_contract or same_test_runner(spec, contract))
        if same_runner:
            import inspect
            sig = inspect.signature(self.executor.run_tests)
            if "allow_exit_code_fallback" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                extra["allow_exit_code_fallback"] = True
        result = await self.executor.run_tests(self.root, **spec, **extra)
        if contract is not None:
            result = {**result, "matches_contract": matches_contract}
        if (
            isinstance(result, dict)
            and result.get("status") == "passed"
            and getattr(self, "execution_mode", "local") == "local"
            and isinstance(self.root, Path)
            and self.root.is_dir()
        ):
            self.last_passed_test = {
                "command": list(spec["command"]),
                "cwd": spec["cwd"],
                "matches_contract": bool(matches_contract),
                "extends_contract": bool(matches_contract or (contract is not None and extends_test_spec(spec, contract))),
                "tests_run": int(result.get("tests_run") or 0),
                "summary": str(result.get("summary") or "")[:400],
                "workspace_sha256": workspace_digest_hash(workspace_digests(self.root)),
            }
        return result



