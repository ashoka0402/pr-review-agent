"""Bounded, local AST context extraction; no code execution."""

import ast
from fnmatch import fnmatch
from pathlib import PurePosixPath


def risk_signals(diff, settings):
    flags = []
    if not diff.complete:
        flags.append("Incomplete diff coverage")
    if diff.total_changes >= settings.LARGE_DIFF_THRESHOLD_LINES:
        flags.append("Large pull request")
    for f in diff.file_changes:
        if any(fnmatch(f.filename, p) for p in settings.CRITICAL_FILE_PATTERNS):
            flags.append(f"Critical file: {f.filename}")
    if not any("test" in PurePosixPath(f.filename).name.lower() for f in diff.file_changes):
        flags.append("No changed test files (not a test-coverage measurement)")
    return flags[:50]


def python_context(path, source):
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return {"symbols": [], "imports": [], "calls": []}
    imports, symbols, calls = set(), [], set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(x.name for x in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imports.add(node.module)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            symbols.append(
                {"name": node.name, "line": node.lineno, "end": getattr(node, "end_lineno", node.lineno)}
            )
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                calls.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                calls.add(node.func.attr)
    candidates = []
    for mod in sorted(imports):
        parts = mod.split(".")
        if all(p.isidentifier() for p in parts):
            candidate = "/".join(parts)
            candidates.extend([candidate + ".py", candidate + "/__init__.py"])
    return {
        "symbols": symbols[:100],
        "imports": sorted(imports)[:100],
        "calls": sorted(calls)[:100],
        "candidates": candidates[:100],
    }


def related_candidates(contents):
    result = set()
    for path, source in contents.items():
        if path.endswith(".py"):
            result.update(python_context(path, source).get("candidates", []))
    return sorted(result.difference(contents))
