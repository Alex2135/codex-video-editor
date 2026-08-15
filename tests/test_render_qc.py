from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from codex_video_editor.models import (
    ValidationError,
    validate_timeline as validate_timeline_model,
)
from codex_video_editor.project import initialize_project, register_input
from codex_video_editor.render import (
    _usable_loudness_measurement,
    calculate_crop,
    _filtergraph_file_args,
    RenderError,
    RenderProfile,
    compile_filtergraph,
    profile_for,
    validate_timeline,
)


def test_silent_loudness_measurement_bypasses_invalid_second_pass() -> None:
    measurement = {
        "input_i": "-inf",
        "input_lra": "0.00",
        "input_tp": "-inf",
        "input_thresh": "-70.00",
        "target_offset": "inf",
    }

    assert _usable_loudness_measurement(measurement) is None


def test_finite_loudness_measurement_is_preserved() -> None:
    measurement = {
        "input_i": "-20.0",
        "input_lra": "2.0",
        "input_tp": "-3.0",
        "input_thresh": "-30.0",
        "target_offset": "0.1",
    }

    assert _usable_loudness_measurement(measurement) == measurement

def timeline(*, transition: dict | None = None) -> dict:
    return {
        "schema_version": "1.0",
        "time_unit": "microseconds",
        "revision": "r0001",
        "tracks": [
            {
                "id": "v1",
                "kind": "video",
                "clips": [
                    {
                        "id": "clip-1",
                        "input_id": "video-source",
                        "source_start_us": 0,
                        "source_duration_us": 2_000_000,
                        "timeline_start_us": 0,
                        "speed": {"num": 1, "den": 1},
                        "transition_out": transition or {"type": "cut", "duration_us": 0},
                        "transform": {"mode": "contain"},
                    }
                ],
            },
            {
                "id": "music",
                "kind": "music",
                "clips": [
                    {
                        "id": "music-1",
                        "input_id": "music-source",
                        "source_start_us": 0,
                        "source_duration_us": 2_000_000,
                        "timeline_start_us": 0,
                    }
                ],
            },
        ],
        "mix": {"target_lufs": -14, "true_peak_dbtp": -1},
    }


