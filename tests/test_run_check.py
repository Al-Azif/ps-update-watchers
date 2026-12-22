"""End-to-end run_check tests (conditional GET, state, failures, locking, sweep)."""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from xml.etree import ElementTree as ET

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from _support import ROOT, TestUpdateServer, http_date, load_script, make_logger  # noqa: E402

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ps_update_core as core  # noqa: E402

ps4 = load_script("ps4_update_check_run", "ps4-update-check.py")
ps5 = load_script("ps5_update_check_run", "ps5-update-check.py")


def parse_test_update(xml_bytes, region, client, logger):
    del region, client, logger
    root = ET.fromstring(xml_bytes)
    label = root.attrib["label"]
    safe = "".join(ch for ch in label if ch.isalnum())
    return core.ParsedUpdate(
        label=label,
        safe_label=safe,
        system_url=root.findtext("sys") or "",
        recovery_url=root.findtext("rec") or "",
    )


def make_spec(server: TestUpdateServer) -> core.PlatformSpec:
    return core.PlatformSpec(
        name="test",
        url_template=server.url("/update.xml"),
        allowed_host_suffixes=("127.0.0.1",),
        checksum_algorithm="md5",
        pup_prefix="PS4UPDATE",
        xml_prefix="ps4-updatelist",
        state_filename=".test-updatelist.last-modified",
        parse_update=parse_test_update,
        user_agent="ps-update-tests/2.0",
        regions=("us", "eu"),
        default_region="us",
        drift_tolerance=timedelta(seconds=5),
        partial_globs=("PS4UPDATE_*.PUP.*.partial",),
    )


def add_release(
    server: TestUpdateServer,
    label: str,
    sys_body: bytes,
    rec_body: bytes,
    last_modified: str,
    update_path: str = "/update.xml",
) -> tuple[str, str]:
    sys_hash = hashlib.md5(sys_body, usedforsecurity=False).hexdigest()
    rec_hash = hashlib.md5(rec_body, usedforsecurity=False).hexdigest()
    sys_path = f"/sys_{sys_hash}/PS4UPDATE.PUP"
    rec_path = f"/rec_{rec_hash}/PS4UPDATE.PUP"
    server.set_file(sys_path, sys_body)
    server.set_file(rec_path, rec_body)
    xml = (
        f'<update label="{label}">'
        f"<sys>{server.url(sys_path)}?dest=us</sys>"
        f"<rec>{server.url(rec_path)}?dest=us</rec>"
        "</update>"
    ).encode()
    server.set_file(update_path, xml, last_modified)
    return sys_path, rec_path


def count_requests(server: TestUpdateServer, path: str) -> int:
    return sum(1 for request in server.requests if request["path"] == path)


