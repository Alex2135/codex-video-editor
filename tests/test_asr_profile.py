from __future__ import annotations

from pathlib import Path
from typing import Any

from tools.profile_asr import DEFAULT_LIMIT_BYTES, profile_asr


def _files(tmp_path: Path) -> tuple[Path, Path]:
    model = tmp_path / "base-model"
    model.mkdir()
    (model / "model.bin").write_bytes(b"local model weights")
    audio = tmp_path / "voice.wav"
    audio.write_bytes(b"representative local audio")
    return model, audio


def test_profile_asr_is_local_content_bound_and_under_limit(tmp_path: Path) -> None:
    model, audio = _files(tmp_path)
    peaks = iter([100_000_000, 1_500_000_000])
    calls: dict[str, Any] = {}

    def transcriber(path: Path, **kwargs: Any) -> dict[str, Any]:
        calls["path"] = path
        calls.update(kwargs)
        return {"segments": [{"text": "mock"}]}

    report = profile_asr(
        model,
        audio,
        transcriber=transcriber,
        peak_reader=lambda: next(peaks),
    )

    assert calls["model_variant"] == "base"
    assert calls["_model_identity"]["tree_sha256"] == report["model_tree_sha256"]
    assert report["profile"] == "faster-whisper-base-cpu-int8-batch-1"
    assert report["peak_rss_bytes"] == 1_500_000_000
    assert report["limit_bytes"] == DEFAULT_LIMIT_BYTES
    assert report["passed"] is True
    assert report["downloads_performed"] is False


def test_profile_asr_fails_at_two_gigabyte_limit(tmp_path: Path) -> None:
    model, audio = _files(tmp_path)
    peaks = iter([100_000_000, DEFAULT_LIMIT_BYTES])
    report = profile_asr(
        model,
        audio,
        transcriber=lambda *_args, **_kwargs: {"segments": []},
        peak_reader=lambda: next(peaks),
    )

    assert report["passed"] is False
