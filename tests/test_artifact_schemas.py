from __future__ import annotations

from pathlib import Path

import pytest

from codex_video_editor.common import load_json
from codex_video_editor.models import (
    NARRATIVE_SCHEMA,
    SCHEMAS,
    STORYBOARD_ARTIFACT_SCHEMA,
    ValidationError,
    validate_narrative,
)
from codex_video_editor.project import (
    ProjectError,
    approve_gate,
    initialize_project,
    put_artifact,
    register_input,
)
from tests._analysis_fixtures import bind_narrative, put_complete_analysis_index


def _project(tmp_path: Path) -> tuple[Path, dict[str, dict[str, object]]]:
    project = tmp_path / "artifact-project"
    initialize_project(
        project,
        {
            "idea": "Preparation builds into a joyful launch.",
            "audience": "travel enthusiasts",
            "tone": "hopeful and cinematic",
            "ordering_constraints": [],
            "moments": {"required": ["launch"], "forbidden": []},
            "deliverable": {
                "target_duration_us": 2_000_000,
                "max_duration_us": 5_000_000,
                "width": 1920,
                "height": 1080,
                "aspect_ratio": "16:9",
                "fps": "30/1",
                "audio_hz": 48_000,
            },
        },
        created_at="2026-08-12T10:00:00Z",
    )
    camera = tmp_path / "camera.mov"
    camera.write_bytes(b"camera footage")
    registered = register_input(
        project,
        camera,
        kind="video",
        input_id="camera-a",
        source_audio="candidate",
        probe={"duration_us": 5_000_000},
    )
    put_complete_analysis_index(project)
    return project, {registered["input_id"]: registered}


def _beat(
    beat_id: str,
    *,
    start_us: int,
    source_start_us: int,
    purpose: str,
    energy: str,
) -> dict[str, object]:
    return {
        "beat_id": beat_id,
        "purpose": purpose,
        "start_us": start_us,
        "duration_us": 1_000_000,
        "duration_range_us": {"min_us": 800_000, "max_us": 1_200_000},
        "emotional_energy": energy,
        "audio_treatment": "natural sound under restrained music",
        "evidence": [
            {
                "input_id": "camera-a",
                "source_start_us": source_start_us,
                "source_duration_us": 1_000_000,
            }
        ],
    }


def _narrative(analysis_index_sha256: str = "0" * 64) -> dict[str, object]:
    return bind_narrative(
        {
            "schema_version": "1.0",
            "revision": "r0001",
            "selected_alternative_id": "build-and-release",
            "alternatives": [
                {
                    "alternative_id": "build-and-release",
                    "title": "Build and release",
                    "summary": "Preparation gathers energy, then resolves in launch.",
                    "beats": [
                        _beat(
                            "prepare",
                            start_us=0,
                            source_start_us=0,
                            purpose="Establish deliberate preparation.",
                            energy="contained",
                        ),
                        _beat(
                            "launch",
                            start_us=1_000_000,
                            source_start_us=1_000_000,
                            purpose="Release the accumulated energy.",
                            energy="joyful peak",
                        ),
                    ],
                },
                {
                    "alternative_id": "result-first",
                    "title": "Result first",
                    "summary": "Open on the outcome, then reveal how it happened.",
                    "beats": [
                        _beat(
                            "glimpse",
                            start_us=0,
                            source_start_us=2_000_000,
                            purpose="Promise the launch immediately.",
                            energy="bright accent",
                        ),
                        _beat(
                            "reveal",
                            start_us=1_000_000,
                            source_start_us=3_000_000,
                            purpose="Connect the preparation to the result.",
                            energy="warm resolution",
                        ),
                    ],
                },
            ],
        },
        analysis_index_sha256,
    )


def _project_narrative(project: Path) -> dict[str, object]:
    revision = load_json(project / "revisions/r0001/revision.json")
    return _narrative(revision["artifacts"]["analysis_index"]["sha256"])


def _evidence(image: str, source_time_us: int) -> list[dict[str, object]]:
    return [{"image": image, "source_time_us": source_time_us, "label": "Evidence"}]


def _storyboard() -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "revision": "r0001",
        "title": "Build and release",
        "summary": "A two-shot paper edit for the selected narrative.",
        "target_duration_us": 2_000_000,
        "beats": [
            {
                "beat_id": "prepare",
                "title": "Preparation",
                "intent": "Establish preparation.",
                "start_us": 0,
                "duration_us": 1_000_000,
                "pace": "medium",
            },
            {
                "beat_id": "launch",
                "title": "Launch",
                "intent": "Resolve in motion.",
                "start_us": 1_000_000,
                "duration_us": 1_000_000,
                "pace": "accent",
            },
        ],
        "cards": [
            {
                "card_id": "card-prepare",
                "beat_id": "prepare",
                "input_id": "camera-a",
                "source_start_us": 0,
                "source_duration_us": 1_000_000,
                "output_start_us": 0,
                "output_duration_us": 1_000_000,
                "crop_policy": "fit",
                "transition": "cut",
                "audio_treatment": "retain natural sound",
                "semantic_rationale": "Hands preparing establish causality.",
                "evidence": _evidence("frames/prepare.jpg", 500_000),
                "alternates": [
                    {
                        "alternate_id": "prepare-alt",
                        "input_id": "camera-a",
                        "source_start_us": 2_000_000,
                        "source_duration_us": 1_000_000,
                        "semantic_rationale": "A wider preparation option.",
                        "evidence": _evidence("frames/prepare-alt.jpg", 2_500_000),
                    }
                ],
            },
            {
                "card_id": "card-launch",
                "beat_id": "launch",
                "input_id": "camera-a",
                "source_start_us": 1_000_000,
                "source_duration_us": 1_000_000,
                "output_start_us": 1_000_000,
                "output_duration_us": 1_000_000,
                "crop_policy": "fit",
                "transition": "cut",
                "audio_treatment": "music accent and natural sound",
                "semantic_rationale": "The movement resolves the preparation.",
                "evidence": _evidence("frames/launch.jpg", 1_500_000),
                "alternates": [],
            },
        ],
    }