class RunCheckTests(unittest.TestCase):
    def test_end_to_end_304_drift_and_new_release(self) -> None:
        logger = make_logger("run-end-to-end")
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            spec = make_spec(server)
            sys_v1 = b"system-v1" * 1000
            rec_v1 = b"recovery-v1" * 1000
            add_release(server, "14.05", sys_v1, rec_v1, http_date(0))

            self.assertEqual(
                core.run_check(spec, base_dir, region="us", logger=logger, backoff_seconds=0),
                0,
            )
            system_v1 = base_dir / "System" / "PS4UPDATE_1405.PUP"
            recovery_v1 = base_dir / "Recovery" / "PS4UPDATE_1405.PUP"
            self.assertEqual(system_v1.read_bytes(), sys_v1)
            self.assertEqual(recovery_v1.read_bytes(), rec_v1)
            self.assertTrue((base_dir / "ps4-updatelist_1405.xml").is_file())
            state_file = base_dir / spec.state_filename
            self.assertEqual(state_file.read_text(encoding="utf-8").strip(), http_date(0))
            self.assertEqual(len(server.requests), 3)

            # Unchanged release: single conditional GET gets 304; no PUP traffic.
            self.assertEqual(
                core.run_check(spec, base_dir, region="us", logger=logger, backoff_seconds=0),
                0,
            )
            self.assertEqual(len(server.requests), 4)
            self.assertEqual(server.requests[-1]["path"], "/update.xml")
            self.assertEqual(server.requests[-1]["ims"], http_date(0))
            self.assertEqual(state_file.read_text(encoding="utf-8").strip(), http_date(0))

            # Upload skew <= tolerance: 200 response is not re-downloaded; anchor advances.
            server.set_file(
                "/update.xml",
                (base_dir / "ps4-updatelist_1405.xml").read_bytes(),
                http_date(3),
            )
            self.assertEqual(
                core.run_check(spec, base_dir, region="us", logger=logger, backoff_seconds=0),
                0,
            )
            self.assertEqual(len(server.requests), 5)
            self.assertEqual(count_requests(server, "/update.xml"), 3)
            self.assertEqual(state_file.read_text(encoding="utf-8").strip(), http_date(3))
            self.assertEqual(system_v1.read_bytes(), sys_v1)

            # A genuinely newer release downloads two new PUPs and updates state.
            sys_v2 = b"system-v2" * 1100
            rec_v2 = b"recovery-v2" * 1200
            add_release(server, "14.06", sys_v2, rec_v2, http_date(60))
            self.assertEqual(
                core.run_check(spec, base_dir, region="us", logger=logger, backoff_seconds=0),
                0,
            )
            self.assertEqual((base_dir / "System" / "PS4UPDATE_1406.PUP").read_bytes(), sys_v2)
            self.assertEqual((base_dir / "Recovery" / "PS4UPDATE_1406.PUP").read_bytes(), rec_v2)
            self.assertTrue(system_v1.is_file())
            self.assertTrue(recovery_v1.is_file())
            self.assertEqual(state_file.read_text(encoding="utf-8").strip(), http_date(60))

    def test_failure_keeps_old_state_and_retry_skips_completed_system(self) -> None:
        logger = make_logger("run-failure")
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            spec = make_spec(server)
            add_release(server, "14.05", b"sys-one" * 100, b"rec-one" * 100, http_date(0))
            self.assertEqual(
                core.run_check(spec, base_dir, region="us", logger=logger, backoff_seconds=0),
                0,
            )
            state_file = base_dir / spec.state_filename
            self.assertEqual(state_file.read_text(encoding="utf-8").strip(), http_date(0))

            sys_two = b"sys-two" * 200
            rec_two = b"rec-two" * 200
            new_sys_path, new_rec_path = add_release(
                server, "14.06", sys_two, rec_two, http_date(60)
            )
            server.fail_paths.add(new_rec_path)

            self.assertEqual(
                core.run_check(spec, base_dir, region="us", logger=logger, backoff_seconds=0),
                1,
            )
            self.assertEqual(state_file.read_text(encoding="utf-8").strip(), http_date(0))
            self.assertEqual((base_dir / "System" / "PS4UPDATE_1406.PUP").read_bytes(), sys_two)
            self.assertFalse((base_dir / "Recovery" / "PS4UPDATE_1406.PUP").exists())
            self.assertEqual(count_requests(server, new_sys_path), 1)
            self.assertEqual(count_requests(server, new_rec_path), 1)

            server.fail_paths.remove(new_rec_path)
            self.assertEqual(
                core.run_check(spec, base_dir, region="us", logger=logger, backoff_seconds=0),
                0,
            )
            self.assertEqual((base_dir / "Recovery" / "PS4UPDATE_1406.PUP").read_bytes(), rec_two)
            self.assertEqual(state_file.read_text(encoding="utf-8").strip(), http_date(60))
            # System was reused from disk; only recovery needed another HTTP request.
            self.assertEqual(count_requests(server, new_sys_path), 1)
            self.assertEqual(count_requests(server, new_rec_path), 2)

    def test_shared_lock_blocks_run_without_network_traffic(self) -> None:
        logger = make_logger("run-lock")
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            spec = make_spec(server)
            add_release(server, "14.05", b"sys" * 100, b"rec" * 100, http_date(0))
            with core.FileLock(base_dir / core.SHARED_LOCK_FILENAME) as lock:
                self.assertTrue(lock.acquired)
                self.assertEqual(
                    core.run_check(spec, base_dir, region="us", logger=logger, backoff_seconds=0),
                    0,
                )
                self.assertEqual(server.requests, [])
            self.assertEqual(
                core.run_check(spec, base_dir, region="us", logger=logger, backoff_seconds=0),
                0,
            )
            self.assertEqual(len(server.requests), 3)

    def test_invalid_region_returns_failure_without_network(self) -> None:
        logger = make_logger("run-bad-region")
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            spec = make_spec(server)
            self.assertEqual(
                core.run_check(spec, Path(tmp), region="xx", logger=logger, backoff_seconds=0),
                1,
            )
            self.assertEqual(server.requests, [])

    def test_sweep_only_removes_old_matching_partials(self) -> None:
        logger = make_logger("run-sweep")
        with tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            system_dir = base_dir / "System"
            system_dir.mkdir()
            now = time.time()
            old = now - timedelta(days=8).total_seconds()
            recent = now - timedelta(days=1).total_seconds()

            stale = system_dir / "PS4UPDATE_1405.PUP.abcdef123456.partial"
            recent_partial = system_dir / "PS4UPDATE_1405.PUP.fedcba654321.partial"
            unrelated = system_dir / "other.part"
            other_platform = system_dir / "PS5UPDATE_1442.PUP.abcdef123456.partial"
            for path, mtime in (
                (stale, old),
                (recent_partial, recent),
                (unrelated, old),
                (other_platform, old),
            ):
                path.write_bytes(b"partial")
                os.utime(path, (mtime, mtime))

            core.sweep_stale_partials(
                base_dir,
                ("PS4UPDATE_*.PUP.*.partial",),
                max_age=timedelta(days=7),
                logger=logger,
            )
            self.assertFalse(stale.exists())
            self.assertTrue(recent_partial.exists())
            self.assertTrue(unrelated.exists())
            self.assertTrue(other_platform.exists())


