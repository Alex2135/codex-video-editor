from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from codex_video_editor.common import (
    canonical_json_bytes,
    load_json,
    sha256_file,
    write_json,
)
from codex_video_editor.models import (
    APPROVAL_GATES,
    ValidationError,
    validate_brief,
    validate_editorial_review,
    validate_inputs,
    validate_timeline,
)
from codex_video_editor.project import (
    ProjectError,
    approval_status,
    approve_gate,
    compute_cache_key,
    delivery_readiness,
    initialize_project,
    invalidate_gate,
    load_inputs_manifest,
    load_revision,
    load_revision_brief,
    main as project_main,
    master_eligibility,
    new_revision,
    put_artifact,
    record_editorial_review,
    register_input,
    resolve_input_path,
    validate_editorial_review_provenance,
    verify_project,
)
from codex_video_editor.render import render as render_project
from tests._analysis_fixtures import bind_narrative, put_complete_analysis_index


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "my-edit"
    initialize_project(
        project,
        {
            "idea": "Preparation becomes a joyful launch.",
            "audience": "travel enthusiasts",
            "tone": "joyful and cinematic",
            "ordering_constraints": [],
            "moments": {"required": [], "forbidden": []},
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
        created_at="2026-08-12T08:00:00Z",
    )
    return project


def _write_preview_qc_provenance(
    project: Path,
    *,
    revision: str = "r0001",
    passed: bool = True,
) -> tuple[Path, Path]:
    revision_dir = project / "revisions" / revision
    preview = revision_dir / "preview.mp4"
    timeline = revision_dir / "timeline.json"
    brief = revision_dir / "brief.json"
    inputs_path = project / "inputs.json"
    inputs = load_json(inputs_path)["inputs"]
    lock_path = project / "renders" / revision / "preview/render-lock.json"
    write_json(
        lock_path,
        {
            "schema_version": "1.0",
            "profile": "preview",
            "output": str(preview.resolve()),
            "output_sha256": sha256_file(preview),
            "timeline_sha256": sha256_file(timeline),
            "brief_path": f"revisions/{revision}/brief.json",
            "brief_sha256": sha256_file(brief),
            "toolchain_lock_sha256": sha256_file(project / "toolchain-lock.json"),
            "input_manifest_path": "inputs.json",
            "input_manifest_sha256": sha256_file(inputs_path),
            "source_sha256": {
                item["input_id"]: item["sha256"] for item in inputs
            },
            "implementation_sha256": sha256_file(
                Path(render_project.__code__.co_filename)
            ),
            "completed_at": "2026-08-15T12:00:00Z",
        },
    )
    qc_path = project / "renders" / revision / "preview/qc.json"
    write_json(
        qc_path,
        {
            "schema_version": "1.0",
            "revision": revision,
            "profile": "preview",
            "render_sha256": sha256_file(preview),
            "timeline_sha256": sha256_file(timeline),
            "render_lock_sha256": sha256_file(lock_path),
            "brief_sha256": sha256_file(brief),
            "passed": passed,
        },
    )
    return lock_path, qc_path


def _write_master_qc_provenance(
    project: Path,
    *,
    revision: str = "r0001",
    passed: bool = True,
) -> tuple[Path, Path]:
    revision_dir = project / "revisions" / revision
    master = revision_dir / "master.mp4"
    master.write_bytes(b"master-render")
    timeline = revision_dir / "timeline.json"
    brief = revision_dir / "brief.json"
    inputs_path = project / "inputs.json"
    inputs = load_json(inputs_path)["inputs"]
    source_hashes = {item["input_id"]: item["sha256"] for item in inputs}
    toolchain_digest = sha256_file(project / "toolchain-lock.json")
    implementation_digest = sha256_file(Path(render_project.__code__.co_filename))
    lock_path = project / "renders" / revision / "master/render-lock.json"
    write_json(
        lock_path,
        {
            "schema_version": "1.0",
            "profile": "master",
            "output": str(master.resolve()),
            "output_sha256": sha256_file(master),
            "timeline_sha256": sha256_file(timeline),
            "brief_path": f"revisions/{revision}/brief.json",
            "brief_sha256": sha256_file(brief),
            "toolchain_lock_sha256": toolchain_digest,
            "input_manifest_path": "inputs.json",
            "input_manifest_sha256": sha256_file(inputs_path),
            "source_sha256": source_hashes,
            "implementation_sha256": implementation_digest,
            "completed_at": "2026-08-15T12:00:00Z",
        },
    )
    qc_path = project / "renders" / revision / "master/qc.json"
    write_json(
        qc_path,
        {
            "schema_version": "1.0",
            "revision": revision,
            "profile": "master",
            "render_path": f"revisions/{revision}/master.mp4",
            "render_sha256": sha256_file(master),
            "timeline_sha256": sha256_file(timeline),
            "render_lock_path": f"renders/{revision}/master/render-lock.json",
            "render_lock_sha256": sha256_file(lock_path),
            "brief_path": f"revisions/{revision}/brief.json",
            "brief_sha256": sha256_file(brief),
            "input_manifest_sha256": sha256_file(inputs_path),
            "render_provenance": {
                "toolchain_lock_sha256": toolchain_digest,
                "input_manifest_sha256": sha256_file(inputs_path),
                "source_sha256": source_hashes,
                "implementation_sha256": implementation_digest,
            },
            "passed": passed,
            "technical_outcome": {
                "status": "passed" if passed else "failed",
                "passed": passed,
            },
        },
    )
    return lock_path, qc_path


def _ready_for_rough_cut(tmp_path: Path) -> tuple[Path, str, Path, Path]:
    project = _project(tmp_path)
    source = tmp_path / "camera.mov"
    source.write_bytes(b"video")
    registered = register_input(
        project,
        source,
        kind="video",
        source_audio="mute",
        probe={"duration_us": 3_000_000},
    )
    put_complete_analysis_index(project)
    put_artifact(
        project,
        "r0001",
        "narrative",
        _bound_narrative(project, input_id=registered["input_id"]),
    )
    approve_gate(project, "r0001", "narrative", actor="user")
    put_artifact(project, "r0001", "storyboard", _storyboard(registered["input_id"]))
    approve_gate(project, "r0001", "storyboard", actor="user")
    put_artifact(
        project,
        "r0001",
        "timeline",
        _timeline("r0001", registered["input_id"]),
    )
    preview = project / "revisions/r0001/preview.mp4"
    preview.write_bytes(b"preview-render")
    lock, qc = _write_preview_qc_provenance(project)
    return project, registered["input_id"], lock, qc


def _ready_for_delivery(tmp_path: Path) -> tuple[Path, Path, Path]:
    project, _, _, _ = _ready_for_rough_cut(tmp_path)
    approve_gate(project, "r0001", "rough_cut", actor="user")
    master_lock, master_qc = _write_master_qc_provenance(project)
    return project, master_lock, master_qc


def _timeline(revision: str, input_id: str) -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "time_unit": "microseconds",
        "revision": revision,
        "tracks": [
            {
                "id": "v1",
                "kind": "video",
                "clips": [
                    {
                        "id": "clip-001",
                        "storyboard_card_id": "clip-001",
                        "input_id": input_id,
                        "source_start_us": 0,
                        "source_duration_us": 2_000_000,
                        "timeline_start_us": 0,
                        "speed": {"num": 1, "den": 1},
                        "transition_out": {"type": "cut", "duration_us": 0},
                    }
                ],
            },
            {
                "id": "music-1",
                "kind": "music",
                "clips": [],
            },
        ],
        "mix": {"target_lufs": -14.0, "true_peak_dbtp": -1.0},
    }


