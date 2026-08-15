"""Versioned, dependency-free data contracts for reproducible edit projects."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any


SCHEMA_VERSION = "1.0"
MAX_DURATION_US = 90_000_000
MAX_SOURCE_DURATION_US = 30 * 60 * 1_000_000
AUDIO_ROLES = frozenset({"music", "voiceover", "ambience", "sfx"})
SOURCE_AUDIO_POLICIES = frozenset({"mute", "candidate", "required"})
TRACK_KINDS = frozenset({"video", *AUDIO_ROLES})
APPROVAL_GATES = ("narrative", "storyboard", "rough_cut")
APPROVAL_DECISIONS = frozenset({"approved", "changes_requested", "invalidated"})
EDITORIAL_REVIEW_DECISIONS = frozenset({"approved", "changes_requested"})
EDITORIAL_FINDING_SEVERITIES = frozenset({"blocker", "warning", "observation"})
REVISION_STATUSES = frozenset({"draft", "locked"})
MEDIA_KINDS = frozenset({"video", "audio"})
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
REVISION_RE = re.compile(r"^r[0-9]{4,}$")
FPS_RE = re.compile(r"^[1-9][0-9]*(?:/[1-9][0-9]*)?$")
MIN_PLAYBACK_SPEED = (1, 4)
MAX_PLAYBACK_SPEED = (8, 1)


class ValidationError(ValueError):
    """Raised with every useful validation error found in an artifact."""

    def __init__(self, artifact: str, errors: Sequence[str]):
        self.artifact = artifact
        self.errors = list(errors)
        super().__init__(f"invalid {artifact}:\n- " + "\n- ".join(self.errors))


# Serializable schema summaries are intentionally kept small. Runtime validation
# below is authoritative and avoids a jsonschema dependency.
PROJECT_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Codex Video Editor Project",
    "type": "object",
    "required": [
        "schema_version",
        "project_id",
        "created_at",
        "skill_version",
        "current_revision",
        "paths",
    ],
    "properties": {"schema_version": {"const": SCHEMA_VERSION}},
}

BRIEF_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Codex Video Editor Brief",
    "type": "object",
    "required": ["schema_version", "idea", "deliverable"],
    "properties": {"schema_version": {"const": SCHEMA_VERSION}},
}

INPUTS_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Codex Video Editor Inputs",
    "type": "object",
    "required": ["schema_version", "inputs"],
    "properties": {"schema_version": {"const": SCHEMA_VERSION}},
}

TOOLCHAIN_LOCK_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Codex Video Editor Toolchain Lock",
    "type": "object",
    "required": ["schema_version", "skill_version", "platform", "python", "settings"],
    "properties": {"schema_version": {"const": SCHEMA_VERSION}},
}

REVISION_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Codex Video Editor Revision",
    "type": "object",
    "required": [
        "schema_version",
        "revision",
        "parent_revision",
        "created_at",
        "change_request",
        "status",
        "artifacts",
    ],
    "properties": {
        "schema_version": {"const": SCHEMA_VERSION},
        "brief": {
            "type": "object",
            "required": ["path", "sha256"],
        },
    },
}

APPROVAL_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Codex Video Editor Approval Record",
    "type": "object",
    "required": [
        "schema_version",
        "approval_id",
        "revision",
        "gate",
        "decision",
        "actor",
        "recorded_at",
        "artifact_type",
        "artifact_sha256",
        "artifact_hashes",
    ],
    "properties": {
        "schema_version": {"const": SCHEMA_VERSION},
        "gate": {"enum": list(APPROVAL_GATES)},
        "decision": {"enum": sorted(APPROVAL_DECISIONS)},
    },
}

EDITORIAL_REVIEW_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Codex Video Editor Master Editorial Review",
    "type": "object",
    "required": [
        "schema_version",
        "revision",
        "profile",
        "actor",
        "recorded_at",
        "decision",
        "master_path",
        "master_sha256",
        "render_lock_path",
        "render_lock_sha256",
        "qc_path",
        "qc_sha256",
        "brief_path",
        "brief_sha256",
        "timeline_path",
        "timeline_sha256",
        "input_manifest_path",
        "input_manifest_sha256",
        "toolchain_lock_path",
        "toolchain_lock_sha256",
        "source_sha256",
        "findings",
    ],
    "properties": {
        "schema_version": {"const": SCHEMA_VERSION},
        "profile": {"const": "master"},
        "decision": {"enum": sorted(EDITORIAL_REVIEW_DECISIONS)},
    },
    "additionalProperties": False,
}

TIMELINE_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Codex Video Editor Timeline",
    "type": "object",
    "required": ["schema_version", "time_unit", "revision", "tracks"],
    "properties": {
        "schema_version": {"const": SCHEMA_VERSION},
        "time_unit": {"const": "microseconds"},
        "tracks": {"type": "array", "minItems": 1},
    },
}

NARRATIVE_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Codex Video Editor Narrative Alternatives",
    "type": "object",
    "required": [
        "schema_version",
        "revision",
        "analysis_index_sha256",
        "selected_alternative_id",
        "alternatives",
    ],
    "properties": {
        "schema_version": {"const": SCHEMA_VERSION},
        "revision": {"type": "string"},
        "analysis_index_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "selected_alternative_id": {"type": "string", "minLength": 1},
        "alternatives": {"type": "array", "minItems": 2},
    },
}

ANALYSIS_INDEX_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Codex Video Editor Analysis Index",
    "type": "object",
    "required": [
        "schema_version",
        "source_count",
        "sources",
        "input_manifest_sha256",
        "semantic_annotations",
    ],
    "properties": {
        "schema_version": {"const": SCHEMA_VERSION},
        "source_count": {"type": "integer", "minimum": 1},
        "sources": {"type": "array", "minItems": 1},
        "input_manifest_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "semantic_annotations": {
            "type": "object",
            "required": [
                "schema_version",
                "status",
                "machine_analysis_sha256",
                "candidate_count",
                "annotations",
            ],
            "properties": {"status": {"const": "complete"}},
        },
    },
}

STORYBOARD_ARTIFACT_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Codex Video Editor Revision-owned Storyboard",
    "type": "object",
    "required": [
        "schema_version",
        "revision",
        "title",
        "summary",
        "target_duration_us",
        "beats",
        "cards",
    ],
    "properties": {
        "schema_version": {"const": SCHEMA_VERSION},
        "revision": {"type": "string"},
        "target_duration_us": {"type": "integer", "exclusiveMinimum": 0},
        "beats": {"type": "array", "minItems": 1},
        "cards": {"type": "array", "minItems": 1},
    },
    "not": {"required": ["approvals"]},
}


def _mapping(value: Any, field: str, errors: list[str]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        errors.append(f"{field} must be an object")
        return {}
    return dict(value)


def _list(value: Any, field: str, errors: list[str]) -> list[Any]:
    if not isinstance(value, list):
        errors.append(f"{field} must be an array")
        return []
    return value


def _string(
    value: Any,
    field: str,
    errors: list[str],
    *,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str):
        errors.append(f"{field} must be a string")
        return ""
    result = value.strip()
    if not result and not allow_empty:
        errors.append(f"{field} must not be empty")
    return result


def _integer(
    value: Any,
    field: str,
    errors: list[str],
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        errors.append(f"{field} must be an integer")
        return 0
    if minimum is not None and value < minimum:
        errors.append(f"{field} must be >= {minimum}")
    if maximum is not None and value > maximum:
        errors.append(f"{field} must be <= {maximum}")
    return value


def _number(value: Any, field: str, errors: list[str]) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        errors.append(f"{field} must be a finite number")
        return 0.0
    result = float(value)
    if not math.isfinite(result):
        errors.append(f"{field} must be a finite number")
        return 0.0
    return result


def _enum(
    value: Any, field: str, allowed: set[str] | frozenset[str], errors: list[str]
) -> str:
    result = _string(value, field, errors)
    if result and result not in allowed:
        errors.append(f"{field} must be one of: {', '.join(sorted(allowed))}")
    return result


def _identifier(value: Any, field: str, errors: list[str]) -> str:
    result = _string(value, field, errors)
    if result and not IDENTIFIER_RE.fullmatch(result):
        errors.append(f"{field} is not a valid identifier")
    return result


def _revision(value: Any, field: str, errors: list[str]) -> str:
    result = _string(value, field, errors)
    if result and not REVISION_RE.fullmatch(result):
        errors.append(f"{field} must look like r0001")
    return result


def normalize_sha256(value: Any, field: str = "sha256") -> str:
    """Normalize a digest and raise a focused validation error if malformed."""

    errors: list[str] = []
    result = _string(value, field, errors).lower().removeprefix("sha256:")
    if result and not SHA256_RE.fullmatch(result):
        errors.append(f"{field} must contain 64 hexadecimal characters")
    if errors:
        raise ValidationError("SHA-256 digest", errors)
    return result


def _sha256(value: Any, field: str, errors: list[str]) -> str:
    result = _string(value, field, errors).lower().removeprefix("sha256:")
    if result and not SHA256_RE.fullmatch(result):
        errors.append(f"{field} must contain 64 hexadecimal characters")
    return result


def _finish(name: str, errors: list[str], value: dict[str, Any]) -> dict[str, Any]:
    if errors:
        raise ValidationError(name, errors)
    return value


def normalize_playback_speed(
    value: Any,
    field: str = "speed",
) -> dict[str, int]:
    """Validate and normalize a positive, reduced v1 playback-speed ratio."""

    errors: list[str] = []
    speed = _mapping(value, field, errors)
    unknown = sorted(set(speed) - {"num", "den"})
    missing = sorted({"num", "den"} - set(speed))
    if unknown:
        errors.append(f"{field} has unknown fields: {', '.join(unknown)}")
    if missing:
        errors.append(f"{field} is missing fields: {', '.join(missing)}")
    numerator = _integer(speed.get("num"), f"{field}.num", errors, minimum=1)
    denominator = _integer(speed.get("den"), f"{field}.den", errors, minimum=1)
    if numerator > 0 and denominator > 0:
        if math.gcd(numerator, denominator) != 1:
            errors.append(f"{field} must be a reduced rational ratio")
        minimum_num, minimum_den = MIN_PLAYBACK_SPEED
        maximum_num, maximum_den = MAX_PLAYBACK_SPEED
        if numerator * minimum_den < minimum_num * denominator:
            errors.append(f"{field} must be at least 1/4")
        if numerator * maximum_den > maximum_num * denominator:
            errors.append(f"{field} must not exceed 8/1")
    return _finish(
        "playback speed",
        errors,
        {"num": numerator, "den": denominator},
    )


def output_frame_duration_us(fps: str) -> int:
    """Return one output-frame duration in microseconds, rounded upward."""

    if not isinstance(fps, str) or not FPS_RE.fullmatch(fps):
        raise ValueError("fps must be a positive integer or fraction")
    if "/" in fps:
        numerator_text, denominator_text = fps.split("/", 1)
    else:
        numerator_text, denominator_text = fps, "1"
    numerator = int(numerator_text)
    denominator = int(denominator_text)
    frame_numerator = 1_000_000 * denominator
    return (frame_numerator + numerator - 1) // numerator


def playback_duration_is_consistent(
    source_duration_us: int,
    output_duration_us: int,
    speed: Mapping[str, int],
    *,
    output_fps: str,
) -> bool:
    """Return whether a source/output duration pair agrees within one frame."""

    numerator = speed["num"]
    denominator = speed["den"]
    residual = abs(output_duration_us * numerator - source_duration_us * denominator)
    return residual <= output_frame_duration_us(output_fps) * numerator


def validate_project_manifest(data: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize ``project.json``."""

    result = copy.deepcopy(dict(data))
    errors: list[str] = []
    if result.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must equal {SCHEMA_VERSION!r}")
    _identifier(result.get("project_id"), "project_id", errors)
    _string(result.get("created_at"), "created_at", errors)
    _string(result.get("skill_version"), "skill_version", errors)
    _revision(result.get("current_revision"), "current_revision", errors)
    paths = _mapping(result.get("paths"), "paths", errors)
    expected_paths = {
        "brief": "brief.json",
        "inputs": "inputs.json",
        "toolchain_lock": "toolchain-lock.json",
        "revisions": "revisions",
        "renders": "renders",
        "cache": "cache",
    }
    for key, expected in expected_paths.items():
        if paths.get(key) != expected:
            errors.append(f"paths.{key} must equal {expected!r}")
    return _finish("project manifest", errors, result)


