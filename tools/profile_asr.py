#!/usr/bin/env python3
"""Verify the optional local faster-whisper base CPU/int8 runtime stays under 2 GB.

This command never downloads a model. Pass an already-local base-model directory
and a representative local audio file after explicitly installing ``.[asr]``.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import platform
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from codex_video_editor.analyze import (
    AnalysisError,
    MediaValidationError,
    local_model_tree_identity,
    sha256_file,
    transcribe_with_local_faster_whisper,
)


DEFAULT_LIMIT_BYTES = 2_000_000_000


def _peak_rss_bytes() -> int:
    """Return process peak resident memory in bytes on supported v1 platforms."""

    if os.name == "nt":
        class ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_ulong),
                ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        process = ctypes.windll.kernel32.GetCurrentProcess()  # type: ignore[attr-defined]
        succeeded = ctypes.windll.psapi.GetProcessMemoryInfo(  # type: ignore[attr-defined]
            process, ctypes.byref(counters), counters.cb
        )
        if not succeeded:
            raise OSError("GetProcessMemoryInfo failed")
        return int(counters.PeakWorkingSetSize)

    import resource

    raw = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    # Darwin reports bytes; Linux and the BSD runners used by CI report KiB.
    return raw if platform.system() == "Darwin" else raw * 1024


def profile_asr(
    model_dir: Path,
    audio: Path,
    *,
    limit_bytes: int = DEFAULT_LIMIT_BYTES,
    transcriber: Callable[..., Mapping[str, Any]] = transcribe_with_local_faster_whisper,
    peak_reader: Callable[[], int] = _peak_rss_bytes,
) -> dict[str, Any]:
    """Run one local transcription and return a machine-readable memory report."""

    if limit_bytes <= 0:
        raise ValueError("limit_bytes must be positive")
    model_dir = model_dir.expanduser().resolve()
    audio = audio.expanduser().resolve()
    if not audio.is_file():
        raise MediaValidationError(f"representative audio file does not exist: {audio}")
    model_identity = local_model_tree_identity(model_dir)
    before = peak_reader()
    transcript = transcriber(
        audio,
        model_path=model_dir,
        model_variant="base",
        _model_identity=model_identity,
    )
    peak = max(before, peak_reader())
    return {
        "schema_version": "1.0",
        "profile": "faster-whisper-base-cpu-int8-batch-1",
        "platform": {
            "system": platform.system(),
            "machine": platform.machine(),
            "python": platform.python_version(),
        },
        "model_tree_sha256": model_identity["tree_sha256"],
        "model_file_count": model_identity["file_count"],
        "audio_sha256": sha256_file(audio),
        "segment_count": len(transcript.get("segments", [])),
        "peak_rss_bytes": peak,
        "limit_bytes": limit_bytes,
        "passed": peak < limit_bytes,
        "downloads_performed": False,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--audio", type=Path, required=True)
    parser.add_argument("--limit-bytes", type=int, default=DEFAULT_LIMIT_BYTES)
    args = parser.parse_args(argv)
    try:
        report = profile_asr(
            args.model_dir,
            args.audio,
            limit_bytes=args.limit_bytes,
        )
    except (AnalysisError, MediaValidationError, OSError, ValueError) as exc:
        print(f"ASR profile failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["passed"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
