"""The HITL backend: models, schemas, Qdrant store and the API router.

The modules in here historically imported each other as top-level siblings
(`from hitl_models import ...`), which only resolved when `hitl/backend` was
already on `sys.path` -- an ordering dependency that broke a plain
`import hitl.backend.router`. The directory is added to `sys.path` here, once,
so the sibling imports keep working while the package itself stays importable.
"""
import os as _os
import sys as _sys

_backend_dir = _os.path.dirname(_os.path.abspath(__file__))
if _backend_dir not in _sys.path:
    _sys.path.insert(0, _backend_dir)
