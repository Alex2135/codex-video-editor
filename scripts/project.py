#!/usr/bin/env python3
"""Manage reproducible Codex video-editor project state."""

from __future__ import annotations

import sys
from pathlib import Path


SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from codex_video_editor.project import main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(main())
