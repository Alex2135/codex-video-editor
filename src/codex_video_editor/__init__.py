"""Reproducible local video editing helpers for the Codex skill."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("codex-video-editor")
except PackageNotFoundError:  # pragma: no cover - source checkout
    __version__ = "0.1.0"

__all__ = ["__version__"]
