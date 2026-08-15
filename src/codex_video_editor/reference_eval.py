"""Held-out, local-only scoring for reference reconstruction benchmarks.

This module is intentionally separate from editing and lifecycle code. It reads a
target only after a candidate exists, emits JSON evaluation evidence, and never
creates media, timelines, storyboards, or edit-decision lists.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Sequence

from .common import sha256_file
from .models import ValidationError, validate_revision


SCHEMA_VERSION = "2.0"
EVALUATOR_VERSION = "2.0"
ALLOWED_PREFIX_SECONDS = frozenset({15, 30})
VIDEO_SCORE_SAMPLE_FPS = 4
COVERAGE_SAMPLE_FPS = 2
FRAME_WIDTH = 64
FRAME_HEIGHT = 64
DESCRIPTOR_WIDTH = 32
DESCRIPTOR_HEIGHT = 32
AUDIO_SAMPLE_RATE = 16_000
AUDIO_WINDOW_SAMPLES = 1_024
AUDIO_HOP_SAMPLES = 512
DEFAULT_COVERAGE_THRESHOLD = 0.89
_RUN_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_REVISION_PATTERN = re.compile(r"r([0-9]{4,})")
_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")


class ReferenceEvaluationError(RuntimeError):
    """Raised when held-out evaluation cannot be completed faithfully."""


def validate_prefix_seconds(value: int) -> int:
    """Return an allowed exact evaluation prefix or raise a clear error."""

    if isinstance(value, bool) or not isinstance(value, int):
        raise ReferenceEvaluationError("prefix_seconds must be exactly 15 or 30")
    if value not in ALLOWED_PREFIX_SECONDS:
        raise ReferenceEvaluationError("prefix_seconds must be exactly 15 or 30")
    return value


def validate_evaluation_run_id(value: str) -> str:
    """Validate the caller-supplied identifier bound into one report."""

    if not isinstance(value, str) or _RUN_ID_PATTERN.fullmatch(value) is None:
        raise ReferenceEvaluationError(
            "evaluation_run_id must be 1-64 ASCII letters, digits, dots, "
            "underscores, or hyphens and start with a letter or digit"
        )
    return value


def _local_dependencies() -> tuple[Any, Any]:
    try:
        import cv2
        import numpy as np
    except ImportError as exc:
        raise ReferenceEvaluationError(
            "reference evaluation requires the pinned analysis extras "
            "(opencv-python-headless and numpy)"
        ) from exc
    return cv2, np


def _media_path(path: Path | str, label: str) -> Path:
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_file():
        raise ReferenceEvaluationError(f"{label} does not exist: {resolved}")
    return resolved


def _paths_alias(first: Path, second: Path) -> bool:
    if first == second:
        return True
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _reject_path_aliases(labelled_paths: Sequence[tuple[str, Path]]) -> None:
    for first_index, (first_label, first_path) in enumerate(labelled_paths):
        for second_label, second_path in labelled_paths[first_index + 1 :]:
            if _paths_alias(first_path, second_path):
                raise ReferenceEvaluationError(
                    f"{first_label} and {second_label} must not be path aliases"
                )


def _reject_equal_digests(labelled_digests: Sequence[tuple[str, str]]) -> None:
    for first_index, (first_label, first_digest) in enumerate(labelled_digests):
        for second_label, second_digest in labelled_digests[first_index + 1 :]:
            if first_digest == second_digest:
                raise ReferenceEvaluationError(
                    f"{first_label} and {second_label} must not have equal file digests"
                )


def _load_json_object(path: Path, label: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ReferenceEvaluationError(f"cannot read {label}: {path}") from exc
    if not isinstance(payload, dict):
        raise ReferenceEvaluationError(f"{label} must contain a JSON object: {path}")
    return payload


def _revision_number(revision: Any, label: str) -> int:
    if not isinstance(revision, str):
        raise ReferenceEvaluationError(f"{label} must be a revision id")
    match = _REVISION_PATTERN.fullmatch(revision)
    if match is None:
        raise ReferenceEvaluationError(f"{label} is not a canonical revision id")
    return int(match.group(1))


def _revision_manifest(
    project_root: Path, revision: str
) -> tuple[dict[str, Any], Path, str]:
    manifest_path = project_root / "revisions" / revision / "revision.json"
    if not manifest_path.is_file():
        raise ReferenceEvaluationError(
            f"candidate lineage manifest is missing: {manifest_path}"
        )
    raw_manifest = _load_json_object(manifest_path, "revision manifest")
    if "parent_revision" not in raw_manifest:
        raise ReferenceEvaluationError(
            f"revision manifest omits parent_revision: {manifest_path}"
        )
    try:
        manifest = validate_revision(raw_manifest)
    except ValidationError as exc:
        raise ReferenceEvaluationError(
            f"candidate lineage manifest is invalid: {manifest_path}: {exc}"
        ) from exc
    if manifest.get("revision") != revision:
        raise ReferenceEvaluationError(
            f"revision manifest does not own {revision!r}: {manifest_path}"
        )
    parent = manifest.get("parent_revision")
    if (parent is None) != (revision == "r0001"):
        raise ReferenceEvaluationError(
            "candidate revision lineage must terminate only at r0001"
        )
    if parent is not None and not isinstance(parent, str):
        raise ReferenceEvaluationError(
            f"revision {revision!r} has an invalid parent_revision"
        )
    return manifest, manifest_path, sha256_file(manifest_path)


def _candidate_provenance(
    candidate_path: Path,
    render_lock: Path | str,
    *,
    candidate_sha256: str,
) -> dict[str, Any]:
    """Prove a candidate is a completed immutable project render."""

    render_lock_path = _media_path(render_lock, "render lock")
    lock = _load_json_object(render_lock_path, "render lock")
    if lock.get("schema_version") != "1.0":
        raise ReferenceEvaluationError("render lock schema_version must equal '1.0'")
    profile = lock.get("profile")
    if profile not in {"preview", "master"}:
        raise ReferenceEvaluationError("render lock profile must be preview or master")
    if not isinstance(lock.get("completed_at"), str) or not lock["completed_at"]:
        raise ReferenceEvaluationError("render lock is incomplete")
    output_sha256 = lock.get("output_sha256")
    if (
        not isinstance(output_sha256, str)
        or _SHA256_PATTERN.fullmatch(output_sha256) is None
    ):
        raise ReferenceEvaluationError(
            "render lock output_sha256 must be a completed lowercase SHA-256"
        )

    revision_dir = candidate_path.parent
    revisions_dir = revision_dir.parent
    if revisions_dir.name != "revisions":
        raise ReferenceEvaluationError(
            "candidate must be a canonical project revision render"
        )
    revision = revision_dir.name
    revision_number = _revision_number(revision, "candidate revision")
    project_root = revisions_dir.parent
    expected_candidate = (
        project_root / "revisions" / revision / f"{profile}.mp4"
    ).resolve()
    if candidate_path != expected_candidate:
        raise ReferenceEvaluationError(
            "candidate path does not match the render-lock revision and profile"
        )
    expected_lock = (
        project_root / "renders" / revision / profile / "render-lock.json"
    ).resolve()
    if render_lock_path != expected_lock:
        raise ReferenceEvaluationError(
            f"render lock is not at its canonical path: {expected_lock}"
        )
    output = lock.get("output")
    if (
        not isinstance(output, str)
        or Path(output).expanduser().resolve() != candidate_path
    ):
        raise ReferenceEvaluationError(
            "render lock output does not match candidate path"
        )
    if output_sha256 != candidate_sha256:
        raise ReferenceEvaluationError(
            "render lock output_sha256 does not match candidate bytes"
        )

    manifest, manifest_path, manifest_sha256 = _revision_manifest(
        project_root, revision
    )
    parent = manifest.get("parent_revision")
    child_number = revision_number
    seen = {revision}
    direct_first_lineage: list[dict[str, Any]] = []
    while parent is not None:
        if parent in seen:
            raise ReferenceEvaluationError(
                "candidate revision lineage contains a cycle"
            )
        parent_number = _revision_number(parent, "parent_revision")
        if parent_number >= child_number:
            raise ReferenceEvaluationError(
                "candidate parent revisions must be strictly earlier"
            )
        seen.add(parent)
        parent_manifest, parent_path, parent_sha256 = _revision_manifest(
            project_root, parent
        )
        direct_first_lineage.append(
            {
                "revision": parent,
                "revision_manifest_sha256": parent_sha256,
                "parent_revision": parent_manifest.get("parent_revision"),
            }
        )
        child_number = parent_number
        parent = parent_manifest.get("parent_revision")

    timeline_sha256 = lock.get("timeline_sha256")
    if (
        not isinstance(timeline_sha256, str)
        or _SHA256_PATTERN.fullmatch(timeline_sha256) is None
    ):
        raise ReferenceEvaluationError(
            "render lock timeline_sha256 must be a lowercase SHA-256"
        )
    return {
        "candidate_sha256": candidate_sha256,
        "render_lock": {
            "reference": str(render_lock_path),
            "sha256": sha256_file(render_lock_path),
            "schema_version": lock["schema_version"],
            "profile": profile,
            "completed_at": lock["completed_at"],
            "output_sha256": output_sha256,
            "timeline_sha256": timeline_sha256,
        },
        "revision": {
            "revision": revision,
            "revision_manifest_reference": str(manifest_path),
            "revision_manifest_sha256": manifest_sha256,
            "parent_revision": manifest.get("parent_revision"),
            "parent_lineage": list(reversed(direct_first_lineage)),
        },
    }


def _run_text(
    args: Sequence[str], *, timeout: float
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(args),
            capture_output=True,
            check=False,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise ReferenceEvaluationError(f"executable is unavailable: {args[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ReferenceEvaluationError(f"command timed out: {args[0]}") from exc


def _probe_media(path: Path, ffprobe: str) -> dict[str, Any]:
    args = [
        ffprobe,
        "-v",
        "error",
        "-show_format",
        "-show_streams",
        "-of",
        "json",
        str(path),
    ]
    completed = _run_text(args, timeout=120)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "unknown probe error").strip()
        raise ReferenceEvaluationError(f"ffprobe failed for {path}: {detail[-1000:]}")
    try:
        payload = json.loads(completed.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ReferenceEvaluationError(
            f"ffprobe returned invalid JSON for {path}"
        ) from exc
    streams = payload.get("streams")
    format_info = payload.get("format")
    if not isinstance(streams, list) or not isinstance(format_info, dict):
        raise ReferenceEvaluationError(
            f"ffprobe returned incomplete metadata for {path}"
        )
    video_streams = [item for item in streams if item.get("codec_type") == "video"]
    audio_streams = [item for item in streams if item.get("codec_type") == "audio"]
    if not video_streams:
        raise ReferenceEvaluationError(f"media has no video stream: {path}")
    try:
        duration_seconds = float(format_info["duration"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ReferenceEvaluationError(f"media duration is missing for {path}") from exc
    if not math.isfinite(duration_seconds) or duration_seconds <= 0:
        raise ReferenceEvaluationError(f"media duration is invalid for {path}")
    video = video_streams[0]
    return {
        "duration_seconds": duration_seconds,
        "duration_us": round(duration_seconds * 1_000_000),
        "has_audio": bool(audio_streams),
        "video": {
            "codec": str(video.get("codec_name", "unknown")),
            "width": int(video.get("width", 0) or 0),
            "height": int(video.get("height", 0) or 0),
            "average_frame_rate": str(video.get("avg_frame_rate", "0/0")),
        },
        "audio": (
            {
                "codec": str(audio_streams[0].get("codec_name", "unknown")),
                "sample_rate": int(audio_streams[0].get("sample_rate", 0) or 0),
                "channels": int(audio_streams[0].get("channels", 0) or 0),
            }
            if audio_streams
            else None
        ),
    }


def _full_decode_check(
    path: Path,
    probe: dict[str, Any],
    ffmpeg: str,
) -> dict[str, Any]:
    args = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-i",
        str(path),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-f",
        "null",
        os.devnull,
    ]
    timeout = max(120.0, float(probe["duration_seconds"]) * 4.0)
    completed = _run_text(args, timeout=timeout)
    if completed.returncode != 0:
        detail = (
            completed.stderr or completed.stdout or "unknown decode error"
        ).strip()
        raise ReferenceEvaluationError(
            f"full decode failed for {path}: {detail[-1500:]}"
        )
    return {
        "passed": True,
        "decoded_entire_file": True,
        "video_stream_checked": True,
        "audio_stream_checked": bool(probe["has_audio"]),
    }


def _media_record(
    path: Path,
    probe: dict[str, Any],
    *,
    sha256: str | None = None,
    full_decode: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result = {
        "reference": str(path),
        "sha256": sha256 or sha256_file(path),
        "size_bytes": path.stat().st_size,
        "duration_us": probe["duration_us"],
        "video": probe["video"],
        "audio": probe["audio"],
    }
    if full_decode is not None:
        result["full_decode"] = full_decode
    return result


def _require_prefix(path: Path, probe: dict[str, Any], prefix_seconds: int) -> None:
    required_us = prefix_seconds * 1_000_000
    if int(probe["duration_us"]) < required_us:
        raise ReferenceEvaluationError(
            f"media is shorter than the exact {prefix_seconds}s prefix: {path}"
        )


def _sample_video_frames(
    path: Path,
    *,
    duration_seconds: float,
    sample_fps: int,
    ffmpeg: str,
    exact_frame_count: int | None = None,
) -> Any:
    _, np = _local_dependencies()
    maximum_frames = exact_frame_count or max(
        1, math.ceil(duration_seconds * sample_fps)
    )
    filters = (
        f"fps=fps={sample_fps}:start_time=0:round=near,"
        f"scale={FRAME_WIDTH}:{FRAME_HEIGHT}:flags=area,format=bgr24"
    )
    args = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-v",
        "error",
        "-i",
        str(path),
        "-map",
        "0:v:0",
        "-an",
        "-sn",
        "-dn",
        "-t",
        f"{duration_seconds:.6f}",
        "-vf",
        filters,
        "-frames:v",
        str(maximum_frames),
        "-pix_fmt",
        "bgr24",
        "-f",
        "rawvideo",
        "pipe:1",
    ]
    try:
        completed = subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=max(120.0, duration_seconds * 4.0),
        )
    except FileNotFoundError as exc:
        raise ReferenceEvaluationError(f"executable is unavailable: {ffmpeg}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ReferenceEvaluationError(f"video sampling timed out for {path}") from exc
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise ReferenceEvaluationError(
            f"video sampling failed for {path}: {detail[-1500:]}"
        )
    frame_bytes = FRAME_WIDTH * FRAME_HEIGHT * 3
    if len(completed.stdout) % frame_bytes:
        raise ReferenceEvaluationError(
            f"video sampler returned a partial frame for {path}"
        )
    count = len(completed.stdout) // frame_bytes
    if exact_frame_count is not None and count < exact_frame_count:
        raise ReferenceEvaluationError(
            f"video sampler returned {count} frames; exact prefix requires "
            f"{exact_frame_count}: {path}"
        )
    frames = np.frombuffer(completed.stdout, dtype=np.uint8).reshape(
        count, FRAME_HEIGHT, FRAME_WIDTH, 3
    )
    if exact_frame_count is not None:
        frames = frames[:exact_frame_count]
    if not len(frames):
        raise ReferenceEvaluationError(f"video sampler returned no frames for {path}")
    return frames.copy()


def _decode_audio_prefix(
    path: Path,
    *,
    prefix_seconds: int,
    ffmpeg: str,
) -> tuple[Any, int]:
    _, np = _local_dependencies()
    args = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-v",
        "error",
        "-i",
        str(path),
        "-map",
        "0:a:0",
        "-vn",
        "-sn",
        "-dn",
        "-t",
        f"{prefix_seconds:.6f}",
        "-ac",
        "1",
        "-ar",
        str(AUDIO_SAMPLE_RATE),
        "-f",
        "f32le",
        "pipe:1",
    ]
    try:
        completed = subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=max(120.0, prefix_seconds * 4.0),
        )
    except FileNotFoundError as exc:
        raise ReferenceEvaluationError(f"executable is unavailable: {ffmpeg}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ReferenceEvaluationError(f"audio decoding timed out for {path}") from exc
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise ReferenceEvaluationError(
            f"audio decoding failed for {path}: {detail[-1500:]}"
        )
    if len(completed.stdout) % 4:
        raise ReferenceEvaluationError(
            f"audio decoder returned a partial sample for {path}"
        )
    decoded = np.frombuffer(completed.stdout, dtype="<f4").astype(np.float64)
    decoded = np.nan_to_num(decoded, nan=0.0, posinf=0.0, neginf=0.0)
    expected = prefix_seconds * AUDIO_SAMPLE_RATE
    decoded_count = min(len(decoded), expected)
    if len(decoded) < expected:
        decoded = np.pad(decoded, (0, expected - len(decoded)))
    return decoded[:expected], decoded_count


def _round_metric(value: float) -> float:
    return round(float(value), 6)


def _video_metrics(target_frames: Any, candidate_frames: Any) -> dict[str, Any]:
    cv2, np = _local_dependencies()
    target = target_frames.astype(np.float32) / 255.0
    candidate = candidate_frames.astype(np.float32) / 255.0
    difference = candidate - target
    frame_mse = np.mean(np.square(difference), axis=(1, 2, 3))
    frame_mae = np.mean(np.abs(difference), axis=(1, 2, 3))
    mse = float(np.mean(frame_mse))
    psnr = 100.0 if mse <= 1e-12 else 10.0 * math.log10(1.0 / mse)

    target_gray = (
        np.stack(
            [cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) for frame in target_frames]
        ).astype(np.float64)
        / 255.0
    )
    candidate_gray = (
        np.stack(
            [cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) for frame in candidate_frames]
        ).astype(np.float64)
        / 255.0
    )
    axes = (1, 2)
    target_mean = np.mean(target_gray, axis=axes)
    candidate_mean = np.mean(candidate_gray, axis=axes)
    target_centered = target_gray - target_mean[:, None, None]
    candidate_centered = candidate_gray - candidate_mean[:, None, None]
    target_variance = np.mean(np.square(target_centered), axis=axes)
    candidate_variance = np.mean(np.square(candidate_centered), axis=axes)
    covariance = np.mean(target_centered * candidate_centered, axis=axes)
    c1 = 0.01**2
    c2 = 0.03**2
    ssim = ((2 * target_mean * candidate_mean + c1) * (2 * covariance + c2)) / (
        (np.square(target_mean) + np.square(candidate_mean) + c1)
        * (target_variance + candidate_variance + c2)
    )
    frame_similarity = 1.0 - frame_mae
    return {
        "compared": True,
        "sample_rate_fps": VIDEO_SCORE_SAMPLE_FPS,
        "sample_count": int(len(target_frames)),
        "mean_absolute_error": _round_metric(float(np.mean(frame_mae))),
        "mean_squared_error": _round_metric(mse),
        "psnr_db": _round_metric(psnr),
        "global_ssim": _round_metric(float(np.mean(ssim))),
        "mean_frame_similarity": _round_metric(float(np.mean(frame_similarity))),
        "high_similarity_frame_ratio": _round_metric(
            float(np.mean(frame_similarity >= 0.90))
        ),
    }


def _signal_correlation(first: Any, second: Any, np: Any) -> float:
    first_centered = first - np.mean(first)
    second_centered = second - np.mean(second)
    denominator = float(
        np.linalg.norm(first_centered) * np.linalg.norm(second_centered)
    )
    if denominator <= 1e-12:
        return 1.0 if np.allclose(first, second, atol=1e-9) else 0.0
    return float(np.dot(first_centered, second_centered) / denominator)


def _spectral_similarity(target: Any, candidate: Any, np: Any) -> float:
    if len(target) < AUDIO_WINDOW_SAMPLES:
        return _signal_correlation(target, candidate, np)
    starts = np.arange(
        0,
        len(target) - AUDIO_WINDOW_SAMPLES + 1,
        AUDIO_HOP_SAMPLES,
        dtype=np.int64,
    )
    offsets = np.arange(AUDIO_WINDOW_SAMPLES, dtype=np.int64)
    indices = starts[:, None] + offsets[None, :]
    window = np.hanning(AUDIO_WINDOW_SAMPLES)
    target_spectrum = np.log1p(
        np.abs(np.fft.rfft(target[indices] * window[None, :], axis=1))
    )
    candidate_spectrum = np.log1p(
        np.abs(np.fft.rfft(candidate[indices] * window[None, :], axis=1))
    )
    numerator = np.sum(target_spectrum * candidate_spectrum, axis=1)
    denominator = np.linalg.norm(target_spectrum, axis=1) * np.linalg.norm(
        candidate_spectrum, axis=1
    )
    similarities = np.divide(
        numerator,
        denominator,
        out=np.zeros_like(numerator),
        where=denominator > 1e-12,
    )
    both_silent = (np.linalg.norm(target_spectrum, axis=1) <= 1e-12) & (
        np.linalg.norm(candidate_spectrum, axis=1) <= 1e-12
    )
    similarities[both_silent] = 1.0
    return float(np.mean(similarities))


def _dbfs(rms: float) -> float:
    return max(-120.0, 20.0 * math.log10(max(rms, 1e-6)))


def _audio_metrics(
    target_path: Path,
    candidate_path: Path,
    *,
    target_has_audio: bool,
    candidate_has_audio: bool,
    prefix_seconds: int,
    ffmpeg: str,
) -> dict[str, Any]:
    _, np = _local_dependencies()
    expected_samples = prefix_seconds * AUDIO_SAMPLE_RATE
    result: dict[str, Any] = {
        "compared": bool(target_has_audio and candidate_has_audio),
        "sample_rate_hz": AUDIO_SAMPLE_RATE,
        "expected_samples": expected_samples,
        "target_has_audio": target_has_audio,
        "candidate_has_audio": candidate_has_audio,
    }
    target_audio = np.zeros(expected_samples, dtype=np.float64)
    candidate_audio = np.zeros(expected_samples, dtype=np.float64)
    target_count = 0
    candidate_count = 0
    if target_has_audio:
        target_audio, target_count = _decode_audio_prefix(
            target_path, prefix_seconds=prefix_seconds, ffmpeg=ffmpeg
        )
    if candidate_has_audio:
        candidate_audio, candidate_count = _decode_audio_prefix(
            candidate_path, prefix_seconds=prefix_seconds, ffmpeg=ffmpeg
        )
    result["target_sample_coverage_ratio"] = _round_metric(
        target_count / expected_samples
    )
    result["candidate_sample_coverage_ratio"] = _round_metric(
        candidate_count / expected_samples
    )
    if not result["compared"]:
        result["reason"] = "target or candidate has no audio stream"
        result["waveform_correlation"] = None
        result["log_spectral_cosine_similarity"] = None
        result["mean_absolute_error"] = None
        result["target_rms_dbfs"] = None
        result["candidate_rms_dbfs"] = None
        result["rms_delta_db"] = None
        return result

    target_rms = float(np.sqrt(np.mean(np.square(target_audio))))
    candidate_rms = float(np.sqrt(np.mean(np.square(candidate_audio))))
    target_dbfs = _dbfs(target_rms)
    candidate_dbfs = _dbfs(candidate_rms)
    result.update(
        {
            "waveform_correlation": _round_metric(
                _signal_correlation(target_audio, candidate_audio, np)
            ),
            "log_spectral_cosine_similarity": _round_metric(
                _spectral_similarity(target_audio, candidate_audio, np)
            ),
            "mean_absolute_error": _round_metric(
                float(np.mean(np.abs(candidate_audio - target_audio)))
            ),
            "target_rms_dbfs": _round_metric(target_dbfs),
            "candidate_rms_dbfs": _round_metric(candidate_dbfs),
            "rms_delta_db": _round_metric(candidate_dbfs - target_dbfs),
        }
    )
    return result


def _artifact_policy() -> dict[str, Any]:
    return {
        "target_used_for_editing": False,
        "render_emitted": False,
        "edl_emitted": False,
        "media_written": False,
        "report_only": True,
    }


def score_candidate_prefix(
    candidate: Path | str,
    target: Path | str,
    *,
    prefix_seconds: int,
    render_lock: Path | str,
    evaluation_run_id: str,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
    _before_target: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Score an existing candidate against a held-out exact 15s or 30s prefix."""

    prefix_seconds = validate_prefix_seconds(prefix_seconds)
    evaluation_run_id = validate_evaluation_run_id(evaluation_run_id)
    candidate_path = _media_path(candidate, "candidate")

    # Candidate provenance and decodability are intentionally established before
    # the held-out target is opened by FFprobe, FFmpeg, or the hasher.
    candidate_sha256 = sha256_file(candidate_path)
    candidate_provenance = _candidate_provenance(
        candidate_path,
        render_lock,
        candidate_sha256=candidate_sha256,
    )
    candidate_probe = _probe_media(candidate_path, ffprobe)
    _require_prefix(candidate_path, candidate_probe, prefix_seconds)
    candidate_decode = _full_decode_check(candidate_path, candidate_probe, ffmpeg)

    if _before_target is not None:
        _before_target()
    target_path = _media_path(target, "target")
    _reject_path_aliases([("candidate", candidate_path), ("target", target_path)])
    target_sha256 = sha256_file(target_path)
    _reject_equal_digests([("candidate", candidate_sha256), ("target", target_sha256)])
    target_probe = _probe_media(target_path, ffprobe)
    _require_prefix(target_path, target_probe, prefix_seconds)
    target_decode = _full_decode_check(target_path, target_probe, ffmpeg)

    frame_count = prefix_seconds * VIDEO_SCORE_SAMPLE_FPS
    target_frames = _sample_video_frames(
        target_path,
        duration_seconds=float(prefix_seconds),
        sample_fps=VIDEO_SCORE_SAMPLE_FPS,
        exact_frame_count=frame_count,
        ffmpeg=ffmpeg,
    )
    candidate_frames = _sample_video_frames(
        candidate_path,
        duration_seconds=float(prefix_seconds),
        sample_fps=VIDEO_SCORE_SAMPLE_FPS,
        exact_frame_count=frame_count,
        ffmpeg=ffmpeg,
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "evaluator_version": EVALUATOR_VERSION,
        "evaluation_run_id": evaluation_run_id,
        "evaluation_type": "candidate_prefix_score",
        "prefix_duration_us": prefix_seconds * 1_000_000,
        "target_used_for_editing": False,
        "artifact_policy": _artifact_policy(),
        "target": _media_record(
            target_path,
            target_probe,
            sha256=target_sha256,
            full_decode=target_decode,
        ),
        "candidate": _media_record(
            candidate_path,
            candidate_probe,
            sha256=candidate_sha256,
            full_decode=candidate_decode,
        ),
        "candidate_provenance": candidate_provenance,
        "evaluation_binding": {
            "prefix_duration_us": prefix_seconds * 1_000_000,
            "candidate_sha256": candidate_sha256,
            "render_lock_sha256": candidate_provenance["render_lock"]["sha256"],
            "revision": candidate_provenance["revision"]["revision"],
            "parent_lineage": [
                item["revision"]
                for item in candidate_provenance["revision"]["parent_lineage"]
            ],
        },
        "video_metrics": _video_metrics(target_frames, candidate_frames),
        "audio_metrics": _audio_metrics(
            target_path,
            candidate_path,
            target_has_audio=bool(target_probe["has_audio"]),
            candidate_has_audio=bool(candidate_probe["has_audio"]),
            prefix_seconds=prefix_seconds,
            ffmpeg=ffmpeg,
        ),
        "deterministic_settings": {
            "video_sample_rate_fps": VIDEO_SCORE_SAMPLE_FPS,
            "video_frame_size": [FRAME_WIDTH, FRAME_HEIGHT],
            "audio_sample_rate_hz": AUDIO_SAMPLE_RATE,
            "audio_channels": 1,
            "audio_window_samples": AUDIO_WINDOW_SAMPLES,
            "audio_hop_samples": AUDIO_HOP_SAMPLES,
        },
    }


