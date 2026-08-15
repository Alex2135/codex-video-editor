"""Technical quality checks and cut-review generation for rendered video."""

from __future__ import annotations

import html
import json
import math
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .common import (
    DataError,
    canonical_json_bytes,
    load_json,
    sha256_bytes,
    sha256_file,
    write_json,
)
from .models import ValidationError, validate_timeline
from .project import (
    ProjectError,
    input_index,
    load_revision_brief,
    validate_render_lock_provenance,
)


QC_SCHEMA_VERSION = "1.0"
HDR_TRANSFERS = frozenset({"smpte2084", "arib-std-b67"})
BLACK_RE = re.compile(r"black_start:(?P<start>[0-9.]+).*?black_end:(?P<end>[0-9.]+)")
FREEZE_START_RE = re.compile(r"freeze_start:\s*(?P<start>[0-9.]+)")
FREEZE_END_RE = re.compile(r"freeze_end:\s*(?P<end>[0-9.]+)")
SILENCE_START_RE = re.compile(r"silence_start:\s*(?P<start>-?[0-9.]+)")
SILENCE_END_RE = re.compile(r"silence_end:\s*(?P<end>[0-9.]+)")
LOUDNESS_RE = re.compile(r"\{\s*\"input_i\".*?\}", re.DOTALL)

DEFAULT_QC_CONFIG: dict[str, Any] = {
    "schema_version": QC_SCHEMA_VERSION,
    "av_drift_seconds": 0.050,
    "loudness_tolerance_lu": 1.0,
    "black_detection_seconds": 0.50,
    "black_block_seconds": 0.50,
    "freeze_detection_seconds": 1.0,
    "freeze_warning_seconds": 1.50,
    "freeze_block_seconds": 2.0,
    "silence_detection_seconds": 0.50,
    "silence_warning_seconds": 0.50,
    "silence_block_seconds": 2.0,
    "silence_edge_grace_seconds": 0.25,
    "black_pixel_threshold": 0.10,
    "freeze_noise_db": -60.0,
    "silence_noise_db": -50.0,
    "cut_review_offset_seconds": 0.10,
}


class QCError(RuntimeError):
    """Raised when QC cannot execute or its inputs are invalid."""


def _sha256(path: Path) -> str:
    try:
        return sha256_file(path)
    except DataError as exc:
        raise QCError(str(exc)) from exc


def _run(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(args), capture_output=True, check=False, text=True, encoding="utf-8"
        )
    except OSError as exc:
        raise QCError(f"cannot execute {args[0]}: {exc}") from exc


def _fraction(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError("boolean is not a frame rate")
    if isinstance(value, str) and "/" in value:
        numerator, denominator = value.split("/", 1)
        return float(numerator) / float(denominator)
    return float(value)


def _finite_float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _fraction_or_none(value: Any) -> float | None:
    try:
        result = _fraction(value)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return result if math.isfinite(result) else None


def _normalized_config(
    overrides: Mapping[str, Any] | None,
    *,
    profile: str,
    generate_review: bool,
    ffmpeg: str,
    ffprobe: str,
) -> dict[str, Any]:
    config = dict(DEFAULT_QC_CONFIG)
    if overrides:
        unknown = sorted(set(overrides).difference(DEFAULT_QC_CONFIG))
        if unknown:
            raise QCError(f"unknown QC configuration keys: {', '.join(unknown)}")
        config.update(dict(overrides))
    if config.get("schema_version") != QC_SCHEMA_VERSION:
        raise QCError(f"QC config schema_version must equal {QC_SCHEMA_VERSION!r}")
    numeric_keys = set(DEFAULT_QC_CONFIG).difference({"schema_version"})
    for key in sorted(numeric_keys):
        value = _finite_float(config.get(key))
        if value is None:
            raise QCError(f"QC config {key} must be a finite number")
        config[key] = value
    for key in (
        "av_drift_seconds",
        "loudness_tolerance_lu",
        "black_detection_seconds",
        "black_block_seconds",
        "freeze_detection_seconds",
        "freeze_warning_seconds",
        "freeze_block_seconds",
        "silence_detection_seconds",
        "silence_warning_seconds",
        "silence_block_seconds",
        "silence_edge_grace_seconds",
        "black_pixel_threshold",
        "cut_review_offset_seconds",
    ):
        if config[key] < 0:
            raise QCError(f"QC config {key} must be non-negative")
    if config["freeze_block_seconds"] < config["freeze_warning_seconds"]:
        raise QCError("freeze_block_seconds must be >= freeze_warning_seconds")
    if config["silence_block_seconds"] < config["silence_warning_seconds"]:
        raise QCError("silence_block_seconds must be >= silence_warning_seconds")
    # Invocation choices affect detection output and therefore belong in the
    # effective configuration hash even though they are not user thresholds.
    config["profile"] = profile
    config["generate_cut_review"] = bool(generate_review)
    config["ffmpeg_command"] = ffmpeg
    config["ffprobe_command"] = ffprobe
    return config


def probe_render(path: Path, ffprobe: str = "ffprobe") -> dict[str, Any]:
    """Return complete stream and container metadata for a rendered file."""

    result = _run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(path),
        ]
    )
    if result.returncode != 0:
        raise QCError(f"ffprobe failed: {result.stderr[-2000:]}")
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise QCError("ffprobe returned invalid JSON") from exc
    if not isinstance(value, dict):
        raise QCError("ffprobe returned a non-object result")
    return value