def validate_brief(
    data: Mapping[str, Any], *, require_preflight: bool = False
) -> dict[str, Any]:
    """Validate a creative brief and fill documented v1 defaults.

    Project creation uses ``require_preflight=True`` so creative constraints
    cannot be silently inferred. The non-strict mode remains useful for focused
    schema helpers and migration diagnostics.
    """

    result = copy.deepcopy(dict(data))
    supplied = copy.deepcopy(dict(data))
    result.setdefault("schema_version", SCHEMA_VERSION)
    errors: list[str] = []
    if result.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must equal {SCHEMA_VERSION!r}")
    idea = _string(result.get("idea"), "idea", errors)
    result.setdefault("audience", "general")
    result.setdefault("tone", result.get("intended_feeling", "neutral"))
    result.setdefault("intended_feeling", "")
    _string(result["audience"], "audience", errors)
    _string(result["tone"], "tone", errors)
    _string(result["intended_feeling"], "intended_feeling", errors, allow_empty=True)
    result.setdefault("plot", [idea] if idea else [])
    plot = _list(result["plot"], "plot", errors)
    if not plot:
        errors.append("plot must contain at least one ordered beat")
    for index, item in enumerate(plot):
        _string(item, f"plot[{index}]", errors)

    deliverable = _mapping(result.setdefault("deliverable", {}), "deliverable", errors)
    deliverable.setdefault("target_duration_us", 30_000_000)
    deliverable.setdefault("max_duration_us", MAX_DURATION_US)
    deliverable.setdefault("width", 1920)
    deliverable.setdefault("height", 1080)
    deliverable.setdefault("aspect_ratio", None)
    deliverable.setdefault("fps", "30/1")
    deliverable.setdefault("audio_hz", 48_000)
    target = _integer(
        deliverable["target_duration_us"],
        "deliverable.target_duration_us",
        errors,
        minimum=1,
    )
    maximum = _integer(
        deliverable["max_duration_us"],
        "deliverable.max_duration_us",
        errors,
        minimum=1,
        maximum=MAX_DURATION_US,
    )
    if target > maximum:
        errors.append("deliverable.target_duration_us must not exceed max_duration_us")
    width = _integer(deliverable["width"], "deliverable.width", errors, minimum=2)
    height = _integer(deliverable["height"], "deliverable.height", errors, minimum=2)
    if max(width, height) > 1920:
        errors.append("deliverable long edge must not exceed 1920 pixels in v1")
    if min(width, height) > 1080:
        errors.append("deliverable short edge must not exceed 1080 pixels in v1")
    if deliverable["aspect_ratio"] is None and width > 0 and height > 0:
        divisor = math.gcd(width, height)
        deliverable["aspect_ratio"] = f"{width // divisor}:{height // divisor}"
    aspect_ratio = _string(
        deliverable["aspect_ratio"], "deliverable.aspect_ratio", errors
    )
    if aspect_ratio and re.fullmatch(r"[1-9][0-9]*:[1-9][0-9]*", aspect_ratio):
        aspect_width, aspect_height = (int(value) for value in aspect_ratio.split(":"))
        if (
            width > 0
            and height > 0
            and abs(width / height - aspect_width / aspect_height) > 0.01
        ):
            errors.append("deliverable.aspect_ratio must match width and height")
    elif aspect_ratio:
        errors.append("deliverable.aspect_ratio must look like '16:9'")
    fps = _string(deliverable["fps"], "deliverable.fps", errors)
    if fps and not FPS_RE.fullmatch(fps):
        errors.append("deliverable.fps must be a positive integer or fraction")
    if deliverable["audio_hz"] != 48_000:
        errors.append("deliverable.audio_hz must equal 48000 in v1")
    result["deliverable"] = deliverable

    result.setdefault("pacing", "dynamic")
    _enum(result["pacing"], "pacing", {"slow", "medium", "fast", "dynamic"}, errors)
    result.setdefault("transition_preference", "cuts")
    _enum(
        result["transition_preference"],
        "transition_preference",
        {"cuts", "subtle", "mixed"},
        errors,
    )
    moments = _mapping(result.setdefault("moments", {}), "moments", errors)
    for key in ("required", "optional", "forbidden"):
        moments.setdefault(key, [])
        values = _list(moments[key], f"moments.{key}", errors)
        for index, item in enumerate(values):
            _string(item, f"moments.{key}[{index}]", errors)
    result["moments"] = moments

    result.setdefault("ordering_constraints", [])
    ordering = _list(result["ordering_constraints"], "ordering_constraints", errors)
    for index, constraint in enumerate(ordering):
        _string(constraint, f"ordering_constraints[{index}]", errors)

    audio = _mapping(result.setdefault("audio", {}), "audio", errors)
    audio.setdefault(
        "priority", ["voiceover", "source_audio", "music", "ambience", "sfx"]
    )
    audio.setdefault("target_lufs", -14.0)
    audio.setdefault("true_peak_dbtp", -1.0)
    priority = _list(audio["priority"], "audio.priority", errors)
    for index, role in enumerate(priority):
        _enum(
            role,
            f"audio.priority[{index}]",
            set(AUDIO_ROLES) | {"source_audio"},
            errors,
        )
    _number(audio["target_lufs"], "audio.target_lufs", errors)
    _number(audio["true_peak_dbtp"], "audio.true_peak_dbtp", errors)
    result["audio"] = audio

    result.setdefault("unresolved_choices", [])
    choices = _list(result["unresolved_choices"], "unresolved_choices", errors)
    for index, choice in enumerate(choices):
        _string(choice, f"unresolved_choices[{index}]", errors)
    if require_preflight:
        supplied_deliverable = supplied.get("deliverable")
        supplied_moments = supplied.get("moments")
        for field in ("audience", "tone", "ordering_constraints"):
            if field not in supplied:
                errors.append(f"{field} is required before project initialization")
        if not isinstance(supplied_deliverable, Mapping):
            errors.append("deliverable is required before project initialization")
        else:
            for field in (
                "target_duration_us",
                "width",
                "height",
                "aspect_ratio",
                "fps",
            ):
                if field not in supplied_deliverable:
                    errors.append(
                        f"deliverable.{field} is required before project initialization"
                    )
        if not isinstance(supplied_moments, Mapping):
            errors.append("moments.required and moments.forbidden must be explicit")
        else:
            for field in ("required", "forbidden"):
                if field not in supplied_moments:
                    errors.append(f"moments.{field} must be explicit")
    return _finish("brief", errors, result)


