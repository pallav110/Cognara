"""Root conftest — adds backend/ to sys.path so all nlsql.agent_core.* imports resolve."""
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))
