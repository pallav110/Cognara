"""Import this first from join-extraction scripts to set up sys.path."""

from __future__ import annotations

import sys
from pathlib import Path

_JOIN_SCRIPTS = Path(__file__).resolve().parents[1] / "join-extraction" / "scripts"
_JOIN_ROOT = _JOIN_SCRIPTS.parent
_SHARED = _JOIN_ROOT.parent / "shared"

for path in (_SHARED, _JOIN_ROOT / "lib"):
    token = str(path)
    if token not in sys.path:
        sys.path.insert(0, token)
