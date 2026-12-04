"""Enforce repository architectural and safety invariants via static AST checks."""
from __future__ import annotations

import ast
import inspect
import re
import tomllib
import unittest
from collections.abc import Iterator
from pathlib import Path

from ntu_cool_materials.canvas_client import CanvasClient
from ntu_cool_materials.session_client import CanvasSessionClient


ROOT = Path(__file__).resolve().parents[1]
SRC_PKG = ROOT / "src" / "ntu_cool_materials"
HARDCODED_PIP_RE = re.compile(r"\bpython3?\s+-m\s+pip\b")
COURSE_DIR_PREFIX_RE = re.compile(r"course_\{")
ALLOWED_ORIGIN_EXPRS = {"base_url", "CANVAS_NETLOC", "self.base_url"}
COLLECTION_ENDPOINT_RE = re.compile(
    r"(/api/v1/courses(?:/[^/?]+/(?:files|modules(?:/[^/?]+/items)?|discussion_topics))?|/api/v1/announcements)(?:\?|$)"
)
DUAL_CLIENT_SHARED_METHODS = (
    "list_courses",
    "get_course",
    "list_course_files",
    "list_course_announcements",
    "list_announcements",
    "get_json",
    "list_paginated",
)


def _is_safe_empty_quote_call(node: ast.AST) -> bool:
    """True when node is `urllib.parse.quote(..., safe="")` or `quote(..., safe="")`."""
    if not isinstance(node, ast.Call):
        return False
    func_name = ast.unparse(node.func)
    if func_name not in {"urllib.parse.quote", "quote"}:
        return False
    for kw in node.keywords:
        if kw.arg == "safe" and isinstance(kw.value, ast.Constant) and kw.value.value == "":
            return True
    return False


def _string_fragments(node: ast.AST) -> Iterator[tuple[int, str]]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.lineno, node.value
    elif isinstance(node, ast.JoinedStr):
        joined = "".join(
            v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "{...}"
            for v in node.values
        )
        yield node.lineno, joined


def hardcoded_pip_hints(source: str) -> Iterator[tuple[int, str]]:
    """Flag literal `python -m pip` or `python3 -m pip` in strings/f-strings."""
    for node in ast.walk(ast.parse(source)):
        for lineno, text in _string_fragments(node):
            if HARDCODED_PIP_RE.search(text):
                yield lineno, text.strip()


def hardcoded_course_dir_prefixes(source: str) -> Iterator[tuple[int, str]]:
    """Flag `f"course_{...}"` or `"course_{"` outside Canvas API query params."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.JoinedStr):
            parts = []
            for v in node.values:
                if isinstance(v, ast.Constant) and isinstance(v.value, str):
                    parts.append(v.value)
                elif isinstance(v, ast.FormattedValue):
                    parts.append("{" + ast.unparse(v.value) + "}")
            joined = "".join(parts)
            if COURSE_DIR_PREFIX_RE.search(joined):
                yield node.lineno, joined
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if COURSE_DIR_PREFIX_RE.search(node.value):
                yield node.lineno, node.value


def version_literal_violations(source: str, rel_path: str, pyproject_version: str) -> Iterator[tuple[int, str]]:
    """Ensure __version__ comes only from importlib.metadata and pyproject version is never hardcoded."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__version__":
                    if rel_path != "src/ntu_cool_materials/__init__.py":
                        yield node.lineno, "__version__ assigned outside __init__.py"
                    elif isinstance(node.value, ast.Constant) and node.value.value != "0.0.0+unknown":
                        yield node.lineno, f"Hardcoded __version__ literal {node.value.value!r}"
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if pyproject_version and pyproject_version in node.value and rel_path in {
                "src/ntu_cool_materials/__init__.py",
                "src/ntu_cool_materials/cli.py",
            }:
                yield node.lineno, f"Hardcoded package version {pyproject_version!r}"


def _collect_quoted_vars(scope: ast.AST) -> set[str]:
    quoted_vars: set[str] = set()
    for node in ast.walk(scope):
        if isinstance(node, ast.Assign) and _is_safe_empty_quote_call(node.value):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    quoted_vars.add(target.id)
    return quoted_vars


