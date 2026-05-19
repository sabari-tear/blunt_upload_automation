#!/usr/bin/env python3
"""
Instagram Reel Auto-Uploader — multi-account, driven by accounts.json.

accounts.json holds one entry per account: credentials, reels folder,
caption, hashtags, and how many videos to upload per run.
"""

import datetime
import json
import logging
import os
import random
import re
import shutil
import sys
import threading
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from instagrapi import Client
from instagrapi.exceptions import ChallengeRequired, LoginRequired, TwoFactorRequired

load_dotenv()

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

# ── Global settings (from .env) ───────────────────────────────────────────────
POST_DELAY    = int(os.getenv("POST_DELAY",    "120"))  # seconds between posts within an account
ACCOUNT_DELAY = int(os.getenv("ACCOUNT_DELAY",  "60"))   # seconds between switching accounts
DRY_RUN       = os.getenv("DRY_RUN", "false").lower() == "true"
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL  = os.getenv("GEMINI_MODEL",   "gemini-2.0-flash-lite")
MAX_HASHTAGS  = int(os.getenv("MAX_HASHTAGS", "25"))
ACCOUNTS_FILE = Path(os.getenv("ACCOUNTS_FILE", "./accounts.json"))
SESSION_DIR   = Path(os.getenv("SESSION_DIR",   "./sessions"))
UPLOADED_DIR  = Path(os.getenv("UPLOADED_DIR",  "./uploaded"))

VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".webm"}

_stop          = threading.Event()   # set by tray.py on exit to interrupt sleeps
_LAST_RUN_FILE = Path(__file__).parent / ".last_run_date"


# ── Gemini: generate caption & hashtags from a text prompt ────────────────
class GeminiQuotaError(RuntimeError):
    """Raised when the Gemini daily quota is exhausted."""


class InstagramChallengeError(RuntimeError):
    """Raised when Instagram requires manual challenge verification for an account."""


class GeminiAuthError(RuntimeError):
    """Raised when the Gemini API key is invalid or unauthorized."""


_FORMAT_ERROR_KEYWORDS = frozenset({
    "invalid video", "video not valid", "video_not_valid", "unsupported",
    "aspect ratio", "invalid duration", "codec", "corrupt",
    "ffmpeg", "media type", "file size", "too large", "too small",
})


def _is_format_error(exc: Exception) -> bool:
    """True when the exception indicates an unsupported video format, not a transient error."""
    return any(kw in str(exc).lower() for kw in _FORMAT_ERROR_KEYWORDS)


def generate_caption_and_tags(niche: str, client: genai.Client) -> str:
    full_prompt = (
        f"You are an expert Instagram content creator specialising in {niche} content.\n"
        f"Write an engaging Instagram Reels caption (2-3 sentences) tailored for {niche} audiences "
        f"that maximises reach, saves, and follows.\n"
        f"Then provide exactly {MAX_HASHTAGS} highly relevant hashtags for the {niche} niche.\n\n"
        "Respond ONLY with valid JSON \u2014 no markdown, no extra text \u2014 in this exact format:\n"
        '{"description": "...", "hashtags": ["#tag1", "#tag2", ...]}'
    )

    last_exc = None
    for attempt in range(1, 6):
        try:
            response = client.models.generate_content(
                model=GEMINI_MODEL, contents=full_prompt
            )
            break
        except Exception as exc:
            last_exc = exc
            exc_str = str(exc)
            if "PerDay" in exc_str or "quota" in exc_str.lower():
                raise GeminiQuotaError(
                    f"Gemini daily quota exhausted for model '{GEMINI_MODEL}'. "
                    "Re-run tomorrow or switch GEMINI_MODEL in .env."
                ) from exc
            if ("API_KEY_INVALID" in exc_str or "UNAUTHENTICATED" in exc_str
                    or "invalid api key" in exc_str.lower()):
                raise GeminiAuthError(
                    f"Gemini API key is invalid or not authorized: {exc}"
                ) from exc
            m = re.search(r"retryDelay.*?(\d+)s", exc_str)
            wait = int(m.group(1)) + 2 if m else 15 * attempt
            logger.warning("Gemini attempt %d failed. Retrying in %d s…", attempt, wait)
            _stop.wait(timeout=wait)
    else:
        raise RuntimeError(f"Gemini failed after 5 attempts: {last_exc}") from last_exc

    raw = (response.text or "").strip()
    if not raw:
        raise RuntimeError("Gemini returned an empty response.")
    if raw.startswith("```"):
        parts = raw.split("```")
        raw = parts[1] if len(parts) > 1 else parts[0]
        if raw.startswith("json"):
            raw = raw[4:]
    raw = raw.strip()

    try:
        data: dict = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Gemini returned non-JSON: {raw[:200]!r}") from exc
    description: str    = data.get("description", "").strip()
    hashtags: list[str] = data.get("hashtags", [])[:MAX_HASHTAGS]
    caption = "\n\n".join(p for p in [description, " ".join(hashtags)] if p)
    return caption[:2200]


