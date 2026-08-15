#!/usr/bin/env python3
"""Run the codex-video-editor environment preflight."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from codex_video_editor.doctor import main


if __name__ == "__main__":
    raise SystemExit(main())
