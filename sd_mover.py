#!/usr/bin/env python3
"""SD Mover - offload photos and videos from SD cards into date-sorted folders.

Runs on Windows, macOS and Linux. Only the standard library is required;
on Windows, `pystray` + `Pillow` add a system-tray icon.
"""
import datetime as dt
import hashlib
import json
import os
import queue
import re
import shutil
import string
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

__version__ = "1.1.0"
APP_NAME = "SD Mover"
APP_ID = "SDMover"

IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

if IS_WIN:
    import ctypes

# ---- Optional tray support (Windows only) ----
# On macOS the Dock and on Linux the window list already play that role,
# and pystray cannot share the main thread with Tk on macOS.
TRAY_OK = False
if IS_WIN:
    try:
        from PIL import Image
        import pystray
        TRAY_OK = True
    except ImportError:
        pass

# ---- File type definitions ----
IMAGE_EXTS = {
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".hif", ".tif", ".tiff", ".gif", ".webp", ".bmp", ".avif"
}
RAW_EXTS = {
    ".cr2", ".cr3", ".crw", ".arw", ".srf", ".sr2", ".nef", ".nrw", ".dng", ".orf", ".rw2", ".raf",
    ".srw", ".pef", ".iiq", ".3fr", ".erf", ".fff", ".kdc", ".mef", ".mos", ".mrw", ".raw",
    ".rwl", ".x3f", ".gpr"
}
VIDEO_EXTS = {
    ".mp4", ".mov", ".avi", ".mkv", ".mts", ".m2ts", ".mpg", ".mpeg", ".m4v", ".wmv", ".3gp",
    ".mod", ".mxf", ".insv", ".lrv"
}
CATEGORIES = ("raw", "image", "video", "other")

# Folders that cameras / operating systems put on cards and that should never be copied.
SKIP_DIRS = {
    "system volume information", "$recycle.bin", "recycler", "lost+found",
    ".trashes", ".spotlight-v100", ".fseventsd", ".temporaryitems", ".trash-1000",
}
PARTIAL_SUFFIX = ".sdmover-partial"

IS_FROZEN = getattr(sys, "frozen", False)
APP_DIR = Path(sys.executable if IS_FROZEN else __file__).resolve().parent


