"""HTTP and resumable-download tests against a local mock server."""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from _support import ROOT, TestUpdateServer, http_date, load_script, make_logger  # noqa: E402

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ps_update_core as core  # noqa: E402

load_script("ps4_update_check_http", "ps4-update-check.py")
load_script("ps5_update_check_http", "ps5-update-check.py")


def local_client() -> core.HttpClient:
    return core.HttpClient(
        lambda url: core.validate_http_url(url, ("127.0.0.1",), purpose="test URL"),
        user_agent="ps-update-tests/2.0",
    )


class HttpTests(unittest.TestCase):
    def test_get_bounded_conditional_head_and_size_limit(self) -> None:
        logger = make_logger("http-basic")
        body = b"<update_data_list/>"
        with TestUpdateServer() as server:
            server.set_file("/list.xml", body, http_date(0))
            server.set_file("/large.bin", b"x" * 100, http_date(0))
            client = local_client()

            result = client.get_bounded(
                server.url("/list.xml"),
                max_bytes=100,
                logger=logger,
                backoff_seconds=0,
            )
            self.assertEqual(result.body, body)
            self.assertEqual(result.last_modified, http_date(0))

            conditional = client.conditional_get(
                server.url("/list.xml"),
                if_modified_since=http_date(0),
                max_bytes=100,
                logger=logger,
                backoff_seconds=0,
            )
            self.assertTrue(conditional.not_modified)
            self.assertIsNone(conditional.body)
            self.assertEqual(conditional.last_modified, http_date(0))
            self.assertEqual(server.requests[-1]["ims"], http_date(0))

            with self.assertRaises(core.ResponseTooLargeError):
                client.get_bounded(
                    server.url("/large.bin"),
                    max_bytes=10,
                    logger=logger,
                    backoff_seconds=0,
                )

            self.assertEqual(
                client.head_last_modified(server.url("/list.xml"), logger=logger),
                http_date(0),
            )
            self.assertEqual(server.requests[-1]["method"], "HEAD")


