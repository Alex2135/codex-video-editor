from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = REPOSITORY_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from codex_video_editor.analyze import (  # noqa: E402
    MediaValidationError,
    _sample_plan,
    analyze_music,
    analyze_source,
    analyze_sources,
    build_candidate_boundary_hints,
    build_candidate_moments,
    detect_shots,
    extract_evidence_frames,
    probe_media,
    select_candidate_representative_frames,
    transcribe_with_local_faster_whisper,
)
from codex_video_editor.storyboard import (  # noqa: E402
    StoryboardValidationError,
    format_timecode,
    render_storyboard_html,
    validate_storyboard,
    write_storyboard_html,
)
from scripts.analyze import _stable_analysis, main as analyze_cli_main  # noqa: E402


def completed(
    args: list[str],
    *,
    stdout: str = "",
    stderr: str = "",
    returncode: int = 0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr=stderr)


def probe_payload(
    *,
    duration: float = 10.0,
    video: bool = True,
    audio: bool = True,
    hdr: bool = False,
    channels: int = 2,
) -> str:
    streams: list[dict[str, Any]] = []
    if video:
        streams.append(
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "h264",
                "duration": str(duration),
                "width": 1920,
                "height": 1080,
                "pix_fmt": "yuv420p10le" if hdr else "yuv420p",
                "avg_frame_rate": "30/1",
                "time_base": "1/30000",
                "color_primaries": "bt2020" if hdr else "bt709",
                "color_transfer": "smpte2084" if hdr else "bt709",
                "color_space": "bt2020nc" if hdr else "bt709",
            }
        )
    if audio:
        streams.append(
            {
                "index": len(streams),
                "codec_type": "audio",
                "codec_name": "aac",
                "duration": str(duration),
                "sample_rate": "48000",
                "channels": channels,
                "channel_layout": "stereo" if channels == 2 else f"{channels} channels",
                "time_base": "1/48000",
            }
        )
    return json.dumps(
        {
            "format": {
                "duration": str(duration),
                "size": "12345",
                "format_name": "mov,mp4,m4a,3gp,3g2,mj2",
            },
            "streams": streams,
        }
    )