def _stream_duration(stream: Mapping[str, Any], fallback: float | None) -> float | None:
    value = stream.get("duration")
    if value not in (None, "N/A"):
        return _finite_float(value)
    return fallback


def _stream_start(stream: Mapping[str, Any], fallback: float = 0.0) -> float | None:
    value = stream.get("start_time")
    return _finite_float(value) if value not in (None, "N/A") else fallback


def _parse_ranges(
    text: str,
    start_re: re.Pattern[str],
    end_re: re.Pattern[str],
    duration: float,
) -> list[dict[str, float]]:
    starts = [float(match.group("start")) for match in start_re.finditer(text)]
    ends = [float(match.group("end")) for match in end_re.finditer(text)]
    if len(starts) > len(ends):
        ends.append(duration)
    return [
        {"start": start, "end": end, "duration": max(0.0, end - start)}
        for start, end in zip(starts, ends)
    ]


def analyze_signals(
    path: Path,
    duration: float,
    target_lufs: float,
    target_peak: float,
    ffmpeg: str = "ffmpeg",
    *,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Scan the complete output for visual/audio anomalies and loudness."""

    settings = dict(DEFAULT_QC_CONFIG)
    if config:
        settings.update(config)
    graph = (
        f"[0:v:0]blackdetect=d={settings['black_detection_seconds']}:"
        f"pix_th={settings['black_pixel_threshold']},"
        f"freezedetect=n={settings['freeze_noise_db']}dB:"
        f"d={settings['freeze_detection_seconds']}[v];"
        f"[0:a:0]silencedetect=n={settings['silence_noise_db']}dB:"
        f"d={settings['silence_detection_seconds']},"
        f"loudnorm=I={target_lufs}:LRA=11:TP={target_peak}:print_format=json[a]"
    )
    result = _run(
        [
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-i",
            str(path),
            "-filter_complex",
            graph,
            "-map",
            "[v]",
            "-map",
            "[a]",
            "-f",
            "null",
            os.devnull,
        ]
    )
    if result.returncode != 0:
        raise QCError(f"signal analysis failed: {result.stderr[-2000:]}")
    log = result.stderr
    black = [
        {
            "start": float(match.group("start")),
            "end": float(match.group("end")),
            "duration": float(match.group("end")) - float(match.group("start")),
        }
        for match in BLACK_RE.finditer(log)
    ]
    freezes = _parse_ranges(log, FREEZE_START_RE, FREEZE_END_RE, duration)
    silence = _parse_ranges(log, SILENCE_START_RE, SILENCE_END_RE, duration)
    loudness_matches = LOUDNESS_RE.findall(log)
    try:
        loudness = json.loads(loudness_matches[-1]) if loudness_matches else None
    except json.JSONDecodeError as exc:
        raise QCError("loudness analysis returned malformed JSON") from exc
    return {"black": black, "freeze": freezes, "silence": silence, "loudness": loudness}


def _word_ranges(transcript: Mapping[str, Any]) -> list[tuple[float, float]]:
    words: list[tuple[float, float]] = []
    for segment in transcript.get("segments", []):
        if not isinstance(segment, Mapping):
            continue
        for word in segment.get("words", []):
            if not isinstance(word, Mapping) or "start" not in word or "end" not in word:
                continue
            start = _finite_float(word["start"])
            end = _finite_float(word["end"])
            if start is not None and end is not None and end > start:
                words.append((start, end))
    return words


def speech_cut_issues(timeline: Mapping[str, Any], project_dir: Path) -> list[dict[str, Any]]:
    """Find clip boundaries that cut through timestamped spoken words."""

    issues: list[dict[str, Any]] = []
    for track in timeline["tracks"]:
        if track["kind"] == "music":
            continue
        for clip in track.get("clips", []):
            transcript_raw = clip.get("transcript_path")
            if not transcript_raw:
                continue
            transcript_path = Path(transcript_raw).expanduser()
            if not transcript_path.is_absolute():
                transcript_path = project_dir / transcript_path
            if not transcript_path.is_file():
                issues.append({"clip_id": clip.get("id"), "reason": "transcript_missing"})
                continue
            try:
                transcript = load_json(transcript_path)
            except DataError:
                issues.append({"clip_id": clip.get("id"), "reason": "transcript_invalid"})
                continue
            start = clip["source_start_us"] / 1_000_000
            end = (clip["source_start_us"] + clip["source_duration_us"]) / 1_000_000
            for boundary_name, boundary in (("in", start), ("out", end)):
                if any(word_start < boundary < word_end for word_start, word_end in _word_ranges(transcript)):
                    issues.append(
                        {
                            "clip_id": clip.get("id"),
                            "boundary": boundary_name,
                            "source_time": boundary,
                            "reason": "cut_inside_word",
                        }
                    )
    return issues


def _expected_duration(timeline: Mapping[str, Any]) -> float:
    video_clips = [
        clip
        for track in timeline["tracks"]
        if track["kind"] == "video"
        for clip in track.get("clips", [])
    ]
    duration = max(
        (
            (
                clip["timeline_start_us"]
                + clip.get("output_duration_us", clip["source_duration_us"])
            )
            / 1_000_000
            for clip in video_clips
        ),
        default=0.0,
    )
    if duration <= 0:
        raise QCError("timeline has no positive-duration video output")
    return duration


def _cut_times(timeline: Mapping[str, Any]) -> list[float]:
    return [
        clip["timeline_start_us"] / 1_000_000
        for track in timeline["tracks"]
        if track["kind"] == "video"
        for clip in track.get("clips", [])[1:]
    ]


def intentional_silence_ranges(timeline: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Normalize explicitly justified timeline silence ranges.

    V1 accepts ``intentional_silence_ranges`` either at timeline top level or
    inside ``mix``. Each range needs a non-empty reason and either
    ``start_us``/``end_us`` or ``timeline_start_us``/``duration_us``. Invalid
    declarations stop QC rather than accidentally exempting detected silence.
    """

    values: list[Any] = []
    for owner in (timeline, timeline.get("mix", {})):
        if isinstance(owner, Mapping) and "intentional_silence_ranges" in owner:
            candidate = owner["intentional_silence_ranges"]
            if not isinstance(candidate, list):
                raise QCError("intentional_silence_ranges must be an array")
            values.extend(candidate)
    normalized: list[dict[str, Any]] = []
    for index, raw in enumerate(values):
        field = f"intentional_silence_ranges[{index}]"
        if not isinstance(raw, Mapping):
            raise QCError(f"{field} must be an object")
        reason = raw.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise QCError(f"{field}.reason must not be empty")
        start = raw.get("start_us", raw.get("timeline_start_us"))
        if isinstance(start, bool) or not isinstance(start, int) or start < 0:
            raise QCError(f"{field} start must be a non-negative integer microsecond value")
        if "end_us" in raw:
            end = raw["end_us"]
        else:
            duration = raw.get("duration_us")
            if isinstance(duration, bool) or not isinstance(duration, int) or duration <= 0:
                raise QCError(f"{field}.duration_us must be a positive integer")
            end = start + duration
        if isinstance(end, bool) or not isinstance(end, int) or end <= start:
            raise QCError(f"{field} end must be after start")
        normalized.append(
            {
                "start": start / 1_000_000,
                "end": end / 1_000_000,
                "duration": (end - start) / 1_000_000,
                "reason": reason.strip(),
            }
        )
    return normalized


def unexpected_silence_ranges(
    detected: Sequence[Mapping[str, Any]],
    intentional: Sequence[Mapping[str, Any]],
    *,
    output_duration: float,
    edge_grace: float,
) -> list[dict[str, float]]:
    """Return interior detected silence not fully covered by an explicit range."""

    unexpected: list[dict[str, float]] = []
    for item in detected:
        start = float(item["start"])
        end = float(item["end"])
        if start <= edge_grace or end >= output_duration - edge_grace:
            continue
        covered = any(
            start >= float(allowed["start"]) and end <= float(allowed["end"])
            for allowed in intentional
        )
        if not covered:
            unexpected.append({"start": start, "end": end, "duration": max(0.0, end - start)})
    return unexpected


def generate_cut_review(
    render_path: Path,
    cut_times: Sequence[float],
    output_dir: Path,
    ffmpeg: str = "ffmpeg",
    *,
    offset_seconds: float = 0.10,
) -> Path:
    """Extract before/after frames for every visual cut and write an HTML review."""

    images_dir = output_dir / "cut-review-images"
    images_dir.mkdir(parents=True, exist_ok=True)
    rows: list[str] = []
    for index, cut in enumerate(cut_times, 1):
        names: list[str] = []
        for side, timestamp in (
            ("before", max(0.0, cut - offset_seconds)),
            ("after", cut + offset_seconds),
        ):
            name = f"cut-{index:03d}-{side}.jpg"
            path = images_dir / name
            result = _run(
                [
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-ss",
                    f"{timestamp:.6f}",
                    "-i",
                    str(render_path),
                    "-frames:v",
                    "1",
                    "-q:v",
                    "3",
                    "-y",
                    str(path),
                ]
            )
            if result.returncode != 0:
                raise QCError(f"cut-review extraction failed at {timestamp:.3f}s")
            names.append(name)
        rows.append(
            "<tr><th>"
            + html.escape(f"Cut {index} · {cut:.3f}s")
            + "</th><td><img src='cut-review-images/"
            + html.escape(names[0])
            + "' alt='before'></td><td><img src='cut-review-images/"
            + html.escape(names[1])
            + "' alt='after'></td></tr>"
        )
    document = (
        "<!doctype html><meta charset='utf-8'><title>Cut review</title>"
        "<style>body{font:14px system-ui;margin:2rem;background:#111;color:#eee}"
        "table{border-collapse:collapse;width:100%}th,td{padding:.5rem;border:1px solid #444}"
        "img{max-width:360px;width:100%;height:auto}</style>"
        "<h1>Cut review</h1><p>Artistic review is required; these frames are evidence, not "
        "an automated editorial verdict.</p><table><thead><tr><th>Cut</th><th>Before</th>"
        "<th>After</th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
    )
    output = output_dir / "cut-review.html"
    output.write_text(document, encoding="utf-8")
    return output


def _is_sdr(video: Mapping[str, Any]) -> bool:
    transfer = str(video.get("color_transfer", "")).strip().lower()
    primaries = str(video.get("color_primaries", "")).strip().lower()
    color_space = str(video.get("color_space", "")).strip().lower()
    if transfer not in {"bt709", "iec61966-2-1", "gamma22", "gamma28"}:
        return False
    return transfer not in HDR_TRANSFERS and primaries != "bt2020" and color_space not in {
        "bt2020nc",
        "bt2020c",
    }


def _expected_dimensions(brief: Mapping[str, Any], profile: str) -> tuple[int, int]:
    deliverable = brief["deliverable"]
    width = int(deliverable["width"])
    height = int(deliverable["height"])
    if profile == "master":
        return width, height
    if profile != "preview":
        raise QCError("profile must be preview or master")
    long_edge = max(width, height)
    scale = min(1.0, 1280 / long_edge)
    return max(2, int(width * scale) // 2 * 2), max(2, int(height * scale) // 2 * 2)


def _cache_key(
    render_hash: str,
    timeline_hash: str,
    brief_hash: str,
    render_lock_hash: str,
    config_hash: str,
    implementation_hash: str,
) -> str:
    return sha256_bytes(
        canonical_json_bytes(
            {
                "schema_version": QC_SCHEMA_VERSION,
                "render_sha256": render_hash,
                "timeline_sha256": timeline_hash,
                "brief_sha256": brief_hash,
                "render_lock_sha256": render_lock_hash,
                "qc_config_sha256": config_hash,
                "qc_implementation_sha256": implementation_hash,
            }
        )
    )


def _fully_intentionally_silent(
    ranges: Sequence[Mapping[str, Any]], duration: float
) -> bool:
    """Return whether justified silence ranges cover the entire program."""

    cursor = 0.0
    for item in sorted(ranges, key=lambda value: float(value["start"])):
        start = float(item["start"])
        end = float(item["end"])
        if start > cursor + 1e-6:
            return False
        cursor = max(cursor, end)
        if cursor >= duration - 1e-6:
            return True
    return duration > 0 and cursor >= duration - 1e-6


def _cached_report(qc_path: Path, key: str, project_dir: Path, needs_review: bool) -> dict[str, Any] | None:
    if not qc_path.is_file():
        return None
    try:
        cached = load_json(qc_path)
    except DataError:
        return None
    if cached.get("schema_version") != QC_SCHEMA_VERSION or cached.get("cache_key") != key:
        return None
    if needs_review:
        review_raw = cached.get("cut_review")
        if not isinstance(review_raw, str):
            return None
        review_path = Path(review_raw)
        if not review_path.is_absolute():
            review_path = project_dir / review_path
        if not review_path.is_file():
            return None
    return cached


def _failed_check_findings(checks: Mapping[str, bool]) -> list[dict[str, Any]]:
    remediations = {
        "full_decode": "Re-render after resolving the reported decode error.",
        "exactly_one_video_and_audio_stream": "Export exactly one video and one audio stream.",
        "h264_video": "Encode the video stream as H.264.",
        "aac_audio": "Encode the audio stream as AAC.",
        "sdr_signaling": "Convert explicitly to SDR before the v1 render.",
        "pixel_format_yuv420p": "Render video with pixel format yuv420p.",
        "audio_48khz_stereo": "Render 48 kHz stereo audio.",
        "dimensions_match": "Render at the dimensions in the revision brief.",
        "constant_target_fps": "Render constant frame rate at the approved FPS.",
        "square_pixels": "Render with square pixels (SAR 1:1).",
        "duration_within_one_frame": "Reconcile the timeline and encoded output duration.",
        "av_start_alignment_within_50ms": "Align audio and video start timestamps.",
        "av_end_drift_within_50ms": "Align audio and video end timestamps.",
        "loudness_within_1lu": "Repeat loudness normalization using measured first-pass values.",
        "true_peak_within_target": "Lower or limit the final mix true peak.",
    }
    detailed = {"no_long_black", "no_long_freeze", "no_unexpected_silence", "no_speech_boundary_cuts"}
    return [
        {
            "rule_id": name,
            "severity": "blocker",
            "measured": False,
            "threshold": True,
            "remediation": remediations.get(name, "Inspect and correct the failed technical check."),
        }
        for name, passed in checks.items()
        if not passed and name not in detailed
    ]


def _anomaly_findings(
    black: Sequence[Mapping[str, Any]],
    freezes: Sequence[Mapping[str, Any]],
    unexpected_silence: Sequence[Mapping[str, Any]],
    speech_issues: Sequence[Mapping[str, Any]],
    config: Mapping[str, Any],
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for item in black:
        if float(item["duration"]) > config["black_block_seconds"]:
            findings.append(
                {
                    "rule_id": "black_interval",
                    "severity": "blocker",
                    "range": {"start": item["start"], "end": item["end"]},
                    "measured": item["duration"],
                    "threshold": config["black_block_seconds"],
                    "remediation": "Replace or explicitly approve the black interval.",
                }
            )
    for item in freezes:
        duration = float(item["duration"])
        if duration <= config["freeze_warning_seconds"]:
            continue
        severity = "blocker" if duration > config["freeze_block_seconds"] else "warning"
        findings.append(
            {
                "rule_id": "freeze_interval",
                "severity": severity,
                "range": {"start": item["start"], "end": item["end"]},
                "measured": duration,
                "threshold": config[
                    "freeze_block_seconds" if severity == "blocker" else "freeze_warning_seconds"
                ],
                "remediation": "Inspect the source and edit; shorten or replace an unintended hold.",
            }
        )
    for item in unexpected_silence:
        duration = float(item["duration"])
        if duration <= config["silence_warning_seconds"]:
            continue
        severity = "blocker" if duration > config["silence_block_seconds"] else "warning"
        findings.append(
            {
                "rule_id": "unexpected_silence",
                "severity": severity,
                "range": {"start": item["start"], "end": item["end"]},
                "measured": duration,
                "threshold": config[
                    "silence_block_seconds" if severity == "blocker" else "silence_warning_seconds"
                ],
                "remediation": "Repair the mix or mark a justified intentional-silence range.",
            }
        )
    for issue in speech_issues:
        findings.append(
            {
                "rule_id": "speech_boundary_cut",
                "severity": "blocker",
                "range": {"source_time": issue.get("source_time")},
                "measured": issue.get("reason"),
                "threshold": "no clip boundary inside a spoken word",
                "remediation": "Move the trim to a timestamp outside the protected word.",
                "clip_id": issue.get("clip_id"),
            }
        )
    return findings


def run_qc(
    project_dir: Path,
    revision: str,
    profile: str,
    *,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
    generate_review: bool = True,
    qc_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run deterministic technical QC and emit a separate artistic-review state."""

    project_dir = project_dir.resolve()
    if profile not in {"preview", "master"}:
        raise QCError("profile must be preview or master")
    revision_dir = project_dir / "revisions" / revision
    render_path = revision_dir / ("preview.mp4" if profile == "preview" else "master.mp4")
    timeline_path = revision_dir / "timeline.json"
    if not render_path.is_file():
        raise QCError(f"render does not exist: {render_path}")
    try:
        brief, brief_hash, brief_path = load_revision_brief(project_dir, revision)
        sources = input_index(project_dir, verify_files=True)
        timeline = validate_timeline(
            load_json(timeline_path),
            expected_revision=revision,
            known_inputs=sources,
            max_duration_us=brief["deliverable"]["max_duration_us"],
            output_fps=str(brief["deliverable"]["fps"]),
        )
        provenance = validate_render_lock_provenance(
            project_dir,
            revision,
            profile,
            render_path=render_path,
            timeline_path=timeline_path,
        )
    except (DataError, ValidationError, ProjectError) as exc:
        raise QCError(str(exc)) from exc

    config = _normalized_config(
        qc_config,
        profile=profile,
        generate_review=generate_review,
        ffmpeg=ffmpeg,
        ffprobe=ffprobe,
    )
    render_hash = provenance["render_sha256"]
    timeline_hash = provenance["timeline_sha256"]
    render_lock_hash = provenance["sha256"]
    config_hash = sha256_bytes(canonical_json_bytes(config))
    implementation_hash = sha256_file(Path(__file__))
    cache_key = _cache_key(
        render_hash,
        timeline_hash,
        brief_hash,
        render_lock_hash,
        config_hash,
        implementation_hash,
    )
    output_dir = project_dir / "renders" / revision / profile
    output_dir.mkdir(parents=True, exist_ok=True)
    qc_path = output_dir / "qc.json"
    cached = _cached_report(qc_path, cache_key, project_dir, generate_review)
    if cached is not None:
        return cached

    probe = probe_render(render_path, ffprobe)
    streams = probe.get("streams", [])
    if not isinstance(streams, list):
        raise QCError("ffprobe streams must be an array")
    video_streams = [item for item in streams if item.get("codec_type") == "video"]
    audio_streams = [item for item in streams if item.get("codec_type") == "audio"]
    video = video_streams[0] if video_streams else {}
    audio = audio_streams[0] if audio_streams else {}

    decode = _run(
        [
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-i",
            str(render_path),
            "-map",
            "0:v",
            "-map",
            "0:a",
            "-f",
            "null",
            os.devnull,
        ]
    )
    format_info = probe.get("format", {})
    format_duration = _finite_float(format_info.get("duration")) if isinstance(format_info, Mapping) else None
    video_duration = _stream_duration(video, format_duration)
    audio_duration = _stream_duration(audio, format_duration)
    video_start = _stream_start(video)
    audio_start = _stream_start(audio)
    video_end = (
        video_start + video_duration
        if video_start is not None and video_duration is not None
        else None
    )
    audio_end = (
        audio_start + audio_duration
        if audio_start is not None and audio_duration is not None
        else None
    )

    target_lufs = float(timeline.get("mix", {}).get("target_lufs", brief["audio"]["target_lufs"]))
    target_peak = float(
        timeline.get("mix", {}).get("true_peak_dbtp", brief["audio"]["true_peak_dbtp"])
    )
    if video and audio and format_duration is not None:
        signal = analyze_signals(
            render_path,
            format_duration,
            target_lufs,
            target_peak,
            ffmpeg,
            config=config,
        )
    else:
        signal = {"black": [], "freeze": [], "silence": [], "loudness": None}

    expected_duration = _expected_duration(timeline)
    fps = _fraction(brief["deliverable"]["fps"])
    frame_tolerance = 1.0 / fps
    measured_lufs = _finite_float((signal.get("loudness") or {}).get("input_i"))
    measured_peak = _finite_float((signal.get("loudness") or {}).get("input_tp"))
    expected_width, expected_height = _expected_dimensions(brief, profile)
    average_fps = _fraction_or_none(video.get("avg_frame_rate"))
    nominal_fps = _fraction_or_none(video.get("r_frame_rate"))
    intentional = intentional_silence_ranges(timeline)
    loudness_applicable = not (
        profile == "preview"
        and _fully_intentionally_silent(intentional, expected_duration)
    )
    unexpected_silence = unexpected_silence_ranges(
        signal.get("silence", []),
        intentional,
        output_duration=format_duration or expected_duration,
        edge_grace=config["silence_edge_grace_seconds"],
    )
    speech_issues = speech_cut_issues(timeline, project_dir)
    exactly_two_streams = len(video_streams) == 1 and len(audio_streams) == 1 and len(streams) == 2
    av_start_drift = (
        abs(video_start - audio_start)
        if video_start is not None and audio_start is not None
        else None
    )
    av_end_drift = (
        abs(video_end - audio_end) if video_end is not None and audio_end is not None else None
    )
    checks = {
        "full_decode": decode.returncode == 0,
        "exactly_one_video_and_audio_stream": exactly_two_streams,
        "h264_video": video.get("codec_name") == "h264",
        "aac_audio": audio.get("codec_name") == "aac",
        "sdr_signaling": bool(video) and _is_sdr(video),
        "pixel_format_yuv420p": video.get("pix_fmt") == "yuv420p",
        "audio_48khz_stereo": _finite_float(audio.get("sample_rate")) == 48_000
        and audio.get("channels") == 2,
        "dimensions_match": (video.get("width"), video.get("height"))
        == (expected_width, expected_height),
        "constant_target_fps": average_fps is not None
        and nominal_fps is not None
        and abs(average_fps - fps) <= 0.001
        and abs(nominal_fps - fps) <= 0.001
        and abs(average_fps - nominal_fps) <= 0.001,
        "square_pixels": video.get("sample_aspect_ratio", "1:1") == "1:1",
        "duration_within_one_frame": format_duration is not None
        and abs(format_duration - expected_duration) <= frame_tolerance,
        "av_start_alignment_within_50ms": av_start_drift is not None
        and av_start_drift <= config["av_drift_seconds"],
        "av_end_drift_within_50ms": av_end_drift is not None
        and av_end_drift <= config["av_drift_seconds"],
        "loudness_within_1lu": not loudness_applicable
        or (
            measured_lufs is not None
            and abs(measured_lufs - target_lufs) <= config["loudness_tolerance_lu"]
        ),
        "true_peak_within_target": not loudness_applicable
        or (measured_peak is not None and measured_peak <= target_peak),
        "no_long_black": not any(
            float(item["duration"]) > config["black_block_seconds"]
            for item in signal.get("black", [])
        ),
        "no_long_freeze": not any(
            float(item["duration"]) > config["freeze_block_seconds"]
            for item in signal.get("freeze", [])
        ),
        "no_unexpected_silence": not any(
            float(item["duration"]) > config["silence_block_seconds"]
            for item in unexpected_silence
        ),
        "no_speech_boundary_cuts": not speech_issues,
    }
    findings = _failed_check_findings(checks)
    findings.extend(
        _anomaly_findings(
            signal.get("black", []),
            signal.get("freeze", []),
            unexpected_silence,
            speech_issues,
            config,
        )
    )
    blocker_count = sum(item["severity"] == "blocker" for item in findings)
    warning_count = sum(item["severity"] == "warning" for item in findings)
    technical_passed = all(checks.values()) and blocker_count == 0

    review_path: Path | None = None
    if generate_review:
        review_path = generate_cut_review(
            render_path,
            _cut_times(timeline),
            output_dir,
            ffmpeg,
            offset_seconds=config["cut_review_offset_seconds"],
        )
    review_reference = (
        review_path.relative_to(project_dir).as_posix() if review_path is not None else None
    )
    report = {
        "schema_version": QC_SCHEMA_VERSION,
        "revision": revision,
        "profile": profile,
        "render_path": render_path.relative_to(project_dir).as_posix(),
        "render_sha256": render_hash,
        "timeline_sha256": timeline_hash,
        "render_lock_path": provenance["path"].relative_to(project_dir).as_posix(),
        "render_lock_sha256": render_lock_hash,
        "brief_path": brief_path.relative_to(project_dir).as_posix(),
        "brief_sha256": brief_hash,
        "input_manifest_sha256": provenance["input_manifest_sha256"],
        "render_provenance": {
            "toolchain_lock_sha256": provenance["toolchain_lock_sha256"],
            "input_manifest_sha256": provenance["input_manifest_sha256"],
            "source_sha256": provenance["source_sha256"],
            "implementation_sha256": provenance["implementation_sha256"],
        },
        "qc_config_sha256": config_hash,
        "qc_implementation_sha256": implementation_hash,
        "cache_key": cache_key,
        "qc_config": config,
        # Compatibility: lifecycle approval consumes ``passed`` as the technical
        # gate. Artistic acceptability remains explicitly undecided below.
        "passed": technical_passed,
        "checks": checks,
        "technical_outcome": {
            "status": "passed" if technical_passed else "failed",
            "passed": technical_passed,
            "blocker_count": blocker_count,
            "warning_count": warning_count,
        },
        "artistic_outcome": {
            "status": "review_required",
            "passed": None,
            "review_required": True,
            "cut_review": review_reference,
        },
        "measurements": {
            "expected_duration_seconds": expected_duration,
            "format_duration_seconds": format_duration,
            "video_duration_seconds": video_duration,
            "audio_duration_seconds": audio_duration,
            "av_start_drift_seconds": av_start_drift,
            "av_end_drift_seconds": av_end_drift,
            "target_fps": fps,
            "average_fps": average_fps,
            "nominal_fps": nominal_fps,
            "target_lufs": target_lufs,
            "measured_lufs": measured_lufs,
            "target_true_peak_dbtp": target_peak,
            "measured_true_peak_dbtp": measured_peak,
            "loudness_evaluation": (
                "required" if loudness_applicable else "not_applicable_intentional_silence"
            ),
        },
        "anomalies": {
            "black": signal.get("black", []),
            "freeze": signal.get("freeze", []),
            "silence": signal.get("silence", []),
            "intentional_silence": intentional,
            "unexpected_silence": unexpected_silence,
            "speech_cut_issues": speech_issues,
        },
        "findings": findings,
        "cut_review": review_reference,
        "editorial_review_required": True,
    }
    try:
        write_json(qc_path, report)
    except (DataError, OSError) as exc:
        raise QCError(f"cannot write QC report {qc_path}: {exc}") from exc
    return report


def main(argv: Sequence[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--profile", choices=("preview", "master"), required=True)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    parser.add_argument("--config", type=Path, help="optional QC threshold JSON object")
    parser.add_argument("--no-cut-review", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = load_json(args.config) if args.config else None
        report = run_qc(
            args.project,
            args.revision,
            args.profile,
            ffmpeg=args.ffmpeg,
            ffprobe=args.ffprobe,
            generate_review=not args.no_cut_review,
            qc_config=config,
        )
    except (QCError, DataError) as exc:
        parser.exit(2, f"error: {exc}\n")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["passed"] else 3


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
