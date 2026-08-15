from __future__ import annotations

import importlib
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Callable

import pytest


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
CLI_NAMES = ("codex-video-analyze", "codex-video-storyboard")


def _configured_commands() -> dict[str, str]:
    configuration = tomllib.loads(
        (REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    return configuration["project"]["scripts"]


def _load_entrypoint(target: str) -> Callable[[list[str] | None], int]:
    module_name, attribute = target.split(":", maxsplit=1)
    command = getattr(importlib.import_module(module_name), attribute)
    assert callable(command)
    return command


@pytest.mark.parametrize("command_name", CLI_NAMES)
def test_pyproject_entrypoint_resolves_and_shows_help(
    command_name: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    command = _load_entrypoint(_configured_commands()[command_name])

    with pytest.raises(SystemExit) as raised:
        command(["--help"])

    assert raised.value.code == 0
    assert command_name.removeprefix("codex-video-") in capsys.readouterr().out.lower()


@pytest.mark.parametrize("script_name", ("analyze.py", "storyboard.py"))
def test_repository_wrapper_shows_the_same_installed_help(script_name: str) -> None:
    completed = subprocess.run(
        [sys.executable, str(REPOSITORY_ROOT / "scripts" / script_name), "--help"],
        cwd=REPOSITORY_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert script_name.removesuffix(".py") in completed.stdout.lower()
