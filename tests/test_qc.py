from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from codex_video_editor.common import sha256_file
from codex_video_editor.qc import (
    _fully_intentionally_silent,
    QCError,
    _cut_times,
    _expected_duration,
    generate_cut_review,
    intentional_silence_ranges,
    run_qc,
    speech_cut_issues,
    unexpected_silence_ranges,
)
from codex_video_editor.render import render as render_project


def test_full_intentional_silence_coverage_can_span_adjacent_ranges() -> None:
    assert _fully_intentionally_silent(
        [
            {"start": 0.0, "end": 1.0},
            {"start": 1.0, "end": 2.0},
        ],
        2.0,
    )
    assert not _fully_intentionally_silent(
        [
            {"start": 0.0, "end": 0.9},
            {"start": 1.0, "end": 2.0},
        ],
        2.0,
    )


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")


def _timeline() -> dict:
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
                        "id": "clip-001",
                        "input_id": "camera-a",
                        "source_start_us": 0,
                        "source_duration_us": 2_000_000,
                        "timeline_start_us": 0,
                        "speed": {"num": 1, "den": 1},
                        "transition_out": {"type": "cut", "duration_us": 0},
                    }
                ],
            }
        ],
        "mix": {"target_lufs": -14.0, "true_peak_dbtp": -1.0},
    }


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    revision = project / "revisions/r0001"
    revision.mkdir(parents=True)
    source = project / "camera.mov"
    source.write_bytes(b"source-video")
    _write_json(
        project / "brief.json",
        {
            "schema_version": "1.0",
            "idea": "A short launch montage",
            "deliverable": {
                "target_duration_us": 2_000_000,
                "max_duration_us": 5_000_000,
                "width": 1920,
                "height": 1080,
                "fps": "30/1",
                "audio_hz": 48_000,
            },
        },
    )
    _write_json(
        project / "inputs.json",
        {
            "schema_version": "1.0",
            "inputs": [
                {
                    "input_id": "camera-a",
                    "reference": "camera.mov",
                    "kind": "video",
                    "source_audio": "candidate",
                    "size_bytes": source.stat().st_size,
                    "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                    "probe": {"duration_us": 3_000_000},
                }
            ],
        },
    )
    _write_json(revision / "timeline.json", _timeline())
    (revision / "preview.mp4").write_bytes(b"rendered-preview")
    _write_json(project / "toolchain-lock.json", {"schema_version": "1.0"})
    _write_render_lock(project)
    return project


def _write_render_lock(project: Path, *, profile: str = "preview") -> Path:
    revision = "r0001"
    revision_dir = project / "revisions" / revision
    output = revision_dir / ("preview.mp4" if profile == "preview" else "master.mp4")
    timeline = revision_dir / "timeline.json"
    brief = project / "brief.json"
    manifest = project / "inputs.json"
    source_hashes = {
        item["input_id"]: item["sha256"]
        for item in json.loads(manifest.read_text(encoding="utf-8"))["inputs"]
    }
    lock_path = project / "renders" / revision / profile / "render-lock.json"
    _write_json(
        lock_path,
        {
            "schema_version": "1.0",
            "profile": profile,
            "output": str(output.resolve()),
            "output_sha256": sha256_file(output),
            "timeline_sha256": sha256_file(timeline),
            "brief_path": "brief.json",
            "brief_sha256": sha256_file(brief),
            "toolchain_lock_sha256": sha256_file(project / "toolchain-lock.json"),
            "input_manifest_path": "inputs.json",
            "input_manifest_sha256": sha256_file(manifest),
            "source_sha256": source_hashes,
            "implementation_sha256": sha256_file(
                Path(render_project.__code__.co_filename)
            ),
            "completed_at": "2026-08-15T12:00:00Z",
        },
    )
    return lock_path


def _probe(*, extra_stream: bool = False, wrong_format: bool = False) -> dict:
    streams = [
        {
            "codec_type": "video",
            "codec_name": "hevc" if wrong_format else "h264",
            "width": 1280,
            "height": 720,
            "pix_fmt": "yuv420p",
            "color_transfer": "smpte2084" if wrong_format else "bt709",
            "color_primaries": "bt2020" if wrong_format else "bt709",
            "color_space": "bt2020nc" if wrong_format else "bt709",
            "avg_frame_rate": "30/1",
            "r_frame_rate": "30/1",
            "sample_aspect_ratio": "1:1",
            "start_time": "0.000",
            "duration": "2.000",
        },
        {
            "codec_type": "audio",
            "codec_name": "mp3" if wrong_format else "aac",
            "sample_rate": "48000",
            "channels": 2,
            "start_time": "0.000",
            "duration": "2.000",
        },
    ]
    if extra_stream:
        streams.append({"codec_type": "subtitle", "codec_name": "mov_text"})
    return {
        "streams": streams,
        "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "2.000"},
    }


def _signals() -> dict:
    return {
        "black": [],
        "freeze": [],
        "silence": [],
        "loudness": {"input_i": "-14.0", "input_tp": "-1.0"},
    }


