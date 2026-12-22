#!/usr/bin/env python3
"""Build the portable Agent Skill zip release asset."""

from __future__ import annotations

import argparse
import hashlib
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent
for _path in (ROOT, SCRIPTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from validate_skill import DEFAULT_SKILL_DIR, validate_skill  # noqa: E402

from ps_update_watchers import __version__  # noqa: E402


def package_skill(output_dir: Path, skill_dir: Path = DEFAULT_SKILL_DIR) -> Path:
    errors = validate_skill(skill_dir)
    if errors:
        raise ValueError("invalid skill: " + "; ".join(errors))
    output_dir.mkdir(parents=True, exist_ok=True)
    archive = output_dir / f"ps-update-watchers-skill-{__version__}.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        for path in sorted(skill_dir.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            arcname = Path("ps-update-watchers") / path.relative_to(skill_dir)
            bundle.write(path, arcname=str(arcname))
        bundle.write(ROOT / "LICENSE", arcname="ps-update-watchers/LICENSE")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_name(archive.name + ".sha256").write_text(
        f"{digest}  {archive.name}\n", encoding="utf-8"
    )
    return archive


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "release-assets")
    parser.add_argument("--skill-dir", type=Path, default=DEFAULT_SKILL_DIR)
    args = parser.parse_args(argv)
    archive = package_skill(args.output_dir, args.skill_dir)
    print(f"Packaged Agent Skill: {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
