#!/usr/bin/env python3
"""
File name: ps5-update-check.py
Author: Al Azif
Created: 2026-04-23
Version: 1.0.0
Description:
    Check the PS5 update list and download new PUPs when it changes.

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
from urllib.parse import urlsplit, urlunsplit

from ps_update_core import (
    DOWNLOAD_CHUNK,
    LOG_BACKUP_COUNT,
    LOG_MAX_BYTES,
    MAX_RECOVERY_PAGE_BYTES,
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

# The `tJMRE80IbXnE9YuG0jzTXgKEjIMoabr6` segment is an opaque token baked into
# PS5 firmware update requests.
URL_TEMPLATE = "http://f{region}01.ps5.update.playstation.net/update/ps5/official/tJMRE80IbXnE9YuG0jzTXgKEjIMoabr6/list/{region}/updatelist.xml"

# Sony publishes the PS5 recovery PUP only on the reinstall support page.
RECOVERY_PAGE_URL = "https://www.playstation.com/en-us/support/hardware/ps5/system-software/"

# Match only rec_ URLs and an exact 64-hex SHA-256 in the known CDN path shape.
RECOVERY_URL_RE = re.compile(
    r"https://pc\.ps5\.update\.playstation\.net/update/ps5/official/"
    r"[A-Za-z0-9]+/image/[0-9]{4}_[0-9]{4}/rec_[0-9a-fA-F]{64}/PS5UPDATE\.PUP"
)

# PS5 system_pup@label shape: "YY.QQ-MAJOR.MINOR.BUILD.PATCH-TRAILING".
# Example: "26.03-13.20.00.06-00.00.00.0.1" -> "1320".
PS5_LABEL_RE = re.compile(r"^[0-9]+\.[0-9]+-([0-9]+)\.([0-9]+)\.")

# PS5 PUP URLs embed a SHA-256 in the path (`/sys_<64 hex>/` or `/rec_<64 hex>/`).
# Legacy exported constant; core extraction is authoritative.
PUP_CHECKSUM_RE = re.compile(r"/(?:sys|rec)_([0-9a-fA-F]{64})/")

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
STATE_FILENAME = ".ps5-updatelist.last-modified"
LOG_FILENAME = "ps5-update-check.log"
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
USER_AGENT = "Mozilla/5.0 (PS5-Update-Checker/2.0)"
# Legacy exported alias; core enforces the same allowed schemes.
ALLOWED_PUP_SCHEMES = ("http", "https")
ALLOWED_HOST_SUFFIXES = ("ps5.update.playstation.net", "playstation.com")
# Preserve the historical PS5 XML filename for existing downstream consumers.
XML_PREFIX = "updatelist"
PUP_PREFIX = "PS5UPDATE"
PARTIAL_GLOBS = (f"{PUP_PREFIX}_*.PUP.*.partial",)
# Legacy exported alias; the core logs this after lock acquisition.
_XML_PARSER = XML_PARSER_DESCRIPTION

LOGGER = logging.getLogger("ps5_update_check")
LOGGER.addHandler(logging.NullHandler())


def _validate_official_url(url: str) -> str:
    return validate_http_url(url, ALLOWED_HOST_SUFFIXES, purpose="PS5 URL")


def _default_client() -> HttpClient:
    return HttpClient(_validate_official_url, user_agent=USER_AGENT)


def setup_logging(log_file: Path | None = None) -> logging.Handler:
    """Configure the PS5 logger without modifying the root logger."""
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


def fetch_recovery_url(
    region: str,
    client: HttpClient | None = None,
    logger: logging.Logger | None = None,
) -> str:
    """Extract the recovery PUP URL from PlayStation's support page and retarget it."""
    if region not in REGIONS:
        raise ProtocolError(f"Invalid PS5 region {region!r}")
    client = client or _default_client()
    logger = logger or LOGGER

    def https_page_url(url: str) -> None:
        _validate_official_url(url)
        if urlsplit(url).scheme.lower() != "https":
            raise ProtocolError(f"Recovery support page URL must use HTTPS: {url!r}")

    result = client.get_bounded(
        RECOVERY_PAGE_URL,
        max_bytes=MAX_RECOVERY_PAGE_BYTES,
        headers={"Accept": "text/html"},
        timeout=60.0,
        logger=logger,
        validator=https_page_url,
    )
    if urlsplit(result.final_url).scheme.lower() != "https":
        raise ProtocolError(
            f"Recovery support page was not fetched over HTTPS: {result.final_url!r}"
        )
    html = result.body.decode("utf-8", errors="replace")
    match = RECOVERY_URL_RE.search(html)
    if not match:
        raise ProtocolError(f"No recovery PUP URL found on {RECOVERY_PAGE_URL}")

    raw_url = _validate_official_url(match.group(0))
    parsed = urlsplit(raw_url)
    if (
        parsed.scheme.lower() != "https"
        or (parsed.hostname or "").lower() != "pc.ps5.update.playstation.net"
    ):
        raise ProtocolError(f"Unexpected recovery PUP URL shape: {raw_url!r}")

    cdn_host = f"d{region}01.ps5.update.playstation.net"
    retargeted = urlunsplit(("http", cdn_host, parsed.path, f"dest={region}", ""))
    return _validate_official_url(retargeted)