def _narrative(
    revision: str = "r0001",
    input_id: str = "camera-a",
    analysis_index_sha256: str = "0" * 64,
) -> dict[str, object]:
    def alternative(identifier: str, title: str, offset_us: int) -> dict[str, object]:
        return {
            "alternative_id": identifier,
            "title": title,
            "summary": f"{title} approach",
            "beats": [
                {
                    "beat_id": f"{identifier}-beat",
                    "purpose": "Express the complete short story.",
                    "start_us": 0,
                    "duration_us": 2_000_000,
                    "duration_range_us": {"min_us": 1_500_000, "max_us": 2_500_000},
                    "emotional_energy": "building",
                    "audio_treatment": "music-led",
                    "evidence": [
                        {
                            "input_id": input_id,
                            "source_start_us": offset_us,
                            "source_duration_us": 2_000_000,
                        }
                    ],
                }
            ],
        }

    return bind_narrative(
        {
            "schema_version": "1.0",
            "revision": revision,
            "selected_alternative_id": "direct",
            "alternatives": [
                alternative("direct", "Direct build", 0),
                alternative("reflective", "Reflective build", 500_000),
            ],
        },
        analysis_index_sha256,
    )


def _bound_narrative(
    project: Path, revision: str = "r0001", input_id: str = "camera-a"
) -> dict[str, object]:
    descriptor = load_revision(project, revision)["artifacts"]["analysis_index"]
    return _narrative(revision, input_id, descriptor["sha256"])


