from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from codex_video_editor.analyze import attach_semantic_annotations
from codex_video_editor.common import (
    canonical_json_bytes,
    load_json,
    sha256_bytes,
    sha256_file,
)
from codex_video_editor.models import ANALYSIS_INDEX_SCHEMA, SCHEMAS
from codex_video_editor.project import (
    ProjectError,
    approval_status,
    approve_gate,
    initialize_project,
    load_inputs_manifest,
    new_revision,
    put_artifact,
    register_input,
    verify_project,
)


CANDIDATE_ID = "shot-0001-moment-01"


def _project(tmp_path: Path) -> tuple[Path, dict[str, object]]:
    project = tmp_path / "provenance-project"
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
    source = tmp_path / "camera.mov"
    source.write_bytes(b"five seconds of registered camera footage")
    registered = register_input(
        project,
        source,
        kind="video",
        input_id="camera-a",
        source_audio="candidate",
        probe={"duration_us": 5_000_000},
    )
    return project, registered


def _machine_index(project: Path, registered: dict[str, object]) -> dict[str, object]:
    signature = "1" * 64
    source_hash = str(registered["sha256"])
    cache_key = hashlib.sha256(f"{source_hash}\0{signature}".encode()).hexdigest()
    manifest = load_inputs_manifest(project)
    return {
        "schema_version": "1.0",
        "source_count": 1,
        "total_duration": 5.0,
        "max_total_duration": 1800.0,
        "sources": [
            {
                "schema_version": "1.0",
                "analyzer_version": "1.1",
                "analysis_signature": signature,
                "cache_key": cache_key,
                "input_id": "camera-a",
                "source_hash": source_hash,
                "candidates": [
                    {
                        "id": CANDIDATE_ID,
                        "start": 0.0,
                        "end": 5.0,
                        "duration": 5.0,
                        "temporal_strip": [0.5, 2.5, 4.5],
                        "evidence_frames": [
                            {"path": "frames/middle.jpg", "source_time": 2.5}
                        ],
                    }
                ],
            }
        ],
        "input_manifest_sha256": sha256_bytes(canonical_json_bytes(manifest)),
        "beat_maps": {},
    }


def _complete_index(
    project: Path,
    registered: dict[str, object],
    *,
    subject: str = "A traveler",
) -> dict[str, object]:
    machine = _machine_index(project, registered)
    return attach_semantic_annotations(
        machine,
        {
            "schema_version": "1.0",
            "annotations": [
                {
                    "input_id": "camera-a",
                    "candidate_id": CANDIDATE_ID,
                    "subject": subject,
                    "action": "prepares and launches",
                    "place": "an open trail",
                    "mood": "hopeful",
                    "camera_behavior": "steady wide shot",
                    "continuity_anchors": ["traveler", "left-to-right motion"],
                    "usable_source_start_us": 0,
                    "usable_source_duration_us": 5_000_000,
                    "confidence": 0.95,
                    "evidence_timecodes_us": [500_000, 2_500_000, 4_500_000],
                }
            ],
        },
    )


def _narrative(
    index_sha256: str, *, candidate_id: str = CANDIDATE_ID
) -> dict[str, object]:
    def beat(beat_id: str, start_us: int, source_start_us: int) -> dict[str, object]:
        return {
            "beat_id": beat_id,
            "purpose": f"Express {beat_id} with observed footage.",
            "start_us": start_us,
            "duration_us": 1_000_000,
            "duration_range_us": {"min_us": 800_000, "max_us": 1_200_000},
            "emotional_energy": "rising",
            "audio_treatment": "natural sound under music",
            "evidence": [
                {
                    "input_id": "camera-a",
                    "candidate_id": candidate_id,
                    "source_start_us": source_start_us,
                    "source_duration_us": 1_000_000,
                }
            ],
        }

    return {
        "schema_version": "1.0",
        "revision": "r0001",
        "analysis_index_sha256": index_sha256,
        "selected_alternative_id": "linear-build",
        "alternatives": [
            {
                "alternative_id": "linear-build",
                "title": "Linear build",
                "summary": "Preparation resolves in launch.",
                "beats": [beat("prepare", 0, 0), beat("launch", 1_000_000, 1_000_000)],
            },
            {
                "alternative_id": "result-first",
                "title": "Result first",
                "summary": "The outcome precedes its cause.",
                "beats": [
                    beat("glimpse", 0, 2_000_000),
                    beat("reveal", 1_000_000, 3_000_000),
                ],
            },
        ],
    }


