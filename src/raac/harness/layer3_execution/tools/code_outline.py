"""Symbol outline and repository map for role tools (`outline`, `read_symbol`) and the task context file.

TypeScript/JavaScript/Java use tree-sitter (optional dependency `tree-sitter`, `tree-sitter-typescript`,
`tree-sitter-javascript`, `tree-sitter-java`); Python uses the standard `ast` module. A file in an unsupported
language, or a tree-sitter file when the grammar is not installed, raises `OutlineUnavailable` so the role falls back
to `read_file`.

The repository map follows Aider's idea: files are nodes, a reference from file A to a symbol defined in file B is an
edge A -> B, PageRank personalized on the task's target paths ranks the files, and the best-ranked files are printed
as signatures with line numbers until the character budget is spent.
"""
from __future__ import annotations

import ast
import math
import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from raac.harness.layer3_execution.tools.paths import excluded_artifact_file, excluded_directory, is_secret_file

TS_SUFFIXES = {".ts": "typescript", ".mts": "typescript", ".cts": "typescript", ".tsx": "tsx"}
JS_SUFFIXES = {".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript"}
PY_SUFFIXES = {".py": "python"}
JAVA_SUFFIXES = {".java": "java"}
SIGNATURE_CHARS = 160
TEST_CALLS = {"describe", "it", "test", "suite"}


class OutlineUnavailable(ValueError):
    """No outline for this file: unsupported language or parser not installed."""


@dataclass
class Symbol:
    name: str
    kind: str
    start: int  # 1-based, inclusive
    end: int
    signature: str
    depth: int = 0
    exported: bool = False
    children: list["Symbol"] = field(default_factory=list)

    def as_dict(self) -> dict:
        item = {"name": self.name, "kind": self.kind, "lines": [self.start, self.end], "signature": self.signature}
        if self.children:
            item["members"] = [child.as_dict() for child in self.children]
        return item


def language_of(path: str) -> str | None:
    suffix = os.path.splitext(path.lower())[1]
    if path.lower().endswith(".d.ts"):
        return None
    return (TS_SUFFIXES.get(suffix) or JS_SUFFIXES.get(suffix) or PY_SUFFIXES.get(suffix)
            or JAVA_SUFFIXES.get(suffix))


@lru_cache(maxsize=None)
def _parser(language: str):
    try:
        import tree_sitter
        if language in ("typescript", "tsx"):
            import tree_sitter_typescript as grammar
            capsule = grammar.language_tsx() if language == "tsx" else grammar.language_typescript()
        elif language == "java":
            import tree_sitter_java as grammar
            capsule = grammar.language()
        else:
            import tree_sitter_javascript as grammar
            capsule = grammar.language()
        return tree_sitter.Parser(tree_sitter.Language(capsule))
    except ImportError as exc:  # optional dependency
        raise OutlineUnavailable(f"{language} outline needs tree-sitter ({exc.name} is not installed)") from exc


