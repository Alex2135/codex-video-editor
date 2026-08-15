#!/usr/bin/env python3
"""Vendored dependency-free validation for this repository's root skill."""

from __future__ import annotations

import re
import sys
from pathlib import Path


NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def validate(path: Path) -> list[str]:
    errors: list[str] = []
    skill = path / "SKILL.md"
    agent = path / "agents" / "openai.yaml"
    if not skill.exists():
        return ["SKILL.md is missing"]
    text = skill.read_text(encoding="utf-8")
    match = re.match(r"\A---\n(?P<header>.*?)\n---\n", text, re.DOTALL)
    if not match:
        errors.append("SKILL.md must begin with YAML frontmatter")
        return errors
    header = match.group("header")
    fields: dict[str, str] = {}
    for line in header.splitlines():
        if ":" not in line:
            errors.append(f"invalid frontmatter line: {line}")
            continue
        key, value = line.split(":", 1)
        fields[key.strip()] = value.strip().strip('"').strip("'")
    if set(fields) != {"name", "description"}:
        errors.append("frontmatter must contain only name and description")
    name = fields.get("name", "")
    if not NAME_RE.fullmatch(name):
        errors.append("name must be lowercase hyphen-case")
    if not fields.get("description") or "TODO" in fields.get("description", ""):
        errors.append("description is missing or unfinished")
    if len(text.splitlines()) > 500:
        errors.append("SKILL.md exceeds 500 lines")
    if not agent.exists():
        errors.append("agents/openai.yaml is missing")
    else:
        agent_text = agent.read_text(encoding="utf-8")
        if f"${name}" not in agent_text:
            errors.append("default_prompt must mention the skill with $name")
    return errors


def main() -> int:
    path = Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    errors = validate(path)
    if errors:
        for error in errors:
            print(f"ERROR: {error}")
        return 1
    print("Skill is valid!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
