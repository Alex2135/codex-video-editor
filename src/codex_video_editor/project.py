"""Create, verify, and advance reproducible local video-editing projects."""

from __future__ import annotations

import argparse
import copy
import json
import math
import platform
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .common import (
    DataError,
    append_jsonl,
    atomic_write_bytes,
    canonical_json_bytes,
    load_json,
    load_jsonl,
    sha256_bytes,
    sha256_file,
    write_json,
)
from .models import (
    APPROVAL_GATES,
    AUDIO_ROLES,
    SCHEMA_VERSION,
    SOURCE_AUDIO_POLICIES,
    ValidationError,
    validate_analysis_index,
    validate_approval,
    validate_brief,
    validate_editorial_review,
    validate_inputs,
    validate_narrative,
    validate_project_manifest,
    validate_revision,
    validate_timeline,
    validate_toolchain_lock,
)
from .storyboard import StoryboardValidationError, validate_storyboard


ARTIFACT_FILENAMES = {
    "analysis_index": "analysis-index.json",
    "narrative": "narrative.json",
    "storyboard": "storyboard.json",
    "timeline": "timeline.json",
}
REVISION_BRIEF_FILENAME = "brief.json"
GATE_ARTIFACT_TYPES = {
    "narrative": "narrative",
    "storyboard": "storyboard",
    "rough_cut": "preview",
}
DOWNSTREAM_GATES = {
    "narrative": ("narrative", "storyboard", "rough_cut"),
    "storyboard": ("storyboard", "rough_cut"),
    "rough_cut": ("rough_cut",),
}


class ProjectError(RuntimeError):
    """Raised when a project lifecycle operation would be unsafe."""


def _run_json_command(args: Sequence[str]) -> dict[str, Any]:
    """Run a local executable argument array and require a JSON object result."""

    try:
        completed = subprocess.run(
            list(args), capture_output=True, check=False, text=True, encoding="utf-8"
        )
    except OSError as exc:
        raise ProjectError(f"cannot execute {args[0]}: {exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()[-2000:]
        raise ProjectError(f"{args[0]} failed: {detail}")
    try:
        value = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise ProjectError(f"{args[0]} returned invalid JSON") from exc
    if not isinstance(value, dict):
        raise ProjectError(f"{args[0]} returned a non-object JSON value")
    return value


def utc_now() -> str:
    """Return a second-resolution UTC timestamp suitable for manifests."""

    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _project_root(path: Path | str) -> Path:
    return Path(path).expanduser().resolve()


def _safe_identifier(value: str, *, fallback: str = "video-project") -> str:
    normalized = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip()).strip("-._")
    if not normalized:
        normalized = fallback
    if not normalized[0].isalnum():
        normalized = f"p-{normalized}"
    return normalized[:128]


def _load_validated(path: Path, validator: Any) -> dict[str, Any]:
    try:
        return validator(load_json(path))
    except (DataError, ValidationError) as exc:
        raise ProjectError(str(exc)) from exc


def load_project(project_dir: Path | str) -> dict[str, Any]:
    """Load and validate ``project.json``."""

    root = _project_root(project_dir)
    return _load_validated(root / "project.json", validate_project_manifest)


def revision_dir(project_dir: Path | str, revision: str | None = None) -> Path:
    """Resolve a revision directory, defaulting to the current revision."""

    root = _project_root(project_dir)
    manifest = load_project(root)
    selected = revision or manifest["current_revision"]
    path = root / "revisions" / selected
    if not path.is_dir():
        raise ProjectError(f"revision does not exist: {selected}")
    return path


def load_revision(
    project_dir: Path | str, revision: str | None = None
) -> dict[str, Any]:
    """Load and validate a revision manifest."""

    directory = revision_dir(project_dir, revision)
    return _load_validated(directory / "revision.json", validate_revision)


def load_revision_brief(
    project_dir: Path | str,
    revision: str | None = None,
    *,
    revision_manifest: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], str, Path]:
    """Load the immutable brief owned by a revision.

    Revisions created before brief snapshots were introduced fall back to the
    project-root ``brief.json``. The fallback is read-only compatibility; every
    newly created revision receives its own content-bound snapshot.
    """

    root = _project_root(project_dir)
    manifest: dict[str, Any] | None = None
    selected = revision
    if revision_manifest is not None:
        try:
            manifest = validate_revision(revision_manifest)
        except ValidationError as exc:
            raise ProjectError(str(exc)) from exc
        if selected is None:
            selected = manifest["revision"]
        elif manifest["revision"] != selected:
            raise ProjectError(
                f"revision manifest names {manifest['revision']!r}, expected {selected!r}"
            )
    else:
        if selected is None:
            selected = load_project(root)["current_revision"]
        revision_path = root / "revisions" / selected / "revision.json"
        if revision_path.is_file():
            manifest = _load_validated(revision_path, validate_revision)
            if manifest["revision"] != selected:
                raise ProjectError(
                    f"revision manifest names {manifest['revision']!r}, expected {selected!r}"
                )

    descriptor = manifest.get("brief") if manifest is not None else None
    if descriptor is None:
        brief_path = root / "brief.json"
        expected_digest = None
    else:
        brief_path = root / "revisions" / str(selected) / descriptor["path"]
        expected_digest = descriptor["sha256"]
    try:
        digest = sha256_file(brief_path)
    except DataError as exc:
        raise ProjectError(str(exc)) from exc
    if expected_digest is not None and digest != expected_digest:
        raise ProjectError(f"revision {selected} brief does not match revision.json")
    brief = _load_validated(brief_path, validate_brief)
    return brief, digest, brief_path


def default_toolchain_lock(skill_version: str = "0.1.0") -> dict[str, Any]:
    """Create a local baseline lock when no doctor report was supplied.

    FFmpeg fields deliberately remain unresolved. A render preflight can enrich
    this lock; the project initializer never downloads or installs software.
    """

    return {
        "schema_version": SCHEMA_VERSION,
        "skill_version": skill_version,
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
        },
        "python": {"version": platform.python_version(), "executable": sys.executable},
        "ffmpeg": {"path": shutil.which("ffmpeg"), "version": None},
        "ffprobe": {"path": shutil.which("ffprobe"), "version": None},
        "settings": {},
    }


def initialize_project(
    project_dir: Path | str,
    brief: Mapping[str, Any],
    *,
    toolchain_lock: Mapping[str, Any] | None = None,
    project_id: str | None = None,
    skill_version: str = "0.1.0",
    created_at: str | None = None,
) -> dict[str, Any]:
    """Initialize project-wide manifests and immutable revision ``r0001``."""

    root = _project_root(project_dir)
    lifecycle_files = (
        "project.json",
        "brief.json",
        "inputs.json",
        "toolchain-lock.json",
    )
    existing = [name for name in lifecycle_files if (root / name).exists()]
    if existing:
        raise ProjectError(
            f"refusing to initialize over existing project state: {', '.join(existing)}"
        )
    normalized_brief = validate_brief(brief, require_preflight=True)
    brief_data = canonical_json_bytes(normalized_brief) + b"\n"
    brief_digest = sha256_bytes(brief_data)
    normalized_lock = validate_toolchain_lock(
        toolchain_lock or default_toolchain_lock(skill_version)
    )
    if normalized_lock["skill_version"] != skill_version:
        raise ProjectError(
            "toolchain lock skill_version must match project skill_version"
        )
    timestamp = created_at or utc_now()
    identifier = _safe_identifier(project_id or root.name)
    manifest = validate_project_manifest(
        {
            "schema_version": SCHEMA_VERSION,
            "project_id": identifier,
            "created_at": timestamp,
            "skill_version": skill_version,
            "current_revision": "r0001",
            "paths": {
                "brief": "brief.json",
                "inputs": "inputs.json",
                "toolchain_lock": "toolchain-lock.json",
                "revisions": "revisions",
                "renders": "renders",
                "cache": "cache",
            },
        }
    )
    first_revision = validate_revision(
        {
            "schema_version": SCHEMA_VERSION,
            "revision": "r0001",
            "parent_revision": None,
            "created_at": timestamp,
            "change_request": "Initial edit",
            "status": "draft",
            "brief": {
                "path": REVISION_BRIEF_FILENAME,
                "sha256": brief_digest,
            },
            "artifacts": {},
        }
    )
    root.mkdir(parents=True, exist_ok=True)
    for directory in ("cache", "renders", "revisions/r0001"):
        (root / directory).mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(root / "brief.json", brief_data)
    atomic_write_bytes(root / "revisions/r0001/brief.json", brief_data)
    write_json(root / "inputs.json", {"schema_version": SCHEMA_VERSION, "inputs": []})
    write_json(root / "toolchain-lock.json", normalized_lock)
    write_json(root / "revisions/r0001/revision.json", first_revision)
    atomic_write_bytes(root / "revisions/r0001/approvals.jsonl", b"")
    # Write the root pointer last so interrupted initialization is never mistaken
    # for a complete project.
    write_json(root / "project.json", manifest)
    return manifest


def _portable_reference(project_dir: Path, source: Path) -> str:
    try:
        return source.relative_to(project_dir).as_posix()
    except ValueError:
        return str(source)


def load_inputs_manifest(
    project_dir: Path | str,
    *,
    verify_files: bool = False,
) -> dict[str, Any]:
    """Load ``inputs.json`` and optionally verify every current file digest."""

    root = _project_root(project_dir)
    manifest = _load_validated(root / "inputs.json", validate_inputs)
    if verify_files:
        for item in manifest["inputs"]:
            resolve_input_path(
                root, item["input_id"], verify_hash=True, manifest=manifest
            )
    return manifest


# Friendly short alias for analyzers and renderers.
load_inputs = load_inputs_manifest


def input_index(
    project_dir: Path | str, *, verify_files: bool = False
) -> dict[str, dict[str, Any]]:
    """Return validated inputs keyed by stable ``input_id``."""

    manifest = load_inputs_manifest(project_dir, verify_files=verify_files)
    return {item["input_id"]: item for item in manifest["inputs"]}


