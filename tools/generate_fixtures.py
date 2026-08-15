#!/usr/bin/env python3
"""Generate small, deterministic media fixtures for integration and manual QC tests.

No fixture is downloaded. Every valid asset is synthesized by the requested
local FFmpeg binary, and the deliberately corrupt asset is a fixed byte string.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Sequence


SCHEMA_VERSION = "1.0"


class FixtureError(RuntimeError):
    """Raised when fixture generation cannot complete safely."""


def _run(args: Sequence[str]) -> None:
    result = subprocess.run(args, capture_output=True, check=False, text=True)
    if result.returncode != 0:
        raise FixtureError(
            f"fixture command failed ({result.returncode}): {' '.join(args)}\n"
            f"{result.stderr[-2000:]}"
        )


def _base(ffmpeg: str, *, force: bool) -> list[str]:
    return [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y" if force else "-n",
    ]


def _video_encoding() -> list[str]:
    return [
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-color_primaries",
        "bt709",
        "-color_trc",
        "bt709",
        "-colorspace",
        "bt709",
        "-an",
        "-movflags",
        "+faststart",
    ]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def generate_fixtures(
    output_dir: Path,
    *,
    ffmpeg: str = "ffmpeg",
    force: bool = False,
) -> dict[str, object]:
    """Generate the v1 mixed-media fixture catalog and return its manifest."""

    ffmpeg_path = shutil.which(ffmpeg)
    if ffmpeg_path is None:
        raise FixtureError(f"FFmpeg executable not found: {ffmpeg}")
    output_dir = output_dir.resolve()
    if output_dir.exists() and any(output_dir.iterdir()) and not force:
        raise FixtureError(
            f"refusing to overwrite non-empty fixture directory: {output_dir}"
        )
    output_dir.mkdir(parents=True, exist_ok=True)
    base = _base(ffmpeg_path, force=force)

    landscape = output_dir / "landscape_24fps.mp4"
    _run(
        [
            *base,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x360:rate=24:duration=4",
            *_video_encoding(),
            str(landscape),
        ]
    )

    portrait = output_dir / "portrait_30fps.mp4"
    _run(
        [
            *base,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=360x640:rate=30:duration=4",
            *_video_encoding(),
            str(portrait),
        ]
    )

    silent = output_dir / "silent_video.mp4"
    _run(
        [
            *base,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=480x270:rate=30:duration=3",
            *_video_encoding(),
            str(silent),
        ]
    )

    music = output_dir / "music.wav"
    _run(
        [
            *base,
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=330:sample_rate=48000:duration=4",
            "-c:a",
            "pcm_s16le",
            str(music),
        ]
    )

    voiceover = output_dir / "voiceover.wav"
    _run(
        [
            *base,
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=190:sample_rate=48000:duration=2",
            "-af",
            "volume=-8dB",
            "-c:a",
            "pcm_s16le",
            str(voiceover),
        ]
    )

    silence = output_dir / "silence.wav"
    _run(
        [
            *base,
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo:d=2",
            "-c:a",
            "pcm_s16le",
            str(silence),
        ]
    )

    ambience = output_dir / "selective_ambience.mp4"
    _run(
        [
            *base,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x240:rate=25:duration=4",
            "-f",
            "lavfi",
            "-i",
            "anoisesrc=color=pink:amplitude=0.03:sample_rate=48000:duration=4:seed=2135",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-colorspace",
            "bt709",
            "-c:a",
            "aac",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-shortest",
            str(ambience),
        ]
    )

    black_freeze = output_dir / "black_and_frozen.mp4"
    _run(
        [
            *base,
            "-f",
            "lavfi",
            "-i",
            "color=c=black:size=640x360:rate=30:duration=1",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:size=640x360:rate=30:duration=2",
            "-filter_complex",
            "[0:v][1:v]concat=n=2:v=1:a=0[v]",
            "-map",
            "[v]",
            *_video_encoding(),
            str(black_freeze),
        ]
    )

    drift = output_dir / "av_drift.mp4"
    _run(
        [
            *base,
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=640x360:rate=30:duration=3",
            "-itsoffset",
            "0.125",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=2.875",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-colorspace",
            "bt709",
            "-c:a",
            "aac",
            "-ar",
            "48000",
            "-ac",
            "2",
            str(drift),
        ]
    )

    corrupt = output_dir / "corrupt_input.mp4"
    if corrupt.exists() and not force:
        raise FixtureError(f"refusing to overwrite fixture: {corrupt}")
    corrupt.write_bytes(b"not-an-ffmpeg-media-file\x00codex-video-editor\n")

    roles = {
        "landscape_24fps.mp4": "mixed FPS and landscape geometry",
        "portrait_30fps.mp4": "portrait geometry",
        "silent_video.mp4": "video with no audio stream",
        "music.wav": "music track",
        "voiceover.wav": "voiceover stand-in",
        "silence.wav": "unexpected-silence fixture",
        "selective_ambience.mp4": "video with selectable natural-sound stand-in",
        "black_and_frozen.mp4": "black and frozen-span detection",
        "av_drift.mp4": "deliberate 125 ms audio start offset",
        "corrupt_input.mp4": "deliberately corrupt media",
    }
    assets = [
        {
            "name": name,
            "purpose": purpose,
            "size_bytes": (output_dir / name).stat().st_size,
            "sha256": _sha256(output_dir / name),
        }
        for name, purpose in sorted(roles.items())
    ]
    manifest: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "generator": "tools/generate_fixtures.py",
        "ffmpeg": ffmpeg_path,
        "assets": assets,
    }
    manifest_path = output_dir / "fixture-manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return manifest


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    try:
        manifest = generate_fixtures(args.output, ffmpeg=args.ffmpeg, force=args.force)
    except (FixtureError, OSError) as exc:
        print(f"fixture generation failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(manifest, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
