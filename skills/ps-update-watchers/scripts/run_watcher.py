#!/usr/bin/env python3
"""Run the installed watcher CLI, or a checkout found beside this skill."""

from __future__ import annotations

import sys
from pathlib import Path


def main() -> int:
    repo_root = Path(__file__).resolve().parents[3]
    if (repo_root / "ps_update_watchers" / "__init__.py").is_file():
        sys.path.insert(0, str(repo_root))
    try:
        from ps_update_watchers.cli import main as cli_main
    except ModuleNotFoundError:
        print(
            "ps_update_watchers is not installed in this Python environment. "
            "Install the wheel/sdist or run `uvx --from ps-update-watchers "
            "ps-update-check ...`; see the ps-update-watchers skill instructions.",
            file=sys.stderr,
        )
        return 2
    return cli_main()


if __name__ == "__main__":
    raise SystemExit(main())
