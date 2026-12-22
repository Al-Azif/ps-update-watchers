#!/usr/bin/env python3
"""Shared core for PS update-list watchers.

This module is intentionally standard-library only. The PS4 and PS5 scripts are
thin adapters around the platform-independent behavior in this file.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import http.client
import io
import logging
import logging.handlers
import os
import re
import shutil
import ssl
import stat
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree as ET
from xml.parsers import expat

__version__ = "1.0.0"

# Region codes observed in update endpoints.
REGIONS = ("jp", "us", "eu", "kr", "uk", "mx", "au", "sa", "tw", "ru", "cn", "hk", "br")
DEFAULT_REGION = "us"

# 1 MiB streamed reads from the network to disk.
DOWNLOAD_CHUNK = 1 * 1024 * 1024

# Metadata responses are tiny in practice. Bounds prevent a bad server or
# on-path attacker from making the watcher allocate memory without limit.
MAX_XML_BYTES = 2 * 1024 * 1024
MAX_RECOVERY_PAGE_BYTES = 8 * 1024 * 1024

# Rotate logs at 5 MiB; total disk per script = 5 MiB * (5 backups + 1).
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 5

# Network retry defaults.
DEFAULT_HTTP_RETRIES = 3
DEFAULT_DOWNLOAD_RETRIES = 4
DEFAULT_BACKOFF_SECONDS = 1.0
MAX_BACKOFF_SECONDS = 30.0

# Keep resumable partial files long enough to survive a temporary outage, but
# eventually remove abandoned partials from old releases.
PARTIAL_MAX_AGE = timedelta(days=7)

# All scripts writing into System/ and Recovery/ share this lock. A platform
# specific lock is not enough because both scripts own the same directories.
SHARED_LOCK_FILENAME = ".ps-update-check.lock"
# During rolling upgrades, new processes also take the old per-platform lock
# files so an older running script cannot race with a new one.
_LEGACY_LOCK_FILENAMES = (".ps4-update-check.lock", ".ps5-update-check.lock")

ALLOWED_URL_SCHEMES = ("http", "https")
USER_AGENT = "PS-Update-Checker/2.0"

XML_PARSER_DESCRIPTION = (
    "xml.etree.ElementTree with Expat guard (DTD/entity declarations rejected; responses bounded)"
)

_SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SAFE_VERSION_RE = re.compile(r"^[A-Za-z0-9]{1,32}$")

_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)
_UNSATISFIED_RANGE_RE = re.compile(r"^bytes\s+\*/(\d+)$", re.IGNORECASE)
_TRANSIENT_HTTP_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})

LOGGER = logging.getLogger("ps_update_core")
if not any(isinstance(handler, logging.NullHandler) for handler in LOGGER.handlers):
    LOGGER.addHandler(logging.NullHandler())


class UpdateError(RuntimeError):
    """Base class for expected update-check failures."""


class ValidationError(UpdateError):
    """A URL, label, or configuration value failed validation."""


class ProtocolError(UpdateError):
    """The server returned data that does not match the expected protocol."""


class ResponseTooLargeError(ProtocolError):
    """A metadata response exceeded its configured upper bound."""


class ChecksumMismatchError(UpdateError):
    """Downloaded bytes did not match the checksum embedded in the URL."""


class IncompleteDownloadError(ProtocolError):
    """A download ended before its declared byte count."""


def configure_logging(
    log_file: Path,
    logger: logging.Logger,
    *,
    level: int = logging.INFO,
    max_bytes: int = LOG_MAX_BYTES,
    backup_count: int = LOG_BACKUP_COUNT,
) -> logging.Handler:
    """Attach one rotating UTF-8 file handler to a named logger.

    The root logger is never touched, so importing or running these tools from
    another application does not alter the host application's logging.
    """
    log_file = Path(log_file)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    if log_file.is_symlink():
        raise OSError(errno.ELOOP, "Refusing symlink log file", str(log_file))
    if log_file.exists():
        info = log_file.stat()
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "Log path is not a regular file", str(log_file))
        if getattr(info, "st_nlink", 1) != 1:
            raise OSError(errno.ELOOP, "Refusing hard-linked log file", str(log_file))
        if os.name != "nt" and hasattr(os, "geteuid") and info.st_uid != os.geteuid():
            raise OSError(errno.EPERM, "Refusing log file not owned by current user", str(log_file))

    resolved = str(log_file.resolve())

    for handler in list(logger.handlers):
        if getattr(handler, "_ps_update_file_handler", False):
            if getattr(handler, "_ps_update_log_path", None) == resolved:
                handler.setLevel(level)
                handler.maxBytes = max_bytes  # type: ignore[attr-defined]
                handler.backupCount = backup_count  # type: ignore[attr-defined]
                logger.setLevel(level)
                logger.propagate = False
                return handler
            logger.removeHandler(handler)
            handler.close()

    formatter = logging.Formatter(
        "[%(asctime)sZ] %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    # Per-instance assignment: mutating Formatter.converter globally would
    # also mutate formatters used by the embedding application.
    formatter.converter = time.gmtime

    handler = logging.handlers.RotatingFileHandler(
        log_file,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
        delay=True,
    )
    handler.setLevel(level)
    handler.setFormatter(formatter)
    handler._ps_update_file_handler = True  # type: ignore[attr-defined]
    handler._ps_update_log_path = resolved  # type: ignore[attr-defined]

    logger.setLevel(level)
    logger.propagate = False
    logger.addHandler(handler)
    return handler


class FileLock:
    """Non-blocking, cross-platform advisory exclusive file lock."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.acquired = False
        self._fh: io.BufferedRandom | None = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise OSError(errno.ELOOP, "Refusing symlink lock file", str(self.path))

        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(self.path, flags, 0o600)
        try:
            fh = os.fdopen(fd, "r+b")
        except BaseException:
            os.close(fd)
            raise
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)

            if os.name == "nt":
                import msvcrt

                locking = getattr(msvcrt, "locking")  # noqa: B009
                lock_mode = getattr(msvcrt, "LK_NBLCK")  # noqa: B009
                try:
                    locking(fh.fileno(), lock_mode, 1)
                except OSError as exc:
                    winerror = getattr(exc, "winerror", None)
                    if winerror in (33, 36) or exc.errno in (
                        errno.EACCES,
                        errno.EAGAIN,
                        errno.EDEADLK,
                    ):
                        fh.close()
                        return False
                    raise
            else:
                import fcntl

                flock = getattr(fcntl, "flock")  # noqa: B009
                lock_ex = getattr(fcntl, "LOCK_EX")  # noqa: B009
                lock_nb = getattr(fcntl, "LOCK_NB")  # noqa: B009
                try:
                    flock(fh.fileno(), lock_ex | lock_nb)
                except OSError as exc:
                    if isinstance(exc, BlockingIOError) or exc.errno in (
                        errno.EACCES,
                        errno.EAGAIN,
                    ):
                        fh.close()
                        return False
                    raise
        except BaseException:
            fh.close()
            raise

        self._fh = fh
        self.acquired = True
        return True

    def release(self) -> None:
        fh = self._fh
        if fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                locking = getattr(msvcrt, "locking")  # noqa: B009
                unlock_mode = getattr(msvcrt, "LK_UNLCK")  # noqa: B009
                with contextlib.suppress(OSError):
                    fh.seek(0)
                    locking(fh.fileno(), unlock_mode, 1)
            else:
                import fcntl

                flock = getattr(fcntl, "flock")  # noqa: B009
                lock_un = getattr(fcntl, "LOCK_UN")  # noqa: B009
                with contextlib.suppress(OSError):
                    flock(fh.fileno(), lock_un)
        finally:
            with contextlib.suppress(OSError):
                fh.close()
            self._fh = None
            self.acquired = False

    def close(self) -> None:
        """Legacy file-handle-style alias for release()."""
        self.release()

    def fileno(self) -> int:
        """Legacy file-handle-style access for callers using select/stat."""
        if self._fh is None:
            raise ValueError("Lock is not acquired")
        return self._fh.fileno()

    def __enter__(self) -> FileLock:
        if not self.acquire():
            raise BlockingIOError(errno.EAGAIN, "Lock is already held", str(self.path))
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def _fsync_directory(directory: Path) -> None:
    """Best-effort directory sync after rename on POSIX platforms."""
    if os.name == "nt":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(str(directory), flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_temp_bytes(directory: Path, prefix: str, data: bytes) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=str(directory))
    tmp = Path(tmp_name)
    try:
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o644)
        handle = os.fdopen(fd, "wb")
        fd = -1  # ownership transferred; do not double-close on later errors
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        return tmp
    except BaseException:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def _install_noclobber(tmp: Path, dest: Path) -> None:
    """Install *tmp* at *dest* without overwriting a pre-existing destination."""
    try:
        os.link(tmp, dest)
    except FileExistsError:
        raise
    except OSError as exc:
        unsupported = {
            errno.EPERM,
            errno.ENOSYS,
            errno.EXDEV,
            getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
            getattr(errno, "EOPNOTSUPP", errno.ENOSYS),
        }
        if exc.errno not in unsupported:
            raise
        # Filesystems without hard links: create the final name exclusively and
        # copy through that descriptor. This never replaces another file; a
        # crash during this rare fallback may leave an incomplete visible file.
        try:
            fd = os.open(
                dest,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                0o644,
            )
        except FileExistsError:
            raise
        with open(tmp, "rb") as source, os.fdopen(fd, "wb") as output:
            shutil.copyfileobj(source, output, DOWNLOAD_CHUNK)
            output.flush()
            os.fsync(output.fileno())
        with contextlib.suppress(OSError):
            tmp.unlink()
    else:
        with contextlib.suppress(OSError):
            tmp.unlink()
    _fsync_directory(dest.parent)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Durably write *data* and atomically replace *path*."""
    path = Path(path)
    tmp = _write_temp_bytes(path.parent, f".{path.name}.", data)
    try:
        os.replace(tmp, path)
        _fsync_directory(path.parent)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def atomic_write_new_bytes(path: Path, data: bytes) -> None:
    """Durably create *path* without overwriting an existing file."""
    path = Path(path)
    tmp = _write_temp_bytes(path.parent, f".{path.name}.", data)
    try:
        _install_noclobber(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def validate_http_url(
    url: str,
    allowed_hosts: tuple[str, ...] | None = None,
    *,
    allowed_schemes: tuple[str, ...] = ALLOWED_URL_SCHEMES,
    purpose: str = "URL",
) -> str:
    """Validate an HTTP(S) URL and optional DNS suffix allowlist.

    ``allowed_hosts`` entries match a hostname exactly or as a dot-delimited
    parent suffix. ``None`` disables the host allowlist but still rejects
    non-HTTP schemes, credentials, whitespace/control characters, and empty
    hostnames.
    """
    if not isinstance(url, str) or not url:
        raise ValidationError(f"{purpose} is empty or not a string")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url):
        raise ValidationError(f"{purpose} contains whitespace or control characters")
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
    except ValueError as exc:
        raise ValidationError(f"Invalid {purpose}: {exc}") from exc
    scheme = parsed.scheme.lower()
    if scheme not in allowed_schemes:
        raise ValidationError(f"Refusing {purpose} with disallowed scheme: {url!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValidationError(f"Refusing {purpose} containing credentials")
    if not hostname:
        raise ValidationError(f"Refusing {purpose} without a hostname")

    host = hostname.rstrip(".").lower()
    if allowed_hosts is not None:
        normalized = tuple(item.rstrip(".").lower() for item in allowed_hosts)

        def is_allowed(suffix: str) -> bool:
            return host == suffix or host.endswith("." + suffix)

        if not any(is_allowed(suffix) for suffix in normalized):
            raise ValidationError(f"Refusing {purpose} on non-allowlisted host {host!r}")
    return url


def _validate_scheme_only(url: str) -> None:
    validate_http_url(url, allowed_hosts=None)


def validate_label(label: str, *, max_length: int = 64) -> str:
    """Validate an untrusted update label before logging or filename use."""
    if not isinstance(label, str) or not label:
        raise ValidationError("Update label is empty")
    if len(label) > max_length:
        raise ValidationError(f"Update label exceeds {max_length} characters")
    if not _SAFE_LABEL_RE.fullmatch(label):
        raise ValidationError(f"Update label has disallowed characters: {label!r}")
    return label


def validate_safe_label(safe_label: str) -> str:
    if not _SAFE_VERSION_RE.fullmatch(safe_label or ""):
        raise ValidationError(f"Invalid filename version component: {safe_label!r}")
    return safe_label


def parse_last_modified(value: str | None) -> datetime | None:
    """Parse an HTTP-date into an aware UTC datetime, or return None."""
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = parsedate_to_datetime(value.strip())
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_last_modified(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return format_datetime(value.astimezone(timezone.utc), usegmt=True)


def _reject_xml_declaration(*_args) -> None:
    raise ProtocolError("XML DOCTYPE/ENTITY declarations are not allowed")


def _guard_xml_with_expat(xml_bytes: bytes) -> None:
    """Use Expat's own encoding detection as the DTD/entity security boundary.

    Decoding bytes ourselves and regex-scanning them can disagree with Expat on
    BOM-less UTF-16 endianness or leading whitespace. Expat is the same parser
    family ElementTree uses, so guard with its declaration callbacks instead.
    """
    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = _reject_xml_declaration
    parser.EntityDeclHandler = _reject_xml_declaration
    parser.UnparsedEntityDeclHandler = _reject_xml_declaration
    parser.NotationDeclHandler = _reject_xml_declaration
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    try:
        parser.Parse(xml_bytes, True)
    except ProtocolError:
        raise
    except expat.ExpatError as exc:
        raise ProtocolError(f"Invalid XML: {exc}") from exc


def parse_xml_root(xml_bytes: bytes, *, max_bytes: int = MAX_XML_BYTES) -> ET.Element:
    """Safely parse bounded XML, explicitly rejecting DTD/entity declarations."""
    if len(xml_bytes) > max_bytes:
        raise ResponseTooLargeError(f"XML response is {len(xml_bytes)} bytes; limit is {max_bytes}")

    _guard_xml_with_expat(xml_bytes)
    try:
        return ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ProtocolError(f"Invalid XML: {exc}") from exc


@dataclass(frozen=True, slots=True)
class HttpResult:
    status: int
    body: bytes
    last_modified: str | None
    final_url: str


@dataclass(frozen=True, slots=True)
class ConditionalResult:
    not_modified: bool
    body: bytes | None
    last_modified: str | None
    final_url: str


class _ValidatingRedirectHandler(HTTPRedirectHandler):
    max_redirections = 5

    def __init__(self, validator: Callable[[str], object]) -> None:
        super().__init__()
        self._validator = validator

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._validator(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _retry_delay(
    headers,
    attempt: int,
    backoff_seconds: float,
    cap: float = MAX_BACKOFF_SECONDS,
) -> float:
    delay = max(0.0, backoff_seconds) * (2 ** max(0, attempt - 1))
    retry_after = headers.get("Retry-After") if headers is not None else None
    if retry_after:
        text = retry_after.strip()
        if text.isdigit():
            delay = max(delay, float(text))
        else:
            when = parse_last_modified(text)
            if when is not None:
                seconds = (when - datetime.now(timezone.utc)).total_seconds()
                delay = max(delay, seconds)
    return max(0.0, min(delay, cap))


def read_limited(response, max_bytes: int, url: str) -> bytes:
    """Read a size-bounded response and enforce a valid Content-Length."""
    content_length = response.headers.get("Content-Length")
    declared: int | None = None
    if content_length is not None:
        try:
            declared = int(content_length.strip())
            if declared < 0:
                raise ValueError("negative Content-Length")
        except ValueError as exc:
            raise ProtocolError(
                f"Malformed Content-Length {content_length!r} from {url!r}"
            ) from exc
        if declared > max_bytes:
            raise ResponseTooLargeError(
                f"Response from {url!r} declares {declared} bytes; limit is {max_bytes}"
            )

    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = response.read(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ResponseTooLargeError(f"Response from {url!r} exceeded {max_bytes}-byte limit")
        chunks.append(chunk)
    if declared is not None and total != declared:
        raise IncompleteDownloadError(
            f"Short metadata read from {url!r}: got {total} bytes, expected {declared}"
        )
    return b"".join(chunks)


class HttpClient:
    """Small urllib wrapper with URL validation and bounded retries."""

    def __init__(
        self,
        validator: Callable[[str], object] | None = None,
        *,
        user_agent: str = USER_AGENT,
    ) -> None:
        self._validator = validator or _validate_scheme_only
        self.user_agent = user_agent

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "User-Agent": self.user_agent,
            "Accept-Encoding": "identity",
        }
        if extra:
            headers.update(extra)
        return headers

    def open(
        self,
        request: Request,
        *,
        timeout: float,
        validator: Callable[[str], object] | None = None,
    ):
        actual_validator = validator or self._validator
        actual_validator(request.full_url)
        opener = build_opener(_ValidatingRedirectHandler(actual_validator))
        return opener.open(request, timeout=timeout)

    def _get_once(
        self,
        url: str,
        *,
        max_bytes: int,
        timeout: float,
        headers: dict[str, str] | None = None,
        validator: Callable[[str], object] | None = None,
    ) -> HttpResult:
        actual_validator = validator or self._validator
        request = Request(
            url,
            headers=self._headers(headers),
            method="GET",
        )
        with self.open(request, timeout=timeout, validator=actual_validator) as response:
            final_url = response.geturl()
            actual_validator(final_url)
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            if status != 200:
                raise ProtocolError(f"Unexpected HTTP {status} from {url!r}")
            body = read_limited(response, max_bytes, url)
            return HttpResult(
                status=status,
                body=body,
                last_modified=response.headers.get("Last-Modified"),
                final_url=final_url,
            )

    def get_bounded(
        self,
        url: str,
        *,
        max_bytes: int,
        headers: dict[str, str] | None = None,
        timeout: float = 60.0,
        retries: int = DEFAULT_HTTP_RETRIES,
        backoff_seconds: float = DEFAULT_BACKOFF_SECONDS,
        logger: logging.Logger = LOGGER,
        validator: Callable[[str], object] | None = None,
    ) -> HttpResult:
        attempts = max(1, retries)
        for attempt in range(1, attempts + 1):
            try:
                return self._get_once(
                    url,
                    max_bytes=max_bytes,
                    timeout=timeout,
                    headers=headers,
                    validator=validator,
                )
            except HTTPError as exc:
                code = exc.code
                response_headers = exc.headers
                exc.close()
                if code in _TRANSIENT_HTTP_CODES and attempt < attempts:
                    delay = _retry_delay(response_headers, attempt, backoff_seconds)
                    logger.warning(
                        "HTTP %s for %r; retrying in %.1fs (attempt %d/%d)",
                        code,
                        url,
                        delay,
                        attempt,
                        attempts,
                    )
                    if delay:
                        time.sleep(delay)
                    continue
                raise
            except IncompleteDownloadError as exc:
                if attempt < attempts:
                    delay = _retry_delay(None, attempt, backoff_seconds)
                    logger.warning(
                        "%s; retrying in %.1fs (attempt %d/%d)",
                        exc,
                        delay,
                        attempt,
                        attempts,
                    )
                    if delay:
                        time.sleep(delay)
                    continue
                raise
            except (
                URLError,
                TimeoutError,
                ConnectionError,
                ssl.SSLEOFError,
                ssl.SSLSyscallError,
                ssl.SSLZeroReturnError,
                http.client.HTTPException,
            ) as exc:
                if attempt < attempts:
                    delay = _retry_delay(None, attempt, backoff_seconds)
                    logger.warning(
                        "Transient network error for %r: %s; retrying in %.1fs (attempt %d/%d)",
                        url,
                        exc,
                        delay,
                        attempt,
                        attempts,
                    )
                    if delay:
                        time.sleep(delay)
                    continue
                raise
        raise AssertionError("unreachable")

    def conditional_get(
        self,
        url: str,
        *,
        if_modified_since: str | None,
        max_bytes: int,
        headers: dict[str, str] | None = None,
        timeout: float = 30.0,
        retries: int = DEFAULT_HTTP_RETRIES,
        backoff_seconds: float = DEFAULT_BACKOFF_SECONDS,
        logger: logging.Logger = LOGGER,
    ) -> ConditionalResult:
        extra = dict(headers or {})
        if if_modified_since:
            extra["If-Modified-Since"] = if_modified_since
        attempts = max(1, retries)
        for attempt in range(1, attempts + 1):
            try:
                result = self._get_once(url, max_bytes=max_bytes, timeout=timeout, headers=extra)
                return ConditionalResult(
                    not_modified=False,
                    body=result.body,
                    last_modified=result.last_modified,
                    final_url=result.final_url,
                )
            except HTTPError as exc:
                code = exc.code
                response_headers = exc.headers
                last_modified = (
                    response_headers.get("Last-Modified") if response_headers is not None else None
                )
                exc.close()
                if code == 304:
                    return ConditionalResult(
                        not_modified=True,
                        body=None,
                        last_modified=last_modified,
                        final_url=getattr(exc, "url", None) or url,
                    )
                if code in _TRANSIENT_HTTP_CODES and attempt < attempts:
                    delay = _retry_delay(response_headers, attempt, backoff_seconds)
                    logger.warning(
                        "HTTP %s for %r; retrying in %.1fs (attempt %d/%d)",
                        code,
                        url,
                        delay,
                        attempt,
                        attempts,
                    )
                    if delay:
                        time.sleep(delay)
                    continue
                raise
            except IncompleteDownloadError as exc:
                if attempt < attempts:
                    delay = _retry_delay(None, attempt, backoff_seconds)
                    logger.warning(
                        "%s; retrying in %.1fs (attempt %d/%d)",
                        exc,
                        delay,
                        attempt,
                        attempts,
                    )
                    if delay:
                        time.sleep(delay)
                    continue
                raise
            except (
                URLError,
                TimeoutError,
                ConnectionError,
                ssl.SSLEOFError,
                ssl.SSLSyscallError,
                ssl.SSLZeroReturnError,
                http.client.HTTPException,
            ) as exc:
                if attempt < attempts:
                    delay = _retry_delay(None, attempt, backoff_seconds)
                    logger.warning(
                        "Transient network error for %r: %s; retrying in %.1fs (attempt %d/%d)",
                        url,
                        exc,
                        delay,
                        attempt,
                        attempts,
                    )
                    if delay:
                        time.sleep(delay)
                    continue
                raise
        raise AssertionError("unreachable")

    def head_last_modified(
        self,
        url: str,
        *,
        timeout: float = 30.0,
        retries: int = 2,
        backoff_seconds: float = DEFAULT_BACKOFF_SECONDS,
        logger: logging.Logger = LOGGER,
    ) -> str:
        attempts = max(1, retries)
        for attempt in range(1, attempts + 1):
            request = Request(url, headers=self._headers(), method="HEAD")
            try:
                with self.open(request, timeout=timeout) as response:
                    self._validator(response.geturl())
                    last_modified = response.headers.get("Last-Modified")
                    if not last_modified:
                        raise ProtocolError(f"No Last-Modified header from {url!r}")
                    return last_modified
            except HTTPError as exc:
                code = exc.code
                response_headers = exc.headers
                exc.close()
                if code in _TRANSIENT_HTTP_CODES and attempt < attempts:
                    delay = _retry_delay(response_headers, attempt, backoff_seconds)
                    logger.warning(
                        "HTTP %s for %r; retrying in %.1fs (attempt %d/%d)",
                        code,
                        url,
                        delay,
                        attempt,
                        attempts,
                    )
                    if delay:
                        time.sleep(delay)
                    continue
                raise
            except IncompleteDownloadError as exc:
                if attempt < attempts:
                    delay = _retry_delay(None, attempt, backoff_seconds)
                    logger.warning(
                        "%s; retrying in %.1fs (attempt %d/%d)",
                        exc,
                        delay,
                        attempt,
                        attempts,
                    )
                    if delay:
                        time.sleep(delay)
                    continue
                raise
            except (
                URLError,
                TimeoutError,
                ConnectionError,
                ssl.SSLEOFError,
                ssl.SSLSyscallError,
                ssl.SSLZeroReturnError,
                http.client.HTTPException,
            ) as exc:
                if attempt < attempts:
                    delay = _retry_delay(None, attempt, backoff_seconds)
                    logger.warning(
                        "Transient network error for %r: %s; retrying in %.1fs (attempt %d/%d)",
                        url,
                        exc,
                        delay,
                        attempt,
                        attempts,
                    )
                    if delay:
                        time.sleep(delay)
                    continue
                raise
        raise AssertionError("unreachable")


def _new_hasher(algorithm: str):
    algorithm = algorithm.lower()
    if algorithm == "md5":
        try:
            return hashlib.md5(usedforsecurity=False)
        except TypeError:  # pragma: no cover - compatibility with older Python
            return hashlib.md5()
    try:
        return hashlib.new(algorithm)
    except ValueError as exc:
        raise ValidationError(f"Unsupported checksum algorithm: {algorithm!r}") from exc


def hash_file(path: Path, algorithm: str = "sha256", chunk_size: int = DOWNLOAD_CHUNK) -> str:
    """Hash a file in bounded chunks without loading it into memory."""
    hasher = _new_hasher(algorithm)
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def checksum_hex_length(algorithm: str) -> int:
    return _new_hasher(algorithm).digest_size * 2


def extract_checksum_from_url(
    url: str,
    algorithm: str = "sha256",
    *,
    kind: str | None = None,
) -> str | None:
    """Extract the lowercase checksum embedded in a PUP URL path.

    ``kind`` may be ``"system"``, ``"recovery"``, or ``None`` (either).
    The checksum is taken from the path, never from the query string.
    """
    length = checksum_hex_length(algorithm)
    if kind is None:
        prefix_re = r"(?:sys|rec)"
    elif kind == "system":
        prefix_re = "sys"
    elif kind == "recovery":
        prefix_re = "rec"
    else:
        raise ValidationError(f"Unknown PUP URL kind: {kind!r}")
    pattern = re.compile(rf"/{prefix_re}_([0-9a-fA-F]{{{length}}})/")
    match = pattern.search(urlsplit(url).path)
    return match.group(1).lower() if match else None


def _path_exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _variant_path(base: Path, number: int) -> Path:
    return base.with_name(f"{base.stem}.{number}{base.suffix}")


def _parse_content_length(headers, url: str, logger: logging.Logger) -> int | None:
    raw = headers.get("Content-Length")
    if raw is None:
        return None
    try:
        value = int(raw.strip())
        if value < 0:
            raise ValueError("negative length")
        return value
    except ValueError:
        logger.warning("Malformed Content-Length %r from %r; ignoring", raw, url)
        return None


def _open_partial_fd(path: Path, *, create: bool) -> int:
    """Open a partial file without following symlinks and require one hard link."""
    flags = os.O_RDWR | getattr(os, "O_BINARY", 0)
    if create:
        flags |= os.O_CREAT
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o644)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise UpdateError(f"Partial download path is not a regular file: {path}")
        if getattr(info, "st_nlink", 1) != 1:
            raise UpdateError(f"Refusing hard-linked partial file: {path}")
        if os.name != "nt" and hasattr(os, "geteuid"):
            if info.st_uid != os.geteuid():
                raise UpdateError(f"Refusing partial not owned by current user: {path}")
            if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                raise UpdateError(f"Refusing group/world-writable partial: {path}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _update_hasher_from_fd(hasher, fd: int, chunk_size: int) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        chunk = os.read(fd, chunk_size)
        if not chunk:
            break
        hasher.update(chunk)


def _hash_fd(fd: int, algorithm: str, chunk_size: int = DOWNLOAD_CHUNK) -> str:
    hasher = _new_hasher(algorithm)
    _update_hasher_from_fd(hasher, fd, chunk_size)
    return hasher.hexdigest()


def _hash_partial(path: Path, algorithm: str, chunk_size: int = DOWNLOAD_CHUNK) -> str:
    fd = _open_partial_fd(path, create=False)
    try:
        return _hash_fd(fd, algorithm, chunk_size)
    finally:
        os.close(fd)


def download_file(
    client: HttpClient,
    url: str,
    dest: Path,
    *,
    expected_checksum: str | None = None,
    checksum_algorithm: str = "sha256",
    expected_size: int | None = None,
    max_attempts: int = DEFAULT_DOWNLOAD_RETRIES,
    backoff_seconds: float = DEFAULT_BACKOFF_SECONDS,
    timeout: float = 60.0,
    chunk_size: int = DOWNLOAD_CHUNK,
    logger: logging.Logger = LOGGER,
) -> Path:
    """Download a file atomically, preserving old builds and resuming safely.

    Existing files at ``dest``, ``dest.1``, ... are never overwritten. A file
    with the expected checksum (and size, when supplied) is reused; differing
    files are preserved and the new build takes the next free variant.

    When a checksum is supplied, interrupted downloads are resumed with HTTP
    Range requests and the partial file retains the checksum prefix in its name,
    so different releases cannot contaminate one another. A checksum mismatch
    after resuming discards the partial and gets one dedicated retry from byte
    zero, independent of the transient-error retry budget.

    Returns the final path (which may be a numbered variant of ``dest``).
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    algorithm = checksum_algorithm.lower()
    expected = expected_checksum.lower() if expected_checksum else None
    if expected is not None:
        length = checksum_hex_length(algorithm)
        if len(expected) != length or any(ch not in "0123456789abcdef" for ch in expected):
            raise ValidationError(f"Expected {algorithm} checksum must be {length} hex characters")
    if expected_size is not None and expected_size < 0:
        raise ValidationError("expected_size must be non-negative")
    if chunk_size <= 0:
        raise ValidationError("chunk_size must be positive")

    # Resolve a collision-free destination, reusing an already-verified build.
    base = dest
    candidate = base
    variant = 0
    while _path_exists(candidate):
        if candidate.is_file() and not candidate.is_symlink() and expected is not None:
            size_matches = expected_size is None or candidate.stat().st_size == expected_size
            if not size_matches:
                logger.info(
                    "Existing %s has size %d (expected %d); preserving and trying next variant",
                    candidate,
                    candidate.stat().st_size,
                    expected_size,
                )
            else:
                actual = hash_file(candidate, algorithm, chunk_size)
                if actual == expected:
                    logger.info(
                        "Already present with matching checksum, skipping: %s",
                        candidate,
                    )
                    return candidate
                logger.info(
                    "Existing %s has checksum %s (expected %s); preserving and trying next variant",
                    candidate,
                    actual,
                    expected,
                )
        else:
            logger.info(
                "Existing %s is not a matching regular file; preserving and trying next variant",
                candidate,
            )
        variant += 1
        candidate = _variant_path(base, variant)

    dest = candidate
    if dest != base:
        logger.info("Writing new build to variant path: %s", dest)

    # All resumes for this release use the same checksum-tagged temp file.
    token = expected[:12] if expected is not None else hashlib.sha256(url.encode()).hexdigest()[:12]
    tmp = dest.parent / f"{dest.name}.{token}.partial"
    if tmp.is_symlink() or (_path_exists(tmp) and not tmp.is_file()):
        raise UpdateError(f"Partial download path is not a regular file: {tmp}")

    attempts = max(1, max_attempts)
    checksum_restart_used = False

    def install_verified(final_size: int) -> Path:
        """Install verified *tmp* without clobbering a destination that raced in."""
        nonlocal dest, variant
        while True:
            target = dest
            try:
                _install_noclobber(tmp, target)
            except FileExistsError:
                if target.is_file() and not target.is_symlink() and expected is not None:
                    size_ok = expected_size is None or target.stat().st_size == expected_size
                    if size_ok and hash_file(target, algorithm, chunk_size) == expected:
                        with contextlib.suppress(OSError):
                            tmp.unlink()
                        logger.info(
                            "Destination appeared with matching checksum; reusing: %s",
                            target,
                        )
                        return target
                variant += 1
                while _path_exists(_variant_path(base, variant)):
                    existing = _variant_path(base, variant)
                    if existing.is_file() and not existing.is_symlink() and expected is not None:
                        size_ok = expected_size is None or existing.stat().st_size == expected_size
                        if size_ok and hash_file(existing, algorithm, chunk_size) == expected:
                            with contextlib.suppress(OSError):
                                tmp.unlink()
                            logger.info(
                                "Found matching variant after destination race; reusing: %s",
                                existing,
                            )
                            return existing
                    variant += 1
                dest = _variant_path(base, variant)
                logger.info("Destination appeared during download; trying variant: %s", dest)
                continue
            logger.info("Downloaded %s (%d bytes)", target, final_size)
            return target

    # A previous run may have finished writing bytes and died before install.
    if tmp.is_file() and expected is not None:
        promote_fd = _open_partial_fd(tmp, create=False)
        try:
            tmp_size = os.fstat(promote_fd).st_size
            size_ok = expected_size is None or tmp_size == expected_size
            promote = size_ok and _hash_fd(promote_fd, algorithm, chunk_size) == expected
        finally:
            os.close(promote_fd)
        if promote:
            result = install_verified(tmp_size)
            logger.info("Promoted previously completed partial: %s", result)
            return result

    last_error: BaseException | None = None
    for attempt in range(1, attempts + 2):
        fd: int | None = None
        offset = 0
        try:
            if expected is not None:
                fd = _open_partial_fd(tmp, create=True)
                offset = os.fstat(fd).st_size
                if expected_size is not None and offset > expected_size:
                    os.close(fd)
                    fd = None
                    with contextlib.suppress(OSError):
                        tmp.unlink()
                    logger.warning(
                        "Partial for %r was larger than expected size %d; restarting",
                        url,
                        expected_size,
                    )
                    fd = _open_partial_fd(tmp, create=True)
                    offset = 0

            request_headers = client._headers()  # Same module.
            if offset:
                request_headers["Range"] = f"bytes={offset}-"
            request = Request(url, headers=request_headers, method="GET")

            try:
                with client.open(request, timeout=timeout) as response:
                    final_url = response.geturl()
                    client._validator(final_url)  # Same module.
                    status = getattr(response, "status", None)
                    if status is None:
                        status = response.getcode()

                    content_length = _parse_content_length(response.headers, url, logger)
                    if content_length is None and expected is None:
                        logger.warning(
                            "No Content-Length and no expected checksum for %r; "
                            "download will be unverified",
                            url,
                        )
                    range_total: int | None = None

                    if status == 206:
                        if not offset or fd is None:
                            raise ProtocolError(
                                f"Server returned HTTP 206 without a Range request for {url!r}"
                            )
                        content_range = response.headers.get("Content-Range", "")
                        match = _CONTENT_RANGE_RE.fullmatch(content_range.strip())
                        if not match:
                            raise ProtocolError(
                                f"Malformed Content-Range {content_range!r} from {url!r}"
                            )
                        start, end, total_text = match.groups()
                        start_i, end_i = int(start), int(end)
                        if start_i != offset or end_i < start_i:
                            raise ProtocolError(
                                f"Unexpected Content-Range {content_range!r} "
                                f"for offset {offset} from {url!r}"
                            )
                        if total_text != "*":
                            range_total = int(total_text)
                            if range_total <= end_i:
                                raise ProtocolError(
                                    f"Invalid Content-Range total {range_total} from {url!r}"
                                )
                        starting_offset = offset
                    elif status == 200:
                        if offset:
                            logger.info(
                                "Server ignored Range for %r; restarting from byte zero",
                                url,
                            )
                        starting_offset = 0
                    else:
                        raise ProtocolError(f"Unexpected HTTP {status} from {url!r}")

                    hasher = _new_hasher(algorithm) if expected is not None else None
                    if hasher is not None and starting_offset and fd is not None:
                        _update_hasher_from_fd(hasher, fd, chunk_size)

                    if fd is None:
                        fd = _open_partial_fd(tmp, create=True)
                    if starting_offset:
                        os.lseek(fd, 0, os.SEEK_END)
                    else:
                        os.ftruncate(fd, 0)
                        os.lseek(fd, 0, os.SEEK_SET)

                    output_fd = fd
                    fd = None  # ownership transferred to the file wrapper
                    written_body = 0
                    with os.fdopen(output_fd, "r+b") as output:
                        while True:
                            chunk = response.read(chunk_size)
                            if not chunk:
                                break
                            output.write(chunk)
                            if hasher is not None:
                                hasher.update(chunk)
                            written_body += len(chunk)
                        output.flush()
                        os.fsync(output.fileno())

                final_size = starting_offset + written_body
                if content_length is not None and written_body != content_length:
                    raise IncompleteDownloadError(
                        f"Short read from {url!r}: received {written_body} body bytes, "
                        f"Content-Length was {content_length}"
                    )
                expected_total = range_total if status == 206 else content_length
                if expected_total is None:
                    expected_total = expected_size
                if expected_total is not None and final_size != expected_total:
                    if final_size < expected_total:
                        raise IncompleteDownloadError(
                            f"Incomplete download from {url!r}: have {final_size} bytes, "
                            f"expected {expected_total}"
                        )
                    with contextlib.suppress(OSError):
                        tmp.unlink()
                    raise ProtocolError(
                        f"Oversized download from {url!r}: received {final_size} bytes, "
                        f"expected {expected_total}"
                    )
                if expected_size is not None and final_size != expected_size:
                    with contextlib.suppress(OSError):
                        tmp.unlink()
                    raise ProtocolError(
                        f"Size mismatch for {url!r}: got {final_size}, expected {expected_size}"
                    )

                if hasher is not None:
                    actual = hasher.hexdigest()
                    if actual != expected:
                        with contextlib.suppress(OSError):
                            tmp.unlink()
                        if starting_offset and not checksum_restart_used:
                            checksum_restart_used = True
                            logger.warning(
                                "Resumed partial for %r failed checksum verification; "
                                "restarting from byte zero",
                                url,
                            )
                            continue
                        raise ChecksumMismatchError(
                            f"Checksum mismatch for {url!r}: got {actual}, expected {expected}"
                        )

                return install_verified(final_size)

            except HTTPError as exc:
                code = exc.code
                response_headers = exc.headers
                exc.close()
                if code == 416 and offset:
                    content_range = (
                        response_headers.get("Content-Range", "")
                        if response_headers is not None
                        else ""
                    )
                    match = _UNSATISFIED_RANGE_RE.fullmatch(content_range.strip())
                    size_ok = expected_size is None or offset == expected_size
                    if (
                        match
                        and int(match.group(1)) == offset
                        and size_ok
                        and expected is not None
                        and _hash_partial(tmp, algorithm, chunk_size) == expected
                    ):
                        if fd is not None:
                            os.close(fd)
                            fd = None
                        result = install_verified(offset)
                        logger.info("Recovered complete partial after HTTP 416: %s", result)
                        return result
                    if fd is not None:
                        os.close(fd)
                        fd = None
                    with contextlib.suppress(OSError):
                        tmp.unlink()
                    if attempt < attempts:
                        logger.warning(
                            "HTTP 416 for %r with unusable partial; restarting from byte zero",
                            url,
                        )
                        continue
                    raise
                if code in _TRANSIENT_HTTP_CODES and attempt < attempts:
                    last_error = exc
                    delay = _retry_delay(response_headers, attempt, backoff_seconds)
                    logger.warning(
                        "HTTP %s for %r; retrying in %.1fs (attempt %d/%d)",
                        code,
                        url,
                        delay,
                        attempt,
                        attempts,
                    )
                    if delay:
                        time.sleep(delay)
                    continue
                raise

            except IncompleteDownloadError as exc:
                last_error = exc
                if attempt < attempts:
                    delay = _retry_delay(None, attempt, backoff_seconds)
                    logger.warning(
                        "%s; resuming in %.1fs (attempt %d/%d)",
                        exc,
                        delay,
                        attempt,
                        attempts,
                    )
                    if delay:
                        time.sleep(delay)
                    continue
                raise

            except (
                URLError,
                TimeoutError,
                ConnectionError,
                ssl.SSLEOFError,
                ssl.SSLSyscallError,
                ssl.SSLZeroReturnError,
                http.client.HTTPException,
            ) as exc:
                last_error = exc
                if attempt < attempts:
                    delay = _retry_delay(None, attempt, backoff_seconds)
                    logger.warning(
                        "Transient download error for %r: %s; resuming in %.1fs (attempt %d/%d)",
                        url,
                        exc,
                        delay,
                        attempt,
                        attempts,
                    )
                    if delay:
                        time.sleep(delay)
                    continue
                raise
        finally:
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)

    raise RuntimeError(f"Download failed after {attempts} attempts: {last_error!r}")


