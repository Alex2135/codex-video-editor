from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

import codex_video_editor.reference_eval as reference_eval
import tools.evaluate_reference as reference_cli
from codex_video_editor.common import load_json, sha256_file, write_json
from codex_video_editor.reference_eval import (
    ReferenceEvaluationError,
    audit_visual_source_coverage,
    score_candidate_prefix,
    validate_evaluation_run_id,
    validate_prefix_seconds,
)


def _runtime_ready() -> bool:
    return (
        shutil.which("ffmpeg") is not None
        and shutil.which("ffprobe") is not None
        and importlib.util.find_spec("cv2") is not None
        and importlib.util.find_spec("numpy") is not None
    )


pytestmark = pytest.mark.skipif(
    not _runtime_ready(),
    reason="reference evaluation requires FFmpeg, FFprobe, OpenCV, and NumPy",
)


def _run(args: list[str]) -> None:
    completed = subprocess.run(args, capture_output=True, check=False, text=True)
    assert completed.returncode == 0, completed.stderr


def _solid_video(path: Path, color: str) -> None:
    _run(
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
            f"color=c={color}:size=160x90:rate=10:duration=5",
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ]
    )


def _montage(path: Path, *, crf: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _run(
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
            "color=c=red:size=160x90:rate=10:duration=5",
            "-f",
            "lavfi",
            "-i",
            "color=c=lime:size=160x90:rate=10:duration=5",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:size=160x90:rate=10:duration=5",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=15",
            "-filter_complex",
            "[0:v][1:v][2:v]concat=n=3:v=1:a=0,format=yuv420p[v]",
            "-map",
            "[v]",
            "-map",
            "3:a:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            str(crf),
            "-g",
            "10",
            "-c:a",
            "aac",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-shortest",
            str(path),
        ]
    )


def _render_lock(candidate: Path, lock_path: Path) -> None:
    write_json(
        lock_path,
        {
            "schema_version": "1.0",
            "profile": "preview",
            "output": str(candidate.resolve()),
            "completed_at": "2026-08-15T12:00:00Z",
            "output_sha256": sha256_file(candidate),
            "timeline_sha256": "a" * 64,
        },
    )


