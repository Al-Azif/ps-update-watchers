"""Shared helpers for the update-checker unit tests."""

from __future__ import annotations

import importlib.util
import logging
import re
import sys
import threading
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def load_script(module_name: str, filename: str):
    spec = importlib.util.spec_from_file_location(module_name, ROOT / filename)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {filename}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def make_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(f"ps_update_tests.{name}")
    logger.handlers.clear()
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    return logger


def http_date(offset_seconds: int = 0) -> str:
    base = datetime(2026, 12, 15, 0, 0, 0, tzinfo=timezone.utc)
    return format_datetime(base + timedelta(seconds=offset_seconds), usegmt=True)


class TestUpdateServer:
    """Tiny controllable HTTP server used by download and run-loop tests."""

    def __init__(self) -> None:
        self.files: dict[str, tuple[bytes, str | None]] = {}
        self.fail_paths: set[str] = set()
        self.redirects: dict[str, str] = {}
        self.transient_failures: dict[str, int] = {}
        self.truncate_once: set[str] = set()
        self.ignore_range: set[str] = set()
        self.requests: list[dict[str, str | None]] = []
        self.lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def set_file(self, path: str, body: bytes, last_modified: str | None = None) -> None:
        self.files[path] = (body, last_modified)

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("server is not running")
        return f"http://127.0.0.1:{self._server.server_port}"

    def url(self, path: str) -> str:
        return self.base_url + path

    def __enter__(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def do_HEAD(self):
                self._handle("HEAD")

            def do_GET(self):
                self._handle("GET")

            def _respond(
                self,
                code: int,
                body: bytes,
                *,
                content_length: int | None = None,
                content_range: str | None = None,
                last_modified: str | None = None,
                location: str | None = None,
            ) -> None:
                self.send_response(code)
                self.send_header(
                    "Content-Length",
                    str(len(body) if content_length is None else content_length),
                )
                if content_range is not None:
                    self.send_header("Content-Range", content_range)
                if location is not None:
                    self.send_header("Location", location)
                if last_modified is not None:
                    self.send_header("Last-Modified", last_modified)
                self.send_header("Connection", "close")
                self.end_headers()
                if body:
                    self.wfile.write(body)
                self.close_connection = True

            def _handle(self, method: str) -> None:
                path = urlsplit(self.path).path
                range_header = self.headers.get("Range")
                ims = self.headers.get("If-Modified-Since")
                with owner.lock:
                    owner.requests.append(
                        {
                            "method": method,
                            "path": path,
                            "range": range_header,
                            "ims": ims,
                        }
                    )
                    transient = owner.transient_failures.get(path, 0)
                    if transient > 0:
                        owner.transient_failures[path] = transient - 1

                if transient > 0:
                    self._respond(503, b"", content_length=0)
                    return
                if path in owner.fail_paths:
                    self._respond(404, b"not found")
                    return
                if path in owner.redirects:
                    self._respond(
                        302,
                        b"",
                        content_length=0,
                        location=owner.redirects[path],
                    )
                    return
                info = owner.files.get(path)
                if info is None:
                    self._respond(404, b"not found")
                    return
                body, last_modified = info

                if ims and last_modified and ims == last_modified:
                    self._respond(304, b"", content_length=0, last_modified=last_modified)
                    return

                if method == "GET" and path in owner.truncate_once:
                    with owner.lock:
                        owner.truncate_once.discard(path)
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    if last_modified is not None:
                        self.send_header("Last-Modified", last_modified)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    midpoint = max(1, len(body) // 2)
                    self.wfile.write(body[:midpoint])
                    self.wfile.flush()
                    self.close_connection = True
                    return

                if range_header and path not in owner.ignore_range:
                    match = re.fullmatch(r"bytes=(\d+)-", range_header.strip())
                    if not match:
                        self._respond(416, b"", content_length=0)
                        return
                    start = int(match.group(1))
                    if start >= len(body):
                        self._respond(
                            416,
                            b"",
                            content_length=0,
                            content_range=f"bytes */{len(body)}",
                        )
                        return
                    payload = body[start:]
                    content_range = f"bytes {start}-{len(body) - 1}/{len(body)}"
                    self._respond(
                        206,
                        b"" if method == "HEAD" else payload,
                        content_length=len(payload),
                        content_range=content_range,
                        last_modified=last_modified,
                    )
                    return

                self._respond(
                    200,
                    b"" if method == "HEAD" else body,
                    content_length=len(body),
                    last_modified=last_modified,
                )

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self._server = server
        self._thread = thread
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._server = None
        self._thread = None