def resolve_input_path(
    project_dir: Path | str,
    input_id: str,
    *,
    verify_hash: bool = True,
    manifest: Mapping[str, Any] | None = None,
) -> Path:
    """Resolve an ``input_id`` and reject missing or content-changed sources."""

    root = _project_root(project_dir)
    loaded = (
        validate_inputs(manifest)
        if manifest is not None
        else load_inputs_manifest(root)
    )
    item = next(
        (entry for entry in loaded["inputs"] if entry["input_id"] == input_id), None
    )
    if item is None:
        raise ProjectError(f"unknown input_id: {input_id}")
    path = Path(item["reference"]).expanduser()
    if not path.is_absolute():
        path = root / path
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise ProjectError(f"input {input_id} is unavailable at {path}: {exc}") from exc
    if not resolved.is_file():
        raise ProjectError(f"input {input_id} is not a regular file: {resolved}")
    if resolved.stat().st_size != item["size_bytes"]:
        raise ProjectError(f"input {input_id} size changed; register it as a new input")
    if verify_hash:
        try:
            digest = sha256_file(resolved)
        except DataError as exc:
            raise ProjectError(str(exc)) from exc
        if digest != item["sha256"]:
            raise ProjectError(
                f"input {input_id} content changed; register it as a new input"
            )
    return resolved


def register_input(
    project_dir: Path | str,
    source: Path | str,
    *,
    kind: str,
    input_id: str | None = None,
    audio_role: str | None = None,
    source_audio: str | None = None,
    # Compatibility for projects created during the v1 development cycle. New
    # callers and persisted manifests use the plan's canonical `source_audio`.
    source_audio_policy: str | None = None,
    probe: Mapping[str, Any] | None = None,
    ffprobe: str = "ffprobe",
) -> dict[str, Any]:
    """Register a referenced source with its current size and full SHA-256."""

    root = _project_root(project_dir)
    load_project(root)
    try:
        source_path = Path(source).expanduser().resolve(strict=True)
    except OSError as exc:
        raise ProjectError(f"cannot register source {source}: {exc}") from exc
    if not source_path.is_file():
        raise ProjectError(f"input must be a regular file: {source_path}")
    try:
        digest = sha256_file(source_path)
    except DataError as exc:
        raise ProjectError(str(exc)) from exc
    identifier = _safe_identifier(input_id or f"in-{digest[:16]}")
    item: dict[str, Any] = {
        "input_id": identifier,
        "reference": _portable_reference(root, source_path),
        "kind": kind,
        "size_bytes": source_path.stat().st_size,
        "sha256": digest,
    }
    if probe is None:
        raw_probe = _run_json_command(
            [
                ffprobe,
                "-v",
                "error",
                "-show_error",
                "-show_format",
                "-show_streams",
                "-of",
                "json",
                str(source_path),
            ]
        )
        streams = raw_probe.get("streams")
        if not isinstance(streams, list) or not streams:
            raise ProjectError(f"input has no decodable streams: {source_path}")
        stream_kinds = {
            stream.get("codec_type")
            for stream in streams
            if isinstance(stream, Mapping)
        }
        expected_kind = "video" if kind == "video" else "audio"
        if expected_kind not in stream_kinds:
            raise ProjectError(
                f"registered kind {kind!r} does not match decoded streams"
            )
        durations: list[float] = []
        format_data = raw_probe.get("format")
        if isinstance(format_data, Mapping):
            try:
                durations.append(float(format_data.get("duration")))
            except (TypeError, ValueError):
                pass
        for stream in streams:
            if not isinstance(stream, Mapping):
                continue
            try:
                durations.append(float(stream.get("duration")))
            except (TypeError, ValueError):
                pass
        duration_seconds = max(
            (value for value in durations if math.isfinite(value)), default=0.0
        )
        if duration_seconds <= 0:
            raise ProjectError(f"input duration is missing or invalid: {source_path}")
        video_streams = [
            stream for stream in streams if stream.get("codec_type") == "video"
        ]
        audio_streams = [
            stream for stream in streams if stream.get("codec_type") == "audio"
        ]
        hdr = any(
            str(stream.get("color_transfer", "")).lower()
            in {"smpte2084", "arib-std-b67"}
            or str(stream.get("color_primaries", "")).lower() == "bt2020"
            for stream in video_streams
        )
        max_channels = max(
            (int(stream.get("channels", 0) or 0) for stream in audio_streams), default=0
        )
        if hdr:
            raise ProjectError(
                "HDR input is unsupported in v1; convert explicitly to SDR first"
            )
        if max_channels > 2:
            raise ProjectError("multichannel audio input is unsupported in v1")
        probe = {
            "schema_version": SCHEMA_VERSION,
            "duration_us": round(duration_seconds * 1_000_000),
            "format_name": format_data.get("format_name")
            if isinstance(format_data, Mapping)
            else None,
            "video_streams": len(video_streams),
            "audio_streams": len(audio_streams),
            "hdr": False,
            "max_audio_channels": max_channels,
        }
    if kind == "audio":
        if audio_role is None:
            raise ProjectError("audio inputs require audio_role")
        item["audio_role"] = audio_role
    elif kind == "video":
        if source_audio is not None and source_audio_policy is not None:
            raise ProjectError("provide source_audio only once")
        source_audio = source_audio if source_audio is not None else source_audio_policy
        if source_audio is None:
            raise ProjectError(
                "video inputs require source_audio: mute, candidate, or required"
            )
        if (
            source_audio == "required"
            and isinstance(probe, Mapping)
            and probe.get("audio_streams") == 0
        ):
            raise ProjectError(
                "source_audio required but the video has no audio stream"
            )
        item["source_audio"] = source_audio
    if probe is not None:
        item["probe"] = copy.deepcopy(dict(probe))
    manifest = load_inputs_manifest(root)
    previous = next(
        (entry for entry in manifest["inputs"] if entry["input_id"] == identifier), None
    )
    if previous is not None:
        if previous == item:
            return previous
        raise ProjectError(f"input_id is already registered: {identifier}")
    manifest["inputs"].append(item)
    try:
        normalized = validate_inputs(manifest)
    except ValidationError as exc:
        raise ProjectError(str(exc)) from exc
    write_json(root / "inputs.json", normalized)
    return item


def _artifact_errors(root: Path, revision: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    directory = root / "revisions" / revision["revision"]
    for artifact_type, descriptor in revision["artifacts"].items():
        path = directory / descriptor["path"]
        if not path.is_file():
            errors.append(
                f"{revision['revision']} artifact is missing: {artifact_type}"
            )
            continue
        try:
            digest = sha256_file(path)
        except DataError as exc:
            errors.append(str(exc))
            continue
        if digest != descriptor["sha256"]:
            errors.append(
                f"{revision['revision']} artifact hash changed: {artifact_type}"
            )
    return errors


def _analysis_candidate_index(
    analysis_index: Mapping[str, Any],
) -> dict[tuple[str, str], dict[str, int]]:
    """Index validated semantic usable ranges by registered candidate identity."""

    result: dict[tuple[str, str], dict[str, int]] = {}
    semantic = analysis_index["semantic_annotations"]
    for annotation in semantic["annotations"]:
        usable_start_us = annotation["usable_source_start_us"]
        result[(annotation["input_id"], annotation["candidate_id"])] = {
            "usable_start_us": usable_start_us,
            "usable_end_us": usable_start_us + annotation["usable_source_duration_us"],
        }
    return result


def _load_current_analysis_index(
    root: Path,
    revision_manifest: Mapping[str, Any],
    *,
    inputs_manifest: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], str, dict[tuple[str, str], dict[str, int]]]:
    """Load the revision index and prove its bytes and sources are current."""

    revision = revision_manifest["revision"]
    descriptor = revision_manifest["artifacts"].get("analysis_index")
    if descriptor is None:
        raise ProjectError(
            f"revision {revision} requires a completed analysis_index before narrative work"
        )
    path = root / "revisions" / revision / descriptor["path"]
    if not path.is_file():
        raise ProjectError(f"analysis_index artifact is missing: {path}")
    try:
        digest = sha256_file(path)
        if digest != descriptor["sha256"]:
            raise ProjectError("analysis_index does not match revision.json")
        payload = load_json(path)
        manifest = dict(inputs_manifest or load_inputs_manifest(root))
        inputs = {item["input_id"]: item for item in manifest["inputs"]}
        normalized = validate_analysis_index(
            payload,
            known_inputs=inputs,
            expected_input_manifest_sha256=sha256_bytes(canonical_json_bytes(manifest)),
        )
    except (DataError, ValidationError) as exc:
        raise ProjectError(str(exc)) from exc
    return normalized, digest, _analysis_candidate_index(normalized)