def _check_joined_str_canvas_ids(node: ast.JoinedStr, quoted_vars: set[str]) -> Iterator[tuple[int, str]]:
    """Inspect f-strings referencing `/courses/` or `/api/v1/` for unquoted path interpolations."""
    raw_literals = "".join(
        v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)
    )
    if "/courses/" not in raw_literals and "/api/v1/" not in raw_literals:
        return

    seen_query = False
    seen_path_marker = False
    for part in node.values:
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            if "?" in part.value:
                seen_query = True
            if "/courses/" in part.value or "/api/v1/" in part.value:
                seen_path_marker = True
        elif isinstance(part, ast.FormattedValue):
            if seen_query:
                continue
            expr_src = ast.unparse(part.value)
            if not seen_path_marker and expr_src in ALLOWED_ORIGIN_EXPRS:
                continue
            if _is_safe_empty_quote_call(part.value):
                continue
            if isinstance(part.value, ast.Name) and part.value.id in quoted_vars:
                continue
            yield node.lineno, f"Unquoted Canvas path interpolation {{{expr_src}}}"


def unquoted_canvas_path_ids(source: str) -> Iterator[tuple[int, str]]:
    """Flag unquoted interpolations inside Canvas API/web path f-strings."""
    tree = ast.parse(source)
    seen: set[tuple[int, str]] = set()
    scopes: list[ast.AST] = [tree]
    scopes.extend(
        n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    )
    # Check deepest function scopes first, then module level.
    for scope in reversed(scopes):
        quoted_vars = _collect_quoted_vars(scope)
        for node in ast.walk(scope):
            if isinstance(node, ast.JoinedStr):
                for item in _check_joined_str_canvas_ids(node, quoted_vars):
                    if item not in seen:
                        seen.add(item)
                        yield item


