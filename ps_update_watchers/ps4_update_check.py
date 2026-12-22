#!/usr/bin/env python3
"""
File name: ps4-update-check.py
Author: Al Azif
Created: 2026-04-23
Version: 1.0.0
Description:
    Check the PS4 update list and download new PUPs when it changes.

    Cron-friendly: exits 0 on no-change, logs to a rotating file next to the
    script, uses a shared lock to prevent overlapping/cross-platform runs, and
    downloads atomically with checksum verification and resumable partials.
License: GPLv3
Contact: https://github.com/Al-Azif
Dependencies:
    Python 3.10+ and the sibling module ps_update_core.py (standard library only).
Changelog:
    1.0.0
        - Initial public release.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from datetime import timedelta
from pathlib import Path

from ps_update_core import (
    DOWNLOAD_CHUNK,
    LOG_BACKUP_COUNT,
    LOG_MAX_BYTES,
    MAX_XML_BYTES,
    REGIONS,
    SHARED_LOCK_FILENAME,
    XML_PARSER_DESCRIPTION,
    FileLock,
    HttpClient,
    ParsedUpdate,
    PlatformSpec,
    ProtocolError,
    atomic_write_text,
    configure_logging,
    download_file,
    extract_checksum_from_url,
    hash_file,
    parse_xml_root,
    run_check,
    validate_http_url,
    validate_label,
    validate_safe_label,
)
from ps_update_core import save_updatelist_xml as save_xml_file
from ps_update_core import sweep_stale_partials as sweep_partial_files

from ._version import __version__

# Matches the endpoints fetched by PS4 consoles.
URL_TEMPLATE = (
    "http://f{region}01.ps4.update.playstation.net/update/ps4/list/{region}/ps4-updatelist.xml"
)

# PS4 PUP URLs embed an MD5 of the file in the path (`/sys_<32 hex>/` or
# `/rec_<32 hex>/`). It is used to reuse existing files and verify downloads.
# Legacy exported constant; core extraction is authoritative.
PUP_CHECKSUM_RE = re.compile(r"/(?:sys|rec)_([0-9a-fA-F]{32})/")

DEFAULT_REGION = "us"


def _default_base_dir() -> Path:
    """Choose a writable working root without assuming a source checkout."""
    env_dir = os.environ.get("BASE_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path.cwd().resolve()


BASE_DIR = _default_base_dir()
STATE_FILENAME = ".ps4-updatelist.last-modified"
LOG_FILENAME = "ps4-update-check.log"
STATE_FILE = BASE_DIR / STATE_FILENAME
LOG_FILE = BASE_DIR / LOG_FILENAME
LOCK_FILE = BASE_DIR / SHARED_LOCK_FILENAME
SYSTEM_DIR = BASE_DIR / "System"
RECOVERY_DIR = BASE_DIR / "Recovery"


def set_base_dir(base_dir: Path | str) -> None:
    """Update the output root and the path constants derived from it."""
    global BASE_DIR, STATE_FILE, LOG_FILE, LOCK_FILE, SYSTEM_DIR, RECOVERY_DIR
    BASE_DIR = Path(base_dir).expanduser().resolve()
    STATE_FILE = BASE_DIR / STATE_FILENAME
    LOG_FILE = BASE_DIR / LOG_FILENAME
    LOCK_FILE = BASE_DIR / SHARED_LOCK_FILENAME
    SYSTEM_DIR = BASE_DIR / "System"
    RECOVERY_DIR = BASE_DIR / "Recovery"


def use_legacy_script_dir(script_dir: Path | str) -> None:
    """Preserve the legacy launcher default: output beside the script."""
    if "BASE_DIR" not in os.environ:
        set_base_dir(script_dir)


DRIFT_TOLERANCE = timedelta(seconds=5)
USER_AGENT = "Mozilla/5.0 (PS4-Update-Checker/2.0)"
# Legacy exported alias; core enforces the same allowed schemes.
ALLOWED_PUP_SCHEMES = ("http", "https")
ALLOWED_HOST_SUFFIXES = ("ps4.update.playstation.net",)
XML_PREFIX = "ps4-updatelist"
PUP_PREFIX = "PS4UPDATE"
PARTIAL_GLOBS = (f"{PUP_PREFIX}_*.PUP.*.partial",)
# Legacy exported alias; the core logs this after lock acquisition.
_XML_PARSER = XML_PARSER_DESCRIPTION

LOGGER = logging.getLogger("ps4_update_check")
LOGGER.addHandler(logging.NullHandler())


def _validate_official_url(url: str) -> str:
    return validate_http_url(url, ALLOWED_HOST_SUFFIXES, purpose="PS4 URL")


def _default_client() -> HttpClient:
    return HttpClient(_validate_official_url, user_agent=USER_AGENT)


def setup_logging(log_file: Path | None = None) -> logging.Handler:
    """Configure the PS4 logger without modifying the root logger."""
    target = Path(log_file) if log_file is not None else LOG_FILE
    handler = configure_logging(
        target,
        LOGGER,
        max_bytes=LOG_MAX_BYTES,
        backup_count=LOG_BACKUP_COUNT,
    )
    return handler


def acquire_lock() -> FileLock:
    """Compatibility helper; returns an acquired shared lock or exits 0."""
    lock = FileLock(LOCK_FILE)
    if not lock.acquire():
        LOGGER.info("Another run is in progress; exiting.")
        raise SystemExit(0)
    return lock


def write_state_atomic(text: str) -> None:
    atomic_write_text(STATE_FILE, text)


def fetch_last_modified(url: str) -> str:
    """HEAD *url* and return Last-Modified (kept for external callers)."""
    return _default_client().head_last_modified(url, logger=LOGGER)


def fetch_xml(url: str) -> bytes:
    """GET and return a size-bounded updatelist XML body."""
    result = _default_client().get_bounded(
        url,
        max_bytes=MAX_XML_BYTES,
        timeout=60.0,
        logger=LOGGER,
    )
    return result.body


def parse_updatelist(xml_bytes: bytes) -> tuple[str, str, str, str]:
    """Return (label, safe_label, system_url, recovery_url) for PS4 XML."""
    root = parse_xml_root(xml_bytes)
    system_pup = root.find(".//system_pup")
    if system_pup is None:
        raise ProtocolError("No <system_pup> tag in updatelist XML")
    raw_label = system_pup.get("label")
    if not raw_label:
        raise ProtocolError("<system_pup> has no label attribute")
    label = validate_label(raw_label)

    sys_image = system_pup.find("./update_data/image")
    rec_image = root.find(".//recovery_pup/image")
    if sys_image is None or not sys_image.text or not sys_image.text.strip():
        raise ProtocolError("Missing system PUP image URL")
    if rec_image is None or not rec_image.text or not rec_image.text.strip():
        raise ProtocolError("Missing recovery PUP image URL")

    sys_url = _validate_official_url(sys_image.text.strip())
    rec_url = _validate_official_url(rec_image.text.strip())

    safe_label = re.sub(r"[^A-Za-z0-9]", "", label)
    if not safe_label:
        raise ProtocolError(f"Label {label!r} has no alphanumeric characters")
    validate_safe_label(safe_label)

    return label, safe_label, sys_url, rec_url


def _make_update_info(
    xml_bytes: bytes,
    region: str,
    client: HttpClient,
    logger: logging.Logger,
) -> ParsedUpdate:
    del region, client, logger  # PS4 recovery URL comes from the XML itself.
    label, safe_label, system_url, recovery_url = parse_updatelist(xml_bytes)
    return ParsedUpdate(
        label=label,
        safe_label=safe_label,
        system_url=system_url,
        recovery_url=recovery_url,
    )


def extract_pup_checksum(url: str) -> str | None:
    return extract_checksum_from_url(url, algorithm="md5")


def md5_of(path: Path) -> str:
    return hash_file(path, algorithm="md5")


def save_updatelist_xml(xml_bytes: bytes, safe_label: str) -> Path:
    return save_xml_file(
        BASE_DIR,
        XML_PREFIX,
        safe_label,
        xml_bytes,
        logger=LOGGER,
    )


def download(url: str, dest: Path, expected_md5: str | None = None) -> Path:
    return download_file(
        _default_client(),
        url,
        Path(dest),
        expected_checksum=expected_md5,
        checksum_algorithm="md5",
        chunk_size=DOWNLOAD_CHUNK,
        logger=LOGGER,
    )


def sweep_stale_partials() -> None:
    sweep_partial_files(BASE_DIR, PARTIAL_GLOBS, logger=LOGGER)


def make_spec() -> PlatformSpec:
    return PlatformSpec(
        name="ps4",
        url_template=URL_TEMPLATE,
        allowed_host_suffixes=ALLOWED_HOST_SUFFIXES,
        checksum_algorithm="md5",
        pup_prefix=PUP_PREFIX,
        xml_prefix=XML_PREFIX,
        state_filename=STATE_FILENAME,
        parse_update=_make_update_info,
        user_agent=USER_AGENT,
        regions=REGIONS,
        default_region=DEFAULT_REGION,
        drift_tolerance=DRIFT_TOLERANCE,
        partial_globs=PARTIAL_GLOBS,
        max_xml_bytes=MAX_XML_BYTES,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="ps4-update-check",
        description="Check the PS4 update list and download new PUPs when it changes.",
    )
    parser.add_argument(
        "--region",
        default=DEFAULT_REGION,
        choices=REGIONS,
        help=f"PS4 update region code (default: {DEFAULT_REGION}).",
    )
    parser.add_argument(
        "--base-dir",
        type=Path,
        default=None,
        help="Output directory (default: BASE_DIR or the working directory).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser.parse_args(argv)


def check_updates(
    region: str = DEFAULT_REGION,
    base_dir: Path | str | None = None,
    logger: logging.Logger | None = None,
    **kwargs,
) -> int:
    """Reusable integration entry point; returns the cron-style exit code."""
    return run_check(
        make_spec(),
        Path(base_dir or BASE_DIR).resolve(),
        region=region,
        logger=logger or LOGGER,
        **kwargs,
    )


def main(argv: list[str] | None = None) -> int:
    """Run one check-and-maybe-download pass."""
    args = parse_args(argv)
    base_dir = (args.base_dir or BASE_DIR).expanduser().resolve()
    try:
        setup_logging(base_dir / LOG_FILENAME)
    except OSError as exc:
        print(f"Could not configure PS4 logging: {exc}", file=sys.stderr)
        return 1
    return check_updates(region=args.region, base_dir=base_dir)


if __name__ == "__main__":
    sys.exit(main())
