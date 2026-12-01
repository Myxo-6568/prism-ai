"""PyCharm- and venv-friendly launcher for the Prism browser."""

from __future__ import annotations

import sys
from pathlib import Path

_PROJECT_ROOT = str(Path(__file__).resolve().parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from test import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
