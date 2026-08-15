"""Storyboard validation and deterministic HTML artifact generation.

Storyboard files contain editorial evidence, never approval authority. Approval
decisions belong exclusively in the revision's append-only ``approvals.jsonl``.
"""

from __future__ import annotations

import argparse
import html as html_module
import json
import math
import os
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import quote

from .models import (
    ValidationError,
    normalize_playback_speed,
    output_frame_duration_us,
    playback_duration_is_consistent,
)


STORYBOARD_SCHEMA_VERSION = "1.0"
MICROSECONDS_PER_SECOND = 1_000_000
MAX_FINAL_DURATION_US = 90 * MICROSECONDS_PER_SECOND
TIMELINE_TOLERANCE_US = 50_000

# A serializable public contract. Validation below avoids a jsonschema runtime
# dependency and adds cross-field timeline checks JSON Schema cannot express.
STORYBOARD_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Codex Video Editor Storyboard",
    "type": "object",
    "required": [
        "schema_version",
        "title",
        "summary",
        "target_duration_us",
        "beats",
        "cards",
    ],
    "properties": {
        "schema_version": {"const": STORYBOARD_SCHEMA_VERSION},
        "title": {"type": "string", "minLength": 1},
        "summary": {"type": "string"},
        "target_duration_us": {
            "type": "integer",
            "exclusiveMinimum": 0,
            "maximum": MAX_FINAL_DURATION_US,
        },
        "beats": {"type": "array", "minItems": 1},
        "cards": {"type": "array", "minItems": 1},
    },
    "not": {"required": ["approvals"]},
}


class StoryboardValidationError(ValueError):
    """Raised with all discovered storyboard validation errors."""

    def __init__(self, errors: Sequence[str]):
        self.errors = list(errors)
        super().__init__("Invalid storyboard:\n- " + "\n- ".join(self.errors))


def seconds_to_us(seconds: float) -> int:
    """Convert finite seconds to integer microseconds."""

    number = float(seconds)
    if not math.isfinite(number):
        raise ValueError("seconds must be finite")
    return int(round(number * MICROSECONDS_PER_SECOND))


def format_timecode_us(microseconds: int) -> str:
    """Format integer microseconds as a stable millisecond display timecode."""

    milliseconds = max(0, int(round(int(microseconds) / 1_000)))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    whole_seconds, millis = divmod(remainder, 1_000)
    return f"{hours:02d}:{minutes:02d}:{whole_seconds:02d}.{millis:03d}"


def format_timecode(seconds: float) -> str:
    """Backward-compatible display helper for callers holding seconds."""

    return format_timecode_us(seconds_to_us(seconds))