def new_revision(
    project_dir: Path | str,
    change_request: str,
    *,
    parent_revision: str | None = None,
    carry_forward: bool = True,
    brief: Mapping[str, Any] | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    """Create a child revision without changing any parent file.

    By default the parent's brief and authoritative artifacts are carried
    forward, with revision-owned JSON rebound and revalidated for the child.
    A complete ``brief`` override changes only the child. Approvals and renders
    are never carried. Parent bytes remain untouched.
    """

    if not change_request.strip():
        raise ProjectError("change_request must not be empty")
    root = _project_root(project_dir)
    project = load_project(root)
    parent_id = parent_revision or project["current_revision"]
    parent = load_revision(root, parent_id)
    artifact_errors = _artifact_errors(root, parent)
    if artifact_errors:
        raise ProjectError(
            "cannot branch from a damaged revision: " + "; ".join(artifact_errors)
        )
    parent_brief, parent_brief_digest, parent_brief_path = load_revision_brief(
        root, parent_id, revision_manifest=parent
    )
    if brief is None:
        effective_brief = parent_brief
        brief_digest = parent_brief_digest
        try:
            brief_data = parent_brief_path.read_bytes()
        except OSError as exc:
            raise ProjectError(f"cannot carry parent brief: {exc}") from exc
    else:
        effective_brief = validate_brief(brief, require_preflight=True)
        brief_data = canonical_json_bytes(effective_brief) + b"\n"
        brief_digest = sha256_bytes(brief_data)
    existing_ids = sorted(
        path.name
        for path in (root / "revisions").iterdir()
        if path.is_dir() and re.fullmatch(r"r[0-9]{4,}", path.name)
    )
    next_number = max((int(item[1:]) for item in existing_ids), default=0) + 1
    revision_id = f"r{next_number:04d}"
    destination = root / "revisions" / revision_id
    if destination.exists():
        raise ProjectError(f"revision already exists: {revision_id}")
    carried: list[tuple[str, str, bytes]] = []
    carried_values: dict[str, dict[str, Any]] = {}
    creative_chain_dropped = False
    if carry_forward:
        parent_dir = root / "revisions" / parent_id
        inputs_manifest = load_inputs_manifest(root, verify_files=True)
        inputs = {item["input_id"]: item for item in inputs_manifest["inputs"]}
        analysis_digest: str | None = None
        analysis_candidates: dict[tuple[str, str], dict[str, int]] | None = None
        if {"analysis_index", "narrative"}.intersection(parent["artifacts"]):
            _, analysis_digest, analysis_candidates = _load_current_analysis_index(
                root, parent, inputs_manifest=inputs_manifest
            )
        for artifact_type, descriptor in parent["artifacts"].items():
            source = parent_dir / descriptor["path"]
            if _is_render_artifact(artifact_type, descriptor["path"]):
                continue
            if creative_chain_dropped and artifact_type in {
                "narrative",
                "storyboard",
                "timeline",
            }:
                continue
            try:
                if artifact_type in {"narrative", "storyboard", "timeline"}:
                    value = load_json(source)
                    if artifact_type == "narrative":
                        value["revision"] = revision_id
                        value = validate_narrative(
                            value,
                            expected_revision=revision_id,
                            known_inputs=inputs,
                            target_duration_us=effective_brief["deliverable"][
                                "target_duration_us"
                            ],
                            expected_analysis_index_sha256=analysis_digest,
                            analysis_candidates=analysis_candidates,
                        )
                    elif artifact_type == "storyboard":
                        storyboard_payload = dict(value)
                        storyboard_payload.pop("revision", None)
                        value = validate_storyboard(
                            storyboard_payload,
                            strict_timeline=True,
                            output_fps=str(effective_brief["deliverable"]["fps"]),
                        )
                        if (
                            value["target_duration_us"]
                            != effective_brief["deliverable"]["target_duration_us"]
                        ):
                            raise ProjectError(
                                "storyboard target_duration_us must match brief target_duration_us"
                            )
                        _validate_storyboard_sources(value, inputs)
                        value = {"revision": revision_id, **value}
                    else:
                        value["revision"] = revision_id
                        value = validate_timeline(
                            value,
                            expected_revision=revision_id,
                            known_inputs=inputs,
                            max_duration_us=effective_brief["deliverable"][
                                "max_duration_us"
                            ],
                            output_fps=str(effective_brief["deliverable"]["fps"]),
                        )
                    carried_values[artifact_type] = value
                    data = canonical_json_bytes(value) + b"\n"
                else:
                    data = source.read_bytes()
            except (ValidationError, StoryboardValidationError, ProjectError) as exc:
                if brief is not None and artifact_type in {
                    "narrative",
                    "storyboard",
                    "timeline",
                }:
                    creative_chain_dropped = True
                    continue
                raise ProjectError(
                    f"cannot carry {artifact_type} into {revision_id}: {exc}"
                ) from exc
            except (OSError, DataError) as exc:
                raise ProjectError(
                    f"cannot carry {artifact_type} into {revision_id}: {exc}"
                ) from exc
            carried.append((artifact_type, descriptor["path"], data))
        narrative = carried_values.get("narrative")
        storyboard = carried_values.get("storyboard")
        timeline = carried_values.get("timeline")
        if narrative is not None and storyboard is not None:
            _validate_storyboard_against_narrative(storyboard, narrative)
        if storyboard is not None and timeline is not None:
            _validate_timeline_against_storyboard(timeline, storyboard)
    artifacts = {
        artifact_type: {"path": path, "sha256": sha256_bytes(data)}
        for artifact_type, path, data in carried
    }
    revision = validate_revision(
        {
            "schema_version": SCHEMA_VERSION,
            "revision": revision_id,
            "parent_revision": parent_id,
            "created_at": created_at or utc_now(),
            "change_request": change_request.strip(),
            "status": "draft",
            "brief": {
                "path": REVISION_BRIEF_FILENAME,
                "sha256": brief_digest,
            },
            "artifacts": artifacts,
        }
    )
    destination.mkdir(parents=False)
    atomic_write_bytes(destination / REVISION_BRIEF_FILENAME, brief_data)
    for _, relative_path, data in carried:
        atomic_write_bytes(destination / relative_path, data)
    write_json(destination / "revision.json", revision)
    atomic_write_bytes(destination / "approvals.jsonl", b"")
    project["current_revision"] = revision_id
    write_json(root / "project.json", validate_project_manifest(project))
    return revision


def _is_render_artifact(artifact_type: str, relative_path: str) -> bool:
    """Return whether a revision descriptor represents disposable render output."""

    if artifact_type in {
        "preview",
        "master",
        "rough_cut",
        "preview_qc",
        "master_qc",
        "render_manifest",
    }:
        return True
    path = Path(relative_path)
    return path.suffix.lower() in {".mp4", ".mov", ".mkv", ".webm"}


def load_approvals(
    project_dir: Path | str, revision: str | None = None
) -> list[dict[str, Any]]:
    """Load and validate an append-only revision approval log."""

    directory = revision_dir(project_dir, revision)
    try:
        raw_records = load_jsonl(directory / "approvals.jsonl")
        records = [validate_approval(record) for record in raw_records]
    except (DataError, ValidationError) as exc:
        raise ProjectError(str(exc)) from exc
    identifiers = [record["approval_id"] for record in records]
    duplicates = sorted({item for item in identifiers if identifiers.count(item) > 1})
    if duplicates:
        raise ProjectError(f"duplicate approval ids: {', '.join(duplicates)}")
    return records


def _has_ever_been_approved(
    records: Iterable[Mapping[str, Any]], artifact_type: str
) -> bool:
    gate = artifact_type if artifact_type in {"narrative", "storyboard"} else None
    return any(
        record.get("decision") == "approved"
        and (
            record.get("artifact_type") == artifact_type
            or (gate and record.get("gate") == gate)
        )
        for record in records
    )


def put_artifact(
    project_dir: Path | str,
    revision: str,
    artifact_type: str,
    artifact: Mapping[str, Any] | Path | str,
) -> dict[str, Any]:
    """Validate and canonically store one revision JSON artifact.

    An artifact that has ever been approved in this revision cannot be replaced,
    even after an invalidation. Create a child revision instead.
    """

    # The CLI/documentation use a readable hyphen while revision manifests use
    # the same underscore identifier as the public schema registry.
    artifact_type = {"analysis-index": "analysis_index"}.get(
        artifact_type, artifact_type
    )
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", artifact_type):
        raise ProjectError("artifact_type is not a valid identifier")
    root = _project_root(project_dir)
    revision_manifest = load_revision(root, revision)
    if isinstance(artifact, Mapping):
        value = copy.deepcopy(dict(artifact))
    else:
        try:
            value = load_json(Path(artifact))
        except DataError as exc:
            raise ProjectError(str(exc)) from exc
    if artifact_type in {"analysis_index", "narrative", "storyboard", "timeline"}:
        inputs_manifest = load_inputs_manifest(
            root, verify_files=artifact_type in {"analysis_index", "narrative"}
        )
        inputs = {item["input_id"]: item for item in inputs_manifest["inputs"]}
        brief, _, _ = load_revision_brief(
            root, revision, revision_manifest=revision_manifest
        )
    if artifact_type == "analysis_index":
        try:
            value = validate_analysis_index(
                value,
                known_inputs=inputs,
                expected_input_manifest_sha256=sha256_bytes(
                    canonical_json_bytes(inputs_manifest)
                ),
            )
        except ValidationError as exc:
            raise ProjectError(str(exc)) from exc
    elif artifact_type == "narrative":
        _, analysis_digest, analysis_candidates = _load_current_analysis_index(
            root, revision_manifest, inputs_manifest=inputs_manifest
        )
        try:
            value = validate_narrative(
                value,
                expected_revision=revision,
                known_inputs=inputs,
                target_duration_us=brief["deliverable"]["target_duration_us"],
                expected_analysis_index_sha256=analysis_digest,
                analysis_candidates=analysis_candidates,
            )
        except ValidationError as exc:
            raise ProjectError(str(exc)) from exc
    elif artifact_type == "storyboard":
        # Storyboard generation is a separate creative gate. Do not persist it
        # until the exact current narrative has explicit content-bound approval.
        require_approval(root, revision, "narrative")
        storyboard_payload = dict(value)
        supplied_revision = storyboard_payload.pop("revision", revision)
        if supplied_revision != revision:
            raise ProjectError(f"storyboard revision must equal {revision!r}")
        try:
            normalized_storyboard = validate_storyboard(
                storyboard_payload,
                strict_timeline=True,
                output_fps=str(brief["deliverable"]["fps"]),
            )
        except StoryboardValidationError as exc:
            raise ProjectError(str(exc)) from exc
        if (
            normalized_storyboard["target_duration_us"]
            != brief["deliverable"]["target_duration_us"]
        ):
            raise ProjectError(
                "storyboard target_duration_us must match brief target_duration_us"
            )
        _validate_storyboard_sources(normalized_storyboard, inputs)
        try:
            narrative = load_json(root / "revisions" / revision / "narrative.json")
        except DataError as exc:
            raise ProjectError(str(exc)) from exc
        _validate_storyboard_against_narrative(normalized_storyboard, narrative)
        # The renderer/HTML validator deliberately knows nothing about project
        # revisions. Preserve ownership as a lifecycle-level field.
        value = {"revision": revision, **normalized_storyboard}
    elif artifact_type == "timeline":
        require_approval(root, revision, "storyboard")
        try:
            value = validate_timeline(
                value,
                expected_revision=revision,
                known_inputs=inputs,
                max_duration_us=brief["deliverable"]["max_duration_us"],
                output_fps=str(brief["deliverable"]["fps"]),
            )
        except ValidationError as exc:
            raise ProjectError(str(exc)) from exc
        try:
            approved_storyboard = load_json(
                root / "revisions" / revision / "storyboard.json"
            )
        except DataError as exc:
            raise ProjectError(str(exc)) from exc
        _validate_timeline_against_storyboard(value, approved_storyboard)
    filename = ARTIFACT_FILENAMES.get(artifact_type, f"{artifact_type}.json")
    target = root / "revisions" / revision / filename
    data = canonical_json_bytes(value) + b"\n"
    digest = sha256_bytes(data)
    existing = revision_manifest["artifacts"].get(artifact_type)
    if existing and target.exists() and existing["sha256"] == digest:
        return copy.deepcopy(existing)
    if revision_manifest["status"] == "locked":
        raise ProjectError(f"revision {revision} is locked; create a new revision")
    approvals = load_approvals(root, revision)
    if artifact_type == "analysis_index" and _has_ever_been_approved(
        approvals, "narrative"
    ):
        raise ProjectError(
            "refusing to overwrite analysis_index behind an approved narrative; "
            "create a new revision"
        )
    if _has_ever_been_approved(approvals, artifact_type):
        raise ProjectError(
            f"refusing to overwrite approved {artifact_type}; create a new revision"
        )
    atomic_write_bytes(target, data)
    descriptor = {"path": filename, "sha256": digest}
    revision_manifest["artifacts"][artifact_type] = descriptor
    write_json(
        root / "revisions" / revision / "revision.json",
        validate_revision(revision_manifest),
    )
    return descriptor


def _validate_storyboard_sources(
    storyboard: Mapping[str, Any], inputs: Mapping[str, Mapping[str, Any]]
) -> None:
    """Require every selected/alternate storyboard range to be footage-bound."""

    errors: list[str] = []
    for card_index, card in enumerate(storyboard["cards"]):
        ranges = [(f"cards[{card_index}]", card)]
        ranges.extend(
            (f"cards[{card_index}].alternates[{index}]", alternate)
            for index, alternate in enumerate(card.get("alternates", []))
        )
        for field, selection in ranges:
            input_id = selection["input_id"]
            source = inputs.get(input_id)
            if source is None:
                errors.append(f"{field}.input_id does not reference inputs.json")
                continue
            if source.get("kind") != "video":
                errors.append(f"{field}.input_id must reference a video input")
            probe = source.get("probe")
            if not isinstance(probe, Mapping) or not isinstance(
                probe.get("duration_us"), int
            ):
                errors.append(f"{field}.input_id has no probed duration")
                continue
            end_us = selection["source_start_us"] + selection["source_duration_us"]
            if end_us > probe["duration_us"]:
                errors.append(f"{field} exceeds the probed source duration")
        for evidence_index, evidence in enumerate(card.get("evidence", [])):
            source_time_us = evidence["source_time_us"]
            if source_time_us < card["source_start_us"] or source_time_us > (
                card["source_start_us"] + card["source_duration_us"]
            ):
                errors.append(
                    f"cards[{card_index}].evidence[{evidence_index}].source_time_us "
                    "must fall inside the selected source range"
                )
        for alternate_index, alternate in enumerate(card.get("alternates", [])):
            for evidence_index, evidence in enumerate(alternate.get("evidence", [])):
                source_time_us = evidence["source_time_us"]
                if source_time_us < alternate["source_start_us"] or source_time_us > (
                    alternate["source_start_us"] + alternate["source_duration_us"]
                ):
                    errors.append(
                        f"cards[{card_index}].alternates[{alternate_index}].evidence"
                        f"[{evidence_index}].source_time_us must fall inside the alternate range"
                    )
    if errors:
        raise ProjectError(
            "invalid storyboard source references:\n- " + "\n- ".join(errors)
        )


def _selected_narrative_beats(narrative: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    selected = narrative.get("selected_alternative_id")
    for alternative in narrative.get("alternatives", []):
        if alternative.get("alternative_id") == selected:
            return list(alternative.get("beats", []))
    raise ProjectError("selected narrative alternative is missing")


def _validate_storyboard_against_narrative(
    storyboard: Mapping[str, Any], narrative: Mapping[str, Any]
) -> None:
    narrative_beats = _selected_narrative_beats(narrative)
    storyboard_beats = storyboard.get("beats", [])
    errors: list[str] = []
    if len(storyboard_beats) != len(narrative_beats):
        errors.append(
            "storyboard must contain every selected narrative beat exactly once"
        )
    for index, (planned, selected) in enumerate(zip(storyboard_beats, narrative_beats)):
        if planned.get("beat_id") != selected.get("beat_id"):
            errors.append(
                f"beats[{index}].beat_id does not match the selected narrative"
            )
        if planned.get("start_us") != selected.get("start_us"):
            errors.append(
                f"beats[{index}].start_us does not match the selected narrative"
            )
        if planned.get("duration_us") != selected.get("duration_us"):
            errors.append(
                f"beats[{index}].duration_us does not match the selected narrative"
            )
    if errors:
        raise ProjectError(
            "storyboard is not aligned with approved narrative:\n- "
            + "\n- ".join(errors)
        )


def _validate_timeline_against_storyboard(
    timeline: Mapping[str, Any], storyboard: Mapping[str, Any]
) -> None:
    video_clips = [
        clip
        for track in timeline.get("tracks", [])
        if track.get("kind") == "video"
        for clip in track.get("clips", [])
    ]
    cards = storyboard.get("cards", [])
    errors: list[str] = []
    if len(video_clips) != len(cards):
        errors.append(
            "video timeline must contain one clip per approved storyboard card"
        )
    for index, (clip, card) in enumerate(zip(video_clips, cards)):
        expected = {
            "input_id": card.get("input_id"),
            "source_start_us": card.get("source_start_us"),
            "source_duration_us": card.get("source_duration_us"),
            "output_duration_us": card.get(
                "output_duration_us", card.get("source_duration_us")
            ),
            "timeline_start_us": card.get("output_start_us"),
            "speed": card.get("speed", {"num": 1, "den": 1}),
        }
        for field, value in expected.items():
            if clip.get(field) != value:
                errors.append(
                    f"video clip {index} {field} does not match storyboard card"
                )
        if clip.get("storyboard_card_id", clip.get("id")) != card.get("card_id"):
            errors.append(
                f"video clip {index} must link to storyboard card {card.get('card_id')!r}"
            )
        storyboard_transition = card.get("transition", "cut")
        transition = clip.get("transition_out", {"type": "cut", "duration_us": 0})
        if transition.get("type", "cut") != storyboard_transition:
            errors.append(
                f"video clip {index} transition does not match storyboard card"
            )
        if transition.get("duration_us", 0) != card.get("transition_duration_us", 0):
            errors.append(
                f"video clip {index} transition duration does not match storyboard card"
            )
    if errors:
        raise ProjectError(
            "timeline is not aligned with approved storyboard:\n- "
            + "\n- ".join(errors)
        )


def _next_approval_id(records: Sequence[Mapping[str, Any]]) -> str:
    return f"ap-{len(records) + 1:04d}"


def _latest_gate_record(
    records: Iterable[Mapping[str, Any]], gate: str
) -> Mapping[str, Any] | None:
    latest: Mapping[str, Any] | None = None
    for record in records:
        if record.get("gate") == gate:
            latest = record
    return latest


def _reference_for_record(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root).as_posix()
    except ValueError:
        return str(path.resolve())


def _path_from_record(root: Path, reference: str) -> Path:
    path = Path(reference).expanduser()
    return path if path.is_absolute() else root / path


def _gate_artifacts(
    root: Path,
    revision: str,
    gate: str,
    *,
    artifact_path: Path | str | None = None,
    qc_report_path: Path | str | None = None,
) -> tuple[str, dict[str, Path]]:
    directory = root / "revisions" / revision
    if gate in {"narrative", "storyboard"}:
        artifact_type = gate
        path = (
            Path(artifact_path)
            if artifact_path is not None
            else directory / f"{gate}.json"
        )
        return artifact_type, {gate: path}
    preview = (
        Path(artifact_path) if artifact_path is not None else directory / "preview.mp4"
    )
    qc_report = (
        Path(qc_report_path)
        if qc_report_path is not None
        else root / "renders" / revision / "preview" / "qc.json"
    )
    return "preview", {
        "preview": preview,
        "timeline": directory / "timeline.json",
        "render_lock": root
        / "renders"
        / revision
        / "preview"
        / "render-lock.json",
        "qc_report": qc_report,
    }


def _hash_gate_paths(paths: Mapping[str, Path]) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for name, path in paths.items():
        if not path.is_file():
            raise ProjectError(f"approval artifact is missing: {path}")
        try:
            hashes[name] = sha256_file(path)
        except DataError as exc:
            raise ProjectError(str(exc)) from exc
    return hashes


def validate_render_lock_provenance(
    project_dir: Path | str,
    revision: str,
    profile: str,
    *,
    render_path: Path | str | None = None,
    timeline_path: Path | str | None = None,
    render_lock_path: Path | str | None = None,
) -> dict[str, Any]:
    """Prove that a completed render lock binds all current render inputs."""

    if profile not in {"preview", "master"}:
        raise ProjectError("render-lock profile must be preview or master")
    root = _project_root(project_dir)
    revision_directory = root / "revisions" / revision
    expected_render_path = revision_directory / (
        "preview.mp4" if profile == "preview" else "master.mp4"
    )
    expected_timeline_path = revision_directory / "timeline.json"
    expected_lock_path = root / "renders" / revision / profile / "render-lock.json"
    selected_render_path = Path(render_path or expected_render_path).expanduser().resolve()
    selected_timeline_path = Path(
        timeline_path or expected_timeline_path
    ).expanduser().resolve()
    selected_lock_path = Path(
        render_lock_path or expected_lock_path
    ).expanduser().resolve()
    errors: list[str] = []
    for label, selected, expected in (
        ("output", selected_render_path, expected_render_path.resolve()),
        ("timeline", selected_timeline_path, expected_timeline_path.resolve()),
        ("render lock", selected_lock_path, expected_lock_path.resolve()),
    ):
        if selected != expected:
            errors.append(f"{label} path is not the canonical {profile} path")
    for label, path in (
        ("output", selected_render_path),
        ("timeline", selected_timeline_path),
        ("render lock", selected_lock_path),
        ("toolchain lock", root / "toolchain-lock.json"),
        ("input manifest", root / "inputs.json"),
    ):
        if not path.is_file():
            errors.append(f"{label} is missing: {path}")
    if errors:
        raise ProjectError("invalid render-lock provenance:\n- " + "\n- ".join(errors))
    try:
        lock = load_json(selected_lock_path)
        render_digest = sha256_file(selected_render_path)
        timeline_digest = sha256_file(selected_timeline_path)
        lock_digest = sha256_file(selected_lock_path)
        toolchain_digest = sha256_file(root / "toolchain-lock.json")
        input_manifest_digest = sha256_file(root / "inputs.json")
        brief, brief_digest, brief_path = load_revision_brief(root, revision)
        manifest = load_inputs_manifest(root, verify_files=True)
        implementation_digest = sha256_file(Path(__file__).with_name("render.py"))
    except (DataError, ProjectError) as exc:
        raise ProjectError(f"invalid render-lock provenance: {exc}") from exc

    expected_source_hashes = {
        item["input_id"]: item["sha256"] for item in manifest["inputs"]
    }
    revision_manifest_path = revision_directory / "revision.json"
    if revision_manifest_path.is_file():
        try:
            revision_manifest = _load_validated(
                revision_manifest_path, validate_revision
            )
        except ProjectError as exc:
            errors.append(str(exc))
        else:
            if revision_manifest["revision"] != revision:
                errors.append("revision.json names a different revision")
            timeline_descriptor = revision_manifest["artifacts"].get("timeline")
            if timeline_descriptor is None:
                errors.append("timeline is not registered in revision.json")
            elif timeline_descriptor.get("sha256") != timeline_digest:
                errors.append("timeline does not match revision.json")
    expected_brief_path = brief_path.relative_to(root).as_posix()
    expected_values = {
        "schema_version": SCHEMA_VERSION,
        "profile": profile,
        "output_sha256": render_digest,
        "timeline_sha256": timeline_digest,
        "brief_path": expected_brief_path,
        "brief_sha256": brief_digest,
        "toolchain_lock_sha256": toolchain_digest,
        "input_manifest_path": "inputs.json",
        "input_manifest_sha256": input_manifest_digest,
        "implementation_sha256": implementation_digest,
    }
    for field, expected in expected_values.items():
        if lock.get(field) != expected:
            errors.append(f"{field} does not match current project state")
    if lock.get("source_sha256") != expected_source_hashes:
        errors.append("source_sha256 does not match the current input manifest")
    output_value = lock.get("output")
    if not isinstance(output_value, str) or not output_value.strip():
        errors.append("output must name the rendered file")
    else:
        locked_output = Path(output_value).expanduser()
        if not locked_output.is_absolute():
            locked_output = root / locked_output
        if locked_output.resolve() != selected_render_path:
            errors.append("output does not resolve to the current rendered file")
    if not isinstance(lock.get("completed_at"), str) or not lock["completed_at"].strip():
        errors.append("completed_at must describe a completed render")
    if errors:
        raise ProjectError("invalid render-lock provenance:\n- " + "\n- ".join(errors))
    return {
        "lock": lock,
        "path": selected_lock_path,
        "sha256": lock_digest,
        "render_sha256": render_digest,
        "timeline_sha256": timeline_digest,
        "brief_sha256": brief_digest,
        "input_manifest_sha256": input_manifest_digest,
        "source_sha256": expected_source_hashes,
        "toolchain_lock_sha256": toolchain_digest,
        "implementation_sha256": implementation_digest,
        "brief": brief,
    }


def validate_qc_report_provenance(
    project_dir: Path | str,
    revision: str,
    profile: str,
    *,
    qc_path: Path | str | None = None,
    render_provenance: Mapping[str, Any] | None = None,
    require_passed: bool = False,
) -> dict[str, Any]:
    """Validate that a QC report describes the exact current render bundle."""

    if profile not in {"preview", "master"}:
        raise ProjectError("QC profile must be preview or master")
    root = _project_root(project_dir)
    expected_path = root / "renders" / revision / profile / "qc.json"
    selected_path = Path(qc_path or expected_path).expanduser().resolve()
    errors: list[str] = []
    if selected_path != expected_path.resolve():
        errors.append(f"QC path is not the canonical {profile} path")
    if not selected_path.is_file():
        errors.append(f"QC report is missing: {selected_path}")
    if errors:
        raise ProjectError(f"invalid {profile} QC provenance:\n- " + "\n- ".join(errors))
    try:
        provenance = dict(
            render_provenance
            or validate_render_lock_provenance(root, revision, profile)
        )
        report = load_json(selected_path)
        report_digest = sha256_file(selected_path)
        _, brief_digest, brief_path = load_revision_brief(root, revision)
    except (DataError, ProjectError) as exc:
        raise ProjectError(f"invalid {profile} QC provenance: {exc}") from exc

    render_path = root / "revisions" / revision / (
        "preview.mp4" if profile == "preview" else "master.mp4"
    )
    render_lock_path = root / "renders" / revision / profile / "render-lock.json"
    expected_values = {
        "schema_version": SCHEMA_VERSION,
        "revision": revision,
        "profile": profile,
        "render_sha256": provenance["render_sha256"],
        "timeline_sha256": provenance["timeline_sha256"],
        "render_lock_sha256": provenance["sha256"],
        "brief_sha256": brief_digest,
    }
    for field, expected in expected_values.items():
        if report.get(field) != expected:
            errors.append(f"{field} does not match the current {profile} bundle")
    expected_paths = {
        "render_path": render_path.relative_to(root).as_posix(),
        "render_lock_path": render_lock_path.relative_to(root).as_posix(),
        "brief_path": brief_path.relative_to(root).as_posix(),
    }
    for field, expected in expected_paths.items():
        if field in report and report[field] != expected:
            errors.append(f"{field} does not resolve to the current {profile} bundle")
    passed = report.get("passed")
    if not isinstance(passed, bool):
        errors.append("passed must be a boolean")
    elif require_passed and not passed:
        errors.append(f"{profile} QC must pass before delivery review")
    technical = report.get("technical_outcome")
    if technical is not None:
        if not isinstance(technical, Mapping):
            errors.append("technical_outcome must be an object")
        else:
            expected_status = "passed" if passed is True else "failed"
            if technical.get("passed") is not passed:
                errors.append("technical_outcome.passed must equal passed")
            if technical.get("status") != expected_status:
                errors.append("technical_outcome.status must agree with passed")
    if (
        "input_manifest_sha256" in report
        and report["input_manifest_sha256"] != provenance["input_manifest_sha256"]
    ):
        errors.append("input_manifest_sha256 does not match current inputs.json")
    render_summary = report.get("render_provenance")
    if render_summary is not None:
        if not isinstance(render_summary, Mapping):
            errors.append("render_provenance must be an object")
        else:
            for field in (
                "toolchain_lock_sha256",
                "input_manifest_sha256",
                "source_sha256",
                "implementation_sha256",
            ):
                if render_summary.get(field) != provenance[field]:
                    errors.append(
                        f"render_provenance.{field} does not match the render lock"
                    )
    if errors:
        raise ProjectError(f"invalid {profile} QC provenance:\n- " + "\n- ".join(errors))
    return {
        "report": report,
        "path": selected_path,
        "sha256": report_digest,
        "passed": passed,
        "render_provenance": provenance,
    }


def validate_render_bundle_provenance(
    project_dir: Path | str,
    revision: str,
    profile: str,
    *,
    require_qc_passed: bool = False,
) -> dict[str, Any]:
    """Validate one canonical output, render lock, and QC report as a bundle."""

    root = _project_root(project_dir)
    output = root / "revisions" / revision / (
        "preview.mp4" if profile == "preview" else "master.mp4"
    )
    lock_path = root / "renders" / revision / profile / "render-lock.json"
    qc_path = root / "renders" / revision / profile / "qc.json"
    missing = [path for path in (output, lock_path, qc_path) if not path.is_file()]
    if missing:
        raise ProjectError(
            f"incomplete {profile} render bundle; missing: "
            + ", ".join(str(path) for path in missing)
        )
    provenance = validate_render_lock_provenance(
        root,
        revision,
        profile,
        render_path=output,
        render_lock_path=lock_path,
    )
    qc = validate_qc_report_provenance(
        root,
        revision,
        profile,
        qc_path=qc_path,
        render_provenance=provenance,
        require_passed=require_qc_passed,
    )
    return {
        "profile": profile,
        "output_path": output.resolve(),
        "output_sha256": provenance["render_sha256"],
        "render_lock_path": lock_path.resolve(),
        "render_lock_sha256": provenance["sha256"],
        "qc_path": qc_path.resolve(),
        "qc_sha256": qc["sha256"],
        "qc": qc["report"],
        "render_provenance": provenance,
    }


def _editorial_review_path(root: Path, revision: str) -> Path:
    return root / "renders" / revision / "master" / "editorial-review.json"


def validate_editorial_review_provenance(
    project_dir: Path | str,
    revision: str,
    *,
    review_path: Path | str | None = None,
) -> dict[str, Any]:
    """Validate an editorial review against the exact current master bundle."""

    root = _project_root(project_dir)
    expected_path = _editorial_review_path(root, revision)
    selected_path = Path(review_path or expected_path).expanduser().resolve()
    errors: list[str] = []
    if selected_path != expected_path.resolve():
        errors.append("editorial review path is not the canonical master path")
    if not selected_path.is_file():
        errors.append(f"editorial review is missing: {selected_path}")
    if errors:
        raise ProjectError("invalid editorial review provenance:\n- " + "\n- ".join(errors))
    try:
        review = validate_editorial_review(load_json(selected_path))
        review_digest = sha256_file(selected_path)
        bundle = validate_render_bundle_provenance(
            root, revision, "master", require_qc_passed=True
        )
        provenance = bundle["render_provenance"]
        _, brief_digest, brief_path = load_revision_brief(root, revision)
    except (DataError, ValidationError, ProjectError) as exc:
        raise ProjectError(f"invalid editorial review provenance: {exc}") from exc

    timeline_path = root / "revisions" / revision / "timeline.json"
    expected_values = {
        "revision": revision,
        "profile": "master",
        "master_path": bundle["output_path"].relative_to(root).as_posix(),
        "master_sha256": bundle["output_sha256"],
        "render_lock_path": bundle["render_lock_path"].relative_to(root).as_posix(),
        "render_lock_sha256": bundle["render_lock_sha256"],
        "qc_path": bundle["qc_path"].relative_to(root).as_posix(),
        "qc_sha256": bundle["qc_sha256"],
        "brief_path": brief_path.relative_to(root).as_posix(),
        "brief_sha256": brief_digest,
        "timeline_path": timeline_path.relative_to(root).as_posix(),
        "timeline_sha256": provenance["timeline_sha256"],
        "input_manifest_path": "inputs.json",
        "input_manifest_sha256": provenance["input_manifest_sha256"],
        "toolchain_lock_path": "toolchain-lock.json",
        "toolchain_lock_sha256": provenance["toolchain_lock_sha256"],
        "source_sha256": provenance["source_sha256"],
    }
    for field, expected in expected_values.items():
        if review.get(field) != expected:
            errors.append(f"{field} does not match the current master bundle")
    if errors:
        raise ProjectError("invalid editorial review provenance:\n- " + "\n- ".join(errors))
    return {
        "review": review,
        "path": selected_path,
        "sha256": review_digest,
        "bundle": bundle,
    }


def _read_qc(
    path: Path,
    expected_revision: str,
    preview_digest: str,
    expected_timeline_sha256: str,
    expected_render_lock_sha256: str,
    expected_brief_sha256: str,
) -> dict[str, Any]:
    try:
        report = load_json(path)
    except DataError as exc:
        raise ProjectError(str(exc)) from exc
    if report.get("schema_version") != SCHEMA_VERSION:
        raise ProjectError("preview QC report has an unsupported schema version")
    if report.get("revision") != expected_revision or report.get("profile") != "preview":
        raise ProjectError("preview QC report does not identify the current preview revision")
    if report.get("render_sha256") != preview_digest:
        raise ProjectError("preview QC report does not describe the current preview")
    if report.get("timeline_sha256") != expected_timeline_sha256:
        raise ProjectError("preview QC report does not bind the current timeline")
    if report.get("render_lock_sha256") != expected_render_lock_sha256:
        raise ProjectError("preview QC report does not bind the current render lock")
    if report.get("brief_sha256") != expected_brief_sha256:
        raise ProjectError("preview QC report does not bind the revision brief")
    if report.get("passed") is not True:
        raise ProjectError(
            "rough-cut approval requires preview QC with zero technical blockers"
        )
    return report


def _validate_current_narrative_provenance(
    root: Path, revision_manifest: Mapping[str, Any]
) -> dict[str, Any]:
    """Require the narrative to bind the revision's exact complete index."""

    revision = revision_manifest["revision"]
    descriptor = revision_manifest["artifacts"].get("narrative")
    if descriptor is None:
        raise ProjectError(f"revision {revision} has no narrative artifact")
    path = root / "revisions" / revision / descriptor["path"]
    if not path.is_file():
        raise ProjectError(f"narrative artifact is missing: {path}")
    try:
        if sha256_file(path) != descriptor["sha256"]:
            raise ProjectError("narrative does not match revision.json")
        inputs_manifest = load_inputs_manifest(root)
        inputs = {item["input_id"]: item for item in inputs_manifest["inputs"]}
        _, analysis_digest, candidates = _load_current_analysis_index(
            root, revision_manifest, inputs_manifest=inputs_manifest
        )
        brief, _, _ = load_revision_brief(
            root, revision, revision_manifest=revision_manifest
        )
        return validate_narrative(
            load_json(path),
            expected_revision=revision,
            known_inputs=inputs,
            target_duration_us=brief["deliverable"]["target_duration_us"],
            expected_analysis_index_sha256=analysis_digest,
            analysis_candidates=candidates,
        )
    except (DataError, ValidationError) as exc:
        raise ProjectError(str(exc)) from exc


def approval_status(
    project_dir: Path | str,
    revision: str,
    gate: str,
) -> dict[str, Any]:
    """Return whether the latest decision is approved and content-current."""

    if gate not in APPROVAL_GATES:
        raise ProjectError(f"unknown approval gate: {gate}")
    root = _project_root(project_dir)
    revision_manifest = load_revision(root, revision)
    records = load_approvals(root, revision)
    record = _latest_gate_record(records, gate)
    if record is None:
        return {
            "gate": gate,
            "approved": False,
            "reason": "no decision",
            "record": None,
        }
    if record["decision"] != "approved":
        return {
            "gate": gate,
            "approved": False,
            "reason": record["decision"],
            "record": record,
        }
    try:
        _, brief_digest, _ = load_revision_brief(
            root, revision, revision_manifest=revision_manifest
        )
    except ProjectError as exc:
        return {
            "gate": gate,
            "approved": False,
            "reason": f"stale brief provenance: {exc}",
            "record": record,
        }
    recorded_brief_digest = record.get("brief_sha256")
    if recorded_brief_digest is None and revision_manifest.get("brief") is not None:
        return {
            "gate": gate,
            "approved": False,
            "reason": "approval does not bind the revision brief",
            "record": record,
        }
    if recorded_brief_digest is not None and recorded_brief_digest != brief_digest:
        return {
            "gate": gate,
            "approved": False,
            "reason": "stale brief hash",
            "record": record,
        }
    artifact_type, default_paths = _gate_artifacts(root, revision, gate)
    stored_paths = record.get("artifact_paths", {})
    paths = {
        name: _path_from_record(root, stored_paths[name])
        if name in stored_paths
        else path
        for name, path in default_paths.items()
    }
    try:
        current_hashes = _hash_gate_paths(paths)
    except ProjectError as exc:
        return {"gate": gate, "approved": False, "reason": str(exc), "record": record}
    if current_hashes != record["artifact_hashes"]:
        return {
            "gate": gate,
            "approved": False,
            "reason": "stale artifact hash",
            "record": record,
        }
    if record["artifact_type"] != artifact_type:
        return {
            "gate": gate,
            "approved": False,
            "reason": "artifact type mismatch",
            "record": record,
        }
    if (
        record["artifact_sha256"]
        != current_hashes[gate if gate != "rough_cut" else "preview"]
    ):
        return {
            "gate": gate,
            "approved": False,
            "reason": "stale primary hash",
            "record": record,
        }
    if gate == "narrative":
        try:
            _validate_current_narrative_provenance(root, revision_manifest)
        except ProjectError as exc:
            return {
                "gate": gate,
                "approved": False,
                "reason": f"stale analysis provenance: {exc}",
                "record": record,
            }
    elif gate in {"storyboard", "rough_cut"}:
        narrative_status = approval_status(root, revision, "narrative")
        if not narrative_status["approved"]:
            return {
                "gate": gate,
                "approved": False,
                "reason": f"narrative approval is not current: {narrative_status['reason']}",
                "record": record,
            }
        if gate == "rough_cut":
            storyboard_status = approval_status(root, revision, "storyboard")
            if not storyboard_status["approved"]:
                return {
                    "gate": gate,
                    "approved": False,
                    "reason": (
                        "storyboard approval is not current: "
                        f"{storyboard_status['reason']}"
                    ),
                    "record": record,
                }
    if gate == "rough_cut":
        try:
            provenance = validate_render_lock_provenance(
                root,
                revision,
                "preview",
                render_path=paths["preview"],
                timeline_path=paths["timeline"],
                render_lock_path=paths["render_lock"],
            )
            _read_qc(
                paths["qc_report"],
                revision,
                current_hashes["preview"],
                provenance["timeline_sha256"],
                provenance["sha256"],
                brief_digest,
            )
        except ProjectError as exc:
            return {
                "gate": gate,
                "approved": False,
                "reason": str(exc),
                "record": record,
            }
    return {"gate": gate, "approved": True, "reason": None, "record": record}


def require_approval(
    project_dir: Path | str, revision: str, gate: str
) -> dict[str, Any]:
    """Return a current approval or raise ``ProjectError``."""

    status = approval_status(project_dir, revision, gate)
    if not status["approved"]:
        raise ProjectError(f"{gate} approval is not current: {status['reason']}")
    return status["record"]


def approve_gate(
    project_dir: Path | str,
    revision: str,
    gate: str,
    *,
    actor: str,
    note: str = "",
    artifact_path: Path | str | None = None,
    qc_report_path: Path | str | None = None,
    recorded_at: str | None = None,
) -> dict[str, Any]:
    """Append an approval bound to the current artifact content."""

    if gate not in APPROVAL_GATES:
        raise ProjectError(f"unknown approval gate: {gate}")
    if not actor.strip():
        raise ProjectError("approval actor must not be empty")
    root = _project_root(project_dir)
    revision_manifest = load_revision(root, revision)
    _, brief_digest, _ = load_revision_brief(
        root, revision, revision_manifest=revision_manifest
    )
    if gate == "storyboard":
        require_approval(root, revision, "narrative")
    elif gate == "rough_cut":
        require_approval(root, revision, "narrative")
        require_approval(root, revision, "storyboard")
    artifact_type, paths = _gate_artifacts(
        root,
        revision,
        gate,
        artifact_path=artifact_path,
        qc_report_path=qc_report_path,
    )
    hashes = _hash_gate_paths(paths)
    primary_name = gate if gate != "rough_cut" else "preview"
    if gate in {"narrative", "storyboard"}:
        descriptor = revision_manifest["artifacts"].get(gate)
        if descriptor is None or descriptor["sha256"] != hashes[gate]:
            raise ProjectError(f"{gate} does not match revision.json")
        if gate == "narrative":
            _validate_current_narrative_provenance(root, revision_manifest)
    else:
        provenance = validate_render_lock_provenance(
            root,
            revision,
            "preview",
            render_path=paths["preview"],
            timeline_path=paths["timeline"],
            render_lock_path=paths["render_lock"],
        )
        _read_qc(
            paths["qc_report"],
            revision,
            hashes["preview"],
            provenance["timeline_sha256"],
            provenance["sha256"],
            brief_digest,
        )
    records = load_approvals(root, revision)
    current = approval_status(root, revision, gate)
    if current["approved"]:
        return current["record"]
    record = validate_approval(
        {
            "schema_version": SCHEMA_VERSION,
            "approval_id": _next_approval_id(records),
            "revision": revision,
            "gate": gate,
            "decision": "approved",
            "actor": actor.strip(),
            "recorded_at": recorded_at or utc_now(),
            "artifact_type": artifact_type,
            "artifact_sha256": hashes[primary_name],
            "brief_sha256": brief_digest,
            "artifact_hashes": hashes,
            "artifact_paths": {
                name: _reference_for_record(root, path) for name, path in paths.items()
            },
            "note": note.strip(),
        }
    )
    append_jsonl(root / "revisions" / revision / "approvals.jsonl", record)
    if gate == "rough_cut" and revision_manifest["status"] != "locked":
        revision_manifest["status"] = "locked"
        write_json(
            root / "revisions" / revision / "revision.json",
            validate_revision(revision_manifest),
        )
    return record


def invalidate_gate(
    project_dir: Path | str,
    revision: str,
    gate: str,
    *,
    actor: str,
    note: str,
    cascade: bool = True,
    recorded_at: str | None = None,
) -> list[dict[str, Any]]:
    """Append invalidations for a gate and its currently approved dependants."""

    if gate not in APPROVAL_GATES:
        raise ProjectError(f"unknown approval gate: {gate}")
    if not actor.strip() or not note.strip():
        raise ProjectError("invalidation requires a non-empty actor and note")
    root = _project_root(project_dir)
    records = load_approvals(root, revision)
    targets = DOWNSTREAM_GATES[gate] if cascade else (gate,)
    # Snapshot before appending the first record: downstream approval status now
    # deliberately depends on upstream provenance and would otherwise turn stale
    # mid-cascade before receiving its own append-only invalidation.
    current_statuses = {
        target: approval_status(root, revision, target) for target in targets
    }
    appended: list[dict[str, Any]] = []
    for target in targets:
        current = current_statuses[target]
        if not current["approved"]:
            if target == gate and current["record"] is None:
                raise ProjectError(f"cannot invalidate {gate}: no approval exists")
            continue
        approved = current["record"]
        record = validate_approval(
            {
                **approved,
                "approval_id": _next_approval_id([*records, *appended]),
                "decision": "invalidated",
                "actor": actor.strip(),
                "recorded_at": recorded_at or utc_now(),
                "note": note.strip(),
            }
        )
        append_jsonl(root / "revisions" / revision / "approvals.jsonl", record)
        appended.append(record)
    return appended


def master_eligibility(project_dir: Path | str, revision: str) -> dict[str, Any]:
    """Check all content and approval conditions required for a master render."""

    root = _project_root(project_dir)
    manifest = load_revision(root, revision)
    errors = _artifact_errors(root, manifest)
    brief_digest: str | None = None
    try:
        _, brief_digest, _ = load_revision_brief(
            root, revision, revision_manifest=manifest
        )
    except ProjectError as exc:
        errors.append(str(exc))
    gates: dict[str, Any] = {}
    for gate in APPROVAL_GATES:
        status = approval_status(root, revision, gate)
        gates[gate] = status
        if not status["approved"]:
            errors.append(f"{gate}: {status['reason']}")
    if manifest["status"] != "locked":
        errors.append("revision is not locked by rough-cut approval")
    try:
        load_inputs_manifest(root, verify_files=True)
    except ProjectError as exc:
        errors.append(str(exc))
    return {
        "eligible": not errors,
        "revision": revision,
        "brief_sha256": brief_digest,
        "gates": gates,
        "errors": errors,
    }


def require_master_eligible(project_dir: Path | str, revision: str) -> dict[str, Any]:
    """Raise unless the revision can legally produce a master render."""

    report = master_eligibility(project_dir, revision)
    if not report["eligible"]:
        raise ProjectError("master is not eligible: " + "; ".join(report["errors"]))
    return report


def record_editorial_review(
    project_dir: Path | str,
    revision: str,
    *,
    actor: str,
    decision: str,
    findings: Sequence[Mapping[str, Any]] | None = None,
    recorded_at: str | None = None,
) -> dict[str, Any]:
    """Record one immutable human review bound to the current master bundle."""

    root = _project_root(project_dir)
    path = _editorial_review_path(root, revision)
    if path.exists():
        raise ProjectError(
            "editorial review already exists; create a new revision instead of "
            "overwriting delivery evidence"
        )
    require_master_eligible(root, revision)
    bundle = validate_render_bundle_provenance(
        root, revision, "master", require_qc_passed=True
    )
    provenance = bundle["render_provenance"]
    _, brief_digest, brief_path = load_revision_brief(root, revision)
    timeline_path = root / "revisions" / revision / "timeline.json"
    review = validate_editorial_review(
        {
            "schema_version": SCHEMA_VERSION,
            "revision": revision,
            "profile": "master",
            "actor": actor,
            "recorded_at": recorded_at or utc_now(),
            "decision": decision,
            "master_path": bundle["output_path"].relative_to(root).as_posix(),
            "master_sha256": bundle["output_sha256"],
            "render_lock_path": bundle["render_lock_path"]
            .relative_to(root)
            .as_posix(),
            "render_lock_sha256": bundle["render_lock_sha256"],
            "qc_path": bundle["qc_path"].relative_to(root).as_posix(),
            "qc_sha256": bundle["qc_sha256"],
            "brief_path": brief_path.relative_to(root).as_posix(),
            "brief_sha256": brief_digest,
            "timeline_path": timeline_path.relative_to(root).as_posix(),
            "timeline_sha256": provenance["timeline_sha256"],
            "input_manifest_path": "inputs.json",
            "input_manifest_sha256": provenance["input_manifest_sha256"],
            "toolchain_lock_path": "toolchain-lock.json",
            "toolchain_lock_sha256": provenance["toolchain_lock_sha256"],
            "source_sha256": provenance["source_sha256"],
            "findings": list(findings or []),
        }
    )
    try:
        write_json(path, review)
    except (DataError, OSError) as exc:
        raise ProjectError(f"cannot write editorial review {path}: {exc}") from exc
    # Re-read and re-hash the persisted bytes so the returned record is proven,
    # not merely the in-memory value supplied to the writer.
    return validate_editorial_review_provenance(root, revision)["review"]


def delivery_readiness(
    project_dir: Path | str, revision: str | None = None
) -> dict[str, Any]:
    """Return whether a revision has current technical and human delivery evidence."""

    root = _project_root(project_dir)
    selected = revision
    errors: list[str] = []
    eligibility: dict[str, Any] | None = None
    validated: dict[str, Any] | None = None
    if selected is None:
        try:
            selected = load_project(root)["current_revision"]
        except ProjectError as exc:
            return {
                "ready": False,
                "revision": None,
                "decision": None,
                "master_eligible": False,
                "errors": [str(exc)],
            }
    try:
        eligibility = master_eligibility(root, selected)
        if not eligibility["eligible"]:
            errors.extend(
                f"master eligibility: {error}" for error in eligibility["errors"]
            )
    except ProjectError as exc:
        errors.append(str(exc))
    try:
        validated = validate_editorial_review_provenance(root, selected)
    except ProjectError as exc:
        errors.append(str(exc))

    decision = validated["review"]["decision"] if validated is not None else None
    if decision == "changes_requested":
        errors.append("editorial review requests changes")
    result: dict[str, Any] = {
        "ready": not errors and decision == "approved",
        "revision": selected,
        "decision": decision,
        "master_eligible": bool(eligibility and eligibility["eligible"]),
        "errors": errors,
    }
    if validated is not None:
        bundle = validated["bundle"]
        review = validated["review"]
        result.update(
            {
                "master_path": bundle["output_path"].relative_to(root).as_posix(),
                "master_sha256": bundle["output_sha256"],
                "render_lock_path": bundle["render_lock_path"]
                .relative_to(root)
                .as_posix(),
                "render_lock_sha256": bundle["render_lock_sha256"],
                "qc_path": bundle["qc_path"].relative_to(root).as_posix(),
                "qc_sha256": bundle["qc_sha256"],
                "editorial_review_path": validated["path"]
                .relative_to(root)
                .as_posix(),
                "editorial_review_sha256": validated["sha256"],
                "brief_path": review["brief_path"],
                "brief_sha256": review["brief_sha256"],
                "timeline_path": review["timeline_path"],
                "timeline_sha256": review["timeline_sha256"],
                "input_manifest_path": review["input_manifest_path"],
                "input_manifest_sha256": review["input_manifest_sha256"],
                "toolchain_lock_path": review["toolchain_lock_path"],
                "toolchain_lock_sha256": review["toolchain_lock_sha256"],
                "source_sha256": review["source_sha256"],
            }
        )
    return result


def require_delivery_ready(
    project_dir: Path | str, revision: str | None = None
) -> dict[str, Any]:
    """Return delivery metadata or reject an incomplete/stale delivery bundle."""

    report = delivery_readiness(project_dir, revision)
    if not report["ready"]:
        raise ProjectError("delivery is not ready: " + "; ".join(report["errors"]))
    return report


def compute_cache_key(
    stage: str,
    *,
    schema_version: str,
    config: Mapping[str, Any],
    upstream_hashes: Mapping[str, str] | Sequence[str],
    implementation_hashes: Mapping[str, str] | None = None,
    tool_hashes: Mapping[str, str] | None = None,
) -> str:
    """Compute a path-independent cache key from all result-affecting state."""

    if not stage.strip() or not schema_version.strip():
        raise ProjectError("cache stage and schema_version must not be empty")
    payload = {
        "stage": stage.strip(),
        "schema_version": schema_version.strip(),
        "config": dict(config),
        "upstream_hashes": dict(upstream_hashes)
        if isinstance(upstream_hashes, Mapping)
        else list(upstream_hashes),
        "implementation_hashes": dict(implementation_hashes or {}),
        "tool_hashes": dict(tool_hashes or {}),
    }
    return sha256_bytes(canonical_json_bytes(payload))


cache_key = compute_cache_key


def verify_project(project_dir: Path | str) -> dict[str, Any]:
    """Verify manifests, source references, revision hashes, and timelines."""

    root = _project_root(project_dir)
    errors: list[str] = []
    try:
        project = load_project(root)
        _load_validated(root / "brief.json", validate_brief)
        inputs_manifest = load_inputs_manifest(root, verify_files=True)
        _load_validated(root / "toolchain-lock.json", validate_toolchain_lock)
    except ProjectError as exc:
        return {"valid": False, "project": str(root), "errors": [str(exc)]}
    inputs = {item["input_id"]: item for item in inputs_manifest["inputs"]}
    revision_ids = sorted(
        path.name
        for path in (root / "revisions").iterdir()
        if path.is_dir() and re.fullmatch(r"r[0-9]{4,}", path.name)
    )
    if project["current_revision"] not in revision_ids:
        errors.append("current_revision does not exist")
    previous_ids: set[str] = set()
    for revision_id in revision_ids:
        try:
            revision = load_revision(root, revision_id)
            brief, brief_digest, _ = load_revision_brief(
                root, revision_id, revision_manifest=revision
            )
            if revision["revision"] != revision_id:
                errors.append(f"{revision_id}/revision.json names a different revision")
            parent = revision["parent_revision"]
            if parent is not None and parent not in previous_ids:
                errors.append(
                    f"{revision_id} parent must be an earlier existing revision"
                )
            errors.extend(_artifact_errors(root, revision))
            analysis_digest: str | None = None
            analysis_candidates: dict[tuple[str, str], dict[str, int]] | None = None
            narrative: dict[str, Any] | None = None
            storyboard: dict[str, Any] | None = None
            timeline: dict[str, Any] | None = None
            analysis_descriptor = revision["artifacts"].get("analysis_index")
            narrative_descriptor = revision["artifacts"].get("narrative")
            if analysis_descriptor is not None or narrative_descriptor is not None:
                _, analysis_digest, analysis_candidates = _load_current_analysis_index(
                    root, revision, inputs_manifest=inputs_manifest
                )
            if narrative_descriptor is not None:
                narrative = load_json(
                    root / "revisions" / revision_id / narrative_descriptor["path"]
                )
                validate_narrative(
                    narrative,
                    expected_revision=revision_id,
                    known_inputs=inputs,
                    target_duration_us=brief["deliverable"]["target_duration_us"],
                    expected_analysis_index_sha256=analysis_digest,
                    analysis_candidates=analysis_candidates,
                )
            storyboard_descriptor = revision["artifacts"].get("storyboard")
            if storyboard_descriptor is not None:
                storyboard_artifact = load_json(
                    root / "revisions" / revision_id / storyboard_descriptor["path"]
                )
                storyboard_revision = storyboard_artifact.pop("revision", None)
                if storyboard_revision != revision_id:
                    raise ProjectError(
                        f"{revision_id} storyboard does not own its revision"
                    )
                storyboard = validate_storyboard(
                    storyboard_artifact,
                    strict_timeline=True,
                    output_fps=str(brief["deliverable"]["fps"]),
                )
                if (
                    storyboard["target_duration_us"]
                    != brief["deliverable"]["target_duration_us"]
                ):
                    raise ProjectError(
                        f"{revision_id} storyboard target duration differs from brief"
                    )
                _validate_storyboard_sources(storyboard, inputs)
            timeline_descriptor = revision["artifacts"].get("timeline")
            if timeline_descriptor is not None:
                timeline = load_json(
                    root / "revisions" / revision_id / timeline_descriptor["path"]
                )
                timeline = validate_timeline(
                    timeline,
                    expected_revision=revision_id,
                    known_inputs=inputs,
                    max_duration_us=brief["deliverable"]["max_duration_us"],
                    output_fps=str(brief["deliverable"]["fps"]),
                )
            if narrative is not None and storyboard is not None:
                _validate_storyboard_against_narrative(storyboard, narrative)
            if storyboard is not None and timeline is not None:
                _validate_timeline_against_storyboard(timeline, storyboard)
            approvals = load_approvals(root, revision_id)
            if revision.get("brief") is not None:
                for record in approvals:
                    if record.get("brief_sha256") != brief_digest:
                        raise ProjectError(
                            f"{revision_id} approval {record['approval_id']} does not "
                            "bind the revision brief"
                        )
            for profile in ("preview", "master"):
                output_path = root / "revisions" / revision_id / (
                    "preview.mp4" if profile == "preview" else "master.mp4"
                )
                render_dir = root / "renders" / revision_id / profile
                bundle_paths = (
                    output_path,
                    render_dir / "render-lock.json",
                    render_dir / "qc.json",
                )
                if any(path.exists() for path in bundle_paths):
                    validate_render_bundle_provenance(root, revision_id, profile)
            review_path = _editorial_review_path(root, revision_id)
            if review_path.exists():
                validate_editorial_review_provenance(root, revision_id)
        except (
            ProjectError,
            DataError,
            ValidationError,
            StoryboardValidationError,
        ) as exc:
            errors.append(str(exc))
        previous_ids.add(revision_id)
    return {"valid": not errors, "project": str(root), "errors": errors}


def project_status(
    project_dir: Path | str, revision: str | None = None
) -> dict[str, Any]:
    """Return a compact machine-readable lifecycle status."""

    root = _project_root(project_dir)
    project = load_project(root)
    selected = revision or project["current_revision"]
    manifest = load_revision(root, selected)
    _, brief_digest, brief_path = load_revision_brief(
        root, selected, revision_manifest=manifest
    )
    gates = {gate: approval_status(root, selected, gate) for gate in APPROVAL_GATES}
    return {
        "project_id": project["project_id"],
        "current_revision": project["current_revision"],
        "revision": selected,
        "status": manifest["status"],
        "brief": {
            "path": brief_path.relative_to(root).as_posix(),
            "sha256": brief_digest,
        },
        "artifacts": manifest["artifacts"],
        "approvals": {
            gate: {"approved": value["approved"], "reason": value["reason"]}
            for gate, value in gates.items()
        },
        "master_eligible": master_eligibility(root, selected)["eligible"],
        "delivery_ready": delivery_readiness(root, selected)["ready"],
    }


def _read_optional_json(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    try:
        return load_json(path)
    except DataError as exc:
        raise ProjectError(str(exc)) from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    initialize = subparsers.add_parser(
        "init", help="initialize project manifests and r0001"
    )
    initialize.add_argument("project", type=Path)
    initialize.add_argument(
        "--brief", type=Path, required=True, help="complete creative brief JSON"
    )
    initialize.add_argument("--toolchain-lock", type=Path)
    initialize.add_argument("--project-id")
    initialize.add_argument("--skill-version", default="0.1.0")

    add_input = subparsers.add_parser(
        "add-input", help="register and hash a media reference"
    )
    add_input.add_argument("project", type=Path)
    add_input.add_argument("source", type=Path)
    add_input.add_argument("--kind", choices=("video", "audio"), required=True)
    add_input.add_argument("--input-id")
    add_input.add_argument("--audio-role", choices=sorted(AUDIO_ROLES))
    add_input.add_argument(
        "--source-audio",
        choices=sorted(SOURCE_AUDIO_POLICIES),
        help="required for video: mute, candidate, or required",
    )
    add_input.add_argument("--probe-json", type=Path)
    add_input.add_argument("--ffprobe", default="ffprobe")

    revise = subparsers.add_parser(
        "new-revision", help="create a child creative revision"
    )
    revise.add_argument("project", type=Path)
    revise.add_argument("--change-request", required=True)
    revise.add_argument("--parent")
    revise.add_argument("--no-carry-forward", action="store_true")
    revise.add_argument(
        "--brief",
        type=Path,
        help="complete replacement brief owned by the child revision",
    )

    put = subparsers.add_parser("put-artifact", help="validate and store revision JSON")
    put.add_argument("project", type=Path)
    put.add_argument("--revision", required=True)
    put.add_argument("--artifact-type", required=True)
    put.add_argument("--file", type=Path, required=True)

    approve = subparsers.add_parser("approve", help="append a content-bound approval")
    approve.add_argument("project", type=Path)
    approve.add_argument("--revision", required=True)
    approve.add_argument("--gate", choices=APPROVAL_GATES, required=True)
    approve.add_argument("--actor", required=True)
    approve.add_argument("--note", default="")
    approve.add_argument("--artifact", type=Path)
    approve.add_argument("--qc-report", type=Path)

    invalidate = subparsers.add_parser(
        "invalidate", help="invalidate a gate and dependants"
    )
    invalidate.add_argument("project", type=Path)
    invalidate.add_argument("--revision", required=True)
    invalidate.add_argument("--gate", choices=APPROVAL_GATES, required=True)
    invalidate.add_argument("--actor", required=True)
    invalidate.add_argument("--note", required=True)
    invalidate.add_argument("--no-cascade", action="store_true")

    status = subparsers.add_parser("status", help="show lifecycle status")
    status.add_argument("project", type=Path)
    status.add_argument("--revision")

    review = subparsers.add_parser(
        "editorial-review",
        aliases=["review-master"],
        help="record immutable human review of the current master bundle",
    )
    review.add_argument("project", type=Path)
    review.add_argument("--revision", required=True)
    review.add_argument("--actor", required=True)
    review.add_argument(
        "--decision",
        choices=("approved", "changes_requested"),
        required=True,
    )
    review.add_argument(
        "--findings",
        type=Path,
        help="JSON object with a findings array of time_us, severity, and note",
    )

    delivery = subparsers.add_parser(
        "delivery-ready", help="check master QC and editorial delivery evidence"
    )
    delivery.add_argument("project", type=Path)
    delivery.add_argument("--revision")

    verify = subparsers.add_parser(
        "verify", help="verify all project references and hashes"
    )
    verify.add_argument("project", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "init":
            brief = _read_optional_json(args.brief)
            toolchain = _read_optional_json(args.toolchain_lock)
            result = initialize_project(
                args.project,
                brief or {},
                toolchain_lock=toolchain,
                project_id=args.project_id,
                skill_version=args.skill_version,
            )
        elif args.command == "add-input":
            result = register_input(
                args.project,
                args.source,
                kind=args.kind,
                input_id=args.input_id,
                audio_role=args.audio_role,
                source_audio=args.source_audio,
                probe=_read_optional_json(args.probe_json),
                ffprobe=args.ffprobe,
            )
        elif args.command == "new-revision":
            brief = _read_optional_json(args.brief)
            result = new_revision(
                args.project,
                args.change_request,
                parent_revision=args.parent,
                carry_forward=not args.no_carry_forward,
                brief=brief,
            )
        elif args.command == "put-artifact":
            result = put_artifact(
                args.project, args.revision, args.artifact_type, args.file
            )
        elif args.command == "approve":
            result = approve_gate(
                args.project,
                args.revision,
                args.gate,
                actor=args.actor,
                note=args.note,
                artifact_path=args.artifact,
                qc_report_path=args.qc_report,
            )
        elif args.command == "invalidate":
            result = invalidate_gate(
                args.project,
                args.revision,
                args.gate,
                actor=args.actor,
                note=args.note,
                cascade=not args.no_cascade,
            )
        elif args.command == "status":
            result = project_status(args.project, args.revision)
        elif args.command in {"editorial-review", "review-master"}:
            findings_payload = _read_optional_json(args.findings)
            findings = (
                findings_payload.get("findings", [])
                if findings_payload is not None
                else []
            )
            if not isinstance(findings, list):
                raise ProjectError("findings JSON must contain a findings array")
            result = record_editorial_review(
                args.project,
                args.revision,
                actor=args.actor,
                decision=args.decision,
                findings=findings,
            )
        elif args.command == "delivery-ready":
            result = delivery_readiness(args.project, args.revision)
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0 if result["ready"] else 3
        else:  # verify
            result = verify_project(args.project)
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0 if result["valid"] else 3
    except (ProjectError, ValidationError, DataError, OSError) as exc:
        print(f"project command failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


__all__ = [
    "ProjectError",
    "approval_status",
    "approve_gate",
    "build_parser",
    "cache_key",
    "compute_cache_key",
    "default_toolchain_lock",
    "delivery_readiness",
    "initialize_project",
    "input_index",
    "invalidate_gate",
    "load_approvals",
    "load_inputs",
    "load_inputs_manifest",
    "load_project",
    "load_revision",
    "load_revision_brief",
    "main",
    "master_eligibility",
    "new_revision",
    "project_status",
    "put_artifact",
    "record_editorial_review",
    "register_input",
    "require_approval",
    "require_delivery_ready",
    "require_master_eligible",
    "resolve_input_path",
    "revision_dir",
    "validate_editorial_review_provenance",
    "validate_qc_report_provenance",
    "validate_render_bundle_provenance",
    "validate_render_lock_provenance",
    "verify_project",
]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
