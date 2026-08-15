"""Deterministic, local-first media analysis for the video editor skill.

The module deliberately treats FFmpeg and ffprobe as subprocess boundaries.  It
does not use MoviePy, start network services, or download model weights.  All
optional Python dependencies are imported lazily and have deterministic
fallbacks.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence


ANALYSIS_SCHEMA_VERSION = "1.0"
ANALYZER_VERSION = "1.4"
SEMANTIC_ANNOTATIONS_SCHEMA_VERSION = "1.0"
DEFAULT_MAX_SOURCE_SECONDS = 30 * 60
PYSCENEDETECT_PIN = "0.7.1"
PYSCENEDETECT_DISTRIBUTION = "scenedetect-headless"
DEFAULT_FALLBACK_SHOT_SECONDS = 6.0
DEFAULT_MIN_MOMENT_SECONDS = 0.65
DEFAULT_MAX_MOMENT_SECONDS = 6.0
DEFAULT_MIN_SPEECH_PAUSE_SECONDS = 0.3
FASTER_WHISPER_POLICY = {
    "model": "base",
    "device": "cpu",
    "compute_type": "int8",
    "beam_size": 1,
    "batch_size": 1,
    "vad_filter": True,
    "word_timestamps": True,
    "condition_on_previous_text": False,
}

RunResult = subprocess.CompletedProcess[str]
Runner = Callable[..., RunResult]


class AnalysisError(RuntimeError):
    """Base error for media-analysis failures."""


class MediaValidationError(AnalysisError):
    """Raised when an input is missing, corrupt, or outside the v1 policy."""


class SemanticAnnotationValidationError(MediaValidationError):
    """Raised when Codex semantic annotations do not match machine analysis."""

    def __init__(self, errors: Sequence[str]):
        self.errors = list(errors)
        super().__init__("Invalid semantic annotations:\n- " + "\n- ".join(self.errors))


@dataclass(frozen=True)
class AnalyzeCliDependencies:
    """Injectable command dependencies used by repository compatibility wrappers."""

    load_inputs_manifest: Callable[..., dict[str, Any]]
    resolve_input_path: Callable[..., Path]
    analyze_sources: Callable[..., dict[str, Any]]
    analyze_music: Callable[..., dict[str, Any]]
    attach_semantic_annotations: Callable[..., dict[str, Any]]
    canonical_json_bytes: Callable[[Any], bytes]
    sha256_bytes: Callable[[bytes], str]
    write_json: Callable[..., Any]
    project_error: type[Exception]


def _run_command(
    args: Sequence[str | os.PathLike[str]],
    *,
    timeout: float | None = None,
) -> RunResult:
    """Run a media command without invoking a shell."""

    return subprocess.run(
        [os.fspath(arg) for arg in args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout,
    )


def _invoke_runner(
    runner: Runner,
    args: Sequence[str | os.PathLike[str]],
    *,
    timeout: float | None = None,
) -> RunResult:
    """Invoke the real runner or a minimal test double."""

    normalized = [os.fspath(arg) for arg in args]
    try:
        return runner(normalized, timeout=timeout)
    except TypeError:
        return runner(normalized)


def _as_float(value: Any, default: float | None = None) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _fraction(value: Any) -> float | None:
    if not isinstance(value, str):
        return _as_float(value)
    if "/" not in value:
        return _as_float(value)
    numerator, denominator = value.split("/", 1)
    top = _as_float(numerator)
    bottom = _as_float(denominator)
    if top is None or bottom in (None, 0.0):
        return None
    return top / bottom


def _round_time(value: float) -> float:
    return round(max(0.0, float(value)), 6)


def sha256_file(path: str | os.PathLike[str], chunk_size: int = 1024 * 1024) -> str:
    """Return the content hash used as the per-source cache key."""

    source = Path(path)
    digest = hashlib.sha256()
    with source.open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def local_model_tree_identity(
    path: str | os.PathLike[str],
) -> dict[str, Any]:
    """Hash every file in an explicit local model directory.

    The tree digest is independent of the directory's absolute location. Each
    relative path and its own SHA-256 are included to make the recorded model
    identity auditable as well as content-addressed. Symlinked model files are
    hashed by content, which supports common local Hugging Face snapshots.
    """

    root = Path(path).expanduser()
    if not root.exists() or not root.is_dir():
        raise MediaValidationError(
            "A faster-whisper model must be an explicit existing local directory; "
            f"downloads are disabled: {root}"
        )

    file_records: list[dict[str, Any]] = []
    try:
        files = sorted(
            (candidate for candidate in root.rglob("*") if candidate.is_file()),
            key=lambda candidate: candidate.relative_to(root).as_posix(),
        )
        for candidate in files:
            relative_path = candidate.relative_to(root).as_posix()
            file_records.append(
                {
                    "path": relative_path,
                    "size": candidate.stat().st_size,
                    "sha256": sha256_file(candidate),
                }
            )
    except OSError as exc:
        raise MediaValidationError(
            f"Could not hash local model directory {root}: {exc}"
        ) from exc

    if not file_records:
        raise MediaValidationError(
            f"Local faster-whisper model directory is empty: {root}"
        )

    tree_digest = hashlib.sha256()
    tree_digest.update(b"codex-video-editor-model-tree-v1\0")
    for record in file_records:
        encoded_path = record["path"].encode("utf-8")
        tree_digest.update(len(encoded_path).to_bytes(8, "big"))
        tree_digest.update(encoded_path)
        tree_digest.update(int(record["size"]).to_bytes(16, "big"))
        tree_digest.update(bytes.fromhex(record["sha256"]))
    return {
        "root": str(root.resolve()),
        "tree_sha256": tree_digest.hexdigest(),
        "file_count": len(file_records),
        "files": file_records,
    }


def _duration_from_probe(payload: Mapping[str, Any]) -> float | None:
    format_duration = _as_float(payload.get("format", {}).get("duration"))
    stream_durations = [
        duration
        for stream in payload.get("streams", [])
        if (duration := _as_float(stream.get("duration"))) is not None
    ]
    candidates = (
        [format_duration] if format_duration is not None else []
    ) + stream_durations
    return max(candidates) if candidates else None


def _stream_is_hdr(stream: Mapping[str, Any]) -> bool:
    transfer = str(stream.get("color_transfer", "")).lower()
    primaries = str(stream.get("color_primaries", "")).lower()
    color_space = str(stream.get("color_space", "")).lower()
    side_data = json.dumps(stream.get("side_data_list", []), sort_keys=True).lower()
    return bool(
        transfer in {"smpte2084", "arib-std-b67"}
        or primaries == "bt2020"
        or color_space in {"bt2020nc", "bt2020c"}
        or "mastering display metadata" in side_data
        or "content light level metadata" in side_data
    )


def _canonical_video_stream(stream: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "index": int(stream.get("index", 0)),
        "codec": str(stream.get("codec_name", "unknown")),
        "width": int(stream.get("width", 0) or 0),
        "height": int(stream.get("height", 0) or 0),
        "pixel_format": stream.get("pix_fmt"),
        "frame_rate": _fraction(stream.get("avg_frame_rate")),
        "time_base": stream.get("time_base"),
        "color_primaries": stream.get("color_primaries"),
        "color_transfer": stream.get("color_transfer"),
        "color_space": stream.get("color_space"),
        "hdr": _stream_is_hdr(stream),
    }


def _canonical_audio_stream(stream: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "index": int(stream.get("index", 0)),
        "codec": str(stream.get("codec_name", "unknown")),
        "sample_rate": int(stream.get("sample_rate", 0) or 0),
        "channels": int(stream.get("channels", 0) or 0),
        "channel_layout": stream.get("channel_layout"),
        "time_base": stream.get("time_base"),
    }


def probe_media(
    path: str | os.PathLike[str],
    *,
    ffprobe_bin: str = "ffprobe",
    max_duration_seconds: float = DEFAULT_MAX_SOURCE_SECONDS,
    reject_unsupported: bool = True,
    runner: Runner = _run_command,
) -> dict[str, Any]:
    """Probe one local source and enforce the v1 ingest policy.

    Missing/corrupt media and over-duration sources are always rejected. HDR and
    audio with more than two channels are flagged and rejected by default; a
    caller may retain flagged metadata with ``reject_unsupported=False``.
    """

    source = Path(path).expanduser()
    if not source.exists() or not source.is_file():
        raise MediaValidationError(f"Media source does not exist: {source}")

    args = [
        ffprobe_bin,
        "-v",
        "error",
        "-show_error",
        "-show_format",
        "-show_streams",
        "-of",
        "json",
        str(source),
    ]
    try:
        completed = _invoke_runner(runner, args, timeout=120)
    except FileNotFoundError as exc:
        raise AnalysisError(f"ffprobe is not available: {ffprobe_bin}") from exc
    except subprocess.TimeoutExpired as exc:
        raise MediaValidationError(f"ffprobe timed out for {source}") from exc

    if completed.returncode != 0:
        detail = (
            completed.stderr or completed.stdout or "unknown decode error"
        ).strip()
        raise MediaValidationError(f"Corrupt or unreadable media {source}: {detail}")

    try:
        payload = json.loads(completed.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise MediaValidationError(
            f"ffprobe returned invalid JSON for {source}"
        ) from exc

    raw_streams = payload.get("streams")
    if not isinstance(raw_streams, list) or not raw_streams:
        raise MediaValidationError(
            f"Media has no decodable audio or video streams: {source}"
        )

    duration = _duration_from_probe(payload)
    if duration is None or duration <= 0:
        raise MediaValidationError(f"Media duration is missing or invalid: {source}")
    if duration > max_duration_seconds + 1e-6:
        raise MediaValidationError(
            f"Media exceeds the {max_duration_seconds:g}s source limit "
            f"({duration:.3f}s): {source}"
        )

    videos = [
        _canonical_video_stream(stream)
        for stream in raw_streams
        if stream.get("codec_type") == "video"
    ]
    audios = [
        _canonical_audio_stream(stream)
        for stream in raw_streams
        if stream.get("codec_type") == "audio"
    ]
    if not videos and not audios:
        raise MediaValidationError(f"Media has no audio or video stream: {source}")

    is_hdr = any(stream["hdr"] for stream in videos)
    max_channels = max((stream["channels"] for stream in audios), default=0)
    flags = {
        "corrupt": False,
        "hdr": is_hdr,
        "audio_channels_gt_2": max_channels > 2,
    }
    unsupported = [name for name in ("hdr", "audio_channels_gt_2") if flags[name]]
    if unsupported and reject_unsupported:
        raise MediaValidationError(
            f"Unsupported v1 media ({', '.join(unsupported)}): {source}"
        )

    format_data = payload.get("format", {})
    return {
        "path": str(source.resolve()),
        "duration": _round_time(duration),
        "size_bytes": int(
            format_data.get("size", source.stat().st_size) or source.stat().st_size
        ),
        "format_name": format_data.get("format_name"),
        "has_video": bool(videos),
        "has_audio": bool(audios),
        "video_streams": videos,
        "audio_streams": audios,
        "flags": flags,
        "warnings": [f"unsupported:{name}" for name in unsupported],
    }


def _fixed_segments(duration: float, segment_seconds: float) -> list[dict[str, Any]]:
    segment_seconds = max(DEFAULT_MIN_MOMENT_SECONDS, float(segment_seconds))
    boundaries = [0.0]
    cursor = segment_seconds
    while cursor < duration - 1e-6:
        boundaries.append(cursor)
        cursor += segment_seconds
    boundaries.append(duration)

    if (
        len(boundaries) > 2
        and boundaries[-1] - boundaries[-2] < DEFAULT_MIN_MOMENT_SECONDS
    ):
        boundaries.pop(-2)
    return [
        {
            "id": f"shot-{index + 1:04d}",
            "start": _round_time(start),
            "end": _round_time(end),
            "duration": _round_time(end - start),
        }
        for index, (start, end) in enumerate(zip(boundaries, boundaries[1:]))
        if end > start
    ]


def _normalize_shots(
    raw_shots: Iterable[tuple[float, float]], duration: float
) -> list[dict[str, Any]]:
    cleaned: list[tuple[float, float]] = []
    for start, end in raw_shots:
        start = max(0.0, min(duration, float(start)))
        end = max(start, min(duration, float(end)))
        if end - start < 0.05:
            continue
        if cleaned and start < cleaned[-1][1]:
            start = cleaned[-1][1]
        if end > start:
            cleaned.append((start, end))
    if not cleaned:
        return []
    return [
        {
            "id": f"shot-{index + 1:04d}",
            "start": _round_time(start),
            "end": _round_time(end),
            "duration": _round_time(end - start),
        }
        for index, (start, end) in enumerate(cleaned)
    ]


def detect_shots(
    path: str | os.PathLike[str],
    *,
    duration: float,
    has_video: bool = True,
    prefer_pyscenedetect: bool = True,
    expected_pyscenedetect_version: str = PYSCENEDETECT_PIN,
    fallback_segment_seconds: float = DEFAULT_FALLBACK_SHOT_SECONDS,
) -> dict[str, Any]:
    """Detect shots with pinned PySceneDetect or fixed deterministic segments."""

    if not has_video:
        return {"method": "audio_only", "shots": [], "warnings": []}

    warnings: list[str] = []
    if prefer_pyscenedetect:
        try:
            installed = importlib.metadata.version(PYSCENEDETECT_DISTRIBUTION)
            if installed != expected_pyscenedetect_version:
                raise RuntimeError(
                    f"expected {expected_pyscenedetect_version}, found {installed}"
                )
            from scenedetect import AdaptiveDetector, SceneManager, open_video

            video = open_video(str(Path(path)))
            manager = SceneManager()
            manager.add_detector(
                AdaptiveDetector(
                    adaptive_threshold=3.0,
                    min_scene_len=15,
                    window_width=2,
                    min_content_val=15.0,
                )
            )
            manager.detect_scenes(video=video, show_progress=False)
            scenes = manager.get_scene_list(start_in_scene=True)
            shots = _normalize_shots(
                ((start.get_seconds(), end.get_seconds()) for start, end in scenes),
                duration,
            )
            if shots:
                return {
                    "method": "pyscenedetect_adaptive",
                    "distribution": PYSCENEDETECT_DISTRIBUTION,
                    "version": installed,
                    "shots": shots,
                    "warnings": warnings,
                }
            warnings.append("pyscenedetect returned no shots; used fixed segmentation")
        except (ImportError, importlib.metadata.PackageNotFoundError) as exc:
            warnings.append(
                f"pyscenedetect unavailable; used fixed segmentation: {exc}"
            )
        except Exception as exc:  # Optional detector failure must remain recoverable.
            warnings.append(f"pyscenedetect unusable; used fixed segmentation: {exc}")

    return {
        "method": "fixed_segments",
        "segment_seconds": float(fallback_segment_seconds),
        "shots": _fixed_segments(duration, fallback_segment_seconds),
        "warnings": warnings,
    }


def _temporal_strip(start: float, end: float) -> list[float]:
    duration = max(0.0, end - start)
    if duration < 0.15:
        return [_round_time((start + end) / 2.0)]
    inset = min(0.25, duration * 0.1)
    points = [
        start + inset,
        start + duration * 0.25,
        (start + end) / 2.0,
        start + duration * 0.75,
        end - inset,
    ]
    return list(dict.fromkeys(_round_time(point) for point in points))


def build_candidate_boundary_hints(
    signals: Mapping[str, Any] | None = None,
    transcript: Mapping[str, Any] | None = None,
    *,
    min_speech_pause_seconds: float = DEFAULT_MIN_SPEECH_PAUSE_SECONDS,
) -> list[dict[str, Any]]:
    """Build deterministic silence and speech-pause subdivision hints."""

    if min_speech_pause_seconds < 0:
        raise ValueError("min_speech_pause_seconds must be non-negative")
    hints: list[dict[str, Any]] = []
    audio = (signals or {}).get("audio", {})
    if isinstance(audio, Mapping):
        intervals = audio.get("silence_intervals", [])
        if isinstance(intervals, Sequence) and not isinstance(intervals, (str, bytes)):
            for interval in intervals:
                if not isinstance(interval, Mapping):
                    continue
                start = _as_float(interval.get("start"))
                end = _as_float(interval.get("end"))
                if start is None or end is None or end <= start:
                    continue
                hints.append(
                    {
                        "time": _round_time((start + end) / 2.0),
                        "basis": "detected_silence",
                        "source": "ffmpeg_silencedetect",
                        "interval": {
                            "start": _round_time(start),
                            "end": _round_time(end),
                        },
                    }
                )

    spans: list[tuple[float, float, str]] = []
    segments = (transcript or {}).get("segments", [])
    if isinstance(segments, Sequence) and not isinstance(segments, (str, bytes)):
        for segment in segments:
            if not isinstance(segment, Mapping):
                continue
            words = segment.get("words", [])
            word_spans: list[tuple[float, float, str]] = []
            if isinstance(words, Sequence) and not isinstance(words, (str, bytes)):
                for word in words:
                    if not isinstance(word, Mapping):
                        continue
                    start = _as_float(word.get("start"))
                    end = _as_float(word.get("end"))
                    if start is not None and end is not None and end >= start:
                        word_spans.append((start, end, "word_timestamps"))
            if word_spans:
                spans.extend(word_spans)
                continue
            start = _as_float(segment.get("start"))
            end = _as_float(segment.get("end"))
            if start is not None and end is not None and end >= start:
                spans.append((start, end, "segment_timestamps"))

    spans.sort(key=lambda item: (item[0], item[1], item[2]))
    if spans:
        previous_end = spans[0][1]
        previous_method = spans[0][2]
        for start, end, method in spans[1:]:
            pause_duration = start - previous_end
            if pause_duration + 1e-9 >= min_speech_pause_seconds:
                hint_method = (
                    "word_timestamps"
                    if "word_timestamps" in {previous_method, method}
                    else "segment_timestamps"
                )
                hints.append(
                    {
                        "time": _round_time((previous_end + start) / 2.0),
                        "basis": "speech_pause",
                        "source": f"faster_whisper_{hint_method}",
                        "interval": {
                            "start": _round_time(previous_end),
                            "end": _round_time(start),
                        },
                    }
                )
            if end > previous_end:
                previous_end = end
                previous_method = method

    unique: dict[tuple[float, str, str], dict[str, Any]] = {}
    for hint in hints:
        key = (float(hint["time"]), str(hint["basis"]), str(hint["source"]))
        unique[key] = hint
    return sorted(
        unique.values(),
        key=lambda hint: (
            float(hint["time"]),
            0 if hint["basis"] == "detected_silence" else 1,
            str(hint["source"]),
        ),
    )


def _shot_boundary_provenance(
    time_us: int,
    shot_detection_method: str,
) -> dict[str, Any]:
    if shot_detection_method == "pyscenedetect_adaptive":
        basis = "visual_motion_boundary"
    elif shot_detection_method == "fixed_segments":
        basis = "fallback_segment_boundary"
    else:
        basis = "shot_boundary"
    return {
        "time": _round_time(time_us / 1_000_000),
        "basis": basis,
        "source": shot_detection_method,
    }


def _candidate_windows(
    shot_start: float,
    shot_end: float,
    boundary_hints: Sequence[Mapping[str, Any]],
    *,
    min_duration: float,
    max_duration: float,
    shot_detection_method: str,
) -> list[tuple[int, int, dict[str, Any], dict[str, Any]]]:
    """Partition one shot with a hard integer-microsecond duration cap."""

    start_us = int(round(shot_start * 1_000_000))
    end_us = int(round(shot_end * 1_000_000))
    duration_us = end_us - start_us
    max_duration_us = int(round(max_duration * 1_000_000))
    min_duration_us = int(round(min_duration * 1_000_000))
    segment_count = max(1, math.ceil(duration_us / max_duration_us))
    effective_min_us = min(min_duration_us, max(1, duration_us // segment_count))

    normalized_hints: list[tuple[int, dict[str, Any]]] = []
    for hint in boundary_hints:
        hint_time = _as_float(hint.get("time"))
        if hint_time is None:
            continue
        hint_us = int(round(hint_time * 1_000_000))
        if start_us < hint_us < end_us:
            normalized = dict(hint)
            normalized["time"] = _round_time(hint_us / 1_000_000)
            normalized_hints.append((hint_us, normalized))

    def priority(item: tuple[int, Mapping[str, Any]], ideal_us: int) -> tuple[Any, ...]:
        hint_us, hint = item
        basis_priority = 0 if hint.get("basis") == "detected_silence" else 1
        return (
            basis_priority,
            abs(hint_us - ideal_us),
            hint_us,
            str(hint.get("source", "")),
        )

    cuts: list[tuple[int, dict[str, Any]]] = []
    cursor_us = start_us
    for cut_index in range(1, segment_count):
        remaining_segments = segment_count - cut_index
        remaining_duration_us = end_us - cursor_us
        ideal_us = cursor_us + (remaining_duration_us + remaining_segments) // (
            remaining_segments + 1
        )
        lower_us = max(
            cursor_us + effective_min_us,
            end_us - remaining_segments * max_duration_us,
        )
        upper_us = min(
            cursor_us + max_duration_us,
            end_us - remaining_segments * effective_min_us,
        )
        eligible = [
            item
            for item in normalized_hints
            if lower_us <= item[0] <= upper_us and item[0] > cursor_us
        ]
        if eligible:
            cut_us, provenance = min(
                eligible,
                key=lambda item: priority(item, ideal_us),
            )
            provenance = dict(provenance)
        else:
            cut_us = min(max(ideal_us, lower_us), upper_us)
            provenance = {
                "time": _round_time(cut_us / 1_000_000),
                "basis": "hard_max_partition",
                "source": "candidate_subdivider",
                "max_duration": _round_time(max_duration),
            }
        cuts.append((cut_us, provenance))
        cursor_us = cut_us

    boundaries = [
        (start_us, _shot_boundary_provenance(start_us, shot_detection_method)),
        *cuts,
        (end_us, _shot_boundary_provenance(end_us, shot_detection_method)),
    ]
    windows: list[tuple[int, int, dict[str, Any], dict[str, Any]]] = []
    for (window_start, start_provenance), (window_end, end_provenance) in zip(
        boundaries,
        boundaries[1:],
    ):
        if window_end - window_start > max_duration_us:
            raise AssertionError("candidate subdivision exceeded the hard duration cap")
        windows.append(
            (
                window_start,
                window_end,
                dict(start_provenance),
                dict(end_provenance),
            )
        )
    return windows


def build_candidate_moments(
    shots: Sequence[Mapping[str, Any]],
    *,
    min_duration: float = DEFAULT_MIN_MOMENT_SECONDS,
    max_duration: float = DEFAULT_MAX_MOMENT_SECONDS,
    signals: Mapping[str, Any] | None = None,
    transcript: Mapping[str, Any] | None = None,
    shot_detection_method: str = "provided_shots",
    min_speech_pause_seconds: float = DEFAULT_MIN_SPEECH_PAUSE_SECONDS,
) -> list[dict[str, Any]]:
    """Subdivide shots at preferred local boundaries under a hard length cap."""

    if min_duration <= 0 or max_duration < min_duration:
        raise ValueError("Candidate duration bounds are invalid")
    boundary_hints = build_candidate_boundary_hints(
        signals,
        transcript,
        min_speech_pause_seconds=min_speech_pause_seconds,
    )
    candidates: list[dict[str, Any]] = []
    for shot_index, shot in enumerate(shots):
        shot_start = float(shot["start"])
        shot_end = float(shot["end"])
        shot_duration = shot_end - shot_start
        if shot_duration < min_duration:
            continue

        windows = _candidate_windows(
            shot_start,
            shot_end,
            boundary_hints,
            min_duration=min_duration,
            max_duration=max_duration,
            shot_detection_method=shot_detection_method,
        )
        for moment_index, (start_us, end_us, start_basis, end_basis) in enumerate(
            windows
        ):
            start = _round_time(start_us / 1_000_000)
            end = _round_time(end_us / 1_000_000)
            candidate_id = f"shot-{shot_index + 1:04d}-moment-{moment_index + 1:02d}"
            candidates.append(
                {
                    "id": candidate_id,
                    "shot_id": str(shot.get("id", f"shot-{shot_index + 1:04d}")),
                    "start": _round_time(start),
                    "end": _round_time(end),
                    "duration": _round_time(end - start),
                    "boundary_provenance": {
                        "start": start_basis,
                        "end": end_basis,
                    },
                    "temporal_strip": _temporal_strip(start, end),
                    "evidence_frames": [],
                    "signals": {},
                }
            )
    return candidates


def _paired_intervals(
    starts: Iterable[float], ends: Iterable[float], duration: float
) -> list[dict[str, float]]:
    starts_list = list(starts)
    ends_list = list(ends)
    intervals: list[dict[str, float]] = []
    for index, start in enumerate(starts_list):
        end = ends_list[index] if index < len(ends_list) else duration
        if end >= start:
            intervals.append({"start": _round_time(start), "end": _round_time(end)})
    return intervals


def _parse_video_signal_log(stderr: str, duration: float) -> dict[str, Any]:
    number = r"(-?\d+(?:\.\d+)?)"
    black = [
        {"start": _round_time(float(start)), "end": _round_time(float(end))}
        for start, end in re.findall(
            rf"black_start:{number}\s+black_end:{number}", stderr
        )
    ]
    freeze_starts = [
        float(value) for value in re.findall(rf"freeze_start:\s*{number}", stderr)
    ]
    freeze_ends = [
        float(value) for value in re.findall(rf"freeze_end:\s*{number}", stderr)
    ]
    return {
        "black_intervals": black,
        "freeze_intervals": _paired_intervals(freeze_starts, freeze_ends, duration),
    }


def _parse_audio_signal_log(stderr: str, duration: float) -> dict[str, Any]:
    number = r"(-?\d+(?:\.\d+)?)"
    starts = [
        float(value) for value in re.findall(rf"silence_start:\s*{number}", stderr)
    ]
    ends = [float(value) for value in re.findall(rf"silence_end:\s*{number}", stderr)]
    mean_match = re.search(rf"mean_volume:\s*{number}\s*dB", stderr)
    max_match = re.search(rf"max_volume:\s*{number}\s*dB", stderr)
    return {
        "silence_intervals": _paired_intervals(starts, ends, duration),
        "mean_volume_db": float(mean_match.group(1)) if mean_match else None,
        "max_volume_db": float(max_match.group(1)) if max_match else None,
    }


def analyze_signals(
    path: str | os.PathLike[str],
    probe: Mapping[str, Any],
    *,
    ffmpeg_bin: str = "ffmpeg",
    runner: Runner = _run_command,
) -> dict[str, Any]:
    """Collect inexpensive black/freeze/silence/level signals when available."""

    source = str(Path(path))
    duration = float(probe["duration"])
    result: dict[str, Any] = {"video": {}, "audio": {}, "warnings": []}

    if probe.get("has_video"):
        args = [
            ffmpeg_bin,
            "-hide_banner",
            "-nostdin",
            "-v",
            "info",
            "-i",
            source,
            "-an",
            "-vf",
            "blackdetect=d=0.5:pix_th=0.10,freezedetect=n=-50dB:d=1.5",
            "-f",
            "null",
            "-",
        ]
        try:
            completed = _invoke_runner(runner, args, timeout=max(120, duration * 2))
            if completed.returncode == 0:
                result["video"] = _parse_video_signal_log(completed.stderr, duration)
            else:
                result["warnings"].append("video signal scan failed")
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            result["warnings"].append(f"video signal scan unavailable: {exc}")

    if probe.get("has_audio"):
        args = [
            ffmpeg_bin,
            "-hide_banner",
            "-nostdin",
            "-v",
            "info",
            "-i",
            source,
            "-vn",
            "-af",
            "silencedetect=n=-45dB:d=0.5,volumedetect",
            "-f",
            "null",
            "-",
        ]
        try:
            completed = _invoke_runner(runner, args, timeout=max(120, duration * 2))
            if completed.returncode == 0:
                result["audio"] = _parse_audio_signal_log(completed.stderr, duration)
            else:
                result["warnings"].append("audio signal scan failed")
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            result["warnings"].append(f"audio signal scan unavailable: {exc}")
    return result


def _overlap(start: float, end: float, interval: Mapping[str, Any]) -> float:
    return max(
        0.0, min(end, float(interval["end"])) - max(start, float(interval["start"]))
    )


def annotate_candidate_signals(
    candidates: Sequence[dict[str, Any]], signals: Mapping[str, Any]
) -> None:
    """Attach deterministic interval-overlap flags to candidate records."""

    video = signals.get("video", {})
    audio = signals.get("audio", {})
    black = video.get("black_intervals", [])
    frozen = video.get("freeze_intervals", [])
    silence = audio.get("silence_intervals", [])
    for candidate in candidates:
        start = float(candidate["start"])
        end = float(candidate["end"])
        duration = max(1e-9, end - start)
        black_seconds = sum(_overlap(start, end, interval) for interval in black)
        freeze_seconds = sum(_overlap(start, end, interval) for interval in frozen)
        silence_seconds = sum(_overlap(start, end, interval) for interval in silence)
        black_ratio = min(1.0, black_seconds / duration)
        freeze_ratio = min(1.0, freeze_seconds / duration)
        silence_ratio = min(1.0, silence_seconds / duration)
        candidate["signals"] = {
            "black_seconds": round(black_seconds, 4),
            "black_ratio": round(black_ratio, 4),
            "freeze_seconds": round(freeze_seconds, 4),
            "freeze_ratio": round(freeze_ratio, 4),
            "silence_seconds": round(silence_seconds, 4),
            "silence_ratio": round(silence_ratio, 4),
            "black_block_threshold_exceeded": black_seconds > 0.5,
            "freeze_warning_threshold_exceeded": freeze_seconds > 1.5,
            "silence_review_threshold_exceeded": silence_seconds > 0.5,
            # Freeze/cut interaction and whether silence is intended are timeline
            # facts, so final blocking decisions belong to QC rather than ingest.
            "usable": black_seconds <= 0.5,
        }


def _evenly_spaced_indices(count: int, selected: int) -> list[int]:
    if selected <= 0 or count <= 0:
        return []
    if selected >= count:
        return list(range(count))
    if selected == 1:
        return [count // 2]
    return list(
        dict.fromkeys(
            round(index * (count - 1) / (selected - 1)) for index in range(selected)
        )
    )


def _sample_plan(
    candidates: Sequence[Mapping[str, Any]], max_frames: int
) -> list[tuple[int, float]]:
    if max_frames <= 0 or not candidates:
        return []
    chosen_candidates = _evenly_spaced_indices(
        len(candidates), min(len(candidates), max_frames)
    )
    plan = [
        (
            index,
            float(
                candidates[index]["temporal_strip"][
                    len(candidates[index]["temporal_strip"]) // 2
                ]
            ),
        )
        for index in chosen_candidates
    ]
    remaining = max_frames - len(plan)

    # Allocate each additional temporal role across the whole source before
    # giving any early candidate another role.  A simple candidate-major loop
    # makes a capped run richly sample the beginning while later moments retain
    # only a midpoint, which is especially misleading on long craft/process
    # footage.  Layered, evenly spaced allocation keeps the cap deterministic
    # and makes every part of the source equally reviewable.
    probe_layers: list[list[tuple[int, float]]] = []
    for strip_position in (0, -1, 1, -2):
        layer: list[tuple[int, float]] = []
        for index, candidate in enumerate(candidates):
            strip = [float(value) for value in candidate["temporal_strip"]]
            if not strip:
                continue
            position = strip_position if abs(strip_position) <= len(strip) else 0
            item = (index, strip[position])
            if item not in plan and item not in layer:
                layer.append(item)
        probe_layers.append(layer)

    for layer in probe_layers:
        if remaining <= 0:
            break
        selected_indices = _evenly_spaced_indices(
            len(layer), min(len(layer), remaining)
        )
        for selected_index in selected_indices:
            plan.append(layer[selected_index])
            remaining -= 1

    # Keep frames for each candidate adjacent in review sheets while retaining
    # stable temporal order inside the candidate.
    return sorted(plan, key=lambda item: (item[0], item[1]))


def _concat_manifest_line(path: Path) -> str:
    escaped = str(path.resolve()).replace("'", "'\\''")
    return f"file '{escaped}'"


def extract_evidence_frames(
    path: str | os.PathLike[str],
    candidates: Sequence[dict[str, Any]],
    cache_dir: str | os.PathLike[str],
    *,
    ffmpeg_bin: str = "ffmpeg",
    max_frames: int = 120,
    contact_sheet_frames: int = 20,
    runner: Runner = _run_command,
) -> dict[str, Any]:
    """Extract evidence JPEGs and batched contact sheets with FFmpeg arrays."""

    source = str(Path(path))
    cache = Path(cache_dir)
    frames_dir = cache / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    successful: list[dict[str, Any]] = []

    for frame_index, (candidate_index, timestamp) in enumerate(
        _sample_plan(candidates, max_frames)
    ):
        output = frames_dir / f"frame-{frame_index:04d}.jpg"
        args = [
            ffmpeg_bin,
            "-hide_banner",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-ss",
            f"{timestamp:.6f}",
            "-i",
            source,
            "-map",
            "0:v:0",
            "-frames:v",
            "1",
            "-vf",
            "scale=640:-2:force_original_aspect_ratio=decrease",
            "-q:v",
            "3",
            str(output),
        ]
        try:
            completed = _invoke_runner(runner, args, timeout=120)
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            warnings.append(f"frame extraction unavailable at {timestamp:.3f}s: {exc}")
            continue
        if completed.returncode != 0 or not output.exists():
            warnings.append(f"frame extraction failed at {timestamp:.3f}s")
            continue
        successful.append(
            {
                "path": output,
                "candidate_id": str(candidates[candidate_index].get("id", "")),
                "source_time": _round_time(timestamp),
            }
        )
        candidates[candidate_index]["evidence_frames"].append(
            {
                "path": str(output.relative_to(cache)),
                "source_time": _round_time(timestamp),
            }
        )

    contact_sheets: list[dict[str, Any]] = []
    if successful:
        if contact_sheet_frames <= 0:
            raise AnalysisError("contact_sheet_frames must be positive")
        sheets_dir = cache / "contact-sheets"
        sheets_dir.mkdir(parents=True, exist_ok=True)
        for page_index, offset in enumerate(
            range(0, len(successful), contact_sheet_frames), start=1
        ):
            page = successful[offset : offset + contact_sheet_frames]
            manifest = cache / f".contact-frames-{page_index:04d}.txt"
            page_paths = [record["path"] for record in page]
            manifest.write_text(
                "\n".join(
                    _concat_manifest_line(frame) + "\nduration 1"
                    for frame in page_paths
                )
                + "\n"
                + _concat_manifest_line(page_paths[-1])
                + "\n",
                encoding="utf-8",
            )
            rows = math.ceil(len(page_paths) / 4)
            output = sheets_dir / f"contact-sheet-{page_index:04d}.jpg"
            args = [
                ffmpeg_bin,
                "-hide_banner",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(manifest),
                "-vf",
                "fps=1,scale=320:-2:force_original_aspect_ratio=decrease,"
                f"tile=4x{rows}:padding=6:margin=6:color=black",
                "-frames:v",
                "1",
                str(output),
            ]
            try:
                completed = _invoke_runner(runner, args, timeout=120)
                if completed.returncode == 0 and output.exists():
                    contact_sheets.append(
                        {
                            "page": page_index,
                            "path": str(output.relative_to(cache)),
                            "frame_count": len(page),
                            "frames": [
                                {
                                    "path": str(record["path"].relative_to(cache)),
                                    "candidate_id": record["candidate_id"],
                                    "source_time": record["source_time"],
                                }
                                for record in page
                            ],
                        }
                    )
                else:
                    warnings.append(
                        f"contact-sheet page {page_index} generation failed"
                    )
            except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
                warnings.append(
                    f"contact-sheet page {page_index} generation unavailable: {exc}"
                )
            finally:
                manifest.unlink(missing_ok=True)
    contact_sheet = contact_sheets[0]["path"] if contact_sheets else None
    if max_frames < len(candidates):
        warnings.append(
            "sample budget is smaller than the candidate count; some candidates "
            "have no decoded evidence frame"
        )
    elif max_frames < len(candidates) * 3:
        warnings.append(
            "sample budget permits fewer than start/middle/end frames for every "
            "candidate; rerun shortlisted regions with a higher budget"
        )
    return {
        "contact_sheet": contact_sheet,
        "contact_sheets": contact_sheets,
        "frame_count": len(successful),
        "warnings": warnings,
    }


def _load_visual_backend() -> tuple[
    str, Any, Callable[[Path], Any], Callable[[Any, tuple[int, int]], Any]
]:
    """Load OpenCV or Pillow lazily and return grayscale image operations."""

    try:
        import cv2
        import numpy as np

        def load_opencv(path: Path) -> Any:
            image = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
            if image is None:
                raise ValueError("OpenCV could not decode the image")
            return np.asarray(image, dtype=np.uint8)

        def resize_opencv(image: Any, size: tuple[int, int]) -> Any:
            return cv2.resize(image, size, interpolation=cv2.INTER_AREA)

        return "opencv", np, load_opencv, resize_opencv
    except ImportError as opencv_error:
        try:
            import numpy as np
            from PIL import Image

            def load_pillow(path: Path) -> Any:
                with Image.open(path) as image:
                    return np.asarray(image.convert("L"), dtype=np.uint8).copy()

            def resize_pillow(image: Any, size: tuple[int, int]) -> Any:
                pil_image = Image.fromarray(image, mode="L")
                resized = pil_image.resize(size, resample=Image.Resampling.BILINEAR)
                return np.asarray(resized, dtype=np.uint8).copy()

            return "pillow", np, load_pillow, resize_pillow
        except ImportError as pillow_error:
            raise AnalysisError(
                "cheap visual metrics unavailable: install the pinned analysis extras "
                f"(OpenCV error: {opencv_error}; Pillow error: {pillow_error})"
            ) from pillow_error


def _central_crop_slices(
    height: int, width: int, aspect_ratio: float
) -> tuple[slice, slice]:
    current_ratio = width / max(1, height)
    if current_ratio > aspect_ratio:
        crop_width = max(1, min(width, int(round(height * aspect_ratio))))
        left = (width - crop_width) // 2
        return slice(0, height), slice(left, left + crop_width)
    crop_height = max(1, min(height, int(round(width / aspect_ratio))))
    top = (height - crop_height) // 2
    return slice(top, top + crop_height), slice(0, width)


def _activity_crop_proxy(
    activity: Any,
    *,
    aspect_ratio: float,
    np: Any,
) -> tuple[float, float]:
    height, width = activity.shape
    rows, columns = _central_crop_slices(height, width, aspect_ratio)
    total = float(np.sum(activity))
    if total <= 1e-9:
        return 0.0, 0.0
    crop = activity[rows, columns]
    retained = float(np.sum(crop)) / total
    area_fraction = float(crop.size) / float(activity.size)
    concentration = min(1.0, retained / max(area_fraction, 1e-9))
    return retained, concentration


def _base_visual_metrics(
    image: Any,
    *,
    method: str,
    np: Any,
    resize: Callable[[Any, tuple[int, int]], Any],
) -> tuple[dict[str, Any], Any, Any]:
    """Compute single-frame visual facts and comparison representations."""

    if getattr(image, "ndim", 0) != 2 or image.size == 0:
        raise ValueError("decoded evidence frame is not a non-empty grayscale image")
    original_height, original_width = (int(value) for value in image.shape)
    scale = min(1.0, 256.0 / max(original_height, original_width))
    if scale < 1.0:
        analysis_width = max(3, int(round(original_width * scale)))
        analysis_height = max(3, int(round(original_height * scale)))
        analysis_image = resize(image, (analysis_width, analysis_height))
    else:
        analysis_image = image

    gray = np.asarray(analysis_image, dtype=np.float32)
    height, width = gray.shape
    if height >= 3 and width >= 3:
        center = gray[1:-1, 1:-1]
        laplacian = (
            -4.0 * center
            + gray[:-2, 1:-1]
            + gray[2:, 1:-1]
            + gray[1:-1, :-2]
            + gray[1:-1, 2:]
        )
        blur_variance = float(np.var(laplacian))
    else:
        blur_variance = 0.0
    sharpness_score = 1.0 - math.exp(-blur_variance / 100.0)

    mean_luma = float(np.mean(gray)) / 255.0
    black_pixel_ratio = float(np.mean(gray <= 16.0))
    highlight_clip_ratio = float(np.mean(gray >= 240.0))
    midpoint_penalty = min(1.0, 2.0 * abs(mean_luma - 0.5))
    exposure_score = max(
        0.0,
        min(
            1.0,
            1.0
            - midpoint_penalty
            - 0.5 * min(1.0, black_pixel_ratio + highlight_clip_ratio),
        ),
    )

    horizontal = np.zeros_like(gray, dtype=np.float32)
    vertical = np.zeros_like(gray, dtype=np.float32)
    horizontal[:, 1:] = np.abs(np.diff(gray, axis=1))
    vertical[1:, :] = np.abs(np.diff(gray, axis=0))
    activity = horizontal + vertical
    square_retained, square_concentration = _activity_crop_proxy(
        activity,
        aspect_ratio=1.0,
        np=np,
    )
    portrait_retained, portrait_concentration = _activity_crop_proxy(
        activity,
        aspect_ratio=9.0 / 16.0,
        np=np,
    )
    border_y = max(1, int(round(height * 0.1)))
    border_x = max(1, int(round(width * 0.1)))
    edge_mask = np.zeros((height, width), dtype=bool)
    edge_mask[:border_y, :] = True
    edge_mask[-border_y:, :] = True
    edge_mask[:, :border_x] = True
    edge_mask[:, -border_x:] = True
    total_activity = float(np.sum(activity))
    edge_activity_ratio = (
        float(np.sum(activity[edge_mask])) / total_activity
        if total_activity > 1e-9
        else 0.0
    )
    crop_safety_score = (
        max(
            0.0,
            min(
                1.0,
                0.55 * portrait_concentration
                + 0.30 * square_concentration
                + 0.15 * (1.0 - edge_activity_ratio),
            ),
        )
        if total_activity > 1e-9
        else 0.0
    )

    comparison = np.asarray(resize(image, (160, 90)), dtype=np.float32)
    hash_grid = np.asarray(resize(image, (16, 16)), dtype=np.float32)
    average_hash = hash_grid >= float(np.mean(hash_grid))
    metrics = {
        "method": method,
        "width": original_width,
        "height": original_height,
        "blur_laplacian_variance": round(blur_variance, 6),
        "sharpness_score": round(sharpness_score, 6),
        "mean_luma": round(mean_luma, 6),
        "exposure_score": round(exposure_score, 6),
        "black_pixel_ratio": round(black_pixel_ratio, 6),
        "highlight_clip_ratio": round(highlight_clip_ratio, 6),
        "center_square_activity_retained": round(square_retained, 6),
        "center_square_activity_concentration": round(square_concentration, 6),
        "center_portrait_activity_retained": round(portrait_retained, 6),
        "center_portrait_activity_concentration": round(portrait_concentration, 6),
        "edge_activity_ratio": round(edge_activity_ratio, 6),
        "crop_safety_score": round(crop_safety_score, 6),
        "adjacent_comparisons": 0,
        "motion_to_adjacent_mean": None,
        "duplicate_similarity_max": None,
    }
    return metrics, comparison, average_hash


def _aggregate_candidate_visual_metrics(
    frame_metrics: Sequence[Mapping[str, Any]],
    *,
    method: str,
) -> dict[str, Any]:
    if not frame_metrics:
        return {
            "status": "unavailable",
            "method": method,
            "frame_count": 0,
        }

    def values(name: str) -> list[float]:
        return [
            float(value)
            for item in frame_metrics
            if (value := item.get(name)) is not None
        ]

    def mean(name: str) -> float | None:
        items = values(name)
        return round(sum(items) / len(items), 6) if items else None

    def maximum(name: str) -> float | None:
        items = values(name)
        return round(max(items), 6) if items else None

    return {
        "status": "ok",
        "method": method,
        "frame_count": len(frame_metrics),
        "blur_laplacian_variance_mean": mean("blur_laplacian_variance"),
        "sharpness_score_mean": mean("sharpness_score"),
        "mean_luma_mean": mean("mean_luma"),
        "exposure_score_mean": mean("exposure_score"),
        "black_pixel_ratio_mean": mean("black_pixel_ratio"),
        "black_pixel_ratio_max": maximum("black_pixel_ratio"),
        "motion_to_adjacent_mean": mean("motion_to_adjacent_mean"),
        "duplicate_similarity_max": maximum("duplicate_similarity_max"),
        "visual_interest_score_mean": mean("visual_interest_score"),
        "visual_interest_score_max": maximum("visual_interest_score"),
        "center_square_activity_retained_mean": mean("center_square_activity_retained"),
        "center_portrait_activity_retained_mean": mean(
            "center_portrait_activity_retained"
        ),
        "edge_activity_ratio_mean": mean("edge_activity_ratio"),
        "crop_safety_score_mean": mean("crop_safety_score"),
    }


def _visual_interest_score(metrics: Mapping[str, Any]) -> float:
    """Combine bounded local metrics into a stable editorial-interest score."""

    def value(name: str, default: float = 0.0) -> float:
        raw = metrics.get(name)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return default
        number = float(raw)
        if not math.isfinite(number):
            return default
        return max(0.0, min(1.0, number))

    duplicate = metrics.get("duplicate_similarity_max")
    novelty = 0.5 if duplicate is None else 1.0 - value("duplicate_similarity_max")
    score = (
        0.40 * value("motion_to_adjacent_mean")
        + 0.20 * value("sharpness_score")
        + 0.15 * value("exposure_score")
        + 0.15 * value("crop_safety_score")
        + 0.10 * novelty
    )
    return round(score, 6)


def select_candidate_representative_frames(
    candidate: dict[str, Any],
    *,
    metrics_available: bool = True,
) -> dict[str, Any]:
    """Designate distinct start, middle, end, and visual-interest frames.

    Anchor frames are the closest successfully decoded evidence to the temporal
    strip's start, middle, and end. The interest frame is selected from the
    remaining probes by a deterministic metric score, with source time and path
    as stable tie-breakers. When visual metrics are unavailable, the earliest
    remaining temporal probe is retained as an explicit fallback.
    """

    evidence_frames = [
        evidence
        for evidence in candidate.get("evidence_frames", [])
        if isinstance(evidence, dict)
    ]
    for evidence in evidence_frames:
        evidence.pop("representative_roles", None)

    if metrics_available:
        selectable = [
            evidence
            for evidence in evidence_frames
            if evidence.get("visual_metrics", {}).get("status") != "unavailable"
        ]
        for evidence in selectable:
            metrics = evidence.get("visual_metrics", {})
            if isinstance(metrics, dict):
                metrics["visual_interest_score"] = _visual_interest_score(metrics)
    else:
        selectable = list(evidence_frames)

    def frame_key(evidence: Mapping[str, Any]) -> tuple[float, str]:
        return (
            float(evidence.get("source_time", 0.0)),
            str(evidence.get("path", "")),
        )

    strip = [float(value) for value in candidate.get("temporal_strip", [])]
    if strip:
        anchor_targets = {
            "start": strip[0],
            "middle": strip[len(strip) // 2],
            "end": strip[-1],
        }
    else:
        start = float(candidate.get("start", 0.0))
        end = float(candidate.get("end", start))
        anchor_targets = {
            "start": start,
            "middle": (start + end) / 2.0,
            "end": end,
        }

    chosen: dict[str, dict[str, Any] | None] = {}
    used: set[int] = set()
    for role in ("start", "middle", "end"):
        available = [frame for frame in selectable if id(frame) not in used]
        if not available:
            chosen[role] = None
            continue
        target = anchor_targets[role]
        frame = min(
            available,
            key=lambda evidence: (
                abs(frame_key(evidence)[0] - target),
                *frame_key(evidence),
            ),
        )
        chosen[role] = frame
        used.add(id(frame))

    interest_pool = [frame for frame in selectable if id(frame) not in used]
    if interest_pool and metrics_available:
        interest = min(
            interest_pool,
            key=lambda evidence: (
                -float(
                    evidence.get("visual_metrics", {}).get(
                        "visual_interest_score",
                        0.0,
                    )
                ),
                *frame_key(evidence),
            ),
        )
        interest_method = "visual_interest_score_v1"
    elif interest_pool:
        interest = min(interest_pool, key=frame_key)
        interest_method = "temporal_probe_fallback"
    else:
        interest = None
        interest_method = "unavailable"
    chosen["interest"] = interest

    representatives: dict[str, Any] = {}
    for role in ("start", "middle", "end", "interest"):
        evidence = chosen[role]
        if evidence is None:
            representatives[role] = None
            continue
        evidence.setdefault("representative_roles", []).append(role)
        record: dict[str, Any] = {
            "role": role,
            "path": str(evidence.get("path", "")),
            "source_time": _round_time(float(evidence.get("source_time", 0.0))),
            "selection_method": (
                interest_method if role == "interest" else "temporal_anchor"
            ),
        }
        score = evidence.get("visual_metrics", {}).get("visual_interest_score")
        if score is not None:
            record["visual_interest_score"] = float(score)
        representatives[role] = record

    populated = sum(representatives[role] is not None for role in chosen)
    representatives["status"] = (
        "complete" if populated == 4 else "partial" if populated else "unavailable"
    )
    candidate["representative_frames"] = representatives
    return representatives


def analyze_evidence_visual_metrics(
    candidates: Sequence[dict[str, Any]],
    cache_dir: str | os.PathLike[str],
) -> dict[str, Any]:
    """Annotate evidence frames and candidates with cheap local visual metrics.

    Comparison metrics use the previous and next successfully decoded evidence
    frames within the same candidate, ordered by source time. Missing optional
    libraries or undecodable frames produce explicit warnings and never discard
    the otherwise valid media analysis.
    """

    try:
        method, np, load, resize = _load_visual_backend()
    except AnalysisError as exc:
        warning = str(exc)
        for candidate in candidates:
            candidate["visual_metrics"] = {
                "status": "unavailable",
                "method": "unavailable",
                "frame_count": 0,
                "warning": warning,
            }
            for evidence in candidate.get("evidence_frames", []):
                evidence["visual_metrics"] = {
                    "status": "unavailable",
                    "warning": warning,
                }
            select_candidate_representative_frames(
                candidate,
                metrics_available=False,
            )
        return {
            "method": "unavailable",
            "frame_count": 0,
            "warnings": [warning],
        }

    cache = Path(cache_dir)
    warnings: list[str] = []
    decoded_count = 0
    for candidate in candidates:
        evidence_frames = sorted(
            candidate.get("evidence_frames", []),
            key=lambda item: (
                float(item.get("source_time", 0.0)),
                str(item.get("path", "")),
            ),
        )
        candidate["evidence_frames"] = evidence_frames
        decoded: list[dict[str, Any]] = []
        for evidence in evidence_frames:
            relative_path = str(evidence.get("path", ""))
            frame_path = cache / relative_path
            try:
                image = load(frame_path)
                metrics, comparison, average_hash = _base_visual_metrics(
                    image,
                    method=method,
                    np=np,
                    resize=resize,
                )
                evidence["visual_metrics"] = metrics
                decoded.append(
                    {
                        "evidence": evidence,
                        "comparison": comparison,
                        "average_hash": average_hash,
                    }
                )
                decoded_count += 1
            except (OSError, ValueError, TypeError) as exc:
                warning = f"visual metric decode failed for {relative_path}: {exc}"
                warnings.append(warning)
                evidence["visual_metrics"] = {
                    "status": "unavailable",
                    "method": method,
                    "warning": warning,
                }

        for index, item in enumerate(decoded):
            motions: list[float] = []
            similarities: list[float] = []
            for adjacent_index in (index - 1, index + 1):
                if adjacent_index < 0 or adjacent_index >= len(decoded):
                    continue
                adjacent = decoded[adjacent_index]
                motion = (
                    float(np.mean(np.abs(item["comparison"] - adjacent["comparison"])))
                    / 255.0
                )
                hash_similarity = float(
                    np.mean(item["average_hash"] == adjacent["average_hash"])
                )
                duplicate_similarity = 0.5 * hash_similarity + 0.5 * (1.0 - motion)
                motions.append(motion)
                similarities.append(max(0.0, min(1.0, duplicate_similarity)))
            metrics = item["evidence"]["visual_metrics"]
            metrics["adjacent_comparisons"] = len(motions)
            metrics["motion_to_adjacent_mean"] = (
                round(sum(motions) / len(motions), 6) if motions else None
            )
            metrics["duplicate_similarity_max"] = (
                round(max(similarities), 6) if similarities else None
            )

        usable_metrics = [item["evidence"]["visual_metrics"] for item in decoded]
        select_candidate_representative_frames(
            candidate,
            metrics_available=bool(decoded),
        )
        candidate["visual_metrics"] = _aggregate_candidate_visual_metrics(
            usable_metrics,
            method=method,
        )

    return {
        "method": method,
        "frame_count": decoded_count,
        "warnings": list(dict.fromkeys(warnings)),
    }


def transcribe_with_local_faster_whisper(
    path: str | os.PathLike[str],
    *,
    model_path: str | os.PathLike[str],
    model_variant: str = "base",
    _model_identity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Transcribe with a pre-provisioned local base model on CPU/int8 only."""

    if model_variant != "base":
        raise MediaValidationError(
            "v1 transcription only permits the base model policy"
        )
    local_model = Path(model_path).expanduser()
    model_identity = dict(_model_identity or local_model_tree_identity(local_model))
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise AnalysisError("faster-whisper is not installed") from exc

    model = WhisperModel(
        str(local_model.resolve()),
        device="cpu",
        compute_type="int8",
        local_files_only=True,
    )
    segments, info = model.transcribe(
        str(Path(path)),
        # WhisperModel.transcribe is the non-batched path; the enforced policy
        # records this as batch_size=1 without invoking a batched adapter.
        beam_size=FASTER_WHISPER_POLICY["beam_size"],
        word_timestamps=FASTER_WHISPER_POLICY["word_timestamps"],
        vad_filter=FASTER_WHISPER_POLICY["vad_filter"],
        condition_on_previous_text=FASTER_WHISPER_POLICY["condition_on_previous_text"],
    )
    output_segments: list[dict[str, Any]] = []
    for segment in segments:
        output_segments.append(
            {
                "start": _round_time(segment.start),
                "end": _round_time(segment.end),
                "text": segment.text.strip(),
                "words": [
                    {
                        "start": _round_time(word.start),
                        "end": _round_time(word.end),
                        "word": word.word,
                        "probability": round(float(word.probability), 6),
                    }
                    for word in (segment.words or [])
                ],
            }
        )
    return {
        "engine": "faster-whisper",
        "engine_version": _optional_distribution_version("faster-whisper"),
        "policy": dict(FASTER_WHISPER_POLICY),
        # Preserve every content hash but never bind the transcript artifact to
        # the workstation-specific model directory.
        "model_identity": {
            key: value for key, value in model_identity.items() if key != "root"
        },
        "language": getattr(info, "language", None),
        "language_probability": _as_float(getattr(info, "language_probability", None)),
        "segments": output_segments,
    }