def save_updatelist_xml(
    base_dir: Path,
    xml_prefix: str,
    safe_label: str,
    xml_bytes: bytes,
    *,
    logger: logging.Logger = LOGGER,
) -> Path:
    """Persist updatelist XML, preserving differing builds under numbered names."""
    validate_safe_label(safe_label)
    base_dir = Path(base_dir)
    base = base_dir / f"{xml_prefix}_{safe_label}.xml"
    dest = base
    number = 0
    while True:
        if _path_exists(dest):
            if dest.is_file() and not dest.is_symlink() and dest.read_bytes() == xml_bytes:
                logger.info("Updatelist XML already saved at %s, skipping", dest)
                return dest
            logger.info(
                "Existing %s differs or is not a regular file; preserving and trying next variant",
                dest,
            )
            number += 1
            dest = _variant_path(base, number)
            continue

        try:
            atomic_write_new_bytes(dest, xml_bytes)
        except FileExistsError:
            continue  # A concurrent writer created this name; compare and advance.
        logger.info("Saved updatelist XML to %s", dest)
        return dest


def sweep_stale_partials(
    base_dir: Path,
    patterns: tuple[str, ...],
    *,
    max_age: timedelta = PARTIAL_MAX_AGE,
    logger: logging.Logger = LOGGER,
) -> None:
    """Remove only this script's old checksum-tagged partial files.

    The caller must hold the shared lock. Unrelated ``.part``/``.partial``
    files are never touched, and recent partials are kept for resume.
    """
    cutoff = time.time() - max(0.0, max_age.total_seconds())
    for subdir_name in ("System", "Recovery"):
        directory = Path(base_dir) / subdir_name
        if not directory.is_dir():
            continue
        for pattern in patterns:
            for stale in directory.glob(pattern):
                try:
                    info = stale.lstat()
                    if not stat.S_ISREG(info.st_mode) or info.st_mtime > cutoff:
                        continue
                    stale.unlink()
                    logger.info("Removed stale partial download: %s", stale)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    logger.warning("Could not remove %s: %s", stale, exc)


