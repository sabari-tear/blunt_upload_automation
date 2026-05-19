import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import main
from instagrapi.exceptions import ChallengeRequired, LoginRequired


class MainMockBehaviorTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.reels_dir = self.root / "reels"
        self.reels_dir.mkdir(parents=True, exist_ok=True)

        self.orig_uploaded = main.UPLOADED_DIR
        self.orig_session = main.SESSION_DIR
        self.orig_dry = main.DRY_RUN
        self.orig_key = main.GEMINI_API_KEY
        self.orig_stop = main._stop

        main.UPLOADED_DIR = self.root / "uploaded"
        main.SESSION_DIR = self.root / "sessions"
        main.DRY_RUN = False
        main.GEMINI_API_KEY = "test-key"
        main._stop = threading.Event()

    def tearDown(self):
        main.UPLOADED_DIR = self.orig_uploaded
        main.SESSION_DIR = self.orig_session
        main.DRY_RUN = self.orig_dry
        main.GEMINI_API_KEY = self.orig_key
        main._stop = self.orig_stop
        self.tmpdir.cleanup()

    def _account(self, username="alice", password="pw"):
        return {
            "username": username,
            "password": password,
            "folder": str(self.reels_dir),
            "prompt": "luxury lifestyle",
            "uploads_per_run": 1,
        }

    def test_process_account_login_challenge_records_account(self):
        (self.reels_dir / "v1.mp4").write_bytes(b"x")
        challenge_accounts = []
        login_errors = []

        with patch("main.genai.Client", return_value=object()), patch(
            "main.get_client", side_effect=main.InstagramChallengeError("challenge")
        ):
            main.process_account(self._account(), challenge_accounts, login_errors)

        self.assertEqual(challenge_accounts, ["alice"])
        self.assertEqual(login_errors, [])

    def test_process_account_bad_password_adds_login_error_and_skips(self):
        (self.reels_dir / "v1.mp4").write_bytes(b"x")
        challenge_accounts = []
        login_errors = []

        with patch("main.genai.Client", return_value=object()), patch(
            "main.get_client", side_effect=RuntimeError("bad password")
        ):
            main.process_account(self._account(), challenge_accounts, login_errors)

        self.assertEqual(challenge_accounts, [])
        self.assertEqual(len(login_errors), 1)
        self.assertIn("alice: bad password", login_errors[0])

    def test_process_account_success_upload_increments_and_deletes_video(self):
        video = self.reels_dir / "v1.mp4"
        video.write_bytes(b"x")

        with patch("main.genai.Client", return_value=object()), patch(
            "main.get_client", return_value=object()
        ), patch("main.generate_caption_and_tags", return_value="caption"), patch(
            "main.upload_reel", return_value=None
        ):
            main.process_account(self._account(), [], [])

        self.assertFalse(video.exists())
        count_file = main.UPLOADED_DIR / "alice.txt"
        self.assertTrue(count_file.exists())
        self.assertEqual(count_file.read_text(encoding="utf-8").strip(), "1")

    def test_process_account_format_error_moves_to_incompatible(self):
        video = self.reels_dir / "v1.mp4"
        video.write_bytes(b"x")

        with patch("main.genai.Client", return_value=object()), patch(
            "main.get_client", return_value=object()
        ), patch("main.generate_caption_and_tags", return_value="caption"), patch(
            "main.upload_reel", side_effect=RuntimeError("unsupported codec")
        ), patch("main._is_format_error", return_value=True), patch("main.shutil.move") as move_mock:
            main.process_account(self._account(), [], [])

        self.assertTrue(move_mock.called)

    def test_process_account_transient_error_keeps_file_for_retry(self):
        video = self.reels_dir / "v1.mp4"
        video.write_bytes(b"x")

        with patch("main.genai.Client", return_value=object()), patch(
            "main.get_client", return_value=object()
        ), patch("main.generate_caption_and_tags", return_value="caption"), patch(
            "main.upload_reel", side_effect=RuntimeError("connection reset")
        ), patch("main._is_format_error", return_value=False), patch("main.shutil.move") as move_mock:
            main.process_account(self._account(), [], [])

        self.assertFalse(move_mock.called)
        self.assertTrue(video.exists())

    def test_upload_reel_retries_then_succeeds(self):
        cl = MagicMock()
        cl.clip_upload.side_effect = [RuntimeError("network"), None]
        video = self.reels_dir / "v1.mp4"
        video.write_bytes(b"x")

        with patch.object(main._stop, "wait", return_value=False) as wait_mock:
            main.upload_reel(cl, "alice", video, "caption")

        self.assertEqual(cl.clip_upload.call_count, 2)
        wait_mock.assert_called_once_with(timeout=30)

    def test_get_client_challenge_raises_instagram_challenge_error(self):
        mock_client = MagicMock()
        mock_client.login.side_effect = ChallengeRequired("challenge")

        with patch("main.Client", return_value=mock_client):
            with self.assertRaises(main.InstagramChallengeError):
                main.get_client("alice", "pw")

    def test_get_client_reauths_when_saved_session_invalid(self):
        main.SESSION_DIR.mkdir(parents=True, exist_ok=True)
        session_file = main.SESSION_DIR / "alice.json"
        session_file.write_text("{}", encoding="utf-8")

        mock_client = MagicMock()
        mock_client.login.side_effect = [LoginRequired("expired"), None]

        with patch("main.Client", return_value=mock_client):
            cl = main.get_client("alice", "pw")

        self.assertIs(cl, mock_client)
        mock_client.load_settings.assert_called_once_with(session_file)
        self.assertGreaterEqual(mock_client.login.call_count, 2)
        mock_client.dump_settings.assert_called_once_with(session_file)

    def test_main_flags_quota_and_gemini_auth_errors(self):
        account = self._account()

        with patch("main.load_accounts", return_value=[account]), patch(
            "main.process_account", side_effect=main.GeminiQuotaError("quota")
        ), patch("main._mark_ran_today", return_value=None):
            result = main.main()
        self.assertTrue(result["quota_exhausted"])
        self.assertIsNone(result["gemini_error"])

        with patch("main.load_accounts", return_value=[account]), patch(
            "main.process_account", side_effect=main.GeminiAuthError("bad key")
        ), patch("main._mark_ran_today", return_value=None):
            result = main.main()
        self.assertFalse(result["quota_exhausted"])
        self.assertEqual(result["gemini_error"], "bad key")


if __name__ == "__main__":
    unittest.main()