def _visual_descriptors(frames: Any) -> dict[str, Any]:
    cv2, np = _local_dependencies()
    grayscale: list[Any] = []
    edges: list[Any] = []
    histograms: list[Any] = []
    for frame in frames:
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        gray = (
            cv2.resize(
                gray,
                (DESCRIPTOR_WIDTH, DESCRIPTOR_HEIGHT),
                interpolation=cv2.INTER_AREA,
            ).astype(np.float32)
            / 255.0
        )
        sobel_x = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
        sobel_y = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
        edge = np.clip(cv2.magnitude(sobel_x, sobel_y) / 4.0, 0.0, 1.0)
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        histogram = cv2.calcHist([hsv], [0, 1], None, [8, 4], [0, 180, 0, 256])
        histogram = histogram.astype(np.float32).reshape(-1)
        total = float(np.sum(histogram))
        if total > 0:
            histogram /= total
        grayscale.append(gray)
        edges.append(edge)
        histograms.append(histogram)
    return {
        "gray": np.stack(grayscale),
        "edge": np.stack(edges),
        "histogram": np.stack(histograms),
    }


def _descriptor_similarities(target: dict[str, Any], sources: dict[str, Any]) -> Any:
    _, np = _local_dependencies()
    gray_similarity = 1.0 - np.mean(
        np.abs(sources["gray"] - target["gray"]), axis=(1, 2)
    )
    edge_similarity = 1.0 - np.mean(
        np.abs(sources["edge"] - target["edge"]), axis=(1, 2)
    )
    histogram_similarity = np.sum(
        np.minimum(sources["histogram"], target["histogram"]), axis=1
    )
    combined = (
        0.55 * gray_similarity + 0.15 * edge_similarity + 0.30 * histogram_similarity
    )
    return np.clip(np.nan_to_num(combined, nan=0.0), 0.0, 1.0)


