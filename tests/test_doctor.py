from __future__ import annotations

import json
from importlib import metadata
from types import SimpleNamespace
from unittest.mock import Mock, patch

from codex_video_editor import doctor


def _result(returncode: int = 0, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _filter_listing(names: set[str] | frozenset[str]) -> str:
    return "\n".join(f" .. {name} V->V test filter" for name in sorted(names))


def _encoder_listing(names: set[str] | frozenset[str]) -> str:
    lines = []
    for name in sorted(names):
        media_flag = "A" if name == "aac" else "V"
        lines.append(f" {media_flag}..... {name} test encoder")
    return "\n".join(lines)


def _run_with_full_ffmpeg(args: list[str]) -> SimpleNamespace:
    if "-version" in args:
        return _result(stdout=f"{args[0]} version 7.0\n")
    if "-filters" in args:
        return _result(stdout=_filter_listing(doctor.REQUIRED_FILTERS))
    if "-encoders" in args:
        return _result(stdout=_encoder_listing(doctor.REQUIRED_ENCODERS))
    raise AssertionError(f"unexpected command: {args}")


def test_doctor_never_downloads_and_reports_missing_tools() -> None:
    run = Mock()
    with patch.object(doctor.shutil, "which", return_value=None), patch.object(
        doctor, "_run", run
    ), patch.object(doctor, "_python_package_statuses", return_value={}):
        report = doctor.inspect_environment()

    assert report["ready"] is False
    assert report["policy"]["downloads_performed"] is False
    assert report["policy"]["models_must_be_local_or_explicitly_approved"] is True
    assert any("ffmpeg" in item for item in report["blockers"])
    assert any("ffprobe" in item for item in report["blockers"])
    assert report["capabilities"]["queries"]["filters"]["attempted"] is False
    run.assert_not_called()


def test_doctor_reports_every_filter_and_encoder_used_by_render_and_qc() -> None:
    def which(name: str) -> str:
        return f"/tools/{name}"

    with patch.object(doctor.shutil, "which", side_effect=which), patch.object(
        doctor, "_run", side_effect=_run_with_full_ffmpeg
    ), patch.object(doctor, "_python_package_statuses", return_value={}):
        report = doctor.inspect_environment()

    assert report["ready"] is True
    assert report["capabilities"]["filters"] == sorted(doctor.REQUIRED_FILTERS)
    assert report["capabilities"]["encoders"] == sorted(doctor.REQUIRED_ENCODERS)
    assert report["capabilities"]["missing_required_filters"] == []
    assert report["capabilities"]["missing_required_encoders"] == []
    assert report["capabilities"]["queries"] == {
        "filters": {"attempted": True, "returncode": 0, "succeeded": True},
        "encoders": {"attempted": True, "returncode": 0, "succeeded": True},
    }


def test_capability_parsing_requires_exact_names() -> None:
    filters = set(doctor.REQUIRED_FILTERS) - {"xfade"}

    def run(args: list[str]) -> SimpleNamespace:
        if "-version" in args:
            return _result(stdout="ffmpeg version 7.0\n")
        if "-filters" in args:
            return _result(stdout=_filter_listing(filters) + "\n .. xfade_opencl V->V other")
        if "-encoders" in args:
            return _result(stdout=" V..... libx264rgb other\n A..... libfdk_aac other")
        raise AssertionError(f"unexpected command: {args}")

    with patch.object(
        doctor.shutil, "which", side_effect=lambda name: f"/tools/{name}"
    ), patch.object(doctor, "_run", side_effect=run), patch.object(
        doctor, "_python_package_statuses", return_value={}
    ):
        report = doctor.inspect_environment()

    assert report["ready"] is False
    assert report["capabilities"]["missing_required_filters"] == ["xfade"]
    assert report["capabilities"]["missing_required_encoders"] == ["aac", "libx264"]
    assert any("xfade" in blocker for blocker in report["blockers"])
    assert any("aac, libx264" in blocker for blocker in report["blockers"])


def test_failed_ffmpeg_capability_query_is_a_blocker() -> None:
    def run(args: list[str]) -> SimpleNamespace:
        if "-version" in args:
            return _result(stdout="ffmpeg version 7.0\n")
        if "-filters" in args:
            return _result(returncode=1, stderr="filter listing failed")
        if "-encoders" in args:
            return _result(stdout=_encoder_listing(doctor.REQUIRED_ENCODERS))
        raise AssertionError(f"unexpected command: {args}")

    with patch.object(
        doctor.shutil, "which", side_effect=lambda name: f"/tools/{name}"
    ), patch.object(doctor, "_run", side_effect=run), patch.object(
        doctor, "_python_package_statuses", return_value={}
    ):
        report = doctor.inspect_environment()

    assert report["ready"] is False
    assert report["capabilities"]["queries"]["filters"] == {
        "attempted": True,
        "returncode": 1,
        "succeeded": False,
    }
    assert "ffmpeg filter capability query failed" in report["blockers"]


def test_optional_packages_report_module_distribution_and_exact_pin() -> None:
    available_modules = {
        requirement["module"] for requirement in doctor.OPTIONAL_PYTHON_PACKAGES.values()
    } - {"faster_whisper"}

    def find_spec(module: str) -> object | None:
        return object() if module in available_modules else None

    def version(distribution: str) -> str:
        if distribution == "faster-whisper":
            raise metadata.PackageNotFoundError(distribution)
        if distribution == "librosa":
            return "0.10.2"
        return doctor.OPTIONAL_PYTHON_PACKAGES[distribution]["pinned_version"]

    with patch.object(doctor.importlib.util, "find_spec", side_effect=find_spec), patch.object(
        doctor.metadata, "version", side_effect=version
    ):
        statuses = doctor._python_package_statuses()

    assert list(statuses) == sorted(doctor.OPTIONAL_PYTHON_PACKAGES)
    assert statuses["numpy"] == {
        "module": "numpy",
        "group": "analysis",
        "available": True,
        "installed_version": "2.2.6",
        "pinned_version": "2.2.6",
        "matches_pin": True,
    }
    assert statuses["librosa"]["available"] is True
    assert statuses["librosa"]["matches_pin"] is False
    assert statuses["faster-whisper"]["available"] is False
    assert statuses["faster-whisper"]["installed_version"] is None


def test_json_mode_emits_machine_readable_report(capsys) -> None:
    report = {"ready": True, "capabilities": {"filters": [], "encoders": []}}
    with patch.object(doctor, "inspect_environment", return_value=report):
        exit_code = doctor.main(["--json"])

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out) == report


def test_unsupported_python_version_is_a_blocker() -> None:
    with patch.object(doctor.sys, "version_info", (3, 13, 0)), patch.object(
        doctor.sys, "version", "3.13.0 (test)"
    ), patch.object(doctor.shutil, "which", side_effect=lambda name: f"/tools/{name}"), patch.object(
        doctor, "_run", side_effect=_run_with_full_ffmpeg
    ), patch.object(doctor, "_python_package_statuses", return_value={}):
        report = doctor.inspect_environment()

    assert report["ready"] is False
    assert any("Python 3.11 or 3.12" in item for item in report["blockers"])
