"""Standalone runner for comparing and syncing Prism SQLite/files with cloud backup."""

from __future__ import annotations

import sys
from pathlib import Path

_PACKAGE_PARENT = str(Path(__file__).resolve().parents[1])
if _PACKAGE_PARENT not in sys.path:
    sys.path.insert(0, _PACKAGE_PARENT)

from prism.storage.s3_sync import main

if __name__ == "__main__":
    raise SystemExit(main())