def _storyboard(input_id: str = "camera-a") -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "title": "Short edit",
        "summary": "A complete two-second montage.",
        "target_duration_us": 2_000_000,
        "beats": [
            {
                "beat_id": "direct-beat",
                "title": "Complete beat",
                "intent": "Carry the story through one complete action.",
                "start_us": 0,
                "duration_us": 2_000_000,
                "pace": "medium",
            }
        ],
        "cards": [
            {
                "card_id": "clip-001",
                "beat_id": "direct-beat",
                "input_id": input_id,
                "source_start_us": 0,
                "source_duration_us": 2_000_000,
                "output_start_us": 0,
                "output_duration_us": 2_000_000,
                "crop_policy": "fit",
                "transition": "cut",
                "audio_treatment": "music-led",
                "semantic_rationale": "The action directly expresses the selected beat.",
                "evidence": [
                    {
                        "image": "cache/frame.jpg",
                        "source_time_us": 1_000_000,
                        "label": "Representative frame",
                    }
                ],
                "alternates": [],
            }
        ],
    }


def test_initialization_writes_canonical_manifests_and_r0001(tmp_path: Path) -> None:
    project = _project(tmp_path)

    root_manifest = load_json(project / "project.json")
    revision = load_revision(project, "r0001")

    assert root_manifest["current_revision"] == "r0001"
    assert revision["parent_revision"] is None
    assert revision["status"] == "draft"
    assert revision["brief"] == {
        "path": "brief.json",
        "sha256": sha256_file(project / "revisions/r0001/brief.json"),
    }
    assert (project / "revisions/r0001/brief.json").read_bytes() == (
        project / "brief.json"
    ).read_bytes()
    assert (project / "revisions/r0001/approvals.jsonl").read_bytes() == b""
    assert (project / "project.json").read_bytes() == canonical_json_bytes(
        root_manifest
    ) + b"\n"

    with pytest.raises(ProjectError, match="existing project state"):
        initialize_project(project, {"idea": "overwrite"})


def test_initialization_requires_complete_preflight_brief(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="audience is required"):
        initialize_project(tmp_path / "incomplete", {"idea": "A vague montage"})


