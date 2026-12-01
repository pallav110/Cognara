"""Bootstrap sys.path for jev-luna-nl2sql experiment scripts."""

from __future__ import annotations

import sys
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent
JEV_LUNA_ROOT = _SCRIPTS_DIR.parent
EXPERIMENT_ROOT = JEV_LUNA_ROOT.parent
SHARED_ROOT = EXPERIMENT_ROOT / "shared"

if str(SHARED_ROOT) not in sys.path:
    sys.path.insert(0, str(SHARED_ROOT))