def _completed(returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], returncode, "", "")


def test_qc_cache_binds_render_lock_and_effective_config(tmp_path: Path) -> None:
    project = _project(tmp_path)
    analyze = Mock(return_value=_signals())
    with patch("codex_video_editor.qc.probe_render", return_value=_probe()), patch(
        "codex_video_editor.qc._run", return_value=_completed()
    ), patch("codex_video_editor.qc.analyze_signals", analyze):
        first = run_qc(project, "r0001", "preview", generate_review=False)
        cached = run_qc(project, "r0001", "preview", generate_review=False)
        assert analyze.call_count == 1
        assert cached["cache_key"] == first["cache_key"]
        assert first["render_lock_sha256"] == sha256_file(
            project / "renders/r0001/preview/render-lock.json"
        )

        config_changed = run_qc(
            project,
            "r0001",
            "preview",
            generate_review=False,
            qc_config={"black_block_seconds": 0.25},
        )
        assert analyze.call_count == 2
        assert config_changed["cache_key"] != first["cache_key"]

        timeline_path = project / "revisions/r0001/timeline.json"
        original_timeline = timeline_path.read_bytes()
        timeline = json.loads(timeline_path.read_text())
        timeline["mix"]["target_lufs"] = -13.0
        _write_json(timeline_path, timeline)
        with pytest.raises(QCError, match="timeline_sha256"):
            run_qc(project, "r0001", "preview", generate_review=False)
        timeline_path.write_bytes(original_timeline)

        brief_path = project / "brief.json"
        original_brief = brief_path.read_bytes()
        brief = json.loads(brief_path.read_text())
        brief["audience"] = "internal reviewers"
        _write_json(brief_path, brief)
        with pytest.raises(QCError, match="brief_sha256"):
            run_qc(project, "r0001", "preview", generate_review=False)
        brief_path.write_bytes(original_brief)

        preview_path = project / "revisions/r0001/preview.mp4"
        preview_path.write_bytes(b"new-render")
        with pytest.raises(QCError, match="output_sha256"):
            run_qc(project, "r0001", "preview", generate_review=False)
        assert analyze.call_count == 2


def test_qc_rejects_missing_and_tampered_render_lock(tmp_path: Path) -> None:
    project = _project(tmp_path)
    lock_path = project / "renders/r0001/preview/render-lock.json"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock_path.unlink()
    with pytest.raises(QCError, match="render lock is missing"):
        run_qc(project, "r0001", "preview", generate_review=False)

    lock["source_sha256"] = {"camera-a": "0" * 64}
    _write_json(lock_path, lock)
    with pytest.raises(QCError, match="source_sha256"):
        run_qc(project, "r0001", "preview", generate_review=False)


def test_qc_separates_technical_failure_from_artistic_review(tmp_path: Path) -> None:
    project = _project(tmp_path)
    decode = Mock(return_value=_completed())
    with patch(
        "codex_video_editor.qc.probe_render",
        return_value=_probe(extra_stream=True, wrong_format=True),
    ), patch("codex_video_editor.qc._run", decode), patch(
        "codex_video_editor.qc.analyze_signals", return_value=_signals()
    ):
        report = run_qc(project, "r0001", "preview", generate_review=False)

    assert report["passed"] is False
    assert report["technical_outcome"]["status"] == "failed"
    assert report["artistic_outcome"] == {
        "status": "review_required",
        "passed": None,
        "review_required": True,
        "cut_review": None,
    }
    assert report["checks"]["exactly_one_video_and_audio_stream"] is False
    assert report["checks"]["h264_video"] is False
    assert report["checks"]["aac_audio"] is False
    assert report["checks"]["sdr_signaling"] is False
    decode_args = decode.call_args.args[0]
    assert "-xerror" in decode_args
    assert decode_args.count("-map") == 2


def test_qc_checks_cfr_duration_av_loudness_and_true_peak(tmp_path: Path) -> None:
    project = _project(tmp_path)
    probe = _probe()
    probe["streams"][0]["avg_frame_rate"] = "30000/1001"
    probe["streams"][0]["duration"] = "2.000"
    probe["streams"][1]["start_time"] = "0.060"
    probe["streams"][1]["duration"] = "2.020"
    probe["format"]["duration"] = "2.100"
    signals = _signals()
    signals["loudness"] = {"input_i": "-12.8", "input_tp": "-0.9"}
    with patch("codex_video_editor.qc.probe_render", return_value=probe), patch(
        "codex_video_editor.qc._run", return_value=_completed()
    ), patch("codex_video_editor.qc.analyze_signals", return_value=signals):
        report = run_qc(project, "r0001", "preview", generate_review=False)

    assert report["checks"]["constant_target_fps"] is False
    assert report["checks"]["duration_within_one_frame"] is False
    assert report["checks"]["av_start_alignment_within_50ms"] is False
    assert report["checks"]["av_end_drift_within_50ms"] is False
    assert report["checks"]["loudness_within_1lu"] is False
    assert report["checks"]["true_peak_within_target"] is False


