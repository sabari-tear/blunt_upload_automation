# Instagram Reel Auto Uploader

Windows-first Instagram Reel uploader with:
- Multi-account uploads from accounts.json
- AI caption generation through Gemini
- Daily scheduling via system tray app
- Internet-aware pause/resume behavior
- Login challenge and bad-password handling
- Mock-based test coverage for critical behaviors

## Project Structure

- main.py: core upload pipeline (accounts, login, captions, uploads)
- tray.py: tray app, scheduler, connectivity monitor, single-instance enforcement
- accounts.json: account list and per-account upload settings
- .env: runtime configuration
- tests/: mock-based unit tests for upload/login/tray behaviors

## Requirements

- Windows
- Python 3.10+
- A Gemini API key
- Instagram accounts configured in accounts.json

Install dependencies:

```powershell
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Configuration

### 1) .env

Use .env.example as a template.

Key values:
- UPLOAD_TIME=10:00
- GEMINI_API_KEY=your_key
- GEMINI_MODEL=gemini-2.0-flash-lite
- POST_DELAY=120
- ACCOUNT_DELAY=60
- DRY_RUN=false

### 2) accounts.json

Example entry:

```json
[
  {
    "username": "your_username",
    "password": "your_password",
    "folder": "reels/luxury",
    "prompt": "luxury lifestyle",
    "uploads_per_run": 2
  }
]
```

Notes:
- folder must exist and contain video files
- uploads_per_run limits per-account uploads in each run

## Run

Run tray mode (recommended):

```powershell
.\venv\Scripts\python.exe tray.py
```

What happens:
- Tray icon starts and schedules daily run at UPLOAD_TIME
- If today’s time already passed and no successful run is recorded, a catch-up run starts
- If internet is down, upload waits and resumes automatically when online

Run core script directly:

```powershell
.\venv\Scripts\python.exe main.py
```

## Windows Startup

Use Startup folder with pythonw.exe (no console window):

1. Press Win + R and run shell:startup
2. Create a shortcut with:
   - Target:
     C:\Practice\projects\blunt_upload_insta_bot\venv\Scripts\pythonw.exe C:\Practice\projects\blunt_upload_insta_bot\tray.py
   - Start in:
     C:\Practice\projects\blunt_upload_insta_bot

Alternative: Task Scheduler
- Trigger: At log on
- Program: pythonw.exe from venv
- Arguments: path to tray.py
- Start in: project folder
- Use "Run only when user is logged on" for tray visibility

## Behavior Summary

- Unsupported/corrupt video errors are moved to incompatible/<username>/
- Transient upload failures are left in the original folder for retry in the next run
- Bad password/login failures are reported and only that account is skipped
- Challenge-required accounts are reported for manual phone verification
- Single-instance tray enforcement prevents duplicate tray processes
- .last_run_date handling is resilient to missing/corrupt files

## Testing

Run all tests:

```powershell
.\venv\Scripts\python.exe -m unittest discover -s tests -v
```

Current mock test coverage includes:
- Login challenge handling
- Bad-password/login error reporting
- Upload success and count increment
- Retry logic
- Format-vs-transient error handling
- Tray result notifications
- Single-instance mutex behavior
- .last_run_date robustness

## Troubleshooting

- No uploads happening:
  - Check tray notifications and tray.log
  - Verify internet connectivity
  - Confirm UPLOAD_TIME and system clock
- Gemini errors:
  - Verify GEMINI_API_KEY and model access
- Login failures:
  - Re-check account credentials
  - If challenge required, verify from Instagram app first
