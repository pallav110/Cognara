"""Bootstrap sys.path for join-extraction experiment scripts."""

from __future__ import annotations

import sys
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent
JOIN_ROOT = _SCRIPTS_DIR.parent
EXPERIMENT_ROOT = JOIN_ROOT.parent
SHARED_ROOT = EXPERIMENT_ROOT / "shared"

for path in (SHARED_ROOT, JOIN_ROOT / "lib"):
    token = str(path)
    if token not in sys.path:
        sys.path.insert(0, token)
