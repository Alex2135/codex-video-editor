#!/usr/bin/env python3
"""Repository wrapper for the installed ``codex-video-storyboard`` command."""

from __future__ import annotations

import sys
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = REPOSITORY_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from codex_video_editor.storyboard import (  # noqa: E402
    StoryboardValidationError,
    build_parser,
    load_storyboard,
    main,
    save_normalized_storyboard,
    write_storyboard_html,
)

__all__ = [
    "StoryboardValidationError",
    "build_parser",
    "load_storyboard",
    "main",
    "save_normalized_storyboard",
    "write_storyboard_html",
]


if __name__ == "__main__":
    raise SystemExit(main())
