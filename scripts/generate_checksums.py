#!/usr/bin/env python3
"""Write a sha256sum-compatible SHA256SUMS file for release assets."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path


def _digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", nargs="?", type=Path, default=Path("release-assets"))
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args(argv)
    directory = args.directory.resolve()
    output = (args.output or (directory / "SHA256SUMS")).resolve()
    assets = sorted(
        path
        for path in directory.iterdir()
        if path.is_file() and path.name != "SHA256SUMS" and not path.name.endswith(".sha256")
    )
    if not assets:
        raise SystemExit(f"No release assets found in {directory}")
    lines = [f"{_digest(path)}  {path.name}" for path in assets]
    output.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote {output} with {len(assets)} checksums")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