def _squash(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= SIGNATURE_CHARS else text[:SIGNATURE_CHARS - 1] + "…"


# --------------------------------------------------------------------------- TypeScript / JavaScript

def _text(node, source: bytes) -> str:
    return source[node.start_byte:node.end_byte].decode("utf-8", "replace")


def _head(node, source: bytes, body) -> str:
    end = body.start_byte if body is not None else node.end_byte
    return _squash(source[node.start_byte:end].decode("utf-8", "replace").rstrip(" ={(\n"))


def _lines(node) -> tuple[int, int]:
    return node.start_point[0] + 1, node.end_point[0] + 1


def _string_arg(call, source: bytes) -> str | None:
    args = call.child_by_field_name("arguments")
    if args is None:
        return None
    for child in args.named_children:
        if child.type in ("string", "template_string"):
            return _text(child, source).strip("'\"`")
        return None
    return None


def _callee(call, source: bytes) -> str:
    fn = call.child_by_field_name("function")
    while fn is not None and fn.type == "member_expression":  # describe.skip, it.each(...)
        fn = fn.child_by_field_name("object")
    while fn is not None and fn.type == "call_expression":  # it.each([...])("name", ...)
        fn = fn.child_by_field_name("function")
        while fn is not None and fn.type == "member_expression":
            fn = fn.child_by_field_name("object")
    return _text(fn, source) if fn is not None else ""


def _ts_symbols(node, source: bytes, depth: int, exported=False) -> list[Symbol]:
    kind = node.type
    if kind == "export_statement":
        decl = node.child_by_field_name("declaration")
        if decl is not None:
            found = _ts_symbols(decl, source, depth, exported=True)
            for symbol in found:  # keep the `export` keyword and the full span
                symbol.start = node.start_point[0] + 1
            return found
        value = node.child_by_field_name("value")
        if value is not None and value.type in ("arrow_function", "function_expression", "class"):
            start, end = _lines(node)
            return [Symbol("default", "function", start, end, _head(node, source, value.child_by_field_name("body")),
                           depth, True)]
        return []
    if kind in ("function_declaration", "generator_function_declaration", "function_signature"):
        name = node.child_by_field_name("name")
        start, end = _lines(node)
        return [Symbol(_text(name, source) if name else "?", "function", start, end,
                       _head(node, source, node.child_by_field_name("body")), depth, exported)]
    if kind in ("class_declaration", "abstract_class_declaration", "class"):
        name = node.child_by_field_name("name")
        body = node.child_by_field_name("body")
        start, end = _lines(node)
        symbol = Symbol(_text(name, source) if name else "?", "class", start, end, _head(node, source, body),
                        depth, exported)
        for member in (body.named_children if body is not None else []):
            if member.type in ("method_definition", "method_signature", "abstract_method_signature"):
                mname = member.child_by_field_name("name")
                ms, me = _lines(member)
                symbol.children.append(Symbol(_text(mname, source) if mname else "?", "method", ms, me,
                                              _head(member, source, member.child_by_field_name("body")), depth + 1))
            elif member.type in ("public_field_definition", "field_definition"):
                mname = member.child_by_field_name("name") or member.child_by_field_name("property")
                value = member.child_by_field_name("value")
                if mname is not None and value is not None and value.type in ("arrow_function", "function_expression"):
                    ms, me = _lines(member)
                    symbol.children.append(Symbol(_text(mname, source), "method", ms, me,
                                                  _head(member, source, value.child_by_field_name("body")), depth + 1))
        return [symbol]
    if kind in ("interface_declaration", "type_alias_declaration", "enum_declaration"):
        name = node.child_by_field_name("name")
        start, end = _lines(node)
        label = {"interface_declaration": "interface", "type_alias_declaration": "type",
                 "enum_declaration": "enum"}[kind]
        body = node.child_by_field_name("body") if kind != "type_alias_declaration" else None
        return [Symbol(_text(name, source) if name else "?", label, start, end, _head(node, source, body),
                       depth, exported)]
    if kind in ("lexical_declaration", "variable_declaration"):
        out = []
        for declarator in node.named_children:
            if declarator.type != "variable_declarator":
                continue
            name = declarator.child_by_field_name("name")
            value = declarator.child_by_field_name("value")
            is_function = value is not None and value.type in ("arrow_function", "function_expression",
                                                              "generator_function")
            if not (exported or is_function or depth == 0):
                continue
            if not is_function and not exported and (value is None or value.type not in (
                    "call_expression", "object", "class", "new_expression", "as_expression")):
                continue  # plain top-level literals are noise
            start, end = _lines(node if len(node.named_children) == 1 else declarator)
            body = value.child_by_field_name("body") if is_function else None
            sig = _head(node if len(node.named_children) == 1 else declarator, source, body) if is_function \
                else _squash(_text(node, source).split("\n", 1)[0])
            out.append(Symbol(_text(name, source) if name else "?", "function" if is_function else "const",
                              start, end, sig, depth, exported))
        return out
    if kind == "expression_statement":
        expr = node.named_children[0] if node.named_children else None
        if expr is not None and expr.type == "call_expression" and _callee(expr, source) in TEST_CALLS:
            return _test_symbols(expr, source, depth)
        return []
    return []


def _test_symbols(call, source: bytes, depth: int) -> list[Symbol]:
    title = _string_arg(call, source)
    start, end = _lines(call)
    symbol = Symbol(title or "?", _callee(call, source), start, end, _squash(_text(call, source).split("\n", 1)[0]),
                    depth)
    args = call.child_by_field_name("arguments")
    for arg in (args.named_children if args is not None else []):
        if arg.type in ("arrow_function", "function_expression"):
            body = arg.child_by_field_name("body")
            for statement in (body.named_children if body is not None else []):
                expr = statement.named_children[0] if statement.type == "expression_statement" and \
                    statement.named_children else None
                if expr is not None and expr.type == "call_expression" and _callee(expr, source) in TEST_CALLS:
                    symbol.children.extend(_test_symbols(expr, source, depth + 1))
    return [symbol]


def _ts_outline(text: str, language: str) -> tuple[list[Symbol], set[str], list[str]]:
    source = text.encode("utf-8")
    tree = _parser(language).parse(source)
    symbols: list[Symbol] = []
    imports: list[str] = []
    for node in tree.root_node.named_children:
        if node.type == "import_statement":
            src = node.child_by_field_name("source")
            if src is not None:
                imports.append(_text(src, source).strip("'\""))
            continue
        symbols.extend(_ts_symbols(node, source, 0))
    refs: set[str] = set()
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type in ("identifier", "type_identifier") and node.end_byte - node.start_byte > 2:
            refs.add(_text(node, source))
        stack.extend(node.children)
    return symbols, refs, imports


# --------------------------------------------------------------------------- Java

JAVA_TYPES = {"class_declaration": "class", "interface_declaration": "interface", "enum_declaration": "enum",
              "record_declaration": "record", "annotation_type_declaration": "annotation"}
JAVA_PACKAGE = re.compile(r"^\s*package\s+([\w.]+)\s*;", re.MULTILINE)
JAVA_ACCESSOR = re.compile(r"(get|set|is)[A-Z]")


def _java_head(node, source: bytes, end_node) -> str:
    end = end_node.start_byte if end_node is not None else node.end_byte
    return _squash(source[node.start_byte:end].decode("utf-8", "replace").rstrip(" ={;\n"))


def _java_type(node, source: bytes, depth: int) -> Symbol:
    name = node.child_by_field_name("name")
    body = node.child_by_field_name("body")
    start, end = _lines(node)
    signature = _java_head(node, source, body)
    members = body.named_children if body is not None else []
    if node.type == "enum_declaration":
        constants = [_text(c.child_by_field_name("name"), source) for c in members
                     if c.type == "enum_constant" and c.child_by_field_name("name") is not None]
        if constants:
            signature = _squash(f"{signature} {{ {', '.join(constants)} }}")
        members = [m for c in members if c.type == "enum_body_declarations" for m in c.named_children]
    symbol = Symbol(_text(name, source) if name else "?", JAVA_TYPES[node.type], start, end, signature, depth,
                    exported=depth == 0)
    for member in members:
        if member.type in JAVA_TYPES:
            symbol.children.append(_java_type(member, source, depth + 1))
        elif member.type in ("method_declaration", "constructor_declaration", "compact_constructor_declaration",
                             "annotation_type_element_declaration"):
            mname = member.child_by_field_name("name")
            ms, me = _lines(member)
            kind = "method" if member.type in ("method_declaration", "annotation_type_element_declaration") \
                else "constructor"
            if kind == "method" and mname is not None and me - ms <= 3 and JAVA_ACCESSOR.match(_text(mname, source)):
                kind = "accessor"  # rendered as one line per class
            symbol.children.append(Symbol(_text(mname, source) if mname else symbol.name, kind, ms, me,
                                          _java_head(member, source, member.child_by_field_name("body")),
                                          depth + 1))
        elif member.type in ("field_declaration", "constant_declaration"):
            for declarator in member.named_children:
                if declarator.type != "variable_declarator":
                    continue
                fname = declarator.child_by_field_name("name")
                ms, me = _lines(member)
                symbol.children.append(Symbol(_text(fname, source) if fname else "?", "field", ms, me,
                                              _java_head(member, source, declarator.child_by_field_name("value")),
                                              depth + 1))
                break  # `int a, b;` stays one line
    return symbol


def _java_outline(text: str) -> tuple[list[Symbol], set[str], list[str]]:
    source = text.encode("utf-8")
    tree = _parser("java").parse(source)
    symbols: list[Symbol] = []
    imports: list[str] = []
    for node in tree.root_node.named_children:
        if node.type == "import_declaration":
            name = next((c for c in node.named_children if c.type in ("scoped_identifier", "identifier")), None)
            if name is not None:
                wildcard = any(c.type == "asterisk" for c in node.named_children)
                imports.append(_text(name, source) + (".*" if wildcard else ""))
        elif node.type in JAVA_TYPES:
            symbols.append(_java_type(node, source, 0))
    refs: set[str] = set()
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type in ("identifier", "type_identifier") and node.end_byte - node.start_byte > 2:
            refs.add(_text(node, source))
        stack.extend(node.children)
    return symbols, refs, imports


def _java_local_imports(text: str, imports: list[str]) -> list[str]:
    """Imports from the file's own top-level package (`com.acme.*` for `package com.acme.billing;`)."""
    match = JAVA_PACKAGE.search(text)
    if not match:
        return []
    prefix = ".".join(match.group(1).split(".")[:2]) + "."
    return [spec for spec in imports if spec.startswith(prefix)]


# --------------------------------------------------------------------------- Python

def _py_outline(text: str) -> tuple[list[Symbol], set[str], list[str]]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError) as exc:
        raise OutlineUnavailable(f"Python file does not parse: {exc}") from exc
    lines = text.splitlines()

    def head(node) -> str:
        start = (node.decorator_list[0].lineno if getattr(node, "decorator_list", None) else node.lineno) - 1
        first_body = node.body[0].lineno - 1 if getattr(node, "body", None) else node.lineno
        return _squash(" ".join(lines[node.lineno - 1:max(first_body, node.lineno)]).rstrip(":"))

    def visit(node, depth) -> list[Symbol]:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = node.decorator_list[0].lineno if node.decorator_list else node.lineno
            return [Symbol(node.name, "method" if depth else "function", start, node.end_lineno, head(node), depth,
                           not node.name.startswith("_"))]
        if isinstance(node, ast.ClassDef):
            start = node.decorator_list[0].lineno if node.decorator_list else node.lineno
            symbol = Symbol(node.name, "class", start, node.end_lineno, head(node), depth,
                            not node.name.startswith("_"))
            for child in node.body:
                symbol.children.extend(visit(child, depth + 1))
            return [symbol]
        if depth == 0 and isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [t.id for t in targets if isinstance(t, ast.Name)]
            if names and names[0].isupper():
                return [Symbol(names[0], "const", node.lineno, node.end_lineno,
                               _squash(lines[node.lineno - 1]), depth, True)]
        return []

    symbols = [symbol for node in tree.body for symbol in visit(node, 0)]
    refs = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and len(n.id) > 2}
    refs |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute) and len(n.attr) > 2}
    imports = [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module]
    return symbols, refs, imports