def test_legacy_revision_brief_falls_back_and_child_materializes_snapshot(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    revision_path = project / "revisions/r0001/revision.json"
    legacy_revision = load_json(revision_path)
    legacy_revision.pop("brief")
    write_json(revision_path, legacy_revision)
    (project / "revisions/r0001/brief.json").unlink()

    brief, digest, path = load_revision_brief(project, "r0001")
    assert path == project.resolve() / "brief.json"
    assert digest == sha256_file(path)

    child = new_revision(project, "Continue a legacy project")
    assert child["brief"] == {"path": "brief.json", "sha256": digest}
    assert (project / "revisions/r0002/brief.json").read_bytes() == path.read_bytes()
    assert load_revision_brief(project, "r0002")[0] == brief
    assert verify_project(project)["valid"] is True


def test_new_revision_cli_accepts_complete_brief_override(tmp_path: Path) -> None:
    project = _project(tmp_path)
    portrait_path = tmp_path / "portrait-brief.json"
    portrait = load_json(project / "brief.json")
    portrait["deliverable"].update(
        {"width": 1080, "height": 1920, "aspect_ratio": "9:16"}
    )
    write_json(portrait_path, portrait)

    assert (
        project_main(
            [
                "new-revision",
                str(project),
                "--change-request",
                "Create a portrait cut",
                "--brief",
                str(portrait_path),
            ]
        )
        == 0
    )
    child_brief, _, path = load_revision_brief(project, "r0002")
    assert child_brief["deliverable"]["aspect_ratio"] == "9:16"
    assert path == project.resolve() / "revisions/r0002/brief.json"


def test_input_reference_resolution_detects_content_changes(tmp_path: Path) -> None:
    project = _project(tmp_path)
    source = tmp_path / "camera.mov"
    source.write_bytes(b"original-video")

    item = register_input(
        project,
        source,
        kind="video",
        input_id="camera-a",
        source_audio="candidate",
        probe={"duration_us": 2_500_000},
    )

    assert item["sha256"] == hashlib.sha256(b"original-video").hexdigest()
    assert resolve_input_path(project, "camera-a") == source.resolve()
    stored = load_inputs_manifest(project, verify_files=True)["inputs"][0]
    assert stored["source_audio"] == "candidate"
    assert "source_audio_policy" not in stored

    source.write_bytes(b"changed-video!")
    with pytest.raises(ProjectError, match="content changed"):
        resolve_input_path(project, "camera-a")


def test_audio_role_is_required_and_validated(tmp_path: Path) -> None:
    project = _project(tmp_path)
    source = tmp_path / "score.wav"
    source.write_bytes(b"audio")

    with pytest.raises(ProjectError, match="audio inputs require audio_role"):
        register_input(project, source, kind="audio", probe={"duration_us": 1_000_000})

    item = register_input(
        project,
        source,
        kind="audio",
        audio_role="music",
        probe={"duration_us": 1_000_000},
    )
    assert item["audio_role"] == "music"

    video = tmp_path / "unclassified.mov"
    video.write_bytes(b"video")
    with pytest.raises(ProjectError, match="video inputs require source_audio"):
        register_input(project, video, kind="video", probe={"duration_us": 1_000_000})


def test_video_source_audio_is_canonical_and_bounded() -> None:
    base = {
        "schema_version": "1.0",
        "inputs": [
            {
                "input_id": "camera-a",
                "reference": "camera.mov",
                "kind": "video",
                "size_bytes": 5,
                "sha256": "a" * 64,
            }
        ],
    }

    normalized = validate_inputs(base)
    assert normalized["inputs"][0]["source_audio"] == "candidate"

    required = json.loads(json.dumps(base))
    required["inputs"][0]["source_audio"] = "required"
    assert validate_inputs(required)["inputs"][0]["source_audio"] == "required"

    invalid = json.loads(json.dumps(base))
    invalid["inputs"][0]["source_audio"] = "keep"
    with pytest.raises(ValidationError, match="mute, required"):
        validate_inputs(invalid)


def test_output_dimensions_limit_both_edges() -> None:
    valid = validate_brief(
        {
            "idea": "A compact montage",
            "deliverable": {"width": 1920, "height": 1080},
        }
    )
    assert valid["deliverable"]["width"] == 1920

    with pytest.raises(ValidationError, match="short edge"):
        validate_brief(
            {
                "idea": "A square montage",
                "deliverable": {"width": 1920, "height": 1920},
            }
        )


def test_timeline_requires_input_ids_and_integer_microseconds(tmp_path: Path) -> None:
    valid = _timeline("r0001", "camera-a")
    validate_timeline(valid, known_inputs={"camera-a"})

    with_path = _timeline("r0001", "camera-a")
    clip = with_path["tracks"][0]["clips"][0]  # type: ignore[index]
    clip["path"] = "camera.mov"
    with pytest.raises(ValidationError, match="not a source path"):
        validate_timeline(with_path, known_inputs={"camera-a"})

    fractional = _timeline("r0001", "camera-a")
    clip = fractional["tracks"][0]["clips"][0]  # type: ignore[index]
    clip["source_start_us"] = 0.5
    with pytest.raises(ValidationError, match="must be an integer"):
        validate_timeline(fractional, known_inputs={"camera-a"})


def test_speed_is_storyboard_approval_bound_and_timeline_exact(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    source = tmp_path / "camera.mov"
    source.write_bytes(b"video")
    registered = register_input(
        project,
        source,
        kind="video",
        source_audio="mute",
        probe={"duration_us": 8_000_000},
    )
    put_complete_analysis_index(project)
    put_artifact(
        project,
        "r0001",
        "narrative",
        _bound_narrative(project, input_id=registered["input_id"]),
    )
    approve_gate(project, "r0001", "narrative", actor="editor")

    storyboard = _storyboard(registered["input_id"])
    card = storyboard["cards"][0]  # type: ignore[index]
    card["source_duration_us"] = 7_000_000
    card["speed"] = {"num": 7, "den": 2}
    put_artifact(project, "r0001", "storyboard", storyboard)
    approval = approve_gate(project, "r0001", "storyboard", actor="editor")
    stored = load_json(project / "revisions/r0001/storyboard.json")
    assert stored["cards"][0]["speed"] == {"num": 7, "den": 2}
    assert approval["artifact_sha256"] == sha256_file(
        project / "revisions/r0001/storyboard.json"
    )

    mismatched = _timeline("r0001", registered["input_id"])
    mismatch_clip = mismatched["tracks"][0]["clips"][0]  # type: ignore[index]
    mismatch_clip.update(
        {
            "source_duration_us": 6_000_000,
            "output_duration_us": 2_000_000,
            "speed": {"num": 3, "den": 1},
        }
    )
    with pytest.raises(ProjectError, match="does not match storyboard card"):
        put_artifact(project, "r0001", "timeline", mismatched)

    accepted = _timeline("r0001", registered["input_id"])
    accepted_clip = accepted["tracks"][0]["clips"][0]  # type: ignore[index]
    accepted_clip.update(
        {
            "source_duration_us": 7_000_000,
            "output_duration_us": 2_000_000,
            "speed": {"num": 7, "den": 2},
        }
    )
    put_artifact(project, "r0001", "timeline", accepted)

    changed_storyboard = _storyboard(registered["input_id"])
    changed_card = changed_storyboard["cards"][0]  # type: ignore[index]
    changed_card["source_duration_us"] = 6_000_000
    changed_card["speed"] = {"num": 3, "den": 1}
    with pytest.raises(ProjectError, match="approved storyboard"):
        put_artifact(project, "r0001", "storyboard", changed_storyboard)


def _timeline_with_audio(track_kind: str, audio_input_id: str) -> dict[str, object]:
    timeline = _timeline("r0001", "camera-a")
    timeline["tracks"][1] = {  # type: ignore[index]
        "id": "a1",
        "kind": track_kind,
        "clips": [
            {
                "id": "audio-001",
                "input_id": audio_input_id,
                "source_start_us": 0,
                "source_duration_us": 2_000_000,
                "timeline_start_us": 0,
            }
        ],
    }
    return timeline


def test_timeline_enforces_track_input_kind_and_audio_role() -> None:
    inputs = {
        "camera-a": {"kind": "video", "source_audio": "candidate"},
        "score": {"kind": "audio", "audio_role": "music"},
        "voice": {"kind": "audio", "audio_role": "voiceover"},
        "room": {"kind": "audio", "audio_role": "ambience"},
        "impact": {"kind": "audio", "audio_role": "sfx"},
    }

    for kind, input_id in (
        ("music", "score"),
        ("voiceover", "voice"),
        ("ambience", "room"),
        ("ambience", "camera-a"),
        ("sfx", "impact"),
    ):
        validate_timeline(_timeline_with_audio(kind, input_id), known_inputs=inputs)

    with pytest.raises(ValidationError, match="music clips require an audio input"):
        validate_timeline(
            _timeline_with_audio("music", "camera-a"), known_inputs=inputs
        )
    with pytest.raises(ValidationError, match="does not match input audio_role"):
        validate_timeline(
            _timeline_with_audio("voiceover", "score"), known_inputs=inputs
        )

    wrong_video = _timeline("r0001", "score")
    with pytest.raises(ValidationError, match="video clips require a video input"):
        validate_timeline(wrong_video, known_inputs=inputs)


def test_timeline_enforces_source_audio_policy_and_crop_anchors() -> None:
    inputs = {"camera-a": {"kind": "video", "source_audio": "required"}}
    required = _timeline("r0001", "camera-a")
    with pytest.raises(ValidationError, match="requires a selected ambience clip"):
        validate_timeline(required, known_inputs=inputs)

    required["tracks"].append(  # type: ignore[union-attr]
        {
            "id": "natural-sound",
            "kind": "ambience",
            "clips": [
                {
                    "id": "natural-001",
                    "input_id": "camera-a",
                    "source_start_us": 0,
                    "source_duration_us": 2_000_000,
                    "timeline_start_us": 0,
                    "fade_in_us": 50_000,
                    "fade_out_us": 100_000,
                }
            ],
        }
    )
    clip = required["tracks"][0]["clips"][0]  # type: ignore[index]
    clip["transform"] = {"mode": "crop", "focal_x": 1.2, "focal_y": 0.5}
    with pytest.raises(ValidationError, match="focal_x"):
        validate_timeline(required, known_inputs=inputs)
    clip["transform"] = {"mode": "crop", "focal_x": 0.8, "focal_y": 0.5}
    validate_timeline(required, known_inputs=inputs)


def test_approvals_bind_artifacts_and_prevent_approved_overwrite(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    source = tmp_path / "camera.mov"
    source.write_bytes(b"video")
    registered = register_input(
        project,
        source,
        kind="video",
        source_audio="candidate",
        probe={"duration_us": 3_000_000},
    )
    put_complete_analysis_index(project)
    put_artifact(
        project,
        "r0001",
        "narrative",
        _bound_narrative(project, input_id=registered["input_id"]),
    )
    narrative_approval = approve_gate(
        project,
        "r0001",
        "narrative",
        actor="editor",
        recorded_at="2026-08-12T08:01:00Z",
    )

    assert approval_status(project, "r0001", "narrative")["approved"] is True
    assert narrative_approval["artifact_sha256"] == sha256_file(
        project / "revisions/r0001/narrative.json"
    )
    assert narrative_approval["brief_sha256"] == sha256_file(
        project / "revisions/r0001/brief.json"
    )
    with pytest.raises(ProjectError, match="approved narrative"):
        changed = _bound_narrative(project, input_id=registered["input_id"])
        changed["alternatives"][0]["title"] = "Changed after approval"  # type: ignore[index]
        put_artifact(
            project,
            "r0001",
            "narrative",
            changed,
        )

    put_artifact(project, "r0001", "storyboard", _storyboard(registered["input_id"]))
    approve_gate(project, "r0001", "storyboard", actor="editor")
    put_artifact(
        project, "r0001", "timeline", _timeline("r0001", registered["input_id"])
    )


def test_rough_cut_binds_preview_and_qc_and_controls_master(tmp_path: Path) -> None:
    project, _, lock, qc = _ready_for_rough_cut(tmp_path)
    preview = project / "revisions/r0001/preview.mp4"
    preview_digest = sha256_file(preview)
    approval = approve_gate(project, "r0001", "rough_cut", actor="user")

    assert approval["artifact_hashes"] == {
        "preview": preview_digest,
        "timeline": sha256_file(project / "revisions/r0001/timeline.json"),
        "render_lock": sha256_file(lock),
        "qc_report": sha256_file(qc),
    }
    assert load_revision(project, "r0001")["status"] == "locked"
    assert master_eligibility(project, "r0001")["eligible"] is True

    report = load_json(qc)
    report["passed"] = False
    write_json(qc, report)
    status = approval_status(project, "r0001", "rough_cut")
    assert status["approved"] is False
    assert status["reason"] == "stale artifact hash"
    assert master_eligibility(project, "r0001")["eligible"] is False


def test_rough_cut_rejects_timeline_change_after_preview_qc(tmp_path: Path) -> None:
    project, input_id, _, _ = _ready_for_rough_cut(tmp_path)
    changed = _timeline("r0001", input_id)
    changed["mix"]["target_lufs"] = -13.0  # type: ignore[index]
    put_artifact(project, "r0001", "timeline", changed)

    with pytest.raises(ProjectError, match="timeline_sha256"):
        approve_gate(project, "r0001", "rough_cut", actor="user")
    assert master_eligibility(project, "r0001")["eligible"] is False


def test_master_rejects_post_approval_timeline_tamper(tmp_path: Path) -> None:
    project, _, _, _ = _ready_for_rough_cut(tmp_path)
    approve_gate(project, "r0001", "rough_cut", actor="user")
    timeline_path = project / "revisions/r0001/timeline.json"
    timeline = load_json(timeline_path)
    timeline["mix"]["target_lufs"] = -12.0
    write_json(timeline_path, timeline)

    status = approval_status(project, "r0001", "rough_cut")
    assert status["approved"] is False
    assert status["reason"] == "stale artifact hash"
    assert master_eligibility(project, "r0001")["eligible"] is False


def test_rough_cut_rejects_missing_or_tampered_render_lock(tmp_path: Path) -> None:
    missing_project, _, missing_lock, _ = _ready_for_rough_cut(tmp_path / "missing")
    missing_lock.unlink()
    with pytest.raises(ProjectError, match="render-lock.json"):
        approve_gate(missing_project, "r0001", "rough_cut", actor="user")

    tampered_project, _, tampered_lock, _ = _ready_for_rough_cut(
        tmp_path / "tampered"
    )
    lock = load_json(tampered_lock)
    lock["toolchain_lock_sha256"] = "0" * 64
    write_json(tampered_lock, lock)
    with pytest.raises(ProjectError, match="toolchain_lock_sha256"):
        approve_gate(tampered_project, "r0001", "rough_cut", actor="user")

    binding_project, _, _, binding_qc = _ready_for_rough_cut(
        tmp_path / "binding"
    )
    report = load_json(binding_qc)
    report["render_lock_sha256"] = "0" * 64
    write_json(binding_qc, report)
    with pytest.raises(ProjectError, match="does not bind the current render lock"):
        approve_gate(binding_project, "r0001", "rough_cut", actor="user")


def test_invalidation_is_append_only_and_cascades(tmp_path: Path) -> None:
    project = _project(tmp_path)
    source = tmp_path / "camera.mov"
    source.write_bytes(b"video")
    register_input(
        project,
        source,
        kind="video",
        input_id="camera-a",
        source_audio="candidate",
        probe={"duration_us": 3_000_000},
    )
    put_complete_analysis_index(project)
    put_artifact(project, "r0001", "narrative", _bound_narrative(project))
    approve_gate(project, "r0001", "narrative", actor="user")
    put_artifact(project, "r0001", "storyboard", _storyboard())
    approve_gate(project, "r0001", "storyboard", actor="user")

    invalidations = invalidate_gate(
        project,
        "r0001",
        "narrative",
        actor="user",
        note="The story direction changed",
    )

    assert [item["gate"] for item in invalidations] == ["narrative", "storyboard"]
    assert approval_status(project, "r0001", "narrative")["reason"] == "invalidated"
    assert approval_status(project, "r0001", "storyboard")["reason"] == "invalidated"
    assert (
        len((project / "revisions/r0001/approvals.jsonl").read_text().splitlines()) == 4
    )


def test_new_revision_carries_artifacts_without_mutating_parent(tmp_path: Path) -> None:
    project = _project(tmp_path)
    source = tmp_path / "camera.mov"
    source.write_bytes(b"video")
    register_input(
        project,
        source,
        kind="video",
        input_id="camera-a",
        source_audio="candidate",
        probe={"duration_us": 3_000_000},
    )
    put_complete_analysis_index(project)
    descriptor = put_artifact(
        project,
        "r0001",
        "narrative",
        _bound_narrative(project),
    )
    parent_bytes = (project / "revisions/r0001/narrative.json").read_bytes()

    child = new_revision(
        project,
        "Try a faster opening",
        created_at="2026-08-12T09:00:00Z",
    )

    assert child["revision"] == "r0002"
    assert child["parent_revision"] == "r0001"
    child_descriptor = child["artifacts"]["narrative"]
    child_bytes = (project / "revisions/r0002/narrative.json").read_bytes()
    assert child_descriptor["sha256"] != descriptor["sha256"]
    assert child_bytes != parent_bytes
    assert json.loads(child_bytes)["revision"] == "r0002"
    put_artifact(
        project,
        "r0002",
        "narrative",
        _bound_narrative(project, "r0002"),
    )
    assert (project / "revisions/r0001/narrative.json").read_bytes() == parent_bytes


def test_cache_key_is_canonical_and_path_independent() -> None:
    left = compute_cache_key(
        "sample",
        schema_version="1.0",
        config={"interval_us": 1_000_000, "mode": "scene"},
        upstream_hashes={"source": "a" * 64},
        implementation_hashes={"sampler": "b" * 64},
    )
    right = compute_cache_key(
        "sample",
        schema_version="1.0",
        config={"mode": "scene", "interval_us": 1_000_000},
        upstream_hashes={"source": "a" * 64},
        implementation_hashes={"sampler": "b" * 64},
    )
    assert left == right
    assert len(left) == 64


def test_verify_project_reports_registered_state(tmp_path: Path) -> None:
    project = _project(tmp_path)
    source = tmp_path / "camera.mov"
    source.write_bytes(b"video")
    registered = register_input(
        project,
        source,
        kind="video",
        source_audio="candidate",
        probe={"duration_us": 3_000_000},
    )
    put_complete_analysis_index(project)
    put_artifact(
        project,
        "r0001",
        "narrative",
        _bound_narrative(project, input_id=registered["input_id"]),
    )
    approve_gate(project, "r0001", "narrative", actor="tester")
    put_artifact(project, "r0001", "storyboard", _storyboard(registered["input_id"]))
    approve_gate(project, "r0001", "storyboard", actor="tester")
    put_artifact(
        project, "r0001", "timeline", _timeline("r0001", registered["input_id"])
    )

    report = verify_project(project)

    assert report == {"valid": True, "project": str(project.resolve()), "errors": []}


def test_verify_allows_absent_draft_renders_but_rejects_partial_bundle(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    assert verify_project(project)["valid"] is True

    (project / "revisions/r0001/preview.mp4").write_bytes(b"partial-preview")
    report = verify_project(project)
    assert report["valid"] is False
    assert any("incomplete preview render bundle" in error for error in report["errors"])


def test_delivery_ready_requires_content_bound_approved_review(tmp_path: Path) -> None:
    project, master_lock, master_qc = _ready_for_delivery(tmp_path)

    missing = delivery_readiness(project, "r0001")
    assert missing["ready"] is False
    assert any("editorial review is missing" in error for error in missing["errors"])
    assert project_main(["delivery-ready", str(project), "--revision", "r0001"]) == 3
    # A complete render bundle remains a valid reproducibility record before a
    # human review exists; drafts are not forced to be delivery-ready.
    assert verify_project(project)["valid"] is True

    review = record_editorial_review(
        project,
        "r0001",
        actor="final reviewer",
        decision="approved",
        recorded_at="2026-08-15T13:00:00Z",
    )
    review_path = project / "renders/r0001/master/editorial-review.json"
    assert review_path.is_file()
    assert review["master_sha256"] == sha256_file(
        project / "revisions/r0001/master.mp4"
    )
    assert review["render_lock_sha256"] == sha256_file(master_lock)
    assert review["qc_sha256"] == sha256_file(master_qc)
    assert review["brief_sha256"] == sha256_file(
        project / "revisions/r0001/brief.json"
    )
    assert review["timeline_sha256"] == sha256_file(
        project / "revisions/r0001/timeline.json"
    )
    assert validate_editorial_review_provenance(project, "r0001")["review"] == review
    ready = delivery_readiness(project, "r0001")
    assert ready["ready"] is True
    assert ready["decision"] == "approved"
    assert ready["editorial_review_sha256"] == sha256_file(review_path)
    assert ready["timeline_sha256"] == review["timeline_sha256"]
    assert ready["source_sha256"] == review["source_sha256"]
    assert project_main(["delivery-ready", str(project), "--revision", "r0001"]) == 0
    assert verify_project(project)["valid"] is True
    assert APPROVAL_GATES == ("narrative", "storyboard", "rough_cut")


def test_editorial_review_is_strict_immutable_and_requires_passing_qc(
    tmp_path: Path,
) -> None:
    failed_project, _, _ = _ready_for_delivery(tmp_path / "failed")
    _write_master_qc_provenance(failed_project, passed=False)
    with pytest.raises(ProjectError, match="master QC must pass"):
        record_editorial_review(
            failed_project,
            "r0001",
            actor="reviewer",
            decision="approved",
        )

    project, _, _ = _ready_for_delivery(tmp_path / "strict")
    review = record_editorial_review(
        project,
        "r0001",
        actor="reviewer",
        decision="approved",
        recorded_at="2026-08-15T13:00:00Z",
    )
    malformed = dict(review)
    malformed["unbound_note"] = "must not be accepted"
    with pytest.raises(ValidationError, match="unknown fields"):
        validate_editorial_review(malformed)
    with pytest.raises(ProjectError, match="already exists"):
        record_editorial_review(
            project,
            "r0001",
            actor="another reviewer",
            decision="approved",
        )


def test_changes_requested_review_is_valid_but_not_delivery_ready(
    tmp_path: Path,
) -> None:
    project, _, _ = _ready_for_delivery(tmp_path)
    review = record_editorial_review(
        project,
        "r0001",
        actor="reviewer",
        decision="changes_requested",
        findings=[
            {
                "time_us": 750_000,
                "severity": "blocker",
                "note": "Hold the reaction shot longer.",
            }
        ],
        recorded_at="2026-08-15T13:00:00Z",
    )

    assert review["decision"] == "changes_requested"
    status = delivery_readiness(project, "r0001")
    assert status["ready"] is False
    assert status["errors"][-1] == "editorial review requests changes"
    assert verify_project(project)["valid"] is True


def test_malformed_or_stale_editorial_review_fails_delivery_and_verify(
    tmp_path: Path,
) -> None:
    malformed_project, _, _ = _ready_for_delivery(tmp_path / "malformed")
    write_json(
        malformed_project / "renders/r0001/master/editorial-review.json",
        {"schema_version": "1.0", "revision": "r0001", "profile": "master"},
    )
    assert delivery_readiness(malformed_project, "r0001")["ready"] is False
    malformed_verify = verify_project(malformed_project)
    assert malformed_verify["valid"] is False
    assert any("editorial review" in error for error in malformed_verify["errors"])

    stale_project, _, stale_qc = _ready_for_delivery(tmp_path / "stale")
    record_editorial_review(
        stale_project,
        "r0001",
        actor="reviewer",
        decision="approved",
        recorded_at="2026-08-15T13:00:00Z",
    )
    qc = load_json(stale_qc)
    qc["editorial_note"] = "QC bytes changed after review"
    write_json(stale_qc, qc)
    stale = delivery_readiness(stale_project, "r0001")
    assert stale["ready"] is False
    assert any("qc_sha256" in error for error in stale["errors"])
    assert verify_project(stale_project)["valid"] is False


def test_tampered_master_invalidates_delivery_review_and_project(
    tmp_path: Path,
) -> None:
    project, _, _ = _ready_for_delivery(tmp_path)
    record_editorial_review(
        project,
        "r0001",
        actor="reviewer",
        decision="approved",
        recorded_at="2026-08-15T13:00:00Z",
    )
    (project / "revisions/r0001/master.mp4").write_bytes(b"tampered-master")

    status = delivery_readiness(project, "r0001")
    assert status["ready"] is False
    assert any("output_sha256" in error for error in status["errors"])
    report = verify_project(project)
    assert report["valid"] is False
    assert any("output_sha256" in error for error in report["errors"])


def test_editorial_review_cli_records_findings_object(tmp_path: Path) -> None:
    project, _, _ = _ready_for_delivery(tmp_path)
    findings_path = tmp_path / "findings.json"
    write_json(findings_path, {"findings": []})

    assert (
        project_main(
            [
                "editorial-review",
                str(project),
                "--revision",
                "r0001",
                "--actor",
                "reviewer",
                "--decision",
                "approved",
                "--findings",
                str(findings_path),
            ]
        )
        == 0
    )
    assert delivery_readiness(project, "r0001")["ready"] is True
