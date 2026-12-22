#!/usr/bin/env python3
"""Verify that a release tag matches the package and core versions."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ps_update_core  # noqa: E402
from ps_update_watchers import __version__  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", help="Git tag such as v1.0.0, or the bare version.")
    args = parser.parse_args(argv)
    tag = args.tag.strip()
    if tag not in {__version__, f"v{__version__}"}:
        print(
            f"Release tag {tag!r} does not match package version v{__version__}",
            file=sys.stderr,
        )
        return 1
    if ps_update_core.__version__ != __version__:
        print(
            "ps_update_core.__version__ must match ps_update_watchers.__version__: "
            f"{ps_update_core.__version__!r} != {__version__!r}",
            file=sys.stderr,
        )
        return 1
    print(f"Release version verified: {tag}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
