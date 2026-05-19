#!/usr/bin/env python3
"""
System tray wrapper for the Instagram Reel Auto-Uploader.
Run this file to keep the bot alive in the background.
It uploads automatically every day at UPLOAD_TIME (set in .env).
"""

import ctypes
import datetime
import logging
import logging.handlers
import os
import socket
import sys
import threading
from pathlib import Path

import schedule
import pystray
from dotenv import load_dotenv
from PIL import Image, ImageDraw

load_dotenv()

UPLOAD_TIME = os.getenv("UPLOAD_TIME", "10:00")  # 24-hour HH:MM

# ── Logging (also writes to tray.log beside this file) ───────────────────────
LOG_FILE = Path(__file__).parent / "tray.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.handlers.RotatingFileHandler(
            LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8"
        ),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("tray")

# ── Shared state ──────────────────────────────────────────────────────────────
_lock            = threading.Lock()
_stop_event      = threading.Event()
_internet_event  = threading.Event()   # set = online, cleared = offline
_status          = {"running": False, "last_run": "Never", "next_run": "—", "online": True}
_LAST_RUN_FILE   = Path(__file__).parent / ".last_run_date"


def _already_ran_today() -> bool:
    try:
        return _LAST_RUN_FILE.read_text(encoding="utf-8").strip() == datetime.date.today().isoformat()
    except (OSError, UnicodeDecodeError):
        return False


def _mark_ran_today() -> None:
    try:
        tmp = _LAST_RUN_FILE.with_suffix(".tmp")
        tmp.write_text(datetime.date.today().isoformat(), encoding="utf-8")
        tmp.replace(_LAST_RUN_FILE)
    except OSError:
        pass

# ── Internet connectivity ─────────────────────────────────────────────────────
def _is_connected() -> bool:
    """Single lightweight socket probe — no data sent, just a TCP handshake."""
    try:
        socket.create_connection(("8.8.8.8", 53), timeout=4)
        return True
    except OSError:
        return False


def _internet_monitor(icon: pystray.Icon) -> None:
    """
    Dedicated thread: probes connectivity every 10 s.
    Sets/clears _internet_event so the upload thread never polls on its own.
    Does nothing else — completely passive when idle.
    """
    # Set initial state without notifying
    if _is_connected():
        _internet_event.set()
        _status["online"] = True
    else:
        _internet_event.clear()
        _status["online"] = False
        logger.warning("Started offline — waiting for internet before uploading.")

    while not _stop_event.is_set():
        _stop_event.wait(timeout=10)   # sleep 10 s; wakes immediately on app exit
        if _stop_event.is_set():
            break

        online = _is_connected()
        if online and not _status["online"]:
            # Just came back online
            _status["online"] = True
            _internet_event.set()
            logger.info("Internet restored.")
            _notify(icon, "Instagram Bot", "Internet restored — uploads will resume.")
            icon.update_menu()
        elif not online and _status["online"]:
            # Just went offline
            _status["online"] = False
            _internet_event.clear()
            logger.warning("Internet lost — uploads paused.")
            _notify(icon, "Instagram Bot", "No internet — uploads paused automatically.")
            icon.update_menu()

# ── Tray icon image ───────────────────────────────────────────────────────────
def _make_icon() -> Image.Image:
    size = 64
    img  = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    # Instagram-style pink circle background
    draw.ellipse([0, 0, size - 1, size - 1], fill=(193, 53, 132, 255))
    # Upload arrow — triangle
    draw.polygon([(32, 10), (15, 30), (49, 30)], fill="white")
    # Upload arrow — stem
    draw.rectangle([24, 28, 40, 44], fill="white")
    # Base bar
    draw.rectangle([14, 48, 50, 53], fill="white")
    return img