def _string(value: Any, field: str, errors: list[str], *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        errors.append(f"{field} must be a string")
        return ""
    normalized = value.strip()
    if not normalized and not allow_empty:
        errors.append(f"{field} must not be empty")
    return normalized


def _integer_us(value: Any, field: str, errors: list[str]) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        errors.append(f"{field} must be an integer number of microseconds")
        return 0
    return value


def _time_us(
    raw: Mapping[str, Any],
    canonical: str,
    errors: list[str],
    *,
    seconds_alias: str | None = None,
) -> int:
    """Read canonical microseconds, accepting a seconds alias at the input edge."""

    if canonical in raw:
        return _integer_us(raw[canonical], canonical, errors)
    if seconds_alias is not None and seconds_alias in raw:
        value = raw[seconds_alias]
        try:
            number = float(value)
            if not math.isfinite(number):
                raise ValueError
            return seconds_to_us(number)
        except (TypeError, ValueError):
            errors.append(f"{seconds_alias} must be finite seconds")
            return 0
    errors.append(f"{canonical} is required")
    return 0


def _normalize_evidence(
    value: Any,
    field: str,
    errors: list[str],
    *,
    required: bool,
) -> list[dict[str, Any]]:
    if value is None:
        value = []
    if not isinstance(value, list):
        errors.append(f"{field} must be an array")
        return []
    evidence: list[dict[str, Any]] = []
    for index, raw in enumerate(value):
        item_field = f"{field}[{index}]"
        if not isinstance(raw, Mapping):
            errors.append(f"{item_field} must be an object")
            continue
        image = _string(raw.get("image", raw.get("path")), f"{item_field}.image", errors)
        source_time_us = _time_us(
            raw,
            "source_time_us",
            errors,
            seconds_alias="source_time",
        )
        if source_time_us < 0:
            errors.append(f"{item_field}.source_time_us must be non-negative")
        evidence.append(
            {
                "image": image,
                "source_time_us": source_time_us,
                "timecode": format_timecode_us(source_time_us),
                "label": _string(
                    raw.get("label", ""), f"{item_field}.label", errors, allow_empty=True
                ),
            }
        )
    if required and not evidence:
        errors.append(f"{field} must contain at least one evidence frame")
    return evidence


def _normalize_alternate(
    raw: Any,
    field: str,
    errors: list[str],
    *,
    expected_duration_us: int,
) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        errors.append(f"{field} must be an object")
        return None
    input_id = _string(raw.get("input_id", raw.get("source_id")), f"{field}.input_id", errors)
    source_start_us = _time_us(
        raw, "source_start_us", errors, seconds_alias="source_in"
    )
    if "source_duration_us" in raw:
        source_duration_us = _integer_us(
            raw["source_duration_us"], f"{field}.source_duration_us", errors
        )
    elif "source_out" in raw:
        source_out_us = _time_us(raw, "source_out_us", errors, seconds_alias="source_out")
        source_duration_us = source_out_us - source_start_us
    else:
        errors.append(f"{field}.source_duration_us is required")
        source_duration_us = 0
    if source_start_us < 0 or source_duration_us <= 0:
        errors.append(f"{field} must have non-negative start and positive duration")
    if source_duration_us + TIMELINE_TOLERANCE_US < expected_duration_us:
        errors.append(f"{field} is shorter than the storyboard card")
    default_id = f"{input_id}@{source_start_us}"
    return {
        "alternate_id": _string(
            raw.get("alternate_id", raw.get("id", default_id)),
            f"{field}.alternate_id",
            errors,
        ),
        "input_id": input_id,
        "source_start_us": source_start_us,
        "source_duration_us": source_duration_us,
        "caption": _string(raw.get("caption", ""), f"{field}.caption", errors, allow_empty=True),
        "semantic_rationale": _string(
            raw.get("semantic_rationale", raw.get("rationale", "")),
            f"{field}.semantic_rationale",
            errors,
            allow_empty=True,
        ),
        "evidence": _normalize_evidence(
            raw.get("evidence", []), f"{field}.evidence", errors, required=True
        ),
    }


def _normalize_beat(raw: Any, index: int, errors: list[str]) -> dict[str, Any] | None:
    field = f"beats[{index}]"
    if not isinstance(raw, Mapping):
        errors.append(f"{field} must be an object")
        return None
    beat_id = _string(raw.get("beat_id", raw.get("id")), f"{field}.beat_id", errors)
    start_us = _time_us(raw, "start_us", errors, seconds_alias="start")
    if "duration_us" in raw:
        duration_us = _integer_us(raw["duration_us"], f"{field}.duration_us", errors)
    elif "end" in raw:
        duration_us = _time_us(raw, "end_us", errors, seconds_alias="end") - start_us
    else:
        errors.append(f"{field}.duration_us is required")
        duration_us = 0
    if start_us < 0 or duration_us <= 0:
        errors.append(f"{field} must have non-negative start and positive duration")
    pace = str(raw.get("pace", "medium")).strip().lower()
    if pace not in {"slow", "medium", "fast", "accent"}:
        errors.append(f"{field}.pace must be slow, medium, fast, or accent")
    return {
        "beat_id": beat_id,
        "title": _string(raw.get("title", beat_id), f"{field}.title", errors),
        "intent": _string(raw.get("intent", ""), f"{field}.intent", errors, allow_empty=True),
        "start_us": start_us,
        "duration_us": duration_us,
        "pace": pace,
    }


def _normalize_card(
    raw: Any,
    index: int,
    errors: list[str],
    *,
    output_fps: str,
) -> dict[str, Any] | None:
    field = f"cards[{index}]"
    if not isinstance(raw, Mapping):
        errors.append(f"{field} must be an object")
        return None
    card_id = _string(raw.get("card_id", raw.get("id")), f"{field}.card_id", errors)
    beat_id = _string(raw.get("beat_id"), f"{field}.beat_id", errors)
    input_id = _string(raw.get("input_id", raw.get("source_id")), f"{field}.input_id", errors)
    source_start_us = _time_us(raw, "source_start_us", errors, seconds_alias="source_in")
    if "source_duration_us" in raw:
        source_duration_us = _integer_us(
            raw["source_duration_us"], f"{field}.source_duration_us", errors
        )
    elif "source_out" in raw:
        source_duration_us = (
            _time_us(raw, "source_out_us", errors, seconds_alias="source_out") - source_start_us
        )
    else:
        errors.append(f"{field}.source_duration_us is required")
        source_duration_us = 0
    output_start_us = _time_us(
        raw, "output_start_us", errors, seconds_alias="timeline_start"
    )
    if "output_duration_us" in raw:
        output_duration_us = _integer_us(
            raw["output_duration_us"], f"{field}.output_duration_us", errors
        )
    elif "timeline_end" in raw:
        output_duration_us = (
            _time_us(raw, "timeline_end_us", errors, seconds_alias="timeline_end")
            - output_start_us
        )
    else:
        errors.append(f"{field}.output_duration_us is required")
        output_duration_us = 0

    if source_start_us < 0 or source_duration_us <= 0:
        errors.append(f"{field} must have non-negative source start and positive duration")
    if output_start_us < 0 or output_duration_us <= 0:
        errors.append(f"{field} must have non-negative output start and positive duration")
    try:
        speed = normalize_playback_speed(
            raw.get("speed", {"num": 1, "den": 1}),
            f"{field}.speed",
        )
    except ValidationError as exc:
        errors.extend(exc.errors)
        speed = {"num": 1, "den": 1}
    if not playback_duration_is_consistent(
        source_duration_us,
        output_duration_us,
        speed,
        output_fps=output_fps,
    ):
        errors.append(
            f"{field} source_duration_us, output_duration_us, and speed "
            "must agree within one output frame"
        )

    transition = str(raw.get("transition", "cut")).strip().lower()
    if transition not in {"cut", "fade", "dissolve"}:
        errors.append(f"{field}.transition must be cut, fade, or dissolve")
    transition_duration_us = _integer_us(
        raw.get("transition_duration_us", 0),
        f"{field}.transition_duration_us",
        errors,
    )
    if transition == "cut" and transition_duration_us != 0:
        errors.append(f"{field} cut transition duration must be zero")
    if transition in {"fade", "dissolve"} and transition_duration_us <= 0:
        errors.append(f"{field} fade/dissolve transition duration must be positive")
    if transition_duration_us >= output_duration_us:
        errors.append(f"{field} transition must be shorter than the card")
    crop_policy = str(raw.get("crop_policy", "fit")).strip().lower()
    if crop_policy not in {"fit", "fill", "letterbox", "pillarbox"}:
        errors.append(f"{field}.crop_policy is unsupported")

    raw_alternates = raw.get("alternates", raw.get("alternate", []))
    if isinstance(raw_alternates, Mapping):
        raw_alternates = [raw_alternates]
    if not isinstance(raw_alternates, list):
        errors.append(f"{field}.alternates must be an array")
        raw_alternates = []
    alternates = [
        alternate
        for alternate_index, alternate_raw in enumerate(raw_alternates)
        if (
            alternate := _normalize_alternate(
                alternate_raw,
                f"{field}.alternates[{alternate_index}]",
                errors,
                expected_duration_us=max(0, output_duration_us),
            )
        )
        is not None
    ]
    return {
        "card_id": card_id,
        "beat_id": beat_id,
        "input_id": input_id,
        "source_start_us": source_start_us,
        "source_duration_us": source_duration_us,
        "output_start_us": output_start_us,
        "output_duration_us": output_duration_us,
        "speed": speed,
        "crop_policy": crop_policy,
        "transition": transition,
        "transition_duration_us": transition_duration_us,
        "audio_treatment": _string(
            raw.get("audio_treatment", "music_only"),
            f"{field}.audio_treatment",
            errors,
        ),
        "caption": _string(raw.get("caption", ""), f"{field}.caption", errors, allow_empty=True),
        "semantic_rationale": _string(
            raw.get("semantic_rationale", raw.get("rationale", "")),
            f"{field}.semantic_rationale",
            errors,
            allow_empty=True,
        ),
        "evidence": _normalize_evidence(
            raw.get("evidence", []), f"{field}.evidence", errors, required=True
        ),
        "alternates": alternates,
    }


def validate_storyboard(
    data: Mapping[str, Any],
    *,
    strict_timeline: bool = True,
    output_fps: str = "30/1",
) -> dict[str, Any]:
    """Validate and normalize a storyboard into the v1.0 microsecond schema."""

    if not isinstance(data, Mapping):
        raise StoryboardValidationError(["storyboard must be an object"])
    errors: list[str] = []
    if "approvals" in data:
        errors.append("approval state must not be embedded; use approvals.jsonl")
    if data.get("schema_version") != STORYBOARD_SCHEMA_VERSION:
        errors.append(f'schema_version must equal "{STORYBOARD_SCHEMA_VERSION}"')
    try:
        output_frame_duration_us(output_fps)
    except ValueError:
        errors.append("output_fps must be a positive integer or fraction")
        output_fps = "30/1"

    title = _string(data.get("title", data.get("project_title")), "title", errors)
    summary = _string(data.get("summary", ""), "summary", errors, allow_empty=True)
    target_duration_us = _time_us(
        data, "target_duration_us", errors, seconds_alias="target_duration"
    )
    if target_duration_us <= 0 or target_duration_us > MAX_FINAL_DURATION_US:
        errors.append(
            f"target_duration_us must be > 0 and <= {MAX_FINAL_DURATION_US} (90 seconds)"
        )

    raw_beats = data.get("beats")
    if not isinstance(raw_beats, list) or not raw_beats:
        errors.append("beats must be a non-empty array")
        raw_beats = []
    beats = [
        beat
        for index, raw in enumerate(raw_beats)
        if (beat := _normalize_beat(raw, index, errors)) is not None
    ]
    beats.sort(key=lambda item: (item["start_us"], item["duration_us"], item["beat_id"]))

    raw_cards = data.get("cards", data.get("sequence"))
    if not isinstance(raw_cards, list) or not raw_cards:
        errors.append("cards must be a non-empty array")
        raw_cards = []
    cards = [
        card
        for index, raw in enumerate(raw_cards)
        if (
            card := _normalize_card(
                raw,
                index,
                errors,
                output_fps=output_fps,
            )
        )
        is not None
    ]
    cards.sort(
        key=lambda item: (item["output_start_us"], item["output_duration_us"], item["card_id"])
    )

    beat_ids = [beat["beat_id"] for beat in beats]
    duplicate_beats = sorted({value for value in beat_ids if beat_ids.count(value) > 1})
    if duplicate_beats:
        errors.append(f"beat ids must be unique: {', '.join(duplicate_beats)}")
    card_ids = [card["card_id"] for card in cards]
    duplicate_cards = sorted({value for value in card_ids if card_ids.count(value) > 1})
    if duplicate_cards:
        errors.append(f"card ids must be unique: {', '.join(duplicate_cards)}")

    beat_by_id = {beat["beat_id"]: beat for beat in beats}
    for index, card in enumerate(cards):
        beat = beat_by_id.get(card["beat_id"])
        if beat is None:
            errors.append(f"cards[{index}].beat_id does not reference a declared beat")
            continue
        beat_end = beat["start_us"] + beat["duration_us"]
        card_end = card["output_start_us"] + card["output_duration_us"]
        if card_end <= beat["start_us"] or card["output_start_us"] >= beat_end:
            errors.append(f"cards[{index}] does not overlap its narrative beat")

    if strict_timeline and beats:
        if beats[0]["start_us"] != 0:
            errors.append("beats must begin at 0us")
        for previous, current in zip(beats, beats[1:]):
            previous_end = previous["start_us"] + previous["duration_us"]
            if previous_end != current["start_us"]:
                errors.append("beats must form a contiguous non-overlapping timeline")
                break
        last_end = beats[-1]["start_us"] + beats[-1]["duration_us"]
        if last_end != target_duration_us:
            errors.append("beats must end at target_duration_us")

    if strict_timeline and cards:
        if cards[0]["output_start_us"] != 0:
            errors.append("cards must begin at 0us")
        for previous, current in zip(cards, cards[1:]):
            previous_end = (
                previous["output_start_us"]
                + previous["output_duration_us"]
                - previous["transition_duration_us"]
            )
            if previous_end != current["output_start_us"]:
                errors.append("cards must form a contiguous non-overlapping timeline")
                break
        last_end = cards[-1]["output_start_us"] + cards[-1]["output_duration_us"]
        if last_end != target_duration_us:
            errors.append("cards must end at target_duration_us")

    if errors:
        raise StoryboardValidationError(errors)
    return {
        "schema_version": STORYBOARD_SCHEMA_VERSION,
        "title": title,
        "summary": summary,
        "target_duration_us": target_duration_us,
        "beats": beats,
        "cards": cards,
    }


def _escape(value: Any) -> str:
    return html_module.escape(str(value), quote=True)


def _image_url(path: str, asset_root: str | os.PathLike[str] | None) -> str:
    image = Path(path)
    if asset_root is not None and not image.is_absolute():
        image = Path(asset_root) / image
    if image.is_absolute():
        return image.resolve().as_uri()
    return quote(image.as_posix(), safe="/.-_~")


def _evidence_html(
    evidence: Sequence[Mapping[str, Any]],
    *,
    asset_root: str | os.PathLike[str] | None,
) -> str:
    figures: list[str] = []
    for item in evidence:
        label = item.get("label") or f"Source {item['timecode']}"
        figures.append(
            '<figure class="evidence">'
            f'<img src="{_escape(_image_url(str(item["image"]), asset_root))}" '
            f'alt="Evidence at {_escape(item["timecode"])}" loading="lazy">'
            f"<figcaption>{_escape(label)} · {_escape(item['timecode'])}</figcaption>"
            "</figure>"
        )
    return "".join(figures)


def _alternate_html(
    alternates: Sequence[Mapping[str, Any]],
    *,
    asset_root: str | os.PathLike[str] | None,
) -> str:
    if not alternates:
        return '<p class="muted">No alternate selected.</p>'
    parts: list[str] = []
    for rank, alternate in enumerate(alternates, start=1):
        caption = alternate["caption"] or alternate["alternate_id"]
        source_end_us = alternate["source_start_us"] + alternate["source_duration_us"]
        parts.append(
            '<article class="alternate">'
            f"<h4>Alternate {rank}: {_escape(caption)}</h4>"
            f'<p><code>{_escape(alternate["input_id"])}</code> · '
            f'{_escape(format_timecode_us(alternate["source_start_us"]))} → '
            f'{_escape(format_timecode_us(source_end_us))}</p>'
            f'<p class="rationale">{_escape(alternate["semantic_rationale"])}</p>'
            f'<div class="strip">{_evidence_html(alternate["evidence"], asset_root=asset_root)}</div>'
            "</article>"
        )
    return "".join(parts)


_CSS = """
:root { color-scheme: light; font-family: Inter, ui-sans-serif, system-ui, sans-serif; }
* { box-sizing: border-box; }
body { margin: 0; background: #f2f1ed; color: #1d211e; }
main { max-width: 1180px; margin: 0 auto; padding: 32px 24px 80px; }
header { background: #18332b; color: #f8f5e9; padding: 28px; border-radius: 16px; }
h1, h2, h3, h4, p { margin-top: 0; }
.meta, .time-row { display: flex; flex-wrap: wrap; gap: 8px 16px; }
.beat { margin-top: 28px; }
.beat > h2 { border-bottom: 2px solid #18332b; padding-bottom: 8px; }
.card { background: white; border: 1px solid #d4d8d2; border-radius: 14px; margin: 16px 0; padding: 18px; }
.time-row { color: #45524d; font-size: 13px; }
.strip { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 10px; }
.evidence { margin: 0; background: #101713; color: white; border-radius: 9px; overflow: hidden; }
.evidence img { display: block; width: 100%; aspect-ratio: 16 / 9; object-fit: cover; }
.evidence figcaption { padding: 6px 8px; font-size: 12px; }
.rationale { color: #53615b; }
details { margin-top: 14px; border-top: 1px solid #d9ddd8; padding-top: 10px; }
summary { cursor: pointer; font-weight: 650; }
.alternate { margin-top: 12px; padding: 12px; border-radius: 10px; background: #f4f6f2; }
.muted { color: #738078; font-style: italic; }
code { font-size: 12px; }
""".strip()


def render_storyboard_html(
    data: Mapping[str, Any],
    *,
    asset_root: str | os.PathLike[str] | None = None,
    strict_timeline: bool = True,
    view_statuses: Mapping[str, str] | None = None,
    output_fps: str = "30/1",
) -> str:
    """Return deterministic storyboard HTML without approval authority.

    Optional ``view_statuses`` may display caller-provided lifecycle context. It
    is labelled non-authoritative and is never read from or written to the
    storyboard artifact.
    """

    storyboard = validate_storyboard(
        data,
        strict_timeline=strict_timeline,
        output_fps=output_fps,
    )
    cards_by_beat: dict[str, list[dict[str, Any]]] = {
        beat["beat_id"]: [] for beat in storyboard["beats"]
    }
    for card in storyboard["cards"]:
        cards_by_beat.setdefault(card["beat_id"], []).append(card)

    status_html = ""
    if view_statuses:
        statuses = ", ".join(
            f"{_escape(key)}: {_escape(value)}" for key, value in sorted(view_statuses.items())
        )
        status_html = f'<p class="muted">Non-authoritative status view — {statuses}</p>'

    sections: list[str] = []
    for beat in storyboard["beats"]:
        card_html: list[str] = []
        for position, card in enumerate(cards_by_beat.get(beat["beat_id"], []), start=1):
            caption = card["caption"] or card["card_id"]
            output_end_us = card["output_start_us"] + card["output_duration_us"]
            source_end_us = card["source_start_us"] + card["source_duration_us"]
            card_html.append(
                f'<article class="card" id="{_escape(card["card_id"])}">'
                f"<h3>{position}. {_escape(caption)}</h3>"
                '<div class="time-row">'
                f'<span>Timeline {_escape(format_timecode_us(card["output_start_us"]))} → '
                f'{_escape(format_timecode_us(output_end_us))}</span>'
                f'<span>Input <code>{_escape(card["input_id"])}</code> '
                f'{_escape(format_timecode_us(card["source_start_us"]))} → '
                f'{_escape(format_timecode_us(source_end_us))}</span>'
                f'<span>Speed: {_escape(card["speed"]["num"])}'
                f'/{_escape(card["speed"]["den"])}×</span>'
                f'<span>Transition: {_escape(card["transition"])}</span>'
                f'<span>Crop: {_escape(card["crop_policy"])}</span>'
                f'<span>Audio: {_escape(card["audio_treatment"])}</span>'
                "</div>"
                f'<p class="rationale">{_escape(card["semantic_rationale"])}</p>'
                f'<div class="strip">{_evidence_html(card["evidence"], asset_root=asset_root)}</div>'
                "<details><summary>Alternates</summary>"
                f'{_alternate_html(card["alternates"], asset_root=asset_root)}'
                "</details></article>"
            )
        beat_end_us = beat["start_us"] + beat["duration_us"]
        sections.append(
            f'<section class="beat" id="beat-{_escape(beat["beat_id"])}">'
            f"<h2>{_escape(beat['title'])}</h2>"
            '<div class="time-row">'
            f'<span>{_escape(format_timecode_us(beat["start_us"]))} → '
            f'{_escape(format_timecode_us(beat_end_us))}</span>'
            f'<span>Pace: {_escape(beat["pace"])}</span>'
            "</div>"
            f'<p>{_escape(beat["intent"])}</p>'
            + "".join(card_html)
            + "</section>"
        )

    title = _escape(storyboard["title"])
    return (
        "<!doctype html>\n"
        '<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{title} — Storyboard</title>\n<style>{_CSS}</style>\n</head>\n<body>\n<main>\n"
        "<header>"
        f"<h1>{title}</h1>"
        f'<p>{_escape(storyboard["summary"])}</p>'
        '<div class="meta">'
        f'<span>Target {_escape(format_timecode_us(storyboard["target_duration_us"]))}</span>'
        f'<span>{len(storyboard["cards"])} shots</span>'
        "</div>"
        f"{status_html}"
        "</header>"
        + "".join(sections)
        + "\n</main>\n</body>\n</html>\n"
    )


def write_storyboard_html(
    data: Mapping[str, Any],
    output_path: str | os.PathLike[str],
    *,
    asset_root: str | os.PathLike[str] | None = None,
    strict_timeline: bool = True,
    view_statuses: Mapping[str, str] | None = None,
    output_fps: str = "30/1",
) -> Path:
    """Validate and atomically write a deterministic HTML storyboard."""

    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    rendered = render_storyboard_html(
        data,
        asset_root=asset_root,
        strict_timeline=strict_timeline,
        view_statuses=view_statuses,
        output_fps=output_fps,
    )
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(rendered, encoding="utf-8")
    os.replace(temporary, output)
    return output


def load_storyboard(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Load a storyboard JSON object from disk."""

    source = Path(path)
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise StoryboardValidationError([f"invalid JSON in {source}: {exc}"]) from exc
    if not isinstance(payload, dict):
        raise StoryboardValidationError(["storyboard JSON root must be an object"])
    return payload


def save_normalized_storyboard(
    data: Mapping[str, Any],
    output_path: str | os.PathLike[str],
    *,
    strict_timeline: bool = True,
    output_fps: str = "30/1",
) -> Path:
    """Write canonical storyboard JSON; never copy lifecycle approval state."""

    normalized = validate_storyboard(
        data,
        strict_timeline=strict_timeline,
        output_fps=output_fps,
    )
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(
        json.dumps(normalized, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, output)
    return output


def build_parser() -> argparse.ArgumentParser:
    """Build the installed ``codex-video-storyboard`` command parser."""

    parser = argparse.ArgumentParser(
        description="Validate a storyboard JSON file and render deterministic HTML."
    )
    parser.add_argument("input", type=Path, help="Storyboard JSON artifact")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("storyboard.html"),
        help="HTML output path (default: storyboard.html)",
    )
    parser.add_argument(
        "--asset-root",
        type=Path,
        help="Root used to resolve relative evidence-frame paths",
    )
    parser.add_argument(
        "--normalized-output",
        type=Path,
        help="Optional canonical validated storyboard JSON output",
    )
    parser.add_argument(
        "--lenient-timeline",
        action="store_true",
        help="Validate fields but allow timeline gaps while drafting",
    )
    parser.add_argument(
        "--fps",
        default="30/1",
        help="Approved output FPS used for one-frame duration tolerance (default: 30/1)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the installed storyboard validation and rendering command."""

    args = build_parser().parse_args(argv)
    strict = not args.lenient_timeline
    try:
        storyboard = load_storyboard(args.input)
        output = write_storyboard_html(
            storyboard,
            args.output,
            asset_root=args.asset_root,
            strict_timeline=strict,
            output_fps=args.fps,
        )
        if args.normalized_output is not None:
            save_normalized_storyboard(
                storyboard,
                args.normalized_output,
                strict_timeline=strict,
                output_fps=args.fps,
            )
    except (OSError, StoryboardValidationError) as exc:
        print(f"storyboard failed: {exc}", file=sys.stderr)
        return 2
    print(output)
    return 0


__all__ = [
    "MAX_FINAL_DURATION_US",
    "STORYBOARD_SCHEMA",
    "STORYBOARD_SCHEMA_VERSION",
    "StoryboardValidationError",
    "build_parser",
    "format_timecode",
    "format_timecode_us",
    "load_storyboard",
    "main",
    "render_storyboard_html",
    "save_normalized_storyboard",
    "seconds_to_us",
    "validate_storyboard",
    "write_storyboard_html",
]
