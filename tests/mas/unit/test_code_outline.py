"""outline / read_symbol tools and the task repository map (code_outline)."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from raac.harness.layer3_execution.tool_orchestrator import SCHEMAS, ToolOrchestrator
from raac.harness.layer3_execution.tools import code_outline
from raac.harness.layer3_execution.tools.workspace import WorkspaceTools
from raac.harness.layer2_core.context_files import externalize_request
from raac.orchestration.context import write_repo_map_file
from raac.registry.loader import load_registry

SERVICE_TS = """import { Repo } from './repo.js';
import fs from 'node:fs';

export interface CompileResult {
  ok: boolean;
}

export type Status = 'queued' | 'done';

const LIMIT = new Set([1, 2]);
let counter: number;

export class CompileService {
  constructor(private readonly repo: Repo) {}

  async runJob(id: string): Promise<CompileResult> {
    const row = this.repo.get(id);
    return { ok: !!row };
  }

  cancel = (id: string): boolean => {
    return this.repo.drop(id);
  };
}

export function helper(a: number): number {
  return a + 1;
}

export const arrow = async (x: string) => {
  return x.trim();
};
"""

REPO_TS = """export class Repo {
  get(id: string) { return id; }
  drop(id: string) { return true; }
}
"""

TEST_TS = """import { describe, it, expect } from 'vitest';
import { helper } from '../src/service.js';

describe('helper', () => {
  it('adds one', () => {
    expect(helper(1)).toBe(2);
  });
  it.each([1, 2])('handles %s', (n) => {
    expect(helper(n)).toBe(n + 1);
  });
});
"""

COMPONENT_TSX = """import { useState } from 'react';

export default function Page({ id }: { id: string }) {
  const [v, setV] = useState(0);
  return <div onClick={() => setV(v + 1)}>{id}</div>;
}
"""

PY = '''import os

MAX = 3


class Store:
    @property
    def size(self):
        return 1

    def put(self, key, value):
        return key


def load(path: str) -> str:
    return path
'''


JAVA_SERVICE = """package com.acme.identity.service;

import com.acme.identity.domain.User;
import com.acme.common.error.*;
import static com.acme.common.text.Text.normalize;
import org.springframework.stereotype.Service;

@Service
public class SessionService {
    public static final String COOKIE_NAME = "sid";
    private final UserRepository users;

    public SessionService(UserRepository users) {
        this.users = users;
    }

    @Transactional
    public Optional<User> authenticate(String token) {
        return users.find(normalize(token));
    }

    public String getName() {
        return COOKIE_NAME;
    }

    public enum Mode { STRICT, LAX; boolean strict() { return this == STRICT; } }

    public record Token(String raw) { }
}
"""

JAVA_USER = """package com.acme.identity.domain;

public class User {
    private Long id;
    public Long getId() {
        return id;
    }
}
"""

JAVA_ERROR = """package com.acme.common.error;

public class ApiException extends RuntimeException { }
"""

JAVA_TEXT = """package com.acme.common.text;