# --------------------------------------------------------------------------- public API

def parse(path: str, text: str) -> tuple[list[Symbol], set[str], list[str]]:
    """(symbols, referenced identifiers, import specifiers) of one file."""
    language = language_of(path)
    if language is None:
        raise OutlineUnavailable("No outline for this file type; use read_file with a line range")
    if language == "python":
        return _py_outline(text)
    if language == "java":
        return _java_outline(text)
    return _ts_outline(text, language)


def render_symbols(symbols: list[Symbol], *, member_limit: int | None = None, indent: str = "") -> list[str]:
    """One line per symbol: `start-end signature`, members indented under their class/describe."""
    out = []
    accessors = [symbol for symbol in symbols if symbol.kind == "accessor"]
    for symbol in symbols:
        if symbol.kind == "accessor":
            if symbol is accessors[0]:  # one line where the first one sits
                names = ", ".join(item.name for item in accessors)
                out.append(f"{indent}{symbol.start}-{accessors[-1].end} accessors (short get/set/is): {names}")
            continue
        out.append(f"{indent}{symbol.start}-{symbol.end} {symbol.signature}")
        children = symbol.children if member_limit is None else symbol.children[:member_limit]
        out.extend(render_symbols(children, member_limit=member_limit, indent=indent + "  "))
        if member_limit is not None and len(symbol.children) > member_limit:
            out.append(f"{indent}  … {len(symbol.children) - member_limit} more")
    return out


