#!/usr/bin/env python3
"""Validate the portable Agent Skill in ``skills/ps-update-watchers``."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SKILL_DIR = ROOT / "skills" / "ps-update-watchers"
NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def _read_frontmatter(text: str) -> tuple[dict[str, str], list[str]]:
    errors: list[str] = []
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, ["SKILL.md must start with YAML frontmatter delimited by ---"]
    try:
        end = lines.index("---", 1)
    except ValueError:
        return {}, ["SKILL.md frontmatter is missing its closing ---"]

    fields: dict[str, str] = {}
    for line in lines[1:end]:
        if not line.strip():
            continue
        if line[:1].isspace() or ":" not in line:
            errors.append(
                f"unsupported frontmatter line: {line!r}; keep fields as single-line scalars"
            )
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if key in fields:
            errors.append(f"duplicate frontmatter field: {key}")
        if not value:
            errors.append(f"frontmatter field {key!r} is empty")
        fields[key] = value
    return fields, errors


def validate_skill(skill_dir: Path = DEFAULT_SKILL_DIR) -> list[str]:
    skill_dir = Path(skill_dir)
    errors: list[str] = []
    skill_file = skill_dir / "SKILL.md"
    if not skill_file.is_file():
        return [f"missing {skill_file}"]
    if skill_dir.name != "ps-update-watchers":
        errors.append("skill directory must be named ps-update-watchers")

    text = skill_file.read_text(encoding="utf-8")
    fields, frontmatter_errors = _read_frontmatter(text)
    errors.extend(frontmatter_errors)
    name = fields.get("name", "")
    description = fields.get("description", "")
    if name != "ps-update-watchers" or not NAME_RE.fullmatch(name):
        errors.append("frontmatter name must be exactly ps-update-watchers")
    if not 1 <= len(description) <= 1024:
        errors.append("frontmatter description must contain 1-1024 characters")

    run_script = skill_dir / "scripts" / "run_watcher.py"
    if not run_script.is_file():
        errors.append(f"missing helper script: {run_script.relative_to(ROOT)}")
    if "ps-update-check" not in text:
        errors.append("SKILL.md must document the ps-update-check command")
    if "--base-dir" not in text:
        errors.append("SKILL.md must tell agents to choose an explicit --base-dir")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("skill_dir", nargs="?", type=Path, default=DEFAULT_SKILL_DIR)
    args = parser.parse_args(argv)
    errors = validate_skill(args.skill_dir)
    if errors:
        for error in errors:
            print(f"skill validation failed: {error}", file=sys.stderr)
        return 1
    print(f"Validated Agent Skill at {args.skill_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