class DownloadTests(unittest.TestCase):
    def test_download_success_and_skip_matching(self) -> None:
        logger = make_logger("download-skip")
        body = bytes(range(256)) * 200
        expected = hashlib.sha256(body).hexdigest()
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            server.set_file("/file.pup", body)
            dest = Path(tmp) / "System" / "PS4UPDATE_1405.PUP"
            client = local_client()
            result = core.download_file(
                client,
                server.url("/file.pup"),
                dest,
                expected_checksum=expected,
                checksum_algorithm="sha256",
                chunk_size=4096,
                logger=logger,
                backoff_seconds=0,
            )
            self.assertEqual(result, dest)
            self.assertEqual(dest.read_bytes(), body)
            self.assertEqual(len(server.requests), 1)
            self.assertEqual(server.requests[0]["method"], "GET")

            again = core.download_file(
                client,
                server.url("/file.pup"),
                dest,
                expected_checksum=expected,
                checksum_algorithm="sha256",
                chunk_size=4096,
                logger=logger,
                backoff_seconds=0,
            )
            self.assertEqual(again, dest)
            self.assertEqual(len(server.requests), 1)

    def test_preserves_different_existing_file_and_directory_collision(self) -> None:
        logger = make_logger("download-variants")
        body = b"new-build" * 100
        expected = hashlib.sha256(body).hexdigest()
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            server.set_file("/file.pup", body)
            dest = Path(tmp) / "System" / "PS5UPDATE_1442.PUP"
            dest.parent.mkdir(parents=True)
            dest.write_bytes(b"old-build" * 100)
            directory_collision = dest.with_name("PS5UPDATE_1442.1.PUP")
            directory_collision.mkdir()
            result = core.download_file(
                local_client(),
                server.url("/file.pup"),
                dest,
                expected_checksum=expected,
                checksum_algorithm="sha256",
                logger=logger,
                backoff_seconds=0,
            )
            self.assertEqual(result.name, "PS5UPDATE_1442.2.PUP")
            self.assertEqual(result.read_bytes(), body)
            self.assertEqual(dest.read_bytes(), b"old-build" * 100)
            self.assertTrue(directory_collision.is_dir())
            self.assertEqual(len(server.requests), 1)

    def test_resumes_after_truncated_response(self) -> None:
        logger = make_logger("download-resume")
        body = bytes(i % 251 for i in range(100_000))
        expected = hashlib.sha256(body).hexdigest()
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            server.set_file("/flaky.pup", body)
            server.truncate_once.add("/flaky.pup")
            dest = Path(tmp) / "System" / "PS4UPDATE_1405.PUP"
            result = core.download_file(
                local_client(),
                server.url("/flaky.pup"),
                dest,
                expected_checksum=expected,
                checksum_algorithm="sha256",
                chunk_size=8192,
                max_attempts=3,
                backoff_seconds=0,
                logger=logger,
            )
            self.assertEqual(result.read_bytes(), body)
            self.assertEqual(len(server.requests), 2)
            self.assertIsNone(server.requests[0]["range"])
            self.assertIsNotNone(server.requests[1]["range"])
            self.assertTrue(server.requests[1]["range"].startswith("bytes="))
            self.assertEqual(list(dest.parent.glob("*.partial")), [])

    def test_server_ignoring_range_restarts_from_zero(self) -> None:
        logger = make_logger("download-ignore-range")
        body = b"complete-body" * 1000
        expected = hashlib.sha256(body).hexdigest()
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            server.set_file("/ignore.pup", body)
            server.ignore_range.add("/ignore.pup")
            dest = Path(tmp) / "System" / "PS4UPDATE_1405.PUP"
            dest.parent.mkdir(parents=True)
            partial = dest.parent / f"PS4UPDATE_1405.PUP.{expected[:12]}.partial"
            partial.write_bytes(body[:100])
            result = core.download_file(
                local_client(),
                server.url("/ignore.pup"),
                dest,
                expected_checksum=expected,
                checksum_algorithm="sha256",
                logger=logger,
                backoff_seconds=0,
            )
            self.assertEqual(result.read_bytes(), body)
            self.assertEqual(len(server.requests), 1)
            self.assertEqual(server.requests[0]["range"], "bytes=100-")
            self.assertFalse(partial.exists())

    def test_bad_resumed_partial_restarts_from_zero(self) -> None:
        logger = make_logger("download-bad-resume")
        body = bytes(i % 251 for i in range(4000))
        expected = hashlib.sha256(body).hexdigest()
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            server.set_file("/badpartial.pup", body)
            dest = Path(tmp) / "System" / "PS4UPDATE_1405.PUP"
            dest.parent.mkdir(parents=True)
            partial = dest.parent / f"PS4UPDATE_1405.PUP.{expected[:12]}.partial"
            partial.write_bytes(b"corrupt" * 10)
            result = core.download_file(
                local_client(),
                server.url("/badpartial.pup"),
                dest,
                expected_checksum=expected,
                checksum_algorithm="sha256",
                logger=logger,
                backoff_seconds=0,
            )
            self.assertEqual(result.read_bytes(), body)
            self.assertEqual(len(server.requests), 2)
            self.assertEqual(server.requests[0]["range"], "bytes=70-")
            self.assertIsNone(server.requests[1]["range"])

    def test_checksum_mismatch_removes_new_partial(self) -> None:
        logger = make_logger("download-mismatch")
        body = b"tampered" * 100
        expected = "0" * 64
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            server.set_file("/bad.pup", body)
            dest = Path(tmp) / "System" / "PS4UPDATE_1405.PUP"
            with self.assertRaises(core.ChecksumMismatchError):
                core.download_file(
                    local_client(),
                    server.url("/bad.pup"),
                    dest,
                    expected_checksum=expected,
                    checksum_algorithm="sha256",
                    logger=logger,
                    backoff_seconds=0,
                )
            self.assertFalse(dest.exists())
            self.assertEqual(list(dest.parent.glob("*.partial")), [])
            self.assertEqual(len(server.requests), 1)

    def test_http_416_with_oversized_partial_restarts(self) -> None:
        logger = make_logger("download-416")
        body = b"short-body" * 100
        expected = hashlib.sha256(body).hexdigest()
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            server.set_file("/stale.pup", body)
            dest = Path(tmp) / "System" / "PS4UPDATE_1405.PUP"
            dest.parent.mkdir(parents=True)
            partial = dest.parent / f"PS4UPDATE_1405.PUP.{expected[:12]}.partial"
            partial.write_bytes(b"x" * (len(body) + 50))
            result = core.download_file(
                local_client(),
                server.url("/stale.pup"),
                dest,
                expected_checksum=expected,
                checksum_algorithm="sha256",
                logger=logger,
                backoff_seconds=0,
            )
            self.assertEqual(result.read_bytes(), body)
            self.assertEqual(len(server.requests), 2)
            self.assertIsNotNone(server.requests[0]["range"])
            self.assertIsNone(server.requests[1]["range"])

    def test_transient_503_is_retried(self) -> None:
        logger = make_logger("download-503")
        body = b"retry-me" * 100
        expected = hashlib.sha256(body).hexdigest()
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            server.set_file("/retry.pup", body)
            server.transient_failures["/retry.pup"] = 1
            dest = Path(tmp) / "System" / "PS4UPDATE_1405.PUP"
            result = core.download_file(
                local_client(),
                server.url("/retry.pup"),
                dest,
                expected_checksum=expected,
                checksum_algorithm="sha256",
                max_attempts=3,
                backoff_seconds=0,
                logger=logger,
            )
            self.assertEqual(result.read_bytes(), body)
            self.assertEqual(len(server.requests), 2)

    def test_no_checksum_still_preserves_existing_variant(self) -> None:
        logger = make_logger("download-unverified")
        body = b"new-body" * 100
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            server.set_file("/unverified.pup", body)
            dest = Path(tmp) / "System" / "file.PUP"
            dest.parent.mkdir(parents=True)
            dest.write_bytes(b"old")
            result = core.download_file(
                local_client(),
                server.url("/unverified.pup"),
                dest,
                expected_checksum=None,
                logger=logger,
                backoff_seconds=0,
            )
            self.assertEqual(result.name, "file.1.PUP")
            self.assertEqual(result.read_bytes(), body)
            self.assertEqual(dest.read_bytes(), b"old")

    def test_completed_partial_is_promoted_without_network(self) -> None:
        logger = make_logger("download-promote")
        body = b"completed-before-crash" * 100
        expected = hashlib.sha256(body).hexdigest()
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            server.set_file("/promote.pup", body)
            dest = Path(tmp) / "System" / "PS4UPDATE_1405.PUP"
            dest.parent.mkdir(parents=True)
            partial = dest.parent / f"PS4UPDATE_1405.PUP.{expected[:12]}.partial"
            partial.write_bytes(body)
            result = core.download_file(
                local_client(),
                server.url("/promote.pup"),
                dest,
                expected_checksum=expected,
                checksum_algorithm="sha256",
                logger=logger,
                backoff_seconds=0,
            )
            self.assertEqual(result.read_bytes(), body)
            self.assertEqual(server.requests, [])
            self.assertFalse(partial.exists())


