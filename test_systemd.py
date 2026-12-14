"""The systemd commands (enable, disable, status, start, restart, logs, quadlet) with and without TIMER.

Runs podded in-process with HOME in a temporary folder and subprocess.run replaced,
so neither podman nor systemd are touched: python3 test_systemd.py
"""

import contextlib
import importlib.util
import io
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

PODDED = Path(__file__).resolve().parent / "podded.py"
GENERATED_QUADLET = "[Container]\nImage=img:latest\n\n[Install]\nWantedBy=default.target\n"
RESTART_TIMER = "[Timer]\nOnCalendar=*-*-* 03:00:00\n"
BACKUP_TIMER = """
# nightly backup
[Timer]
OnCalendar=*-*-* 04:00:00
Persistent=true

[Service]
ExecStart=/usr/bin/podman exec mc /backup.sh
"""


class SystemdTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="podded_systemd_")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "mc.py").write_text(PODDED.read_text())
        with mock.patch.dict(os.environ, {"HOME": str(self.dir / "home")}):
            spec = importlib.util.spec_from_file_location(f"podded_{id(self)}", self.dir / "mc.py")
            assert spec and spec.loader
            self.podded: Any = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.podded)
        self.podded.COMMAND = ["img:latest"]
        self.units = self.dir / "home" / ".config" / "systemd" / "user"
        self.quadlet = self.dir / "home" / ".config" / "containers" / "systemd" / "mc.container"
        self.calls = []
        self.analyze_installed = True
        self.verify_output = ""
        self.verified_files_existed = None

    def fake_run(self, cmd, *_args, **_kwargs):
        self.calls.append(cmd)
        if cmd[0] == "systemd-analyze":
            self.verified_files_existed = all(Path(p).exists() for p in cmd[3:])
            return mock.Mock(stdout="", stderr=self.verify_output, returncode=1)
        return mock.Mock(stdout=GENERATED_QUADLET, returncode=0)

    def fake_which(self, name):
        return (
            "/usr/bin/systemd-analyze"
            if name == "systemd-analyze" and self.analyze_installed
            else None
        )

    def run_podded(self, *args: str) -> str:
        stdout = io.StringIO()
        with (
            mock.patch.object(self.podded.subprocess, "run", self.fake_run),
            mock.patch.object(self.podded.shutil, "which", self.fake_which),
            contextlib.redirect_stdout(stdout),
        ):
            self.podded.main_(list(args))
        return stdout.getvalue()

    def verify_calls(self) -> list[list[str]]:
        return [call for call in self.calls if call[0] == "systemd-analyze"]

    def systemctl_calls(self) -> list[list[str]]:
        return [call[2:] for call in self.calls if call[:2] == ["systemctl", "--user"]]

    def test_enable_without_timer_writes_only_the_quadlet(self):
        self.run_podded("enable")
        self.assertTrue(self.quadlet.exists())
        self.assertFalse(self.units.exists())
        self.assertEqual(self.systemctl_calls(), [["daemon-reload"], ["restart", "mc"]])

    def test_enable_with_restart_timer(self):
        self.podded.TIMER = RESTART_TIMER
        self.run_podded("enable")
        self.assertEqual(
            (self.units / "mc-timer.timer").read_text(),
            "[Unit]\nDescription=podded timer for mc\n\n[Timer]\nOnCalendar=*-*-* 03:00:00\n\n"
            "[Install]\nWantedBy=timers.target\n",
        )
        self.assertEqual(
            (self.units / "mc-timer.service").read_text(),
            "[Unit]\nDescription=podded timer action for mc\n\n[Service]\nType=oneshot\n"
            "ExecStart=systemctl --user try-restart mc.service\n",
        )
        self.assertEqual(
            self.systemctl_calls(),
            [
                ["daemon-reload"],
                ["restart", "mc"],
                ["enable", "mc-timer.timer"],
                ["restart", "mc-timer.timer"],
            ],
        )

    def test_own_service_section_replaces_the_restart(self):
        self.podded.TIMER = BACKUP_TIMER
        self.run_podded("enable")
        self.assertIn("Persistent=true\n", (self.units / "mc-timer.timer").read_text())
        self.assertEqual(
            (self.units / "mc-timer.service").read_text(),
            "[Unit]\nDescription=podded timer action for mc\n\n[Service]\nType=oneshot\n"
            "ExecStart=/usr/bin/podman exec mc /backup.sh\n",
        )

    def test_enable_after_removing_timer_removes_its_units(self):
        self.podded.TIMER = RESTART_TIMER
        self.run_podded("enable")
        self.podded.TIMER = ""
        self.calls.clear()
        self.run_podded("enable")
        self.assertFalse((self.units / "mc-timer.timer").exists())
        self.assertFalse((self.units / "mc-timer.service").exists())
        self.assertEqual(
            self.systemctl_calls(),
            [["disable", "--now", "mc-timer.timer"], ["daemon-reload"], ["restart", "mc"]],
        )

    def test_disable_removes_quadlet_and_timer(self):
        self.podded.TIMER = RESTART_TIMER
        self.run_podded("enable")
        self.calls.clear()
        self.run_podded("disable")
        self.assertFalse(self.quadlet.exists())
        self.assertEqual(list(self.units.iterdir()), [])
        self.assertEqual(
            self.systemctl_calls(),
            [["disable", "--now", "mc-timer.timer"], ["stop", "mc"], ["daemon-reload"]],
        )

    def test_status_includes_the_timer(self):
        self.run_podded("status")
        self.podded.TIMER = RESTART_TIMER
        self.run_podded("enable")
        self.calls.clear()
        self.run_podded("status")
        self.assertEqual(self.systemctl_calls(), [["status", "mc", "mc-timer.timer"]])

    def test_start_and_restart_only_call_systemctl(self):
        self.run_podded("start")
        self.run_podded("restart")
        self.assertEqual(
            self.calls,
            [["systemctl", "--user", "start", "mc"], ["systemctl", "--user", "restart", "mc"]],
        )
        self.assertFalse(self.quadlet.exists())

    def test_logs_open_at_the_end(self):
        self.run_podded("logs")
        self.assertEqual(self.calls, [["journalctl", "--user", "-u", "mc", "-a", "-e"]])

    def test_logs_follow(self):
        self.run_podded("logs", "follow")
        self.assertEqual(self.calls, [["journalctl", "--user", "-u", "mc", "-a", "-f"]])

    def test_logs_follow_with_arguments(self):
        self.run_podded("logs", "follow", "-g", "ERROR")
        self.assertEqual(
            self.calls, [["journalctl", "--user", "-u", "mc", "-a", "-f", "-g", "ERROR"]]
        )

    def test_logs_follow_ends_quietly_on_ctrl_c(self):
        def interrupted(cmd, *_args, **_kwargs):
            self.calls.append(cmd)
            raise KeyboardInterrupt

        self.fake_run = interrupted
        self.run_podded("logs", "follow")
        self.assertEqual(len(self.calls), 1)

    def test_logs_pass_other_arguments_to_journalctl(self):
        self.run_podded("logs", "--since", "03:00", "-g", "Saved")
        self.assertEqual(
            self.calls,
            [["journalctl", "--user", "-u", "mc", "-a", "--since", "03:00", "-g", "Saved"]],
        )

    def test_quadlet_prints_timer_units_without_writing(self):
        self.podded.TIMER = RESTART_TIMER
        stdout = self.run_podded("quadlet")
        self.assertIn(f"# {(self.units / 'mc-timer.timer').as_posix()}\n[Unit]", stdout)
        self.assertIn("ExecStart=systemctl --user try-restart mc.service", stdout)
        self.assertFalse(self.units.exists())
        self.assertFalse(self.quadlet.exists())

    def test_enable_verifies_timer_units_before_reload(self):
        self.podded.TIMER = RESTART_TIMER
        self.run_podded("enable")
        verify = [self.units / "mc-timer.timer", self.units / "mc-timer.service"]
        self.assertEqual(
            self.verify_calls(),
            [["systemd-analyze", "--user", "verify"] + [p.as_posix() for p in verify]],
        )
        self.assertTrue(self.verified_files_existed)
        self.assertLess(
            self.calls.index(self.verify_calls()[0]),
            self.calls.index(["systemctl", "--user", "daemon-reload"]),
        )

    def test_verify_warnings_only_about_our_units(self):
        self.podded.TIMER = "[Timer]\nOnCalendar=daily\nPersistant=true\n"
        self.verify_output = (
            f"{self.units}/mc-timer.timer:5: Unknown key name 'Persistant' in section 'Timer', "
            "ignoring.\n"
            f"{self.units}/other.timer:2: Unknown key name 'OnCalender' in section 'Timer', "
            "ignoring.\nother.timer: Timer unit lacks value setting. Refusing.\n"
        )
        stdout = self.run_podded("enable")
        self.assertIn("WARNING: systemd reports problems with TIMER:\n  ", stdout)
        self.assertIn("mc-timer.timer:5: Unknown key name 'Persistant'", stdout)
        self.assertNotIn("other.timer", stdout)
        self.assertEqual(self.systemctl_calls()[-1], ["restart", "mc-timer.timer"])

    def test_no_warning_for_a_clean_timer_or_without_timer(self):
        self.verify_output = "other.timer: Timer unit lacks value setting. Refusing.\n"
        self.assertNotIn("WARNING", self.run_podded("enable"))
        self.assertEqual(self.verify_calls(), [])
        self.podded.TIMER = RESTART_TIMER
        self.assertNotIn("WARNING", self.run_podded("enable"))

    def test_without_systemd_analyze_the_timer_is_not_checked(self):
        self.analyze_installed = False
        self.podded.TIMER = RESTART_TIMER
        stdout = self.run_podded("enable")
        self.assertIn("WARNING: systemd-analyze not found, TIMER was not checked", stdout)
        self.assertEqual(self.verify_calls(), [])
        self.assertTrue((self.units / "mc-timer.timer").exists())

    def test_invalid_timer_changes_nothing(self):
        for timer in ["OnCalendar=daily", "[Timer]\n[Unit]\nX=1", "[Service]\nExecStart=x"]:
            with self.subTest(timer=timer):
                self.podded.TIMER = timer
                with self.assertRaises(self.podded.ArgumentError):
                    self.run_podded("enable")
                self.assertFalse(self.quadlet.exists())
                self.assertFalse(self.units.exists())
                self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
