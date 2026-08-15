from __future__ import annotations

import array
import json
import math
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from codex_video_editor.analyze import (
    MediaValidationError,
    analyze_signals,
    main as analyze_main,
    probe_media,
)
from codex_video_editor.common import load_json, sha256_file, write_json
from codex_video_editor.models import validate_timeline as validate_timeline_model
from codex_video_editor.project import (
    approval_status,
    approve_gate,
    delivery_readiness,
    initialize_project,
    load_revision_brief,
    master_eligibility,
    new_revision,
    put_artifact,
    record_editorial_review,
    register_input,
    verify_project,
)
from codex_video_editor.qc import run_qc
from codex_video_editor.render import (
    RenderError,
    RenderProfile,
    compile_filtergraph,
    render,
)
from tools.generate_fixtures import generate_fixtures


def _ffmpeg_ready() -> bool:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if ffmpeg is None or ffprobe is None:
        return False
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-encoders"],
        capture_output=True,
        check=False,
        text=True,
    )
    return result.returncode == 0 and "libx264" in result.stdout and " aac " in result.stdout


pytestmark = pytest.mark.skipif(
    not _ffmpeg_ready(), reason="integration tests require FFmpeg with libx264 and AAC"
)


@pytest.fixture(scope="module")
def media_fixtures(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("synthetic-media")
    generate_fixtures(directory)
    return directory


def _probe(path: Path) -> dict:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,width,height,avg_frame_rate,start_time,duration",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        check=False,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _make_tone(path: Path, *, frequency: int, duration: int, volume: float) -> None:
    result = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={frequency}:sample_rate=48000:duration={duration}",
            "-af",
            f"volume={volume}",
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(path),
        ],
        capture_output=True,
        check=False,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def _render_graph_audio(
    timeline: dict,
    input_paths: dict[str, Path],
    output: Path,
) -> str:
    inputs, graph, video_label, audio_label = compile_filtergraph(
        timeline,
        RenderProfile("preview", 640, 360, "2M"),
        "30/1",
        input_paths=input_paths,
        normalization=None,
    )
    args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
    for source in inputs:
        args.extend(["-i", str(source)])
    graph = f"{graph};[{video_label}]nullsink"
    args.extend(
        [
            "-filter_complex",
            graph,
            "-map",
            f"[{audio_label}]",
            "-f",
            "s16le",
            "-c:a",
            "pcm_s16le",
            "-ar",
            "48000",
            "-ac",
            "2",
            str(output),
        ]
    )
    result = subprocess.run(args, capture_output=True, check=False, text=True)
    assert result.returncode == 0, result.stderr
    return graph


def _left_channel_pcm(path: Path) -> array.array[int]:
    samples: array.array[int] = array.array("h")
    samples.frombytes(path.read_bytes())
    if sys.byteorder == "big":
        samples.byteswap()
    return samples[0::2]


def _tone_amplitude(
    samples: array.array[int], frequency: int, start: float, end: float
) -> float:
    sample_rate = 48_000
    first = round(start * sample_rate)
    last = round(end * sample_rate)
    window = samples[first:last]
    angular_step = 2 * math.pi * frequency / sample_rate
    real = sum(value * math.cos(angular_step * index) for index, value in enumerate(window))
    imaginary = sum(
        value * math.sin(angular_step * index) for index, value in enumerate(window)
    )
    return 2 * math.hypot(real, imaginary) / (len(window) * 32_768)