# ── Accounts loader ───────────────────────────────────────────────────────────
def load_accounts() -> list[dict]:
    if not ACCOUNTS_FILE.exists():
        logger.error("accounts.json not found at '%s'", ACCOUNTS_FILE)
        sys.exit(1)
    with ACCOUNTS_FILE.open(encoding="utf-8") as fh:
        try:
            accounts = json.load(fh)
        except json.JSONDecodeError as exc:
            logger.error("accounts.json contains invalid JSON: %s", exc)
            sys.exit(1)
    if not isinstance(accounts, list) or not accounts:
        logger.error("accounts.json must be a non-empty JSON array.")
        sys.exit(1)
    return accounts


# ── Per-account upload count tracking ───────────────────────────────────────
def load_upload_count(username: str) -> int:
    log = UPLOADED_DIR / f"{username}.txt"
    if log.exists():
        try:
            return int(log.read_text(encoding="utf-8").strip())
        except ValueError:
            return 0
    return 0


def increment_upload_count(username: str) -> int:
    UPLOADED_DIR.mkdir(parents=True, exist_ok=True)
    log = UPLOADED_DIR / f"{username}.txt"
    new_count = load_upload_count(username) + 1
    log.write_text(str(new_count), encoding="utf-8")
    return new_count


def _mark_ran_today() -> None:
    """Record today's date so tray.py skips catch-up if main.py was run directly."""
    try:
        _LAST_RUN_FILE.write_text(datetime.date.today().isoformat(), encoding="utf-8")
    except OSError:
        pass


# ── Instagram client ──────────────────────────────────────────────────────────
def get_client(username: str, password: str) -> Client:
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    session_file = SESSION_DIR / f"{username}.json"

    cl = Client()
    cl.delay_range = [2, 5]

    if session_file.exists():
        try:
            cl.load_settings(session_file)
            cl.login(username, password)
            logger.info("[%s] Logged in via saved session.", username)
            return cl
        except (LoginRequired, Exception) as exc:
            logger.warning("[%s] Saved session invalid (%s), re-authenticating…", username, exc)
            session_file.unlink(missing_ok=True)  # delete stale session

    try:
        cl.login(username, password)
    except TwoFactorRequired:
        raise RuntimeError(
            f"[{username}] Two-factor authentication required. "
            "Disable 2FA on this account or log in manually once to create a saved session."
        )
    except ChallengeRequired:
        raise InstagramChallengeError(
            f"[{username}] Instagram requires a challenge (suspicious login). "
            "Open Instagram on your phone, verify the login, then re-run."
        )

    cl.dump_settings(session_file)
    logger.info("[%s] Fresh login successful; session saved.", username)
    return cl


# ── Upload ────────────────────────────────────────────────────────────────────
def upload_reel(cl: Client, username: str, video_path: Path, caption: str) -> None:
    if DRY_RUN:
        logger.info("[DRY RUN][%s] Would upload: %s", username, video_path.name)
        logger.info("[DRY RUN] Caption:\n%s", caption)
        return

    logger.info("[%s] Uploading reel '%s'…", username, video_path.name)
    for attempt in range(1, 4):  # up to 3 attempts
        try:
            cl.clip_upload(path=video_path, caption=caption)
            logger.info("[%s] '%s' posted successfully.", username, video_path.name)
            return
        except Exception as exc:
            if attempt == 3:
                raise
            wait = 30 * attempt
            logger.warning("[%s] Upload attempt %d failed (%s). Retrying in %d s…", username, attempt, exc, wait)
            _stop.wait(timeout=wait)


