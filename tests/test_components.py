"""Unit tests for validation, parsing, locking, logging, and file helpers."""

from __future__ import annotations

import logging
import subprocess
import sys
import tempfile
import unittest
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import cast

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from _support import ROOT, load_script, make_logger  # noqa: E402

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ps_update_core as core  # noqa: E402

ps4 = load_script("ps4_update_check_components", "ps4-update-check.py")
ps5 = load_script("ps5_update_check_components", "ps5-update-check.py")


class ValidationTests(unittest.TestCase):
    def test_url_allowlist_and_scheme_rules(self) -> None:
        core.validate_http_url(
            "http://dus01.ps4.update.playstation.net/update/x",
            ("ps4.update.playstation.net",),
        )
        core.validate_http_url(
            "https://www.playstation.com/en-us/support/",
            ("playstation.com",),
        )
        for bad in (
            ("file:///etc/passwd", ("ps4.update.playstation.net",)),
            ("ftp://dus01.ps4.update.playstation.net/x", ("ps4.update.playstation.net",)),
            ("http://evil-ps4.update.playstation.net/x", ("ps4.update.playstation.net",)),
            ("http://ps4.update.playstation.net.evil.com/x", ("ps4.update.playstation.net",)),
            (
                "http://user:pass@dus01.ps4.update.playstation.net/x",
                ("ps4.update.playstation.net",),
            ),
            ("http://dus01.ps4.update.playstation.net/x\r\nX: y", ("ps4.update.playstation.net",)),
        ):
            with self.subTest(url=bad[0]), self.assertRaises(core.ValidationError):
                core.validate_http_url(bad[0], bad[1])

    def test_label_rules(self) -> None:
        self.assertEqual(core.validate_label("14.05"), "14.05")
        self.assertEqual(
            core.validate_label("26.08-14.42.00.01-00.00.00.0.1"),
            "26.08-14.42.00.01-00.00.00.0.1",
        )
        for bad in ("", "a" * 65, "14.05\n", "../14.05", "14/05", "１４.０５"):  # noqa: RUF001
            with self.subTest(label=bad), self.assertRaises(core.ValidationError):
                core.validate_label(bad)

    def test_xml_rejects_dtd_entities_malformed_and_oversize(self) -> None:
        with self.assertRaises(core.ProtocolError):
            core.parse_xml_root(b'<!DOCTYPE x [<!ENTITY a "boom">]><x>&a;</x>')
        utf16 = '<!DOCTYPE x [<!ENTITY a "boom">]><x>&a;</x>'.encode("utf-16")
        with self.assertRaises(core.ProtocolError):
            core.parse_xml_root(utf16)
        doctype = '<!DOCTYPE x [<!ENTITY a "boom">]><x>&a;</x>'
        for payload in (
            doctype.encode("utf-16-be"),  # BOM-less UTF-16BE must not bypass guard
            (" \n" + doctype).encode("utf-16-le"),  # leading whitespace, BOM-less LE
        ):
            with self.subTest(payload=payload[:12]), self.assertRaises(core.ProtocolError):
                core.parse_xml_root(payload)
        with self.assertRaises(core.ProtocolError):
            core.parse_xml_root(b"<unclosed>")
        with self.assertRaises(core.ResponseTooLargeError):
            core.parse_xml_root(b"<x>" + b"a" * 100 + b"</x>", max_bytes=20)

    def test_checksum_extraction_and_hashing(self) -> None:
        md5 = "a" * 32
        sha = "B" * 64
        sys_url = f"http://dus01.ps4.update.playstation.net/x/sys_{md5}/PS4UPDATE.PUP?x=1"
        rec_url = f"http://dus01.ps5.update.playstation.net/x/rec_{sha}/PS5UPDATE.PUP"
        self.assertEqual(core.extract_checksum_from_url(sys_url, "md5", kind="system"), md5)
        self.assertIsNone(core.extract_checksum_from_url(rec_url, "md5"))
        self.assertEqual(
            core.extract_checksum_from_url(rec_url, "sha256", kind="recovery"), "b" * 64
        )
        query_only = f"http://example.test/x?sys_{md5}/"
        self.assertIsNone(core.extract_checksum_from_url(query_only, "md5"))
        with self.assertRaises(core.ValidationError):
            core.extract_checksum_from_url(sys_url, "not-a-hash")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "abc.bin"
            path.write_bytes(b"abc")
            self.assertEqual(core.hash_file(path, "md5"), "900150983cd24fb0d6963f7d28e17f72")
            self.assertEqual(
                core.hash_file(path, "sha256"),
                "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            )

    def test_atomic_write_new_bytes_never_overwrites(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "build.xml"
            core.atomic_write_new_bytes(path, b"first")
            self.assertEqual(path.read_bytes(), b"first")
            with self.assertRaises(FileExistsError):
                core.atomic_write_new_bytes(path, b"second")
            self.assertEqual(path.read_bytes(), b"first")


class ParserTests(unittest.TestCase):
    md5_sys = "a" * 32
    md5_rec = "b" * 32
    sha_sys = "c" * 64
    sha_rec = "d" * 64
    ps4_sys_url = (
        "http://dus01.ps4.update.playstation.net/update/ps4/image/2026_1208/"
        f"sys_{md5_sys}/PS4UPDATE.PUP?dest=us"
    )
    ps4_rec_url = (
        "http://dus01.ps4.update.playstation.net/update/ps4/image/2026_1208/"
        f"rec_{md5_rec}/PS4UPDATE.PUP?dest=us"
    )
    ps5_sys_url = (
        "http://dus01.ps5.update.playstation.net/update/ps5/official/"
        "token/image/2026_1210/"
        f"sys_{sha_sys}/PS5UPDATE.PUP?dest=us"
    )
    ps5_rec_url = (
        "https://pc.ps5.update.playstation.net/update/ps5/official/"
        "token/image/2026_1210/"
        f"rec_{sha_rec}/PS5UPDATE.PUP"
    )

    def _ps4_xml(
        self, label: str = "14.05", sys_url: str | None = None, rec_url: str | None = None
    ) -> bytes:
        sys_image = self.ps4_sys_url if sys_url is None else sys_url
        rec_image = self.ps4_rec_url if rec_url is None else rec_url
        return (
            '<?xml version="1.0"?>'
            '<update_data_list><region id="us">'
            f'<system_pup label="{label}"><update_data update_type="full">'
            f"<image>{sys_image}</image></update_data></system_pup>"
            f"<recovery_pup><image>{rec_image}</image></recovery_pup>"
            "</region></update_data_list>"
        ).encode()

    def _ps5_xml(
        self, label: str = "26.08-14.42.00.01-00.00.00.0.1", sys_url: str | None = None
    ) -> bytes:
        sys_image = self.ps5_sys_url if sys_url is None else sys_url
        return (
            '<?xml version="1.0"?>'
            '<update_data_list><region id="us">'
            f'<system_pup label="{label}"><update_data update_type="full">'
            f"<image>{sys_image}</image></update_data></system_pup>"
            "</region></update_data_list>"
        ).encode()

    def test_ps4_parse_valid(self) -> None:
        label, safe, sys_url, rec_url = ps4.parse_updatelist(self._ps4_xml())
        self.assertEqual(label, "14.05")
        self.assertEqual(safe, "1405")
        self.assertEqual(sys_url, self.ps4_sys_url)
        self.assertEqual(rec_url, self.ps4_rec_url)
        self.assertEqual(ps4.extract_pup_checksum(sys_url), self.md5_sys)
        self.assertEqual(ps4.extract_pup_checksum(rec_url), self.md5_rec)

    def test_ps4_rejects_missing_tags_bad_label_and_bad_host(self) -> None:
        with self.assertRaises(core.ProtocolError):
            ps4.parse_updatelist(b"<update_data_list/>")
        with self.assertRaises((core.ProtocolError, core.ValidationError)):
            ps4.parse_updatelist(self._ps4_xml(label="14.05&#10;evil"))
        with self.assertRaises(core.ValidationError):
            ps4.parse_updatelist(self._ps4_xml(label="A" * 40))
        with self.assertRaises(core.ValidationError):
            ps4.parse_updatelist(
                self._ps4_xml(
                    sys_url=(
                        "http://evil.example/update/ps4/image/2026_1208/"
                        f"sys_{self.md5_sys}/PS4UPDATE.PUP"
                    )
                )
            )

    def test_ps5_parse_valid_and_strict_labels(self) -> None:
        label, safe, sys_url = ps5.parse_updatelist(self._ps5_xml())
        self.assertEqual(label, "26.08-14.42.00.01-00.00.00.0.1")
        self.assertEqual(safe, "1442")
        self.assertEqual(sys_url, self.ps5_sys_url)
        self.assertEqual(ps5.extract_pup_checksum(sys_url), self.sha_sys)

        for bad_label in (
            "２６.08-14.42.00.01-00.00.00.0.1",  # noqa: RUF001
            "26.08-14.42.00.01-00.00.00.0.1&#10;evil",
            "not-a-version",
        ):
            with (
                self.subTest(label=bad_label),
                self.assertRaises((core.ProtocolError, core.ValidationError)),
            ):
                ps5.parse_updatelist(self._ps5_xml(label=bad_label))

    def test_ps5_recovery_url_retargeted(self) -> None:
        html = (f"<html><body>{self.ps5_sys_url}{self.ps5_rec_url}</body></html>").encode()

        class FakeClient:
            def get_bounded(self, url, **kwargs):
                self.asserted = (url, kwargs)
                return core.HttpResult(200, html, None, url)

        fake = FakeClient()
        actual = ps5.fetch_recovery_url("us", client=fake, logger=make_logger("recovery"))
        self.assertEqual(
            actual,
            "http://dus01.ps5.update.playstation.net/update/ps5/official/"
            f"token/image/2026_1210/rec_{self.sha_rec}/PS5UPDATE.PUP?dest=us",
        )
        self.assertEqual(fake.asserted[0], ps5.RECOVERY_PAGE_URL)
        self.assertLessEqual(fake.asserted[1]["max_bytes"], core.MAX_RECOVERY_PAGE_BYTES)
        https_validator = fake.asserted[1]["validator"]
        https_validator(ps5.RECOVERY_PAGE_URL)
        with self.assertRaises(core.ProtocolError):
            https_validator("http://www.playstation.com/en-us/support/")

        short_html = (
            "https://pc.ps5.update.playstation.net/update/ps5/official/token/"
            f"image/2026_1210/rec_{'a' * 63}/PS5UPDATE.PUP"
        ).encode()

        class ShortClient:
            def get_bounded(self, url, **kwargs):
                return core.HttpResult(200, short_html, None, url)

        with self.assertRaises(core.ProtocolError):
            ps5.fetch_recovery_url("us", client=ShortClient(), logger=make_logger("short"))
        with self.assertRaises(core.ProtocolError):
            ps5.fetch_recovery_url("xx", client=fake, logger=make_logger("bad-region"))

    def test_save_updatelist_variants_and_directory_collision(self) -> None:
        logger = make_logger("save-xml")
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            first = core.save_updatelist_xml(
                base_dir, "ps4-updatelist", "1405", b"<x/>", logger=logger
            )
            self.assertEqual(first.name, "ps4-updatelist_1405.xml")
            same = core.save_updatelist_xml(
                base_dir, "ps4-updatelist", "1405", b"<x/>", logger=logger
            )
            self.assertEqual(same, first)
            second = core.save_updatelist_xml(
                base_dir, "ps4-updatelist", "1405", b"<y/>", logger=logger
            )
            self.assertEqual(second.name, "ps4-updatelist_1405.1.xml")
            self.assertEqual(first.read_bytes(), b"<x/>")
            self.assertEqual(second.read_bytes(), b"<y/>")

            collision = base_dir / "p_1406.xml"
            collision.mkdir()
            variant = core.save_updatelist_xml(base_dir, "p", "1406", b"<z/>", logger=logger)
            self.assertEqual(variant.name, "p_1406.1.xml")
            self.assertTrue(collision.is_dir())
            self.assertEqual(variant.read_bytes(), b"<z/>")


class LockAndLoggingTests(unittest.TestCase):
    def test_file_lock_is_exclusive_and_reentrant_after_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shared.lock"
            first = core.FileLock(path)
            second = core.FileLock(path)
            self.assertTrue(first.acquire())
            self.assertFalse(second.acquire())
            with self.assertRaises(BlockingIOError), core.FileLock(path):
                pass
            self.assertGreaterEqual(first.fileno(), 0)
            first.close()
            first.release()  # idempotent
            self.assertTrue(second.acquire())
            self.assertTrue(second.acquired)
            self.assertGreaterEqual(second.fileno(), 0)
            second.close()

            with self.assertRaises(ValueError):
                second.fileno()

    def test_legacy_acquire_lock_returns_file_compatible_handle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_lock_file = ps4.LOCK_FILE
            ps4.LOCK_FILE = Path(tmp) / core.SHARED_LOCK_FILENAME
            try:
                holder = core.FileLock(ps4.LOCK_FILE)
                self.assertTrue(holder.acquire())
                with self.assertRaises(SystemExit):
                    ps4.acquire_lock()
                holder.release()

                lock = ps4.acquire_lock()
                self.assertGreaterEqual(lock.fileno(), 0)
                lock.close()
            finally:
                ps4.LOCK_FILE = old_lock_file

    def test_file_lock_blocks_another_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / core.SHARED_LOCK_FILENAME
            child_code = (
                "import sys; "
                f"sys.path.insert(0, {str(ROOT)!r}); "
                "import ps_update_core as core; "
                f"lock = core.FileLock({str(lock_path)!r}); "
                "print('ACQUIRED' if lock.acquire() else 'BUSY'); "
                "lock.release()"
            )
            with core.FileLock(lock_path) as held:
                self.assertTrue(held.acquired)
                busy = subprocess.run(
                    [sys.executable, "-c", child_code],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(busy.stdout.strip(), "BUSY", busy.stderr)

            free = subprocess.run(
                [sys.executable, "-c", child_code],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(free.stdout.strip(), "ACQUIRED", free.stderr)

    def test_configure_logging_does_not_touch_root_logger(self) -> None:
        root = logging.getLogger()
        original_handlers = list(root.handlers)
        original_level = root.level
        logger = logging.getLogger("ps_update_tests.logging_target")
        logger.handlers.clear()
        logger.propagate = True

        with tempfile.TemporaryDirectory() as tmp:
            log_one = Path(tmp) / "one.log"
            log_two = Path(tmp) / "two.log"
            core.configure_logging(log_one, logger)
            core.configure_logging(log_one, logger)
            self.assertFalse(logger.propagate)
            self.assertEqual(
                sum(getattr(h, "_ps_update_file_handler", False) for h in logger.handlers), 1
            )
            logger.info("hello-log")
            for handler in logger.handlers:
                handler.flush()
            self.assertIn("hello-log", log_one.read_text(encoding="utf-8"))

            core.configure_logging(
                log_one,
                logger,
                level=logging.DEBUG,
                max_bytes=1234,
                backup_count=2,
            )
            self.assertEqual(logger.level, logging.DEBUG)
            file_handlers = [
                h for h in logger.handlers if getattr(h, "_ps_update_file_handler", False)
            ]
            self.assertEqual(len(file_handlers), 1)
            self.assertEqual(file_handlers[0].level, logging.DEBUG)
            rotating_handler = cast(RotatingFileHandler, file_handlers[0])
            self.assertEqual(rotating_handler.maxBytes, 1234)
            self.assertEqual(rotating_handler.backupCount, 2)

            core.configure_logging(log_two, logger)
            self.assertEqual(
                sum(getattr(h, "_ps_update_file_handler", False) for h in logger.handlers), 1
            )
            logger.info("second-log")
            for handler in logger.handlers:
                handler.flush()
            self.assertIn("second-log", log_two.read_text(encoding="utf-8"))

            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()
            self.assertEqual(root.handlers, original_handlers)
            self.assertEqual(root.level, original_level)


if __name__ == "__main__":
    unittest.main()