def test_synthetic_catalog_covers_v1_media_edge_cases(media_fixtures: Path) -> None:
    manifest = load_json(media_fixtures / "fixture-manifest.json")
    names = {item["name"] for item in manifest["assets"]}
    assert names == {
        "av_drift.mp4",
        "black_and_frozen.mp4",
        "corrupt_input.mp4",
        "landscape_24fps.mp4",
        "music.wav",
        "portrait_30fps.mp4",
        "selective_ambience.mp4",
        "silence.wav",
        "silent_video.mp4",
        "voiceover.wav",
    }

    landscape = _probe(media_fixtures / "landscape_24fps.mp4")["streams"][0]
    portrait = _probe(media_fixtures / "portrait_30fps.mp4")["streams"][0]
    assert (landscape["width"], landscape["height"], landscape["avg_frame_rate"]) == (
        640,
        360,
        "24/1",
    )
    assert (portrait["width"], portrait["height"], portrait["avg_frame_rate"]) == (
        360,
        640,
        "30/1",
    )

    drift_streams = _probe(media_fixtures / "av_drift.mp4")["streams"]
    video = next(item for item in drift_streams if item["codec_type"] == "video")
    audio = next(item for item in drift_streams if item["codec_type"] == "audio")
    assert float(audio["start_time"]) - float(video["start_time"]) > 0.05

    corrupt = subprocess.run(
        ["ffprobe", "-v", "error", str(media_fixtures / "corrupt_input.mp4")],
        capture_output=True,
        check=False,
    )
    assert corrupt.returncode != 0
    with pytest.raises(MediaValidationError):
        probe_media(media_fixtures / "corrupt_input.mp4")

    anomaly_path = media_fixtures / "black_and_frozen.mp4"
    anomaly_probe = probe_media(anomaly_path)
    anomaly_signals = analyze_signals(anomaly_path, anomaly_probe)
    assert anomaly_signals["video"]["black_intervals"]
    assert anomaly_signals["video"]["freeze_intervals"]


def test_real_ffmpeg_renders_approved_rational_speeds_and_refuses_overwrite(
    tmp_path: Path,
) -> None:
    source = tmp_path / "speed-source.mp4"
    generated = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=30:duration=8",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=880:sample_rate=48000:duration=8",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(source),
        ],
        capture_output=True,
        check=False,
        text=True,
    )
    assert generated.returncode == 0, generated.stderr

    speed_specs = [
        ("speed-7-2", 7_000_000, 2_000_000, {"num": 7, "den": 2}),
        ("speed-3-1", 6_000_000, 2_000_000, {"num": 3, "den": 1}),
        ("speed-5-1", 5_000_000, 1_000_000, {"num": 5, "den": 1}),
    ]
    clips = []
    timeline_start_us = 0
    for clip_id, source_duration_us, output_duration_us, speed in speed_specs:
        clips.append(
            {
                "id": clip_id,
                "storyboard_card_id": clip_id,
                "input_id": "camera-a",
                "source_start_us": 0,
                "source_duration_us": source_duration_us,
                "output_duration_us": output_duration_us,
                "timeline_start_us": timeline_start_us,
                "speed": speed,
                "transition_out": {"type": "cut", "duration_us": 0},
                "transform": {"mode": "contain"},
            }
        )
        timeline_start_us += output_duration_us
    timeline = validate_timeline_model(
        {
            "schema_version": "1.0",
            "time_unit": "microseconds",
            "revision": "r0001",
            "tracks": [{"id": "video", "kind": "video", "clips": clips}],
        },
        known_inputs={
            "camera-a": {
                "kind": "video",
                "source_audio": "mute",
                "probe": {"duration_us": 8_000_000, "audio_streams": 1},
            }
        },
        output_fps="30/1",
    )
    inputs, graph, video_label, audio_label = compile_filtergraph(
        timeline,
        RenderProfile("preview", 320, 180, "1M", "96k"),
        "30/1",
        input_paths={"camera-a": source},
        normalization=None,
    )
    assert "setpts=(PTS-STARTPTS)*2/7" in graph
    assert "setpts=(PTS-STARTPTS)*1/3" in graph
    assert "setpts=(PTS-STARTPTS)*1/5" in graph
    assert ":a:0]" not in graph

    output = tmp_path / "speed-output.mp4"
    args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n"]
    for input_path in inputs:
        args.extend(["-i", str(input_path)])
    args.extend(
        [
            "-filter_complex",
            graph,
            "-map",
            f"[{video_label}]",
            "-map",
            f"[{audio_label}]",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-r",
            "30/1",
            "-c:a",
            "aac",
            "-shortest",
            str(output),
        ]
    )
    rendered = subprocess.run(
        args,
        capture_output=True,
        check=False,
        text=True,
    )
    assert rendered.returncode == 0, rendered.stderr
    video = next(
        stream
        for stream in _probe(output)["streams"]
        if stream["codec_type"] == "video"
    )
    assert abs(float(video["duration"]) - 5.0) <= 1 / 30

    output_digest = sha256_file(output)
    refused = subprocess.run(args, capture_output=True, check=False, text=True)
    assert "exists" in refused.stderr.lower()
    assert sha256_file(output) == output_digest


