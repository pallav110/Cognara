"""Enforce import boundaries for the isolated simple_nlsql package."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SIMPLE_NLSQL_ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_IMPORT_PREFIXES = (
    "nlsql.agent_core.kb_adapter",
    "nlsql.supervisor.grounding_node",
    "nlsql.supervisor.planner",
    "nlsql.supervisor.phase3_assembler",
    "nlsql.supervisor.phase5_sql_gen",
)

FORBIDDEN_MODULE_KEYWORDS = (
    "qdrant",
    "networkx",
    "graph_join_planner",
)


def _iter_imports(path: Path) -> list[tuple[str, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imports: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(("import", alias.name))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for alias in node.names:
                full_name = f"{module}.{alias.name}" if module else alias.name
                imports.append(("from", full_name))
    return imports


def test_simple_nlsql_does_not_import_forbidden_modules():
    violations: list[str] = []
    for path in sorted(SIMPLE_NLSQL_ROOT.rglob("*.py")):
        if path.name == "test_import_boundary.py":
            continue
        for kind, module_name in _iter_imports(path):
            normalized = module_name.strip()
            if any(
                normalized == prefix or normalized.startswith(f"{prefix}.")
                for prefix in FORBIDDEN_IMPORT_PREFIXES
            ):
                violations.append(f"{path.relative_to(SIMPLE_NLSQL_ROOT)}: {kind} {module_name}")
                continue
            lowered = normalized.lower()
            if any(keyword in lowered for keyword in FORBIDDEN_MODULE_KEYWORDS):
                violations.append(f"{path.relative_to(SIMPLE_NLSQL_ROOT)}: {kind} {module_name}")

    assert not violations, "Forbidden imports detected:\n" + "\n".join(violations)