def _merged_unsupported_ranges(
    supported: Sequence[bool],
    *,
    interval_us: int,
    prefix_us: int,
) -> list[dict[str, int]]:
    ranges: list[dict[str, int]] = []
    start_index: int | None = None
    for index, is_supported in enumerate([*supported, True]):
        if not is_supported and start_index is None:
            start_index = index
        elif is_supported and start_index is not None:
            start_us = start_index * interval_us
            end_us = min(index * interval_us, prefix_us)
            ranges.append(
                {
                    "start_us": start_us,
                    "end_us": end_us,
                    "duration_us": end_us - start_us,
                    "sample_count": index - start_index,
                }
            )
            start_index = None
    return ranges


def audit_visual_source_coverage(
    target: Path | str,
    sources: Sequence[Path | str],
    *,
    prefix_seconds: int,
    evaluation_run_id: str,
    unsafe_maintainer_mode: bool = False,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
    coverage_threshold: float = DEFAULT_COVERAGE_THRESHOLD,
) -> dict[str, Any]:
    """Run an explicitly unsafe aggregate maintainer source-coverage diagnostic."""

    prefix_seconds = validate_prefix_seconds(prefix_seconds)
    evaluation_run_id = validate_evaluation_run_id(evaluation_run_id)
    if unsafe_maintainer_mode is not True:
        raise ReferenceEvaluationError(
            "source coverage audit is an unsafe maintainer diagnostic and is disabled; "
            "set unsafe_maintainer_mode=True explicitly"
        )
    if not sources:
        raise ReferenceEvaluationError("at least one ordered source is required")
    if not math.isfinite(coverage_threshold) or not 0.0 < coverage_threshold <= 1.0:
        raise ReferenceEvaluationError("coverage_threshold must be within (0, 1]")
    target_path = _media_path(target, "target")
    source_paths = [
        _media_path(source, f"source {index}")
        for index, source in enumerate(sources, 1)
    ]
    labelled_paths = [("target", target_path)] + [
        (f"source {index}", source_path)
        for index, source_path in enumerate(source_paths, 1)
    ]
    _reject_path_aliases(labelled_paths)
    digests = [(label, sha256_file(path)) for label, path in labelled_paths]
    _reject_equal_digests(digests)
    digest_by_path = {
        path: digest
        for (_, path), (_, digest) in zip(labelled_paths, digests, strict=True)
    }
    target_probe = _probe_media(target_path, ffprobe)
    _require_prefix(target_path, target_probe, prefix_seconds)
    target_decode = _full_decode_check(target_path, target_probe, ffmpeg)
    target_count = prefix_seconds * COVERAGE_SAMPLE_FPS
    target_frames = _sample_video_frames(
        target_path,
        duration_seconds=float(prefix_seconds),
        sample_fps=COVERAGE_SAMPLE_FPS,
        exact_frame_count=target_count,
        ffmpeg=ffmpeg,
    )
    target_descriptors = _visual_descriptors(target_frames)

    source_records: list[dict[str, Any]] = []
    source_descriptor_parts: list[dict[str, Any]] = []
    for source_index, source_path in enumerate(source_paths):
        probe = _probe_media(source_path, ffprobe)
        frames = _sample_video_frames(
            source_path,
            duration_seconds=float(probe["duration_seconds"]),
            sample_fps=COVERAGE_SAMPLE_FPS,
            ffmpeg=ffmpeg,
        )
        descriptors = _visual_descriptors(frames)
        source_descriptor_parts.append(descriptors)
        record = _media_record(
            source_path,
            probe,
            sha256=digest_by_path[source_path],
        )
        record.update(
            {
                "source_id": f"source-{source_index + 1:03d}",
                "source_order": source_index + 1,
                "sample_count": len(frames),
                "sample_decode_passed": True,
            }
        )
        source_records.append(record)

    _, np = _local_dependencies()
    all_sources = {
        key: np.concatenate([part[key] for part in source_descriptor_parts], axis=0)
        for key in ("gray", "edge", "histogram")
    }
    supported_flags: list[bool] = []
    for target_index in range(target_count):
        target_one = {
            key: target_descriptors[key][target_index]
            for key in ("gray", "edge", "histogram")
        }
        similarities = _descriptor_similarities(target_one, all_sources)
        best_index = int(np.argmax(similarities))
        best_similarity = float(similarities[best_index])
        supported = best_similarity >= coverage_threshold
        supported_flags.append(supported)

    supported_count = sum(supported_flags)
    interval_us = round(1_000_000 / COVERAGE_SAMPLE_FPS)
    prefix_us = prefix_seconds * 1_000_000
    return {
        "schema_version": SCHEMA_VERSION,
        "evaluator_version": EVALUATOR_VERSION,
        "evaluation_run_id": evaluation_run_id,
        "evaluation_type": "unsafe_maintainer_visual_source_coverage_audit",
        "unsafe_maintainer_diagnostic": True,
        "editing_use_prohibited": True,
        "prefix_duration_us": prefix_us,
        "target_used_for_editing": False,
        "artifact_policy": _artifact_policy(),
        "target": _media_record(
            target_path,
            target_probe,
            sha256=digest_by_path[target_path],
            full_decode=target_decode,
        ),
        "source_set": {
            "source_count": len(source_records),
            "ordered_source_sha256": [record["sha256"] for record in source_records],
        },
        "visual_coverage": {
            "sample_count": target_count,
            "supported_sample_count": supported_count,
            "unsupported_sample_count": target_count - supported_count,
            "coverage_ratio": _round_metric(supported_count / target_count),
            "support_threshold": _round_metric(coverage_threshold),
            "unsupported_ranges": _merged_unsupported_ranges(
                supported_flags,
                interval_us=interval_us,
                prefix_us=prefix_us,
            ),
        },
        "deterministic_settings": {
            "sample_rate_fps": COVERAGE_SAMPLE_FPS,
            "sample_interval_us": interval_us,
            "decoded_frame_size": [FRAME_WIDTH, FRAME_HEIGHT],
            "descriptor_frame_size": [DESCRIPTOR_WIDTH, DESCRIPTOR_HEIGHT],
            "similarity_weights": {
                "grayscale_mae": 0.55,
                "edge_mae": 0.15,
                "hsv_histogram_intersection": 0.30,
            },
            "classification": (
                "aggregate descriptor support only; frame associations are discarded "
                "and never emitted"
            ),
            "unsupported_range_merge": "contiguous unsupported sample intervals",
        },
    }


__all__ = [
    "ALLOWED_PREFIX_SECONDS",
    "DEFAULT_COVERAGE_THRESHOLD",
    "ReferenceEvaluationError",
    "audit_visual_source_coverage",
    "score_candidate_prefix",
    "validate_evaluation_run_id",
    "validate_prefix_seconds",
]