def test_voiceover_ducking_keeps_program_audio_and_ignores_muted_source_audio(
    media_fixtures: Path, tmp_path: Path
) -> None:
    music = tmp_path / "music.wav"
    voiceover = tmp_path / "voiceover.wav"
    _make_tone(music, frequency=400, duration=4, volume=2.0)
    _make_tone(voiceover, frequency=1_000, duration=1, volume=4.0)
    timeline = {
        "schema_version": "1.0",
        "time_unit": "microseconds",
        "revision": "r0001",
        "tracks": [
            {
                "id": "video",
                "kind": "video",
                "clips": [
                    {
                        "id": "card-1",
                        "storyboard_card_id": "card-1",
                        "input_id": "camera-a",
                        "source_start_us": 0,
                        "source_duration_us": 4_000_000,
                        "timeline_start_us": 0,
                        "speed": {"num": 1, "den": 1},
                        "transition_out": {"type": "cut", "duration_us": 0},
                        "transform": {"mode": "contain"},
                    }
                ],
            },
            {
                "id": "music",
                "kind": "music",
                "clips": [
                    {
                        "id": "music-bed",
                        "input_id": "music-a",
                        "source_start_us": 0,
                        "source_duration_us": 4_000_000,
                        "timeline_start_us": 0,
                    }
                ],
            },
            {
                "id": "voiceover",
                "kind": "voiceover",
                "clips": [
                    {
                        "id": "voiceover-1",
                        "input_id": "voiceover-a",
                        "source_start_us": 0,
                        "source_duration_us": 1_000_000,
                        "timeline_start_us": 1_500_000,
                    }
                ],
            },
        ],
    }
    common_inputs = {
        "music-a": {
            "kind": "audio",
            "audio_role": "music",
            "probe": {"duration_us": 4_000_000},
        },
        "voiceover-a": {
            "kind": "audio",
            "audio_role": "voiceover",
            "probe": {"duration_us": 1_000_000},
        },
    }
    silent_inputs = {
        "camera-a": {
            "kind": "video",
            "source_audio": "mute",
            "probe": {"duration_us": 4_000_000, "audio_streams": 0},
        },
        **common_inputs,
    }
    audio_bearing_inputs = {
        "camera-a": {
            "kind": "video",
            "source_audio": "mute",
            "probe": {"duration_us": 4_000_000, "audio_streams": 1},
        },
        **common_inputs,
    }
    validate_timeline_model(timeline, known_inputs=silent_inputs)
    validate_timeline_model(timeline, known_inputs=audio_bearing_inputs)

    silent_pcm = tmp_path / "silent-picture.pcm"
    muted_pcm = tmp_path / "muted-source-audio.pcm"
    graph = _render_graph_audio(
        timeline,
        {
            "camera-a": media_fixtures / "landscape_24fps.mp4",
            "music-a": music,
            "voiceover-a": voiceover,
        },
        silent_pcm,
    )
    _render_graph_audio(
        timeline,
        {
            "camera-a": media_fixtures / "selective_ambience.mp4",
            "music-a": music,
            "voiceover-a": voiceover,
        },
        muted_pcm,
    )

    assert (
        "[voiceover_mix]asplit=2[voiceover_sidechain_input][voiceover_program]"
        in graph
    )
    silent_samples = _left_channel_pcm(silent_pcm)
    muted_samples = _left_channel_pcm(muted_pcm)
    stable_frames = round(3.5 * 48_000)
    assert len(silent_samples) >= stable_frames
    assert len(muted_samples) >= stable_frames
    assert muted_samples[:stable_frames] == silent_samples[:stable_frames]

    music_before = _tone_amplitude(silent_samples, 400, 0.8, 1.2)
    music_during = _tone_amplitude(silent_samples, 400, 1.8, 2.2)
    music_after = _tone_amplitude(silent_samples, 400, 3.2, 3.6)
    voiceover_before = _tone_amplitude(silent_samples, 1_000, 0.8, 1.2)
    voiceover_during = _tone_amplitude(silent_samples, 1_000, 1.8, 2.2)

    assert music_during < music_before * 0.5
    assert music_after == pytest.approx(music_before, rel=0.02)
    assert voiceover_before < 0.001
    assert voiceover_during > 0.2


