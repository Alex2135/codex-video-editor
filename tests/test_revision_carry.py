from __future__ import annotations

from pathlib import Path

from codex_video_editor.common import (
    canonical_json_bytes,
    load_json,
    sha256_file,
    write_json,
)
from codex_video_editor.project import (
    approval_status,
    approve_gate,
    initialize_project,
    load_revision,
    load_revision_brief,
    master_eligibility,
    new_revision,
    put_artifact,
    register_input,
    verify_project,
)
from codex_video_editor.render import profile_for, render as render_project
from tests._analysis_fixtures import bind_narrative, put_complete_analysis_index


def _narrative(analysis_index_sha256: str = "0" * 64) -> dict:
    def alternative(identifier: str, source_start_us: int) -> dict:
        return {
            "alternative_id": identifier,
            "title": identifier.replace("-", " ").title(),
            "summary": "A complete footage-grounded edit direction.",
            "beats": [
                {
                    "beat_id": "launch",
                    "purpose": "Build and resolve the launch.",
                    "start_us": 0,
                    "duration_us": 2_000_000,
                    "duration_range_us": {
                        "min_us": 1_500_000,
                        "max_us": 2_500_000,
                    },
                    "emotional_energy": "rising to joyful",
                    "audio_treatment": "natural sound beneath music",
                    "evidence": [
                        {
                            "input_id": "camera-a",
                            "source_start_us": source_start_us,
                            "source_duration_us": 2_000_000,
                        }
                    ],
                }
            ],
        }

    return bind_narrative(
        {
            "schema_version": "1.0",
            "revision": "r0001",
            "selected_alternative_id": "linear-build",
            "alternatives": [
                alternative("linear-build", 0),
                alternative("result-first", 2_000_000),
            ],
        },
        analysis_index_sha256,
    )


def _storyboard() -> dict:
    return {
        "schema_version": "1.0",
        "revision": "r0001",
        "title": "Launch",
        "summary": "One complete selected shot with a grounded alternate.",
        "target_duration_us": 2_000_000,
        "beats": [
            {
                "beat_id": "launch",
                "title": "Launch",
                "intent": "Build and resolve.",
                "start_us": 0,
                "duration_us": 2_000_000,
                "pace": "medium",
            }
        ],
        "cards": [
            {
                "card_id": "launch-card",
                "beat_id": "launch",
                "input_id": "camera-a",
                "source_start_us": 0,
                "source_duration_us": 4_000_000,
                "output_start_us": 0,
                "output_duration_us": 2_000_000,
                "speed": {"num": 2, "den": 1},
                "crop_policy": "fit",
                "transition": "cut",
                "audio_treatment": "retain natural sound",
                "semantic_rationale": "The action resolves the setup.",
                "evidence": [
                    {
                        "image": "frames/launch.jpg",
                        "source_time_us": 1_000_000,
                        "label": "Launch midpoint",
                    }
                ],
                "alternates": [
                    {
                        "alternate_id": "launch-alt",
                        "input_id": "camera-a",
                        "source_start_us": 2_000_000,
                        "source_duration_us": 2_000_000,
                        "semantic_rationale": "A wider launch angle.",
                        "evidence": [
                            {
                                "image": "frames/launch-alt.jpg",
                                "source_time_us": 3_000_000,
                                "label": "Alternate midpoint",
                            }
                        ],
                    }
                ],
            }
        ],
    }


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
                        "id": "launch-clip",
                        "storyboard_card_id": "launch-card",
                        "input_id": "camera-a",
                        "source_start_us": 0,
                        "source_duration_us": 4_000_000,
                        "output_duration_us": 2_000_000,
                        "timeline_start_us": 0,
                        "speed": {"num": 2, "den": 1},
                        "transform": {"mode": "contain"},
                        "transition_out": {"type": "cut", "duration_us": 0},
                    }
                ],
            }
        ],
        "mix": {"target_lufs": -14.0, "true_peak_dbtp": -1.0},
    }


def _write_preview_provenance(project: Path) -> tuple[Path, Path]:
    revision = "r0001"
    revision_dir = project / "revisions" / revision
    preview = revision_dir / "preview.mp4"
    timeline = revision_dir / "timeline.json"
    brief = revision_dir / "brief.json"
    inputs_path = project / "inputs.json"
    inputs = load_json(inputs_path)["inputs"]
    lock_path = project / "renders/r0001/preview/render-lock.json"
    write_json(
        lock_path,
        {
            "schema_version": "1.0",
            "profile": "preview",
            "output": str(preview.resolve()),
            "output_sha256": sha256_file(preview),
            "timeline_sha256": sha256_file(timeline),
            "brief_path": "revisions/r0001/brief.json",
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
    qc_path = project / "renders/r0001/preview/qc.json"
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
            "passed": True,
        },
    )
    return lock_path, qc_path