class HttpRegressionTests(unittest.TestCase):
    def test_truncated_metadata_body_is_retried_and_can_fail(self) -> None:
        logger = make_logger("http-short-metadata")
        with TestUpdateServer() as server:
            body = b"<x/>" * 50
            server.set_file("/short-retry.xml", body, http_date(0))
            server.truncate_once.add("/short-retry.xml")
            result = local_client().get_bounded(
                server.url("/short-retry.xml"),
                max_bytes=2000,
                retries=2,
                backoff_seconds=0,
                logger=logger,
            )
            self.assertEqual(result.body, body)
            self.assertEqual(len(server.requests), 2)

            server.set_file("/short-fail.xml", body, http_date(0))
            server.truncate_once.add("/short-fail.xml")
            with self.assertRaises(core.IncompleteDownloadError):
                local_client().get_bounded(
                    server.url("/short-fail.xml"),
                    max_bytes=2000,
                    retries=1,
                    backoff_seconds=0,
                    logger=logger,
                )

    def test_malformed_content_length_is_rejected(self) -> None:
        class FakeResponse:
            def __init__(self):
                self.headers = {"Content-Length": "not-a-number"}

            def read(self, size):
                return b""

        with self.assertRaises(core.ProtocolError):
            core.read_limited(FakeResponse(), 100, "http://example.test/x")

    def test_redirect_target_is_validated_and_304_reports_final_url(self) -> None:
        logger = make_logger("http-redirects")
        with TestUpdateServer() as server:
            server.set_file("/real.xml", b"<x/>", http_date(0))
            server.redirects["/redir.xml"] = server.url("/real.xml")
            server.redirects["/evil.xml"] = "http://evil.example/steal"
            client = local_client()

            result = client.conditional_get(
                server.url("/redir.xml"),
                if_modified_since=http_date(0),
                max_bytes=100,
                logger=logger,
                backoff_seconds=0,
            )
            self.assertTrue(result.not_modified)
            self.assertEqual(result.final_url, server.url("/real.xml"))

            with self.assertRaises(core.ValidationError):
                client.get_bounded(
                    server.url("/evil.xml"),
                    max_bytes=100,
                    logger=logger,
                    backoff_seconds=0,
                )

    def test_per_request_validator_rejects_redirect_downgrade(self) -> None:
        logger = make_logger("http-validator-override")
        with TestUpdateServer() as server:
            server.set_file("/final.html", b"final")
            server.redirects["/start.html"] = server.url("/final.html")
            start_url = server.url("/start.html")

            def start_https_only(url: str) -> None:
                if url != start_url:
                    raise core.ValidationError(f"Refusing redirected URL in test: {url}")

            with self.assertRaises(core.ValidationError):
                local_client().get_bounded(
                    start_url,
                    max_bytes=100,
                    retries=1,
                    backoff_seconds=0,
                    logger=logger,
                    validator=start_https_only,
                )
            self.assertEqual([request["path"] for request in server.requests], ["/start.html"])

    def test_checksum_restart_gets_dedicated_bonus_attempt(self) -> None:
        logger = make_logger("download-bonus-retry")
        body = bytes(i % 251 for i in range(4000))
        expected = hashlib.sha256(body).hexdigest()
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            server.set_file("/bonus.pup", body)
            server.transient_failures["/bonus.pup"] = 1
            dest = Path(tmp) / "System" / "PS4UPDATE_1405.PUP"
            dest.parent.mkdir(parents=True)
            partial = dest.parent / f"PS4UPDATE_1405.PUP.{expected[:12]}.partial"
            partial.write_bytes(b"corrupt-prefix" * 5)

            result = core.download_file(
                local_client(),
                server.url("/bonus.pup"),
                dest,
                expected_checksum=expected,
                checksum_algorithm="sha256",
                max_attempts=2,
                backoff_seconds=0,
                logger=logger,
            )
            self.assertEqual(result.read_bytes(), body)
            self.assertEqual(len(server.requests), 3)
            self.assertIsNotNone(server.requests[0]["range"])
            self.assertIsNotNone(server.requests[1]["range"])
            self.assertIsNone(server.requests[2]["range"])

    def test_expected_size_is_checked_before_reuse_or_promotion(self) -> None:
        logger = make_logger("download-size-check")
        body = b"size-check" * 100
        expected = hashlib.sha256(body).hexdigest()
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            server.set_file("/sized.pup", body)
            dest = Path(tmp) / "System" / "PS4UPDATE_1405.PUP"
            dest.parent.mkdir(parents=True)
            partial = dest.parent / f"PS4UPDATE_1405.PUP.{expected[:12]}.partial"
            partial.write_bytes(body)

            with self.assertRaises(core.ProtocolError):
                core.download_file(
                    local_client(),
                    server.url("/sized.pup"),
                    dest,
                    expected_checksum=expected,
                    checksum_algorithm="sha256",
                    expected_size=len(body) - 1,
                    max_attempts=2,
                    backoff_seconds=0,
                    logger=logger,
                )
            self.assertFalse(dest.exists())
            self.assertFalse(partial.exists())

    def test_hard_linked_partial_is_rejected_without_touching_target(self) -> None:
        logger = make_logger("download-hardlink")
        body = b"new-body" * 100
        expected = hashlib.sha256(body).hexdigest()
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            server.set_file("/linked.pup", body)
            dest = Path(tmp) / "System" / "PS4UPDATE_1405.PUP"
            dest.parent.mkdir(parents=True)
            outside = Path(tmp) / "outside.bin"
            outside.write_bytes(b"do not modify")
            partial = dest.parent / f"PS4UPDATE_1405.PUP.{expected[:12]}.partial"
            try:
                os.link(outside, partial)
            except OSError as exc:
                self.skipTest(f"hard links unavailable: {exc}")

            with self.assertRaises(core.UpdateError):
                core.download_file(
                    local_client(),
                    server.url("/linked.pup"),
                    dest,
                    expected_checksum=expected,
                    checksum_algorithm="sha256",
                    logger=logger,
                    backoff_seconds=0,
                )
            self.assertEqual(outside.read_bytes(), b"do not modify")
            self.assertEqual(server.requests, [])


if __name__ == "__main__":
    unittest.main()
