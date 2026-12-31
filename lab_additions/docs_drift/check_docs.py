"""Fail when Markdown names a function or class that no longer exists in the code.

Scans `name()` references in backticks inside .md files and compares them with
function and class names defined in .py files (via ast). Names on an allowlist
(stdlib or third-party calls you mention on purpose) are ignored.
Usage: python -m docs_drift.check_docs <repo_root> [--allow name ...]
Exit code 1 on drift, so it can fail a CI job.
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

REF = re.compile(r"`([A-Za-z_][A-Za-z0-9_\.]*)\(\)?[^`]*`")
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}


def _files(root: Path, suffix: str):
    for p in root.rglob(f"*{suffix}"):
        if not SKIP_DIRS.intersection(p.parts):
            yield p


def defined_names(root: Path) -> set[str]:
    names: set[str] = set()
    for py in _files(root, ".py"):
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
    return names


def referenced_names(root: Path) -> list[tuple[Path, int, str]]:
    refs = []
    for md in _files(root, ".md"):
        for lineno, line in enumerate(md.read_text(encoding="utf-8").splitlines(), 1):
            for match in REF.finditer(line):
                if "(" not in match.group(0):
                    continue
                refs.append((md, lineno, match.group(1).split(".")[-1]))
    return refs


def find_drift(root: Path, allow: set[str] | None = None):
    allow = allow or set()
    defined = defined_names(root)
    return [(p, n, name) for p, n, name in referenced_names(root)
            if name not in defined and name not in allow]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("root")
    ap.add_argument("--allow", nargs="*", default=[])
    args = ap.parse_args(argv)
    root = Path(args.root)
    drift = find_drift(root, set(args.allow))
    for path, lineno, name in drift:
        print(f"{path.relative_to(root)}:{lineno}: `{name}()` is not defined in the code")
    print(f"{len(drift)} stale reference(s)")
    return 1 if drift else 0


if __name__ == "__main__":
    sys.exit(main())
