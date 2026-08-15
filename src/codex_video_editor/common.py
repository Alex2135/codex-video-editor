"""Small deterministic I/O primitives shared by the video editor tools."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Mapping, TypeAlias


# A recursive alias cannot be expressed portably at runtime on every supported
# Python version. The public helpers accept JSON-compatible values and perform
# their own strict serialization check.
JSONValue: TypeAlias = Any


class DataError(ValueError):
    """Raised when a persisted artifact cannot be decoded safely."""


def canonical_json_bytes(value: Any) -> bytes:
    """Serialize a JSON value in the canonical form used for hashes and files.

    This is intentionally a small, documented canonicalization profile rather
    than an implementation of RFC 8785.  Project artifacts contain integers for
    time values and must not contain NaN or infinity, so sorted compact JSON is
    stable across supported Python versions.
    """

    try:
        text = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        raise DataError(f"value is not canonical JSON: {exc}") from exc
    return text.encode("utf-8")


def canonical_json_text(value: Any, *, newline: bool = True) -> str:
    """Return canonical UTF-8 JSON as text, optionally ending in one newline."""

    text = canonical_json_bytes(value).decode("utf-8")
    return text + ("\n" if newline else "")


def sha256_bytes(data: bytes) -> str:
    """Return a lowercase SHA-256 hex digest."""

    return hashlib.sha256(data).hexdigest()


def sha256_json(value: Any) -> str:
    """Hash a value after canonical JSON serialization."""

    return sha256_bytes(canonical_json_bytes(value))


def sha256_file(path: Path | str, *, chunk_size: int = 1024 * 1024) -> str:
    """Hash a file without loading it into memory."""

    digest = hashlib.sha256()
    resolved = Path(path)
    try:
        with resolved.open("rb") as stream:
            while chunk := stream.read(chunk_size):
                digest.update(chunk)
    except OSError as exc:
        raise DataError(f"cannot hash {resolved}: {exc}") from exc
    return digest.hexdigest()


def load_json(path: Path | str) -> dict[str, Any]:
    """Load a JSON object and reject non-object top-level values."""

    source = Path(path)
    try:
        value = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise DataError(f"cannot read JSON object {source}: {exc}") from exc
    if not isinstance(value, dict):
        raise DataError(f"JSON artifact must contain an object: {source}")
    return value


def atomic_write_bytes(path: Path | str, data: bytes) -> Path:
    """Atomically replace a file with bytes using a sibling temporary file."""

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return destination


def write_json(path: Path | str, value: Mapping[str, Any]) -> Path:
    """Write an object in the project's canonical JSON representation."""

    return atomic_write_bytes(path, canonical_json_bytes(value) + b"\n")


def append_jsonl(path: Path | str, value: Mapping[str, Any]) -> Path:
    """Append one canonical record to a JSON Lines log and flush it to disk."""

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    line = canonical_json_bytes(value) + b"\n"
    try:
        with destination.open("ab") as stream:
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        raise DataError(f"cannot append JSON Lines record to {destination}: {exc}") from exc
    return destination


def load_jsonl(path: Path | str) -> list[dict[str, Any]]:
    """Load a JSON Lines file, reporting the exact malformed line."""

    source = Path(path)
    if not source.exists():
        return []
    records: list[dict[str, Any]] = []
    try:
        lines = source.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise DataError(f"cannot read JSON Lines artifact {source}: {exc}") from exc
    for line_number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise DataError(f"invalid JSON at {source}:{line_number}: {exc.msg}") from exc
        if not isinstance(record, dict):
            raise DataError(f"record at {source}:{line_number} must be an object")
        records.append(record)
    return records