def _has_origin_guarded_auth(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for node in ast.walk(func):
        if isinstance(node, ast.If):
            test_src = ast.unparse(node.test)
            if "_is_canvas_origin" in test_src:
                return True
    return False


def forbidden_urlopen_and_auth_and_pagination(source: str, rel_path: str) -> Iterator[tuple[int, str]]:
    """Enforce no bare urlopen, origin-guarded Authorization headers, and paginated list calls."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        # 1. Bare urlopen outside update_check.py
        if isinstance(node, ast.Call):
            fn_name = ast.unparse(node.func)
            if (fn_name == "urlopen" or fn_name.endswith(".urlopen")) and rel_path != "src/ntu_cool_materials/update_check.py":
                yield node.lineno, f"Bare {fn_name}() call outside update_check.py"

            # 3. Collection endpoints must use list_paginated, not get_json
            if (
                fn_name.endswith(".get_json") or fn_name == "get_json"
            ) and rel_path in {
                "src/ntu_cool_materials/canvas_client.py",
                "src/ntu_cool_materials/session_client.py",
                "src/ntu_cool_materials/course_pipeline.py",
                "src/ntu_cool_materials/sync.py",
                "src/ntu_cool_materials/announcements.py",
            }:
                if node.args:
                    arg0 = node.args[0]
                    path_str = ""
                    if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                        path_str = arg0.value
                    elif isinstance(arg0, ast.JoinedStr):
                        path_str = "".join(
                            v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "X"
                            for v in arg0.values
                        )
                    if COLLECTION_ENDPOINT_RE.search(path_str):
                        yield node.lineno, f"Collection endpoint {path_str!r} called via get_json instead of list_paginated"

        # 2. Authorization header assignment must live only in origin-guarded canvas_client methods
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.slice, ast.Constant)
                    and isinstance(target.slice.value, str)
                    and target.slice.value.lower() == "authorization"
                ):
                    if rel_path != "src/ntu_cool_materials/canvas_client.py":
                        yield node.lineno, "Authorization header set outside canvas_client.py"

    if rel_path == "src/ntu_cool_materials/canvas_client.py":
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                sets_auth = any(
                    isinstance(sub, ast.Assign)
                    and any(
                        isinstance(t, ast.Subscript)
                        and isinstance(t.slice, ast.Constant)
                        and isinstance(t.slice.value, str)
                        and t.slice.value.lower() == "authorization"
                        for t in sub.targets
                    )
                    for sub in ast.walk(node)
                )
                if sets_auth and not _has_origin_guarded_auth(node):
                    yield node.lineno, f"{node.name} sets Authorization without _is_canvas_origin guard"


def _package_sources() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for path in sorted(SRC_PKG.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        out.append((rel, path.read_text(encoding="utf-8")))
    return out


class RepoInvariantTests(unittest.TestCase):
    def test_no_hardcoded_python_pip_hints(self) -> None:
        violations: list[str] = []
        for rel, src in _package_sources():
            if rel == "src/ntu_cool_materials/console.py":
                continue
            for line, snippet in hardcoded_pip_hints(src):
                violations.append(f"{rel}:{line}: {snippet}")
        self.assertFalse(violations, "\n".join(violations))

    def test_no_hardcoded_course_dir_prefixes(self) -> None:
        allowlist = {
            "src/ntu_cool_materials/canvas_client.py",
            "src/ntu_cool_materials/session_client.py",
        }
        violations: list[str] = []
        by_rel = dict(_package_sources())
        for rel, src in by_rel.items():
            if rel in allowlist:
                continue
            for line, snippet in hardcoded_course_dir_prefixes(src):
                violations.append(f"{rel}:{line}: {snippet}")
        self.assertFalse(violations, "\n".join(violations))
        for rel in (
            "src/ntu_cool_materials/sync.py",
            "src/ntu_cool_materials/announcements.py",
            "src/ntu_cool_materials/course_pipeline.py",
        ):
            self.assertIn("course_directory_name", by_rel[rel], f"{rel} must use course_directory_name")

    def test_version_single_source_of_truth(self) -> None:
        pyproject_version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
        violations: list[str] = []
        for rel, src in _package_sources():
            for line, msg in version_literal_violations(src, rel, pyproject_version):
                violations.append(f"{rel}:{line}: {msg}")
        self.assertFalse(violations, "\n".join(violations))

    def test_canvas_path_ids_are_url_quoted(self) -> None:
        violations: list[str] = []
        for rel, src in _package_sources():
            for line, msg in unquoted_canvas_path_ids(src):
                violations.append(f"{rel}:{line}: {msg}")
        self.assertFalse(violations, "\n".join(violations))

    def test_urlopen_auth_and_pagination_invariants(self) -> None:
        violations: list[str] = []
        for rel, src in _package_sources():
            for line, msg in forbidden_urlopen_and_auth_and_pagination(src, rel):
                violations.append(f"{rel}:{line}: {msg}")
        self.assertFalse(violations, "\n".join(violations))

    def test_dual_client_interface_parity(self) -> None:
        for method_name in DUAL_CLIENT_SHARED_METHODS:
            with self.subTest(method=method_name):
                sig_token = inspect.signature(getattr(CanvasClient, method_name))
                sig_session = inspect.signature(getattr(CanvasSessionClient, method_name))
                params_token = [
                    (p.name, p.kind, p.default)
                    for p in sig_token.parameters.values()
                ]
                params_session = [
                    (p.name, p.kind, p.default)
                    for p in sig_session.parameters.values()
                ]
                self.assertEqual(params_token, params_session)

    def test_ast_checks_catch_synthetic_violations(self) -> None:
        self.assertEqual(
            [line for line, _ in hardcoded_pip_hints('msg = "Run python -m pip install x"')],
            [1],
        )
        self.assertEqual(
            [line for line, _ in hardcoded_course_dir_prefixes('d = out / f"course_{cid}"')],
            [1],
        )
        self.assertEqual(
            [line for line, _ in version_literal_violations('__version__ = "9.9.9"', "src/ntu_cool_materials/__init__.py", "1.1.0")],
            [1],
        )
        self.assertEqual(
            [line for line, _ in unquoted_canvas_path_ids('u = f"/api/v1/courses/{course_id}/files"')],
            [1],
        )
        self.assertEqual(
            list(unquoted_canvas_path_ids(
                'def f(cid):\n    q = urllib.parse.quote(str(cid), safe="")\n    return f"/api/v1/courses/{q}/files"\n'
            )),
            [],
        )
        self.assertEqual(
            [line for line, _ in forbidden_urlopen_and_auth_and_pagination(
                'import urllib.request\nurllib.request.urlopen("https://example.com")',
                "src/ntu_cool_materials/cli.py",
            )],
            [2],
        )
        self.assertEqual(
            [line for line, _ in forbidden_urlopen_and_auth_and_pagination(
                'headers["Authorization"] = "Bearer x"',
                "src/ntu_cool_materials/session_client.py",
            )],
            [1],
        )
        self.assertEqual(
            [line for line, _ in forbidden_urlopen_and_auth_and_pagination(
                'client.get_json(f"/api/v1/courses/{q}/files")',
                "src/ntu_cool_materials/sync.py",
            )],
            [1],
        )
