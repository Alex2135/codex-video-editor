"""Compile a versioned JSON timeline into deterministic FFmpeg renders."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from .common import DataError, sha256_file, write_json
from .models import TRACK_KINDS, ValidationError, validate_timeline as validate_timeline_model
from .project import (
    ProjectError,
    load_inputs_manifest,
    load_revision,
    load_revision_brief,
    require_approval,
    require_master_eligible,
    resolve_input_path,
    utc_now,
)


LOUDNESS_RE = re.compile(r"\{\s*\"input_i\".*?\}", re.DOTALL)
FFMPEG_MAJOR_RE = re.compile(r"\bffmpeg version\s+(\d+)")


class RenderError(RuntimeError):
    """Raised when a timeline cannot be rendered safely."""


@dataclass(frozen=True)
class RenderProfile:
    name: str
    width: int
    height: int
    video_bitrate: str
    audio_bitrate: str = "192k"


def _load_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RenderError(f"cannot read JSON artifact {path}: {exc}") from exc


def _fraction(value: Any) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and "/" in value:
        numerator, denominator = value.split("/", 1)
        return float(numerator) / float(denominator)
    return float(value)


def validate_timeline(data: dict[str, Any], project_dir: Path) -> dict[str, Any]:
    """Validate the canonical input-id timeline against current source hashes."""

    try:
        manifest = load_inputs_manifest(project_dir, verify_files=True)
        known_inputs = {item["input_id"]: item for item in manifest["inputs"]}
        selected_revision = data.get("revision")
        brief, _, _ = load_revision_brief(
            project_dir,
            selected_revision if isinstance(selected_revision, str) else None,
        )
        return validate_timeline_model(
            data,
            known_inputs=known_inputs,
            max_duration_us=int(brief["deliverable"]["max_duration_us"]),
            output_fps=str(brief["deliverable"]["fps"]),
        )
    except (ProjectError, ValidationError, KeyError, TypeError, ValueError) as exc:
        raise RenderError(str(exc)) from exc


def profile_for(brief: dict[str, Any], name: str) -> RenderProfile:
    deliverable = brief["deliverable"]
    master_w = int(deliverable["width"])
    master_h = int(deliverable["height"])
    if name == "master":
        if max(master_w, master_h) > 1920 or min(master_w, master_h) > 1080:
            raise RenderError("v1 master output is limited to 1080p")
        return RenderProfile("master", master_w, master_h, "8M")
    if name != "preview":
        raise RenderError("profile must be preview or master")
    long_edge = max(master_w, master_h)
    scale = min(1.0, 1280 / long_edge)
    width = max(2, int(master_w * scale) // 2 * 2)
    height = max(2, int(master_h * scale) // 2 * 2)
    return RenderProfile("preview", width, height, "2M", "128k")


def _video_filter(index: int, clip: dict[str, Any], profile: RenderProfile, fps: str) -> str:
    start = clip["source_start_us"] / 1_000_000
    source_duration = clip["source_duration_us"] / 1_000_000
    output_duration = clip.get(
        "output_duration_us", clip["source_duration_us"]
    ) / 1_000_000
    speed = clip.get("speed", {"num": 1, "den": 1})
    numerator = int(speed["num"])
    denominator = int(speed["den"])
    timing = "setpts=PTS-STARTPTS"
    if (numerator, denominator) != (1, 1):
        timing = f"setpts=(PTS-STARTPTS)*{denominator}/{numerator}"
    transform = clip.get("transform", {})
    mode = transform.get("mode", "contain")
    if mode == "crop":
        focal_x = min(1.0, max(0.0, float(transform.get("focal_x", 0.5))))
        focal_y = min(1.0, max(0.0, float(transform.get("focal_y", 0.5))))
        geometry = (
            f"scale={profile.width}:{profile.height}:force_original_aspect_ratio=increase,"
            f"crop={profile.width}:{profile.height}:"
            f"x='max(0,min(iw-ow,(iw-ow)*{focal_x:.6f}))':"
            f"y='max(0,min(ih-oh,(ih-oh)*{focal_y:.6f}))'"
        )
    else:
        geometry = (
            f"scale={profile.width}:{profile.height}:force_original_aspect_ratio=decrease,"
            f"pad={profile.width}:{profile.height}:(ow-iw)/2:(oh-ih)/2:black"
        )
    return (
        f"[{index}:v:0]trim=start={start:.6f}:duration={source_duration:.6f},{timing},"
        f"{geometry},fps={fps},trim=duration={output_duration:.6f},"
        "setpts=PTS-STARTPTS,setsar=1,format=yuv420p,"
        "setparams=range=limited:color_primaries=bt709:color_trc=bt709:colorspace=bt709"
        f"[v{index}]"
    )


def _audio_filter(index: int, clip: dict[str, Any], label: str, kind: str) -> str:
    start = clip["source_start_us"] / 1_000_000
    duration = clip["source_duration_us"] / 1_000_000
    delay_ms = round(clip["timeline_start_us"] / 1000)
    gain = float(clip.get("gain_db", 0.0))
    default_fade_us = 50_000
    fade_in_us = int(clip.get("fade_in_us", default_fade_us))
    fade_out_us = int(clip.get("fade_out_us", default_fade_us))
    if kind == "ambience" and not (50_000 <= fade_in_us <= 100_000):
        raise RenderError("ambience fade_in_us must be between 50000 and 100000")
    if kind == "ambience" and not (50_000 <= fade_out_us <= 100_000):
        raise RenderError("ambience fade_out_us must be between 50000 and 100000")
    fade_in = min(duration, max(0.0, fade_in_us / 1_000_000))
    fade_out = min(duration, max(0.0, fade_out_us / 1_000_000))
    fade_out_start = max(0.0, duration - fade_out)
    return (
        f"[{index}:a:0]atrim=start={start:.6f}:duration={duration:.6f},asetpts=PTS-STARTPTS,"
        "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
        f"volume={gain:.3f}dB,afade=t=in:st=0:d={fade_in:.6f},"
        f"afade=t=out:st={fade_out_start:.6f}:d={fade_out:.6f},"
        f"adelay={delay_ms}|{delay_ms}[{label}]"
    )


def compile_filtergraph(
    timeline: dict[str, Any],
    profile: RenderProfile,
    fps: str,
    *,
    input_paths: Mapping[str, Path],
    normalization: dict[str, Any] | None,
) -> tuple[list[Path], str, str, str]:
    """Return ordered inputs, filtergraph, video label, and audio label."""

    inputs: list[Path] = []
    video_clips: list[tuple[int, dict[str, Any], str]] = []
    audio_by_kind: dict[str, list[tuple[int, dict[str, Any], str]]] = {
        kind: [] for kind in TRACK_KINDS if kind != "video"
    }
    filters: list[str] = []
    for track in timeline["tracks"]:
        for clip in track.get("clips", []):
            index = len(inputs)
            try:
                inputs.append(input_paths[clip["input_id"]])
            except KeyError as exc:
                raise RenderError(f"unresolved input_id: {clip.get('input_id')}") from exc
            if track["kind"] == "video":
                filters.append(_video_filter(index, clip, profile, fps))
                video_clips.append((index, clip, f"v{index}"))
            else:
                label = f"a{index}"
                filters.append(_audio_filter(index, clip, label, track["kind"]))
                audio_by_kind[track["kind"]].append((index, clip, label))
    current_label = video_clips[0][2]
    current_duration = video_clips[0][1].get(
        "output_duration_us", video_clips[0][1]["source_duration_us"]
    ) / 1_000_000
    for sequence_index, (_, clip, next_label) in enumerate(video_clips[1:], 1):
        previous_clip = video_clips[sequence_index - 1][1]
        transition = previous_clip.get("transition_out", {"type": "cut", "duration_us": 0})
        transition_type = transition.get("type", "cut")
        output_label = f"vseq{sequence_index}"
        if transition_type == "cut":
            filters.append(f"[{current_label}][{next_label}]concat=n=2:v=1:a=0[{output_label}]")
            current_duration += clip.get(
                "output_duration_us", clip["source_duration_us"]
            ) / 1_000_000
        else:
            transition_duration = transition["duration_us"] / 1_000_000
            xfade_name = "fadeblack" if transition_type == "fade" else "fade"
            offset = current_duration - transition_duration
            filters.append(
                f"[{current_label}][{next_label}]xfade=transition={xfade_name}:"
                f"duration={transition_duration:.6f}:offset={offset:.6f}[{output_label}]"
            )
            current_duration += (
                clip.get("output_duration_us", clip["source_duration_us"])
                / 1_000_000
                - transition_duration
            )
        current_label = output_label
    filters.append(f"[{current_label}]null[vout]")
    kind_labels: dict[str, str] = {}
    for kind, items in audio_by_kind.items():
        if not items:
            continue
        labels = "".join(f"[{label}]" for _, _, label in items)
        out = f"{kind}_mix"
        filters.append(f"{labels}amix=inputs={len(items)}:duration=longest:normalize=0[{out}]")
        kind_labels[kind] = out
    if "music" in kind_labels and "voiceover" in kind_labels:
        voiceover_label = kind_labels["voiceover"]
        # Keep separate control and audible branches, and keep the control branch
        # alive so the music resumes after the voiceover stream reaches EOF.
        filters.append(
            f"[{voiceover_label}]asplit=2[voiceover_sidechain_input][voiceover_program]"
        )
        filters.append(
            f"[voiceover_sidechain_input]apad=whole_dur={current_duration:.6f},"
            f"atrim=duration={current_duration:.6f}[voiceover_sidechain]"
        )
        filters.append(
            f"[{kind_labels['music']}][voiceover_sidechain]"
            "sidechaincompress=threshold=0.05:ratio=8:attack=20:release=400[ducked_music]"
        )
        kind_labels["music"] = "ducked_music"
        kind_labels["voiceover"] = "voiceover_program"
    all_audio = [kind_labels[kind] for kind in ("music", "voiceover", "ambience", "sfx") if kind in kind_labels]
    if all_audio:
        labels = "".join(f"[{label}]" for label in all_audio)
        filters.append(f"{labels}amix=inputs={len(all_audio)}:duration=longest:normalize=0[mixraw]")
        filters.append(
            f"[mixraw]apad=whole_dur={current_duration:.6f},"
            f"atrim=duration={current_duration:.6f}[premaster]"
        )
    else:
        duration = current_duration
        filters.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={duration:.6f}[premaster]")
    target_i = float(timeline.get("mix", {}).get("target_lufs", -14.0))
    target_tp = float(timeline.get("mix", {}).get("true_peak_dbtp", -1.0))
    if normalization:
        filters.append(
            "[premaster]loudnorm="
            f"I={target_i}:LRA=11:TP={target_tp}:linear=true:"
            f"measured_I={normalization['input_i']}:"
            f"measured_LRA={normalization['input_lra']}:"
            f"measured_TP={normalization['input_tp']}:"
            f"measured_thresh={normalization['input_thresh']}:"
            f"offset={normalization['target_offset']},aresample=48000[aout]"
        )
    else:
        filters.append("[premaster]anull[aout]")
    return inputs, ";".join(filters), "vout", "aout"


def _ffmpeg_inputs(inputs: Sequence[Path]) -> list[str]:
    args: list[str] = []
    for path in inputs:
        args.extend(["-i", str(path)])
    return args


def _filtergraph_file_args(ffmpeg: str, graph_path: Path) -> list[str]:
    """Return a compatible file-backed complex-filter option.

    FFmpeg 7 introduced generic option-file indirection and deprecated
    ``-filter_complex_script`` in favor of ``-/filter_complex``; FFmpeg 9
    removed the legacy spelling.  Older v1-compatible builds still need the
    legacy option.  Unknown version strings use the universally supported
    inline form as a safe fallback.
    """

    version = _ffmpeg_version(ffmpeg)
    match = FFMPEG_MAJOR_RE.search(version or "")
    if match is None:
        return ["-filter_complex", graph_path.read_text(encoding="utf-8")]
    if int(match.group(1)) >= 7:
        return ["-/filter_complex", str(graph_path)]
    return ["-filter_complex_script", str(graph_path)]


def _measure_loudness(
    ffmpeg: str,
    inputs: Sequence[Path],
    filtergraph: str,
    audio_label: str,
    target_i: float,
    target_tp: float,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="codex-video-editor-") as temp_dir:
        graph_path = Path(temp_dir) / "measure.ffgraph"
        measurement_graph = filtergraph.replace(f"[{audio_label}]", "[measure_in]", 1)
        measurement_graph += f";[measure_in]loudnorm=I={target_i}:LRA=11:TP={target_tp}:print_format=json[measure]"
        graph_path.write_text(measurement_graph, encoding="utf-8")
        args = [
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            *_ffmpeg_inputs(inputs),
            *_filtergraph_file_args(ffmpeg, graph_path),
            "-map",
            "[vout]",
            "-map",
            "[measure]",
            "-f",
            "null",
            os.devnull,
        ]
        result = subprocess.run(args, capture_output=True, check=False, text=True, encoding="utf-8")
    if result.returncode != 0:
        raise RenderError(f"loudness measurement failed: {result.stderr[-2000:]}")
    matches = LOUDNESS_RE.findall(result.stderr)
    if not matches:
        raise RenderError("loudnorm did not emit a measurement block")
    return json.loads(matches[-1])


def _usable_loudness_measurement(measurement: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return a finite loudnorm measurement, or ``None`` for digital silence.

    FFmpeg represents the integrated loudness and threshold of an all-silent
    program as ``-inf``.  Those values are valid measurement results but are
    outside the accepted range of loudnorm's second-pass ``measured_*``
    options.  In that case the deterministic silent AAC bed should pass
    through unchanged instead of making the entire video render fail.
    """

    required = (
        "input_i",
        "input_lra",
        "input_tp",
        "input_thresh",
        "target_offset",
    )
    try:
        finite = all(math.isfinite(float(measurement[field])) for field in required)
    except (KeyError, TypeError, ValueError):
        return None
    return dict(measurement) if finite else None