def parse_updatelist(xml_bytes: bytes) -> tuple[str, str, str]:
    """Return (label, safe_label, system_url) for PS5 XML."""
    root = parse_xml_root(xml_bytes)
    system_pup = root.find(".//system_pup")
    if system_pup is None:
        raise ProtocolError("No <system_pup> tag in updatelist XML")
    raw_label = system_pup.get("label")
    if not raw_label:
        raise ProtocolError("<system_pup> has no label attribute")
    label = validate_label(raw_label)

    sys_image = system_pup.find("./update_data/image")
    if sys_image is None or not sys_image.text or not sys_image.text.strip():
        raise ProtocolError("Missing system PUP image URL")
    sys_url = _validate_official_url(sys_image.text.strip())

    match = PS5_LABEL_RE.match(label)
    if not match:
        raise ProtocolError(
            f"Label {label!r} doesn't match expected PS5 format (YY.QQ-MAJOR.MINOR...)"
        )
    safe_label = validate_safe_label(match.group(1) + match.group(2))
    return label, safe_label, sys_url


def _make_update_info(
    xml_bytes: bytes,
    region: str,
    client: HttpClient,
    logger: logging.Logger,
) -> ParsedUpdate:
    label, safe_label, system_url = parse_updatelist(xml_bytes)
    recovery_url = fetch_recovery_url(region, client=client, logger=logger)
    return ParsedUpdate(
        label=label,
        safe_label=safe_label,
        system_url=system_url,
        recovery_url=recovery_url,
    )


def extract_pup_checksum(url: str) -> str | None:
    return extract_checksum_from_url(url, algorithm="sha256")


def sha256_of(path: Path) -> str:
    return hash_file(path, algorithm="sha256")


def save_updatelist_xml(xml_bytes: bytes, safe_label: str) -> Path:
    return save_xml_file(
        BASE_DIR,
        XML_PREFIX,
        safe_label,
        xml_bytes,
        logger=LOGGER,
    )


def download(
    url: str,
    dest: Path,
    expected_sha256: str | None = None,
) -> Path:
    return download_file(
        _default_client(),
        url,
        Path(dest),
        expected_checksum=expected_sha256,
        checksum_algorithm="sha256",
        chunk_size=DOWNLOAD_CHUNK,
        logger=LOGGER,
    )


def sweep_stale_partials() -> None:
    sweep_partial_files(BASE_DIR, PARTIAL_GLOBS, logger=LOGGER)


def make_spec() -> PlatformSpec:
    return PlatformSpec(
        name="ps5",
        url_template=URL_TEMPLATE,
        allowed_host_suffixes=ALLOWED_HOST_SUFFIXES,
        checksum_algorithm="sha256",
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
        prog="ps5-update-check",
        description="Check the PS5 update list and download new PUPs when it changes.",
    )
    parser.add_argument(
        "--region",
        default=DEFAULT_REGION,
        choices=REGIONS,
        help=f"PS5 update region code (default: {DEFAULT_REGION}).",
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
        print(f"Could not configure PS5 logging: {exc}", file=sys.stderr)
        return 1
    return check_updates(region=args.region, base_dir=base_dir)


if __name__ == "__main__":
    sys.exit(main())