public final class Text {
    public static String normalize(String s) { return s.trim(); }
}
"""

class Executor:
    async def run_tests(self, root, **spec):
        return {"status": "passed", "tests_run": 0, "failed": 0}


class OutlineParsingTests(unittest.TestCase):
    def test_typescript_symbols_with_line_ranges(self):
        symbols, refs, imports = code_outline.parse("src/service.ts", SERVICE_TS)
        names = {s.name: s for s in symbols}
        self.assertEqual(imports, ["./repo.js", "node:fs"])
        self.assertEqual(set(names), {"CompileResult", "Status", "LIMIT", "CompileService", "helper", "arrow"})
        self.assertNotIn("counter", names)  # uninitialised top-level let is noise
        service = names["CompileService"]
        self.assertEqual((service.start, service.end), (13, 24))  # span starts at `export`
        self.assertEqual([c.name for c in service.children], ["constructor", "runJob", "cancel"])
        run_job = service.children[1]
        self.assertEqual((run_job.start, run_job.end), (16, 19))
        self.assertEqual(run_job.signature, "async runJob(id: string): Promise<CompileResult>")
        self.assertEqual(names["arrow"].kind, "function")
        self.assertIn("Repo", refs)

    def test_outline_is_compact_text_without_bodies(self):
        result = code_outline.outline("src/service.ts", SERVICE_TS)
        self.assertEqual(result["local_imports"], ["./repo.js"])
        self.assertEqual(result["total_lines"], SERVICE_TS.count("\n"))
        self.assertIn("16-19 async runJob(id: string): Promise<CompileResult>", result["outline"])
        self.assertNotIn("this.repo.get", result["outline"])
        self.assertLess(len(result["outline"]), len(SERVICE_TS) * 0.7)

    def test_test_blocks_and_tsx_default_export(self):
        symbols, _, _ = code_outline.parse("tests/service.test.ts", TEST_TS)
        self.assertEqual(symbols[0].kind, "describe")
        self.assertEqual(symbols[0].name, "helper")
        self.assertEqual([c.name for c in symbols[0].children], ["adds one", "handles %s"])
        tsx, _, _ = code_outline.parse("src/Page.tsx", COMPONENT_TSX)
        self.assertEqual([(s.name, s.kind, s.start, s.end) for s in tsx], [("Page", "function", 3, 6)])

    def test_python_uses_ast(self):
        symbols, _, _ = code_outline.parse("pkg/store.py", PY)
        self.assertEqual([s.name for s in symbols], ["MAX", "Store", "load"])
        store = symbols[1]
        self.assertEqual([(c.name, c.start, c.end) for c in store.children], [("size", 7, 9), ("put", 11, 12)])

    def test_java_types_members_accessors_and_local_imports(self):
        symbols, refs, imports = code_outline.parse("src/main/java/SessionService.java", JAVA_SERVICE)
        service = symbols[0]
        self.assertEqual((service.name, service.kind, service.start, service.end, service.exported),
                         ("SessionService", "class", 8, 29, True))
        members = {(c.name, c.kind): (c.start, c.end) for c in service.children}
        self.assertEqual(members[("SessionService", "constructor")], (13, 15))
        self.assertEqual(members[("authenticate", "method")], (17, 20))
        self.assertEqual(members[("getName", "accessor")], (22, 24))
        self.assertIn(("COOKIE_NAME", "field"), members)
        mode = next(c for c in service.children if c.name == "Mode")
        self.assertEqual(mode.signature, "public enum Mode { STRICT, LAX }")
        self.assertEqual([c.name for c in mode.children], ["strict"])
        self.assertIn("UserRepository", refs)
        self.assertIn("com.acme.common.error.*", imports)
        result = code_outline.outline("src/main/java/SessionService.java", JAVA_SERVICE)
        self.assertNotIn("return users.find", result["outline"])
        self.assertIn("17-20 @Transactional public Optional<User> authenticate(String token)", result["outline"])
        self.assertIn("22-24 accessors (short get/set/is): getName", result["outline"])
        self.assertEqual(result["local_imports"], ["com.acme.identity.domain.User", "com.acme.common.error.*",
                                                   "com.acme.common.text.Text.normalize"])
        found, _ = code_outline.find_symbol("S.java", JAVA_SERVICE, "SessionService.Mode.strict")
        self.assertEqual((found.start, found.end), (26, 26))

    def test_find_symbol_qualified_tail_and_candidates(self):
        match, _ = code_outline.find_symbol("s.ts", SERVICE_TS, "CompileService.runJob")
        self.assertEqual((match.start, match.end), (16, 19))
        match, _ = code_outline.find_symbol("s.ts", SERVICE_TS, "runJob")
        self.assertEqual(match.name, "runJob")
        match, candidates = code_outline.find_symbol("s.ts", SERVICE_TS, "missing")
        self.assertIsNone(match)
        self.assertIn("CompileService.runJob (lines 16-19)", candidates)

    def test_unsupported_file_type(self):
        with self.assertRaises(code_outline.OutlineUnavailable):
            code_outline.parse("README.md", "# x\n")
        with self.assertRaises(code_outline.OutlineUnavailable):
            code_outline.parse("types/global.d.ts", "declare const x: number;\n")


class OutlineToolTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name)
        repo = self.project / "repo"
        (repo / "src").mkdir(parents=True)
        (repo / "tests").mkdir()
        (self.project / "requirement").mkdir()
        (self.project / "requirement/user_chat.txt").write_text("x", encoding="utf-8")
        (repo / "src/service.ts").write_text(SERVICE_TS, encoding="utf-8")
        (repo / "src/repo.ts").write_text(REPO_TS, encoding="utf-8")
        (repo / "tests/service.test.ts").write_text(TEST_TS, encoding="utf-8")
        (repo / "README.md").write_text("# readme\n", encoding="utf-8")
        (repo / "node_modules/lib").mkdir(parents=True)
        (repo / "node_modules/lib/index.js").write_text("export function vendored() {}\n", encoding="utf-8")
        self.repo = repo
        self.tools = WorkspaceTools(self.project, Executor())

    def test_workspace_outline_and_read_symbol(self):
        result = self.tools.outline("src/service.ts")
        self.assertEqual(result["path"], "src/service.ts")
        self.assertIn("13-24 class CompileService", result["outline"])
        body = self.tools.read_symbol("src/service.ts", "CompileService.runJob")
        self.assertTrue(body["found"])
        self.assertEqual((body["start_line"], body["end_line"]), (16, 19))
        self.assertTrue(body["content"].lstrip().startswith("async runJob"))
        self.assertTrue(body["content"].rstrip().endswith("}"))
        missing = self.tools.read_symbol("src/service.ts", "nope")
        self.assertFalse(missing["found"])
        self.assertTrue(missing["candidates"])

    def test_orchestrator_exposes_read_only_tools_and_reports_unsupported_files(self):
        self.assertIn("outline", SCHEMAS)
        self.assertIn("read_symbol", SCHEMAS)
        role = SimpleNamespace(spec=SimpleNamespace(id="analyst", name="Analyst",
                                                    tools=["read_file", "outline", "read_symbol"]))
        orchestrator = ToolOrchestrator(self.tools)
        names = [d["function"]["name"] for d in orchestrator.declarations(role)]
        self.assertEqual(sorted(names), ["outline", "read_file", "read_symbol"])
        ok = asyncio.run(orchestrator.execute(role, "outline", {"path": "src/repo.ts"}))
        self.assertTrue(ok["ok"])
        self.assertIn("class Repo", ok["result"]["outline"])
        bad = asyncio.run(orchestrator.execute(role, "outline", {"path": "README.md"}))
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error_kind"], "OutlineUnavailable")

    def test_repo_map_ranks_task_files_first_and_skips_vendored_code(self):
        built = code_outline.build_repo_map(self.repo, ["src/repo.ts"], max_chars=4000)
        text = built["text"]
        self.assertEqual(built["files_total"], 3)
        self.assertNotIn("vendored", text)
        self.assertNotIn("README", text)
        self.assertLess(text.index("src/repo.ts"), text.index("src/service.ts"))
        self.assertLess(text.index("src/service.ts"), text.index("tests/service.test.ts"))
        tight = code_outline.build_repo_map(self.repo, [], max_chars=200)
        self.assertLessEqual(len(tight["text"]) - len(tight["text"].split("\n", 1)[0]), 200)

    def test_repo_map_links_java_imports_wildcards_and_static_imports(self):
        root = self.project / "java"
        java = "backend/src/main/java/com/acme/"
        files = {java + "identity/service/SessionService.java": JAVA_SERVICE,
                 java + "identity/domain/User.java": JAVA_USER,
                 java + "common/error/ApiException.java": JAVA_ERROR,
                 java + "common/text/Text.java": JAVA_TEXT}
        for rel, text in files.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(text, encoding="utf-8")
        index = code_outline._java_index(set(files))
        self.assertEqual(code_outline._resolve_java_import("com.acme.identity.domain.User", index),
                         [java + "identity/domain/User.java"])
        self.assertEqual(code_outline._resolve_java_import("com.acme.common.text.Text.normalize", index),
                         [java + "common/text/Text.java"])
        self.assertEqual(code_outline._resolve_java_import("com.acme.common.error.*", index),
                         [java + "common/error/ApiException.java"])
        result = code_outline.build_repo_map(root, [java + "identity/service"])
        self.assertEqual(result["files_total"], 4)
        lines = result["text"].splitlines()
        self.assertEqual(lines[1], java + "identity/service/SessionService.java")
        self.assertNotIn("COOKIE_NAME", result["text"])  # fields stay out of the map
        self.assertIn("public Long getId()", result["text"])  # a class with only accessors still shows them

    def test_repo_map_context_file_reaches_role_context_files(self):
        reference = write_repo_map_file(self.repo, "T1", ["src"])
        self.assertEqual(reference["path"], ".raac/context/T1/repo_map.txt")
        self.assertTrue((self.repo / reference["path"]).is_file())
        empty = self.project / "empty"
        empty.mkdir()
        self.assertIsNone(write_repo_map_file(empty, "T2"))  # bootstrap task: no source file yet
        request = {"run_id": "r", "work_id": "w",
                   "artifacts": {"task": {"id": "T1", "repo_map_file": reference,
                                          "global_contract_file": {"path": "x"}}}}
        externalize_request(request, self.repo, "analyst")
        self.assertEqual(set(request["context_files"]), {"global_contract", "repo_map"})
        self.assertNotIn("repo_map_file", request["artifacts"]["task"])

    def test_repo_map_is_rebuilt_after_a_coder_turn_with_new_files_in_focus(self):
        from raac.harness.layer1_lifecycle.agent import AgentRunner
        from raac.harness.layer2_core.context_files import repo_map_reference

        reference = write_repo_map_file(self.project, "T3", ["src/issue/"])
        self.assertNotIn("src/issue/issueService.ts", (self.project / reference["path"]).read_text(encoding="utf-8"))
        (self.repo / "src/issue").mkdir()
        (self.repo / "src/issue/issueService.ts").write_text(
            "import { Repo } from '../repo.js';\nexport class IssueService {\n  move(id: string): void {}\n}\n",
            encoding="utf-8")
        events = []
        runner = SimpleNamespace(
            tools=SimpleNamespace(workspace=SimpleNamespace(
                project=self.project, root=self.repo, coder_paths={"src/issue/issueService.ts"}, tester_paths=set())),
            client=SimpleNamespace(trace_event=lambda context, event, **data: events.append((event, data))))
        request = {"context_files": {"repo_map": dict(reference)},
                   "artifacts": {"task": {"existing_target_files": [], "missing_target_paths": ["src/issue/"]}}}
        AgentRunner._refresh_repo_map(runner, request, {})
        text = (self.project / reference["path"]).read_text(encoding="utf-8")
        self.assertEqual(text.splitlines()[1], "src/issue/issueService.ts")  # the new file leads the map
        self.assertEqual(events[0][0], "repo_map_refreshed")
        self.assertTrue(events[0][1]["changed"])
        # A later role's reference is read from the file, not from the task message made before the rebuild.
        current = repo_map_reference(self.project, reference)
        self.assertNotEqual(current["sha256"], reference["sha256"])
        self.assertEqual(current["files_shown"], 4)
        self.assertEqual(current["lines"], text.count("\n"))

    def test_repo_map_refresh_ignores_paths_outside_the_context_dir(self):
        from raac.harness.layer2_core.context_files import refresh_repo_map

        self.assertIsNone(refresh_repo_map(self.project, self.repo, {"path": "src/service.ts"}, ["src"]))
        self.assertIn("export class CompileService", (self.repo / "src/service.ts").read_text(encoding="utf-8"))


class RegistryTests(unittest.TestCase):
    def test_core_roles_declare_the_read_only_tools(self):
        registry = load_registry()
        for role_id in ("analyst", "planner", "coder", "tester", "reviewer"):
            with self.subTest(role=role_id):
                tools = registry.get_role(role_id).tools
                self.assertIn("outline", tools)
                self.assertIn("read_symbol", tools)


if __name__ == "__main__":
    unittest.main()