def outline(path: str, text: str) -> dict:
    symbols, _, imports = parse(path, text)
    total = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
    local = _java_local_imports(text, imports) if language_of(path) == "java" else \
        [spec for spec in imports if spec.startswith(".")]
    return {"path": path, "total_lines": total,
            "local_imports": local,
            "outline": "\n".join(render_symbols(symbols))}


def _walk(symbols: list[Symbol], parent: str = ""):
    for symbol in symbols:
        qualified = f"{parent}.{symbol.name}" if parent else symbol.name
        yield qualified, symbol
        yield from _walk(symbol.children, qualified)


def find_symbol(path: str, text: str, name: str) -> tuple[Symbol | None, list[str]]:
    """Match `Class.method`, `method` or a test title; returns (match, candidates when ambiguous or missing)."""
    symbols, _, _ = parse(path, text)
    wanted = name.strip()
    exact = [(q, s) for q, s in _walk(symbols) if q == wanted]
    if len(exact) == 1:
        return exact[0][1], []
    tail = exact or [(q, s) for q, s in _walk(symbols) if q.rsplit(".", 1)[-1] == wanted or s.name == wanted]
    if len(tail) == 1:
        return tail[0][1], []
    if tail:
        return None, [f"{q} (lines {s.start}-{s.end})" for q, s in tail][:20]
    return None, [f"{q} (lines {s.start}-{s.end})" for q, s in _walk(symbols)][:40]


