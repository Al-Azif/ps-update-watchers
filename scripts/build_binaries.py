#!/usr/bin/env python3
"""Build one-file standalone executables for the current operating system."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRIES = {
    "ps4-update-check": ROOT / "packaging" / "pyinstaller" / "ps4_update_check.py",
    "ps5-update-check": ROOT / "packaging" / "pyinstaller" / "ps5_update_check.py",
    "ps-update-check": ROOT / "packaging" / "pyinstaller" / "ps_update_check.py",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dist-dir",
        type=Path,
        default=ROOT / "build" / "binaries",
        help="Directory for the resulting executables.",
    )
    args = parser.parse_args(argv)
    dist_dir = args.dist_dir.resolve()
    work_root = ROOT / "build" / "pyinstaller"
    spec_dir = ROOT / "build" / "specs"
    dist_dir.mkdir(parents=True, exist_ok=True)
    spec_dir.mkdir(parents=True, exist_ok=True)

    for name, entry in ENTRIES.items():
        if not entry.is_file():
            raise FileNotFoundError(entry)
        executable = dist_dir / f"{name}{'.exe' if os.name == 'nt' else ''}"
        executable.unlink(missing_ok=True)
        command = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--clean",
            "--noconfirm",
            "--onefile",
            "--log-level",
            "WARN",
            "--name",
            name,
            "--distpath",
            str(dist_dir),
            "--workpath",
            str(work_root / name),
            "--specpath",
            str(spec_dir),
            str(entry),
        ]
        print(f"Building {name} from {entry.relative_to(ROOT)}", flush=True)
        subprocess.run(command, cwd=ROOT, check=True)
        executable = dist_dir / f"{name}{'.exe' if os.name == 'nt' else ''}"
        if not executable.is_file():
            raise FileNotFoundError(f"PyInstaller did not create {executable}")
        subprocess.run([str(executable), "--version"], cwd=ROOT, check=True)

    print(f"Built and smoke-tested {len(ENTRIES)} executables in {dist_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