class RegressionAndAdapterTests(unittest.TestCase):
    def test_release_changed_within_drift_window_is_not_skipped(self) -> None:
        logger = make_logger("run-drift-real-change")
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            spec = make_spec(server)
            add_release(server, "14.05", b"sys-v1" * 100, b"rec-v1" * 100, http_date(0))
            self.assertEqual(
                core.run_check(spec, base_dir, region="us", logger=logger, backoff_seconds=0),
                0,
            )

            # A real release published three seconds later is inside the 5s skew
            # tolerance, but must still be parsed and downloaded rather than skipped.
            add_release(server, "14.06", b"sys-v2" * 100, b"rec-v2" * 100, http_date(3))
            self.assertEqual(
                core.run_check(spec, base_dir, region="us", logger=logger, backoff_seconds=0),
                0,
            )
            self.assertEqual(
                (base_dir / "System" / "PS4UPDATE_1406.PUP").read_bytes(), b"sys-v2" * 100
            )
            self.assertEqual(
                (base_dir / "Recovery" / "PS4UPDATE_1406.PUP").read_bytes(), b"rec-v2" * 100
            )
            self.assertEqual(
                (base_dir / spec.state_filename).read_text(encoding="utf-8").strip(),
                http_date(3),
            )

    def test_state_files_are_per_region(self) -> None:
        logger = make_logger("run-region-state")
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            spec = replace(make_spec(server), url_template=server.url("/{region}/update.xml"))
            add_release(
                server,
                "14.05",
                b"us-sys" * 100,
                b"us-rec" * 100,
                http_date(60),
                update_path="/us/update.xml",
            )
            add_release(
                server,
                "14.06",
                b"eu-sys" * 100,
                b"eu-rec" * 100,
                http_date(0),
                update_path="/eu/update.xml",
            )

            self.assertEqual(
                core.run_check(spec, base_dir, region="us", logger=logger, backoff_seconds=0),
                0,
            )
            us_state = base_dir / spec.state_filename
            self.assertEqual(us_state.read_text(encoding="utf-8").strip(), http_date(60))

            self.assertEqual(
                core.run_check(spec, base_dir, region="eu", logger=logger, backoff_seconds=0),
                0,
            )
            eu_state = base_dir / ".test-updatelist.eu.last-modified"
            self.assertTrue(eu_state.is_file())
            self.assertEqual(eu_state.read_text(encoding="utf-8").strip(), http_date(0))
            self.assertEqual(us_state.read_text(encoding="utf-8").strip(), http_date(60))

            eu_updates = [r for r in server.requests if r["path"] == "/eu/update.xml"]
            self.assertEqual(len(eu_updates), 1)
            self.assertIsNone(eu_updates[0]["ims"])
            self.assertTrue((base_dir / "System" / "PS4UPDATE_1406.PUP").is_file())

    def test_missing_last_modified_returns_failure(self) -> None:
        logger = make_logger("run-no-last-modified")
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            spec = make_spec(server)
            server.set_file("/update.xml", b"<update/>", None)
            self.assertEqual(
                core.run_check(spec, base_dir, region="us", logger=logger, backoff_seconds=0),
                1,
            )
            self.assertEqual(len(server.requests), 1)
            self.assertFalse((base_dir / spec.state_filename).exists())

    def test_legacy_platform_lock_blocks_new_run(self) -> None:
        logger = make_logger("run-legacy-lock")
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            spec = make_spec(server)
            add_release(server, "14.05", b"sys" * 100, b"rec" * 100, http_date(0))
            for legacy_name in (".ps4-update-check.lock", ".ps5-update-check.lock"):
                with (
                    self.subTest(legacy=legacy_name),
                    core.FileLock(base_dir / legacy_name) as lock,
                ):
                    self.assertTrue(lock.acquired)
                    self.assertEqual(
                        core.run_check(
                            spec,
                            base_dir,
                            region="us",
                            logger=logger,
                            backoff_seconds=0,
                        ),
                        0,
                    )
                    self.assertEqual(server.requests, [])

    def test_ps5_adapter_end_to_end_with_local_recovery_override(self) -> None:
        logger = make_logger("run-ps5-adapter")
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            saved = {
                key: getattr(ps5, key)
                for key in ("URL_TEMPLATE", "ALLOWED_HOST_SUFFIXES", "fetch_recovery_url")
            }
            try:
                sys_body = b"ps5-system" * 200
                rec_body = b"ps5-recovery" * 200
                sys_hash = hashlib.sha256(sys_body).hexdigest()
                rec_hash = hashlib.sha256(rec_body).hexdigest()
                sys_path = f"/sys_{sys_hash}/PS5UPDATE.PUP"
                rec_path = f"/rec_{rec_hash}/PS5UPDATE.PUP"
                server.set_file(sys_path, sys_body)
                server.set_file(rec_path, rec_body)
                xml = (
                    '<?xml version="1.0"?>'
                    '<update_data_list><region id="us">'
                    '<system_pup label="26.08-14.42.00.01-00.00.00.0.1">'
                    f"<update_data><image>{server.url(sys_path)}?dest=us</image></update_data>"
                    "</system_pup></region></update_data_list>"
                ).encode()
                server.set_file("/update5.xml", xml, http_date(0))
                ps5.URL_TEMPLATE = server.url("/update5.xml")
                ps5.ALLOWED_HOST_SUFFIXES = ("127.0.0.1",)
                ps5.fetch_recovery_url = lambda region, client=None, logger=None: server.url(
                    rec_path
                )
                spec = ps5.make_spec()
                self.assertEqual(
                    core.run_check(
                        spec,
                        base_dir,
                        region="us",
                        logger=logger,
                        backoff_seconds=0,
                    ),
                    0,
                )
                self.assertEqual(
                    (base_dir / "System" / "PS5UPDATE_1442.PUP").read_bytes(), sys_body
                )
                self.assertEqual(
                    (base_dir / "Recovery" / "PS5UPDATE_1442.PUP").read_bytes(), rec_body
                )
                self.assertTrue((base_dir / "updatelist_1442.xml").is_file())
                self.assertEqual(
                    (base_dir / ".ps5-updatelist.last-modified")
                    .read_text(encoding="utf-8")
                    .strip(),
                    http_date(0),
                )
            finally:
                for key, value in saved.items():
                    setattr(ps5, key, value)

    def test_ps4_main_cli_base_dir_and_logging(self) -> None:
        with TestUpdateServer() as server, tempfile.TemporaryDirectory() as tmp:
            base_dir = Path(tmp)
            keys = ("URL_TEMPLATE", "ALLOWED_HOST_SUFFIXES", "BASE_DIR", "LOG_FILE")
            saved = {key: getattr(ps4, key) for key in keys}
            ps4_logger = ps4.LOGGER
            saved_level = ps4_logger.level
            saved_propagate = ps4_logger.propagate
            try:
                sys_body = b"ps4-system" * 200
                rec_body = b"ps4-recovery" * 200
                sys_hash = hashlib.md5(sys_body, usedforsecurity=False).hexdigest()
                rec_hash = hashlib.md5(rec_body, usedforsecurity=False).hexdigest()
                sys_path = f"/sys_{sys_hash}/PS4UPDATE.PUP"
                rec_path = f"/rec_{rec_hash}/PS4UPDATE.PUP"
                server.set_file(sys_path, sys_body)
                server.set_file(rec_path, rec_body)
                xml = (
                    '<?xml version="1.0"?>'
                    '<update_data_list><region id="us">'
                    '<system_pup label="14.05"><update_data>'
                    f"<image>{server.url(sys_path)}?dest=us</image>"
                    "</update_data></system_pup>"
                    f"<recovery_pup><image>{server.url(rec_path)}?dest=us</image>"
                    "</recovery_pup></region></update_data_list>"
                ).encode()
                server.set_file("/update4.xml", xml, http_date(0))

                ps4.URL_TEMPLATE = server.url("/update4.xml")
                ps4.ALLOWED_HOST_SUFFIXES = ("127.0.0.1",)
                ps4.BASE_DIR = base_dir
                ps4.LOG_FILE = base_dir / "ps4-update-check.log"
                args = ps4.parse_args(["--region", "us"])
                self.assertEqual(args.region, "us")
                self.assertEqual(ps4.main(["--region", "us"]), 0)

                self.assertEqual(
                    (base_dir / "System" / "PS4UPDATE_1405.PUP").read_bytes(), sys_body
                )
                self.assertEqual(
                    (base_dir / "Recovery" / "PS4UPDATE_1405.PUP").read_bytes(), rec_body
                )
                self.assertTrue((base_dir / "ps4-updatelist_1405.xml").is_file())
                log_text = (base_dir / "ps4-update-check.log").read_text(encoding="utf-8")
                self.assertIn("XML parser:", log_text)
                self.assertIn("Checking PS4 update list", log_text)
                self.assertIn("Downloaded", log_text)
            finally:
                for key, value in saved.items():
                    setattr(ps4, key, value)
                for handler in list(ps4_logger.handlers):
                    if getattr(handler, "_ps_update_file_handler", False):
                        ps4_logger.removeHandler(handler)
                        handler.close()
                ps4_logger.setLevel(saved_level)
                ps4_logger.propagate = saved_propagate


if __name__ == "__main__":
    unittest.main()