@dataclass(frozen=True, slots=True)
class ParsedUpdate:
    label: str
    safe_label: str
    system_url: str
    recovery_url: str


UpdateParser = Callable[[bytes, str, HttpClient, logging.Logger], ParsedUpdate]


@dataclass(frozen=True, slots=True)
class PlatformSpec:
    name: str
    url_template: str
    allowed_host_suffixes: tuple[str, ...]
    checksum_algorithm: str
    pup_prefix: str
    xml_prefix: str
    state_filename: str
    parse_update: UpdateParser
    user_agent: str
    regions: tuple[str, ...] = REGIONS
    default_region: str = DEFAULT_REGION
    drift_tolerance: timedelta = timedelta(seconds=5)
    partial_globs: tuple[str, ...] = ()
    max_xml_bytes: int = MAX_XML_BYTES


def _state_file_for_region(
    base_dir: Path,
    state_filename: str,
    region: str,
    default_region: str,
) -> Path:
    """Use the legacy state filename for the default region; suffix others."""
    base = Path(state_filename)
    if region == default_region:
        return base_dir / base
    return base_dir / f"{base.stem}.{region}{base.suffix}"


def run_check(
    spec: PlatformSpec,
    base_dir: Path,
    *,
    region: str | None = None,
    logger: logging.Logger | None = None,
    client: HttpClient | None = None,
    download_attempts: int = DEFAULT_DOWNLOAD_RETRIES,
    http_retries: int = DEFAULT_HTTP_RETRIES,
    backoff_seconds: float = DEFAULT_BACKOFF_SECONDS,
    partial_max_age: timedelta = PARTIAL_MAX_AGE,
) -> int:
    """Run one cron-friendly check-and-download pass.

    Returns 0 on success, no change, or an overlapping run; returns 1 on an
    expected failure. The shared lock serializes both PS4 and PS5 scripts
    because they write into the same System/ and Recovery/ directories.
    """
    logger = logger or LOGGER
    base_dir = Path(base_dir).resolve()
    region = region or spec.default_region
    if region not in spec.regions:
        logger.error(
            "Invalid %s region %r; valid regions: %s",
            spec.name,
            region,
            ", ".join(spec.regions),
        )
        return 1

    try:
        with contextlib.ExitStack() as stack:
            shared_lock = FileLock(base_dir / SHARED_LOCK_FILENAME)
            if not shared_lock.acquire():
                logger.info("Another update check is in progress; exiting.")
                return 0
            stack.callback(shared_lock.release)

            for legacy_name in _LEGACY_LOCK_FILENAMES:
                legacy_lock = FileLock(base_dir / legacy_name)
                if not legacy_lock.acquire():
                    logger.info("A legacy update check is in progress; exiting.")
                    return 0
                stack.callback(legacy_lock.release)

            logger.info("XML parser: %s", XML_PARSER_DESCRIPTION)
            sweep_stale_partials(
                base_dir,
                spec.partial_globs,
                max_age=partial_max_age,
                logger=logger,
            )

            if client is None:
                allowed = spec.allowed_host_suffixes

                def validator(url: str) -> None:
                    validate_http_url(
                        url,
                        allowed,
                        purpose=f"{spec.name.upper()} URL",
                    )

                client = HttpClient(validator, user_agent=spec.user_agent)

            state_file = _state_file_for_region(
                base_dir, spec.state_filename, region, spec.default_region
            )
            saved_text = ""
            saved_dt: datetime | None = None
            try:
                if state_file.exists():
                    saved_text = state_file.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeDecodeError) as exc:
                logger.warning(
                    "Could not read state file %s, treating as empty: %s",
                    state_file,
                    exc,
                )
                saved_text = ""
            if saved_text:
                saved_dt = parse_last_modified(saved_text)
                if saved_dt is None:
                    logger.warning(
                        "State file %s contains an invalid Last-Modified value %r; ignoring",
                        state_file,
                        saved_text,
                    )

            if_modified_since = format_last_modified(saved_dt) if saved_dt else None
            url = spec.url_template.format(region=region)
            logger.info("Checking %s update list (region=%s)", spec.name.upper(), region)

            result = client.conditional_get(
                url,
                if_modified_since=if_modified_since,
                max_bytes=spec.max_xml_bytes,
                retries=http_retries,
                backoff_seconds=backoff_seconds,
                logger=logger,
            )

            if result.not_modified:
                response_dt = parse_last_modified(result.last_modified)
                if (
                    response_dt is not None
                    and saved_dt is not None
                    and saved_dt < response_dt
                    and response_dt - saved_dt <= spec.drift_tolerance
                ):
                    atomic_write_text(state_file, format_last_modified(response_dt) + "\n")
                logger.info(
                    "No change (region=%s, HTTP 304). Last-Modified=%s",
                    region,
                    if_modified_since or result.last_modified or saved_text,
                )
                return 0

            current_lm = result.last_modified
            current_dt = parse_last_modified(current_lm)
            if current_dt is None:
                logger.error(
                    "Could not parse Last-Modified %r from %r",
                    current_lm,
                    url,
                )
                return 1
            normalized_current = format_last_modified(current_dt)

            drift_seconds: int | None = None
            if saved_dt is not None:
                delta = current_dt - saved_dt
                if abs(delta) <= spec.drift_tolerance:
                    drift_seconds = int(delta.total_seconds())

            # Never treat HTTP 200 as unchanged based only on timestamp drift:
            # a real release can be published within the drift window. Parse
            # the body and reuse matching local PUPs rather than risk skipping it.
            drift_note = f", drift={drift_seconds:+d}s" if drift_seconds is not None else ""
            logger.info(
                "HTTP 200 (region=%s%s). Verifying release; Last-Modified=%s (was: %r)",
                region,
                drift_note,
                normalized_current,
                saved_text or "<first-run>",
            )

            if result.body is None:
                raise ProtocolError(f"HTTP 200 from {url!r} had no response body")

            update = spec.parse_update(result.body, region, client, logger)
            validate_label(update.label)
            validate_safe_label(update.safe_label)
            system_url = validate_http_url(
                update.system_url,
                spec.allowed_host_suffixes,
                purpose="system PUP URL",
            )
            recovery_url = validate_http_url(
                update.recovery_url,
                spec.allowed_host_suffixes,
                purpose="recovery PUP URL",
            )

            system_checksum = extract_checksum_from_url(
                system_url,
                spec.checksum_algorithm,
                kind="system",
            )
            recovery_checksum = extract_checksum_from_url(
                recovery_url,
                spec.checksum_algorithm,
                kind="recovery",
            )
            if system_checksum is None:
                raise ProtocolError(f"No checksum in system PUP URL: {system_url!r}")
            if recovery_checksum is None:
                raise ProtocolError(f"No checksum in recovery PUP URL: {recovery_url!r}")

            # Save XML before downloads: cheap audit trail even if a PUP fails.
            save_updatelist_xml(
                base_dir,
                spec.xml_prefix,
                update.safe_label,
                result.body,
                logger=logger,
            )

            filename = f"{spec.pup_prefix}_{update.safe_label}.PUP"
            system_path = base_dir / "System" / filename
            recovery_path = base_dir / "Recovery" / filename

            logger.info(
                "Downloading system PUP (label=%r) -> %s",
                update.label,
                system_path,
            )
            download_file(
                client,
                system_url,
                system_path,
                expected_checksum=system_checksum,
                checksum_algorithm=spec.checksum_algorithm,
                max_attempts=download_attempts,
                backoff_seconds=backoff_seconds,
                logger=logger,
            )

            logger.info(
                "Downloading recovery PUP (label=%r) -> %s",
                update.label,
                recovery_path,
            )
            download_file(
                client,
                recovery_url,
                recovery_path,
                expected_checksum=recovery_checksum,
                checksum_algorithm=spec.checksum_algorithm,
                max_attempts=download_attempts,
                backoff_seconds=backoff_seconds,
                logger=logger,
            )

            atomic_write_text(state_file, normalized_current + "\n")
            logger.info("Done. Saved Last-Modified=%s", normalized_current)
            return 0
    except (UpdateError, OSError, ValueError, http.client.HTTPException) as exc:
        logger.error(
            "Update check failed for %s region=%s: %s",
            spec.name,
            region,
            exc,
        )
        return 1
    except Exception:
        logger.exception("Unexpected error during %s update check", spec.name)
        return 1