def calculate_crop(
    source_width: int,
    source_height: int,
    output_width: int,
    output_height: int,
    focal_x: float = 0.5,
    focal_y: float = 0.5,
) -> dict[str, int]:
    """Calculate the static cover-scale crop used by the FFmpeg graph.

    This helper makes focal-anchor behavior independently testable. FFmpeg
    performs the equivalent calculation at render time so sample-aspect-ratio
    metadata is handled by the decoder before the crop is applied.
    """

    dimensions = (source_width, source_height, output_width, output_height)
    if any(isinstance(value, bool) or not isinstance(value, int) or value <= 0 for value in dimensions):
        raise RenderError("crop dimensions must be positive integers")
    focal_x = min(1.0, max(0.0, float(focal_x)))
    focal_y = min(1.0, max(0.0, float(focal_y)))
    scale = max(output_width / source_width, output_height / source_height)
    scaled_width = max(output_width, math.ceil(source_width * scale))
    scaled_height = max(output_height, math.ceil(source_height * scale))
    return {
        "scaled_width": scaled_width,
        "scaled_height": scaled_height,
        "crop_x": round((scaled_width - output_width) * focal_x),
        "crop_y": round((scaled_height - output_height) * focal_y),
        "crop_width": output_width,
        "crop_height": output_height,
    }