def resource_path(rel):
    """Locate a bundled resource both from source and from a PyInstaller build."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / rel


def user_config_dir():
    if IS_WIN:
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / APP_ID
    if IS_MAC:
        return Path.home() / "Library" / "Application Support" / APP_ID
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "sdmover"


CONFIG_FILE = user_config_dir() / "sd_mover_config.json"
# Older versions kept the config next to the script/exe; it is migrated on first run.
LEGACY_CONFIG_FILE = APP_DIR / "sd_mover_config.json"


# =====================================================================
# Core transfer logic (no UI - unit tested in tests/)
# =====================================================================

def parse_extensions(text):
    """Parses a comma/semicolon/space/newline-separated extension list."""
    exts = set()
    for part in re.split(r"[,;\s]+", text or ""):
        ext = part.strip().lower()
        if not ext:
            continue
        if not ext.startswith("."):
            ext = "." + ext
        exts.add(ext)
    return exts


def file_fingerprint(path, sample=1024 * 1024):
    """Size + SHA1 of the first and last MB. Fast even for huge video files."""
    path = Path(path)
    size = path.stat().st_size
    h = hashlib.sha1()
    with open(path, "rb") as f:
        h.update(f.read(sample))
        if size > 2 * sample:
            f.seek(-sample, os.SEEK_END)
            h.update(f.read(sample))
        elif size > sample:
            h.update(f.read())
    return size, h.hexdigest()


def files_identical(a, b):
    try:
        if Path(a).stat().st_size != Path(b).stat().st_size:
            return False
        return file_fingerprint(a) == file_fingerprint(b)
    except OSError:
        return False


def file_date(path):
    """Capture date of a file. Cameras set the file timestamp to the shot time."""
    return dt.date.fromtimestamp(Path(path).stat().st_mtime)


def date_folder(dest_root, day):
    month_folder = f"{day.year:04d}.{day.month:02d}.x"
    day_folder = f"{day.year:04d}.{day.month:02d}.{day.day:02d}"
    return Path(dest_root) / month_folder / day_folder


@dataclass
class TransferOptions:
    src_root: Path
    dest_root: Path
    mode: str = "copy"                       # "copy" or "move"
    organize: bool = True
    include: frozenset = frozenset({"raw", "image"})
    raw_exts: set = field(default_factory=lambda: set(RAW_EXTS))
    image_exts: set = field(default_factory=lambda: set(IMAGE_EXTS))
    video_exts: set = field(default_factory=lambda: set(VIDEO_EXTS))

    def category(self, path):
        ext = Path(path).suffix.lower()
        if ext in self.raw_exts:
            return "raw"
        if ext in self.image_exts:
            return "image"
        if ext in self.video_exts:
            return "video"
        return "other"


@dataclass
class TransferSummary:
    processed: int = 0
    skipped: int = 0
    errors: int = 0
    bytes_done: int = 0
    cancelled: bool = False


def validate_paths(src_root, dest_root):
    """Returns an error string, or None when the pair is usable."""
    src = Path(src_root).resolve()
    dest = Path(dest_root).resolve()
    if src == dest:
        return "Source and destination are the same folder."
    if src in dest.parents:
        return "The destination folder is inside the source drive."
    if dest in src.parents:
        return "The source is inside the destination folder."
    return None


def iter_source_files(src_root):
    for root, dirs, files in os.walk(src_root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d.lower() not in SKIP_DIRS)
        for name in sorted(files):
            # Hidden files include macOS "._" metadata twins and .DS_Store
            if name.startswith(".") or name.endswith(PARTIAL_SUFFIX):
                continue
            yield Path(root) / name


def scan_source(opts, cancel_event=None):
    """Lists the files on the source that match the selected categories."""
    selected = []
    for path in iter_source_files(opts.src_root):
        if cancel_event is not None and cancel_event.is_set():
            break
        if opts.category(path) in opts.include:
            selected.append(path)
    return selected


def resolve_target(final_dir, src):
    """Finds a free filename in final_dir.

    Returns (target_path, None), or (None, existing_path) when an identical
    copy of src already exists there.
    """
    name = Path(src).name
    stem, suffix = Path(name).stem, Path(name).suffix
    candidate = Path(final_dir) / name
    i = 1
    while candidate.exists():
        if files_identical(src, candidate):
            return None, candidate
        candidate = Path(final_dir) / f"{stem} ({i}){suffix}"
        i += 1
    return candidate, None


def transfer_file(src, target, mode):
    """Copies (or moves) src to target safely.

    Data is written to a temporary file first and only renamed into place once
    complete, so an unplugged card never leaves a truncated photo behind. In
    move mode the source is only deleted after the copy is verified.
    """
    src, target = Path(src), Path(target)
    if mode == "move":
        try:
            if src.stat().st_dev == target.parent.stat().st_dev:
                os.rename(src, target)
                return
        except OSError:
            pass  # fall through to copy + delete

    tmp = target.with_name(target.name + PARTIAL_SUFFIX)
    try:
        shutil.copy2(src, tmp)
        if tmp.stat().st_size != src.stat().st_size:
            raise OSError("size mismatch after copy")
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    if mode == "move":
        os.remove(src)


def run_transfer(opts, files, log=print, progress=None, cancel_event=None):
    """Transfers `files` according to opts. Returns a TransferSummary."""
    summary = TransferSummary()
    total = len(files)
    verb = "MOVE" if opts.mode == "move" else "COPY"
    for index, file_path in enumerate(files, 1):
        if cancel_event is not None and cancel_event.is_set():
            summary.cancelled = True
            log("Cancelled by user.")
            break
        name = file_path.name
        try:
            size = file_path.stat().st_size
            final_dir = date_folder(opts.dest_root, file_date(file_path)) if opts.organize else Path(opts.dest_root)
            final_dir.mkdir(parents=True, exist_ok=True)
            target, existing = resolve_target(final_dir, file_path)
            if target is None:
                summary.skipped += 1
                log(f"[SKIP] {name} already in {existing.parent}")
            else:
                transfer_file(file_path, target, opts.mode)
                summary.processed += 1
                summary.bytes_done += size
                log(f"[{verb}] {name} -> {target}")
        except Exception as e:  # keep going with the remaining files
            summary.errors += 1
            log(f"[ERROR] {name}: {e}")
        if progress is not None:
            progress(index, total)
    return summary


def format_bytes(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


# =====================================================================
# Platform layer: volumes, eject, auto-start, single instance
# =====================================================================

@dataclass
class Volume:
    path: str        # mount root, e.g. "E:\\" or "/Volumes/EOS_DIGITAL"
    label: str
    kind: str        # Removable / Fixed / Network / ...
    ident: object    # stable id used to remember cards (int serial on Windows)
    device: str = ""  # block device (Linux)

    @property
    def display(self):
        if IS_WIN:
            return f"{self.path} [{self.label}] ({self.kind})" if self.label else f"{self.path} ({self.kind})"
        return f"{self.label} — {self.path} ({self.kind})"


def _win_volume_info(drive_path):
    volume_name_buf = ctypes.create_unicode_buffer(1024)
    fs_name_buf = ctypes.create_unicode_buffer(1024)
    serial_num = ctypes.c_ulong(0)
    ok = ctypes.windll.kernel32.GetVolumeInformationW(
        ctypes.c_wchar_p(drive_path), volume_name_buf, ctypes.sizeof(volume_name_buf),
        ctypes.byref(serial_num), None, None, fs_name_buf, ctypes.sizeof(fs_name_buf))
    return bool(ok), volume_name_buf.value, serial_num.value


_WIN_DRIVE_TYPES = {2: "Removable", 3: "Fixed", 4: "Network", 5: "CD-ROM", 6: "RAM Disk"}


def _list_volumes_windows(poll):
    volumes = []
    bitmask = ctypes.windll.kernel32.GetLogicalDrives()
    for letter in string.ascii_uppercase:
        if bitmask & 1:
            path = f"{letter}:\\"
            dtype = ctypes.windll.kernel32.GetDriveTypeW(path)
            # While polling, only look at local disks: querying a dead network share can stall.
            if not poll or dtype in (2, 3):
                ok, label, serial = _win_volume_info(path)
                if ok or dtype not in (2, 5):  # hide empty card-reader slots / optical drives
                    volumes.append(Volume(path, label, _WIN_DRIVE_TYPES.get(dtype, "Unknown"), serial))
        bitmask >>= 1
    return volumes


def _volume_size(path):
    try:
        return shutil.disk_usage(path).total
    except OSError:
        return 0


def _list_volumes_macos():
    volumes = []
    try:
        entries = sorted(os.scandir("/Volumes"), key=lambda e: e.name.lower())
    except OSError:
        return volumes
    for entry in entries:
        path = entry.path
        if os.path.realpath(path) == "/" or not os.path.ismount(path):
            continue  # the boot disk is a symlink to /
        label = entry.name
        volumes.append(Volume(path, label, "Removable", f"{label}|{_volume_size(path)}"))
    return volumes


def _unescape_mount(s):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def _list_volumes_linux():
    uuids = {}
    try:
        for name in os.listdir("/dev/disk/by-uuid"):
            uuids[os.path.realpath(os.path.join("/dev/disk/by-uuid", name))] = name
    except OSError:
        pass
    volumes, seen = [], set()
    try:
        with open("/proc/mounts", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return volumes
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        dev, mnt = parts[0], _unescape_mount(parts[1])
        if not mnt.startswith(("/media/", "/run/media/", "/mnt/")) or mnt in seen:
            continue
        seen.add(mnt)
        label = os.path.basename(mnt.rstrip("/")) or mnt
        ident = uuids.get(os.path.realpath(dev)) or f"{label}|{_volume_size(mnt)}"
        volumes.append(Volume(mnt, label, "Removable", ident, device=dev))
    return volumes


def list_volumes(poll=False):
    if IS_WIN:
        return _list_volumes_windows(poll)
    if IS_MAC:
        return _list_volumes_macos()
    return _list_volumes_linux()


def _run_quiet(cmd, timeout=30):
    kwargs = {"check": True, "capture_output": True, "text": True, "timeout": timeout}
    if IS_WIN:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(cmd, **kwargs)


def eject_volume(vol):
    """Asks the OS to safely eject a volume. Returns (ok, message)."""
    try:
        if IS_WIN:
            letter = vol.path[:2]
            ps = (f"$d = (New-Object -ComObject Shell.Application).Namespace(17).ParseName('{letter}'); "
                  "if (-not $d) { throw 'Drive not found.' }; $d.InvokeVerb('Eject')")
            _run_quiet(["powershell", "-NoProfile", "-Command", ps])
        elif IS_MAC:
            _run_quiet(["diskutil", "eject", vol.path])
        else:
            attempts = [["gio", "mount", "-e", vol.path]]
            if vol.device:
                attempts.append(["udisksctl", "unmount", "-b", vol.device])
            attempts.append(["umount", vol.path])
            last_err = None
            for cmd in attempts:
                try:
                    _run_quiet(cmd)
                    break
                except (OSError, subprocess.SubprocessError) as e:
                    last_err = e
            else:
                raise last_err
        return True, f"Ejected {vol.path}. It is safe to remove the card."
    except subprocess.TimeoutExpired:
        return False, f"Eject request for {vol.path} timed out."
    except subprocess.CalledProcessError as e:
        detail = (e.stderr or e.stdout or "").strip() or str(e)
        return False, f"Could not eject {vol.path}: {detail}"
    except Exception as e:
        return False, f"Could not eject {vol.path}: {e}"


def launch_command():
    """Command line that starts this app minimized (for auto-start)."""
    if IS_FROZEN:
        return [sys.executable, "--minimized"]
    python = sys.executable
    if IS_WIN:
        pythonw = Path(python).with_name("pythonw.exe")
        if pythonw.exists():
            python = str(pythonw)
    return [python, str(Path(__file__).resolve()), "--minimized"]


def autostart_path():
    if IS_WIN:
        return Path(os.path.expandvars(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup")) / "sd_mover_autostart.bat"
    if IS_MAC:
        return Path.home() / "Library" / "LaunchAgents" / "io.github.sunnygong4.sdmover.plist"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "autostart" / "sdmover.desktop"


def set_autostart(enabled):
    path = autostart_path()
    if not enabled:
        if path.exists():
            path.unlink()
        return
    cmd = launch_command()
    path.parent.mkdir(parents=True, exist_ok=True)
    if IS_WIN:
        args = " ".join(f'"{c}"' if not c.startswith("--") else c for c in cmd)
        content = f'@echo off\nstart "" {args}\n'
    elif IS_MAC:
        from xml.sax.saxutils import escape
        items = "".join(f"\n        <string>{escape(c)}</string>" for c in cmd)
        content = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>io.github.sunnygong4.sdmover</string>
    <key>ProgramArguments</key>
    <array>{items}
    </array>
    <key>RunAtLoad</key>
    <true/>
</dict>
</plist>
"""
    else:
        exec_line = " ".join(f'"{c}"' if " " in c else c for c in cmd)
        content = (f"[Desktop Entry]\nType=Application\nName={APP_NAME}\nExec={exec_line}\n"
                   "X-GNOME-Autostart-enabled=true\nNoDisplay=false\n")
    path.write_text(content, encoding="utf-8")