def test_qc_classifies_detected_anomalies_and_honors_planned_silence(tmp_path: Path) -> None:
    project = _project(tmp_path)
    timeline_path = project / "revisions/r0001/timeline.json"
    timeline = json.loads(timeline_path.read_text())
    timeline["mix"]["intentional_silence_ranges"] = [
        {"start_us": 800_000, "end_us": 3_100_000, "reason": "Approved pause"}
    ]
    _write_json(timeline_path, timeline)
    _write_render_lock(project)
    signals = _signals()
    signals.update(
        {
            "black": [{"start": 0.6, "end": 1.2, "duration": 0.6}],
            "freeze": [{"start": 0.2, "end": 1.9, "duration": 1.7}],
            "silence": [{"start": 0.9, "end": 3.0, "duration": 2.1}],
        }
    )
    with patch("codex_video_editor.qc.probe_render", return_value=_probe()), patch(
        "codex_video_editor.qc._run", return_value=_completed()
    ), patch("codex_video_editor.qc.analyze_signals", return_value=signals):
        report = run_qc(project, "r0001", "preview", generate_review=False)

    assert report["checks"]["no_long_black"] is False
    assert report["checks"]["no_long_freeze"] is True
    assert report["checks"]["no_unexpected_silence"] is True
    assert report["anomalies"]["unexpected_silence"] == []
    severities = {item["rule_id"]: item["severity"] for item in report["findings"]}
    assert severities["black_interval"] == "blocker"
    assert severities["freeze_interval"] == "warning"


def test_intentional_silence_requires_full_explicit_coverage() -> None:
    timeline = _timeline()
    timeline["mix"]["intentional_silence_ranges"] = [
        {
            "timeline_start_us": 1_000_000,
            "duration_us": 2_000_000,
            "reason": "Approved dramatic pause",
        }
    ]
    intentional = intentional_silence_ranges(timeline)
    detected = [
        {"start": 0.0, "end": 0.5, "duration": 0.5},
        {"start": 1.1, "end": 2.9, "duration": 1.8},
        {"start": 0.9, "end": 1.1, "duration": 0.2},
        {"start": 3.5, "end": 4.2, "duration": 0.7},
    ]

    unexpected = unexpected_silence_ranges(
        detected,
        intentional,
        output_duration=5.0,
        edge_grace=0.25,
    )

    assert [(item["start"], item["end"]) for item in unexpected] == [(0.9, 1.1), (3.5, 4.2)]

    timeline["mix"]["intentional_silence_ranges"][0]["reason"] = ""
    with pytest.raises(QCError, match="reason"):
        intentional_silence_ranges(timeline)


def test_speech_boundaries_detect_cuts_inside_words(tmp_path: Path) -> None:
    transcript = tmp_path / "transcript.json"
    _write_json(
        transcript,
        {
            "segments": [
                {
                    "words": [
                        {"start": 0.4, "end": 0.6, "word": "start"},
                        {"start": 1.4, "end": 1.6, "word": "finish"},
                    ]
                }
            ]
        },
    )
    timeline = _timeline()
    clip = timeline["tracks"][0]["clips"][0]
    clip["source_start_us"] = 500_000
    clip["source_duration_us"] = 1_000_000
    clip["transcript_path"] = "transcript.json"

    issues = speech_cut_issues(timeline, tmp_path)

    assert [(issue["boundary"], issue["reason"]) for issue in issues] == [
        ("in", "cut_inside_word"),
        ("out", "cut_inside_word"),
    ]


def test_qc_timing_uses_output_duration_for_sped_video() -> None:
    timeline = _timeline()
    first = timeline["tracks"][0]["clips"][0]
    first.update(
        {
            "source_duration_us": 7_000_000,
            "output_duration_us": 2_000_000,
            "speed": {"num": 7, "den": 2},
        }
    )
    timeline["tracks"][0]["clips"].append(
        {
            "id": "clip-002",
            "input_id": "camera-a",
            "source_start_us": 0,
            "source_duration_us": 5_000_000,
            "output_duration_us": 1_000_000,
            "timeline_start_us": 2_000_000,
            "speed": {"num": 5, "den": 1},
            "transition_out": {"type": "cut", "duration_us": 0},
        }
    )

    assert _expected_duration(timeline) == 3.0
    assert _cut_times(timeline) == [2.0]


def test_cut_review_extracts_both_sides_of_every_cut(tmp_path: Path) -> None:
    render = tmp_path / "preview.mp4"
    render.write_bytes(b"preview")
    with patch("codex_video_editor.qc._run", return_value=_completed()) as run:
        output = generate_cut_review(render, [1.0, 2.0], tmp_path / "review")

    assert run.call_count == 4
    assert "Cut 1" in output.read_text(encoding="utf-8")
    assert "Artistic review is required" in output.read_text(encoding="utf-8")