def _write_master_provenance(project: Path) -> tuple[Path, Path]:
    revision = "r0001"
    revision_dir = project / "revisions" / revision
    master = revision_dir / "master.mp4"
    master.write_bytes(b"parent master")
    timeline = revision_dir / "timeline.json"
    brief = revision_dir / "brief.json"
    inputs_path = project / "inputs.json"
    inputs = load_json(inputs_path)["inputs"]
    source_hashes = {item["input_id"]: item["sha256"] for item in inputs}
    implementation_digest = sha256_file(Path(render_project.__code__.co_filename))
    toolchain_digest = sha256_file(project / "toolchain-lock.json")
    lock_path = project / "renders/r0001/master/render-lock.json"
    write_json(
        lock_path,
        {
            "schema_version": "1.0",
            "profile": "master",
            "output": str(master.resolve()),
            "output_sha256": sha256_file(master),
            "timeline_sha256": sha256_file(timeline),
            "brief_path": "revisions/r0001/brief.json",
            "brief_sha256": sha256_file(brief),
            "toolchain_lock_sha256": toolchain_digest,
            "input_manifest_path": "inputs.json",
            "input_manifest_sha256": sha256_file(inputs_path),
            "source_sha256": source_hashes,
            "implementation_sha256": implementation_digest,
            "completed_at": "2026-08-15T13:00:00Z",
        },
    )
    qc_path = project / "renders/r0001/master/qc.json"
    write_json(
        qc_path,
        {
            "schema_version": "1.0",
            "revision": revision,
            "profile": "master",
            "render_sha256": sha256_file(master),
            "timeline_sha256": sha256_file(timeline),
            "render_lock_sha256": sha256_file(lock_path),
            "brief_sha256": sha256_file(brief),
            "passed": True,
        },
    )
    return lock_path, qc_path


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "carry-project"
    initialize_project(
        project,
        {
            "idea": "Build toward a launch.",
            "audience": "travel enthusiasts",
            "tone": "hopeful",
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
    source.write_bytes(b"four seconds of camera footage")
    register_input(
        project,
        source,
        kind="video",
        input_id="camera-a",
        source_audio="candidate",
        probe={"duration_us": 5_000_000},
    )
    analysis = put_complete_analysis_index(project)
    put_artifact(project, "r0001", "narrative", _narrative(analysis["sha256"]))
    approve_gate(project, "r0001", "narrative", actor="editor")
    put_artifact(project, "r0001", "storyboard", _storyboard())
    approve_gate(project, "r0001", "storyboard", actor="editor")
    put_artifact(project, "r0001", "timeline", _timeline())
    put_artifact(
        project,
        "r0001",
        "render_manifest",
        {"schema_version": "1.0", "revision": "r0001", "profile": "preview"},
    )
    (project / "revisions/r0001/preview.mp4").write_bytes(b"parent preview")
    render_dir = project / "renders/r0001/preview"
    render_dir.mkdir(parents=True)
    (render_dir / "render-manifest.json").write_text("{}\n", encoding="utf-8")
    _write_preview_provenance(project)
    return project


def test_carry_forward_rebinds_revision_owned_json_and_preserves_parent(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    parent_dir = project / "revisions/r0001"
    names = ("narrative.json", "storyboard.json", "timeline.json")
    parent_bytes = {name: (parent_dir / name).read_bytes() for name in names}
    parent_hashes = {name: sha256_file(parent_dir / name) for name in names}
    parent_analysis = (parent_dir / "analysis-index.json").read_bytes()
    parent_brief = (parent_dir / "brief.json").read_bytes()

    child = new_revision(
        project,
        "Try a tighter opening",
        carry_forward=True,
        created_at="2026-08-12T11:00:00Z",
    )

    child_dir = project / "revisions/r0002"
    assert child["revision"] == "r0002"
    assert child["parent_revision"] == "r0001"
    assert (child_dir / "brief.json").read_bytes() == parent_brief
    assert child["brief"] == load_revision(project, "r0001")["brief"]
    assert set(child["artifacts"]) == {
        "analysis_index",
        "narrative",
        "storyboard",
        "timeline",
    }
    assert (child_dir / "analysis-index.json").read_bytes() == parent_analysis
    assert child["artifacts"]["analysis_index"]["sha256"] == sha256_file(
        child_dir / "analysis-index.json"
    )
    for artifact_type, name in (
        ("narrative", "narrative.json"),
        ("storyboard", "storyboard.json"),
        ("timeline", "timeline.json"),
    ):
        assert (parent_dir / name).read_bytes() == parent_bytes[name]
        assert sha256_file(parent_dir / name) == parent_hashes[name]
        child_artifact = load_json(child_dir / name)
        assert child_artifact["revision"] == "r0002"
        if artifact_type == "storyboard":
            assert child_artifact["cards"][0]["speed"] == {"num": 2, "den": 1}
            assert child_artifact["cards"][0]["output_duration_us"] == 2_000_000
        if artifact_type == "timeline":
            carried_clip = child_artifact["tracks"][0]["clips"][0]
            assert carried_clip["speed"] == {"num": 2, "den": 1}
            assert carried_clip["source_duration_us"] == 4_000_000
            assert carried_clip["output_duration_us"] == 2_000_000
        assert (child_dir / name).read_bytes() == canonical_json_bytes(
            child_artifact
        ) + b"\n"
        assert child["artifacts"][artifact_type]["sha256"] == sha256_file(
            child_dir / name
        )
        assert child["artifacts"][artifact_type]["sha256"] != parent_hashes[name]


def test_carried_child_has_no_approvals_or_renders_and_verifies(tmp_path: Path) -> None:
    project = _project(tmp_path)

    new_revision(project, "Explore another pacing", carry_forward=True)

    child_dir = project / "revisions/r0002"
    assert (child_dir / "approvals.jsonl").read_bytes() == b""
    assert not (child_dir / "preview.mp4").exists()
    assert not (child_dir / "master.mp4").exists()
    assert not (project / "renders/r0002").exists()
    assert not (child_dir / "render-manifest.json").exists()
    assert verify_project(project) == {
        "valid": True,
        "project": str(project.resolve()),
        "errors": [],
    }


def test_duration_change_carries_analysis_but_drops_incompatible_creative_chain(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    parent = load_revision(project, "r0001")
    parent_analysis_hash = parent["artifacts"]["analysis_index"]["sha256"]
    replacement_brief = load_json(project / "revisions/r0001/brief.json")
    replacement_brief["deliverable"]["target_duration_us"] = 3_000_000

    child = new_revision(
        project,
        "Extend the approved direction",
        brief=replacement_brief,
    )

    assert set(child["artifacts"]) == {"analysis_index"}
    assert child["artifacts"]["analysis_index"]["sha256"] == parent_analysis_hash
    assert (project / "revisions/r0002/analysis-index.json").is_file()
    assert not (project / "revisions/r0002/narrative.json").exists()
    assert not (project / "revisions/r0002/storyboard.json").exists()
    assert not (project / "revisions/r0002/timeline.json").exists()
    assert verify_project(project)["valid"] is True


def test_portrait_child_owns_brief_and_preserves_approved_landscape_parent(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    parent_dir = project / "revisions/r0001"
    parent_render_dir = project / "renders/r0001"
    parent_brief, parent_brief_digest, _ = load_revision_brief(project, "r0001")
    _write_preview_provenance(project)
    approve_gate(project, "r0001", "rough_cut", actor="editor")
    _write_master_provenance(project)

    parent_files = {
        path.relative_to(project).as_posix(): sha256_file(path)
        for root in (parent_dir, parent_render_dir)
        for path in root.rglob("*")
        if path.is_file()
    }
    root_brief_bytes = (project / "brief.json").read_bytes()
    portrait_brief = load_json(parent_dir / "brief.json")
    portrait_brief["deliverable"].update(
        {"width": 1080, "height": 1920, "aspect_ratio": "9:16"}
    )

    child = new_revision(
        project,
        "Create a portrait social cut",
        brief=portrait_brief,
        created_at="2026-08-12T12:00:00Z",
    )

    child_brief, child_brief_digest, child_brief_path = load_revision_brief(
        project, "r0002"
    )
    assert child["revision"] == "r0002"
    assert child["parent_revision"] == "r0001"
    assert child["brief"] == {
        "path": "brief.json",
        "sha256": child_brief_digest,
    }
    assert child_brief_path == project.resolve() / "revisions/r0002/brief.json"
    assert child_brief["deliverable"]["aspect_ratio"] == "9:16"
    assert child_brief_digest != parent_brief_digest
    assert (project / "brief.json").read_bytes() == root_brief_bytes

    preview_profile = profile_for(child_brief, "preview")
    master_profile = profile_for(child_brief, "master")
    assert (preview_profile.width, preview_profile.height) == (720, 1280)
    assert (master_profile.width, master_profile.height) == (1080, 1920)
    assert (project / "revisions/r0002/approvals.jsonl").read_bytes() == b""
    assert approval_status(project, "r0002", "narrative")["reason"] == "no decision"
    assert not (project / "revisions/r0002/preview.mp4").exists()
    assert not (project / "revisions/r0002/master.mp4").exists()

    assert approval_status(project, "r0001", "rough_cut")["approved"] is True
    assert master_eligibility(project, "r0001")["eligible"] is True
    assert load_revision_brief(project, "r0001")[0] == parent_brief
    assert {
        path.relative_to(project).as_posix(): sha256_file(path)
        for root in (parent_dir, parent_render_dir)
        for path in root.rglob("*")
        if path.is_file()
    } == parent_files
    assert verify_project(project)["valid"] is True
