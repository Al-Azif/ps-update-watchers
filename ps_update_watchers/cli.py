"""Unified command-line interface for one-shot PS4/PS5 update checks."""

from __future__ import annotations

import argparse

from ps_update_core import DEFAULT_REGION, REGIONS

from . import ps4_update_check, ps5_update_check
from ._version import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ps-update-check",
        description=(
            "Check official update lists and download verified PS4/PS5 PUPs when a "
            "release changes. Each invocation is one check pass."
        ),
    )
    parser.add_argument(
        "--platform",
        choices=("ps4", "ps5", "all"),
        default="all",
        help="Console platform to check; all runs PS4 then PS5 (default: all).",
    )
    parser.add_argument(
        "--region",
        default=DEFAULT_REGION,
        choices=REGIONS,
        help=f"Region code (default: {DEFAULT_REGION}).",
    )
    parser.add_argument(
        "--base-dir",
        type=str,
        default=None,
        help="State, log, XML, and PUP output directory.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    selected = ("ps4", "ps5") if args.platform == "all" else (args.platform,)
    adapters = {"ps4": ps4_update_check, "ps5": ps5_update_check}
    result = 0
    for platform in selected:
        child_args = ["--region", args.region]
        if args.base_dir is not None:
            child_args.extend(["--base-dir", args.base_dir])
        code = adapters[platform].main(child_args)
        if code != 0:
            result = code
    return result
