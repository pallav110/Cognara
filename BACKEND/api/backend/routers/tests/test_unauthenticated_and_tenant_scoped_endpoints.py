"""Regression tests: the KB and request-log surfaces must be authenticated and
tenant-scoped.

Two findings, both confirmed by the audit's adversarial verifiers:

1. **AUTH-006** — `GET /kb/run-pipeline`, `GET /kb/run-pipeline-with-stats`
   and all fourteen `GET /test/agent*` endpoints had **no auth dependency
   at all**. An anonymous caller could drive the KB pipeline against the
   company's databases and read the results.

2. **AUTH-003** — `admin` is a *per-tenant* role, so a company admin is a
   real caller of `GET /request-logs`. The company filter was optional, so
   a company admin could read every tenant's request logs -- which carry
   the query text and the captured input/output of each request.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]
ROUTERS = BACKEND / "routers"

AUTH_MARKERS = (
    "get_current_user",
    "require_admin",
    "require_superadmin",
    "require_doc_intel",
    "Depends(",
)


def _router_level_auth(src: str) -> bool:
    """True when the router itself declares an auth dependency.

    A router-level `dependencies=[Depends(require_admin)]` protects every
    route it registers, so a per-function check would miss it.
    """
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not (isinstance(node.func, ast.Name) and node.func.id == "APIRouter"):
            continue
        for kw in node.keywords:
            if kw.arg != "dependencies":
                continue
            if "require_admin" in ast.get_source_segment(src, kw.value) or "":
                return True
    return False


def _routes(path: Path) -> list[tuple[str, str, str, str]]:
    """(method, path, function name, function source) for each route."""
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for deco in node.decorator_list:
            if not (isinstance(deco, ast.Call) and isinstance(deco.func, ast.Attribute)):
                continue
            if deco.func.attr not in {"get", "post", "put", "patch", "delete"}:
                continue
            path_value = None
            for kw in deco.keywords:
                if kw.arg == "path" and isinstance(kw.value, ast.Constant):
                    path_value = kw.value.value
            if path_value is None and deco.args and isinstance(deco.args[0], ast.Constant):
                path_value = deco.args[0].value
            if path_value is None:
                continue
            body = ast.get_source_segment(src, node) or ""
            out.append((deco.func.attr.upper(), path_value, node.name, body))
    return out


@pytest.mark.parametrize(
    "module",
    ["kb_creator.py", "kb_testing.py"],
    ids=["kb_creator", "kb_testing"],
)
def test_no_kb_endpoint_is_unauthenticated(module):
    """Every KB endpoint must require a session."""
    src = (ROUTERS / module).read_text(encoding="utf-8")
    router_gated = _router_level_auth(src)
    unauth = [
        (method, path, name)
        for method, path, name, body in _routes(ROUTERS / module)
        if not router_gated
        and not any(marker in body for marker in AUTH_MARKERS)
    ]
    assert not unauth, (
        f"{module} exposes endpoints with no auth dependency: {unauth}"
    )


def test_kb_testing_router_requires_admin():
    """The testing router is gated at the router level."""
    src = (ROUTERS / "kb_testing.py").read_text(encoding="utf-8")
    assert "require_admin" in src
    assert "dependencies=[Depends(require_admin)]" in src


@pytest.mark.parametrize(
    "path",
    ["/run-pipeline", "/run-pipeline-with-stats"],
    ids=["run-pipeline", "run-pipeline-with-stats"],
)
def test_the_pipeline_runners_require_admin(path):
    routes = {p: (m, n, b) for m, p, n, b in _routes(ROUTERS / "kb_creator.py")}
    assert path in routes, f"{path} was not found"
    method, name, body = routes[path]
    assert "require_admin" in body, f"{path} must require an admin session"


def test_request_logs_are_tenant_scoped():
    src = (ROUTERS / "request_logs.py").read_text(encoding="utf-8")
    assert "RequestLifecycleLog.company_code == caller_company" in src, (
        "the request-log queries must be scoped to the caller's company"
    )
    assert "is_platform_admin" in src, (
        "only a platform superadmin may read across tenants"
    )


def test_request_logs_reject_a_caller_with_no_company():
    src = (ROUTERS / "request_logs.py").read_text(encoding="utf-8")
    assert "A company scope is required" in src, (
        "a caller with no company must be refused, not shown every tenant"
    )