_instance_lock = None


def acquire_single_instance():
    """True if this is the only running copy of the app."""
    global _instance_lock
    if IS_WIN:
        _instance_lock = ctypes.windll.kernel32.CreateMutexW(None, False, "Global\\SDMover_SingleInstance")
        return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS
    import fcntl
    lock_path = user_config_dir() / "sdmover.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        _instance_lock = open(lock_path, "w")
        fcntl.flock(_instance_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


# =====================================================================
# UI
# =====================================================================

class SDMoverApp:
    def __init__(self, root):
        self.root = root
        self.root.title(f"{APP_NAME} {__version__}")
        scale = max(1.0, self.root.winfo_fpixels("1i") / 96.0)  # high-DPI screens
        self.root.geometry(f"{int(720 * scale)}x{int(760 * scale)}")
        self.root.minsize(int(560 * scale), int(600 * scale))
        self.tray_icon = None
        self.busy = False
        self.cancel_event = threading.Event()
        self.events = queue.Queue()
        self.volumes = {}              # display string -> Volume
        self.last_seen_drives = None   # ids currently plugged in (None = first poll)
        self.last_seen_paths = set()
        self.known_drives = set()
        self.minimized_notice_shown = False

        self._set_window_icon()

        # --- Variables ---
        self.source_var = tk.StringVar()
        self.master_dest_var = tk.StringVar()
        self.op_mode_var = tk.StringVar(value="move")
        self.raw_enable_var = tk.BooleanVar(value=True)
        self.jpg_enable_var = tk.BooleanVar(value=True)
        self.video_enable_var = tk.BooleanVar(value=False)
        self.other_enable_var = tk.BooleanVar(value=False)
        self.raw_extra_var = tk.StringVar()
        self.image_extra_var = tk.StringVar()
        self.video_extra_var = tk.StringVar()
        self.organize_date_var = tk.BooleanVar(value=True)
        self.eject_after_var = tk.BooleanVar(value=False)
        self.run_bg_var = tk.BooleanVar(value=True)
        self.autostart_var = tk.BooleanVar(value=autostart_path().exists())
        self.status_var = tk.StringVar(value="Ready.")

        self._build_ui()

        self.load_config()
        self.refresh_drives()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        if IS_MAC:
            # Clicking the Dock icon brings the window back.
            self.root.createcommand("::tk::mac::ReopenApplication", self.restore_window)

        if "--minimized" in sys.argv:
            self.hide_window()

        self.root.after(100, self.process_events)
        self.check_drives_loop()

    # ---------- UI construction ----------
    def _set_window_icon(self):
        try:
            self._icon_img = tk.PhotoImage(file=str(resource_path("assets/icon.png")))
            self.root.iconphoto(True, self._icon_img)
        except Exception:
            pass

    def _build_ui(self):
        outer = ttk.Frame(self.root, padding=10)
        outer.pack(fill="both", expand=True)
        pad = {"padx": 0, "pady": (0, 8)}

        # Source
        src = ttk.LabelFrame(outer, text="Source card / drive", padding=8)
        src.pack(fill="x", **pad)
        self.drive_combo = ttk.Combobox(src, textvariable=self.source_var, state="readonly")
        self.drive_combo.pack(side="left", fill="x", expand=True)
        ttk.Button(src, text="Refresh", command=self.refresh_drives).pack(side="left", padx=(8, 0))
        ttk.Button(src, text="Folder…", command=self.browse_source).pack(side="left", padx=(8, 0))

        # Destination
        dst = ttk.LabelFrame(outer, text="Photo library (destination)", padding=8)
        dst.pack(fill="x", **pad)
        ttk.Entry(dst, textvariable=self.master_dest_var).pack(side="left", fill="x", expand=True)
        ttk.Button(dst, text="Browse…", command=self.browse_dest).pack(side="left", padx=(8, 0))

        # File types
        types = ttk.LabelFrame(outer, text="File types", padding=8)
        types.pack(fill="x", **pad)
        types.grid_columnconfigure(2, weight=1)
        rows = [
            ("RAW", self.raw_enable_var, self.raw_extra_var),
            ("Images (JPEG, HEIC…)", self.jpg_enable_var, self.image_extra_var),
            ("Videos", self.video_enable_var, self.video_extra_var),
        ]
        for r, (text, enable, extra) in enumerate(rows):
            ttk.Checkbutton(types, text=text, variable=enable).grid(row=r, column=0, sticky="w", pady=2)
            ttk.Label(types, text="Extra extensions:").grid(row=r, column=1, sticky="e", padx=(12, 6))
            ttk.Entry(types, textvariable=extra).grid(row=r, column=2, sticky="ew", pady=2)
        ttk.Checkbutton(types, text="Everything else", variable=self.other_enable_var).grid(row=3, column=0, sticky="w", pady=2)
        ttk.Label(types, text="e.g.  hif, braw   (dots optional)", foreground="#777").grid(row=3, column=2, sticky="w")

        # Options
        opts = ttk.LabelFrame(outer, text="Options", padding=8)
        opts.pack(fill="x", **pad)
        mode_row = ttk.Frame(opts)
        mode_row.pack(fill="x", pady=(0, 4))
        ttk.Label(mode_row, text="Mode:").pack(side="left")
        ttk.Radiobutton(mode_row, text="Move (clear the card)", variable=self.op_mode_var, value="move").pack(side="left", padx=(10, 0))
        ttk.Radiobutton(mode_row, text="Copy (keep files on card)", variable=self.op_mode_var, value="copy").pack(side="left", padx=(10, 0))
        ttk.Checkbutton(opts, text="Sort into date folders  (YYYY.MM.x / YYYY.MM.DD)", variable=self.organize_date_var).pack(anchor="w")
        ttk.Checkbutton(opts, text="Eject the card when finished without errors", variable=self.eject_after_var).pack(anchor="w")
        bg_text = "Keep running in the system tray when closed" if TRAY_OK else "Keep running (minimized) when the window is closed"
        ttk.Checkbutton(opts, text=bg_text, variable=self.run_bg_var).pack(anchor="w")
        ttk.Checkbutton(opts, text="Start automatically when I log in", variable=self.autostart_var, command=self.toggle_autostart).pack(anchor="w")
        if IS_WIN and not TRAY_OK:
            ttk.Label(opts, text="Tray icon unavailable: pip install pystray Pillow", foreground="#b00").pack(anchor="w", padx=(22, 0))

        # Actions
        actions = ttk.Frame(outer)
        actions.pack(fill="x", **pad)
        self.start_btn = ttk.Button(actions, text="Start", command=self.start_or_cancel)
        self.start_btn.pack(side="left", fill="x", expand=True, ipady=4)
        ttk.Button(actions, text="Quit", command=self.quit_app).pack(side="left", padx=(8, 0), ipady=4)

        self.progress = ttk.Progressbar(outer, mode="determinate")
        self.progress.pack(fill="x")
        ttk.Label(outer, textvariable=self.status_var).pack(anchor="w", pady=(2, 6))

        log_frame = ttk.LabelFrame(outer, text="Log", padding=4)
        log_frame.pack(fill="both", expand=True)
        self.log_area = scrolledtext.ScrolledText(log_frame, state="disabled", height=10, wrap="none")
        self.log_area.pack(fill="both", expand=True)

    # ---------- Config ----------
    def load_config(self):
        path = CONFIG_FILE if CONFIG_FILE.exists() else LEGACY_CONFIG_FILE
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            self.log(f"Could not read settings ({path}): {e}")
            return
        self.master_dest_var.set(data.get("destination", ""))
        self.known_drives = set(data.get("known_drives", []))
        mode = data.get("operation_mode", self.op_mode_var.get())
        self.op_mode_var.set(mode if mode in ("move", "copy") else "move")
        self.raw_enable_var.set(data.get("move_raw", True))
        self.jpg_enable_var.set(data.get("move_images", True))
        self.video_enable_var.set(data.get("move_videos", False))
        self.other_enable_var.set(data.get("move_other", False))
        self.organize_date_var.set(data.get("organize_by_date", True))
        self.eject_after_var.set(data.get("eject_after_copy", False))
        self.raw_extra_var.set(data.get("raw_extra_extensions", ""))
        self.image_extra_var.set(data.get("image_extra_extensions", ""))
        self.video_extra_var.set(data.get("video_extra_extensions", ""))
        self.run_bg_var.set(data.get("run_in_background", True))
        if path == LEGACY_CONFIG_FILE:
            self.save_config()
            self.log(f"Settings migrated to {CONFIG_FILE}")

    def save_config(self):
        data = {
            "version": __version__,
            "destination": self.master_dest_var.get(),
            "known_drives": sorted(self.known_drives, key=str),
            "operation_mode": self.op_mode_var.get(),
            "move_raw": self.raw_enable_var.get(),
            "move_images": self.jpg_enable_var.get(),
            "move_videos": self.video_enable_var.get(),
            "move_other": self.other_enable_var.get(),
            "organize_by_date": self.organize_date_var.get(),
            "eject_after_copy": self.eject_after_var.get(),
            "raw_extra_extensions": self.raw_extra_var.get(),
            "image_extra_extensions": self.image_extra_var.get(),
            "video_extra_extensions": self.video_extra_var.get(),
            "run_in_background": self.run_bg_var.get(),
        }
        try:
            CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = CONFIG_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp, CONFIG_FILE)
        except Exception as e:
            self.log(f"Could not save settings: {e}")

    def toggle_autostart(self):
        want = self.autostart_var.get()
        try:
            set_autostart(want)
        except Exception as e:
            messagebox.showerror("Auto-start", f"Could not {'enable' if want else 'disable'} auto-start:\n{e}")
            self.autostart_var.set(not want)

    # ---------- Drives ----------
    def check_drives_loop(self):
        try:
            vols = list_volumes(poll=True)
        except Exception:
            vols = []
        ids = {v.ident for v in vols if v.ident}
        paths = {v.path for v in vols}

        if paths != self.last_seen_paths:
            self.refresh_drives(prefer={v.path for v in vols} - self.last_seen_paths)
        # Offer to start when a card we've used before shows up (also one already inserted at launch).
        previous = self.last_seen_drives or set()
        for vol in vols:
            if vol.ident and vol.ident not in previous and vol.ident in self.known_drives:
                self.root.after(500, lambda v=vol: self.trigger_auto_prompt(v))
                break
        self.last_seen_drives = ids
        self.last_seen_paths = paths
        self.root.after(3000, self.check_drives_loop)

    def trigger_auto_prompt(self, vol):
        if self.busy:
            return
        self.restore_window()
        self.refresh_drives()
        if vol.display not in self.volumes:
            return
        self.drive_combo.set(vol.display)
        if messagebox.askyesno(APP_NAME, f"Known card detected:\n{vol.display}\n\nStart now?", parent=self.root):
            self.start_operation()

    def refresh_drives(self, prefer=()):
        try:
            vols = list_volumes()
        except Exception as e:
            self.log(f"Could not list drives: {e}")
            vols = []
        current = self.drive_combo.get()
        self.volumes = {v.display: v for v in vols}
        values = list(self.volumes)
        if current and current not in self.volumes and os.path.isdir(current):
            values.append(current)  # a custom folder chosen with "Folder…"
        self.drive_combo["values"] = values

        newly_inserted = [v.display for v in vols if v.path in prefer and v.kind == "Removable"]
        if newly_inserted:
            self.drive_combo.set(newly_inserted[0])
        elif current in values:
            self.drive_combo.set(current)
        else:
            removables = [v.display for v in vols if v.kind == "Removable"]
            self.drive_combo.set(removables[0] if removables else (values[0] if values else ""))

    def selected_volume(self):
        choice = self.source_var.get()
        if choice in self.volumes:
            return self.volumes[choice]
        if choice and os.path.isdir(choice):
            return Volume(choice, os.path.basename(choice.rstrip("/\\")), "Folder", None)
        return None

    def browse_source(self):
        d = filedialog.askdirectory(title="Choose a source folder", parent=self.root)
        if d:
            d = os.path.normpath(d)
            values = list(self.drive_combo["values"])
            if d not in values:
                values.append(d)
                self.drive_combo["values"] = values
            self.drive_combo.set(d)

    def browse_dest(self):
        d = filedialog.askdirectory(title="Choose your photo library folder", parent=self.root,
                                    initialdir=self.master_dest_var.get() or None)
        if d:
            self.master_dest_var.set(os.path.normpath(d))

    # ---------- Logging / thread-safe UI updates ----------
    def log(self, msg):
        """Thread-safe: worker threads queue messages; the UI thread writes them."""
        if threading.current_thread() is threading.main_thread():
            self._append_log(msg)
        else:
            self.events.put(("log", msg))

    def _append_log(self, msg):
        stamp = dt.datetime.now().strftime("%H:%M:%S")
        self.log_area.config(state="normal")
        self.log_area.insert("end", f"{stamp}  {msg}\n")
        self.log_area.see("end")
        self.log_area.config(state="disabled")

    def process_events(self):
        try:
            for _ in range(500):
                kind, *args = self.events.get_nowait()
                if kind == "log":
                    self._append_log(args[0])
                elif kind == "status":
                    self.status_var.set(args[0])
                elif kind == "progress":
                    done, total = args
                    self.progress.config(maximum=max(total, 1), value=done)
                    self.status_var.set(f"{done} / {total} files")
                elif kind == "done":
                    self.on_finished(*args)
        except queue.Empty:
            pass
        self.root.after(100, self.process_events)

    # ---------- Running ----------
    def start_or_cancel(self):
        if self.busy:
            self.cancel_event.set()
            self.start_btn.config(text="Cancelling…", state="disabled")
        else:
            self.start_operation()

    def build_options(self, vol):
        include = set()
        if self.raw_enable_var.get():
            include.add("raw")
        if self.jpg_enable_var.get():
            include.add("image")
        if self.video_enable_var.get():
            include.add("video")
        if self.other_enable_var.get():
            include.add("other")
        return TransferOptions(
            src_root=Path(vol.path),
            dest_root=Path(os.path.expanduser(self.master_dest_var.get().strip())),
            mode=self.op_mode_var.get(),
            organize=self.organize_date_var.get(),
            include=frozenset(include),
            raw_exts=RAW_EXTS | parse_extensions(self.raw_extra_var.get()),
            image_exts=IMAGE_EXTS | parse_extensions(self.image_extra_var.get()),
            video_exts=VIDEO_EXTS | parse_extensions(self.video_extra_var.get()),
        )

    def start_operation(self):
        if self.busy:
            return
        vol = self.selected_volume()
        if vol is None or not os.path.isdir(vol.path):
            messagebox.showerror(APP_NAME, "Please choose a source card or folder.", parent=self.root)
            return
        if not self.master_dest_var.get().strip():
            messagebox.showerror(APP_NAME, "Please choose a destination folder.", parent=self.root)
            return
        opts = self.build_options(vol)
        if not opts.include:
            messagebox.showerror(APP_NAME, "Select at least one file type.", parent=self.root)
            return
        problem = validate_paths(opts.src_root, opts.dest_root)
        if problem:
            messagebox.showerror(APP_NAME, problem, parent=self.root)
            return
        try:
            opts.dest_root.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Cannot use destination folder:\n{opts.dest_root}\n\n{e}", parent=self.root)
            return

        if vol.ident:
            self.known_drives.add(vol.ident)
        self.save_config()

        self.busy = True
        self.cancel_event.clear()
        self.start_btn.config(text="Cancel")
        self.progress.config(value=0, mode="indeterminate")
        self.progress.start(15)
        self.status_var.set("Scanning…")
        threading.Thread(target=self.worker, args=(opts, vol, self.eject_after_var.get()), daemon=True).start()

    def worker(self, opts, vol, eject_after):
        summary = TransferSummary()
        eject_note = None
        verb = "Moving" if opts.mode == "move" else "Copying"
        try:
            self.log(f"--- Scanning {opts.src_root} ---")
            files = scan_source(opts, self.cancel_event)
            total_bytes = 0
            for f in files:
                try:
                    total_bytes += f.stat().st_size
                except OSError:
                    pass
            self.events.put(("progress", 0, len(files)))
            self.log(f"Found {len(files)} matching files ({format_bytes(total_bytes)}).")

            free = shutil.disk_usage(opts.dest_root).free
            if total_bytes > free and not (opts.mode == "move" and os.stat(opts.src_root).st_dev == os.stat(opts.dest_root).st_dev):
                self.log(f"[ERROR] Not enough free space at destination: need {format_bytes(total_bytes)}, have {format_bytes(free)}.")
                summary.errors += 1
            elif files and not self.cancel_event.is_set():
                self.log(f"--- {verb} to {opts.dest_root} ---")
                summary = run_transfer(
                    opts, files, log=self.log,
                    progress=lambda d, t: self.events.put(("progress", d, t)),
                    cancel_event=self.cancel_event)
            if self.cancel_event.is_set():
                summary.cancelled = True

            if eject_after and vol.kind != "Folder":
                if summary.errors == 0 and not summary.cancelled:
                    self.events.put(("status", "Ejecting…"))
                    ok, eject_note = eject_volume(vol)
                    if not ok:
                        summary.errors += 1
                else:
                    eject_note = "Card not ejected because the run did not finish cleanly."
                self.log(f"[EJECT] {eject_note}")
        except Exception as e:
            summary.errors += 1
            self.log(f"[ERROR] {e}")
        self.events.put(("done", summary, verb, eject_note))

    def on_finished(self, summary, verb, eject_note):
        self.busy = False
        self.progress.stop()
        self.progress.config(mode="determinate")
        self.start_btn.config(text="Start", state="normal")
        state = "Cancelled" if summary.cancelled else "Done"
        past = "Moved" if verb == "Moving" else "Copied"
        line = (f"{state}. {past}: {summary.processed} ({format_bytes(summary.bytes_done)}), "
                f"skipped: {summary.skipped}, errors: {summary.errors}")
        self.log(f"--- {line} ---")
        self.status_var.set(line)
        message = f"{line}"
        if eject_note:
            message += f"\n\n{eject_note}"
        if summary.errors:
            message += "\n\nSee the log for details."
        if self.tray_icon is not None:
            try:
                self.tray_icon.notify(message, APP_NAME)
                return
            except Exception:
                pass
        (messagebox.showwarning if summary.errors else messagebox.showinfo)(APP_NAME, message, parent=self.root)

    # ---------- Window / tray ----------
    def on_close(self):
        if self.run_bg_var.get():
            self.hide_window()
        else:
            self.quit_app()

    def hide_window(self):
        if TRAY_OK and self.show_tray_icon():
            self.root.withdraw()
        else:
            self.root.iconify()

    def show_tray_icon(self):
        if self.tray_icon:
            return True
        try:
            image = Image.open(resource_path("assets/icon.png"))
            menu = pystray.Menu(
                pystray.MenuItem("Open", lambda *_: self.root.after(0, self.restore_window), default=True),
                pystray.MenuItem("Quit", lambda *_: self.root.after(0, self.quit_app)),
            )
            self.tray_icon = pystray.Icon(APP_ID, image, APP_NAME, menu)
            threading.Thread(target=self.tray_icon.run, daemon=True).start()
            return True
        except Exception as e:
            self.tray_icon = None
            self.log(f"Tray icon unavailable: {e}")
            return False

    def restore_window(self):
        if self.tray_icon:
            self.tray_icon.stop()
            self.tray_icon = None
        self.root.deiconify()
        self.root.lift()
        try:
            self.root.focus_force()
        except tk.TclError:
            pass

    def quit_app(self):
        if self.busy and not messagebox.askyesno(
                APP_NAME, "A transfer is still running. Stop it and quit?", parent=self.root):
            return
        self.cancel_event.set()
        self.save_config()
        if self.tray_icon:
            self.tray_icon.stop()
            self.tray_icon = None
        self.root.destroy()


def main():
    if "--version" in sys.argv:
        print(f"{APP_NAME} {__version__}")
        return 0
    if IS_WIN:
        ctypes.windll.kernel32.SetErrorMode(0x0001)  # no "insert a disk" popups for empty card slots
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # crisp text on high-DPI screens
        except Exception:
            pass
    if not acquire_single_instance():
        if "--minimized" not in sys.argv:
            r = tk.Tk()
            r.withdraw()
            messagebox.showinfo(APP_NAME, f"{APP_NAME} is already running.")
            r.destroy()
        return 0
    root = tk.Tk()
    try:
        SDMoverApp(root)
    except Exception as e:
        import traceback
        traceback.print_exc()
        messagebox.showerror(APP_NAME, f"Application failed to start:\n{e}")
        return 1
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