def _optional_distribution_version(distribution: str) -> str | None:
    try:
        return importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        return None


def _cache_signature(
    *,
    prefer_pyscenedetect: bool,
    expected_pyscenedetect_version: str,
    fallback_segment_seconds: float,
    signals_enabled: bool,
    transcript_model_path: str | os.PathLike[str] | None,
    max_sample_frames: int,
    transcript_model_identity: Mapping[str, Any] | None = None,
) -> str:
    model_identity: dict[str, Any] | None = None
    if transcript_model_path is not None:
        full_identity = dict(
            transcript_model_identity
            or local_model_tree_identity(transcript_model_path)
        )
        # The cache is portable across machines: bind it to every relative file
        # digest and the tree digest, but not the model directory's absolute path.
        model_identity = {
            "tree_sha256": full_identity["tree_sha256"],
            "file_count": full_identity["file_count"],
            "files": full_identity["files"],
            "policy": dict(FASTER_WHISPER_POLICY),
        }
    payload = {
        "analysis_schema_version": ANALYSIS_SCHEMA_VERSION,
        "analyzer_version": ANALYZER_VERSION,
        "prefer_pyscenedetect": prefer_pyscenedetect,
        "expected_pyscenedetect_version": expected_pyscenedetect_version,
        "fallback_segment_seconds": fallback_segment_seconds,
        "signals_enabled": signals_enabled,
        "transcript_model": model_identity,
        "max_sample_frames": max_sample_frames,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _load_cached_analysis(path: Path, signature: str) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if payload.get("analysis_signature") != signature:
        return None
    return payload


def analyze_source(
    path: str | os.PathLike[str],
    cache_root: str | os.PathLike[str],
    *,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    max_duration_seconds: float = DEFAULT_MAX_SOURCE_SECONDS,
    reject_unsupported: bool = True,
    prefer_pyscenedetect: bool = True,
    expected_pyscenedetect_version: str = PYSCENEDETECT_PIN,
    fallback_segment_seconds: float = DEFAULT_FALLBACK_SHOT_SECONDS,
    signals_enabled: bool = True,
    transcript_model_path: str | os.PathLike[str] | None = None,
    max_sample_frames: int = 120,
    refresh: bool = False,
    runner: Runner = _run_command,
    _probe: Mapping[str, Any] | None = None,
    input_id: str | None = None,
) -> dict[str, Any]:
    """Analyze one source into a content-addressed reusable cache."""

    source = Path(path).expanduser()
    probe = dict(
        _probe
        or probe_media(
            source,
            ffprobe_bin=ffprobe_bin,
            max_duration_seconds=max_duration_seconds,
            reject_unsupported=reject_unsupported,
            runner=runner,
        )
    )
    source_hash = sha256_file(source)
    transcript_model_identity = (
        local_model_tree_identity(transcript_model_path)
        if transcript_model_path is not None
        else None
    )
    signature = _cache_signature(
        prefer_pyscenedetect=prefer_pyscenedetect,
        expected_pyscenedetect_version=expected_pyscenedetect_version,
        fallback_segment_seconds=fallback_segment_seconds,
        signals_enabled=signals_enabled,
        transcript_model_path=transcript_model_path,
        max_sample_frames=max_sample_frames,
        transcript_model_identity=transcript_model_identity,
    )
    cache_key = hashlib.sha256(
        f"{source_hash}\0{signature}".encode("utf-8")
    ).hexdigest()
    cache_dir = Path(cache_root) / cache_key
    artifact = cache_dir / "analysis.json"
    if (
        not refresh
        and (cached := _load_cached_analysis(artifact, signature)) is not None
    ):
        cached["cache_hit"] = True
        return cached

    cache_dir.mkdir(parents=True, exist_ok=True)
    shot_result = detect_shots(
        source,
        duration=float(probe["duration"]),
        has_video=bool(probe["has_video"]),
        prefer_pyscenedetect=prefer_pyscenedetect,
        expected_pyscenedetect_version=expected_pyscenedetect_version,
        fallback_segment_seconds=fallback_segment_seconds,
    )
    signals = (
        analyze_signals(source, probe, ffmpeg_bin=ffmpeg_bin, runner=runner)
        if signals_enabled
        else {"video": {}, "audio": {}, "warnings": ["signal scan disabled"]}
    )

    # ASR runs at most once and precedes candidate construction so word-level
    # pauses can become preferred, auditable split boundaries.
    transcript: dict[str, Any] | None = None
    transcript_path: str | None = None
    if transcript_model_path is not None and probe["has_audio"]:
        transcript = transcribe_with_local_faster_whisper(
            source,
            model_path=transcript_model_path,
            model_variant="base",
            _model_identity=transcript_model_identity,
        )
        transcript_artifact = cache_dir / "transcript.json"
        _write_json(transcript_artifact, transcript)
        transcript_path = f"{cache_key}/transcript.json"

    candidates = build_candidate_moments(
        shot_result["shots"],
        signals=signals,
        transcript=transcript,
        shot_detection_method=str(shot_result.get("method", "provided_shots")),
    )
    annotate_candidate_signals(candidates, signals)

    evidence: dict[str, Any] = {
        "contact_sheet": None,
        "contact_sheets": [],
        "frame_count": 0,
        "visual_metrics": {
            "method": "not_applicable",
            "frame_count": 0,
            "warnings": [],
        },
        "warnings": [],
    }
    if probe["has_video"] and candidates:
        evidence = extract_evidence_frames(
            source,
            candidates,
            cache_dir,
            ffmpeg_bin=ffmpeg_bin,
            max_frames=max_sample_frames,
            runner=runner,
        )
        visual_metrics = analyze_evidence_visual_metrics(candidates, cache_dir)
        evidence["visual_metrics"] = visual_metrics
        evidence["warnings"] = list(
            dict.fromkeys(
                evidence.get("warnings", []) + visual_metrics.get("warnings", [])
            )
        )

    payload: dict[str, Any] = {
        "schema_version": ANALYSIS_SCHEMA_VERSION,
        "analyzer_version": ANALYZER_VERSION,
        "analysis_signature": signature,
        "cache_key": cache_key,
        "input_id": input_id,
        "source_hash": source_hash,
        # Cache artifacts must stay relocatable.  The project CLI prefixes this
        # cache-key-relative reference with ``cache/analysis`` when it builds a
        # revision-owned combined index.
        "cache_dir": cache_key,
        "cache_hit": False,
        "probe": probe,
        "shot_detection": {
            key: value for key, value in shot_result.items() if key != "shots"
        },
        "shots": shot_result["shots"],
        "candidates": candidates,
        "signals": signals,
        "evidence": evidence,
        "transcript": transcript,
        "transcript_path": transcript_path,
        "warnings": list(
            dict.fromkeys(
                probe.get("warnings", [])
                + shot_result.get("warnings", [])
                + signals.get("warnings", [])
                + evidence.get("warnings", [])
            )
        ),
    }
    _write_json(artifact, payload)
    return payload


def analyze_sources(
    paths: Sequence[str | os.PathLike[str]],
    cache_root: str | os.PathLike[str],
    *,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    max_total_duration_seconds: float = DEFAULT_MAX_SOURCE_SECONDS,
    reject_unsupported: bool = True,
    prefer_pyscenedetect: bool = True,
    expected_pyscenedetect_version: str = PYSCENEDETECT_PIN,
    fallback_segment_seconds: float = DEFAULT_FALLBACK_SHOT_SECONDS,
    signals_enabled: bool = True,
    transcript_model_path: str | os.PathLike[str] | None = None,
    max_sample_frames_per_source: int = 120,
    refresh: bool = False,
    runner: Runner = _run_command,
    input_ids: Sequence[str] | None = None,
    transcript_input_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Analyze a source set after enforcing the 30-minute total-duration limit.

    When ``transcript_input_ids`` is provided, ASR runs only for those registered
    inputs. If it is unset, an explicit model path preserves the legacy behavior
    of transcribing every source that has audio.
    """

    if not paths:
        raise MediaValidationError("At least one media source is required")
    if input_ids is not None and len(input_ids) != len(paths):
        raise MediaValidationError("input_ids must have one identifier per source")
    if transcript_input_ids:
        if transcript_model_path is None:
            raise MediaValidationError(
                "transcript_input_ids requires an explicit local transcript model"
            )
        if input_ids is None:
            raise MediaValidationError(
                "transcript_input_ids requires registered input_ids"
            )
        registered_ids = set(input_ids)
        unknown_ids = sorted(transcript_input_ids - registered_ids)
        if unknown_ids:
            raise MediaValidationError(
                "Unknown transcript input identifiers: " + ", ".join(unknown_ids)
            )
    probes = [
        probe_media(
            path,
            ffprobe_bin=ffprobe_bin,
            max_duration_seconds=max_total_duration_seconds,
            reject_unsupported=reject_unsupported,
            runner=runner,
        )
        for path in paths
    ]
    total_duration = sum(float(probe["duration"]) for probe in probes)
    if total_duration > max_total_duration_seconds + 1e-6:
        raise MediaValidationError(
            f"Source set exceeds the {max_total_duration_seconds:g}s total limit "
            f"({total_duration:.3f}s)"
        )

    normalized_input_ids: Sequence[str | None] = input_ids or [None] * len(paths)
    sources = [
        analyze_source(
            path,
            cache_root,
            ffmpeg_bin=ffmpeg_bin,
            ffprobe_bin=ffprobe_bin,
            max_duration_seconds=max_total_duration_seconds,
            reject_unsupported=reject_unsupported,
            prefer_pyscenedetect=prefer_pyscenedetect,
            expected_pyscenedetect_version=expected_pyscenedetect_version,
            fallback_segment_seconds=fallback_segment_seconds,
            signals_enabled=signals_enabled,
            transcript_model_path=(
                transcript_model_path
                if transcript_input_ids is None or input_id in transcript_input_ids
                else None
            ),
            max_sample_frames=max_sample_frames_per_source,
            refresh=refresh,
            runner=runner,
            _probe=probe,
            input_id=input_id,
        )
        for path, probe, input_id in zip(paths, probes, normalized_input_ids)
    ]
    return {
        "schema_version": ANALYSIS_SCHEMA_VERSION,
        "source_count": len(sources),
        "total_duration": _round_time(total_duration),
        "max_total_duration": float(max_total_duration_seconds),
        "sources": sources,
    }


def _fallback_beat_map(
    duration: float, fallback_bpm: float, warning: str | None = None
) -> dict[str, Any]:
    if fallback_bpm <= 0:
        raise ValueError("fallback_bpm must be positive")
    period = 60.0 / fallback_bpm
    beats: list[float] = []
    cursor = 0.0
    while cursor < duration - 1e-6:
        beats.append(_round_time(cursor))
        cursor += period
    return {
        "method": "fallback_grid",
        "tempo_bpm": float(fallback_bpm),
        "confidence": 0.0,
        "beats": beats,
        "energy": [],
        "warnings": [warning] if warning else [],
    }


def _tempo_scalar(value: Any) -> float:
    if hasattr(value, "item"):
        try:
            return float(value.item())
        except (TypeError, ValueError):
            pass
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return float(value[0]) if value else 0.0
    return float(value)


def analyze_music(
    path: str | os.PathLike[str],
    *,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    prefer_librosa: bool = True,
    fallback_bpm: float = 120.0,
    runner: Runner = _run_command,
) -> dict[str, Any]:
    """Build a beat map with optional librosa and a deterministic beat-grid fallback."""

    probe = probe_media(
        path,
        ffprobe_bin=ffprobe_bin,
        reject_unsupported=True,
        runner=runner,
    )
    if not probe["has_audio"]:
        raise MediaValidationError(f"Music input has no audio stream: {path}")
    duration = float(probe["duration"])
    if not prefer_librosa:
        return _fallback_beat_map(duration, fallback_bpm, "librosa analysis disabled")

    try:
        import librosa
        import numpy as np
    except ImportError as exc:
        return _fallback_beat_map(duration, fallback_bpm, f"librosa unavailable: {exc}")

    try:
        with tempfile.TemporaryDirectory(prefix="codex-video-beats-") as temporary:
            wav = Path(temporary) / "music.wav"
            args = [
                ffmpeg_bin,
                "-hide_banner",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-i",
                str(Path(path)),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "22050",
                "-c:a",
                "pcm_s16le",
                str(wav),
            ]
            completed = _invoke_runner(runner, args, timeout=max(120, duration * 2))
            if completed.returncode != 0 or not wav.exists():
                raise AnalysisError("FFmpeg could not decode music for beat analysis")

            audio, sample_rate = librosa.load(str(wav), sr=None, mono=True)
            onset = librosa.onset.onset_strength(y=audio, sr=sample_rate)
            tempo, beat_frames = librosa.beat.beat_track(
                onset_envelope=onset, sr=sample_rate, units="frames"
            )
            beat_times = [
                _round_time(value)
                for value in librosa.frames_to_time(
                    beat_frames, sr=sample_rate
                ).tolist()
                if value < duration
            ]
            if len(beat_times) < 2:
                raise AnalysisError("librosa found too few beats")

            onset_values = np.asarray(onset, dtype=float)
            maximum = float(np.max(onset_values)) if onset_values.size else 0.0
            energy = [
                round(float(onset_values[int(frame)] / maximum), 6)
                if maximum > 0 and int(frame) < onset_values.size
                else 0.0
                for frame in beat_frames
            ]
            intervals = np.diff(np.asarray(beat_times, dtype=float))
            coefficient = (
                float(np.std(intervals) / np.mean(intervals))
                if intervals.size and float(np.mean(intervals)) > 0
                else 1.0
            )
            confidence = max(
                0.0, min(1.0, (len(beat_times) / 8.0) * (1.0 - coefficient / 0.2))
            )
            return {
                "method": "librosa",
                "librosa_version": importlib.metadata.version("librosa"),
                "tempo_bpm": round(_tempo_scalar(tempo), 6),
                "confidence": round(confidence, 6),
                "beats": beat_times,
                "energy": energy,
                "warnings": [],
            }
    except Exception as exc:  # Beat analysis should not block deterministic editing.
        return _fallback_beat_map(
            duration, fallback_bpm, f"librosa analysis failed: {exc}"
        )


def _stable_machine_analysis(value: Any) -> Any:
    """Remove run state and semantic overlays from the machine-analysis digest."""

    if isinstance(value, Mapping):
        return {
            key: _stable_machine_analysis(child)
            for key, child in value.items()
            if key not in {"cache_hit", "semantic_annotations"}
        }
    if isinstance(value, list):
        return [_stable_machine_analysis(child) for child in value]
    return value


def machine_analysis_sha256(analysis: Mapping[str, Any]) -> str:
    """Return the canonical digest to which semantic annotations are bound."""

    try:
        encoded = json.dumps(
            _stable_machine_analysis(analysis),
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise SemanticAnnotationValidationError(
            [f"analysis is not canonical JSON: {exc}"]
        ) from exc
    return hashlib.sha256(encoded).hexdigest()


def _semantic_time_us(value: Any, field: str, errors: list[str]) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        errors.append(f"{field} must be an integer number of microseconds")
        return 0
    return value


def _analysis_seconds_us(value: Any, field: str, errors: list[str]) -> int:
    number = _as_float(value)
    if number is None:
        errors.append(f"machine analysis {field} must be finite seconds")
        return 0
    return int(round(number * 1_000_000))


def _semantic_string(value: Any, field: str, errors: list[str]) -> str:
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{field} must be a non-empty string")
        return ""
    return value.strip()


def _semantic_candidate_catalog(
    analysis: Mapping[str, Any], errors: list[str]
) -> dict[tuple[str, str], dict[str, Any]]:
    raw_sources = analysis.get("sources")
    if not isinstance(raw_sources, list):
        errors.append("analysis.sources must be an array")
        return {}
    catalog: dict[tuple[str, str], dict[str, Any]] = {}
    seen_inputs: set[str] = set()
    for source_index, source in enumerate(raw_sources):
        source_field = f"analysis.sources[{source_index}]"
        if not isinstance(source, Mapping):
            errors.append(f"{source_field} must be an object")
            continue
        input_id = source.get("input_id")
        candidates = source.get("candidates", [])
        if not isinstance(candidates, list):
            errors.append(f"{source_field}.candidates must be an array")
            continue
        if not candidates:
            continue
        if not isinstance(input_id, str) or not input_id.strip():
            errors.append(f"{source_field}.input_id is required when candidates exist")
            continue
        input_id = input_id.strip()
        if input_id in seen_inputs:
            errors.append(f"analysis contains duplicate input_id: {input_id}")
            continue
        seen_inputs.add(input_id)
        for candidate_index, candidate in enumerate(candidates):
            candidate_field = f"{source_field}.candidates[{candidate_index}]"
            if not isinstance(candidate, Mapping):
                errors.append(f"{candidate_field} must be an object")
                continue
            candidate_id = candidate.get("id")
            if not isinstance(candidate_id, str) or not candidate_id.strip():
                errors.append(f"{candidate_field}.id must be a non-empty string")
                continue
            candidate_id = candidate_id.strip()
            key = (input_id, candidate_id)
            if key in catalog:
                errors.append(
                    f"analysis contains duplicate candidate_id {candidate_id} for {input_id}"
                )
                continue
            start_us = _analysis_seconds_us(
                candidate.get("start"), f"{candidate_field}.start", errors
            )
            end_us = _analysis_seconds_us(
                candidate.get("end"), f"{candidate_field}.end", errors
            )
            if start_us < 0 or end_us <= start_us:
                errors.append(f"{candidate_field} has an invalid source range")

            known_evidence_us: set[int] = set()
            raw_evidence = candidate.get("evidence_frames", [])
            if isinstance(raw_evidence, list):
                for evidence_index, evidence in enumerate(raw_evidence):
                    if not isinstance(evidence, Mapping):
                        errors.append(
                            f"{candidate_field}.evidence_frames[{evidence_index}] must be an object"
                        )
                        continue
                    source_time = evidence.get("source_time")
                    if source_time is not None:
                        known_evidence_us.add(
                            _analysis_seconds_us(
                                source_time,
                                f"{candidate_field}.evidence_frames[{evidence_index}].source_time",
                                errors,
                            )
                        )
            else:
                errors.append(f"{candidate_field}.evidence_frames must be an array")
            raw_strip = candidate.get("temporal_strip", [])
            if isinstance(raw_strip, list):
                for strip_index, source_time in enumerate(raw_strip):
                    known_evidence_us.add(
                        _analysis_seconds_us(
                            source_time,
                            f"{candidate_field}.temporal_strip[{strip_index}]",
                            errors,
                        )
                    )
            else:
                errors.append(f"{candidate_field}.temporal_strip must be an array")
            known_evidence_us = {
                timestamp
                for timestamp in known_evidence_us
                if start_us <= timestamp <= end_us
            }
            catalog[key] = {
                "start_us": start_us,
                "end_us": end_us,
                "known_evidence_us": known_evidence_us,
            }
    return catalog


_SEMANTIC_TOP_LEVEL_FIELDS = {
    "schema_version",
    "machine_analysis_sha256",
    "annotations",
}
_SEMANTIC_ANNOTATION_FIELDS = {
    "input_id",
    "candidate_id",
    "subject",
    "action",
    "place",
    "mood",
    "camera_behavior",
    "continuity_anchors",
    "usable_source_start_us",
    "usable_source_duration_us",
    "confidence",
    "evidence_timecodes_us",
}


def pending_semantic_annotations(analysis: Mapping[str, Any]) -> dict[str, Any]:
    """Create the explicit state that blocks narrative work pending Codex review."""

    errors: list[str] = []
    catalog = _semantic_candidate_catalog(analysis, errors)
    if errors:
        raise SemanticAnnotationValidationError(errors)
    return {
        "schema_version": SEMANTIC_ANNOTATIONS_SCHEMA_VERSION,
        "status": "pending",
        "machine_analysis_sha256": machine_analysis_sha256(analysis),
        "candidate_count": len(catalog),
        "annotations": [],
    }


def validate_semantic_annotations(
    draft: Mapping[str, Any],
    analysis: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate complete Codex annotations against exact analyzed candidates."""

    errors: list[str] = []
    if not isinstance(draft, Mapping):
        raise SemanticAnnotationValidationError(["semantic artifact must be an object"])
    unknown_top = sorted(set(draft) - _SEMANTIC_TOP_LEVEL_FIELDS)
    if unknown_top:
        errors.append("unknown top-level fields: " + ", ".join(unknown_top))
    if draft.get("schema_version") != SEMANTIC_ANNOTATIONS_SCHEMA_VERSION:
        errors.append(
            f'schema_version must equal "{SEMANTIC_ANNOTATIONS_SCHEMA_VERSION}"'
        )

    catalog = _semantic_candidate_catalog(analysis, errors)
    analysis_digest = machine_analysis_sha256(analysis)
    claimed_digest = draft.get("machine_analysis_sha256")
    if claimed_digest is not None and claimed_digest != analysis_digest:
        errors.append("machine_analysis_sha256 does not match this analysis result")

    raw_annotations = draft.get("annotations")
    if not isinstance(raw_annotations, list):
        errors.append("annotations must be an array")
        raw_annotations = []
    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for index, raw in enumerate(raw_annotations):
        field = f"annotations[{index}]"
        if not isinstance(raw, Mapping):
            errors.append(f"{field} must be an object")
            continue
        unknown_fields = sorted(set(raw) - _SEMANTIC_ANNOTATION_FIELDS)
        missing_fields = sorted(_SEMANTIC_ANNOTATION_FIELDS - set(raw))
        if unknown_fields:
            errors.append(f"{field} has unknown fields: {', '.join(unknown_fields)}")
        if missing_fields:
            errors.append(f"{field} is missing fields: {', '.join(missing_fields)}")

        input_id = _semantic_string(raw.get("input_id"), f"{field}.input_id", errors)
        candidate_id = _semantic_string(
            raw.get("candidate_id"), f"{field}.candidate_id", errors
        )
        key = (input_id, candidate_id)
        candidate = catalog.get(key)
        if input_id and candidate_id and candidate is None:
            errors.append(
                f"{field} references unknown candidate {input_id}/{candidate_id}"
            )
        if key in seen:
            errors.append(f"{field} duplicates candidate {input_id}/{candidate_id}")
        seen.add(key)

        anchors_raw = raw.get("continuity_anchors")
        anchors: list[str] = []
        if not isinstance(anchors_raw, list):
            errors.append(f"{field}.continuity_anchors must be an array")
        else:
            for anchor_index, anchor in enumerate(anchors_raw):
                anchors.append(
                    _semantic_string(
                        anchor,
                        f"{field}.continuity_anchors[{anchor_index}]",
                        errors,
                    )
                )
            if len(anchors) != len(set(anchors)):
                errors.append(f"{field}.continuity_anchors must not contain duplicates")

        usable_start_us = _semantic_time_us(
            raw.get("usable_source_start_us"),
            f"{field}.usable_source_start_us",
            errors,
        )
        usable_duration_us = _semantic_time_us(
            raw.get("usable_source_duration_us"),
            f"{field}.usable_source_duration_us",
            errors,
        )
        if usable_start_us < 0 or usable_duration_us <= 0:
            errors.append(
                f"{field} usable source range requires non-negative start and positive duration"
            )
        if candidate is not None:
            usable_end_us = usable_start_us + usable_duration_us
            if (
                usable_start_us < candidate["start_us"]
                or usable_end_us > candidate["end_us"]
            ):
                errors.append(f"{field} usable source range is outside its candidate")

        confidence_raw = raw.get("confidence")
        if isinstance(confidence_raw, bool) or not isinstance(
            confidence_raw, (int, float)
        ):
            errors.append(f"{field}.confidence must be a number from 0 to 1")
            confidence = 0.0
        else:
            confidence = float(confidence_raw)
            if not math.isfinite(confidence) or not 0.0 <= confidence <= 1.0:
                errors.append(f"{field}.confidence must be a number from 0 to 1")

        raw_timecodes = raw.get("evidence_timecodes_us")
        timecodes: list[int] = []
        if not isinstance(raw_timecodes, list) or not raw_timecodes:
            errors.append(f"{field}.evidence_timecodes_us must be a non-empty array")
        else:
            for timecode_index, timecode in enumerate(raw_timecodes):
                normalized_timecode = _semantic_time_us(
                    timecode,
                    f"{field}.evidence_timecodes_us[{timecode_index}]",
                    errors,
                )
                timecodes.append(normalized_timecode)
                if candidate is not None:
                    if (
                        not candidate["start_us"]
                        <= normalized_timecode
                        <= candidate["end_us"]
                    ):
                        errors.append(
                            f"{field}.evidence_timecodes_us[{timecode_index}] is outside its candidate"
                        )
                    elif normalized_timecode not in candidate["known_evidence_us"]:
                        errors.append(
                            f"{field}.evidence_timecodes_us[{timecode_index}] "
                            "does not reference a sampled evidence timecode"
                        )
            if len(timecodes) != len(set(timecodes)):
                errors.append(
                    f"{field}.evidence_timecodes_us must not contain duplicates"
                )

        normalized.append(
            {
                "input_id": input_id,
                "candidate_id": candidate_id,
                "subject": _semantic_string(
                    raw.get("subject"), f"{field}.subject", errors
                ),
                "action": _semantic_string(
                    raw.get("action"), f"{field}.action", errors
                ),
                "place": _semantic_string(raw.get("place"), f"{field}.place", errors),
                "mood": _semantic_string(raw.get("mood"), f"{field}.mood", errors),
                "camera_behavior": _semantic_string(
                    raw.get("camera_behavior"), f"{field}.camera_behavior", errors
                ),
                "continuity_anchors": anchors,
                "usable_source_start_us": usable_start_us,
                "usable_source_duration_us": usable_duration_us,
                "confidence": round(confidence, 6),
                "evidence_timecodes_us": sorted(timecodes),
            }
        )

    expected = set(catalog)
    missing_candidates = sorted(expected - seen)
    unexpected_candidates = sorted(seen - expected)
    if missing_candidates:
        errors.append(
            "missing candidate annotations: "
            + ", ".join(
                f"{input_id}/{candidate_id}"
                for input_id, candidate_id in missing_candidates
            )
        )
    if unexpected_candidates:
        errors.append(
            "unknown candidate annotations: "
            + ", ".join(
                f"{input_id}/{candidate_id}"
                for input_id, candidate_id in unexpected_candidates
            )
        )
    if errors:
        raise SemanticAnnotationValidationError(errors)

    normalized.sort(key=lambda item: (item["input_id"], item["candidate_id"]))
    return {
        "schema_version": SEMANTIC_ANNOTATIONS_SCHEMA_VERSION,
        "status": "complete",
        "machine_analysis_sha256": analysis_digest,
        "candidate_count": len(catalog),
        "annotations": normalized,
    }


def attach_semantic_annotations(
    analysis: Mapping[str, Any],
    draft: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return an index with either normalized annotations or explicit pending state."""

    combined = dict(analysis)
    combined["semantic_annotations"] = (
        validate_semantic_annotations(draft, analysis)
        if draft is not None
        else pending_semantic_annotations(analysis)
    )
    return combined


def build_parser() -> argparse.ArgumentParser:
    """Build the installed ``codex-video-analyze`` command parser."""

    parser = argparse.ArgumentParser(
        description="Analyze media already registered in a codex-video-editor project."
    )
    parser.add_argument("project", type=Path, help="Initialized project directory")
    parser.add_argument(
        "--input-id",
        action="append",
        dest="input_ids",
        help="Analyze only this registered input ID; repeat as needed (default: all)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Optional output path; default is cache/indexes/<content-hash>.json",
    )
    parser.add_argument("--ffmpeg", default="ffmpeg", help="FFmpeg executable")
    parser.add_argument("--ffprobe", default="ffprobe", help="ffprobe executable")
    parser.add_argument(
        "--allow-unsupported",
        action="store_true",
        help="Flag rather than reject HDR or audio with more than two channels",
    )
    parser.add_argument(
        "--no-scenedetect",
        action="store_true",
        help="Use deterministic fixed segmentation even when PySceneDetect is installed",
    )
    parser.add_argument(
        "--pyscenedetect-version",
        default=PYSCENEDETECT_PIN,
        help=f"Required optional PySceneDetect version (default: {PYSCENEDETECT_PIN})",
    )
    parser.add_argument(
        "--fallback-shot-seconds", type=float, default=6.0, help="Fallback segment size"
    )
    parser.add_argument("--no-signals", action="store_true", help="Skip signal scans")
    parser.add_argument(
        "--transcript-model",
        type=Path,
        help="Explicit local faster-whisper base model directory; never downloaded",
    )
    parser.add_argument(
        "--transcribe-input-id",
        action="append",
        default=[],
        help="Registered audio/video input to transcribe; repeat as needed",
    )
    parser.add_argument(
        "--max-sample-frames",
        type=int,
        default=120,
        help="Maximum evidence frames per source",
    )
    parser.add_argument(
        "--fallback-bpm", type=float, default=120.0, help="Beat-grid fallback tempo"
    )
    parser.add_argument("--no-librosa", action="store_true")
    parser.add_argument(
        "--semantic-annotations",
        type=Path,
        help=(
            "Strict Codex semantic-annotation draft JSON, resolved relative to the project; "
            "when omitted the immutable index records semantic status pending"
        ),
    )
    parser.add_argument(
        "--refresh", action="store_true", help="Ignore matching cache entries"
    )
    return parser


def _select_inputs(
    manifest: dict[str, Any],
    requested: list[str] | None,
    *,
    error_type: type[Exception] | None = None,
) -> list[dict[str, Any]]:
    if error_type is None:
        from .project import ProjectError

        error_type = ProjectError
    by_id = {item["input_id"]: item for item in manifest["inputs"]}
    selected_ids = requested or list(by_id)
    unknown = sorted(set(selected_ids).difference(by_id))
    if unknown:
        raise error_type("unknown input_id values: " + ", ".join(unknown))
    if len(selected_ids) != len(set(selected_ids)):
        raise error_type("--input-id values must not be repeated")
    return [by_id[input_id] for input_id in selected_ids]


def _stable_analysis(value: object) -> object:
    """Remove run-state fields that must not change a content artifact hash."""

    if isinstance(value, dict):
        return {
            key: _stable_analysis(child)
            for key, child in value.items()
            if key != "cache_hit"
        }
    if isinstance(value, list):
        return [_stable_analysis(child) for child in value]
    return value


def _default_cli_dependencies() -> AnalyzeCliDependencies:
    from .common import canonical_json_bytes, sha256_bytes, write_json
    from .project import ProjectError, load_inputs_manifest, resolve_input_path

    return AnalyzeCliDependencies(
        load_inputs_manifest=load_inputs_manifest,
        resolve_input_path=resolve_input_path,
        analyze_sources=analyze_sources,
        analyze_music=analyze_music,
        attach_semantic_annotations=attach_semantic_annotations,
        canonical_json_bytes=canonical_json_bytes,
        sha256_bytes=sha256_bytes,
        write_json=write_json,
        project_error=ProjectError,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    dependencies: AnalyzeCliDependencies | None = None,
) -> int:
    """Run the installed media-analysis command."""

    args = build_parser().parse_args(argv)
    if args.fallback_shot_seconds <= 0:
        raise SystemExit("--fallback-shot-seconds must be positive")
    if args.max_sample_frames < 0:
        raise SystemExit("--max-sample-frames must be non-negative")
    dependencies = dependencies or _default_cli_dependencies()
    project = args.project.expanduser().resolve()
    try:
        manifest = dependencies.load_inputs_manifest(project, verify_files=True)
        selected = _select_inputs(
            manifest,
            args.input_ids,
            error_type=dependencies.project_error,
        )
        selected_ids = [item["input_id"] for item in selected]
        transcribe_ids = set(args.transcribe_input_id)
        unknown_transcripts = sorted(transcribe_ids.difference(selected_ids))
        if unknown_transcripts:
            raise dependencies.project_error(
                "transcription input IDs must be selected registered inputs: "
                + ", ".join(unknown_transcripts)
            )
        if transcribe_ids and args.transcript_model is None:
            raise dependencies.project_error(
                "--transcribe-input-id requires --transcript-model"
            )
        if args.transcript_model is not None and not transcribe_ids:
            raise dependencies.project_error(
                "--transcript-model requires at least one explicit --transcribe-input-id"
            )
        paths = [
            dependencies.resolve_input_path(
                project,
                item["input_id"],
                manifest=manifest,
            )
            for item in selected
        ]
        cache_root = project / "cache" / "analysis"
        result = dependencies.analyze_sources(
            paths,
            cache_root,
            ffmpeg_bin=args.ffmpeg,
            ffprobe_bin=args.ffprobe,
            max_total_duration_seconds=DEFAULT_MAX_SOURCE_SECONDS,
            reject_unsupported=not args.allow_unsupported,
            prefer_pyscenedetect=not args.no_scenedetect,
            expected_pyscenedetect_version=args.pyscenedetect_version,
            fallback_segment_seconds=args.fallback_shot_seconds,
            signals_enabled=not args.no_signals,
            transcript_model_path=args.transcript_model,
            transcript_input_ids=transcribe_ids,
            max_sample_frames_per_source=args.max_sample_frames,
            refresh=args.refresh,
            input_ids=selected_ids,
        )
        beat_maps: dict[str, dict[str, Any]] = {}
        for item, path in zip(selected, paths):
            if item.get("kind") == "audio" and item.get("audio_role") == "music":
                beat_maps[item["input_id"]] = dependencies.analyze_music(
                    path,
                    ffmpeg_bin=args.ffmpeg,
                    ffprobe_bin=args.ffprobe,
                    prefer_librosa=not args.no_librosa,
                    fallback_bpm=args.fallback_bpm,
                )
        result = _stable_analysis(result)
        assert isinstance(result, dict)
        # Convert cache-key-relative references into project-relative paths.
        # Absolute workspace paths would make identical analysis differ after a
        # project move and would leave stale transcript pointers in reused cache.
        for source_result in result.get("sources", []):
            if not isinstance(source_result, dict):
                continue
            cache_key = source_result.get("cache_key")
            if not isinstance(cache_key, str):
                continue
            cache_reference = f"cache/analysis/{cache_key}"
            source_result["cache_dir"] = cache_reference
            if source_result.get("transcript_path"):
                source_result["transcript_path"] = f"{cache_reference}/transcript.json"
        result["input_manifest_sha256"] = dependencies.sha256_bytes(
            dependencies.canonical_json_bytes(manifest)
        )
        result["beat_maps"] = beat_maps
        semantic_draft = None
        if args.semantic_annotations is not None:
            semantic_path = args.semantic_annotations.expanduser()
            if not semantic_path.is_absolute():
                semantic_path = project / semantic_path
            semantic_draft = json.loads(semantic_path.read_text(encoding="utf-8"))
        result = dependencies.attach_semantic_annotations(result, semantic_draft)
        digest = dependencies.sha256_bytes(dependencies.canonical_json_bytes(result))
        output = args.output or project / "cache" / "indexes" / f"{digest}.json"
        if not output.is_absolute():
            output = project / output
        if output.exists():
            existing = json.loads(output.read_text(encoding="utf-8"))
            if dependencies.canonical_json_bytes(
                existing
            ) != dependencies.canonical_json_bytes(result):
                raise dependencies.project_error(
                    f"refusing to overwrite a different analysis artifact: {output}"
                )
        else:
            dependencies.write_json(output, result)
    except (
        AnalysisError,
        dependencies.project_error,
        OSError,
        ValueError,
        json.JSONDecodeError,
    ) as exc:
        print(f"analysis failed: {exc}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {"artifact": str(output.resolve()), "sha256": digest}, sort_keys=True
        )
    )
    return 0


def save_analysis(path: str | os.PathLike[str], payload: Mapping[str, Any]) -> Path:
    """Write a stable JSON analysis artifact."""

    output = Path(path)
    _write_json(output, payload)
    return output


__all__ = [
    "ANALYSIS_SCHEMA_VERSION",
    "SEMANTIC_ANNOTATIONS_SCHEMA_VERSION",
    "AnalyzeCliDependencies",
    "AnalysisError",
    "MediaValidationError",
    "SemanticAnnotationValidationError",
    "PYSCENEDETECT_PIN",
    "analyze_music",
    "analyze_signals",
    "analyze_source",
    "analyze_sources",
    "annotate_candidate_signals",
    "attach_semantic_annotations",
    "build_candidate_boundary_hints",
    "build_parser",
    "build_candidate_moments",
    "detect_shots",
    "extract_evidence_frames",
    "machine_analysis_sha256",
    "main",
    "pending_semantic_annotations",
    "probe_media",
    "save_analysis",
    "select_candidate_representative_frames",
    "sha256_file",
    "transcribe_with_local_faster_whisper",
    "validate_semantic_annotations",
]