def validate_inputs(data: Mapping[str, Any]) -> dict[str, Any]:
    """Validate ``inputs.json``, including role/policy requirements."""

    result = copy.deepcopy(dict(data))
    errors: list[str] = []
    if result.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must equal {SCHEMA_VERSION!r}")
    inputs = _list(result.get("inputs"), "inputs", errors)
    identifiers: list[str] = []
    total_known_duration = 0
    for index, raw in enumerate(inputs):
        field = f"inputs[{index}]"
        item = _mapping(raw, field, errors)
        identifier = _identifier(item.get("input_id"), f"{field}.input_id", errors)
        identifiers.append(identifier)
        _string(item.get("reference"), f"{field}.reference", errors)
        kind = _enum(item.get("kind"), f"{field}.kind", MEDIA_KINDS, errors)
        _integer(item.get("size_bytes"), f"{field}.size_bytes", errors, minimum=0)
        _sha256(item.get("sha256"), f"{field}.sha256", errors)
        if kind == "audio":
            _enum(item.get("audio_role"), f"{field}.audio_role", AUDIO_ROLES, errors)
            if "source_audio" in item:
                errors.append(f"{field}.source_audio is only valid for video inputs")
            if "source_audio_policy" in item:
                errors.append(
                    f"{field}.source_audio_policy is only valid for video inputs"
                )
        elif kind == "video":
            # ``source_audio_policy`` was used by the early lifecycle caller.
            # Accept it only as an input alias and emit the single canonical
            # ``source_audio`` field so persisted manifests cannot carry both.
            if "source_audio" in item and "source_audio_policy" in item:
                errors.append(
                    f"{field} must not contain both source_audio and source_audio_policy"
                )
            source_audio = item.get(
                "source_audio", item.get("source_audio_policy", "candidate")
            )
            item["source_audio"] = source_audio
            item.pop("source_audio_policy", None)
            _enum(
                source_audio,
                f"{field}.source_audio",
                SOURCE_AUDIO_POLICIES,
                errors,
            )
            if "audio_role" in item:
                errors.append(f"{field}.audio_role is only valid for audio inputs")
            inputs[index] = item
        if "probe" in item:
            probe = _mapping(item["probe"], f"{field}.probe", errors)
            if "duration_us" in probe:
                total_known_duration += _integer(
                    probe["duration_us"],
                    f"{field}.probe.duration_us",
                    errors,
                    minimum=1,
                )
    duplicates = sorted(
        {item for item in identifiers if item and identifiers.count(item) > 1}
    )
    if duplicates:
        errors.append(f"input_id values must be unique: {', '.join(duplicates)}")
    if total_known_duration > MAX_SOURCE_DURATION_US:
        errors.append("known input duration exceeds the 30-minute v1 limit")
    return _finish("inputs manifest", errors, result)


