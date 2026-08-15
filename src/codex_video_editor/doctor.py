"""Environment and capability checks for the local video workflow."""

from __future__ import annotations

import importlib.util
import json
import platform
import shutil
import subprocess
import sys
from importlib import metadata
from pathlib import Path
from typing import Any, Sequence

from . import __version__


REQUIRED_FILTERS = frozenset(
    {
        "adelay",
        "afade",
        "aformat",
        "amix",
        "anull",
        "anullsrc",
        "apad",
        "aresample",
        "asetpts",
        "atrim",
        "blackdetect",
        "concat",
        "crop",
        "format",
        "fps",
        "freezedetect",
        "loudnorm",
        "null",
        "pad",
        "scale",
        "setpts",
        "setparams",
        "setsar",
        "sidechaincompress",
        "silencedetect",
        "trim",
        "tile",
        "volumedetect",
        "volume",
        "xfade",
    }
)
REQUIRED_ENCODERS = frozenset({"aac", "libx264"})

# Keep these pins synchronized with the analysis and ASR optional dependency groups.
# Inspect distribution metadata without importing a heavyweight module or changing the
# environment.
OPTIONAL_PYTHON_PACKAGES = {
    "faster-whisper": {
        "module": "faster_whisper",
        "pinned_version": "1.2.1",
        "group": "asr",
    },
    "librosa": {"module": "librosa", "pinned_version": "0.11.0", "group": "analysis"},
    "numpy": {"module": "numpy", "pinned_version": "2.2.6", "group": "analysis"},
    "opencv-python-headless": {
        "module": "cv2",
        "pinned_version": "4.11.0.86",
        "group": "analysis",
    },
    "pillow": {"module": "PIL", "pinned_version": "11.3.0", "group": "analysis"},
    "scenedetect-headless": {
        "module": "scenedetect",
        "pinned_version": "0.7.1",
        "group": "analysis",
    },
}


def _run(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(args), capture_output=True, check=False, text=True, encoding="utf-8"
    )


def _first_line(value: str) -> str:
    return value.strip().splitlines()[0] if value.strip() else ""


def _binary_info(name: str) -> dict[str, Any]:
    path = shutil.which(name)
    if not path:
        return {"available": False, "path": None, "version": None, "error": "not found on PATH"}
    result = _run([path, "-version"])
    available = result.returncode == 0
    return {
        "available": available,
        "path": str(Path(path).resolve()),
        "version": _first_line(result.stdout or result.stderr) if available else None,
        "error": None if available else f"version query exited with status {result.returncode}",
    }


def _filter_names(output: str) -> set[str]:
    names: set[str] = set()
    for line in output.splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        flags = fields[0]
        # FFmpeg 9 prints two filter capability columns (T/S), while older
        # supported builds may also print the command-support column (T/S/C).
        if len(flags) in {2, 3} and all(
            character == "." or character.isupper() for character in flags
        ):
            names.add(fields[1])
    return names


def _encoder_names(output: str) -> set[str]:
    names: set[str] = set()
    for line in output.splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        flags = fields[0]
        if (
            len(flags) == 6
            and flags[0] in {"V", "A", "S"}
            and all(character == "." or character.isupper() for character in flags)
        ):
            names.add(fields[1])
    return names


def _ffmpeg_capabilities(path: str | None) -> dict[str, Any]:
    if not path:
        return {
            "filters": [],
            "encoders": [],
            "missing_required_filters": sorted(REQUIRED_FILTERS),
            "missing_required_encoders": sorted(REQUIRED_ENCODERS),
            "queries": {
                "filters": {"attempted": False, "returncode": None, "succeeded": False},
                "encoders": {"attempted": False, "returncode": None, "succeeded": False},
            },
        }
    filters_result = _run([path, "-hide_banner", "-filters"])
    encoders_result = _run([path, "-hide_banner", "-encoders"])
    filter_names = (
        _filter_names(filters_result.stdout + "\n" + filters_result.stderr)
        if filters_result.returncode == 0
        else set()
    )
    encoder_names = (
        _encoder_names(encoders_result.stdout + "\n" + encoders_result.stderr)
        if encoders_result.returncode == 0
        else set()
    )
    filters = sorted(REQUIRED_FILTERS.intersection(filter_names))
    encoders = sorted(REQUIRED_ENCODERS.intersection(encoder_names))
    return {
        "filters": filters,
        "encoders": encoders,
        "missing_required_filters": sorted(REQUIRED_FILTERS.difference(filters)),
        "missing_required_encoders": sorted(REQUIRED_ENCODERS.difference(encoders)),
        "queries": {
            "filters": {
                "attempted": True,
                "returncode": filters_result.returncode,
                "succeeded": filters_result.returncode == 0,
            },
            "encoders": {
                "attempted": True,
                "returncode": encoders_result.returncode,
                "succeeded": encoders_result.returncode == 0,
            },
        },
    }


