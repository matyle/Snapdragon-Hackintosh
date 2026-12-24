#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Unit tests for tools/macos/x1e-clock-floor.sh and com.x1e.clock-floor.plist."""
import os
import plistlib
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "x1e-clock-floor.sh"
PLIST = HERE / "com.x1e.clock-floor.plist"


class ClockFloorTests(unittest.TestCase):
    def _run(self, args, *, state_path: Path, fake_now: int, hook_path: Path):
        env = dict(os.environ)
        env["X1E_CLOCK_FLOOR_STATE"] = str(state_path)
        env["X1E_CLOCK_FLOOR_FAKE_NOW"] = str(fake_now)
        env["X1E_CLOCK_FLOOR_SET_HOOK"] = str(hook_path)
        return subprocess.run(
            ["/bin/sh", str(SCRIPT), *args],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )

    def test_plist_well_formed_and_matches_libexec_path(self):
        data = plistlib.loads(PLIST.read_bytes())
        self.assertEqual(data["Label"], "com.x1e.clock-floor")
        self.assertEqual(data["ProgramArguments"], ["/bin/sh", "/usr/local/libexec/x1e-clock-floor.sh"])
        self.assertTrue(data["RunAtLoad"])
        self.assertTrue(data["KeepAlive"])

    def test_initial_save_and_monotonic_advance(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            state = base / "floor.epoch"
            hook = base / "applied.epoch"

            self._run(["--once"], state_path=state, fake_now=1798000000, hook_path=hook)
            self.assertFalse(hook.exists())
            self.assertEqual(state.read_text(encoding="utf-8").strip(), "1798000000")

            # Advancing wall clock updates saved floor without stepping clock backward
            self._run(["--once"], state_path=state, fake_now=1798003600, hook_path=hook)
            self.assertFalse(hook.exists())
            self.assertEqual(state.read_text(encoding="utf-8").strip(), "1798003600")

    def test_regressed_boot_clock_lifted_above_saved_floor(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            state = base / "floor.epoch"
            hook = base / "applied.epoch"
            state.write_text("1798050000\n", encoding="utf-8")

            # Simulate PMIC RTC cold/dual-boot wall-clock regression (-21 days)
            self._run(["--once"], state_path=state, fake_now=1796200000, hook_path=hook)
            self.assertTrue(hook.exists())
            self.assertEqual(hook.read_text(encoding="utf-8").strip(), "1798050002")
            self.assertEqual(state.read_text(encoding="utf-8").strip(), "1798050002")

    def test_corrupt_or_pre2026_floor_ignored_safely(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            state = base / "floor.epoch"
            hook = base / "applied.epoch"
            state.write_text("corrupt-data\n", encoding="utf-8")

            # Pre-2026 garbage clock is neither trusted nor persisted
            self._run(["--once"], state_path=state, fake_now=946684800, hook_path=hook)
            self.assertFalse(hook.exists())
            self.assertEqual(state.read_text(encoding="utf-8").strip(), "corrupt-data")

            # Once NTP reaches a sane >= 2026 epoch, corrupt file is atomically replaced
            self._run(["--once"], state_path=state, fake_now=1798060000, hook_path=hook)
            self.assertFalse(hook.exists())
            self.assertEqual(state.read_text(encoding="utf-8").strip(), "1798060000")


if __name__ == "__main__":
    unittest.main()
