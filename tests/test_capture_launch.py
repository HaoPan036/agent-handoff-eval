"""No real launchctl calls or changes to the OS login environment."""
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from handoff_eval import capture_launch as launch


class LaunchAgentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.folder = self.home / "Library" / "LaunchAgents"
        self.store = self.home / "private-samples"
        self.argv = ["/usr/bin/python3", "-B", "/example path/demo.py", "capture", "poll"]
        self.jobs = set()
        for guard in (patch.object(Path, "home", return_value=self.home),
                      patch.object(launch.subprocess, "run", side_effect=self.fake),
                      patch.object(launch.sys, "platform", "darwin")):
            guard.start()
            self.addCleanup(guard.stop)

    def fake(self, command, **options):
        self.assertEqual(command[0], "/bin/launchctl")
        self.assertNotIn("shell", options)
        self.assertEqual(options["stdout"], subprocess.DEVNULL)
        self.assertEqual(options["stderr"], subprocess.DEVNULL)
        self.assertGreater(options["timeout"], 0)
        domain = f"gui/{os.getuid()}"
        if command[1] == "bootstrap":
            self.assertEqual(command[2], domain)
            file = Path(command[3])
            self.assertEqual(file.parent, self.folder)
            self.jobs.add(domain + "/" + file.stem)
            status = 0
        elif command[1] == "bootout":
            self.jobs.remove(command[2])
            status = 0
        else:
            self.assertEqual(command[1], "print")
            status = 0 if command[2] in self.jobs else 113
        return subprocess.CompletedProcess(command, status)

    def test_idempotent_cycle_and_exact_direct_arguments(self):
        self.assertFalse(launch.loaded(self.store))
        launch.enable(self.store, self.argv)
        self.assertTrue(launch.loaded(self.store))
        file, = self.folder.glob("*.plist")
        self.assertNotIn(self.store.name, file.name)
        self.assertEqual(file.stat().st_mode & 0o077, 0)
        data = plistlib.loads(file.read_bytes())
        self.assertEqual(data, {"Label": file.stem, "ProgramArguments": self.argv, "StartInterval": 60,
                                 "StandardOutPath": "/dev/null", "StandardErrorPath": "/dev/null", "Umask": 63})
        inode = file.stat().st_ino
        launch.enable(self.store, self.argv)
        self.assertEqual(file.stat().st_ino, inode)
        self.assertEqual(sum(c.args[0][1] == "bootstrap" for c in launch.subprocess.run.call_args_list), 1)
        launch.disable(self.store, self.argv)
        self.assertFalse(launch.loaded(self.store))
        self.assertFalse(file.exists())
        launch.disable(self.store, self.argv)
        self.assertEqual(sum(c.args[0][1] == "bootout" for c in launch.subprocess.run.call_args_list), 1)

    def test_multiple_stores_and_reenable_existing_unloaded_plist(self):
        other = self.home / "other"
        launch.enable(self.store, self.argv)
        self.jobs.clear()
        launch.enable(self.store, self.argv)
        launch.enable(other, self.argv)
        launch.disable(other, self.argv)
        self.assertTrue(launch.loaded(self.store))
        self.assertFalse(launch.loaded(other))

    def test_reject_modified_or_symlinked_plist(self):
        launch.enable(self.store, self.argv)
        file, = self.folder.glob("*.plist")
        for fn in (launch.enable, launch.disable):
            with self.assertRaises(ValueError):
                fn(self.store, self.argv + ["other"])
        file.write_bytes(b"custom")
        for fn in (launch.enable, launch.disable):
            with self.assertRaises(ValueError):
                fn(self.store, self.argv)
        self.assertEqual(file.read_bytes(), b"custom")
        file.unlink()
        file.symlink_to(self.home / "nothing")
        with self.assertRaises(ValueError):
            launch.enable(self.store, self.argv)
        self.assertTrue(file.is_symlink())
        self.assertTrue(launch.loaded(self.store))

    def test_failed_registration_rolls_back_new_file_only(self):
        launch.subprocess.run.side_effect = None
        launch.subprocess.run.return_value = subprocess.CompletedProcess([], 113)
        with self.assertRaises(ValueError):
            launch.enable(self.store, self.argv)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_failed_removal_keeps_definition(self):
        launch.enable(self.store, self.argv)
        launch.subprocess.run.side_effect = lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, int(cmd[1] == "bootout"))
        with self.assertRaises(ValueError):
            launch.disable(self.store, self.argv)
        self.assertEqual(len(list(self.folder.glob("*.plist"))), 1)

    def test_refuse_unowned_service_and_relative_program(self):
        with self.assertRaises(ValueError):
            launch.enable(self.store, ["relative"])
        self.jobs.add(launch._target(self.store))
        for fn in (launch.enable, launch.disable):
            with self.assertRaises(ValueError):
                fn(self.store, self.argv)
        self.assertFalse(self.folder.exists())
        self.assertTrue(launch.loaded(self.store))

    def test_unsupported_platform_and_timeout(self):
        with patch.object(launch.sys, "platform", "linux"):
            self.assertFalse(launch.loaded(self.store))
            with self.assertRaises(ValueError):
                launch.enable(self.store, self.argv)
        launch.subprocess.run.assert_not_called()
        launch.subprocess.run.side_effect = subprocess.TimeoutExpired("mock", 10)
        with self.assertRaises(ValueError):
            launch.enable(self.store, self.argv)
        self.assertFalse(self.folder.exists())
