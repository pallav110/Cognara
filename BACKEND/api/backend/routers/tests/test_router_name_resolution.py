"""Static check: every name a router uses must be resolvable.

A router can import cleanly and still fail at *call* time, because a name
used only inside a function body is not resolved until the function runs.
`update(ChatSession)` was used in a delete handler with no `update` import --
the module imported fine, the endpoint blew up when a group was deleted.

This walks every function in the routers and resolves the names it uses
against the module's globals and builtins, so an undefined name fails the
suite instead of the request.
"""
from __future__ import annotations

import ast
import builtins
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]
ROUTERS = BACKEND / "routers"

# Names that are provided by the framework at call time.
KNOWN_EXTERNALS = {
    "self", "cls", "__name__", "__file__", "__doc__", "__package__",
    "Request", "Response", "BackgroundTasks", "Depends", "HTTPException",
}


def _module_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(node.name)
        elif isinstance(node, ast.ClassDef):
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
    return names


def _used_names(node: ast.AST) -> set[str]:
    used: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load):
            used.add(child.id)
    return used


def _router_files() -> list[Path]:
    return sorted(p for p in ROUTERS.glob("*.py") if not p.name.startswith("_"))


@pytest.mark.parametrize("path", _router_files(), ids=lambda p: p.name)
def test_router_has_no_undefined_names(path: Path):
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(path))
    module_names = _module_names(tree)
    available = module_names | set(dir(builtins)) | KNOWN_EXTERNALS

    undefined: dict[str, list[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        # A function's own parameters and local bindings are available.
        local = _module_names(ast.Module(body=node.body, type_ignores=[]))
        local |= {
            a.arg for a in ast.walk(node) if isinstance(a, ast.arg)
        }
        for name in sorted(_used_names(node) - local - available):
            undefined.setdefault(name, []).append(node.name)

    assert not undefined, (
        f"{path.name} uses names that are not defined in the module: {undefined}"
    )