def _semantic_draft(index: dict) -> dict:
    annotations: list[dict] = []
    for source in index["sources"]:
        for candidate in source["candidates"]:
            start_us = round(float(candidate["start"]) * 1_000_000)
            end_us = round(float(candidate["end"]) * 1_000_000)
            evidence_us = round(float(candidate["temporal_strip"][0]) * 1_000_000)
            annotations.append(
                {
                    "input_id": source["input_id"],
                    "candidate_id": candidate["id"],
                    "subject": "A moving synthetic test pattern",
                    "action": "changes continuously across the frame",
                    "place": "a generated integration-test scene",
                    "mood": "energetic",
                    "camera_behavior": "locked-off test framing",
                    "continuity_anchors": ["test pattern", "continuous motion"],
                    "usable_source_start_us": start_us,
                    "usable_source_duration_us": end_us - start_us,
                    "confidence": 1.0,
                    "evidence_timecodes_us": [evidence_us],
                }
            )
    return {"schema_version": "1.0", "annotations": annotations}


def _narrative(index_sha256: str, candidate_id: str) -> dict:
    def alternative(identifier: str, title: str, ranges: list[tuple[int, int]]) -> dict:
        beats = []
        for index, (source_start_us, timeline_start_us) in enumerate(ranges, 1):
            beats.append(
                {
                    "beat_id": f"{identifier}-{index}",
                    "purpose": f"Advance {title.lower()} beat {index} with observed motion.",
                    "start_us": timeline_start_us,
                    "duration_us": 2_000_000,
                    "duration_range_us": {
                        "min_us": 1_500_000,
                        "max_us": 2_500_000,
                    },
                    "emotional_energy": "building" if index == 1 else "resolved",
                    "audio_treatment": "music, voiceover, and selective ambience",
                    "evidence": [
                        {
                            "input_id": "camera-a",
                            "candidate_id": candidate_id,
                            "source_start_us": source_start_us,
                            "source_duration_us": 2_000_000,
                        }
                    ],
                }
            )
        return {
            "alternative_id": identifier,
            "title": title,
            "summary": f"{title} using only indexed source action.",
            "beats": beats,
        }

    return {
        "schema_version": "1.0",
        "revision": "r0001",
        "analysis_index_sha256": index_sha256,
        "selected_alternative_id": "linear",
        "alternatives": [
            alternative("linear", "Linear build", [(0, 0), (2_000_000, 2_000_000)]),
            alternative("reverse", "Result-first build", [(2_000_000, 0), (0, 2_000_000)]),
        ],
    }


