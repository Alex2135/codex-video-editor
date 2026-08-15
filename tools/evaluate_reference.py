#!/usr/bin/env python3
"""Score held-out local reference media without exposing it to editing code."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Sequence


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = REPOSITORY_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from codex_video_editor.common import canonical_json_bytes  # noqa: E402
from codex_video_editor.reference_eval import (  # noqa: E402
    ALLOWED_PREFIX_SECONDS,
    ReferenceEvaluationError,
    audit_visual_source_coverage,
    score_candidate_prefix,
    validate_evaluation_run_id,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    score = subparsers.add_parser(
        "score",
        help="score an existing candidate against an exact held-out prefix",
    )
    score.add_argument("--candidate", type=Path, required=True)
    score.add_argument("--target", type=Path, required=True)
    score.add_argument(
        "--render-lock",
        type=Path,
        required=True,
        help="exact completed render-lock.json that produced --candidate",
    )
    score.add_argument(
        "--prefix-seconds",
        type=int,
        choices=sorted(ALLOWED_PREFIX_SECONDS),
        required=True,
    )
    score.add_argument("--run-id", required=True)
    score.add_argument("--output", type=Path, required=True)
    score.add_argument("--ffmpeg", default="ffmpeg")
    score.add_argument("--ffprobe", default="ffprobe")

    coverage = subparsers.add_parser(
        "coverage",
        help="UNSAFE maintainer-only aggregate source-coverage diagnostic",
    )
    coverage.add_argument("--target", type=Path, required=True)
    coverage.add_argument(
        "--source",
        type=Path,
        action="append",
        required=True,
        help="source media in required order; repeat this option",
    )
    coverage.add_argument(
        "--prefix-seconds",
        type=int,
        choices=sorted(ALLOWED_PREFIX_SECONDS),
        required=True,
    )
    coverage.add_argument("--run-id", required=True)
    coverage.add_argument("--output", type=Path, required=True)
    coverage.add_argument(
        "--unsafe-maintainer-source-audit",
        action="store_true",
        help="explicitly enable target-vs-source diagnostic; never use for editing",
    )
    coverage.add_argument("--ffmpeg", default="ffmpeg")
    coverage.add_argument("--ffprobe", default="ffprobe")
    return parser


def _paths_alias(first: Path, second: Path) -> bool:
    if first == second:
        return True
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _reserve_report(output: Path, protected_paths: Sequence[Path]) -> tuple[Path, int]:
    destination = output.expanduser().resolve()
    for protected in protected_paths:
        resolved = protected.expanduser().resolve()
        if _paths_alias(destination, resolved):
            raise ReferenceEvaluationError(
                "output must not alias evaluated media or candidate provenance"
            )
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(
            destination,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
    except FileExistsError as exc:
        raise ReferenceEvaluationError(
            f"refusing to overwrite existing evaluation report: {destination}"
        ) from exc
    return destination, descriptor


def _write_reserved_report(descriptor: int, report: dict) -> None:
    with os.fdopen(descriptor, "wb", closefd=False) as stream:
        stream.write(canonical_json_bytes(report) + b"\n")
        stream.flush()
        os.fsync(stream.fileno())


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    destination: Path | None = None
    descriptor: int | None = None
    report_completed = False
    try:
        validate_evaluation_run_id(args.run_id)
        if args.command == "coverage" and not args.unsafe_maintainer_source_audit:
            raise ReferenceEvaluationError(
                "source coverage audit is disabled by default; pass "
                "--unsafe-maintainer-source-audit only for maintainer diagnostics"
            )
        if args.command == "score":

            def reserve_after_candidate_validation() -> None:
                nonlocal destination, descriptor
                destination, descriptor = _reserve_report(
                    args.output,
                    [args.target, args.candidate, args.render_lock],
                )

            report = score_candidate_prefix(
                args.candidate,
                args.target,
                prefix_seconds=args.prefix_seconds,
                render_lock=args.render_lock,
                evaluation_run_id=args.run_id,
                ffmpeg=args.ffmpeg,
                ffprobe=args.ffprobe,
                _before_target=reserve_after_candidate_validation,
            )
        else:
            destination, descriptor = _reserve_report(
                args.output,
                [args.target, *args.source],
            )
            report = audit_visual_source_coverage(
                args.target,
                args.source,
                prefix_seconds=args.prefix_seconds,
                evaluation_run_id=args.run_id,
                unsafe_maintainer_mode=args.unsafe_maintainer_source_audit,
                ffmpeg=args.ffmpeg,
                ffprobe=args.ffprobe,
            )
        _write_reserved_report(descriptor, report)
        os.close(descriptor)
        descriptor = None
        report_completed = True
        print(
            json.dumps(
                {
                    "evaluation_run_id": report["evaluation_run_id"],
                    "evaluation_type": report["evaluation_type"],
                    "report": str(destination),
                    "schema_version": report["schema_version"],
                },
                sort_keys=True,
            )
        )
    except (OSError, ReferenceEvaluationError, ValueError) as exc:
        print(f"reference evaluation failed: {exc}", file=sys.stderr)
        return 2
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if destination is not None and not report_completed:
            destination.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