def validate_toolchain_lock(data: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the stable minimum of ``toolchain-lock.json``."""

    result = copy.deepcopy(dict(data))
    errors: list[str] = []
    if result.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must equal {SCHEMA_VERSION!r}")
    _string(result.get("skill_version"), "skill_version", errors)
    _mapping(result.get("platform"), "platform", errors)
    _mapping(result.get("python"), "python", errors)
    _mapping(result.get("settings"), "settings", errors)
    return _finish("toolchain lock", errors, result)


def validate_revision(data: Mapping[str, Any]) -> dict[str, Any]:
    """Validate one immutable revision manifest."""

    result = copy.deepcopy(dict(data))
    errors: list[str] = []
    if result.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must equal {SCHEMA_VERSION!r}")
    revision = _revision(result.get("revision"), "revision", errors)
    parent = result.get("parent_revision")
    if parent is not None:
        parent = _revision(parent, "parent_revision", errors)
        if parent == revision:
            errors.append("parent_revision must differ from revision")
    _string(result.get("created_at"), "created_at", errors)
    _string(result.get("change_request"), "change_request", errors)
    _enum(result.get("status"), "status", REVISION_STATUSES, errors)
    if "brief" in result:
        brief = _mapping(result["brief"], "brief", errors)
        brief_path = _string(brief.get("path"), "brief.path", errors)
        if brief_path and brief_path != "brief.json":
            errors.append("brief.path must equal 'brief.json'")
        _sha256(brief.get("sha256"), "brief.sha256", errors)
    artifacts = _mapping(result.get("artifacts"), "artifacts", errors)
    for name, raw in artifacts.items():
        field = f"artifacts.{name}"
        _identifier(name, field, errors)
        item = _mapping(raw, field, errors)
        _string(item.get("path"), f"{field}.path", errors)
        _sha256(item.get("sha256"), f"{field}.sha256", errors)
    return _finish("revision", errors, result)


def _input_bounds(
    input_id: str,
    start_us: int,
    duration_us: int,
    field: str,
    known_inputs: Mapping[str, Mapping[str, Any]] | set[str] | None,
    errors: list[str],
) -> None:
    if known_inputs is None:
        return
    if input_id not in known_inputs:
        errors.append(f"{field}.input_id does not reference inputs.json")
        return
    if not isinstance(known_inputs, Mapping):
        return
    source = known_inputs[input_id]
    if source.get("kind") != "video":
        errors.append(f"{field}.input_id must reference a video input")
    probe = source.get("probe")
    if not isinstance(probe, Mapping) or not isinstance(probe.get("duration_us"), int):
        errors.append(
            f"{field}.input_id has no probed duration for source-bound validation"
        )
        return
    if start_us + duration_us > probe["duration_us"]:
        errors.append(f"{field} exceeds the probed source duration")


_SEMANTIC_ANNOTATION_FIELDS = frozenset(
    {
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
)
_SEMANTIC_INDEX_FIELDS = frozenset(
    {
        "schema_version",
        "status",
        "machine_analysis_sha256",
        "candidate_count",
        "annotations",
    }
)


def _stable_machine_analysis(value: Any) -> Any:
    """Mirror the analyzer's semantic-binding projection."""

    if isinstance(value, Mapping):
        return {
            key: _stable_machine_analysis(child)
            for key, child in value.items()
            if key not in {"cache_hit", "semantic_annotations"}
        }
    if isinstance(value, list):
        return [_stable_machine_analysis(child) for child in value]
    return value


def _machine_analysis_sha256(value: Mapping[str, Any], errors: list[str]) -> str:
    try:
        encoded = json.dumps(
            _stable_machine_analysis(value),
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        errors.append(f"analysis index is not canonical JSON: {exc}")
        return ""
    return hashlib.sha256(encoded).hexdigest()


def _analysis_seconds_us(value: Any, field: str, errors: list[str]) -> int:
    seconds = _number(value, field, errors)
    if seconds < 0:
        errors.append(f"{field} must be >= 0")
    return int(round(seconds * 1_000_000))


def validate_analysis_index(
    data: Mapping[str, Any],
    *,
    known_inputs: Mapping[str, Mapping[str, Any]] | set[str] | None = None,
    expected_input_manifest_sha256: str | None = None,
) -> dict[str, Any]:
    """Validate a complete, source-bound semantic analysis index.

    The index is the immutable combined payload emitted by ``scripts/analyze.py``.
    Its semantic annotations must cover every exact machine candidate, bind the
    analyzer's stable machine digest, and stay inside sampled candidate ranges.
    """

    result = copy.deepcopy(dict(data))
    errors: list[str] = []
    if result.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must equal {SCHEMA_VERSION!r}")
    manifest_digest = _sha256(
        result.get("input_manifest_sha256"), "input_manifest_sha256", errors
    )
    if (
        expected_input_manifest_sha256 is not None
        and manifest_digest != expected_input_manifest_sha256
    ):
        errors.append("input_manifest_sha256 does not match the current inputs.json")

    sources = _list(result.get("sources"), "sources", errors)
    source_count = _integer(
        result.get("source_count"), "source_count", errors, minimum=1
    )
    if not sources:
        errors.append("sources must contain at least one analyzed input")
    if source_count != len(sources):
        errors.append("source_count must equal the number of sources")

    input_index = known_inputs if isinstance(known_inputs, Mapping) else None
    known_ids = set(known_inputs) if known_inputs is not None else None
    seen_inputs: set[str] = set()
    candidates: dict[tuple[str, str], dict[str, Any]] = {}
    for source_index, raw_source in enumerate(sources):
        field = f"sources[{source_index}]"
        source = _mapping(raw_source, field, errors)
        if source.get("schema_version") != SCHEMA_VERSION:
            errors.append(f"{field}.schema_version must equal {SCHEMA_VERSION!r}")
        input_id = _identifier(source.get("input_id"), f"{field}.input_id", errors)
        if input_id in seen_inputs:
            errors.append(f"sources contain duplicate input_id: {input_id}")
        seen_inputs.add(input_id)
        source_hash = _sha256(source.get("source_hash"), f"{field}.source_hash", errors)
        signature = _sha256(
            source.get("analysis_signature"), f"{field}.analysis_signature", errors
        )
        cache_key = _sha256(source.get("cache_key"), f"{field}.cache_key", errors)
        if source_hash and signature:
            expected_cache_key = hashlib.sha256(
                f"{source_hash}\0{signature}".encode("utf-8")
            ).hexdigest()
            if cache_key != expected_cache_key:
                errors.append(
                    f"{field}.cache_key is not content-addressed to source_hash"
                )
        registered_source: Mapping[str, Any] | None = None
        if known_ids is not None and input_id not in known_ids:
            errors.append(f"{field}.input_id does not reference inputs.json")
        elif input_index is not None and input_id in input_index:
            registered_source = input_index[input_id]
            registered_hash = registered_source.get("sha256")
            if source_hash != registered_hash:
                errors.append(
                    f"{field}.source_hash does not match the registered source"
                )

        raw_candidates = _list(source.get("candidates"), f"{field}.candidates", errors)
        if (
            raw_candidates
            and registered_source is not None
            and registered_source.get("kind") != "video"
        ):
            errors.append(f"{field}.candidates require a registered video input")
        for candidate_index, raw_candidate in enumerate(raw_candidates):
            candidate_field = f"{field}.candidates[{candidate_index}]"
            candidate = _mapping(raw_candidate, candidate_field, errors)
            candidate_id = _identifier(
                candidate.get("id"), f"{candidate_field}.id", errors
            )
            key = (input_id, candidate_id)
            if key in candidates:
                errors.append(
                    f"{candidate_field}.id duplicates candidate {input_id}/{candidate_id}"
                )
            start_us = _analysis_seconds_us(
                candidate.get("start"), f"{candidate_field}.start", errors
            )
            end_us = _analysis_seconds_us(
                candidate.get("end"), f"{candidate_field}.end", errors
            )
            if end_us <= start_us:
                errors.append(f"{candidate_field}.end must be greater than start")
            if registered_source is not None:
                probe = registered_source.get("probe")
                if (
                    isinstance(probe, Mapping)
                    and isinstance(probe.get("duration_us"), int)
                    and end_us > probe["duration_us"]
                ):
                    errors.append(
                        f"{candidate_field} exceeds the registered source duration"
                    )
            sampled_timecodes: set[int] = set()
            temporal_strip = _list(
                candidate.get("temporal_strip"),
                f"{candidate_field}.temporal_strip",
                errors,
            )
            for timecode_index, raw_timecode in enumerate(temporal_strip):
                timecode_us = _analysis_seconds_us(
                    raw_timecode,
                    f"{candidate_field}.temporal_strip[{timecode_index}]",
                    errors,
                )
                if not start_us <= timecode_us <= end_us:
                    errors.append(
                        f"{candidate_field}.temporal_strip[{timecode_index}] "
                        "is outside its candidate"
                    )
                else:
                    sampled_timecodes.add(timecode_us)
            evidence_frames = _list(
                candidate.get("evidence_frames"),
                f"{candidate_field}.evidence_frames",
                errors,
            )
            for evidence_index, raw_evidence in enumerate(evidence_frames):
                evidence = _mapping(
                    raw_evidence,
                    f"{candidate_field}.evidence_frames[{evidence_index}]",
                    errors,
                )
                if "source_time" in evidence:
                    timecode_us = _analysis_seconds_us(
                        evidence["source_time"],
                        f"{candidate_field}.evidence_frames[{evidence_index}].source_time",
                        errors,
                    )
                    if not start_us <= timecode_us <= end_us:
                        errors.append(
                            f"{candidate_field}.evidence_frames[{evidence_index}].source_time "
                            "is outside its candidate"
                        )
                    else:
                        sampled_timecodes.add(timecode_us)
            candidates[key] = {
                "start_us": start_us,
                "end_us": end_us,
                "sampled_timecodes": sampled_timecodes,
            }

    semantic = _mapping(
        result.get("semantic_annotations"), "semantic_annotations", errors
    )
    unknown_semantic_fields = sorted(set(semantic) - _SEMANTIC_INDEX_FIELDS)
    missing_semantic_fields = sorted(_SEMANTIC_INDEX_FIELDS - set(semantic))
    if unknown_semantic_fields:
        errors.append(
            "semantic_annotations has unknown fields: "
            + ", ".join(unknown_semantic_fields)
        )
    if missing_semantic_fields:
        errors.append(
            "semantic_annotations is missing fields: "
            + ", ".join(missing_semantic_fields)
        )
    if semantic.get("schema_version") != SCHEMA_VERSION:
        errors.append(
            f"semantic_annotations.schema_version must equal {SCHEMA_VERSION!r}"
        )
    if semantic.get("status") != "complete":
        errors.append("semantic_annotations.status must equal 'complete'")
    claimed_machine_digest = _sha256(
        semantic.get("machine_analysis_sha256"),
        "semantic_annotations.machine_analysis_sha256",
        errors,
    )
    machine_digest = _machine_analysis_sha256(result, errors)
    if machine_digest and claimed_machine_digest != machine_digest:
        errors.append(
            "semantic_annotations.machine_analysis_sha256 does not match this analysis index"
        )
    candidate_count = _integer(
        semantic.get("candidate_count"),
        "semantic_annotations.candidate_count",
        errors,
        minimum=0,
    )
    if candidate_count != len(candidates):
        errors.append(
            "semantic_annotations.candidate_count must equal machine candidates"
        )
    annotations = _list(
        semantic.get("annotations"), "semantic_annotations.annotations", errors
    )
    seen_annotations: set[tuple[str, str]] = set()
    for annotation_index, raw_annotation in enumerate(annotations):
        field = f"semantic_annotations.annotations[{annotation_index}]"
        annotation = _mapping(raw_annotation, field, errors)
        unknown_fields = sorted(set(annotation) - _SEMANTIC_ANNOTATION_FIELDS)
        missing_fields = sorted(_SEMANTIC_ANNOTATION_FIELDS - set(annotation))
        if unknown_fields:
            errors.append(f"{field} has unknown fields: {', '.join(unknown_fields)}")
        if missing_fields:
            errors.append(f"{field} is missing fields: {', '.join(missing_fields)}")
        input_id = _identifier(annotation.get("input_id"), f"{field}.input_id", errors)
        candidate_id = _identifier(
            annotation.get("candidate_id"), f"{field}.candidate_id", errors
        )
        key = (input_id, candidate_id)
        candidate = candidates.get(key)
        if candidate is None:
            errors.append(
                f"{field} references unknown candidate {input_id}/{candidate_id}"
            )
        if key in seen_annotations:
            errors.append(f"{field} duplicates candidate {input_id}/{candidate_id}")
        seen_annotations.add(key)
        for name in ("subject", "action", "place", "mood", "camera_behavior"):
            _string(annotation.get(name), f"{field}.{name}", errors)
        anchors = _list(
            annotation.get("continuity_anchors"), f"{field}.continuity_anchors", errors
        )
        normalized_anchors = [
            _string(anchor, f"{field}.continuity_anchors[{index}]", errors)
            for index, anchor in enumerate(anchors)
        ]
        if len(normalized_anchors) != len(set(normalized_anchors)):
            errors.append(f"{field}.continuity_anchors must not contain duplicates")
        usable_start_us = _integer(
            annotation.get("usable_source_start_us"),
            f"{field}.usable_source_start_us",
            errors,
            minimum=0,
        )
        usable_duration_us = _integer(
            annotation.get("usable_source_duration_us"),
            f"{field}.usable_source_duration_us",
            errors,
            minimum=1,
        )
        if candidate is not None and (
            usable_start_us < candidate["start_us"]
            or usable_start_us + usable_duration_us > candidate["end_us"]
        ):
            errors.append(f"{field} usable source range is outside its candidate")
        confidence = _number(
            annotation.get("confidence"), f"{field}.confidence", errors
        )
        if confidence < 0 or confidence > 1:
            errors.append(f"{field}.confidence must be between 0 and 1")
        timecodes = _list(
            annotation.get("evidence_timecodes_us"),
            f"{field}.evidence_timecodes_us",
            errors,
        )
        if not timecodes:
            errors.append(f"{field}.evidence_timecodes_us must not be empty")
        normalized_timecodes = [
            _integer(
                timecode,
                f"{field}.evidence_timecodes_us[{index}]",
                errors,
                minimum=0,
            )
            for index, timecode in enumerate(timecodes)
        ]
        if len(normalized_timecodes) != len(set(normalized_timecodes)):
            errors.append(f"{field}.evidence_timecodes_us must not contain duplicates")
        if candidate is not None:
            for timecode in normalized_timecodes:
                if timecode not in candidate["sampled_timecodes"]:
                    errors.append(
                        f"{field}.evidence_timecodes_us references an unsampled timecode"
                    )
    missing_annotations = sorted(set(candidates) - seen_annotations)
    if missing_annotations:
        errors.append(
            "semantic_annotations is missing candidates: "
            + ", ".join(
                f"{input_id}/{candidate_id}"
                for input_id, candidate_id in missing_annotations
            )
        )
    if len(annotations) != len(candidates):
        errors.append(
            "semantic_annotations.annotations must cover every candidate exactly once"
        )
    return _finish("analysis index", errors, result)


def _narrative_evidence(
    value: Any,
    field: str,
    known_inputs: Mapping[str, Mapping[str, Any]] | set[str] | None,
    analysis_candidates: Mapping[tuple[str, str], Mapping[str, Any]] | None,
    errors: list[str],
) -> list[dict[str, Any]]:
    raw_items = _list(value, field, errors)
    if not raw_items:
        errors.append(f"{field} must contain at least one footage-grounded item")
    evidence: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_items):
        item_field = f"{field}[{index}]"
        item = _mapping(raw, item_field, errors)
        input_id = _identifier(item.get("input_id"), f"{item_field}.input_id", errors)
        candidate_id = _identifier(
            item.get("candidate_id"), f"{item_field}.candidate_id", errors
        )
        source_start_us = _integer(
            item.get("source_start_us"),
            f"{item_field}.source_start_us",
            errors,
            minimum=0,
        )
        source_duration_us = _integer(
            item.get("source_duration_us"),
            f"{item_field}.source_duration_us",
            errors,
            minimum=1,
        )
        _input_bounds(
            input_id,
            source_start_us,
            source_duration_us,
            item_field,
            known_inputs,
            errors,
        )
        if analysis_candidates is not None:
            candidate = analysis_candidates.get((input_id, candidate_id))
            if candidate is None:
                errors.append(
                    f"{item_field} does not reference a candidate in analysis_index"
                )
            else:
                usable_start_us = candidate.get("usable_start_us")
                usable_end_us = candidate.get("usable_end_us")
                if not isinstance(usable_start_us, int) or not isinstance(
                    usable_end_us, int
                ):
                    errors.append(
                        f"{item_field} candidate has no validated usable range"
                    )
                elif (
                    source_start_us < usable_start_us
                    or source_start_us + source_duration_us > usable_end_us
                ):
                    errors.append(
                        f"{item_field} source range is outside the candidate's semantic usable range"
                    )
        evidence.append(
            {
                "input_id": input_id,
                "candidate_id": candidate_id,
                "source_start_us": source_start_us,
                "source_duration_us": source_duration_us,
            }
        )
    return evidence


def validate_narrative(
    data: Mapping[str, Any],
    *,
    expected_revision: str | None = None,
    known_inputs: Mapping[str, Mapping[str, Any]] | set[str] | None = None,
    target_duration_us: int | None = None,
    expected_analysis_index_sha256: str | None = None,
    analysis_candidates: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate footage-grounded narrative alternatives for one revision.

    Every alternative is independently implementable: its ordered beats cover
    the approved target, name their emotional energy and audio treatment, and
    cite non-empty, source-bounded evidence ranges.
    """

    result = copy.deepcopy(dict(data))
    errors: list[str] = []
    if result.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must equal {SCHEMA_VERSION!r}")
    revision = _revision(result.get("revision"), "revision", errors)
    if expected_revision is not None and revision != expected_revision:
        errors.append(f"revision must equal {expected_revision!r}")
    analysis_index_sha256 = _sha256(
        result.get("analysis_index_sha256"), "analysis_index_sha256", errors
    )
    if (
        expected_analysis_index_sha256 is not None
        and analysis_index_sha256 != expected_analysis_index_sha256
    ):
        errors.append(
            "analysis_index_sha256 does not match the current analysis_index artifact"
        )
    selected = _identifier(
        result.get("selected_alternative_id"), "selected_alternative_id", errors
    )
    alternatives = _list(result.get("alternatives"), "alternatives", errors)
    if len(alternatives) < 2:
        errors.append("alternatives must contain at least two footage-grounded options")
    normalized_alternatives: list[dict[str, Any]] = []
    alternative_ids: list[str] = []
    for alternative_index, raw_alternative in enumerate(alternatives):
        field = f"alternatives[{alternative_index}]"
        alternative = _mapping(raw_alternative, field, errors)
        alternative_id = _identifier(
            alternative.get("alternative_id", alternative.get("id")),
            f"{field}.alternative_id",
            errors,
        )
        alternative_ids.append(alternative_id)
        title = _string(alternative.get("title"), f"{field}.title", errors)
        summary = _string(alternative.get("summary"), f"{field}.summary", errors)
        beats = _list(alternative.get("beats"), f"{field}.beats", errors)
        if not beats:
            errors.append(f"{field}.beats must contain at least one ordered beat")
        normalized_beats: list[dict[str, Any]] = []
        beat_ids: list[str] = []
        previous_end = 0
        for beat_index, raw_beat in enumerate(beats):
            beat_field = f"{field}.beats[{beat_index}]"
            beat = _mapping(raw_beat, beat_field, errors)
            beat_id = _identifier(
                beat.get("beat_id", beat.get("id")), f"{beat_field}.beat_id", errors
            )
            beat_ids.append(beat_id)
            purpose = _string(beat.get("purpose"), f"{beat_field}.purpose", errors)
            duration = _mapping(
                beat.get("duration_range_us"), f"{beat_field}.duration_range_us", errors
            )
            minimum = _integer(
                duration.get("min_us"),
                f"{beat_field}.duration_range_us.min_us",
                errors,
                minimum=1,
            )
            maximum = _integer(
                duration.get("max_us"),
                f"{beat_field}.duration_range_us.max_us",
                errors,
                minimum=1,
            )
            if maximum < minimum:
                errors.append(
                    f"{beat_field}.duration_range_us max_us must be >= min_us"
                )
            start_us = _integer(
                beat.get("start_us"), f"{beat_field}.start_us", errors, minimum=0
            )
            duration_us = _integer(
                beat.get("duration_us"), f"{beat_field}.duration_us", errors, minimum=1
            )
            if duration_us < minimum or duration_us > maximum:
                errors.append(
                    f"{beat_field}.duration_us must fall inside duration_range_us"
                )
            if start_us != previous_end:
                errors.append(
                    f"{beat_field}.start_us must equal {previous_end} for ordered coverage"
                )
            previous_end = start_us + duration_us
            emotional_energy = _string(
                beat.get("emotional_energy"), f"{beat_field}.emotional_energy", errors
            )
            audio_treatment = _string(
                beat.get("audio_treatment"), f"{beat_field}.audio_treatment", errors
            )
            evidence = _narrative_evidence(
                beat.get("evidence"),
                f"{beat_field}.evidence",
                known_inputs,
                analysis_candidates,
                errors,
            )
            normalized_beats.append(
                {
                    "beat_id": beat_id,
                    "purpose": purpose,
                    "start_us": start_us,
                    "duration_us": duration_us,
                    "duration_range_us": {"min_us": minimum, "max_us": maximum},
                    "emotional_energy": emotional_energy,
                    "audio_treatment": audio_treatment,
                    "evidence": evidence,
                }
            )
        duplicate_beats = sorted(
            {item for item in beat_ids if item and beat_ids.count(item) > 1}
        )
        if duplicate_beats:
            errors.append(
                f"{field} beat ids must be unique: {', '.join(duplicate_beats)}"
            )
        if target_duration_us is not None and previous_end != target_duration_us:
            errors.append(
                f"{field}.beats must end at brief target_duration_us {target_duration_us}"
            )
        normalized_alternatives.append(
            {
                "alternative_id": alternative_id,
                "title": title,
                "summary": summary,
                "beats": normalized_beats,
            }
        )
    duplicates = sorted(
        {item for item in alternative_ids if item and alternative_ids.count(item) > 1}
    )
    if duplicates:
        errors.append(f"alternative ids must be unique: {', '.join(duplicates)}")
    if selected and selected not in alternative_ids:
        errors.append("selected_alternative_id must reference an alternative")
    result = {
        "schema_version": SCHEMA_VERSION,
        "revision": revision,
        "analysis_index_sha256": analysis_index_sha256,
        "selected_alternative_id": selected,
        "alternatives": normalized_alternatives,
    }
    return _finish("narrative", errors, result)


def validate_approval(data: Mapping[str, Any]) -> dict[str, Any]:
    """Validate one append-only approval decision record."""

    result = copy.deepcopy(dict(data))
    errors: list[str] = []
    if result.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must equal {SCHEMA_VERSION!r}")
    _identifier(result.get("approval_id"), "approval_id", errors)
    _revision(result.get("revision"), "revision", errors)
    gate = _enum(result.get("gate"), "gate", set(APPROVAL_GATES), errors)
    _enum(result.get("decision"), "decision", APPROVAL_DECISIONS, errors)
    _string(result.get("actor"), "actor", errors)
    _string(result.get("recorded_at"), "recorded_at", errors)
    _identifier(result.get("artifact_type"), "artifact_type", errors)
    primary = _sha256(result.get("artifact_sha256"), "artifact_sha256", errors)
    if "brief_sha256" in result:
        result["brief_sha256"] = _sha256(
            result["brief_sha256"], "brief_sha256", errors
        )
    hashes = _mapping(result.get("artifact_hashes"), "artifact_hashes", errors)
    normalized_hashes: dict[str, str] = {}
    for name, digest in hashes.items():
        _identifier(name, f"artifact_hashes.{name}", errors)
        normalized_hashes[name] = _sha256(digest, f"artifact_hashes.{name}", errors)
    if gate in {"narrative", "storyboard"}:
        if normalized_hashes.get(gate) != primary:
            errors.append(f"artifact_hashes.{gate} must equal artifact_sha256")
    if gate == "rough_cut":
        if normalized_hashes.get("preview") != primary:
            errors.append("artifact_hashes.preview must equal artifact_sha256")
        for required_hash in ("timeline", "render_lock", "qc_report"):
            if required_hash not in normalized_hashes:
                errors.append(
                    f"rough_cut approval must bind artifact_hashes.{required_hash}"
                )
    if "artifact_paths" in result:
        paths = _mapping(result["artifact_paths"], "artifact_paths", errors)
        for name, path in paths.items():
            _identifier(name, f"artifact_paths.{name}", errors)
            _string(path, f"artifact_paths.{name}", errors)
    result["artifact_hashes"] = normalized_hashes
    result.setdefault("note", "")
    _string(result["note"], "note", errors, allow_empty=True)
    return _finish("approval", errors, result)


_EDITORIAL_REVIEW_FIELDS = frozenset(EDITORIAL_REVIEW_SCHEMA["required"])
_EDITORIAL_FINDING_FIELDS = frozenset({"time_us", "severity", "note"})


def _utc_timestamp(value: Any, field: str, errors: list[str]) -> str:
    result = _string(value, field, errors)
    if not result:
        return result
    if "T" not in result or not result.endswith("Z"):
        errors.append(f"{field} must be an ISO-8601 UTC timestamp ending in Z")
        return result
    try:
        parsed = datetime.fromisoformat(result[:-1] + "+00:00")
    except ValueError:
        errors.append(f"{field} must be a valid ISO-8601 UTC timestamp")
        return result
    if parsed.utcoffset() is None or parsed.utcoffset().total_seconds() != 0:
        errors.append(f"{field} must be in UTC")
    return result


def validate_editorial_review(data: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the strict content-binding shape of a master review record."""

    supplied = copy.deepcopy(dict(data))
    errors: list[str] = []
    unknown = sorted(set(supplied) - _EDITORIAL_REVIEW_FIELDS)
    missing = sorted(_EDITORIAL_REVIEW_FIELDS - set(supplied))
    if unknown:
        errors.append(f"editorial review has unknown fields: {', '.join(unknown)}")
    if missing:
        errors.append(f"editorial review is missing fields: {', '.join(missing)}")
    if supplied.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must equal {SCHEMA_VERSION!r}")
    revision = _revision(supplied.get("revision"), "revision", errors)
    profile = _enum(supplied.get("profile"), "profile", {"master"}, errors)
    actor = _string(supplied.get("actor"), "actor", errors)
    recorded_at = _utc_timestamp(supplied.get("recorded_at"), "recorded_at", errors)
    decision = _enum(
        supplied.get("decision"),
        "decision",
        EDITORIAL_REVIEW_DECISIONS,
        errors,
    )

    path_fields = (
        "master_path",
        "render_lock_path",
        "qc_path",
        "brief_path",
        "timeline_path",
        "input_manifest_path",
        "toolchain_lock_path",
    )
    paths = {field: _string(supplied.get(field), field, errors) for field in path_fields}
    hash_fields = (
        "master_sha256",
        "render_lock_sha256",
        "qc_sha256",
        "brief_sha256",
        "timeline_sha256",
        "input_manifest_sha256",
        "toolchain_lock_sha256",
    )
    hashes = {
        field: _sha256(supplied.get(field), field, errors) for field in hash_fields
    }
    raw_sources = _mapping(supplied.get("source_sha256"), "source_sha256", errors)
    source_hashes: dict[str, str] = {}
    for input_id in sorted(raw_sources):
        normalized_id = _identifier(input_id, f"source_sha256.{input_id}", errors)
        if normalized_id:
            source_hashes[normalized_id] = _sha256(
                raw_sources[input_id], f"source_sha256.{input_id}", errors
            )

    raw_findings = _list(supplied.get("findings"), "findings", errors)
    findings: list[dict[str, Any]] = []
    for index, raw_finding in enumerate(raw_findings):
        field = f"findings[{index}]"
        finding = _mapping(raw_finding, field, errors)
        unknown_finding = sorted(set(finding) - _EDITORIAL_FINDING_FIELDS)
        missing_finding = sorted(_EDITORIAL_FINDING_FIELDS - set(finding))
        if unknown_finding:
            errors.append(f"{field} has unknown fields: {', '.join(unknown_finding)}")
        if missing_finding:
            errors.append(f"{field} is missing fields: {', '.join(missing_finding)}")
        findings.append(
            {
                "time_us": _integer(
                    finding.get("time_us"), f"{field}.time_us", errors, minimum=0
                ),
                "severity": _enum(
                    finding.get("severity"),
                    f"{field}.severity",
                    EDITORIAL_FINDING_SEVERITIES,
                    errors,
                ),
                "note": _string(finding.get("note"), f"{field}.note", errors),
            }
        )
    if decision == "approved" and any(
        finding["severity"] == "blocker" for finding in findings
    ):
        errors.append("approved editorial review cannot contain blocker findings")

    result = {
        "schema_version": SCHEMA_VERSION,
        "revision": revision,
        "profile": profile,
        "actor": actor,
        "recorded_at": recorded_at,
        "decision": decision,
        **paths,
        **hashes,
        "source_sha256": source_hashes,
        "findings": findings,
    }
    return _finish("editorial review", errors, result)


def _validate_microseconds(value: Any, field: str, errors: list[str]) -> None:
    if isinstance(value, Mapping):
        for key, child in value.items():
            child_field = f"{field}.{key}" if field else str(key)
            if str(key).endswith("_us"):
                _integer(child, child_field, errors, minimum=0)
            else:
                _validate_microseconds(child, child_field, errors)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _validate_microseconds(child, f"{field}[{index}]", errors)


def validate_timeline(
    data: Mapping[str, Any],
    *,
    expected_revision: str | None = None,
    known_inputs: Mapping[str, Mapping[str, Any]] | set[str] | None = None,
    max_duration_us: int = MAX_DURATION_US,
    output_fps: str = "30/1",
) -> dict[str, Any]:
    """Validate the canonical v1 edit-decision timeline.

    Timeline clips must reference ``input_id``. Paths are deliberately rejected
    so moving a project cannot silently change the edit decision.
    """

    result = copy.deepcopy(dict(data))
    errors: list[str] = []
    if result.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must equal {SCHEMA_VERSION!r}")
    if result.get("time_unit") != "microseconds":
        errors.append("time_unit must equal 'microseconds'")
    revision = _revision(result.get("revision"), "revision", errors)
    if expected_revision is not None and revision != expected_revision:
        errors.append(f"revision must equal {expected_revision!r}")
    try:
        output_frame_duration_us(output_fps)
    except ValueError:
        errors.append("output_fps must be a positive integer or fraction")
    _validate_microseconds(result, "", errors)
    tracks = _list(result.get("tracks"), "tracks", errors)
    if not tracks:
        errors.append("tracks must not be empty")
    track_ids: list[str] = []
    clip_ids: list[str] = []
    video_tracks = 0
    video_end = 0
    selected_video_inputs: set[str] = set()
    selected_ambience_inputs: set[str] = set()
    input_index: Mapping[str, Mapping[str, Any]] | None = (
        known_inputs if isinstance(known_inputs, Mapping) else None
    )
    known_ids = set(known_inputs) if known_inputs is not None else None
    for track_index, raw_track in enumerate(tracks):
        track_field = f"tracks[{track_index}]"
        track = _mapping(raw_track, track_field, errors)
        track_id = _identifier(track.get("id"), f"{track_field}.id", errors)
        track_ids.append(track_id)
        kind = _enum(track.get("kind"), f"{track_field}.kind", TRACK_KINDS, errors)
        if kind == "video":
            video_tracks += 1
        clips = _list(track.get("clips"), f"{track_field}.clips", errors)
        previous_timing: tuple[int, int, int] | None = None
        for clip_index, raw_clip in enumerate(clips):
            clip_field = f"{track_field}.clips[{clip_index}]"
            clip = _mapping(raw_clip, clip_field, errors)
            clip_id = _identifier(clip.get("id"), f"{clip_field}.id", errors)
            clip_ids.append(clip_id)
            input_id = _identifier(
                clip.get("input_id"), f"{clip_field}.input_id", errors
            )
            if "path" in clip or "source_path" in clip:
                errors.append(
                    f"{clip_field} must reference input_id, not a source path"
                )
            source_start = _integer(
                clip.get("source_start_us"),
                f"{clip_field}.source_start_us",
                errors,
                minimum=0,
            )
            source_duration = _integer(
                clip.get("source_duration_us"),
                f"{clip_field}.source_duration_us",
                errors,
                minimum=1,
            )
            timeline_start = _integer(
                clip.get("timeline_start_us"),
                f"{clip_field}.timeline_start_us",
                errors,
                minimum=0,
            )
            if known_ids is not None and input_id not in known_ids:
                errors.append(f"{clip_field}.input_id does not reference inputs.json")
            if input_index is not None and input_id in input_index:
                source = input_index[input_id]
                source_kind = source.get("kind")
                source_role = source.get("audio_role")
                if kind == "video" and source_kind != "video":
                    errors.append(f"{clip_field} video clips require a video input")
                elif kind == "ambience":
                    if source_kind not in {"video", "audio"}:
                        errors.append(
                            f"{clip_field} ambience clips require a video or audio input"
                        )
                    elif source_kind == "video":
                        probe = source.get("probe")
                        if (
                            isinstance(probe, Mapping)
                            and probe.get("audio_streams") == 0
                        ):
                            errors.append(
                                f"{clip_field} video-backed ambience requires a source audio stream"
                            )
                    elif (
                        source_kind == "audio"
                        and source_role is not None
                        and source_role != kind
                    ):
                        errors.append(
                            f"{clip_field} ambience track does not match input audio_role "
                            f"{source_role!r}"
                        )
                elif kind in {"music", "voiceover", "sfx"}:
                    if source_kind != "audio":
                        errors.append(
                            f"{clip_field} {kind} clips require an audio input"
                        )
                    elif source_role is not None and source_role != kind:
                        errors.append(
                            f"{clip_field} {kind} track does not match input audio_role "
                            f"{source_role!r}"
                        )
                probe = source.get("probe")
                if isinstance(probe, Mapping) and isinstance(
                    probe.get("duration_us"), int
                ):
                    if source_start + source_duration > probe["duration_us"]:
                        errors.append(
                            f"{clip_field} exceeds the probed source duration"
                        )
            try:
                speed = normalize_playback_speed(
                    clip.get("speed", {"num": 1, "den": 1}),
                    f"{clip_field}.speed",
                )
            except ValidationError as exc:
                errors.extend(exc.errors)
                speed = {"num": 1, "den": 1}
            if kind == "video":
                if "output_duration_us" not in clip and speed != {"num": 1, "den": 1}:
                    errors.append(
                        f"{clip_field}.output_duration_us is required when speed is not 1/1"
                    )
                output_duration = _integer(
                    clip.get("output_duration_us", source_duration),
                    f"{clip_field}.output_duration_us",
                    errors,
                    minimum=1,
                )
                try:
                    duration_consistent = playback_duration_is_consistent(
                        source_duration,
                        output_duration,
                        speed,
                        output_fps=output_fps,
                    )
                except ValueError:
                    duration_consistent = True
                if not duration_consistent:
                    errors.append(
                        f"{clip_field} source_duration_us, output_duration_us, and speed "
                        "must agree within one output frame"
                    )
                if isinstance(raw_clip, dict):
                    raw_clip["speed"] = speed
                    raw_clip["output_duration_us"] = output_duration
                selected_video_inputs.add(input_id)
                transform = _mapping(
                    clip.get("transform", {"mode": "contain"}),
                    f"{clip_field}.transform",
                    errors,
                )
                mode = _enum(
                    transform.get("mode", "contain"),
                    f"{clip_field}.transform.mode",
                    {"contain", "crop"},
                    errors,
                )
                if mode == "crop":
                    for anchor in ("focal_x", "focal_y"):
                        value = _number(
                            transform.get(anchor, 0.5),
                            f"{clip_field}.transform.{anchor}",
                            errors,
                        )
                        if value < 0.0 or value > 1.0:
                            errors.append(
                                f"{clip_field}.transform.{anchor} must be between 0 and 1"
                            )
                transition = clip.get(
                    "transition_out", {"type": "cut", "duration_us": 0}
                )
                transition = _mapping(
                    transition, f"{clip_field}.transition_out", errors
                )
                transition_type = _enum(
                    transition.get("type", "cut"),
                    f"{clip_field}.transition_out.type",
                    {"cut", "fade", "dissolve"},
                    errors,
                )
                transition_duration = _integer(
                    transition.get("duration_us", 0),
                    f"{clip_field}.transition_out.duration_us",
                    errors,
                    minimum=0,
                )
                if transition_type == "cut" and transition_duration != 0:
                    errors.append(f"{clip_field} cut transition duration must be zero")
                if transition_type in {"fade", "dissolve"} and transition_duration <= 0:
                    errors.append(
                        f"{clip_field} fade/dissolve duration must be positive"
                    )
                if transition_duration >= output_duration:
                    errors.append(
                        f"{clip_field} transition must be shorter than its clip"
                    )
                if previous_timing is None:
                    expected_start = 0
                else:
                    previous_start, previous_duration, previous_overlap = (
                        previous_timing
                    )
                    expected_start = (
                        previous_start + previous_duration - previous_overlap
                    )
                if timeline_start != expected_start:
                    errors.append(
                        f"{clip_field}.timeline_start_us must equal {expected_start} "
                        "for contiguous video"
                    )
                video_end = max(video_end, timeline_start + output_duration)
                previous_timing = (timeline_start, output_duration, transition_duration)
            elif kind == "ambience":
                if speed != {"num": 1, "den": 1}:
                    errors.append(
                        f"{clip_field}.speed applies only to video clips; audio is independent"
                    )
                selected_ambience_inputs.add(input_id)
                for fade_field in ("fade_in_us", "fade_out_us"):
                    fade = _integer(
                        clip.get(fade_field, 50_000),
                        f"{clip_field}.{fade_field}",
                        errors,
                        minimum=50_000,
                        maximum=100_000,
                    )
                    if fade > source_duration:
                        errors.append(
                            f"{clip_field}.{fade_field} must not exceed clip duration"
                        )
            elif speed != {"num": 1, "den": 1}:
                errors.append(
                    f"{clip_field}.speed applies only to video clips; audio is independent"
                )
    duplicate_tracks = sorted(
        {item for item in track_ids if item and track_ids.count(item) > 1}
    )
    if duplicate_tracks:
        errors.append(f"track ids must be unique: {', '.join(duplicate_tracks)}")
    duplicate_clips = sorted(
        {item for item in clip_ids if item and clip_ids.count(item) > 1}
    )
    if duplicate_clips:
        errors.append(f"clip ids must be unique: {', '.join(duplicate_clips)}")
    if video_tracks != 1:
        errors.append("v1 timeline requires exactly one video track")
    if video_tracks == 1 and not selected_video_inputs:
        errors.append("v1 timeline video track must contain at least one clip")
    if input_index is not None:
        for input_id in sorted(selected_video_inputs):
            source = input_index.get(input_id, {})
            policy = source.get("source_audio", "candidate")
            if policy == "required" and input_id not in selected_ambience_inputs:
                errors.append(
                    f"video input {input_id!r} requires a selected ambience clip for source audio"
                )
            if policy == "mute" and input_id in selected_ambience_inputs:
                errors.append(
                    f"video input {input_id!r} is muted and cannot be used on the ambience track"
                )
    if video_end > max_duration_us:
        errors.append(
            f"timeline duration must not exceed {max_duration_us} microseconds"
        )
    if "mix" in result:
        mix = _mapping(result["mix"], "mix", errors)
        if "target_lufs" in mix:
            _number(mix["target_lufs"], "mix.target_lufs", errors)
        if "true_peak_dbtp" in mix:
            _number(mix["true_peak_dbtp"], "mix.true_peak_dbtp", errors)
    return _finish("timeline", errors, result)


SCHEMAS: dict[str, dict[str, Any]] = {
    "project": PROJECT_SCHEMA,
    "brief": BRIEF_SCHEMA,
    "inputs": INPUTS_SCHEMA,
    "toolchain_lock": TOOLCHAIN_LOCK_SCHEMA,
    "revision": REVISION_SCHEMA,
    "approval": APPROVAL_SCHEMA,
    "editorial_review": EDITORIAL_REVIEW_SCHEMA,
    "analysis_index": ANALYSIS_INDEX_SCHEMA,
    "narrative": NARRATIVE_SCHEMA,
    "storyboard": STORYBOARD_ARTIFACT_SCHEMA,
    "timeline": TIMELINE_SCHEMA,
}


__all__ = [
    "ANALYSIS_INDEX_SCHEMA",
    "APPROVAL_DECISIONS",
    "APPROVAL_GATES",
    "APPROVAL_SCHEMA",
    "AUDIO_ROLES",
    "BRIEF_SCHEMA",
    "EDITORIAL_FINDING_SEVERITIES",
    "EDITORIAL_REVIEW_DECISIONS",
    "EDITORIAL_REVIEW_SCHEMA",
    "INPUTS_SCHEMA",
    "MAX_PLAYBACK_SPEED",
    "MAX_DURATION_US",
    "MAX_SOURCE_DURATION_US",
    "MIN_PLAYBACK_SPEED",
    "NARRATIVE_SCHEMA",
    "PROJECT_SCHEMA",
    "REVISION_SCHEMA",
    "SCHEMAS",
    "SCHEMA_VERSION",
    "SOURCE_AUDIO_POLICIES",
    "STORYBOARD_ARTIFACT_SCHEMA",
    "TIMELINE_SCHEMA",
    "TOOLCHAIN_LOCK_SCHEMA",
    "TRACK_KINDS",
    "ValidationError",
    "normalize_playback_speed",
    "normalize_sha256",
    "output_frame_duration_us",
    "playback_duration_is_consistent",
    "validate_approval",
    "validate_analysis_index",
    "validate_brief",
    "validate_editorial_review",
    "validate_inputs",
    "validate_narrative",
    "validate_project_manifest",
    "validate_revision",
    "validate_timeline",
    "validate_toolchain_lock",
]
