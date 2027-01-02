# Book Cricket 24/7 Runner

A FastAPI + Playwright web dashboard for automating Book Cricket game sessions (`https://bookcricket.guessme.co/`) with live log streaming, optional time-window scheduling, and support for both **Rainproxy Gateway** and **Free ProxyScrape API** modes.

## Features

- **Web Dashboard UI:** Tailwind CSS control panel with a white/light default theme, Light/Dark mode toggle, live 2-second log polling, and real-time game counters.
- **Dual Proxy Modes:**
  - **Rainproxy Gateway (Default):** Authenticated HTTP proxy support with optional sticky sessions.
  - **Free ProxyScrape API:** Automatically fetches and verifies free HTTPS proxies for testing.
- **Flexible Game Limits:**
  - Set **Target Games** to a specific number, or `0` to run continuously until the scheduled **End Time**.
  - Set **Max Balls** to a cap, or `0` to play each game until **Out**.
- **Built-in Scheduler:** Optional **Start Time** and **End Time** (`HH:MM` 24-hour format, supports overnight windows such as `22:00` to `06:00`).
- **Clean Exit Logic:** Detects end-of-game states in both English and Tamil (`தமிழ்`) and avoids clicking Share, Download, or Play Again buttons.

## Project Structure

```text
.
├── README.md
├── requirements.txt
└── src/
    └── new_folder/
        └── app.py
```

## Linux Setup and Run

```bash
# 1. Install uv on Linux (one-time setup; reload shell after)
curl -LsSf https://astral.sh/uv/install.sh | sh
source $HOME/.local/bin/env

# 2. Install Python dependencies from requirements.txt
uv pip install -r requirements.txt

# 3. Install Playwright Chromium + required Linux system libraries
uv run playwright install chromium
uv run playwright install-deps chromium

# 4. Run the dashboard server (accessible externally on port 8000)
uv run uvicorn app:app --app-dir src/new_folder --host 127.0.0.1 --port 8000
```