__all__ = [
    "ALLOWED_URL_SCHEMES",
    "DEFAULT_BACKOFF_SECONDS",
    "DEFAULT_DOWNLOAD_RETRIES",
    "DEFAULT_HTTP_RETRIES",
    "DEFAULT_REGION",
    "DOWNLOAD_CHUNK",
    "LOGGER",
    "LOG_BACKUP_COUNT",
    "LOG_MAX_BYTES",
    "MAX_BACKOFF_SECONDS",
    "MAX_RECOVERY_PAGE_BYTES",
    "MAX_XML_BYTES",
    "PARTIAL_MAX_AGE",
    "REGIONS",
    "SHARED_LOCK_FILENAME",
    "USER_AGENT",
    "XML_PARSER_DESCRIPTION",
    "ChecksumMismatchError",
    "ConditionalResult",
    "FileLock",
    "HttpClient",
    "HttpResult",
    "IncompleteDownloadError",
    "ParsedUpdate",
    "PlatformSpec",
    "ProtocolError",
    "ResponseTooLargeError",
    "UpdateError",
    "UpdateParser",
    "ValidationError",
    "__version__",
    "atomic_write_bytes",
    "atomic_write_new_bytes",
    "atomic_write_text",
    "checksum_hex_length",
    "configure_logging",
    "download_file",
    "extract_checksum_from_url",
    "format_last_modified",
    "hash_file",
    "parse_last_modified",
    "parse_xml_root",
    "read_limited",
    "run_check",
    "save_updatelist_xml",
    "sweep_stale_partials",
    "validate_http_url",
    "validate_label",
    "validate_safe_label",
]
