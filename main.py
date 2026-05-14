#!/usr/bin/env python3
"""
Instagram Reel Auto-Uploader with Gemini AI caption & hashtag generation.

Each copy of this project targets a different Instagram account and uses
a different Gemini prompt — everything is driven from the .env file.
"""

import json
import logging
import os
import random
import sys
import time
from pathlib import Path

import google.generativeai as genai
from dotenv import load_dotenv
from instagrapi import Client
from instagrapi.exceptions import LoginRequired, TwoFactorRequired

load_dotenv()

# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

# ── Config (all from .env) ───────────────────────────────────────────────────
def _require(key: str) -> str:
    value = os.getenv(key)
    if not value:
        logger.error(f"Missing required env var: {key}")
        sys.exit(1)
    return value


INSTAGRAM_USERNAME: str = _require("INSTAGRAM_USERNAME")
INSTAGRAM_PASSWORD: str = _require("INSTAGRAM_PASSWORD")
GEMINI_API_KEY: str      = _require("GEMINI_API_KEY")
GEMINI_PROMPT: str       = _require("GEMINI_PROMPT")

REELS_FOLDER   = Path(os.getenv("REELS_FOLDER",   "./reels"))
UPLOADED_LOG   = Path(os.getenv("UPLOADED_LOG",   "./uploaded_files.txt"))
SESSION_FILE   = Path(os.getenv("SESSION_FILE",   "./instagram_session.json"))
POST_DELAY     = int(os.getenv("POST_DELAY",      "120"))   # seconds between posts
MAX_HASHTAGS   = int(os.getenv("MAX_HASHTAGS",    "30"))    # Instagram allows max 30
DRY_RUN        = os.getenv("DRY_RUN", "false").lower() == "true"

VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".webm"}



# ── Uploaded-file tracking ────────────────────────────────────────────────────
def load_uploaded() -> set[str]:
    if UPLOADED_LOG.exists():
        return set(UPLOADED_LOG.read_text(encoding="utf-8").splitlines())
    return set()


def mark_uploaded(filename: str) -> None:
    with UPLOADED_LOG.open("a", encoding="utf-8") as fh:
        fh.write(filename + "\n")


# ── Instagram client ──────────────────────────────────────────────────────────
def get_instagram_client() -> Client:
    cl = Client()
    cl.delay_range = [2, 5]  # randomise request delay to reduce bot detection

    if SESSION_FILE.exists():
        try:
            cl.load_settings(SESSION_FILE)
            cl.login(INSTAGRAM_USERNAME, INSTAGRAM_PASSWORD)
            logger.info("Instagram: logged in via saved session.")
            return cl
        except (LoginRequired, Exception) as exc:
            logger.warning(f"Saved session invalid ({exc}), re-authenticating…")

    try:
        cl.login(INSTAGRAM_USERNAME, INSTAGRAM_PASSWORD)
    except TwoFactorRequired:
        code = input("2FA code: ").strip()
        cl.two_factor_login(code)

    cl.dump_settings(SESSION_FILE)
    logger.info("Instagram: fresh login successful; session saved.")
    return cl


# ── Gemini caption & hashtag generation (text-only query) ────────────────────
def generate_caption_and_tags() -> tuple[str, list[str]]:
    genai.configure(api_key=GEMINI_API_KEY)
    model = genai.GenerativeModel("gemini-1.5-flash")

    full_prompt = (
        f"{GEMINI_PROMPT}\n\n"
        "Respond ONLY with valid JSON — no markdown, no extra text — in this exact format:\n"
        '{"description": "...", "hashtags": ["#tag1", "#tag2", ...]}'
    )

    logger.info("Gemini: generating caption and hashtags…")
    response = model.generate_content(full_prompt)

    # Strip possible markdown code fences
    raw = response.text.strip()
    if raw.startswith("```"):
        parts = raw.split("```")
        raw = parts[1] if len(parts) > 1 else parts[0]
        if raw.startswith("json"):
            raw = raw[4:]
    raw = raw.strip()

    data: dict = json.loads(raw)
    description: str    = data.get("description", "").strip()
    hashtags: list[str] = data.get("hashtags", [])[:MAX_HASHTAGS]

    return description, hashtags


# ── Instagram reel upload ─────────────────────────────────────────────────────
def upload_reel(cl: Client, video_path: Path, caption: str) -> None:
    if DRY_RUN:
        logger.info(f"[DRY RUN] Would upload: {video_path.name}")
        logger.info(f"[DRY RUN] Caption:\n{caption}")
        return

    logger.info(f"Instagram: uploading reel '{video_path.name}'…")
    cl.clip_upload(
        path=video_path,
        caption=caption,
    )
    logger.info(f"Instagram: '{video_path.name}' posted successfully.")


# ── Main ──────────────────────────────────────────────────────────────────────
def main() -> None:
    if DRY_RUN:
        logger.info("DRY RUN mode enabled — nothing will actually be posted.")

    REELS_FOLDER.mkdir(parents=True, exist_ok=True)

    uploaded = load_uploaded()

    pending = [
        f
        for f in REELS_FOLDER.iterdir()
        if f.is_file()
        and f.suffix.lower() in VIDEO_EXTENSIONS
        and f.name not in uploaded
    ]
    random.shuffle(pending)

    if not pending:
        logger.info("No new videos found in '%s'. Exiting.", REELS_FOLDER)
        return

    logger.info("Found %d video(s) to upload.", len(pending))

    cl = get_instagram_client() if not DRY_RUN else None

    for idx, video in enumerate(pending):
        logger.info("── Processing %s (%d/%d) ──", video.name, idx + 1, len(pending))
        try:
            description, hashtags = generate_caption_and_tags()

            tag_block = " ".join(hashtags)
            caption   = f"{description}\n\n{tag_block}".strip()

            logger.info("Caption preview:\n%s\n", caption)

            upload_reel(cl, video, caption)
            mark_uploaded(video.name)

            # Delete the local file after a successful upload
            if not DRY_RUN:
                video.unlink(missing_ok=True)
                logger.info("Deleted local file: %s", video.name)

        except Exception as exc:
            logger.error("Failed to process '%s': %s", video.name, exc)
            continue

        if idx < len(pending) - 1:
            logger.info("Waiting %d s before next upload…", POST_DELAY)
            time.sleep(POST_DELAY)

    logger.info("All done.")


if __name__ == "__main__":
    main()
