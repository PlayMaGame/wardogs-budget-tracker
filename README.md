# WARDOGS Cash Tracker

Tracks your WARDOGS cash, sessions, matches, and the in-game gold-bar market.

## What you need

- Windows 10/11
- Python 3.11 or newer (tick **Add Python to PATH** during install)
- WARDOGS on Steam

## Run it

1. Download this repository (`Code` > `Download ZIP`) or clone it.
2. Open a terminal in the folder and install the one dependency:

   ```bat
   pip install -r requirements.txt
   ```

3. Start **WARDOGS** first and wait until you are in the game (menu or match).
4. Then double-click **`start_cash_tracker.bat`**. The overlay appears in the
   top-left while the game is focused.

> **Start the game first.** If the tracker is started before WARDOGS, Steam can
> think the game is already running because the tracker initializes the same
> app ID (`steam_appid.txt`). The launcher checks for the game process and will
> stop with a reminder if WARDOGS is not running yet.

The tracker creates a local `data/` folder for your history. Nothing is uploaded.

## Overlay

Shows balance, spent, gained, cash per hour, FPS, and the current gold-bar price.

**Hold F8** in game to open the current-match cash graph and the 90-day gold chart.
Release F8 to close it. The overlay is click-through and never blocks your mouse.

### OBS

To capture the overlay with OBS, start the tracker in OBS mode:

```bat
start_cash_tracker.bat --obs
```

There is also a separate **Wardogs Cash Tracker (OBS)** shortcut on the desktop,
which runs `start_cash_tracker_obs.bat`.

In OBS, add **Window Capture** and choose `[python.exe]: Wardogs Cash`.
Use **Windows 10 (1903 and up)** as the capture method and turn **Client Area** on.
The F8 charts are captured too.

OBS mode makes the overlay a normal visible window: it stays on screen when
WARDOGS is not focused and appears in Alt-Tab. Launch without `--obs` for the
normal click-through, game-only overlay.

### FPS shows `--`

The overlay counts frames from Windows' DXGI event trace. If it stays `--` during a match:

1. Focus the game window — it reads `--` in menus and loading screens.
2. Allow `logman.exe` and `tracerpt.exe` in your antivirus.
3. Still `--`? Run this in PowerShell during a match and post the output in an issue:

    ```powershell
    logman start wd -p Microsoft-Windows-DXGI -o $env:TEMP\wd.etl -ets; sleep 4; logman stop wd -ets; tracerpt $env:TEMP\wd.etl -o $env:TEMP\wd.csv -of CSV -y; Import-Csv $env:TEMP\wd.csv | Group 'Event ID' | Sort Count -Desc | Select Name,Count -First 5
    ```

Windows builds report frames under different event IDs. If yours aren't in the
list the tracker accepts, that output shows which ones to add.

## Dashboard

Open **http://localhost:8765** while the tracker is running.

To view it from your phone or another PC:

```bat
python dashboard.py --host 0.0.0.0
```

Allow Python through Windows Firewall, then open `http://<your-pc-ip>:8765`.
The dashboard is read-only and has no login, so only use it on a network you trust.

## Gold price

The gold price is public market data from MetaForge, refreshed every five minutes.
The colour and stars are based on a rolling 90-day window:

- ★★★ at or below the 90-day low
- ★★☆ within 1.4x the low
- ★☆☆ within 1.7x the low
- green at or below 2x the low
- amber at or below the 90-day median
- red above the median

## Troubleshooting

- **"Python was not found"** — reinstall Python with *Add Python to PATH* ticked.
- **Steam says WARDOGS is running when it is not** — close the tracker, start
  WARDOGS first, then start the tracker again.
- **No overlay** — the overlay only shows while WARDOGS is the focused window.
- **Dashboard unreachable from another device** — allow Python on the Private
  firewall profile and use the PC's LAN IP, not `localhost`.