class ProbeTests(unittest.TestCase):
    def test_probe_uses_argument_array_and_returns_canonical_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "clip.mp4"
            source.write_bytes(b"not-decoded-by-mock")
            calls: list[list[str]] = []

            def runner(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
                self.assertIsInstance(args, list)
                calls.append(args)
                return completed(args, stdout=probe_payload())

            result = probe_media(source, runner=runner)

        self.assertEqual(result["duration"], 10.0)
        self.assertTrue(result["has_video"])
        self.assertTrue(result["has_audio"])
        self.assertEqual(result["audio_streams"][0]["channels"], 2)
        self.assertIn("-show_streams", calls[0])
        self.assertEqual(calls[0][-1], str(source))

    def test_probe_flags_or_rejects_hdr_and_multichannel(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "unsupported.mov"
            source.write_bytes(b"media")

            def runner(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
                return completed(args, stdout=probe_payload(hdr=True, channels=6))

            with self.assertRaises(MediaValidationError):
                probe_media(source, runner=runner)
            result = probe_media(source, runner=runner, reject_unsupported=False)

        self.assertTrue(result["flags"]["hdr"])
        self.assertTrue(result["flags"]["audio_channels_gt_2"])

    def test_probe_rejects_corrupt_and_over_limit_media(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "clip.mp4"
            source.write_bytes(b"media")

            def corrupt(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
                return completed(args, returncode=1, stderr="Invalid data found")

            with self.assertRaisesRegex(MediaValidationError, "Corrupt"):
                probe_media(source, runner=corrupt)

            def too_long(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
                return completed(args, stdout=probe_payload(duration=1800.1))

            with self.assertRaisesRegex(MediaValidationError, "exceeds"):
                probe_media(source, runner=too_long)


class AnalysisTests(unittest.TestCase):
    def test_fixed_segmentation_and_candidates_are_deterministic(self) -> None:
        first = detect_shots(
            "unused.mp4",
            duration=13.0,
            prefer_pyscenedetect=False,
            fallback_segment_seconds=6.0,
        )
        second = detect_shots(
            "unused.mp4",
            duration=13.0,
            prefer_pyscenedetect=False,
            fallback_segment_seconds=6.0,
        )
        self.assertEqual(first, second)
        self.assertEqual(
            [(shot["start"], shot["end"]) for shot in first["shots"]],
            [(0.0, 6.0), (6.0, 12.0), (12.0, 13.0)],
        )
        candidates = build_candidate_moments(first["shots"])
        self.assertEqual(len(candidates), 3)
        self.assertEqual(len(candidates[0]["temporal_strip"]), 5)

    def test_capped_sample_plan_distributes_extra_roles_across_source(self) -> None:
        candidates = [
            {
                "id": f"candidate-{index}",
                "temporal_strip": [
                    index * 10.0 + offset for offset in (0.0, 2.5, 5.0, 7.5, 9.0)
                ],
            }
            for index in range(5)
        ]

        plan = _sample_plan(candidates, 7)
        counts = [
            sum(candidate_index == index for candidate_index, _ in plan)
            for index in range(5)
        ]

        self.assertEqual(counts, [2, 1, 1, 1, 2])
        self.assertEqual(plan, sorted(plan, key=lambda item: (item[0], item[1])))

    def test_evidence_contact_sheets_are_batched_with_frame_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.mp4"
            source.write_bytes(b"source")
            candidates = [
                {
                    "id": f"candidate-{index}",
                    "temporal_strip": [
                        index * 10.0 + offset for offset in (0.0, 2.5, 5.0, 7.5, 9.0)
                    ],
                    "evidence_frames": [],
                }
                for index in range(5)
            ]

            def runner(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
                output = Path(args[-1])
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(b"jpeg")
                return completed(args)

            result = extract_evidence_frames(
                source,
                candidates,
                root / "cache",
                max_frames=10,
                contact_sheet_frames=4,
                runner=runner,
            )

        self.assertEqual(result["frame_count"], 10)
        self.assertEqual(
            [page["frame_count"] for page in result["contact_sheets"]],
            [4, 4, 2],
        )
        self.assertEqual(result["contact_sheet"], result["contact_sheets"][0]["path"])
        mapped = [
            frame for page in result["contact_sheets"] for frame in page["frames"]
        ]
        self.assertEqual(len(mapped), 10)
        self.assertTrue(all(frame["candidate_id"] for frame in mapped))
        self.assertTrue(
            any("start/middle/end" in warning for warning in result["warnings"])
        )

    def test_candidate_subdivision_never_merges_a_short_tail_past_hard_max(
        self,
    ) -> None:
        for duration in (6.01, 6.5, 12.2, 17.999999):
            with self.subTest(duration=duration):
                candidates = build_candidate_moments(
                    [{"id": "shot-0001", "start": 0.0, "end": duration}]
                )

                self.assertEqual(candidates[0]["start"], 0.0)
                self.assertEqual(candidates[-1]["end"], duration)
                self.assertTrue(
                    all(candidate["duration"] <= 6.0 for candidate in candidates)
                )
                self.assertEqual(
                    [candidate["end"] for candidate in candidates[:-1]],
                    [candidate["start"] for candidate in candidates[1:]],
                )
                self.assertTrue(
                    all(
                        candidate["boundary_provenance"]["end"]["basis"]
                        == "hard_max_partition"
                        for candidate in candidates[:-1]
                    )
                )

    def test_candidate_subdivision_prefers_silence_then_speech_pause(self) -> None:
        shot = [{"id": "shot-0001", "start": 0.0, "end": 10.0}]
        transcript = {
            "segments": [
                {
                    "start": 0.0,
                    "end": 9.0,
                    "words": [
                        {"start": 0.0, "end": 4.8, "word": "before"},
                        {"start": 5.2, "end": 9.0, "word": "after"},
                    ],
                }
            ]
        }
        signals = {"audio": {"silence_intervals": [{"start": 5.4, "end": 5.8}]}}

        hints = build_candidate_boundary_hints(signals, transcript)
        candidates = build_candidate_moments(
            shot,
            signals=signals,
            transcript=transcript,
            shot_detection_method="pyscenedetect_adaptive",
        )

        self.assertEqual(
            [(hint["time"], hint["basis"]) for hint in hints],
            [(5.0, "speech_pause"), (5.6, "detected_silence")],
        )
        self.assertEqual(
            [candidate["duration"] for candidate in candidates], [5.6, 4.4]
        )
        self.assertEqual(
            candidates[0]["boundary_provenance"]["end"]["basis"],
            "detected_silence",
        )
        self.assertEqual(
            candidates[1]["boundary_provenance"]["start"],
            candidates[0]["boundary_provenance"]["end"],
        )
        self.assertEqual(
            candidates[0]["boundary_provenance"]["start"]["basis"],
            "visual_motion_boundary",
        )
        self.assertEqual(
            candidates[-1]["boundary_provenance"]["end"]["basis"],
            "visual_motion_boundary",
        )

        speech_candidates = build_candidate_moments(
            shot,
            transcript=transcript,
            shot_detection_method="pyscenedetect_adaptive",
        )
        self.assertEqual(speech_candidates[0]["end"], 5.0)
        self.assertEqual(
            speech_candidates[0]["boundary_provenance"]["end"]["basis"],
            "speech_pause",
        )

    def test_adaptive_visual_boundaries_are_never_crossed(self) -> None:
        candidates = build_candidate_moments(
            [
                {"id": "shot-a", "start": 0.0, "end": 8.0},
                {"id": "shot-b", "start": 8.0, "end": 15.0},
            ],
            signals={"audio": {"silence_intervals": [{"start": 7.7, "end": 8.3}]}},
            shot_detection_method="pyscenedetect_adaptive",
        )

        self.assertTrue(
            all(
                candidate["end"] <= 8.0
                if candidate["shot_id"] == "shot-a"
                else candidate["start"] >= 8.0
                for candidate in candidates
            )
        )
        left = [
            candidate for candidate in candidates if candidate["shot_id"] == "shot-a"
        ][-1]
        right = [
            candidate for candidate in candidates if candidate["shot_id"] == "shot-b"
        ][0]
        self.assertEqual(left["end"], right["start"])
        self.assertEqual(
            left["boundary_provenance"]["end"]["basis"],
            "visual_motion_boundary",
        )
        self.assertEqual(
            right["boundary_provenance"]["start"]["basis"],
            "visual_motion_boundary",
        )

    def test_candidate_exposes_metric_selected_interest_frame(self) -> None:
        candidate = build_candidate_moments(
            [{"id": "shot-0001", "start": 0.0, "end": 6.0}]
        )[0]
        strip = candidate["temporal_strip"]
        candidate["evidence_frames"] = []
        for index, source_time in enumerate(strip):
            candidate["evidence_frames"].append(
                {
                    "path": f"frames/frame-{index:04d}.jpg",
                    "source_time": source_time,
                    "visual_metrics": {
                        "sharpness_score": 0.5,
                        "exposure_score": 0.5,
                        "crop_safety_score": 0.5,
                        "motion_to_adjacent_mean": 0.9 if index == 3 else 0.1,
                        "duplicate_similarity_max": 0.2,
                    },
                }
            )

        representatives = select_candidate_representative_frames(candidate)

        self.assertEqual(representatives["status"], "complete")
        self.assertEqual(representatives["start"]["source_time"], strip[0])
        self.assertEqual(representatives["middle"]["source_time"], strip[2])
        self.assertEqual(representatives["end"]["source_time"], strip[-1])
        self.assertEqual(representatives["interest"]["source_time"], strip[3])
        self.assertEqual(
            representatives["interest"]["selection_method"],
            "visual_interest_score_v1",
        )

    def test_analysis_cache_reuses_expensive_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "clip.mp4"
            source.write_bytes(b"stable source bytes")
            calls: list[list[str]] = []

            def runner(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
                calls.append(args)
                if args[0] == "ffprobe":
                    return completed(args, stdout=probe_payload(duration=5.0))
                output = Path(args[-1])
                if output.suffix.lower() == ".jpg":
                    output.parent.mkdir(parents=True, exist_ok=True)
                    output.write_bytes(b"jpeg")
                if "-vf" in args and "blackdetect" in args[args.index("-vf") + 1]:
                    return completed(
                        args,
                        stderr="black_start:1.0 black_end:1.2 freeze_start: 3.0 freeze_end: 4.0",
                    )
                if "-af" in args:
                    return completed(
                        args,
                        stderr=(
                            "silence_start: 2.0\nsilence_end: 2.8\n"
                            "mean_volume: -24.0 dB\nmax_volume: -1.0 dB"
                        ),
                    )
                return completed(args)

            first = analyze_source(
                source,
                root / "cache",
                prefer_pyscenedetect=False,
                runner=runner,
            )
            frame_calls_after_first = sum("-frames:v" in call for call in calls)
            second = analyze_source(
                source,
                root / "cache",
                prefer_pyscenedetect=False,
                runner=runner,
            )
            frame_calls_after_second = sum("-frames:v" in call for call in calls)

            self.assertFalse(first["cache_hit"])
            self.assertTrue(second["cache_hit"])
            self.assertEqual(frame_calls_after_first, frame_calls_after_second)
            self.assertTrue(
                (root / "cache" / first["cache_dir"] / "analysis.json").exists()
            )
            self.assertEqual(first["evidence"]["frame_count"], 5)
            self.assertEqual(first["candidates"][0]["signals"]["black_ratio"], 0.04)

    def test_source_set_enforces_total_duration(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            first = Path(temporary) / "one.mp4"
            second = Path(temporary) / "two.mp4"
            first.write_bytes(b"one")
            second.write_bytes(b"two")

            def runner(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
                return completed(args, stdout=probe_payload(duration=901.0))

            with self.assertRaisesRegex(MediaValidationError, "Source set exceeds"):
                analyze_sources(
                    [first, second], Path(temporary) / "cache", runner=runner
                )

    def test_music_fallback_is_stable_without_librosa(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "music.wav"
            source.write_bytes(b"audio")

            def runner(args: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
                return completed(args, stdout=probe_payload(duration=2.1, video=False))

            result = analyze_music(
                source,
                prefer_librosa=False,
                fallback_bpm=120.0,
                runner=runner,
            )

        self.assertEqual(result["method"], "fallback_grid")
        self.assertEqual(result["beats"], [0.0, 0.5, 1.0, 1.5, 2.0])

    def test_transcription_requires_existing_explicit_base_model(self) -> None:
        with self.assertRaisesRegex(MediaValidationError, "explicit existing local"):
            transcribe_with_local_faster_whisper(
                "source.mp4", model_path="/definitely/missing/base-model"
            )
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(MediaValidationError, "base model policy"):
                transcribe_with_local_faster_whisper(
                    "source.mp4", model_path=temporary, model_variant="large"
                )

    def test_mock_asr_is_local_cpu_int8_and_path_independent(self) -> None:
        calls: dict[str, Any] = {}

        class FakeWord:
            start = 0.1
            end = 0.4
            word = " hello"
            probability = 0.9

        class FakeSegment:
            start = 0.0
            end = 0.5
            text = " hello"
            words = [FakeWord()]

        class FakeInfo:
            language = "en"
            language_probability = 0.99

        class FakeWhisperModel:
            def __init__(self, path: str, **kwargs: Any) -> None:
                calls["path"] = path
                calls["init"] = kwargs

            def transcribe(self, path: str, **kwargs: Any) -> tuple[list[Any], Any]:
                calls["media"] = path
                calls["transcribe"] = kwargs
                return [FakeSegment()], FakeInfo()

        fake_module = types.SimpleNamespace(WhisperModel=FakeWhisperModel)
        with tempfile.TemporaryDirectory() as temporary:
            model = Path(temporary) / "base-model"
            model.mkdir()
            (model / "model.bin").write_bytes(b"local weights")
            with (
                patch.dict(sys.modules, {"faster_whisper": fake_module}),
                patch(
                    "codex_video_editor.analyze._optional_distribution_version",
                    return_value="1.2.1",
                ),
            ):
                result = transcribe_with_local_faster_whisper(
                    "voice.wav", model_path=model
                )

        self.assertEqual(
            calls["init"],
            {"device": "cpu", "compute_type": "int8", "local_files_only": True},
        )
        self.assertEqual(calls["transcribe"]["beam_size"], 1)
        self.assertTrue(calls["transcribe"]["word_timestamps"])
        self.assertTrue(calls["transcribe"]["vad_filter"])
        self.assertEqual(result["policy"]["batch_size"], 1)
        self.assertNotIn("model_path", result)
        self.assertNotIn("root", result["model_identity"])
        self.assertEqual(result["segments"][0]["words"][0]["word"], " hello")

    def test_analysis_uses_one_transcript_for_boundaries_and_warm_cache(self) -> None:
        transcript = {
            "engine": "faster-whisper",
            "segments": [
                {
                    "start": 0.0,
                    "end": 9.0,
                    "text": "before after",
                    "words": [
                        {"start": 0.0, "end": 4.7, "word": "before"},
                        {"start": 5.3, "end": 9.0, "word": "after"},
                    ],
                }
            ],
        }
        signals = {"video": {}, "audio": {}, "warnings": []}
        probe = {
            "duration": 10.0,
            "has_video": True,
            "has_audio": True,
            "warnings": [],
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "camera.mp4"
            source.write_bytes(b"source")
            model = root / "base-model"
            model.mkdir()
            (model / "model.bin").write_bytes(b"local model")
            with (
                patch(
                    "codex_video_editor.analyze.analyze_signals",
                    return_value=signals,
                ),
                patch(
                    "codex_video_editor.analyze.transcribe_with_local_faster_whisper",
                    return_value=transcript,
                ) as transcribe,
                patch(
                    "codex_video_editor.analyze.analyze_evidence_visual_metrics",
                    return_value={"method": "test", "frame_count": 0, "warnings": []},
                ),
            ):
                first = analyze_source(
                    source,
                    root / "cache",
                    prefer_pyscenedetect=False,
                    fallback_segment_seconds=20.0,
                    transcript_model_path=model,
                    max_sample_frames=0,
                    _probe=probe,
                )
                second = analyze_source(
                    source,
                    root / "cache",
                    prefer_pyscenedetect=False,
                    fallback_segment_seconds=20.0,
                    transcript_model_path=model,
                    max_sample_frames=0,
                    _probe=probe,
                )

        self.assertEqual(transcribe.call_count, 1)
        self.assertEqual(first["candidates"][0]["end"], 5.0)
        self.assertEqual(
            first["candidates"][0]["boundary_provenance"]["end"]["basis"],
            "speech_pause",
        )
        self.assertEqual(
            first["transcript_path"], f"{first['cache_key']}/transcript.json"
        )
        self.assertFalse(Path(first["transcript_path"]).is_absolute())
        self.assertTrue(second["cache_hit"])

    def test_project_analysis_cli_preserves_registered_input_ids(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary) / "project"
            source = Path(temporary) / "camera.mp4"
            source.write_bytes(b"source")
            project.mkdir()
            (project / "inputs.json").write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "inputs": [
                            {
                                "input_id": "camera-a",
                                "reference": str(source),
                                "kind": "video",
                                "source_audio": "mute",
                                "size_bytes": source.stat().st_size,
                                "sha256": __import__("hashlib")
                                .sha256(source.read_bytes())
                                .hexdigest(),
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            output = project / "analysis.json"
            fake = {
                "schema_version": "1.0",
                "source_count": 1,
                "total_duration": 1.0,
                "sources": [{"input_id": "camera-a"}],
            }
            with (
                patch("scripts.analyze.load_inputs_manifest") as load,
                patch("scripts.analyze.resolve_input_path", return_value=source),
                patch("scripts.analyze.analyze_sources", return_value=fake) as analyze,
            ):
                load.return_value = json.loads((project / "inputs.json").read_text())
                result = analyze_cli_main(
                    [str(project), "--input-id", "camera-a", "--output", str(output)]
                )

        self.assertEqual(result, 0)
        self.assertEqual(analyze.call_args.kwargs["input_ids"], ["camera-a"])
        self.assertEqual(analyze.call_args.kwargs["transcript_input_ids"], set())

    def test_project_analysis_index_excludes_cache_hit_run_state(self) -> None:
        cold = {"sources": [{"input_id": "camera-a", "cache_hit": False}]}
        warm = {"sources": [{"input_id": "camera-a", "cache_hit": True}]}
        self.assertEqual(_stable_analysis(cold), _stable_analysis(warm))

    def test_cached_analysis_references_are_location_neutral(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "camera.mp4"
            source.write_bytes(b"source")
            cache_root = Path(temporary) / "cache"
            probe = {
                "schema_version": "1.0",
                "duration": 1.0,
                "has_video": False,
                "has_audio": False,
                "streams": [],
                "warnings": [],
            }
            result = analyze_source(
                source,
                cache_root,
                prefer_pyscenedetect=False,
                signals_enabled=False,
                _probe=probe,
                input_id="camera-a",
            )

        self.assertEqual(result["cache_dir"], result["cache_key"])
        self.assertFalse(Path(result["cache_dir"]).is_absolute())


def valid_storyboard() -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "title": "Morning Walk",
        "summary": "From quiet preparation to the open landscape.",
        "target_duration_us": 4_000_000,
        "beats": [
            {
                "beat_id": "setup",
                "title": "Setup",
                "intent": "Establish place.",
                "start_us": 0,
                "duration_us": 2_000_000,
                "pace": "slow",
            },
            {
                "beat_id": "release",
                "title": "Release",
                "intent": "Open into motion.",
                "start_us": 2_000_000,
                "duration_us": 2_000_000,
                "pace": "fast",
            },
        ],
        "cards": [
            {
                "card_id": "clip-1",
                "beat_id": "setup",
                "input_id": "video-a",
                "source_start_us": 1_000_000,
                "source_duration_us": 2_000_000,
                "output_start_us": 0,
                "output_duration_us": 2_000_000,
                "transition": "cut",
                "crop_policy": "fit",
                "audio_treatment": "music_only",
                "caption": "Shoes at the door",
                "semantic_rationale": "A quiet opening detail.",
                "evidence": [
                    {"image": "cache/a/frame-0001.jpg", "source_time_us": 2_000_000}
                ],
                "alternates": [
                    {
                        "alternate_id": "alt-1",
                        "input_id": "video-b",
                        "source_start_us": 5_000_000,
                        "source_duration_us": 2_200_000,
                        "caption": "Hand reaches for coat",
                        "semantic_rationale": "More human, less graphic.",
                        "evidence": [
                            {
                                "path": "cache/b/frame-0001.jpg",
                                "source_time_us": 6_000_000,
                            }
                        ],
                    }
                ],
            },
            {
                "card_id": "clip-2",
                "beat_id": "release",
                "input_id": "video-c",
                "source_start_us": 10_000_000,
                "source_duration_us": 2_000_000,
                "output_start_us": 2_000_000,
                "output_duration_us": 2_000_000,
                "transition": "cut",
                "crop_policy": "fit",
                "audio_treatment": "selective_ambience",
                "caption": "Path opens",
                "semantic_rationale": "Resolves the setup with forward motion.",
                "evidence": [
                    {
                        "image": "cache/c/frame-0001.jpg",
                        "source_time_us": 11_000_000,
                        "label": "Wide path",
                    }
                ],
                "alternates": [],
            },
        ],
    }


class StoryboardTests(unittest.TestCase):
    def test_schema_normalizes_microseconds_without_approval_authority(self) -> None:
        result = validate_storyboard(valid_storyboard())
        self.assertEqual(result["cards"][0]["evidence"][0]["timecode"], "00:00:02.000")
        self.assertEqual(result["cards"][0]["speed"], {"num": 1, "den": 1})
        self.assertNotIn("approvals", result)
        self.assertEqual(format_timecode(3661.234), "01:01:01.234")

        stale = valid_storyboard()
        stale["approvals"] = {"storyboard": "approved"}
        with self.assertRaisesRegex(StoryboardValidationError, "approvals.jsonl"):
            validate_storyboard(stale)

    def test_html_is_deterministic_and_contains_evidence_and_alternates(self) -> None:
        storyboard = valid_storyboard()
        first = render_storyboard_html(storyboard)
        second = render_storyboard_html(storyboard)
        self.assertEqual(first, second)
        self.assertIn("cache/a/frame-0001.jpg", first)
        self.assertIn("Alternate 1", first)
        self.assertIn("00:00:06.000", first)
        self.assertIn("Speed: 1/1×", first)
        self.assertNotIn("generated", first.lower())

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "storyboard.html"
            write_storyboard_html(storyboard, output)
            self.assertEqual(output.read_text(encoding="utf-8"), first)

    def test_schema_rejects_gaps_and_overlong_output(self) -> None:
        gap = valid_storyboard()
        gap["cards"][1]["output_start_us"] = 2_500_000
        gap["cards"][1]["source_duration_us"] = 1_500_000
        gap["cards"][1]["output_duration_us"] = 1_500_000
        with self.assertRaisesRegex(StoryboardValidationError, "contiguous"):
            validate_storyboard(gap)

        overlong = valid_storyboard()
        overlong["target_duration_us"] = 91_000_000
        with self.assertRaisesRegex(StoryboardValidationError, "90 seconds"):
            validate_storyboard(overlong, strict_timeline=False)

    def test_storyboard_speed_is_visible_and_duration_bound(self) -> None:
        storyboard = valid_storyboard()
        first_card = storyboard["cards"][0]
        first_card["source_duration_us"] = 7_000_000
        first_card["speed"] = {"num": 7, "den": 2}

        normalized = validate_storyboard(storyboard, output_fps="30/1")
        self.assertEqual(normalized["cards"][0]["speed"], {"num": 7, "den": 2})
        self.assertIn("Speed: 7/2×", render_storyboard_html(storyboard))

        first_card["output_duration_us"] = 2_100_000
        with self.assertRaisesRegex(
            StoryboardValidationError,
            "within one output frame",
        ):
            validate_storyboard(storyboard, output_fps="30/1")


if __name__ == "__main__":
    unittest.main()