def _python_package_statuses() -> dict[str, dict[str, Any]]:
    statuses: dict[str, dict[str, Any]] = {}
    for distribution, requirement in sorted(OPTIONAL_PYTHON_PACKAGES.items()):
        module = requirement["module"]
        try:
            available = importlib.util.find_spec(module) is not None
        except (ImportError, ModuleNotFoundError, ValueError):
            available = False
        try:
            installed_version = metadata.version(distribution)
        except metadata.PackageNotFoundError:
            installed_version = None
        pinned_version = requirement["pinned_version"]
        statuses[distribution] = {
            "module": module,
            "group": requirement["group"],
            "available": available,
            "installed_version": installed_version,
            "pinned_version": pinned_version,
            "matches_pin": available and installed_version == pinned_version,
        }
    return statuses


def inspect_environment() -> dict[str, Any]:
    """Return machine-readable local media capabilities without changing the system."""

    ffmpeg = _binary_info("ffmpeg")
    ffprobe = _binary_info("ffprobe")
    capability = _ffmpeg_capabilities(ffmpeg["path"] if ffmpeg["available"] else None)
    packages = _python_package_statuses()
    blockers: list[str] = []
    warnings: list[str] = []
    if sys.version_info[:2] not in {(3, 11), (3, 12)}:
        blockers.append(
            "unsupported Python version; v1 requires Python 3.11 or 3.12 "
            f"(found {sys.version.split()[0]})"
        )
    if not ffmpeg["available"]:
        blockers.append(f"ffmpeg is unavailable: {ffmpeg['error']}")
    if not ffprobe["available"]:
        blockers.append(f"ffprobe is unavailable: {ffprobe['error']}")
    if ffmpeg["available"]:
        if not capability["queries"]["filters"]["succeeded"]:
            blockers.append("ffmpeg filter capability query failed")
        elif capability["missing_required_filters"]:
            blockers.append(
                "ffmpeg is missing required filters: "
                + ", ".join(capability["missing_required_filters"])
            )
        if not capability["queries"]["encoders"]["succeeded"]:
            blockers.append("ffmpeg encoder capability query failed")
        elif capability["missing_required_encoders"]:
            blockers.append(
                "ffmpeg is missing required encoders: "
                + ", ".join(capability["missing_required_encoders"])
            )
    for distribution, status in packages.items():
        requirement = f"{distribution}=={status['pinned_version']}"
        if not status["available"]:
            warnings.append(f"optional capability unavailable: {requirement}")
        elif status["installed_version"] is None:
            warnings.append(f"optional capability version metadata unavailable: {requirement}")
        elif not status["matches_pin"]:
            warnings.append(
                f"optional capability version differs: {requirement} "
                f"(installed {status['installed_version']})"
            )
    return {
        "schema_version": "1.0",
        "skill_version": __version__,
        "ready": not blockers,
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
        },
        "python": {"version": sys.version.split()[0], "executable": sys.executable},
        "binaries": {"ffmpeg": ffmpeg, "ffprobe": ffprobe},
        "capabilities": {
            **capability,
            "python_modules": {
                status["module"]: status["available"] for status in packages.values()
            },
            "optional_python_packages": packages,
        },
        "blockers": blockers,
        "warnings": warnings,
        "policy": {
            "downloads_performed": False,
            "models_must_be_local_or_explicitly_approved": True,
        },
        "settings": {},
    }


def format_human(report: dict[str, Any]) -> str:
    status = "ready" if report["ready"] else "not ready"
    lines = [f"codex-video-editor: {status}"]
    for item in report["blockers"]:
        lines.append(f"BLOCKER: {item}")
    for item in report["warnings"]:
        lines.append(f"WARNING: {item}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit JSON")
    args = parser.parse_args(argv)
    report = inspect_environment()
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else format_human(report))
    return 0 if report["ready"] else 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