@pytest.fixture(scope="module")
def reference_fixture(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("reference-evaluator")
    first = root / "source-1.mp4"
    second = root / "source-2.mp4"
    target = root / "target.mp4"
    project = root / "project"
    parent_manifest = project / "revisions/r0001/revision.json"
    revision_manifest = project / "revisions/r0002/revision.json"
    candidate = project / "revisions/r0002/preview.mp4"
    render_lock = project / "renders/r0002/preview/render-lock.json"
    _solid_video(first, "red")
    _solid_video(second, "blue")
    _montage(target, crf=18)
    _montage(candidate, crf=28)
    write_json(
        parent_manifest,
        {
            "schema_version": "1.0",
            "revision": "r0001",
            "parent_revision": None,
            "created_at": "2026-08-15T11:00:00Z",
            "change_request": "Initial benchmark candidate",
            "status": "draft",
            "artifacts": {},
        },
    )
    write_json(
        revision_manifest,
        {
            "schema_version": "1.0",
            "revision": "r0002",
            "parent_revision": "r0001",
            "created_at": "2026-08-15T12:00:00Z",
            "change_request": "Extend benchmark candidate",
            "status": "draft",
            "artifacts": {},
        },
    )
    _render_lock(candidate, render_lock)
    return {
        "root": root,
        "source_1": first,
        "source_2": second,
        "target": target,
        "candidate": candidate,
        "render_lock": render_lock,
        "parent_manifest": parent_manifest,
        "revision_manifest": revision_manifest,
    }


def _score(reference_fixture: dict[str, Path], *, run_id: str = "score-15") -> dict:
    return score_candidate_prefix(
        reference_fixture["candidate"],
        reference_fixture["target"],
        prefix_seconds=15,
        render_lock=reference_fixture["render_lock"],
        evaluation_run_id=run_id,
    )


def _coverage(
    reference_fixture: dict[str, Path],
    *,
    sources: list[Path] | None = None,
    unsafe: bool = True,
) -> dict:
    return audit_visual_source_coverage(
        reference_fixture["target"],
        sources
        if sources is not None
        else [reference_fixture["source_1"], reference_fixture["source_2"]],
        prefix_seconds=15,
        evaluation_run_id="maintainer-coverage-15",
        unsafe_maintainer_mode=unsafe,
    )


def _keys(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [str(key) for key in value] + [
            nested for child in value.values() for nested in _keys(child)
        ]
    if isinstance(value, list):
        return [nested for child in value for nested in _keys(child)]
    return []


def test_prefix_and_run_id_are_strict() -> None:
    assert validate_prefix_seconds(15) == 15
    assert validate_prefix_seconds(30) == 30
    for value in (0, 14, 16, 31):
        with pytest.raises(ReferenceEvaluationError, match="exactly 15 or 30"):
            validate_prefix_seconds(value)
    assert validate_evaluation_run_id("stage-15.r0002") == "stage-15.r0002"
    for value in ("", "contains space", "/absolute", "x" * 65):
        with pytest.raises(ReferenceEvaluationError, match="evaluation_run_id"):
            validate_evaluation_run_id(value)


def test_candidate_score_is_bound_to_completed_render_and_lineage(
    reference_fixture: dict[str, Path],
) -> None:
    report = _score(reference_fixture)

    assert report["schema_version"] == "2.0"
    assert report["evaluation_run_id"] == "score-15"
    assert report["evaluation_type"] == "candidate_prefix_score"
    assert report["prefix_duration_us"] == 15_000_000
    assert report["target_used_for_editing"] is False
    assert report["artifact_policy"] == {
        "target_used_for_editing": False,
        "render_emitted": False,
        "edl_emitted": False,
        "media_written": False,
        "report_only": True,
    }
    assert report["target"]["full_decode"]["passed"] is True
    assert report["candidate"]["full_decode"]["passed"] is True
    candidate_sha256 = sha256_file(reference_fixture["candidate"])
    assert report["candidate"]["sha256"] == candidate_sha256
    provenance = report["candidate_provenance"]
    assert provenance["candidate_sha256"] == candidate_sha256
    assert provenance["render_lock"]["output_sha256"] == candidate_sha256
    assert provenance["revision"]["revision"] == "r0002"
    assert provenance["revision"]["parent_revision"] == "r0001"
    assert [item["revision"] for item in provenance["revision"]["parent_lineage"]] == [
        "r0001"
    ]
    assert report["evaluation_binding"] == {
        "prefix_duration_us": 15_000_000,
        "candidate_sha256": candidate_sha256,
        "render_lock_sha256": sha256_file(reference_fixture["render_lock"]),
        "revision": "r0002",
        "parent_lineage": ["r0001"],
    }
    assert "video_metrics" in report and "audio_metrics" in report
    assert "combined_score" not in report
    assert report["video_metrics"]["sample_count"] == 60
    assert report["video_metrics"]["mean_frame_similarity"] > 0.98
    assert report["audio_metrics"]["compared"] is True


def test_invalid_or_stale_render_lock_is_rejected_before_target_probe(
    reference_fixture: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    missing = tmp_path / "missing-render-lock.json"
    with pytest.raises(ReferenceEvaluationError, match="render lock does not exist"):
        score_candidate_prefix(
            reference_fixture["candidate"],
            reference_fixture["target"],
            prefix_seconds=15,
            render_lock=missing,
            evaluation_run_id="missing-lock",
        )

    original = load_json(reference_fixture["render_lock"])
    stale = dict(original)
    stale["output_sha256"] = "0" * 64
    write_json(reference_fixture["render_lock"], stale)
    probed: list[Path] = []
    opened_labels: list[str] = []
    real_probe = reference_eval._probe_media
    real_media_path = reference_eval._media_path

    def recording_probe(path: Path, ffprobe: str) -> dict:
        probed.append(path)
        return real_probe(path, ffprobe)

    def recording_media_path(path: Path | str, label: str) -> Path:
        opened_labels.append(label)
        return real_media_path(path, label)

    monkeypatch.setattr(reference_eval, "_probe_media", recording_probe)
    monkeypatch.setattr(reference_eval, "_media_path", recording_media_path)
    try:
        with pytest.raises(ReferenceEvaluationError, match="does not match candidate"):
            _score(reference_fixture, run_id="stale-lock")
    finally:
        write_json(reference_fixture["render_lock"], original)
    assert reference_fixture["target"].resolve() not in probed
    assert "target" not in opened_labels

    cli_output = tmp_path / "stale-cli-lock.json"
    opened_labels.clear()
    write_json(reference_fixture["render_lock"], stale)
    try:
        assert (
            reference_cli.main(
                [
                    "score",
                    "--candidate",
                    str(reference_fixture["candidate"]),
                    "--target",
                    str(reference_fixture["target"]),
                    "--render-lock",
                    str(reference_fixture["render_lock"]),
                    "--prefix-seconds",
                    "15",
                    "--run-id",
                    "stale-cli-lock",
                    "--output",
                    str(cli_output),
                ]
            )
            == 2
        )
    finally:
        write_json(reference_fixture["render_lock"], original)
    assert "target" not in opened_labels
    assert not cli_output.exists()


def test_broken_revision_lineage_is_rejected(
    reference_fixture: dict[str, Path],
) -> None:
    original = load_json(reference_fixture["parent_manifest"])
    cyclic = dict(original)
    cyclic["parent_revision"] = "r0002"
    write_json(reference_fixture["parent_manifest"], cyclic)
    try:
        with pytest.raises(ReferenceEvaluationError, match="cycle|terminate"):
            _score(reference_fixture, run_id="cyclic-lineage")
    finally:
        write_json(reference_fixture["parent_manifest"], original)


def test_truncated_revision_lineage_is_rejected(
    reference_fixture: dict[str, Path],
) -> None:
    manifest_path = reference_fixture["revision_manifest"]
    original = load_json(manifest_path)
    truncated = dict(original)
    truncated["parent_revision"] = None
    write_json(manifest_path, truncated)
    try:
        with pytest.raises(ReferenceEvaluationError, match="terminate only at r0001"):
            _score(reference_fixture, run_id="truncated-lineage")
    finally:
        write_json(manifest_path, original)

    root_path = reference_fixture["parent_manifest"]
    root_original = load_json(root_path)
    missing_parent_field = dict(root_original)
    missing_parent_field.pop("parent_revision")
    write_json(root_path, missing_parent_field)
    try:
        with pytest.raises(ReferenceEvaluationError, match="omits parent_revision"):
            _score(reference_fixture, run_id="missing-parent-field")
    finally:
        write_json(root_path, root_original)


def test_target_candidate_alias_and_equal_digest_are_rejected(
    reference_fixture: dict[str, Path],
) -> None:
    with pytest.raises(ReferenceEvaluationError, match="path aliases"):
        score_candidate_prefix(
            reference_fixture["candidate"],
            reference_fixture["candidate"],
            prefix_seconds=15,
            render_lock=reference_fixture["render_lock"],
            evaluation_run_id="candidate-alias",
        )

    equal_target = reference_fixture["root"] / "equal-target.mp4"
    shutil.copyfile(reference_fixture["candidate"], equal_target)
    with pytest.raises(ReferenceEvaluationError, match="equal file digests"):
        score_candidate_prefix(
            reference_fixture["candidate"],
            equal_target,
            prefix_seconds=15,
            render_lock=reference_fixture["render_lock"],
            evaluation_run_id="candidate-equal-digest",
        )


def test_coverage_is_disabled_by_default_and_rejects_source_aliases(
    reference_fixture: dict[str, Path],
) -> None:
    with pytest.raises(ReferenceEvaluationError, match="unsafe maintainer diagnostic"):
        _coverage(reference_fixture, unsafe=False)
    with pytest.raises(ReferenceEvaluationError, match="path aliases"):
        _coverage(reference_fixture, sources=[reference_fixture["target"]])

    equal_source = reference_fixture["root"] / "equal-source.mp4"
    shutil.copyfile(reference_fixture["target"], equal_source)
    with pytest.raises(ReferenceEvaluationError, match="equal file digests"):
        _coverage(reference_fixture, sources=[equal_source])


def test_unsafe_coverage_emits_only_aggregate_missing_range(
    reference_fixture: dict[str, Path],
) -> None:
    report = _coverage(reference_fixture)

    assert report["schema_version"] == "2.0"
    assert report["unsafe_maintainer_diagnostic"] is True
    assert report["editing_use_prohibited"] is True
    assert report["target_used_for_editing"] is False
    assert report["source_set"]["source_count"] == 2
    assert report["source_set"]["ordered_source_sha256"] == [
        sha256_file(reference_fixture["source_1"]),
        sha256_file(reference_fixture["source_2"]),
    ]
    coverage = report["visual_coverage"]
    assert coverage["sample_count"] == 30
    assert coverage["supported_sample_count"] == 20
    assert coverage["unsupported_sample_count"] == 10
    assert coverage["coverage_ratio"] == pytest.approx(2 / 3, abs=1e-6)
    assert coverage["unsupported_ranges"] == [
        {
            "start_us": 5_000_000,
            "end_us": 10_000_000,
            "duration_us": 5_000_000,
            "sample_count": 10,
        }
    ]
    report_keys = _keys(report)
    assert not any("source_time" in key for key in report_keys)
    assert not any("alignment" in key for key in report_keys)
    assert "evidence" not in report_keys
    assert "best_evidence" not in report_keys
    assert "per_source" not in report_keys


def test_cli_exclusive_create_prevents_repeated_report(
    reference_fixture: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = tmp_path / "score.json"
    args = [
        "score",
        "--candidate",
        str(reference_fixture["candidate"]),
        "--target",
        str(reference_fixture["target"]),
        "--render-lock",
        str(reference_fixture["render_lock"]),
        "--prefix-seconds",
        "15",
        "--run-id",
        "cli-score-15",
        "--output",
        str(output),
    ]
    assert reference_cli.main(args) == 0
    original_bytes = output.read_bytes()
    report = load_json(output)
    assert report["schema_version"] == "2.0"
    assert report["evaluation_run_id"] == "cli-score-15"
    assert "candidate_prefix_score" in capsys.readouterr().out

    probed: list[Path] = []
    real_probe = reference_eval._probe_media

    def recording_probe(path: Path, ffprobe: str) -> dict:
        probed.append(path)
        return real_probe(path, ffprobe)

    monkeypatch.setattr(reference_eval, "_probe_media", recording_probe)
    assert reference_cli.main(args) == 2
    assert "refusing to overwrite" in capsys.readouterr().err
    assert reference_fixture["target"].resolve() not in probed
    assert output.read_bytes() == original_bytes


def test_cli_requires_candidate_lock_and_explicit_unsafe_coverage(
    reference_fixture: dict[str, Path],
    tmp_path: Path,
) -> None:
    parser = reference_cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(
            [
                "score",
                "--candidate",
                str(reference_fixture["candidate"]),
                "--target",
                str(reference_fixture["target"]),
                "--prefix-seconds",
                "15",
                "--run-id",
                "missing-cli-lock",
                "--output",
                str(tmp_path / "missing-lock.json"),
            ]
        )

    disabled_output = tmp_path / "disabled-coverage.json"
    assert (
        reference_cli.main(
            [
                "coverage",
                "--target",
                str(reference_fixture["target"]),
                "--source",
                str(reference_fixture["source_1"]),
                "--prefix-seconds",
                "15",
                "--run-id",
                "disabled-coverage",
                "--output",
                str(disabled_output),
            ]
        )
        == 2
    )
    assert not disabled_output.exists()


def test_unexpected_evaluator_error_removes_reserved_report(
    reference_fixture: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "unexpected-error.json"

    def fail_unexpectedly(*args: Any, **kwargs: Any) -> dict:
        kwargs["_before_target"]()
        raise AssertionError("synthetic evaluator failure")

    monkeypatch.setattr(reference_cli, "score_candidate_prefix", fail_unexpectedly)
    with pytest.raises(AssertionError, match="synthetic evaluator failure"):
        reference_cli.main(
            [
                "score",
                "--candidate",
                str(reference_fixture["candidate"]),
                "--target",
                str(reference_fixture["target"]),
                "--render-lock",
                str(reference_fixture["render_lock"]),
                "--prefix-seconds",
                "15",
                "--run-id",
                "unexpected-error",
                "--output",
                str(output),
            ]
        )
    assert not output.exists()


def test_report_output_must_not_alias_media(
    reference_fixture: dict[str, Path],
) -> None:
    original_sha256 = sha256_file(reference_fixture["candidate"])
    assert (
        reference_cli.main(
            [
                "score",
                "--candidate",
                str(reference_fixture["candidate"]),
                "--target",
                str(reference_fixture["target"]),
                "--render-lock",
                str(reference_fixture["render_lock"]),
                "--prefix-seconds",
                "15",
                "--run-id",
                "output-alias",
                "--output",
                str(reference_fixture["candidate"]),
            ]
        )
        == 2
    )
    assert sha256_file(reference_fixture["candidate"]) == original_sha256
