"""Backward-compatible imports for the Prism distillation package."""

from __future__ import annotations

import sys
from pathlib import Path

_PROJECT_ROOT = str(Path(__file__).resolve().parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from prism.distill.core import (
    build_summary_html,
    distill_html_to_page,
    extract_text_from_html,
    summarize_text_with_gemini,
)

__all__ = [
    "build_summary_html",
    "distill_html_to_page",
    "extract_text_from_html",
    "summarize_text_with_gemini",
]