# ── Upload job ────────────────────────────────────────────────────────────────
def _run_upload(icon: pystray.Icon) -> None:
    if not _lock.acquire(blocking=False):
        logger.info("Upload already in progress \u2014 skipping.")
        return

    try:
        _status["running"] = True
        icon.update_menu()

        # Block here (zero CPU) until internet monitor signals we're online
        if not _internet_event.is_set():
            logger.info("No internet — upload queued until connection is restored.")
            _status["last_run"] = "Waiting for internet…"
            icon.update_menu()
            while not _internet_event.wait(timeout=5):
                if _stop_event.is_set():
                    _status["running"] = False
                    icon.update_menu()
                    return

        _status["last_run"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        _notify(icon, "Instagram Bot", "Upload run started…")
        icon.update_menu()
        logger.info("Upload run starting…")

        try:
            # Import main here so it always reads the latest .env / accounts.json
            import main as _main
            result = _main.main()
            _mark_ran_today()
            logger.info("Upload run finished.")

            if result.get("challenge_accounts"):
                accts = ", ".join(result["challenge_accounts"])
                _notify(icon, "⚠ Action Required",
                        f"Open Instagram on your phone and verify login for: {accts}")
                logger.warning("Challenge verification needed for: %s", accts)
            if result.get("login_errors"):
                for err in result["login_errors"]:
                    _notify(icon, "\u26a0 Login Failed", err[:120])
                logger.error("Login failures: %s", result["login_errors"])
            if result.get("gemini_error"):
                _notify(icon, "⚠ Gemini API Error", result["gemini_error"][:120])
                logger.error("Gemini API error: %s", result["gemini_error"])

            if result.get("quota_exhausted"):
                _notify(icon, "Instagram Bot ⚠",
                        "Gemini daily quota exhausted — uploads paused today. Will resume tomorrow.")
            elif not result.get("gemini_error") and not result.get("challenge_accounts") and not result.get("login_errors"):
                _notify(icon, "Instagram Bot", f"Upload complete ✓  ({_status['last_run']})")
        except Exception as exc:
            _notify(icon, "Instagram Bot ✕", f"Upload failed: {exc}")
            logger.exception("Upload run raised an unexpected error.")
        finally:
            _status["running"] = False
            icon.update_menu()
    finally:
        _lock.release()


def _notify(icon: pystray.Icon, title: str, message: str) -> None:
    try:
        icon.notify(message, title)
    except Exception:
        pass  # notifications not supported on all platforms


# ── Scheduler thread ──────────────────────────────────────────────────────────
def _scheduler(icon: pystray.Icon) -> None:
    def _daily_job():
        if _already_ran_today():
            logger.info("Already ran today — skipping scheduled trigger.")
            return
        threading.Thread(target=_run_upload, args=(icon,), daemon=True).start()

    schedule.every().day.at(UPLOAD_TIME).do(_daily_job)
    logger.info("Scheduler started — daily upload at %s.", UPLOAD_TIME)

    # Catch-up: if today's scheduled time has already passed and we haven't run yet, run now
    h, m = map(int, UPLOAD_TIME.split(":"))
    scheduled_today = datetime.datetime.combine(datetime.date.today(), datetime.time(h, m))
    if datetime.datetime.now() >= scheduled_today and not _already_ran_today():
        logger.info("Missed today's scheduled run — starting catch-up run now.")
        threading.Thread(target=_run_upload, args=(icon,), daemon=True).start()

    while not _stop_event.is_set():
        schedule.run_pending()
        nxt = schedule.next_run()
        if nxt:
            label = "tomorrow" if nxt.date() > datetime.date.today() else "today"
            _status["next_run"] = f"{nxt.strftime('%H:%M')} {label}"
        icon.update_menu()
        _stop_event.wait(timeout=30)   # lightweight sleep; exits immediately on stop


# ── Tray menu ─────────────────────────────────────────────────────────────────
def _build_menu() -> pystray.Menu:

    def status_label(item):
        if not _status["online"]:
            return "● No internet — uploads paused"
        if _status["running"]:
            return "● Uploading now…"
        return f"Last: {_status['last_run']}   Next: {_status['next_run']}"

    def on_run_now(icon, item):
        threading.Thread(target=_run_upload, args=(icon,), daemon=True).start()

    def on_exit(icon, item):
        if _lock.locked():
            _notify(icon, "Instagram Bot", "Finishing current upload before exiting…")
            logger.info("Exit requested — waiting for upload to finish…")
        _stop_event.set()        # Interrupt any in-progress sleep inside main.py immediately
        try:
            if 'main' in sys.modules:
                sys.modules['main']._stop.set()
        except Exception:
            pass

        def _wait_and_stop():
            _lock.acquire()   # blocks until upload thread releases it
            _lock.release()
            logger.info("Tray exited.")
            icon.stop()
        threading.Thread(target=_wait_and_stop, daemon=True).start()

    return pystray.Menu(
        pystray.MenuItem(status_label, None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Run Now", on_run_now),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Exit", on_exit),
    )


# ── Entry point ───────────────────────────────────────────────────────────────
def main() -> None:
    # Prevent multiple instances using a Windows named mutex
    _mutex = ctypes.windll.kernel32.CreateMutexW(None, True, "Local\\InstagramBotTray")
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        logger.error("Another instance of Instagram Bot is already running. Exiting.")
        ctypes.windll.user32.MessageBoxW(
            0, "Instagram Bot is already running in the system tray.", "Already Running", 0x30
        )
        return

    icon = pystray.Icon(
        name="InstaBot",
        icon=_make_icon(),
        title=f"Instagram Bot  |  daily @ {UPLOAD_TIME}",
        menu=_build_menu(),
    )

    # Start internet monitor and scheduler as lightweight daemon threads
    threading.Thread(target=_internet_monitor, args=(icon,), daemon=True, name="internet-monitor").start()
    threading.Thread(target=_scheduler,        args=(icon,), daemon=True, name="scheduler").start()

    logger.info("System tray running. Daily upload scheduled at %s.", UPLOAD_TIME)
    icon.run()  # blocks until Exit is clicked


if __name__ == "__main__":
    main()