def test_validate_timeline_rejects_speed_change_without_output_duration(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    initialize_project(
        project,
        {
            "idea": "test",
            "audience": "test viewers",
            "tone": "neutral",
            "ordering_constraints": [],
            "moments": {"required": [], "forbidden": []},
            "plot": ["opening"],
            "deliverable": {
                "target_duration_us": 2_000_000,
                "width": 1920,
                "height": 1080,
                "aspect_ratio": "16:9",
                "fps": "30/1",
            },
        },
    )
    video = tmp_path / "source.mp4"
    music = tmp_path / "music.wav"
    video.touch()
    music.touch()
    register_input(
        project,
        video,
        kind="video",
        input_id="video-source",
        source_audio="mute",
        probe={"duration_us": 2_000_000},
    )
    register_input(
        project,
        music,
        kind="audio",
        input_id="music-source",
        audio_role="music",
        probe={"duration_us": 2_000_000},
    )
    data = timeline()
    data["tracks"][0]["clips"][0]["speed"] = {"num": 2, "den": 1}

    with pytest.raises(RenderError, match="speed"):
        validate_timeline(data, project)


def test_timeline_speed_is_explicit_rational_and_defaults_to_identity() -> None:
    legacy = timeline()
    legacy_clip = legacy["tracks"][0]["clips"][0]
    legacy_clip.pop("speed")
    normalized = validate_timeline_model(legacy, output_fps="30/1")
    normalized_clip = normalized["tracks"][0]["clips"][0]
    assert normalized_clip["speed"] == {"num": 1, "den": 1}
    assert normalized_clip["output_duration_us"] == 2_000_000



@pytest.mark.parametrize(
    ("source_duration_us", "output_duration_us", "speed"),
    [
        (7_000_000, 2_000_000, {"num": 7, "den": 2}),
        (6_000_000, 2_000_000, {"num": 3, "den": 1}),
        (5_000_000, 1_000_000, {"num": 5, "den": 1}),
    ],
)
def test_timeline_accepts_benchmark_speeds(
    source_duration_us: int,
    output_duration_us: int,
    speed: dict,
) -> None:
    data = timeline()
    data["tracks"][0]["clips"][0].update(
        {
            "source_duration_us": source_duration_us,
            "output_duration_us": output_duration_us,
            "speed": speed,
        }
    )
    assert validate_timeline_model(data, output_fps="30/1")


@pytest.mark.parametrize(
    ("speed", "match"),
    [
        ({"num": 2, "den": 2}, "reduced"),
        ({"num": 1, "den": 5}, "at least 1/4"),
        ({"num": 9, "den": 1}, "not exceed 8/1"),
        ({"num": 0, "den": 1}, "must be >= 1"),
    ],
)
def test_timeline_rejects_invalid_speed_ratios(speed: dict, match: str) -> None:
    data = timeline()
    data["tracks"][0]["clips"][0].update(
        {"speed": speed, "output_duration_us": 1_000_000}
    )
    with pytest.raises(ValidationError, match=match):
        validate_timeline_model(data, output_fps="30/1")


def test_timeline_speed_duration_tolerance_is_one_output_frame() -> None:
    data = timeline()
    clip = data["tracks"][0]["clips"][0]
    clip.update(
        {
            "source_duration_us": 1_750_000,
            "output_duration_us": 500_000 + 33_334,
            "speed": {"num": 7, "den": 2},
        }
    )
    validate_timeline_model(data, output_fps="30/1")
    clip["output_duration_us"] += 1
    with pytest.raises(ValidationError, match="within one output frame"):
        validate_timeline_model(data, output_fps="30/1")


def test_compile_filtergraph_applies_video_speed_without_source_audio(
    tmp_path: Path,
) -> None:
    video = tmp_path / "source.mp4"
    music = tmp_path / "music.wav"
    video.touch()
    music.touch()
    data = timeline()
    clip = data["tracks"][0]["clips"][0]
    clip.update(
        {
            "source_duration_us": 1_750_000,
            "output_duration_us": 500_000,
            "speed": {"num": 7, "den": 2},
        }
    )
    _, graph, _, _ = compile_filtergraph(
        data,
        RenderProfile("preview", 640, 360, "2M"),
        "30/1",
        input_paths={"video-source": video, "music-source": music},
        normalization=None,
    )

    assert "setpts=(PTS-STARTPTS)*2/7" in graph
    assert "trim=duration=0.500000" in graph
    assert "apad=whole_dur=0.500000" in graph
    assert "[0:a" not in graph


def test_compile_filtergraph_has_ducking_and_two_pass_normalization(tmp_path: Path) -> None:
    video = tmp_path / "source.mp4"
    music = tmp_path / "music.wav"
    voiceover = tmp_path / "voiceover.wav"
    for source in (video, music, voiceover):
        source.touch()
    data = timeline()
    data["tracks"].append(
        {
            "id": "vo",
            "kind": "voiceover",
            "clips": [
                {
                    "id": "vo-1",
                    "input_id": "voiceover-source",
                    "source_start_us": 0,
                    "source_duration_us": 1_000_000,
                    "timeline_start_us": 0,
                }
            ],
        }
    )
    measurement = {
        "input_i": "-20.0",
        "input_lra": "2.0",
        "input_tp": "-3.0",
        "input_thresh": "-30.0",
        "target_offset": "0.1",
    }
    _, graph, _, _ = compile_filtergraph(
        data,
        RenderProfile("master", 1920, 1080, "8M"),
        "30",
        input_paths={
            "video-source": video,
            "music-source": music,
            "voiceover-source": voiceover,
        },
        normalization=measurement,
    )

    assert (
        "[voiceover_mix]asplit=2[voiceover_sidechain_input][voiceover_program]"
        in graph
    )
    assert (
        "[voiceover_sidechain_input]apad=whole_dur=2.000000,"
        "atrim=duration=2.000000[voiceover_sidechain]" in graph
    )
    assert "[music_mix][voiceover_sidechain]sidechaincompress" in graph
    assert "[ducked_music][voiceover_program]amix" in graph
    assert "sidechaincompress" in graph
    assert "measured_I=-20.0" in graph
    assert "format=yuv420p" in graph
    assert "setpts=(PTS-STARTPTS)*1/1" not in graph
    assert "setpts=PTS-STARTPTS" in graph


def test_compile_filtergraph_builds_exact_dissolve_overlap(tmp_path: Path) -> None:
    first = tmp_path / "first.mp4"
    second = tmp_path / "second.mp4"
    music = tmp_path / "music.wav"
    for source in (first, second, music):
        source.touch()
    data = timeline(
        transition={"type": "dissolve", "duration_us": 500_000}
    )
    data["tracks"][0]["clips"][0].update(
        {
            "source_duration_us": 4_000_000,
            "output_duration_us": 2_000_000,
            "speed": {"num": 2, "den": 1},
        }
    )
    data["tracks"][0]["clips"].append(
        {
            "id": "clip-2",
            "input_id": "video-source-2",
            "source_start_us": 0,
            "source_duration_us": 6_000_000,
            "output_duration_us": 2_000_000,
            "timeline_start_us": 1_500_000,
            "speed": {"num": 3, "den": 1},
            "transition_out": {"type": "cut", "duration_us": 0},
            "transform": {"mode": "contain"},
        }
    )
    _, graph, _, _ = compile_filtergraph(
        data,
        RenderProfile("preview", 1280, 720, "2M"),
        "30/1",
        input_paths={
            "video-source": first,
            "video-source-2": second,
            "music-source": music,
        },
        normalization=None,
    )

    assert "xfade=transition=fade:duration=0.500000:offset=1.500000" in graph
    assert "apad=whole_dur=3.500000" in graph
    assert "setpts=(PTS-STARTPTS)*1/2" in graph
    assert "setpts=(PTS-STARTPTS)*1/3" in graph


def test_preview_profile_preserves_portrait_shape() -> None:
    brief = {"deliverable": {"width": 1080, "height": 1920}}
    profile = profile_for(brief, "preview")
    assert profile.width == 720
    assert profile.height == 1280


def test_master_profile_rejects_oversize_square() -> None:
    brief = {"deliverable": {"width": 1920, "height": 1920}}
    with pytest.raises(RenderError, match="1080p"):
        profile_for(brief, "master")


def test_crop_calculation_honors_focal_anchor() -> None:
    left = calculate_crop(1920, 1080, 1080, 1920, focal_x=0.0)
    right = calculate_crop(1920, 1080, 1080, 1920, focal_x=1.0)

    assert left["scaled_height"] == 1920
    assert left["crop_x"] == 0
    assert right["crop_x"] == right["scaled_width"] - 1080


def test_filtergraph_file_option_tracks_ffmpeg_cli_generation(tmp_path: Path) -> None:
    graph = tmp_path / "graph.ffgraph"
    graph.write_text("[0:v]null[vout]", encoding="utf-8")

    with patch(
        "codex_video_editor.render._ffmpeg_version",
        return_value="ffmpeg version 6.1.2 Copyright",
    ):
        assert _filtergraph_file_args("ffmpeg", graph) == [
            "-filter_complex_script",
            str(graph),
        ]
    with patch(
        "codex_video_editor.render._ffmpeg_version",
        return_value="ffmpeg version 9.0 Copyright",
    ):
        assert _filtergraph_file_args("ffmpeg", graph) == [
            "-/filter_complex",
            str(graph),
        ]
    with patch("codex_video_editor.render._ffmpeg_version", return_value=None):
        assert _filtergraph_file_args("ffmpeg", graph) == [
            "-filter_complex",
            "[0:v]null[vout]",
        ]
