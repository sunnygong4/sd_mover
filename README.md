<p align="center"><img src="assets/icon.png" width="96" alt=""></p>

# SD Mover

Plug in a memory card, click **Start**, and your photos land in your library sorted by date. SD Mover offloads RAW files, JPEG/HEIC images and videos from SD cards (or any folder) into `YYYY.MM.x/YYYY.MM.DD/` folders, skips anything you've already imported, and can eject the card when it's done.

Runs on **Windows, macOS and Linux**.

## Download

Grab the latest build from the [Releases page](https://github.com/sunnygong4/sd_mover/releases/latest):

| Platform | File | How to run |
| --- | --- | --- |
| Windows 10/11 (x64) | `SDMover-windows-x64.exe` | Double-click. SmartScreen may warn because the exe isn't code-signed: click **More info → Run anyway**. |
| macOS 11+ (Apple Silicon) | `SDMover-macos-arm64.zip` | Unzip and drag **SDMover.app** to Applications. The app isn't notarized, so the first time **right-click → Open**, or run `xattr -dr com.apple.quarantine /Applications/SDMover.app`. |
| Linux (x64, glibc 2.35+) | `SDMover-linux-x64.tar.gz` | `tar xzf SDMover-linux-x64.tar.gz && ./SDMover` |

Intel Macs and other platforms can [run from source](#run-from-source).

## Features

- **Card detection**: lists SD cards and USB drives and updates as you plug them in. Cards you've used before trigger a "Start now?" prompt automatically.
- **Date sorting** (optional): files go to `Library/2026.03.x/2026.03.07/` based on the capture timestamp the camera wrote.
- **File type filters**: RAW (CR3, ARW, NEF, RAF, DNG and ~25 more), images, videos and "everything else", plus your own extra extensions.
- **No duplicates**: a file that already exists in the library (same name, size and content fingerprint) is skipped; a different file with the same name is saved as `name (1).ext`. In Move mode, tick **Cut: also delete card files that are already in the destination** to clear those leftovers off the card too (each one is compared byte-for-byte first).
- **Safe transfers**: each file is written to a temporary name and only renamed into place once complete. In Move mode the card copy is deleted only after the library copy is verified, so pulling the card mid-transfer never leaves half a photo behind.
- **Progress, Pause/Resume, Stop** and a free-space check before anything is written. Pause takes effect after the current file, so nothing is left half-copied.
- **Eject when finished** if the run had no errors.
- **Write-protection help**: before a Move, SD Mover checks the card can be written. If not, it explains the card's LOCK switch and offers to copy instead or (Windows) clear a software read-only flag. If the card turns read-only mid-run, SD Mover keeps copying (files stay on the card) instead of logging an error per file. Files marked "protected" in the camera are unprotected automatically when moved.
- **Runs in the background**: the Windows system tray, or minimized on macOS/Linux, waiting for your next card. Can start automatically at login.
- Camera and OS clutter (`System Volume Information`, `.Spotlight-V100`, `._` files…) is ignored.

## Usage

1. Pick the **source** card.
2. Pick your **photo library** folder. It's remembered.
3. Choose file types, **Move** or **Copy**, and options.
4. Click **START OPERATION**. Watch the progress bar and log; press the same button to **PAUSE** (again to **RESUME**), or **STOP** at any time.

Settings are stored per user:

- Windows: `%APPDATA%\SDMover\sd_mover_config.json`
- macOS: `~/Library/Application Support/SDMover/sd_mover_config.json`
- Linux: `~/.config/sdmover/sd_mover_config.json`

A `sd_mover_config.json` next to the app from older versions is migrated automatically.

## Run from source

Requires Python 3.9+ with Tkinter (included with the python.org installers; on Debian/Ubuntu `sudo apt install python3-tk`).

```bash
pip install -r requirements.txt   # optional: Windows tray icon only
python sd_mover.py
```

## Build

```bash
pip install pyinstaller -r requirements.txt
pyinstaller SDMover.spec
```

Output goes to `dist/` (`SDMover.exe`, `SDMover.app` or `SDMover`). PyInstaller can't cross-compile, so each platform is built on its own OS: the [GitHub Actions workflow](.github/workflows/build.yml) builds all three on every push and attaches them to a GitHub release whenever a tag is pushed:

```bash
git tag v1.2.0 && git push origin v1.2.0
```

Run the tests with `python -m pytest tests`. Regenerate the icons with `python tools/make_icons.py` (needs Pillow).