def test_public_artifact_schemas_include_narrative_and_revision_owned_storyboard() -> (
    None
):
    assert SCHEMAS["narrative"] is NARRATIVE_SCHEMA
    assert SCHEMAS["storyboard"] is STORYBOARD_ARTIFACT_SCHEMA
    assert NARRATIVE_SCHEMA["properties"]["schema_version"]["const"] == "1.0"
    assert "revision" in STORYBOARD_ARTIFACT_SCHEMA["required"]


def test_narrative_requires_two_source_bounded_ordered_alternatives(
    tmp_path: Path,
) -> None:
    _, inputs = _project(tmp_path)

    normalized = validate_narrative(
        _narrative(),
        expected_revision="r0001",
        known_inputs=inputs,
        target_duration_us=2_000_000,
    )

    assert normalized["selected_alternative_id"] == "build-and-release"
    assert len(normalized["alternatives"]) == 2
    assert normalized["alternatives"][0]["beats"][0]["emotional_energy"] == "contained"

    one_alternative = _narrative()
    one_alternative["alternatives"] = one_alternative["alternatives"][:1]  # type: ignore[index]
    with pytest.raises(ValidationError, match="at least two"):
        validate_narrative(one_alternative, known_inputs=inputs)

    no_evidence = _narrative()
    no_evidence["alternatives"][0]["beats"][0]["evidence"] = []  # type: ignore[index]
    with pytest.raises(ValidationError, match="footage-grounded"):
        validate_narrative(no_evidence, known_inputs=inputs)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda item: item.update(revision="r0002"), "revision must equal"),
        (
            lambda item: item["alternatives"][0]["beats"][0]["evidence"][0].update(  # type: ignore[index]
                input_id="missing"
            ),
            "does not reference inputs.json",
        ),
        (
            lambda item: item["alternatives"][0]["beats"][0]["evidence"][0].update(  # type: ignore[index]
                source_start_us=4_500_000,
                source_duration_us=1_000_000,
            ),
            "exceeds the probed source duration",
        ),
        (
            lambda item: item.update(selected_alternative_id="missing"),
            "must reference an alternative",
        ),
    ],
)
def test_narrative_rejects_stale_or_ungrounded_choices(
    tmp_path: Path, mutation: object, message: str
) -> None:
    _, inputs = _project(tmp_path)
    artifact = _narrative()
    mutation(artifact)  # type: ignore[operator]

    with pytest.raises(ValidationError, match=message):
        validate_narrative(
            artifact,
            expected_revision="r0001",
            known_inputs=inputs,
            target_duration_us=2_000_000,
        )


def test_put_artifact_validates_narrative_before_persisting(tmp_path: Path) -> None:
    project, _ = _project(tmp_path)

    descriptor = put_artifact(
        project, "r0001", "narrative", _project_narrative(project)
    )
    stored = load_json(project / "revisions/r0001/narrative.json")

    assert descriptor["path"] == "narrative.json"
    assert stored["revision"] == "r0001"
    assert stored["alternatives"][0]["beats"][0]["duration_range_us"] == {
        "max_us": 1_200_000,
        "min_us": 800_000,
    }


def test_storyboard_requires_current_narrative_approval_before_storage(
    tmp_path: Path,
) -> None:
    project, _ = _project(tmp_path)
    put_artifact(project, "r0001", "narrative", _project_narrative(project))

    with pytest.raises(ProjectError, match="narrative approval is not current"):
        put_artifact(project, "r0001", "storyboard", _storyboard())

    assert not (project / "revisions/r0001/storyboard.json").exists()


def test_storyboard_is_revision_owned_source_bounded_and_matches_brief(
    tmp_path: Path,
) -> None:
    project, _ = _project(tmp_path)
    put_artifact(project, "r0001", "narrative", _project_narrative(project))
    approve_gate(project, "r0001", "narrative", actor="editor")

    descriptor = put_artifact(project, "r0001", "storyboard", _storyboard())
    stored = load_json(project / "revisions/r0001/storyboard.json")

    assert descriptor["path"] == "storyboard.json"
    assert stored["revision"] == "r0001"
    assert stored["target_duration_us"] == 2_000_000
    assert stored["cards"][0]["input_id"] == "camera-a"
    assert stored["cards"][0]["alternates"][0]["source_start_us"] == 2_000_000


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda item: item.update(revision="r0002"), "revision must equal"),
        (lambda item: item.update(target_duration_us=3_000_000), "target_duration_us"),
        (
            lambda item: item["cards"][0].update(input_id="missing"),  # type: ignore[index]
            "does not reference inputs.json",
        ),
        (
            lambda item: item["cards"][0]["alternates"][0].update(  # type: ignore[index]
                source_start_us=4_500_000,
                source_duration_us=1_000_000,
            ),
            "exceeds the probed source duration",
        ),
    ],
)
def test_storyboard_rejects_stale_duration_and_source_ranges(
    tmp_path: Path, mutation: object, message: str
) -> None:
    project, _ = _project(tmp_path)
    put_artifact(project, "r0001", "narrative", _project_narrative(project))
    approve_gate(project, "r0001", "narrative", actor="editor")
    artifact = _storyboard()
    mutation(artifact)  # type: ignore[operator]

    with pytest.raises(ProjectError, match=message):
        put_artifact(project, "r0001", "storyboard", artifact)