def _ffmpeg_version(ffmpeg: str) -> str | None:
    result = subprocess.run(
        [ffmpeg, "-version"], capture_output=True, check=False, text=True, encoding="utf-8"
    )
    if result.returncode != 0 or not result.stdout:
        return None
    return result.stdout.splitlines()[0].strip()


def render(
    project_dir: Path,
    revision: str,
    profile_name: str,
    *,
    ffmpeg: str = "ffmpeg",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Render a preview or approval-gated master from a project revision."""

    project_dir = project_dir.resolve()
    revision_dir = project_dir / "revisions" / revision
    timeline_path = revision_dir / "timeline.json"
    timeline_data = _load_json(timeline_path)
    try:
        revision_manifest = load_revision(project_dir, revision)
        brief, brief_digest, brief_path = load_revision_brief(
            project_dir, revision, revision_manifest=revision_manifest
        )
        timeline_descriptor = revision_manifest["artifacts"].get("timeline")
        if not timeline_descriptor:
            raise RenderError("timeline is not registered in revision.json")
        if timeline_descriptor["sha256"] != sha256_file(timeline_path):
            raise RenderError("timeline content does not match revision.json")
        if profile_name == "preview":
            require_approval(project_dir, revision, "narrative")
            require_approval(project_dir, revision, "storyboard")
        elif profile_name == "master":
            require_master_eligible(project_dir, revision)
    except (ProjectError, DataError) as exc:
        raise RenderError(str(exc)) from exc
    timeline = validate_timeline(timeline_data, project_dir)
    if timeline.get("revision") != revision:
        raise RenderError(f"timeline revision must equal {revision!r}")
    profile = profile_for(brief, profile_name)
    fps = str(brief["deliverable"]["fps"])
    manifest = load_inputs_manifest(project_dir, verify_files=True)
    input_paths = {
        item["input_id"]: resolve_input_path(
            project_dir, item["input_id"], verify_hash=False, manifest=manifest
        )
        for item in manifest["inputs"]
    }
    inputs, graph, video_label, audio_label = compile_filtergraph(
        timeline,
        profile,
        fps,
        input_paths=input_paths,
        normalization=None,
    )
    target_i = float(timeline.get("mix", {}).get("target_lufs", -14.0))
    target_tp = float(timeline.get("mix", {}).get("true_peak_dbtp", -1.0))
    measured = (
        None
        if dry_run
        else _measure_loudness(ffmpeg, inputs, graph, audio_label, target_i, target_tp)
    )
    measurement = None if measured is None else _usable_loudness_measurement(measured)
    inputs, graph, video_label, audio_label = compile_filtergraph(
        timeline,
        profile,
        fps,
        input_paths=input_paths,
        normalization=measurement,
    )
    render_dir = project_dir / "renders" / revision / profile_name
    render_dir.mkdir(parents=True, exist_ok=True)
    output = revision_dir / ("preview.mp4" if profile_name == "preview" else "master.mp4")
    if output.exists():
        raise RenderError(f"refusing to overwrite existing render: {output}")
    graph_path = render_dir / "filtergraph.txt"
    graph_path.write_text(graph, encoding="utf-8")
    ffmpeg_path = shutil.which(ffmpeg) or ffmpeg
    args = [
        ffmpeg_path,
        "-hide_banner",
        "-nostdin",
        "-n",
        *_ffmpeg_inputs(inputs),
        *_filtergraph_file_args(ffmpeg_path, graph_path),
        "-map",
        f"[{video_label}]",
        "-map",
        f"[{audio_label}]",
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-b:v",
        profile.video_bitrate,
        "-pix_fmt",
        "yuv420p",
        "-x264-params",
        "colorprim=bt709:transfer=bt709:colormatrix=bt709:fullrange=off",
        "-color_primaries",
        "bt709",
        "-color_trc",
        "bt709",
        "-colorspace",
        "bt709",
        "-r",
        fps,
        "-c:a",
        "aac",
        "-b:a",
        profile.audio_bitrate,
        "-ar",
        "48000",
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        "-map_metadata",
        "-1",
        "-shortest",
        str(output),
    ]
    lock = {
        "schema_version": "1.0",
        "profile": profile_name,
        "output": str(output),
        "arguments": args,
        "filtergraph_path": str(graph_path),
        "loudness_measurement": measurement,
        "timeline_sha256": sha256_file(timeline_path),
        "brief_path": brief_path.relative_to(project_dir).as_posix(),
        "brief_sha256": brief_digest,
        "toolchain_lock_sha256": sha256_file(project_dir / "toolchain-lock.json"),
        "input_manifest_path": "inputs.json",
        "input_manifest_sha256": sha256_file(project_dir / "inputs.json"),
        "source_sha256": {item["input_id"]: item["sha256"] for item in manifest["inputs"]},
        "implementation_sha256": sha256_file(Path(__file__)),
        "ffmpeg_version": _ffmpeg_version(ffmpeg_path),
        "started_at": utc_now(),
        "completed_at": None,
        "output_sha256": None,
    }
    write_json(render_dir / "render-lock.json", lock)
    if dry_run:
        return lock
    result = subprocess.run(args, capture_output=True, check=False, text=True, encoding="utf-8")
    (render_dir / "ffmpeg.log").write_text(result.stderr, encoding="utf-8")
    if result.returncode != 0:
        output.unlink(missing_ok=True)
        raise RenderError(f"render failed: {result.stderr[-2000:]}")
    lock["completed_at"] = utc_now()
    lock["output_sha256"] = sha256_file(output)
    write_json(render_dir / "render-lock.json", lock)
    return lock


def main(argv: Sequence[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--profile", choices=("preview", "master"), required=True)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = render(args.project, args.revision, args.profile, ffmpeg=args.ffmpeg, dry_run=args.dry_run)
    except RenderError as exc:
        parser.exit(2, f"error: {exc}\n")
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
