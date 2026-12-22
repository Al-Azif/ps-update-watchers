"""Tests for the installable CLI, Agent Skill, and release helper scripts."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import os
import runpy
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from _support import ROOT  # noqa: E402

import ps_update_core as core  # noqa: E402
from ps_update_watchers import (  # noqa: E402
    __version__,
    cli,
    ps4_update_check,
)


def load_helper(module_name: str, relative_path: str):
    path = ROOT / relative_path
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


class PackagingMetadataTests(unittest.TestCase):
    def test_package_and_core_versions_match(self) -> None:
        self.assertEqual(core.__version__, __version__)
        self.assertRegex(__version__, r"^\d+\.\d+\.\d+$")

    def test_pyinstaller_entry_points_exist(self) -> None:
        builder = load_helper("build_binaries_helper", "scripts/build_binaries.py")
        for entry in builder.ENTRIES.values():
            self.assertTrue(Path(entry).is_file(), entry)

    def test_check_version_helper_accepts_and_rejects_tags(self) -> None:
        helper = load_helper("check_version_helper", "scripts/check_version.py")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(helper.main([f"v{__version__}"]), 0)
            self.assertEqual(helper.main([__version__]), 0)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(helper.main(["v9.9.9"]), 1)
        self.assertIn("does not match", err.getvalue())


class AgentSkillTests(unittest.TestCase):
    def test_skill_validates(self) -> None:
        helper = load_helper("validate_skill_helper", "scripts/validate_skill.py")
        self.assertEqual(helper.validate_skill(), [])
        self.assertEqual(helper.main([]), 0)

    def test_skill_archive_has_installable_layout(self) -> None:
        packager = load_helper("package_skill_helper", "scripts/package_skill.py")
        with tempfile.TemporaryDirectory() as tmp:
            archive = packager.package_skill(Path(tmp))
            self.assertTrue(archive.is_file())
            self.assertTrue(archive.with_name(archive.name + ".sha256").is_file())
            with zipfile.ZipFile(archive) as bundle:
                names = set(bundle.namelist())
        self.assertIn("ps-update-watchers/SKILL.md", names)
        self.assertIn("ps-update-watchers/scripts/run_watcher.py", names)
        self.assertIn("ps-update-watchers/LICENSE", names)

    def test_skill_launcher_runs_from_checkout(self) -> None:
        helper = ROOT / "skills" / "ps-update-watchers" / "scripts" / "run_watcher.py"
        result = subprocess.run(
            [sys.executable, str(helper), "--version"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertIn(__version__, result.stdout)


class UnifiedCliTests(unittest.TestCase):
    def test_version_option(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as raised:
            cli.main(["--version"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn(__version__, output.getvalue())

    def test_all_runs_ps4_then_ps5_and_aggregates_failure(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(cli.ps4_update_check, "main", return_value=1) as ps4_main,
            mock.patch.object(cli.ps5_update_check, "main", return_value=0) as ps5_main,
        ):
            rc = cli.main(["--platform", "all", "--region", "eu", "--base-dir", tmp])
        self.assertEqual(rc, 1)
        expected = ["--region", "eu", "--base-dir", tmp]
        ps4_main.assert_called_once_with(expected)
        ps5_main.assert_called_once_with(expected)

    def test_single_platform_skips_the_other(self) -> None:
        with (
            mock.patch.object(cli.ps4_update_check, "main", return_value=0) as ps4_main,
            mock.patch.object(
                cli.ps5_update_check, "main", side_effect=AssertionError("PS5 should not run")
            ),
        ):
            self.assertEqual(cli.main(["--platform", "ps4", "--region", "jp"]), 0)
        ps4_main.assert_called_once_with(["--region", "jp"])

    def test_adapter_uses_explicit_base_dir_for_logging_and_output(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(ps4_update_check, "setup_logging") as setup_logging,
            mock.patch.object(ps4_update_check, "check_updates", return_value=0) as check_updates,
        ):
            base_dir = Path(tmp).resolve()
            self.assertEqual(ps4_update_check.main(["--base-dir", tmp]), 0)
        setup_logging.assert_called_once_with(base_dir / "ps4-update-check.log")
        check_updates.assert_called_once_with(region="us", base_dir=base_dir)

    def test_runpy_legacy_launcher_exposes_callable_api(self) -> None:
        namespace = runpy.run_path(str(ROOT / "ps4-update-check.py"))
        self.assertEqual(namespace["__version__"], __version__)
        self.assertTrue(callable(namespace["check_updates"]))
        self.assertTrue(callable(namespace["parse_updatelist"]))
        args = namespace["parse_args"](["--region", "eu"])
        self.assertEqual(args.region, "eu")
        self.assertEqual(Path(namespace["BASE_DIR"]), ROOT.resolve())

    def test_installed_style_import_defaults_to_working_directory(self) -> None:
        env = os.environ.copy()
        env.pop("BASE_DIR", None)
        env["PYTHONPATH"] = str(ROOT)
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from ps_update_watchers import ps5_update_check as m; print(m.BASE_DIR)",
                ],
                cwd=tmp,
                env=env,
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
        self.assertEqual(Path(result.stdout.strip()), Path(tmp).resolve())


class ReleaseHelperTests(unittest.TestCase):
    def test_checksum_manifest(self) -> None:
        helper = load_helper("generate_checksums_helper", "scripts/generate_checksums.py")
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "alpha.bin").write_bytes(b"alpha")
            (directory / "beta.bin").write_bytes(b"beta")
            (directory / "ignore.sha256").write_text("ignored", encoding="utf-8")
            self.assertEqual(helper.main([tmp]), 0)
            manifest = (directory / "SHA256SUMS").read_text(encoding="utf-8")
        expected_alpha = hashlib.sha256(b"alpha").hexdigest()
        self.assertIn(f"{expected_alpha}  alpha.bin", manifest)
        self.assertNotIn("ignore.sha256", manifest)

    def test_binary_archive_contains_all_commands_and_docs(self) -> None:
        helper = load_helper("package_binaries_helper", "scripts/package_binaries.py")
        extension = ".exe" if os.name == "nt" else ""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dist = base / "dist"
            dist.mkdir()
            for name in helper.BINARIES:
                (dist / f"{name}{extension}").write_bytes(name.encode())
            archive = helper.package_binaries(dist, base / "out", "v1.0.0", "test-x86_64")
            self.assertTrue(archive.is_file())
            self.assertTrue(archive.with_name(archive.name + ".sha256").is_file())
            if archive.suffix == ".zip":
                with zipfile.ZipFile(archive) as bundle:
                    names = set(bundle.namelist())
            else:
                with tarfile.open(archive, "r:gz") as bundle:
                    names = set(bundle.getnames())
        for name in helper.BINARIES:
            self.assertIn(f"{name}{extension}", names)
        self.assertIn("README.md", names)
        self.assertIn("LICENSE", names)

    def test_missing_binary_is_an_error(self) -> None:
        helper = load_helper("package_binaries_missing", "scripts/package_binaries.py")
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(FileNotFoundError):
            helper.package_binaries(Path(tmp), Path(tmp) / "out", "1.0.0", "test")


if __name__ == "__main__":
    unittest.main()
