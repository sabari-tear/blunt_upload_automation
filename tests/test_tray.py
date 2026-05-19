import datetime
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import tray


class _FakeIcon:
    def __init__(self):
        self.notifications = []
        self.menu_updates = 0

    def notify(self, message, title):
        self.notifications.append((title, message))

    def update_menu(self):
        self.menu_updates += 1


class TrayMockBehaviorTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.orig_last_run = tray._LAST_RUN_FILE

        tray._LAST_RUN_FILE = self.root / ".last_run_date"
        tray._stop_event.clear()
        tray._internet_event.set()
        while tray._lock.locked():
            tray._lock.release()

    def tearDown(self):
        tray._LAST_RUN_FILE = self.orig_last_run
        self.tmpdir.cleanup()

    def test_already_ran_today_returns_false_for_missing_or_corrupt_file(self):
        self.assertFalse(tray._already_ran_today())

        tray._LAST_RUN_FILE.write_bytes(b"\xff\xfe")
        self.assertFalse(tray._already_ran_today())

    def test_mark_ran_today_atomic_writes_date(self):
        tray._mark_ran_today()
        content = tray._LAST_RUN_FILE.read_text(encoding="utf-8").strip()
        self.assertEqual(content, datetime.date.today().isoformat())

    def test_run_upload_sends_login_error_notifications(self):
        icon = _FakeIcon()
        fake_main = types.SimpleNamespace(
            main=lambda: {
                "challenge_accounts": [],
                "login_errors": ["alice: bad password"],
                "quota_exhausted": False,
                "gemini_error": None,
            }
        )

        with patch.dict(sys.modules, {"main": fake_main}), patch("tray._mark_ran_today"):
            tray._run_upload(icon)

        titles = [t for (t, _m) in icon.notifications]
        self.assertIn("⚠ Login Failed", titles)

    def test_run_upload_success_path_notifies_complete(self):
        icon = _FakeIcon()
        fake_main = types.SimpleNamespace(
            main=lambda: {
                "challenge_accounts": [],
                "login_errors": [],
                "quota_exhausted": False,
                "gemini_error": None,
            }
        )

        with patch.dict(sys.modules, {"main": fake_main}), patch("tray._mark_ran_today"):
            tray._run_upload(icon)

        self.assertTrue(any("Upload complete" in msg for (_t, msg) in icon.notifications))

    def test_main_exits_when_mutex_already_exists(self):
        kernel32 = MagicMock()
        kernel32.CreateMutexW.return_value = 1
        kernel32.GetLastError.return_value = 183
        user32 = MagicMock()
        windll = types.SimpleNamespace(kernel32=kernel32, user32=user32)

        with patch("tray.ctypes.windll", windll), patch("tray.pystray.Icon") as icon_ctor:
            tray.main()

        icon_ctor.assert_not_called()
        user32.MessageBoxW.assert_called_once()


if __name__ == "__main__":
    unittest.main()