# --------------------------------------------------------------------------- repository map

def _source_files(root: Path, max_bytes: int, max_files: int) -> dict[str, str]:
    files: dict[str, str] = {}
    for directory, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not excluded_directory(d) and not d.startswith("."))
        for name in sorted(names):
            if is_secret_file(name) or excluded_artifact_file(name) or ".min." in name:
                continue
            full = Path(directory) / name
            rel = full.relative_to(root).as_posix()
            if language_of(rel) is None:
                continue
            try:
                if full.stat().st_size > max_bytes:
                    continue
                files[rel] = full.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeError):
                continue
            if len(files) >= max_files:
                return files
    return files


def _java_index(known: set[str]) -> dict[str, str]:
    """`com/acme/User` -> `backend/src/main/java/com/acme/User.java` (path after the source root `java/`)."""
    index = {}
    for path in known:
        if path.endswith(".java"):
            stem = path[:-5]
            index[stem.split("/java/", 1)[1] if "/java/" in stem else stem] = path
    return index


def _resolve_java_import(spec: str, index: dict[str, str]) -> list[str]:
    parts = spec.split(".")
    if parts[-1] == "*":  # package wildcard: every file of that package
        prefix = "/".join(parts[:-1]) + "/"
        return [path for key, path in index.items() if key.startswith(prefix) and "/" not in key[len(prefix):]]
    for cut in range(len(parts), 1, -1):  # Outer.Inner and static members resolve to the outer file
        hit = index.get("/".join(parts[:cut]))
        if hit:
            return [hit]
    return []


def _resolve_import(importer: str, spec: str, known: set[str]) -> str | None:
    if not spec.startswith("."):
        return None
    base = os.path.normpath(os.path.join(os.path.dirname(importer), spec)).replace("\\", "/")
    stem = re.sub(r"\.(js|jsx|mjs|cjs)$", "", base)
    for candidate in (base, *(stem + ext for ext in (".ts", ".tsx", ".js", ".jsx", ".mjs")),
                      *(stem + "/index" + ext for ext in (".ts", ".tsx", ".js"))):
        if candidate in known:
            return candidate
    return None


def _pagerank(nodes: list[str], edges: dict[str, dict[str, float]], personal: dict[str, float],
              damping=0.85, iterations=40) -> dict[str, float]:
    n = len(nodes)
    if not n:
        return {}
    total = sum(personal.values())
    p = {node: personal.get(node, 0.0) / total for node in nodes} if total else {node: 1 / n for node in nodes}
    rank = dict(p)
    out_weight = {node: sum(edges.get(node, {}).values()) for node in nodes}
    for _ in range(iterations):
        nxt = {node: (1 - damping) * p[node] for node in nodes}
        dangling = sum(rank[node] for node in nodes if not out_weight[node])
        for node in nodes:
            nxt[node] += damping * dangling * p[node]
        for src, targets in edges.items():
            if out_weight.get(src):
                share = damping * rank[src] / out_weight[src]
                for dst, weight in targets.items():
                    nxt[dst] += share * weight
        rank = nxt
    return rank


