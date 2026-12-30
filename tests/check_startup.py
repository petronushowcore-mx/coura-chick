"""Check ownership and publication in temporary directories, never at login."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import chick_startup as startup


class Fixture(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.root = Path(area.name).resolve()
        self.folder = self.root / "Test Startup"
        self.folder.mkdir()
        self.path = self.folder / "Coura Chick.lnk"
        self.config = self.root / "My profile & 'Ω' $(echo test).json"
        self.config.write_text("{}", encoding="utf-8")
        self.replace("_startup_folder", lambda: self.folder)

    def replace(self, name, value):
        change = patch.object(startup, name, value)
        change.start()
        self.addCleanup(change.stop)


class PortableTests(Fixture):
    def setUp(self):
        super().setUp()
        exe = self.root / "Python test" / "pythonw.exe"
        exe.parent.mkdir()
        exe.touch()
        change = patch.object(sys, "executable", str(exe))
        change.start()
        self.addCleanup(change.stop)
        self.replace("_verify", self.verify)
        self.replace("_delete_verified", self.delete)

    @staticmethod
    def verify(path, spec, *, create):
        if create:
            path.write_text(json.dumps(spec), encoding="utf-8")
        elif json.loads(path.read_text(encoding="utf-8")) != spec:
            raise ValueError("Mismatched shortcut")

    @staticmethod
    def delete(path, expected):
        if path.read_bytes() != expected:
            raise ValueError("Replaced")
        path.unlink()

    def test_round_trip_and_exact_arguments(self):
        result = startup.install(self.config)
        self.assertEqual(result, dict(status="installed", config=str(self.config), shortcut=str(self.path)))
        spec = json.loads(self.path.read_text(encoding="utf-8"))
        args = ["-B", str(Path(startup.__file__).absolute().with_name("chick.py")),
                "--config", str(self.config), "wake", "watch"]
        self.assertEqual(spec["arguments"], subprocess.list2cmdline(args))
        self.assertEqual(spec["target"], sys.executable)
        self.assertEqual(startup.install(self.config)["status"], "already_installed")
        self.config.unlink()
        self.assertEqual(startup.uninstall(self.config)["status"], "uninstalled")
        self.assertEqual(startup.uninstall(self.config)["status"], "absent")
        self.assertFalse(list(self.folder.iterdir()))

    def assert_protected(self, config):
        data = self.path.read_bytes()
        for action in (startup.install, startup.uninstall):
            with self.assertRaises(ValueError):
                action(config)
            self.assertEqual(self.path.read_bytes(), data)

    def test_foreign_shortcut_is_never_opened_by_shell(self):
        self.path.write_bytes(b"other application")
        self.replace("_verify", lambda *a, **kw: self.fail("unexpected shell call"))
        self.assert_protected(self.config)

    def test_different_profile_and_edited_arguments(self):
        startup.install(self.config)
        other = self.root / "other.json"
        other.touch()
        self.assert_protected(other)
        spec = json.loads(self.path.read_text(encoding="utf-8"))
        spec["arguments"] += " --changed"
        self.path.write_text(json.dumps(spec), encoding="utf-8")
        self.assert_protected(self.config)

    def test_competing_install_does_not_replace_first_writer(self):
        def compete(path, spec, *, create):
            self.verify(path, spec, create=create)
            self.path.write_bytes(b"competing install")

        self.replace("_verify", compete)
        with self.assertRaises(FileExistsError):
            startup.install(self.config)
        self.assertEqual(self.path.read_bytes(), b"competing install")

    def test_failed_creation_leaves_no_shortcut(self):
        def fail(path, spec, *, create):
            path.write_bytes(b"partial")
            raise OSError("verification failed")

        self.replace("_verify", fail)
        with self.assertRaises(OSError):
            startup.install(self.config)
        self.assertFalse(list(self.folder.iterdir()))

    def test_missing_profile_and_environment_expansion(self):
        with self.assertRaises(ValueError):
            startup.install(self.root / "missing.json")
        percent = self.root / "%TEMP%.json"
        percent.touch()
        with self.assertRaises(ValueError):
            startup.install(percent)
        self.assertFalse(list(self.folder.iterdir()))

    def test_directory_is_preserved(self):
        self.path.mkdir()
        for action in (startup.install, startup.uninstall):
            with self.assertRaises(ValueError):
                action(self.config)
        self.assertTrue(self.path.is_dir())


@unittest.skipUnless(sys.platform == "win32", "Requires Windows")
class WindowsTests(Fixture):
    def test_windows_shortcut_in_temporary_folder(self):
        self.assertEqual(startup.install(self.config)["status"], "installed")
        data = self.path.read_bytes()
        self.assertEqual(data[:4], b"L\0\0\0")
        self.assertEqual(startup.install(self.config)["status"], "already_installed")
        other = self.root / "second profile.json"
        other.touch()
        for action in (startup.install, startup.uninstall):
            with self.assertRaises(ValueError):
                action(other)
        self.assertEqual(self.path.read_bytes(), data)
        self.assertEqual(startup.uninstall(self.config)["status"], "uninstalled")
        self.assertFalse(list(self.folder.iterdir()))

    def test_changed_bytes_prevent_handle_deletion(self):
        self.path.write_bytes(b"replacement")
        with self.assertRaises(ValueError):
            startup._delete_verified(self.path, b"old")
        self.assertEqual(self.path.read_bytes(), b"replacement")


if __name__ == "__main__":
    unittest.main()
