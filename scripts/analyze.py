#!/usr/bin/env python3
"""Repository wrapper for the installed ``codex-video-analyze`` command."""

from __future__ import annotations

import sys
from pathlib import Path


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = REPOSITORY_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from codex_video_editor.analyze import (  # noqa: E402
    DEFAULT_MAX_SOURCE_SECONDS,
    PYSCENEDETECT_PIN,
    AnalyzeCliDependencies,
    AnalysisError,
    _select_inputs,
    _stable_analysis,
    analyze_music,
    analyze_sources,
    attach_semantic_annotations,
    build_parser,
    main as _package_main,
)
from codex_video_editor.common import (  # noqa: E402
    canonical_json_bytes,
    sha256_bytes,
    write_json,
)
from codex_video_editor.project import (  # noqa: E402
    ProjectError,
    load_inputs_manifest,
    resolve_input_path,
)


def main(argv: list[str] | None = None) -> int:
    """Delegate to the package command while retaining legacy patch points."""

    return _package_main(
        argv,
        dependencies=AnalyzeCliDependencies(
            load_inputs_manifest=load_inputs_manifest,
            resolve_input_path=resolve_input_path,
            analyze_sources=analyze_sources,
            analyze_music=analyze_music,
            attach_semantic_annotations=attach_semantic_annotations,
            canonical_json_bytes=canonical_json_bytes,
            sha256_bytes=sha256_bytes,
            write_json=write_json,
            project_error=ProjectError,
        ),
    )


__all__ = [
    "AnalysisError",
    "DEFAULT_MAX_SOURCE_SECONDS",
    "PYSCENEDETECT_PIN",
    "_select_inputs",
    "_stable_analysis",
    "analyze_music",
    "analyze_sources",
    "attach_semantic_annotations",
    "build_parser",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