# ── Process one account ───────────────────────────────────────────────────────
def process_account(account: dict, challenge_accounts: list, login_errors: list) -> None:
    username        = account.get("username", "").strip()
    password        = account.get("password", "").strip()
    folder          = Path(account.get("folder", "")).expanduser()
    prompt          = account.get("prompt", "").strip()
    uploads_per_run = int(account.get("uploads_per_run", 2))

    if not username or not password:
        logger.error("Skipping account with missing username/password: %s", account)
        return
    if not prompt:
        logger.error("[%s] 'prompt' (niche description) is missing in accounts.json.", username)
        return
    if not folder.is_dir():
        logger.error("[%s] Reels folder not found: '%s'", username, folder)
        return

    logger.info("[%s] Folder '%s' ready. Scanning for videos…", username, folder)

    pending = [
        f for f in folder.iterdir()
        if f.is_file()
        and f.suffix.lower() in VIDEO_EXTENSIONS
    ]
    random.shuffle(pending)
    pending = pending[:uploads_per_run]

    if not pending:
        logger.info("[%s] No new videos in '%s'. Skipping.", username, folder)
        return

    logger.info("[%s] Found %d video(s) to upload from '%s'.", username, len(pending), folder)

    if not GEMINI_API_KEY:
        logger.error("[%s] GEMINI_API_KEY is not set \u2014 skipping account.", username)
        return
    gemini_client = genai.Client(api_key=GEMINI_API_KEY)

    try:
        cl = get_client(username, password) if not DRY_RUN else None
    except InstagramChallengeError as exc:
        logger.warning(str(exc))
        challenge_accounts.append(username)
        return
    except Exception as exc:
        logger.error("[%s] Login failed: %s", username, exc)
        login_errors.append(f"{username}: {exc}")
        return

    for idx, video in enumerate(pending):
        logger.info("[%s] ── Processing %s (%d/%d) ──", username, video.name, idx + 1, len(pending))
        try:
            # Fresh unique caption per video
            logger.info("[%s] Generating caption for '%s'…", username, video.name)
            caption = generate_caption_and_tags(prompt, gemini_client)
            upload_reel(cl, username, video, caption)
            count = increment_upload_count(username)
            logger.info("[%s] Total uploaded so far: %d", username, count)

            if not DRY_RUN:
                video.unlink(missing_ok=True)
                logger.info("[%s] Deleted local file: %s", username, video.name)

        except GeminiQuotaError:
            raise  # propagate — stops the entire run
        except GeminiAuthError:
            raise  # propagate — invalid key, pointless to retry other videos
        except LoginRequired:
            logger.warning("[%s] Session expired mid-run \u2014 deleting session, will re-auth next run.", username)
            (SESSION_DIR / f"{username}.json").unlink(missing_ok=True)
            return  # skip remaining videos; fresh session created on next run
        except Exception as exc:
            logger.error("[%s] Failed to upload '%s': %s", username, video.name, exc)
            if _is_format_error(exc):
                bad_dir = Path(__file__).parent / "incompatible" / username
                bad_dir.mkdir(parents=True, exist_ok=True)
                try:
                    shutil.move(str(video), str(bad_dir / video.name))
                    logger.info("[%s] Moved '%s' to incompatible/%s/ (format error)", username, video.name, username)
                except Exception as move_exc:
                    logger.warning("[%s] Could not move '%s': %s", username, video.name, move_exc)
            else:
                logger.info("[%s] Transient error \u2014 '%s' left in place, will retry next run.", username, video.name)
            continue

        if idx < len(pending) - 1:
            logger.info("[%s] Waiting %d s before next upload…", username, POST_DELAY)
            if _stop.wait(timeout=POST_DELAY):
                logger.info("[%s] Stop requested \u2014 aborting remaining uploads.", username)
                return


# ── Main ──────────────────────────────────────────────────────────────────────
def main() -> dict:
    """
    Returns:
        challenge_accounts (list[str]): accounts needing manual Instagram verification
        login_errors       (list[str]): accounts that failed to log in
        quota_exhausted    (bool):      True if Gemini daily quota was hit
        gemini_error       (str|None):  non-quota Gemini API error, or None
    """
    if DRY_RUN:
        logger.info("DRY RUN mode enabled — nothing will actually be posted.")

    accounts = load_accounts()
    logger.info("Loaded %d account(s) from %s.", len(accounts), ACCOUNTS_FILE)

    challenge_accounts: list = []
    login_errors: list = []
    quota_exhausted = False
    gemini_error = None

    try:
        for idx, account in enumerate(accounts):
            logger.info("\u2550\u2550 Account: %s \u2550\u2550", account.get("username", "?"))
            process_account(account, challenge_accounts, login_errors)
            if idx < len(accounts) - 1:
                logger.info("Waiting %d s before next account…", ACCOUNT_DELAY)
                if _stop.wait(timeout=ACCOUNT_DELAY):
                    logger.info("Stop requested \u2014 aborting remaining accounts.")
                    break
    except GeminiQuotaError as exc:
        logger.error("Gemini quota exhausted: %s", exc)
        logger.error("Already-uploaded videos are saved. Run will resume tomorrow.")
        quota_exhausted = True
    except GeminiAuthError as exc:
        logger.error("Gemini API auth error — check your GEMINI_API_KEY: %s", exc)
        gemini_error = str(exc)

    if not quota_exhausted and not gemini_error:
        logger.info("All accounts processed.")

    _mark_ran_today()

    return {
        "challenge_accounts": challenge_accounts,
        "login_errors": login_errors,
        "quota_exhausted": quota_exhausted,
        "gemini_error": gemini_error,
    }


if __name__ == "__main__":
    main()

