"""Make ``open_webui`` importable when running ``pytest backend/tests/db2``."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
