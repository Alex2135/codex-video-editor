from __future__ import annotations

import copy
import hashlib
from pathlib import Path
from typing import Any, Mapping

from codex_video_editor.analyze import attach_semantic_annotations
from codex_video_editor.common import canonical_json_bytes, sha256_bytes
from codex_video_editor.project import load_inputs_manifest, put_artifact


def candidate_id(input_id: str) -> str:
    return f"candidate-{input_id}"


def bind_narrative(
    narrative: Mapping[str, Any], analysis_index_sha256: str
) -> dict[str, Any]:
    result = copy.deepcopy(dict(narrative))
    result["analysis_index_sha256"] = analysis_index_sha256
    for alternative in result["alternatives"]:
        for beat in alternative["beats"]:
            for evidence in beat["evidence"]:
                evidence["candidate_id"] = candidate_id(evidence["input_id"])
    return result


def put_complete_analysis_index(
    project: Path, revision: str = "r0001"
) -> dict[str, str]:
    manifest = load_inputs_manifest(project)
    sources: list[dict[str, Any]] = []
    annotations: list[dict[str, Any]] = []
    total_duration_us = 0
    for item in manifest["inputs"]:
        input_id = item["input_id"]
        source_hash = item["sha256"]
        signature = hashlib.sha256(f"test-analysis:{input_id}".encode()).hexdigest()
        cache_key = hashlib.sha256(
            f"{source_hash}\0{signature}".encode("utf-8")
        ).hexdigest()
        probe = item.get("probe", {})
        duration_us = int(probe.get("duration_us", 1_000_000))
        total_duration_us += duration_us
        candidates: list[dict[str, Any]] = []
        if item["kind"] == "video":
            midpoint_us = duration_us // 2
            candidates.append(
                {
                    "id": candidate_id(input_id),
                    "start": 0.0,
                    "end": duration_us / 1_000_000,
                    "duration": duration_us / 1_000_000,
                    "temporal_strip": [midpoint_us / 1_000_000],
                    "evidence_frames": [
                        {
                            "path": f"frames/{input_id}-middle.jpg",
                            "source_time": midpoint_us / 1_000_000,
                        }
                    ],
                }
            )
            annotations.append(
                {
                    "input_id": input_id,
                    "candidate_id": candidate_id(input_id),
                    "subject": "Registered test footage",
                    "action": "contains the planned edit moments",
                    "place": "the registered scene",
                    "mood": "editorially usable",
                    "camera_behavior": "stable test framing",
                    "continuity_anchors": [input_id],
                    "usable_source_start_us": 0,
                    "usable_source_duration_us": duration_us,
                    "confidence": 1.0,
                    "evidence_timecodes_us": [midpoint_us],
                }
            )
        sources.append(
            {
                "schema_version": "1.0",
                "analyzer_version": "test",
                "analysis_signature": signature,
                "cache_key": cache_key,
                "input_id": input_id,
                "source_hash": source_hash,
                "candidates": candidates,
            }
        )
    machine = {
        "schema_version": "1.0",
        "source_count": len(sources),
        "total_duration": total_duration_us / 1_000_000,
        "sources": sources,
        "input_manifest_sha256": sha256_bytes(canonical_json_bytes(manifest)),
        "beat_maps": {},
    }
    complete = attach_semantic_annotations(
        machine,
        {"schema_version": "1.0", "annotations": annotations},
    )
    return put_artifact(project, revision, "analysis-index", complete)