def _storyboard(index: dict) -> dict:
    video_source = next(source for source in index["sources"] if source["input_id"] == "camera-a")
    candidate = video_source["candidates"][0]
    frames = sorted(candidate["evidence_frames"], key=lambda item: item["source_time"])
    first = frames[0]
    last = frames[-1]

    def evidence(frame: dict) -> list[dict]:
        return [
            {
                "image": f"{video_source['cache_dir']}/{frame['path']}",
                "source_time_us": round(float(frame["source_time"]) * 1_000_000),
                "label": "Analyzer-selected representative",
            }
        ]

    return {
        "schema_version": "1.0",
        "title": "Integration montage",
        "summary": "A two-shot music-led technical fixture.",
        "target_duration_us": 4_000_000,
        "beats": [
            {
                "beat_id": "linear-1",
                "title": "Build",
                "intent": "Establish continuous motion.",
                "start_us": 0,
                "duration_us": 2_000_000,
                "pace": "medium",
            },
            {
                "beat_id": "linear-2",
                "title": "Resolve",
                "intent": "Complete the observed action.",
                "start_us": 2_000_000,
                "duration_us": 2_000_000,
                "pace": "fast",
            },
        ],
        "cards": [
            {
                "card_id": "card-1",
                "beat_id": "linear-1",
                "input_id": "camera-a",
                "source_start_us": 0,
                "source_duration_us": 2_000_000,
                "output_start_us": 0,
                "output_duration_us": 2_000_000,
                "crop_policy": "fit",
                "transition": "cut",
                "transition_duration_us": 0,
                "audio_treatment": "music with selective ambience",
                "semantic_rationale": "The opening half establishes continuous motion.",
                "evidence": evidence(first),
                "alternates": [],
            },
            {
                "card_id": "card-2",
                "beat_id": "linear-2",
                "input_id": "camera-a",
                "source_start_us": 2_000_000,
                "source_duration_us": 2_000_000,
                "output_start_us": 2_000_000,
                "output_duration_us": 2_000_000,
                "crop_policy": "fit",
                "transition": "cut",
                "transition_duration_us": 0,
                "audio_treatment": "voiceover priority with music ducking",
                "semantic_rationale": "The closing half completes the indexed action.",
                "evidence": evidence(last),
                "alternates": [],
            },
        ],
    }


def _timeline() -> dict:
    return {
        "schema_version": "1.0",
        "time_unit": "microseconds",
        "revision": "r0001",
        "tracks": [
            {
                "id": "video",
                "kind": "video",
                "clips": [
                    {
                        "id": "card-1",
                        "storyboard_card_id": "card-1",
                        "input_id": "camera-a",
                        "source_start_us": 0,
                        "source_duration_us": 2_000_000,
                        "timeline_start_us": 0,
                        "speed": {"num": 1, "den": 1},
                        "transition_out": {"type": "cut", "duration_us": 0},
                        "transform": {"mode": "contain"},
                    },
                    {
                        "id": "card-2",
                        "storyboard_card_id": "card-2",
                        "input_id": "camera-a",
                        "source_start_us": 2_000_000,
                        "source_duration_us": 2_000_000,
                        "timeline_start_us": 2_000_000,
                        "speed": {"num": 1, "den": 1},
                        "transition_out": {"type": "cut", "duration_us": 0},
                        "transform": {"mode": "contain"},
                    },
                ],
            },
            {
                "id": "music",
                "kind": "music",
                "clips": [
                    {
                        "id": "music-bed",
                        "input_id": "music-a",
                        "source_start_us": 0,
                        "source_duration_us": 4_000_000,
                        "timeline_start_us": 0,
                        "gain_db": -3.0,
                    }
                ],
            },
            {
                "id": "voiceover",
                "kind": "voiceover",
                "clips": [
                    {
                        "id": "voiceover-1",
                        "input_id": "voiceover-a",
                        "source_start_us": 0,
                        "source_duration_us": 2_000_000,
                        "timeline_start_us": 1_000_000,
                    }
                ],
            },
            {
                "id": "ambience",
                "kind": "ambience",
                "clips": [
                    {
                        "id": "ambience-1",
                        "input_id": "camera-a",
                        "source_start_us": 0,
                        "source_duration_us": 4_000_000,
                        "timeline_start_us": 0,
                        "gain_db": -12.0,
                        "fade_in_us": 50_000,
                        "fade_out_us": 50_000,
                    }
                ],
            },
        ],
        "mix": {"target_lufs": -14.0, "true_peak_dbtp": -1.0},
    }


