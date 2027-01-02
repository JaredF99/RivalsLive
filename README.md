# Rivals Live

A lightweight, **100% ad-free**, **hands-free** Windows desktop app for your second monitor that automatically detects whichever Marvel Rivals account UID is currently running on your PC, displays and auto-refreshes the live game lobby from [rivalsdata.com](https://rivalsdata.com) whenever you enter a new match, and computes Competitive draft ban recommendations.

## Download (Windows)

Grab the latest pre-built Windows release from the **[Releases page](https://github.com/JaredF99/RivalsLive/releases/latest)** — no Python installation required:

- **`Rivals Live-Setup-win64.exe`** *(Recommended — Windows Installer)* — Standard Windows installer with Start Menu & optional Desktop/auto-start shortcuts, clean upgrade-in-place, and Windows Installed Apps uninstaller. Installs per-user by default (no admin prompt required) with an optional all-users install mode, and stores settings (`config.json`) and `cache/` in `%LOCALAPPDATA%\Rivals Live` so they persist across upgrades.
- **`Rivals Live-win64.zip`** *(Portable folder)* — Unzip anywhere and run **`Rivals Live.exe`**. Uses a pre-unpacked folder layout for near-instant startup with zero temp extraction on launch, storing `config.json` and `cache/` beside `Rivals Live.exe`.
- **`Rivals Live.exe`** *(Portable single-file)* — Standalone single-file portable executable storing `config.json` and `cache/` beside the `.exe`.

## Features

- **Zero Ads & ~10× Lighter than Chromium:** Calls `https://api.rivalsdata.com` directly in Python (`tkinter` + `Pillow`), using ~25–45 MB RAM and near-0% idle CPU with tear-free dark-mode canvas rendering and a dark Windows titlebar. Never fetches ad scripts or analytics.
- **Automatic Multi-Account UID Detection:** Detects Marvel Rivals (`Marvel-Win64-Shipping.exe`) via native Win32 process snapshots and monitors `%LOCALAPPDATA%\Marvel\Saved\` (`chat.txt`, `Saved\Config\<UID>\`, `user_configs\<UID>\`) so switching accounts updates the tracked UID automatically with zero clicks.
- **Smart Competitive Ban & Counter-Pick Assistant:**
  - Evaluates teams with exact maximum-weight bipartite matching (Hungarian algorithm) to measure true enemy hero dropoff vs. ally substitution cost across sequential ban slots.
  - Combines All-Season Peak Rank, Competitive Winrate, Individual Hero Winrate & Play Rate (season + recent matches), Party Status, Win/Loss Streaks, Enhanced Team-Up synergies, and Head-to-Head comparisons.
  - Surfaces an alternative **Counter Picks** ban line for enemy counter-pick heroes threatening your teammates' strongest picks.
  - Includes a built-in **Sample UI** toggle to preview layouts and test custom settings anytime without a live match.
- **Rate-Limit-Friendly, Hands-Free Refresh:**
  - Stays completely idle (0 API calls) when Marvel Rivals isn't running — never re-enriches ended or stale matches.
  - Adaptive polling backs off in lobby (`18s` → `30s` → `45s` AFK / `45s–60s` offline), polls `12s` in queue (catching matches inside the 20s load window), and uses a light `60s`/`45s` in-game heartbeat.
  - Persistent disk-backed smart cache (`cache/api_cache.json`) for 24h all-season peak ranks, game-count-fingerprinted recent matches (up to 60m unchanged), and active `/live` match payloads, plus keep-alive HTTPS pooling and a shared global rate-limit/Turnstile governor honoring `Retry-After`.
  - Automatically retries with progressive backoff while a match is loading and auto-refreshes once hidden/streamer-mode names reveal after match start.
- **100% Local Bundled Hero & Rank Icons:** Normal and Lord hero portraits (`assets/heroes/normal/`, `assets/heroes/lord/`) plus rank emblems (`assets/ranks/`) load completely locally with **0 network requests** to `rivalsdata.com` (automatically showing Lord portraits at Lv 20+ proficiency).
- **Second-Monitor Ready & Customizable:** Remembers monitor geometry and Always-on-Top state in `config.json`, includes an optional manual UID switch, and offers an in-window Settings panel (`Ctrl+,` or the gear icon) for dynamic text scaling, ban weights/presets, and custom counter-pick matchups.
- **Zero-API Startup Update Checks:** Checks for newer GitHub Releases once every 24 hours in the background via a single non-redirecting `HEAD` request to `/releases/latest` (0 GitHub REST API calls, 0 response body bytes, cached in `cache/update_check.json`) and displays a subtle, dismissible banner with a direct download link when an update is available.

## Quick Start (From Source)

### Dependencies
- Windows 10/11
- Python 3.10+ (with built-in `tkinter`)
- `Pillow`:

```powershell
pip install -r requirements.txt
```

### Launch
Double-click **`Rivals Live.pyw`**, or run from PowerShell:

```powershell
pythonw "Rivals Live.pyw"
```

## Bundling to `dist/` (Standalone Windows Executable)

To build a standalone Windows bundle with the embedded app icon and assets (no Python required to run the output):

```powershell
pip install pyinstaller
python scripts/build_exe.py
```

This outputs **`dist/Rivals Live/Rivals Live.exe`** (using PyInstaller `--onedir` by default). Bundling into `dist/Rivals Live/` starts significantly faster than a single-file `.exe` because it avoids decompressing and antivirus-scanning a temp archive on every launch, while keeping `config.json` and `cache/` beside `Rivals Live.exe` and preserving them across rebuilds.

Optional build flags:

```powershell
# Also create a portable zip archive at dist/Rivals Live-win64.zip
python scripts/build_exe.py --zip

# Also compile the Windows installer at dist/Rivals Live-Setup-win64.exe (requires Inno Setup 6)
python scripts/build_exe.py --installer

# Recompile just the Windows installer from an existing dist/Rivals Live/ bundle
python scripts/build_exe.py --installer-only

# Build a single-file executable at dist/Rivals Live.exe instead
python scripts/build_exe.py --onefile

# Build all release artifacts (--onedir, --zip, --installer, and --onefile)
python scripts/build_exe.py --all
```

## Updating Hero & Rank Assets

After future Marvel Rivals hero releases, update the hero metadata in `app/constants.py` and run:

```powershell
python scripts/sync_hero_icons.py
```

## Project Structure

```text
Rivals Live.pyw            # Console-free Windows entry point
requirements.txt           # Runtime dependencies (Pillow)
app/
  api.py                   # Direct HTTPS client, keep-alive pool, rate governor, icon cache
  bans.py                  # Bipartite draft ban, team-up, head-to-head & counter-pick engine
  cache.py                 # Persistent disk + memory API response cache
  config.py                # JSON config persistence (geometry, scaling, weights, counters)
  constants.py             # Hero catalog, rank formulas, team-ups, counter defaults, theme
  detector.py              # Win32 process check & %LOCALAPPDATA%\Marvel\Saved UID detector
  models.py                # Typed dataclasses & JSON parsers for /player and /live
  poller.py                # Adaptive hands-free polling state machine & background enricher
  sample_data.py           # 6v6 sample match state for Sample UI preview mode
  settings_view.py         # In-window Settings UI (text scale, ban weights, counter picks)
  ui.py                    # Dark-mode tkinter second-monitor UI
  ui_helpers.py            # Win32 dark titlebar/taskbar icon & custom dark widgets
  updater.py               # Zero-API GitHub Release update checker (24h disk cache)
assets/                    # Bundled app icon, hero portraits (normal/Lord), and rank emblems
scripts/
  build_exe.py             # PyInstaller bundler & Inno Setup installer builder outputting to dist/
  installer.iss            # Inno Setup 6 Windows x64 installer definition
  sync_hero_icons.py       # On-demand hero/rank asset sync helper
tests/                     # Unit test suite
```

## Running Tests

```powershell
python -m unittest discover -s tests -v
```

## License

Copyright (c) 2026 Jared Fleischer (JaredF99). All Rights Reserved.

Source-available for **personal, non-commercial use only**. Copying, modifying, redistributing, or reusing the code requires prior written permission — see [LICENSE](LICENSE) for full terms.