def test_analysis_index_is_public_and_blocks_pending_or_unregistered_narrative(
    tmp_path: Path,
) -> None:
    project, registered = _project(tmp_path)
    assert SCHEMAS["analysis_index"] is ANALYSIS_INDEX_SCHEMA

    with pytest.raises(ProjectError, match="completed analysis_index"):
        put_artifact(project, "r0001", "narrative", _narrative("0" * 64))

    pending = attach_semantic_annotations(_machine_index(project, registered))
    with pytest.raises(ProjectError, match="status must equal 'complete'"):
        put_artifact(project, "r0001", "analysis-index", pending)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (
            lambda item: item["sources"][0].update(source_hash="2" * 64),
            "source_hash does not match",
        ),
        (
            lambda item: item["sources"][0].update(cache_key="3" * 64),
            "cache_key is not content-addressed",
        ),
        (
            lambda item: item["sources"][0]["candidates"][0].update(end=5.1),
            "exceeds the registered source duration",
        ),
        (
            lambda item: item["semantic_annotations"].update(
                machine_analysis_sha256="4" * 64
            ),
            "machine_analysis_sha256 does not match",
        ),
    ],
)
def test_analysis_index_rejects_broken_content_provenance(
    tmp_path: Path, mutation: object, message: str
) -> None:
    project, registered = _project(tmp_path)
    index = _complete_index(project, registered)
    mutation(index)  # type: ignore[operator]

    with pytest.raises(ProjectError, match=message):
        put_artifact(project, "r0001", "analysis-index", index)


def test_narrative_binds_exact_index_candidate_and_semantic_usable_range(
    tmp_path: Path,
) -> None:
    project, registered = _project(tmp_path)
    descriptor = put_artifact(
        project, "r0001", "analysis-index", _complete_index(project, registered)
    )
    assert descriptor["path"] == "analysis-index.json"

    stored = put_artifact(
        project, "r0001", "narrative", _narrative(descriptor["sha256"])
    )
    assert stored["sha256"] == sha256_file(project / "revisions/r0001/narrative.json")
    assert verify_project(project)["valid"] is True

    stale_hash = _narrative("f" * 64)
    with pytest.raises(ProjectError, match="does not match the current analysis_index"):
        put_artifact(project, "r0001", "narrative", stale_hash)

    unknown_candidate = _narrative(descriptor["sha256"], candidate_id="missing")
    with pytest.raises(ProjectError, match="does not reference a candidate"):
        put_artifact(project, "r0001", "narrative", unknown_candidate)

    outside_usable_range = _narrative(descriptor["sha256"])
    outside_usable_range["alternatives"][1]["beats"][1]["evidence"][0].update(  # type: ignore[index]
        source_start_us=4_500_000,
        source_duration_us=500_001,
    )
    with pytest.raises(
        ProjectError, match="outside the candidate's semantic usable range"
    ):
        put_artifact(project, "r0001", "narrative", outside_usable_range)


def test_approved_provenance_is_immutable_and_carries_without_approvals(
    tmp_path: Path,
) -> None:
    project, registered = _project(tmp_path)
    index_descriptor = put_artifact(
        project, "r0001", "analysis-index", _complete_index(project, registered)
    )
    put_artifact(project, "r0001", "narrative", _narrative(index_descriptor["sha256"]))
    approve_gate(project, "r0001", "narrative", actor="editor")

    changed_index = _complete_index(project, registered, subject="The same traveler")
    with pytest.raises(ProjectError, match="approved narrative"):
        put_artifact(project, "r0001", "analysis-index", changed_index)

    parent_index_bytes = (project / "revisions/r0001/analysis-index.json").read_bytes()
    child = new_revision(
        project, "Try a tighter opening", created_at="2026-08-12T11:00:00Z"
    )
    assert set(child["artifacts"]) == {"analysis_index", "narrative"}
    assert child["artifacts"]["analysis_index"] == index_descriptor
    assert (
        project / "revisions/r0002/analysis-index.json"
    ).read_bytes() == parent_index_bytes
    child_narrative = load_json(project / "revisions/r0002/narrative.json")
    assert child_narrative["revision"] == "r0002"
    assert child_narrative["analysis_index_sha256"] == index_descriptor["sha256"]
    assert (project / "revisions/r0002/approvals.jsonl").read_bytes() == b""
    assert verify_project(project)["valid"] is True


def test_registered_source_change_makes_content_bound_approval_stale(
    tmp_path: Path,
) -> None:
    project, registered = _project(tmp_path)
    index_descriptor = put_artifact(
        project, "r0001", "analysis-index", _complete_index(project, registered)
    )
    put_artifact(project, "r0001", "narrative", _narrative(index_descriptor["sha256"]))
    approve_gate(project, "r0001", "narrative", actor="editor")

    second = tmp_path / "second-camera.mov"
    second.write_bytes(b"new registered source")
    register_input(
        project,
        second,
        kind="video",
        input_id="camera-b",
        source_audio="mute",
        probe={"duration_us": 1_000_000},
    )

    status = approval_status(project, "r0001", "narrative")
    assert status["approved"] is False
    assert "stale analysis provenance" in status["reason"]
    report = verify_project(project)
    assert report["valid"] is False
    assert any("input_manifest_sha256" in error for error in report["errors"])