def _focus(path: str, focus_paths) -> bool:
    for item in focus_paths:
        item = item.replace("\\", "/").rstrip("/")
        if item and (path == item or path.startswith(item + "/")):
            return True
    return False


def build_repo_map(root: Path | str, focus_paths=(), *, max_chars=6000, max_bytes=200_000,
                   max_files=3000) -> dict:
    """Ranked signature map of the repository's source files.

    Returns {"text", "files_total", "files_shown", "skipped": [...]} with at most `max_chars` characters of text.
    """
    root = Path(root)
    files = _source_files(root, max_bytes, max_files)
    parsed: dict[str, tuple[list[Symbol], set[str], list[str]]] = {}
    skipped = []
    for path, text in files.items():
        try:
            parsed[path] = parse(path, text)
        except OutlineUnavailable as exc:
            skipped.append(f"{path}: {exc}")
    defined_in: dict[str, set[str]] = defaultdict(set)
    for path, (symbols, _, _) in parsed.items():
        for symbol in symbols:
            if symbol.exported and symbol.kind not in TEST_CALLS and len(symbol.name) > 2:
                defined_in[symbol.name].add(path)
    known = set(parsed)
    edges: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    used_by: dict[tuple[str, str], int] = defaultdict(int)
    java_index = _java_index(known)
    for path, (_, refs, imports) in parsed.items():
        for spec in imports:
            if path.endswith(".java"):
                targets = _resolve_java_import(spec, java_index)
            else:
                target = _resolve_import(path, spec, known)
                targets = [target] if target else []
            for target in targets:
                if target != path:
                    edges[path][target] += 1.0
        for ident in refs:
            owners = defined_in.get(ident, ())
            for owner in owners:
                if owner != path:
                    edges[path][owner] += 1.0 / math.sqrt(len(owners))
                    used_by[(owner, ident)] += 1
    focused = {path for path in parsed if _focus(path, focus_paths)}
    personal = {path: (50.0 if path in focused else 1.0) for path in parsed}
    rank = _pagerank(sorted(parsed), edges, personal)
    # Task files first, then what they depend on; tests last (they rarely define what other code needs).
    order = sorted(parsed, key=lambda p: (p not in focused, _is_test(p), -rank.get(p, 0.0), p))
    blocks, used = [], 0
    for path in order:
        symbols = parsed[path][0]
        if not symbols:
            continue
        block = [f"{path}"]
        for symbol in symbols:
            if _is_test(path):
                block.append(f"  {symbol.start}-{symbol.end} {symbol.kind} {symbol.name!r}")
                continue
            block.append(f"  {symbol.start}-{symbol.end} {symbol.signature}")
            children = [c for c in symbol.children if c.kind not in ("field", "accessor")] or symbol.children
            members = sorted(children, key=lambda c: (-used_by.get((path, c.name), 0), c.start))[:12]
            block.extend(f"    {c.start}-{c.end} {c.signature}" for c in sorted(members, key=lambda c: c.start))
            if len(children) > 12:
                block.append(f"    … {len(children) - 12} more")
        text = "\n".join(block) + "\n"
        if used + len(text) > max_chars:
            if used + len(block[0]) + 40 > max_chars:
                break
            text = block[0] + f"  … {len(symbols)} symbols (use outline)\n"
        blocks.append(text)
        used += len(text)
    shown = len(blocks)
    body = "".join(blocks)
    header = (f"# Repository map: {shown} of {len(parsed)} source files, most related to this task first. "
              "Line numbers are 1-based; use outline/read_symbol or read_file with a line range.\n")
    return {"text": header + body, "files_total": len(parsed), "files_shown": shown, "skipped": skipped[:20]}


def _is_test(path: str) -> bool:
    lower = path.lower()
    return bool(re.search(r"(^|/)(tests?|__tests__|e2e)/|\.(test|spec)\.[cm]?[jt]sx?$|(^|/)test_[^/]*\.py$", lower))
