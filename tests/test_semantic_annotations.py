from __future__ import annotations

import copy
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest

from codex_video_editor.analyze import (
    SemanticAnnotationValidationError,
    attach_semantic_annotations,
    machine_analysis_sha256,
    validate_semantic_annotations,
)
from scripts.analyze import main as analyze_cli_main


def _analysis(*, cache_hit: bool = False) -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "source_count": 1,
        "total_duration": 4.0,
        "sources": [
            {
                "input_id": "camera-a",
                "cache_hit": cache_hit,
                "analysis_signature": "machine-signature",
                "candidates": [
                    {
                        "id": "shot-0001-moment-01",
                        "start": 1.0,
                        "end": 3.0,
                        "temporal_strip": [1.2, 2.0, 2.8],
                        "evidence_frames": [
                            {"path": "frames/middle.jpg", "source_time": 2.0}
                        ],
                    }
                ],
            }
        ],
    }


def _draft() -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "annotations": [
            {
                "input_id": "camera-a",
                "candidate_id": "shot-0001-moment-01",
                "subject": "A cyclist",
                "action": "rides toward the trail",
                "place": "a forest entrance",
                "mood": "anticipatory",
                "camera_behavior": "locked wide shot",
                "continuity_anchors": ["red jacket", "left-to-right motion"],
                "usable_source_start_us": 1_100_000,
                "usable_source_duration_us": 1_800_000,
                "confidence": 0.92,
                "evidence_timecodes_us": [2_800_000, 1_200_000],
            }
        ],
    }


def test_pending_semantics_are_explicit_and_do_not_mutate_machine_analysis() -> None:
    analysis = _analysis()
    before = copy.deepcopy(analysis)

    combined = attach_semantic_annotations(analysis)

    assert analysis == before
    assert combined["semantic_annotations"] == {
        "schema_version": "1.0",
        "status": "pending",
        "machine_analysis_sha256": machine_analysis_sha256(analysis),
        "candidate_count": 1,
        "annotations": [],
    }


def test_complete_annotations_are_normalized_and_bound_to_machine_analysis() -> None:
    analysis = _analysis()
    draft = _draft()
    draft["machine_analysis_sha256"] = machine_analysis_sha256(analysis)

    normalized = validate_semantic_annotations(draft, analysis)

    assert normalized["status"] == "complete"
    assert normalized["candidate_count"] == 1
    assert normalized["machine_analysis_sha256"] == machine_analysis_sha256(analysis)
    annotation = normalized["annotations"][0]
    assert annotation["confidence"] == 0.92
    assert annotation["evidence_timecodes_us"] == [1_200_000, 2_800_000]
    assert annotation["usable_source_start_us"] == 1_100_000
    assert annotation["usable_source_duration_us"] == 1_800_000


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda draft: draft.update({"status": "complete"}),
            "unknown top-level fields",
        ),
        (
            lambda draft: draft["annotations"][0].update({"candidate_id": "missing"}),
            "unknown candidate",
        ),
        (
            lambda draft: draft["annotations"][0].update(
                {"usable_source_start_us": 500_000}
            ),
            "usable source range is outside",
        ),
        (
            lambda draft: draft["annotations"][0].update(
                {"evidence_timecodes_us": [1_500_000]}
            ),
            "does not reference a sampled evidence timecode",
        ),
        (
            lambda draft: draft["annotations"][0].update({"confidence": 1.1}),
            "confidence must be a number from 0 to 1",
        ),
        (
            lambda draft: draft.update({"annotations": []}),
            "missing candidate annotations",
        ),
    ],
)
def test_strict_annotations_reject_unknown_or_out_of_range_data(
    mutate: object,
    message: str,
) -> None:
    draft = _draft()
    mutate(draft)  # type: ignore[operator]

    with pytest.raises(SemanticAnnotationValidationError, match=message):
        validate_semantic_annotations(draft, _analysis())


def test_machine_digest_ignores_cache_run_state_and_existing_semantic_overlay() -> None:
    cold = _analysis(cache_hit=False)
    warm = _analysis(cache_hit=True)
    warm["semantic_annotations"] = {"status": "pending"}

    assert machine_analysis_sha256(cold) == machine_analysis_sha256(warm)


def test_cli_attaches_semantics_before_stable_index_digest_and_reuses_warm_analysis(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    source = tmp_path / "camera.mp4"
    source.write_bytes(b"registered source")
    manifest = {
        "schema_version": "1.0",
        "inputs": [
            {
                "input_id": "camera-a",
                "reference": str(source),
                "kind": "video",
                "source_audio": "mute",
                "size_bytes": source.stat().st_size,
                "sha256": "registered-hash",
            }
        ],
    }
    draft_path = project / "semantic-draft.json"
    draft_path.write_text(json.dumps(_draft()), encoding="utf-8")
    output = project / "combined-index.json"

    with patch("scripts.analyze.load_inputs_manifest", return_value=manifest), patch(
        "scripts.analyze.resolve_input_path", return_value=source
    ), patch(
        "scripts.analyze.analyze_sources",
        side_effect=[_analysis(cache_hit=False), _analysis(cache_hit=True)],
    ) as analyze:
        stdout_first = io.StringIO()
        with redirect_stdout(stdout_first):
            first = analyze_cli_main(
                [
                    str(project),
                    "--semantic-annotations",
                    "semantic-draft.json",
                    "--output",
                    str(output),
                ]
            )
        stdout_second = io.StringIO()
        with redirect_stdout(stdout_second):
            second = analyze_cli_main(
                [
                    str(project),
                    "--semantic-annotations",
                    "semantic-draft.json",
                    "--output",
                    str(output),
                ]
            )

    assert first == second == 0
    assert analyze.call_count == 2
    assert json.loads(stdout_first.getvalue())["sha256"] == json.loads(
        stdout_second.getvalue()
    )["sha256"]
    stored = json.loads(output.read_text(encoding="utf-8"))
    assert stored["semantic_annotations"]["status"] == "complete"
    assert "cache_hit" not in json.dumps(stored)