def test_real_analysis_render_gates_and_qc(
    media_fixtures: Path, tmp_path: Path
) -> None:
    project = tmp_path / "integration-project"
    initialize_project(
        project,
        {
            "idea": "Motion builds into a concise technical reveal.",
            "audience": "integration test reviewers",
            "tone": "energetic and precise",
            "ordering_constraints": ["preserve continuous source action"],
            "moments": {"required": ["motion"], "forbidden": ["black frames"]},
            "plot": ["establish movement", "resolve movement"],
            "deliverable": {
                "target_duration_us": 4_000_000,
                "max_duration_us": 4_000_000,
                "width": 640,
                "height": 360,
                "aspect_ratio": "16:9",
                "fps": "30/1",
                "audio_hz": 48_000,
            },
        },
    )
    register_input(
        project,
        media_fixtures / "selective_ambience.mp4",
        kind="video",
        input_id="camera-a",
        source_audio="required",
    )
    register_input(
        project,
        media_fixtures / "music.wav",
        kind="audio",
        input_id="music-a",
        audio_role="music",
    )
    register_input(
        project,
        media_fixtures / "voiceover.wav",
        kind="audio",
        input_id="voiceover-a",
        audio_role="voiceover",
    )

    pending_path = project / "analysis-pending.json"
    analysis_args = [
        str(project),
        "--no-scenedetect",
        "--no-librosa",
        "--max-sample-frames",
        "20",
    ]
    assert analyze_main([*analysis_args, "--output", str(pending_path)]) == 0
    pending = load_json(pending_path)
    assert pending["semantic_annotations"]["status"] == "pending"
    assert "project" not in pending
    for source in pending["sources"]:
        assert not Path(source["cache_dir"]).is_absolute()

    semantic_path = project / "semantic-draft.json"
    write_json(semantic_path, _semantic_draft(pending))
    complete_path = project / "analysis-complete.json"
    assert (
        analyze_main(
            [
                *analysis_args,
                "--semantic-annotations",
                str(semantic_path),
                "--output",
                str(complete_path),
            ]
        )
        == 0
    )
    complete = load_json(complete_path)
    assert complete["semantic_annotations"]["status"] == "complete"
    index_descriptor = put_artifact(
        project, "r0001", "analysis-index", complete
    )

    video_source = next(
        source for source in complete["sources"] if source["input_id"] == "camera-a"
    )
    candidate_id = video_source["candidates"][0]["id"]
    put_artifact(
        project,
        "r0001",
        "narrative",
        _narrative(index_descriptor["sha256"], candidate_id),
    )
    approve_gate(project, "r0001", "narrative", actor="integration-reviewer")
    put_artifact(project, "r0001", "storyboard", _storyboard(complete))
    approve_gate(project, "r0001", "storyboard", actor="integration-reviewer")
    put_artifact(project, "r0001", "timeline", _timeline())

    with pytest.raises(RenderError, match="rough_cut"):
        render(project, "r0001", "master", dry_run=True)

    preview_lock = render(project, "r0001", "preview")
    assert preview_lock["output_sha256"]
    preview_qc = run_qc(project, "r0001", "preview", generate_review=True)
    assert preview_qc["passed"], preview_qc["findings"]
    assert preview_qc["artistic_outcome"]["review_required"] is True
    assert (project / preview_qc["cut_review"]).is_file()

    approve_gate(project, "r0001", "rough_cut", actor="integration-reviewer")
    master_lock = render(project, "r0001", "master")
    assert master_lock["output_sha256"]
    master_qc = run_qc(project, "r0001", "master", generate_review=False)
    assert master_qc["passed"], master_qc["findings"]
    assert master_qc["measurements"]["av_end_drift_seconds"] <= 0.05
    assert abs(master_qc["measurements"]["measured_lufs"] + 14.0) <= 1.0
    assert master_qc["measurements"]["measured_true_peak_dbtp"] <= -1.0
    editorial_review = record_editorial_review(
        project,
        "r0001",
        actor="integration-reviewer",
        decision="approved",
        recorded_at="2026-08-15T14:00:00Z",
    )
    assert editorial_review["master_sha256"] == master_lock["output_sha256"]
    assert delivery_readiness(project, "r0001")["ready"] is True

    with pytest.raises(RenderError, match="refusing to overwrite"):
        render(project, "r0001", "master")

    parent_revision = project / "revisions/r0001"
    parent_renders = project / "renders/r0001"
    parent_hashes = {
        path.relative_to(project).as_posix(): sha256_file(path)
        for root in (parent_revision, parent_renders)
        for path in root.rglob("*")
        if path.is_file()
    }
    root_brief_bytes = (project / "brief.json").read_bytes()
    parent_brief, parent_brief_digest, _ = load_revision_brief(project, "r0001")
    portrait_brief = load_json(parent_revision / "brief.json")
    portrait_brief["deliverable"].update(
        {"width": 1080, "height": 1920, "aspect_ratio": "9:16"}
    )
    child = new_revision(
        project,
        "Create a 9:16 social cut",
        brief=portrait_brief,
    )

    assert child["revision"] == "r0002"
    assert child["parent_revision"] == "r0001"
    assert (project / "revisions/r0002/approvals.jsonl").read_bytes() == b""
    assert approval_status(project, "r0002", "narrative")["reason"] == "no decision"
    assert not (project / "revisions/r0002/preview.mp4").exists()
    assert not (project / "revisions/r0002/master.mp4").exists()
    assert not (project / "renders/r0002").exists()
    child_brief, child_brief_digest, _ = load_revision_brief(project, "r0002")
    assert child_brief["deliverable"]["aspect_ratio"] == "9:16"
    assert child_brief_digest != parent_brief_digest
    assert (project / "brief.json").read_bytes() == root_brief_bytes

    approve_gate(project, "r0002", "narrative", actor="integration-reviewer")
    child_storyboard = load_json(project / "revisions/r0002/storyboard.json")
    for card in child_storyboard["cards"]:
        card["crop_policy"] = "fill"
    put_artifact(project, "r0002", "storyboard", child_storyboard)
    approve_gate(project, "r0002", "storyboard", actor="integration-reviewer")
    child_timeline = load_json(project / "revisions/r0002/timeline.json")
    video_track = next(
        track for track in child_timeline["tracks"] if track["kind"] == "video"
    )
    for clip in video_track["clips"]:
        clip["transform"] = {"mode": "crop", "focal_x": 0.5, "focal_y": 0.5}
    put_artifact(project, "r0002", "timeline", child_timeline)

    portrait_preview_lock = render(project, "r0002", "preview")
    portrait_preview_qc = run_qc(
        project, "r0002", "preview", generate_review=False
    )
    assert portrait_preview_qc["passed"], portrait_preview_qc["findings"]
    portrait_preview_stream = next(
        stream
        for stream in _probe(project / "revisions/r0002/preview.mp4")["streams"]
        if stream["codec_type"] == "video"
    )
    assert (portrait_preview_stream["width"], portrait_preview_stream["height"]) == (
        720,
        1280,
    )
    assert portrait_preview_lock["brief_sha256"] == child_brief_digest

    approve_gate(project, "r0002", "rough_cut", actor="integration-reviewer")
    portrait_master_lock = render(project, "r0002", "master")
    portrait_master_qc = run_qc(
        project, "r0002", "master", generate_review=False
    )
    assert portrait_master_qc["passed"], portrait_master_qc["findings"]
    portrait_master_stream = next(
        stream
        for stream in _probe(project / "revisions/r0002/master.mp4")["streams"]
        if stream["codec_type"] == "video"
    )
    assert (portrait_master_stream["width"], portrait_master_stream["height"]) == (
        1080,
        1920,
    )
    assert portrait_master_lock["brief_sha256"] == child_brief_digest

    assert load_revision_brief(project, "r0001")[0] == parent_brief
    assert approval_status(project, "r0001", "rough_cut")["approved"] is True
    assert master_eligibility(project, "r0001")["eligible"] is True
    assert {
        path.relative_to(project).as_posix(): sha256_file(path)
        for root in (parent_revision, parent_renders)
        for path in root.rglob("*")
        if path.is_file()
    } == parent_hashes
    assert verify_project(project)["valid"] is True
