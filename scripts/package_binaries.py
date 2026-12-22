#!/usr/bin/env python3
"""Archive PyInstaller outputs with README, LICENSE, and a SHA-256 checksum."""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BINARIES = ("ps4-update-check", "ps5-update-check", "ps-update-check")


def _clean_version(value: str) -> str:
    version = value.strip().removeprefix("v")
    if not version or any(ch not in "0123456789abcdefghijklmnopqrstuvwxyz.-" for ch in version):
        raise ValueError(f"invalid release version: {value!r}")
    return version


def _release_label() -> str:
    system = platform.system().lower()
    system_name = {"darwin": "macos", "windows": "windows", "linux": "linux"}.get(system, system)
    machine = platform.machine().lower()
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "arm64", "aarch64": "arm64"}.get(
        machine, machine or "unknown"
    )
    return f"{system_name}-{arch}"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_checksum(path: Path) -> None:
    checksum_path = path.with_name(path.name + ".sha256")
    checksum_path.write_text(f"{_sha256(path)}  {path.name}\n", encoding="utf-8")


def package_binaries(
    dist_dir: Path,
    output_dir: Path,
    version: str,
    label: str | None = None,
) -> Path:
    version = _clean_version(version)
    label = label or _release_label()
    extension = ".exe" if os.name == "nt" else ""
    binaries = [dist_dir / f"{name}{extension}" for name in BINARIES]
    missing = [str(path) for path in binaries if not path.is_file()]
    if missing:
        raise FileNotFoundError("missing built executables: " + ", ".join(missing))

    output_dir.mkdir(parents=True, exist_ok=True)
    stem = f"ps-update-watchers-{version}-{label}"
    archive = output_dir / (stem + (".zip" if os.name == "nt" else ".tar.gz"))
    if os.name == "nt":
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for binary in binaries:
                bundle.write(binary, arcname=binary.name)
            for extra in ("README.md", "LICENSE"):
                bundle.write(ROOT / extra, arcname=extra)
    else:
        with tarfile.open(archive, "w:gz") as bundle:
            for binary in binaries:
                bundle.add(binary, arcname=binary.name)
            for extra in ("README.md", "LICENSE"):
                bundle.add(ROOT / extra, arcname=extra)
    _write_checksum(archive)
    return archive


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist-dir", type=Path, default=ROOT / "build" / "binaries")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "release-assets")
    parser.add_argument("--version", required=True, help="Release version or v-prefixed tag.")
    parser.add_argument(
        "--label", default=None, help="Override auto-detected OS-architecture label."
    )
    args = parser.parse_args(argv)
    archive = package_binaries(args.dist_dir, args.output_dir, args.version, args.label)
    print(f"Packaged {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
