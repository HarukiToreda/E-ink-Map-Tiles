#!/usr/bin/env python3
"""
InkHUD Firmware Builder — fully standalone Windows EXE.
On first launch, downloads a portable Python, Git, and PlatformIO, then
clones/updates the Meshtastic firmware repo automatically. No system-level
prerequisites required.
"""

import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.request
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

sys.path.insert(0, str(Path(__file__).parent))
from build_inkhud_firmware import MAPTILE_DEST
from firmware_releases import (fetch_map_releases, release_label, load_cached_releases,
                               save_cached_releases, checkout_supports_maps,
                               checkout_supports_target)
from firmware_targets import fetch_targets, load_cached_targets

# ── App data paths ─────────────────────────────────────────────────────────
APP_DATA    = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "InkHUDBuilder"
TOOLS_DIR   = APP_DATA / "tools"
PYTHON_DIR  = TOOLS_DIR / "python"
PIO_EXE     = PYTHON_DIR / "Scripts" / "pio.exe"
PYTHON_EXE  = PYTHON_DIR / "python.exe"
FIRMWARE_DIR = APP_DATA / "firmware"
GIT_DIR     = TOOLS_DIR / "git"
GIT_EXE     = GIT_DIR / "cmd" / "git.exe"
# Isolate PlatformIO's package/platform/toolchain cache under APP_DATA so this
# app never reads from or writes to an ambient system-wide PlatformIO install
# (e.g. PLATFORMIO_CORE_DIR set by VSCode's PlatformIO extension). This also
# ensures "Clean all" actually wipes everything the app uses.
CORE_DIR    = APP_DATA / "core"

FIRMWARE_REPO = "https://github.com/meshtastic/firmware.git"
FIRMWARE_BRANCH = "develop"
RELEASE_CACHE = APP_DATA / "map-releases.json"
TARGET_CACHE = APP_DATA / "device-catalogs"

# python-build-standalone: a full CPython (venv, pip, everything — unlike the
# stripped-down "embeddable" zip) distributed as a plain tarball with no
# Windows Installer involved. The official python.org MSI installer was tried
# first but rejected (exit 1638, "another version of this product is already
# installed") on any machine that already has a matching Python 3.12.x
# installed system-wide — which is extremely common. A plain archive has no
# registry/product-code footprint at all: nothing to collide with, nothing to
# uninstall, "Clean all" just deletes the folder.
PYTHON_URL = (
    "https://github.com/astral-sh/python-build-standalone/releases/download/"
    "20241016/cpython-3.12.7+20241016-x86_64-pc-windows-msvc-install_only.tar.gz"
)

# MinGit: portable, no-installer Git for Windows, downloaded like Python above.
MINGIT_URL = (
    "https://github.com/git-for-windows/git/releases/download/"
    "v2.55.0.windows.2/MinGit-2.55.0.2-64-bit.zip"
)


def _force_rmtree(path: Path) -> None:
    """Remove a directory tree, clearing read-only flags first (needed for .git on Windows)."""
    import stat
    def _on_error(func, fpath, _exc):
        try:
            os.chmod(fpath, stat.S_IWRITE)
            func(fpath)
        except Exception:
            pass
    if path.exists():
        shutil.rmtree(path, onerror=_on_error)

# ── Colours ────────────────────────────────────────────────────────────────
C_BG      = "#0f172a"
C_PANEL   = "#1e293b"
C_BORDER  = "#334155"
C_TEXT    = "#f1f5f9"
C_MUTED   = "#94a3b8"
C_ACCENT  = "#14b8a6"
C_BTN     = "#334155"
C_BTN_HV  = "#475569"
C_SUCCESS = "#22c55e"
C_FAIL    = "#ef4444"
C_WARN    = "#f59e0b"


# ── First-run setup ────────────────────────────────────────────────────────

# The pioarduino platform used by current Meshtastic firmware requires
# PlatformIO Core >= 6.2.0, but PyPI's newest stable release is 6.1.19.
# Install Core from the develop branch archive (a zip; no git needed).
PIO_CORE_SPEC = "https://github.com/platformio/platformio-core/archive/develop.zip"
PIO_MIN_VERSION = (6, 2, 0)


def pio_core_version() -> tuple[int, ...]:
    """Version of the installed PlatformIO Core, or () if unknown."""
    try:
        out = subprocess.run(
            [str(PYTHON_EXE), "-c",
             "import platformio.__init__ as p; print(p.__version__)"],
            capture_output=True, text=True, timeout=30,
            env={**os.environ, "PYTHONNOUSERSITE": "1"},
            creationflags=subprocess.CREATE_NO_WINDOW,
        ).stdout.strip()
        return tuple(int(x) for x in re.findall(r"\d+", out)[:3])
    except Exception:
        return ()


def pio_ready() -> bool:
    return (PIO_EXE.exists() and PYTHON_EXE.exists() and GIT_EXE.exists()
            and pio_core_version() >= PIO_MIN_VERSION)


def git_available() -> bool:
    return GIT_EXE.exists() or shutil.which("git") is not None


def resolve_git_exe() -> str:
    """Prefer the bundled portable Git; fall back to a system install if present."""
    if GIT_EXE.exists():
        return str(GIT_EXE)
    return shutil.which("git") or "git"


def _download(url: str, dest: Path, progress_cb=None) -> None:
    with urllib.request.urlopen(url, timeout=60) as resp:
        total = int(resp.headers.get("Content-Length", 0))
        dest.parent.mkdir(parents=True, exist_ok=True)
        downloaded = 0
        with open(dest, "wb") as f:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                f.write(chunk)
                downloaded += len(chunk)
                if progress_cb and total:
                    progress_cb(downloaded / total)


def setup_pio(log_cb, progress_cb):
    """Download a portable, fully-featured Python (python-build-standalone)
    into APP_DATA, then install platformio + esptool into it. Runs in a
    thread. No Windows Installer/registry involvement at any point — the
    whole thing is just files under APP_DATA, so "Clean all" (a plain
    rmtree) removes 100% of what this installs."""
    try:
        # Wipe any partial previous install so read-only/locked files don't block us
        if TOOLS_DIR.exists():
            log_cb("Cleaning up previous (incomplete) install…", "warn")
            _force_rmtree(TOOLS_DIR)
        TOOLS_DIR.mkdir(parents=True, exist_ok=True)

        # 1. Download the standalone Python archive.
        log_cb("── Step 1/4: Downloading Python 3.12 ──", "step")
        log_cb(f"  Source: {PYTHON_URL}")
        archive = TOOLS_DIR / "python.tar.gz"
        last_pct = [-1]
        def py_progress(p):
            pct = int(p * 100)
            if pct != last_pct[0] and pct % 10 == 0:
                log_cb(f"  {pct}%…")
                last_pct[0] = pct
            progress_cb(p * 0.25, f"Downloading Python… {pct}%")
        _download(PYTHON_URL, archive, py_progress)
        log_cb("  Download complete.", "ok")

        # 2. Extract. The archive's top-level "python/" dir becomes PYTHON_DIR.
        log_cb("── Step 2/4: Extracting Python ──", "step")
        progress_cb(0.25, "Extracting Python…")
        if PYTHON_DIR.exists():
            _force_rmtree(PYTHON_DIR)
        import tarfile
        with tarfile.open(archive, "r:gz") as tf:
            tf.extractall(TOOLS_DIR, filter="data")
        archive.unlink()
        if not PYTHON_EXE.exists():
            raise RuntimeError(f"Extraction did not produce {PYTHON_EXE}")
        log_cb(f"  Extracted to {PYTHON_DIR}", "ok")

        # 3. Download and extract portable Git.
        log_cb("── Step 3/4: Downloading Git ──", "step")
        log_cb(f"  Source: {MINGIT_URL}")
        git_archive = TOOLS_DIR / "mingit.zip"
        last_git_pct = [-1]
        def git_progress(p):
            pct = int(p * 100)
            if pct != last_git_pct[0] and pct % 10 == 0:
                log_cb(f"  {pct}%…")
                last_git_pct[0] = pct
            progress_cb(0.25 + p * 0.15, f"Downloading Git… {pct}%")
        _download(MINGIT_URL, git_archive, git_progress)
        log_cb("  Download complete.", "ok")

        progress_cb(0.40, "Extracting Git…")
        if GIT_DIR.exists():
            _force_rmtree(GIT_DIR)
        import zipfile
        GIT_DIR.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(git_archive) as zf:
            zf.extractall(GIT_DIR)
        git_archive.unlink()
        if not GIT_EXE.exists():
            raise RuntimeError(f"Extraction did not produce {GIT_EXE}")
        log_cb(f"  Extracted to {GIT_DIR}", "ok")

        # 4. Install PlatformIO
        log_cb("── Step 4/4: Installing PlatformIO ──", "step")
        log_cb("  Running: pip install platformio esptool")
        log_cb("  This downloads ~30 MB and may take a minute…", "warn")
        progress_cb(0.50, "Installing PlatformIO…")
        pio_env = os.environ.copy()
        pio_env["PYTHONNOUSERSITE"] = "1"
        pio_env.pop("PYTHONPATH", None)
        pio_env.pop("PYTHONUSERBASE", None)

        proc = subprocess.Popen(
            [str(PYTHON_EXE), "-m", "pip", "install", "-U", PIO_CORE_SPEC, "esptool",
             "--no-warn-script-location"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            env=pio_env, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        pip_lines = []
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                pip_lines.append(line)
                log_cb(f"  {line}")
        proc.wait()
        if proc.returncode != 0:
            tail = "\n".join(pip_lines[-8:]) if pip_lines else "(no output)"
            raise RuntimeError(f"pip install failed (exit {proc.returncode}):\n{tail}")
        progress_cb(1.0, "Setup complete.")
        log_cb("── Setup complete. PlatformIO is ready. ──", "ok")
        return True

    except Exception as exc:
        log_cb(f"Setup failed: {exc}", "fail")
        return str(exc)


class SetupDialog(tk.Toplevel):
    """Shown on first run to download and install PlatformIO."""

    def __init__(self, parent, on_done):
        super().__init__(parent)
        self.title("First-time setup")
        self.configure(background=C_BG)
        self.resizable(True, False)
        self.minsize(480, 0)
        self.grab_set()
        self._on_done = on_done
        self.columnconfigure(0, weight=1)

        tk.Label(self, text="InkHUD Firmware Builder — First-time setup",
                 bg=C_BG, fg=C_TEXT,
                 font=("Segoe UI", 11, "bold")).grid(
            row=0, column=0, pady=(18, 4), padx=24, sticky="w")
        tk.Label(self,
                 text="Downloading a private Python environment, Git, and PlatformIO (~150 MB).\n"
                      "This happens once — subsequent launches are instant.",
                 bg=C_BG, fg=C_MUTED, font=("Segoe UI", 9),
                 justify="left").grid(row=1, column=0, padx=24, pady=(0, 10), sticky="w")

        # Log pane
        log_wrap = tk.Frame(self, bg=C_BORDER, padx=1, pady=1)
        log_wrap.grid(row=2, column=0, padx=24, sticky="ew")
        log_wrap.columnconfigure(0, weight=1)
        self._log_text = tk.Text(
            log_wrap, background=C_PANEL, foreground=C_TEXT,
            font=("Consolas", 8), relief="flat", height=10,
            wrap="word",
        )
        log_sb = ttk.Scrollbar(log_wrap, orient="vertical", command=self._log_text.yview)
        self._log_text.configure(yscrollcommand=log_sb.set)
        self._log_text.grid(row=0, column=0, sticky="ew")
        log_sb.grid(row=0, column=1, sticky="ns")
        self._log_text.tag_configure("ok",   foreground=C_SUCCESS)
        self._log_text.tag_configure("warn", foreground=C_WARN)
        self._log_text.tag_configure("fail", foreground=C_FAIL)
        self._log_text.tag_configure("step", foreground=C_ACCENT, font=("Consolas", 8, "bold"))

        # Progress bar
        self._bar = ttk.Progressbar(self, style="TProgressbar",
                                    mode="determinate", maximum=1)
        self._bar.grid(row=3, column=0, padx=24, sticky="ew", pady=(10, 4))

        self._status_var = tk.StringVar(value="Starting…")
        tk.Label(self, textvariable=self._status_var, bg=C_BG, fg=C_MUTED,
                 font=("Segoe UI", 8), anchor="w", justify="left").grid(
            row=4, column=0, padx=24, pady=(0, 16), sticky="ew")

        self.after(200, self._start)

    def _write(self, msg: str, tag: str = ""):
        """Must be called on the main thread only."""
        self._log_text.insert("end", msg + "\n", tag)
        self._log_text.see("end")
        # Truncate: an unwrapped long line here would stretch the dialog off-screen.
        short = msg if len(msg) <= 90 else msg[:87] + "…"
        self._status_var.set(short)

    def _start(self):
        def log(msg, tag=""):
            # after() is safe to call from any thread; callback runs on main thread
            self.after(0, lambda m=msg, t=tag: self._write(m, t))

        def progress(frac, label=None):
            self.after(0, lambda f=frac: self._bar.configure(value=f))
            if label:
                self.after(0, lambda l=label: self._status_var.set(l))

        def run():
            result = setup_pio(log, progress)
            self.after(0, lambda: self._finish(result))

        threading.Thread(target=run, daemon=True).start()

    def _finish(self, result):
        self.grab_release()
        self.destroy()
        self._on_done(result is True, result if result is not True else None)


# ── Main app ───────────────────────────────────────────────────────────────

class BuilderApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("InkHUD Firmware Builder")
        self.configure(background=C_BG)
        self.resizable(True, True)
        self.minsize(680, 520)

        self._build_thread: threading.Thread | None = None
        self._cancel_flag = threading.Event()
        self._pio_proc: subprocess.Popen | None = None
        self._log_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._selected_target: dict | None = None
        self._firmware_building = False
        self._target_request_id = 0
        self._targets_loading = False
        self._targets_ref = None
        self._discovery_threads = []
        self._discovery_stopped = False

        self._configure_styles()
        self._build_ui()
        self._poll_log()
        self._refresh_ports()

        self.after(200, self._check_first_run)
        self.after(300, self._refresh_releases)

    def _check_first_run(self):
        if not pio_ready():
            self._build_btn.configure(state="disabled")
            self._upload_btn.configure(state="disabled")
            SetupDialog(self, self._on_setup_done)

    def _on_setup_done(self, ok: bool, error: str | None = None):
        if ok:
            self._build_btn.configure(state="normal")
            self._upload_btn.configure(state="normal")
            self._update_setup_status()
            self._emit("PlatformIO ready. Select a target and MapTile.h to begin.", "ok")
        else:
            detail = f"\n\nError: {error}" if error else ""
            self._emit(f"Setup failed: {error or 'unknown error'}", "fail")
            messagebox.showerror("Setup failed",
                                 f"Could not install PlatformIO.{detail}\n\n"
                                 "Check your internet connection and restart the app.")

    # ── Styles ────────────────────────────────────────────────────────────

    def _configure_styles(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure(".", font=("Segoe UI", 9),
                    background=C_BG, foreground=C_TEXT,
                    bordercolor=C_BORDER, relief="flat")
        s.configure("TFrame", background=C_BG)
        s.configure("Panel.TFrame", background=C_PANEL)
        s.configure("TLabel", background=C_BG, foreground=C_TEXT)
        s.configure("Muted.TLabel", background=C_BG, foreground=C_MUTED)
        s.configure("Head.TLabel", background=C_PANEL, foreground=C_TEXT,
                    font=("Segoe UI", 9, "bold"))
        s.configure("TEntry", fieldbackground=C_PANEL, foreground=C_TEXT,
                    insertcolor=C_TEXT, bordercolor=C_BORDER)
        s.configure("TCombobox", fieldbackground=C_PANEL, foreground=C_TEXT,
                    selectbackground=C_PANEL, selectforeground=C_TEXT,
                    arrowcolor=C_MUTED, bordercolor=C_BORDER)
        s.map("TCombobox", fieldbackground=[("readonly", C_PANEL)])
        s.configure("TScrollbar", background=C_BTN, troughcolor=C_PANEL,
                    bordercolor=C_BORDER, arrowcolor=C_MUTED)
        s.configure("TProgressbar", troughcolor=C_PANEL, background=C_ACCENT)
        s.configure("TCheckbutton", background=C_PANEL, foreground=C_TEXT,
                    indicatorcolor=C_BTN, focuscolor=C_PANEL)
        s.map("TCheckbutton", indicatorcolor=[("selected", C_ACCENT)])

    # ── UI ────────────────────────────────────────────────────────────────

    def _build_ui(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(5, weight=1)

        # Top panel: MapTile.h + setup status
        top = ttk.Frame(self, style="Panel.TFrame", padding=10)
        top.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 4))
        top.columnconfigure(1, weight=1)

        ttk.Label(top, text="MapTile.h", style="Head.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, 10))
        _TILE_PLACEHOLDER = "Generate MapTile.h from the EinkMapTiles tool, then browse here…"
        self._tile_entry = ttk.Entry(top, foreground=C_MUTED)
        self._tile_entry.insert(0, _TILE_PLACEHOLDER)
        self._tile_entry.grid(row=0, column=1, sticky="ew")

        def _tile_focus_in(_e):
            if self._tile_entry.get() == _TILE_PLACEHOLDER:
                self._tile_entry.delete(0, "end")
                self._tile_entry.configure(foreground=C_TEXT)
        def _tile_focus_out(_e):
            if not self._tile_entry.get().strip():
                self._tile_entry.configure(foreground=C_MUTED)
                self._tile_entry.insert(0, _TILE_PLACEHOLDER)
        self._tile_entry.bind("<FocusIn>", _tile_focus_in)
        self._tile_entry.bind("<FocusOut>", _tile_focus_out)
        self._btn(top, "Browse…", self._browse_tile).grid(row=0, column=2, padx=(6, 0))

        # Firmware repo info row
        fw_info = tk.Frame(top, bg=C_PANEL)
        fw_info.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        fw_info.columnconfigure(2, weight=1)
        tk.Label(fw_info, text="Firmware version", bg=C_PANEL, fg=C_MUTED,
                 font=("Segoe UI", 9, "bold")).grid(row=0, column=0, sticky="w", padx=(0, 10))
        self._branch_var = tk.StringVar(value=FIRMWARE_BRANCH)
        self._firmware_choices = {"develop": "develop", "master": "master"}
        for release in load_cached_releases(RELEASE_CACHE):
            self._firmware_choices[release_label(release)] = release["tag_name"]
        self._branch_combo = ttk.Combobox(fw_info, textvariable=self._branch_var,
                                    values=list(self._firmware_choices),
                                    state="readonly", width=34)
        self._branch_combo.grid(row=0, column=1, padx=(0, 10), sticky="w")
        self._branch_combo.bind("<<ComboboxSelected>>", self._on_firmware_selection)
        self._release_refresh = self._btn(fw_info, "Refresh releases", self._refresh_releases, small=True)
        self._release_refresh.grid(row=0, column=2, sticky="w")
        self._releases_loading = False
        self._release_status = tk.StringVar(value="Only map-compatible releases are listed; Alpha/Beta channels are labelled.")
        tk.Label(fw_info, textvariable=self._release_status, bg=C_PANEL, fg=C_MUTED,
                 font=("Segoe UI", 8), wraplength=630, justify="left").grid(row=2, column=0, columnspan=3, sticky="w")
        self._fw_status_var = tk.StringVar(value="")
        tk.Label(fw_info, textvariable=self._fw_status_var, bg=C_PANEL, fg=C_MUTED,
                 font=("Segoe UI", 8), wraplength=630, justify="left").grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))
        self._update_fw_status()

        # Setup status row
        setup_row = tk.Frame(top, bg=C_PANEL)
        setup_row.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        setup_row.columnconfigure(0, weight=1)
        self._setup_status = tk.Label(setup_row, text="", bg=C_PANEL, fg=C_MUTED,
                                      font=("Segoe UI", 8))
        self._setup_status.grid(row=0, column=0, sticky="w")
        self._clean_btn = self._btn(setup_row, "Clean all", self._clean_setup, small=True)
        self._clean_btn.grid(row=0, column=1)
        self._update_setup_status()

        # Device selection — single grouped dropdown
        dev_frame = ttk.Frame(self, style="Panel.TFrame", padding=(10, 10))
        dev_frame.grid(row=1, column=0, sticky="ew", padx=10, pady=4)
        dev_frame.columnconfigure(1, weight=1)

        ttk.Label(dev_frame, text="Target device", style="Head.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, 10))

        self._combo_targets = {}
        self._device_var = tk.StringVar()
        self._device_combo = ttk.Combobox(dev_frame, textvariable=self._device_var,
                                          values=[], state="readonly", width=48)
        self._device_combo.grid(row=0, column=1, sticky="ew")
        self._device_combo.bind("<<ComboboxSelected>>", self._on_device_select)
        self._target_status = tk.StringVar(value="Devices load automatically from the selected firmware version.")
        tk.Label(dev_frame, textvariable=self._target_status, bg=C_PANEL, fg=C_MUTED,
                 font=("Segoe UI", 8), wraplength=630, justify="left").grid(row=1, column=0, columnspan=2, sticky="w", pady=(5, 0))

        # Flash options
        flash_frame = ttk.Frame(self, style="Panel.TFrame", padding=(10, 8))
        flash_frame.grid(row=2, column=0, sticky="ew", padx=10, pady=(0, 4))
        flash_frame.columnconfigure(1, weight=1)
        flash_frame.columnconfigure(3, weight=2)

        self._upload_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(flash_frame, text="Flash after build",
                        variable=self._upload_var,
                        command=self._on_upload_toggle).grid(row=0, column=0, sticky="w")

        self._port_label = ttk.Label(flash_frame, text="COM port", style="Head.TLabel")
        self._port_label.grid(row=0, column=2, sticky="e", padx=(20, 6))
        self._port_var = tk.StringVar()
        self._port_combo = ttk.Combobox(flash_frame, textvariable=self._port_var,
                                        state="readonly", width=38)
        self._port_combo.grid(row=0, column=3, sticky="ew")
        self._refresh_btn = self._btn(flash_frame, "↻", self._refresh_ports, small=True)
        self._refresh_btn.grid(row=0, column=4, padx=(6, 0))

        # Actions
        actions = ttk.Frame(self, padding=(10, 4))
        actions.grid(row=3, column=0, sticky="ew")
        actions.columnconfigure(3, weight=1)

        self._build_btn = self._btn(actions, "⬡  Build", self._start_build, accent=True)
        self._build_btn.grid(row=0, column=0)
        self._upload_btn = self._btn(actions, "⬆  Upload", self._start_upload)
        self._upload_btn.grid(row=0, column=1, padx=(8, 0))
        self._cancel_btn = self._btn(actions, "Cancel", self._cancel_build)
        self._cancel_btn.grid(row=0, column=2, padx=(8, 0))
        self._cancel_btn.configure(state="disabled")
        self._status_var = tk.StringVar(value="Ready.")
        ttk.Label(actions, textvariable=self._status_var,
                  style="Muted.TLabel").grid(row=0, column=3, sticky="e")

        self._progress = ttk.Progressbar(self, mode="indeterminate")
        self._progress.grid(row=4, column=0, sticky="ew", padx=10, pady=(0, 2))
        self._progress.grid_remove()

        # Log
        log_frame = ttk.Frame(self, padding=(10, 4, 10, 10))
        log_frame.grid(row=5, column=0, sticky="nsew")
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)

        self._log = tk.Text(
            log_frame, background=C_PANEL, foreground=C_TEXT,
            insertbackground=C_TEXT, relief="flat", wrap="word",
            font=("Consolas", 8), state="disabled", height=10,
        )
        self._log.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(log_frame, orient="vertical", command=self._log.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self._log.configure(yscrollcommand=sb.set)
        self._log.tag_configure("ok",    foreground=C_SUCCESS)
        self._log.tag_configure("fail",  foreground=C_FAIL)
        self._log.tag_configure("head",  foreground=C_ACCENT)
        self._log.tag_configure("muted", foreground=C_MUTED)
        self._log.tag_configure("warn",  foreground=C_WARN)

    # ── Helpers ───────────────────────────────────────────────────────────

    def _btn(self, parent, text, cmd, accent=False, small=False, **kw):
        bg    = C_ACCENT if accent else C_BTN
        hover = "#0d9488" if accent else C_BTN_HV
        fg    = C_BG if accent else C_TEXT
        pad   = (5, 2) if small else (14, 6)
        b = tk.Button(parent, text=text, command=cmd,
                      background=bg, foreground=fg,
                      activebackground=hover, activeforeground=fg,
                      relief="flat", bd=0, padx=pad[0], pady=pad[1],
                      cursor="hand2", **kw)
        b.bind("<Enter>", lambda _e, b=b: b.configure(background=hover))
        b.bind("<Leave>", lambda _e, b=b: b.configure(background=bg))
        return b

    def _emit(self, msg: str, tag: str = ""):
        self._log_queue.put((msg, tag))

    def _poll_log(self):
        try:
            while True:
                msg, tag = self._log_queue.get_nowait()
                self._log.configure(state="normal")
                self._log.insert("end", msg + "\n", tag)
                self._log.see("end")
                self._log.configure(state="disabled")
        except queue.Empty:
            pass
        self.after(80, self._poll_log)

    def _browse_tile(self):
        p = filedialog.askopenfilename(
            title="Select MapTile.h",
            filetypes=[("C header", "*.h"), ("All files", "*.*")])
        if p:
            self._tile_entry.configure(foreground=C_TEXT)
            self._tile_entry.delete(0, "end")
            self._tile_entry.insert(0, p)
            self._tile_var.set(p)

    def _update_fw_status(self):
        branch = self._branch_var.get() if hasattr(self, "_branch_var") else FIRMWARE_BRANCH
        if (FIRMWARE_DIR / ".git").exists():
            try:
                result = subprocess.run(
                    [resolve_git_exe(), "-C", str(FIRMWARE_DIR), "log", "-1", "--format=%h %s"],
                    capture_output=True, text=True, timeout=5,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                commit = result.stdout.strip() if result.returncode == 0 else "unknown"
                self._fw_status_var.set(f"Selected: {branch}. Cached checkout: {commit}")
            except Exception:
                self._fw_status_var.set(f"meshtastic/firmware ({branch})")
        else:
            self._fw_status_var.set("Will clone meshtastic/firmware before first build")

    def _refresh_releases(self):
        if self._releases_loading or self._discovery_stopped:
            return
        self._refresh_targets()
        self._releases_loading = True
        self._release_refresh.configure(state="disabled")
        self._release_status.set("Checking published releases for map support…")

        def run():
            try:
                releases = fetch_map_releases()
                try:
                    save_cached_releases(RELEASE_CACHE, releases)
                except OSError:
                    pass  # A read-only cache must not hide a valid online result.
                self.after(0, lambda r=releases: self._releases_ready(r))
            except Exception as exc:
                self.after(0, lambda error=str(exc): self._releases_ready(None, error))
        self._start_discovery_thread(run)

    def _start_discovery_thread(self, run):
        self._discovery_threads = [t for t in self._discovery_threads if t.is_alive()]
        thread = threading.Thread(target=run, daemon=True)
        self._discovery_threads.append(thread)
        thread.start()

    def _releases_ready(self, releases, error=None):
        if self._discovery_stopped:
            return
        if self._firmware_building:
            self.after(500, lambda: self._releases_ready(releases, error))
            return
        self._releases_loading = False
        # Do not change the selection or available refs during an active build.
        if self._build_btn["state"] != "disabled":
            self._release_refresh.configure(state="normal")
        if releases is None:
            self._release_status.set("Release refresh unavailable; using cached choices. Try Refresh releases again.")
            self._emit(f"Could not refresh firmware releases: {error}", "warn")
            return
        self._firmware_choices = {"develop": "develop", "master": "master"}
        self._firmware_choices.update({release_label(r): r["tag_name"] for r in releases})
        self._branch_combo.configure(values=list(self._firmware_choices))
        if self._branch_var.get() not in self._firmware_choices:
            self._branch_var.set("")
            self._fw_status_var.set("Previous release is no longer available; select another firmware version.")
            self._refresh_targets()
        self._release_status.set(f"{len(releases)} map-compatible releases. Revoked versions excluded; Alpha/Beta channels labelled.")

    def _on_firmware_selection(self, _event=None):
        self._update_fw_status()
        self._refresh_targets()

    def _set_targets(self, targets, preferred_env=None):
        values = []
        self._combo_targets = {}
        for chip, title, symbol in (("esp32s3", "ESP32-S3", "●"), ("nrf52840", "nRF52840", "◆")):
            group = [t for t in targets if t["chip"] == chip]
            if not group:
                continue
            values.append(f"─ {title} ──────────────────────────────")
            for target in group:
                label = f"  {symbol} {target['label']} [{target['env']}]"
                values.append(label)
                self._combo_targets[label] = target
        self._device_combo.configure(values=values)
        selected = next((label for label, target in self._combo_targets.items()
                         if target["env"] == preferred_env), "")
        self._device_var.set(selected)
        self._selected_target = self._combo_targets.get(selected)

    def _refresh_targets(self):
        if self._discovery_stopped:
            return
        ref = self._firmware_choices.get(self._branch_var.get())
        preferred = self._selected_target["env"] if self._selected_target else None
        self._target_request_id += 1
        request_id = self._target_request_id
        self._targets_ref = None
        self._targets_loading = bool(ref)
        self._set_targets(load_cached_targets(TARGET_CACHE, ref) if ref else [], preferred)
        if not ref:
            self._target_status.set("Select a firmware version to load its devices.")
            return
        self._device_combo.configure(state="disabled")
        self._target_status.set(f"Checking InkHUD devices in {ref}…")
        def run():
            try:
                targets = fetch_targets(ref, TARGET_CACHE)
                self.after(0, lambda: self._targets_ready(request_id, ref, targets, preferred))
            except Exception as exc:
                self.after(0, lambda error=str(exc): self._targets_ready(request_id, ref, None, preferred, error))
        self._start_discovery_thread(run)

    def _targets_ready(self, request_id, ref, targets, preferred_env=None, error=None):
        if getattr(self, "_discovery_stopped", False) or request_id != self._target_request_id:
            return  # A slower response for the previous selection must not replace this list.
        self._targets_loading = False
        self._targets_ref = ref
        if targets is None:
            targets = load_cached_targets(TARGET_CACHE, ref)
            self._target_status.set(f"Device refresh unavailable; {len(targets)} cached devices for {ref}. Use Refresh releases to retry.")
            self._emit(f"Could not refresh devices for {ref}: {error}", "warn")
        else:
            self._target_status.set(f"{len(targets)} InkHUD devices in {ref}. Updates automatically with firmware selection.")
        self._set_targets(targets, preferred_env)
        self._device_combo.configure(state="readonly")

    def _update_setup_status(self):
        if pio_ready():
            size_mb = sum(
                f.stat().st_size
                for d in (TOOLS_DIR, CORE_DIR)
                for f in d.rglob("*") if f.is_file()
            ) / 1e6
            self._setup_status.configure(
                text=f"PlatformIO installed  ({size_mb:.0f} MB in {APP_DATA})",
                fg=C_MUTED,
            )
            self._clean_btn.configure(state="normal")
        else:
            self._setup_status.configure(
                text="PlatformIO not installed — will download automatically.",
                fg=C_WARN,
            )
            self._clean_btn.configure(state="disabled")

    def _clean_setup(self):
        msg = (
            f"Remove everything this app installed — Python, Git, PlatformIO,\n"
            f"the firmware clone, and the toolchain cache?\n\n"
            f"  {APP_DATA}\n\n"
            "This app installs nothing outside that folder — nothing is\n"
            "registered with Windows, so deleting it removes 100% of what\n"
            "this app added to your system. Everything will be re-downloaded\n"
            "on next build."
        )
        if not messagebox.askyesno("Clean all", msg):
            return
        if self._firmware_building or any(t.is_alive() for t in self._discovery_threads):
            self._emit("Wait for the build or release/device refresh to finish before cleaning.", "warn")
            return
        self._discovery_stopped = True
        try:
            _force_rmtree(APP_DATA)
        except Exception as exc:
            self._discovery_stopped = False
            messagebox.showerror("Error", f"Could not remove {APP_DATA}:\n{exc}")
            return
        self._build_btn.configure(state="disabled")
        self._branch_combo.configure(state="disabled")
        self._device_combo.configure(state="disabled")
        self._release_refresh.configure(state="disabled")
        self._emit("Cleaned. Restart the app to re-install.", "warn")
        self._update_setup_status()
        self._update_fw_status()

    def _on_device_select(self, _event=None):
        val = self._device_var.get()
        if val.startswith("─"):
            # Header row selected — revert to previous target label or clear
            prev = self._selected_target
            self._device_var.set(
                next((k for k, v in self._combo_targets.items() if v == prev), "")
            )
            return
        self._selected_target = self._combo_targets.get(val)

    def _on_upload_toggle(self):
        pass

    def _selected_port(self) -> str:
        """Return the raw COM port string (e.g. 'COM4') for the current dropdown selection."""
        label = self._port_var.get().strip()
        return getattr(self, "_port_map", {}).get(label, label)

    def _refresh_ports(self):
        try:
            import serial.tools.list_ports
            infos = serial.tools.list_ports.comports()
        except ImportError:
            infos = []
        # Build "COM4 — Device Name" labels; store mapping back to raw port
        self._port_map: dict[str, str] = {}
        labels = []
        for p in sorted(infos, key=lambda x: x.device):
            desc = p.description or p.device
            # Skip Bluetooth serial ports — they can't flash firmware and only clutter
            # the list. Windows exposes them as "Standard Serial over Bluetooth link"
            # with a BTHENUM hardware id.
            hwid = (getattr(p, "hwid", "") or "").upper()
            if "bluetooth" in desc.lower() or "BTHENUM" in hwid:
                continue
            # Strip redundant port name that some drivers repeat in description
            if p.device.lower() in desc.lower():
                label = desc
            else:
                label = f"{p.device} — {desc}"
            self._port_map[label] = p.device
            labels.append(label)
        self._port_combo["values"] = labels
        if labels and not self._port_var.get():
            self._port_var.set(labels[0])

    # ── Firmware repo ─────────────────────────────────────────────────────

    def _sync_firmware(self, firmware_ref=None) -> bool:
        """Clone or pull the firmware repo. Returns True on success."""
        if not git_available():
            self._emit("Error: bundled Git is missing. Restart the app to reinstall it.", "fail")
            return False

        branch = firmware_ref or self._firmware_choices.get(self._branch_var.get())
        if not branch:
            self._emit("Select a firmware version before building.", "fail")
            return False

        if not (FIRMWARE_DIR / ".git").exists():
            self._emit(f"Cloning meshtastic/firmware ({branch})…", "head")
            self._emit("This may take a few minutes on first use.", "muted")
            # Leftovers from an interrupted clone or a partial "Clean all" make
            # git refuse with "destination path already exists".
            if FIRMWARE_DIR.exists():
                self._emit("Removing leftover non-repo firmware folder…", "warn")
                _force_rmtree(FIRMWARE_DIR)
                if FIRMWARE_DIR.exists():
                    self._emit(f"Could not remove {FIRMWARE_DIR} — close anything "
                               "using it (Explorer, editors, antivirus) and retry.", "fail")
                    return False
            rc = self._run_git([
                "clone", "--depth=1", "--branch", branch,
                "--recurse-submodules", "--shallow-submodules",
                FIRMWARE_REPO, str(FIRMWARE_DIR),
            ], cwd=APP_DATA)
        else:
            self._emit(f"Updating meshtastic/firmware ({branch})…", "head")
            rc = self._run_git(
                ["fetch", "--depth=1", "origin", ("refs/heads/" if branch in {"develop", "master"} else "refs/tags/") + branch],
                cwd=FIRMWARE_DIR,
            )
            if rc == 0:
                rc = self._run_git(
                    ["reset", "--hard", "FETCH_HEAD"],
                    cwd=FIRMWARE_DIR,
                )
            if rc == 0:
                rc = self._run_git(
                    ["submodule", "update", "--init", "--recursive", "--depth=1"],
                    cwd=FIRMWARE_DIR,
                )
            if rc != 0:
                # Repo is corrupt or from a different remote — wipe and re-clone
                self._emit("Repo damaged, re-cloning from scratch…", "warn")
                _force_rmtree(FIRMWARE_DIR)
                rc = self._run_git([
                    "clone", "--depth=1", "--branch", branch,
                    "--recurse-submodules", "--shallow-submodules",
                    FIRMWARE_REPO, str(FIRMWARE_DIR),
                ], cwd=APP_DATA)

        if rc == 0:
            self.after(0, self._update_fw_status)
        return rc == 0

    def _run_git(self, args: list[str], cwd: Path) -> int:
        cwd.mkdir(parents=True, exist_ok=True)
        try:
            proc = subprocess.Popen(
                [resolve_git_exe()] + args, cwd=cwd,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            for line in proc.stdout:
                line = line.rstrip()
                if line:
                    self._emit(f"  {line}", "muted")
                if self._cancel_flag.is_set():
                    proc.terminate()
                    return -1
            proc.wait()
            return proc.returncode
        except Exception as exc:
            self._emit(f"git error: {exc}", "fail")
            return -1

    # ── Build ─────────────────────────────────────────────────────────────

    def _start_build(self):
        _PLACEHOLDER = "Generate MapTile.h from the EinkMapTiles tool, then browse here…"
        tile = self._tile_entry.get().strip()
        if tile == _PLACEHOLDER:
            tile = ""
        if tile and not Path(tile).exists():
            messagebox.showwarning("Missing file", f"MapTile.h not found:\n{tile}")
            return
        tile_src = Path(tile).resolve() if tile else None
        if self._targets_loading or self._targets_ref != self._firmware_choices.get(self._branch_var.get()):
            messagebox.showwarning("Devices loading", "Wait for the selected firmware's device list, then select a target.")
            return
        if self._selected_target is None:
            messagebox.showwarning("No target", "Select a target device.")
            return

        firmware_ref = self._firmware_choices.get(self._branch_var.get())
        if not firmware_ref:
            messagebox.showwarning("Firmware version", "Select a compatible firmware release or branch.")
            return

        do_upload = self._upload_var.get()
        port = self._selected_port() if do_upload else None
        if do_upload and not port:
            messagebox.showwarning("No port", "Select a COM port to flash to.")
            return

        if not pio_ready():
            messagebox.showerror("Not ready", "PlatformIO setup incomplete. Restart the app.")
            return

        target  = self._selected_target
        out_dir = tile_src.parent / "firmware_builds" if tile_src else APP_DATA / "firmware_builds"
        log_dir = out_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)

        self._kill_pio()
        self._cancel_flag.clear()
        self._firmware_building = True
        self._build_btn.configure(state="disabled")
        self._branch_combo.configure(state="disabled")
        self._device_combo.configure(state="disabled")
        self._release_refresh.configure(state="disabled")
        self._upload_btn.configure(state="disabled")
        self._cancel_btn.configure(state="normal")
        self._progress.grid()
        self._progress.start(12)
        action = "Building + Flashing" if port else "Building"
        self._status_var.set(f"{action} {target['label']}…")

        self._log.configure(state="normal")
        self._log.delete("1.0", "end")
        self._log.configure(state="disabled")

        threading.Thread(
            target=self._run_build,
            args=(tile_src, target, port, out_dir, log_dir, firmware_ref),
            daemon=True,
        ).start()

    def _start_upload(self):
        """Flash a previously built .bin file without rebuilding."""
        port = self._selected_port()
        if not port:
            messagebox.showerror("No port", "Select a COM port to upload to.")
            return

        # Let user pick a .bin file, defaulting to the output folder
        target = self._selected_target
        default_dir = str(APP_DATA / "firmware_builds")
        bin_path = filedialog.askopenfilename(
            title="Select firmware .bin to upload",
            initialdir=default_dir,
            filetypes=[("Binary files", "*.bin"), ("All files", "*.*")],
        )
        if not bin_path:
            return

        self._cancel_flag.clear()
        self._build_btn.configure(state="disabled")
        self._upload_btn.configure(state="disabled")
        self._cancel_btn.configure(state="normal")
        self._progress.grid()
        self._progress.start(12)
        self._status_var.set(f"Uploading to {port}…")
        self._log.configure(state="normal")
        self._log.delete("1.0", "end")
        self._log.configure(state="disabled")

        # Infer chip: use selected target if available, else read mt.json, else auto-detect
        chip = target["chip"] if target else None
        if not chip:
            import json as _j
            p = Path(bin_path)
            mt = p.with_suffix(".mt.json")
            if not mt.exists():
                hits = list(p.parent.glob("*.mt.json"))
                mt = hits[0] if hits else None
            if mt:
                try:
                    chip = _j.loads(mt.read_text()).get("mcu", "auto")
                except Exception:
                    chip = "auto"
            else:
                chip = "auto"

        threading.Thread(
            target=self._run_upload,
            args=(Path(bin_path), port, chip),
            daemon=True,
        ).start()

    def _run_upload(self, bin_file: Path, port: str, chip: str):
        import json as _json

        self._emit(f"Uploading {bin_file.name} → {port}", "head")

        if chip == "nrf52840":
            self._emit("nRF52 devices use UF2 drag-and-drop flashing.", "warn")
            self._emit("Double-tap reset to enter bootloader, then copy the .uf2 file to the drive.", "warn")
            candidates = list(bin_file.parent.glob("*.uf2"))
            if candidates:
                self._emit(f"UF2 file: {candidates[0]}", "muted")
            self.after(0, self._build_done, True)
            return

        # Resolve what to actually flash.
        # Meshtastic produces a .factory.bin (merged: bootloader+partitions+app at 0x0).
        # If user picked the regular .bin, look for the matching .factory.bin alongside it.
        # Fall back to the mt.json partition table if available.
        flash_file = bin_file
        flash_addr = "0x0"

        if not bin_file.name.endswith(".factory.bin"):
            # Look for a .factory.bin with the same stem in the same folder
            factory = bin_file.with_name(bin_file.name.replace(".bin", ".factory.bin"))
            if not factory.exists():
                # Search the build dir for any .factory.bin
                candidates = list(bin_file.parent.glob("*.factory.bin"))
                factory = candidates[0] if candidates else None

            if factory and factory.exists():
                self._emit(f"Using factory image: {factory.name}", "muted")
                flash_file = factory
                flash_addr = "0x0"
            else:
                # Read .mt.json to find the correct offset for the app partition
                mt_json = bin_file.with_suffix(".mt.json")
                if not mt_json.exists():
                    candidates = list(bin_file.parent.glob("*.mt.json"))
                    mt_json = candidates[0] if candidates else None
                if mt_json:
                    try:
                        meta = _json.loads(mt_json.read_text())
                        for part in meta.get("part", []):
                            if part.get("name") == "app0":
                                flash_addr = part["offset"]
                                break
                    except Exception:
                        flash_addr = "0x10000"
                else:
                    flash_addr = "0x10000"
                self._emit(f"No factory image found — flashing app at {flash_addr}", "warn")

        # Determine chip arg for esptool (auto = let esptool detect)
        chip_map = {"esp32s3": "esp32s3", "esp32": "esp32", "auto": "auto"}
        chip_arg = chip_map.get(chip, "auto")

        cmd = [
            str(PYTHON_EXE), "-m", "esptool",
            "--chip", chip_arg,
            "--port", port,
            "--baud", "921600",
            "--before", "default_reset",
            "--after", "hard_reset",
            "write_flash", "-z",
            flash_addr, str(flash_file),
        ]
        self._emit(f"esptool {' '.join(cmd[5:])}", "muted")

        try:
            flash_env = {**os.environ, "PYTHONNOUSERSITE": "1"}
            flash_env.pop("PYTHONPATH", None)
            proc = subprocess.Popen(
                cmd, env=flash_env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            for line in proc.stdout:
                line = line.rstrip()
                if line:
                    self._emit(line, "muted")
                if self._cancel_flag.is_set():
                    proc.terminate()
                    self.after(0, self._build_done, False)
                    return
            proc.wait()
            if proc.returncode == 0:
                self._emit("✓ Upload complete", "ok")
                self.after(0, self._build_done, True)
            else:
                self._emit("✗ Upload failed", "fail")
                self.after(0, self._build_done, False)
        except Exception as exc:
            self._emit(f"Error: {exc}", "fail")
            self.after(0, self._build_done, False)

    def _cancel_build(self):
        self._cancel_flag.set()
        self._kill_pio()
        self._cancel_btn.configure(state="disabled")
        self._status_var.set("Cancelling…")

    def _run_build(self, tile_src, target, upload_port, out_dir, log_dir, firmware_ref):
        env = target["env"]

        # 1. Sync firmware repo
        self._emit(f"Firmware version: {firmware_ref}", "head")
        if not self._sync_firmware(firmware_ref):
            self._emit("Aborting — could not sync firmware repo.", "fail")
            self.after(0, self._build_done, False)
            return

        if self._cancel_flag.is_set():
            self.after(0, self._build_done, False)
            return

        fw_root = FIRMWARE_DIR

        # Check before replacing the stock header, which is part of the format check.
        if not checkout_supports_maps(fw_root):
            self._emit(f"{firmware_ref} does not support our InkHUD map tiles. Choose another version.", "fail")
            self.after(0, self._build_done, False)
            return
        if not checkout_supports_target(fw_root, env):
            self._emit(f"{target['label']} is not available in {firmware_ref}. Choose a newer release or develop.", "fail")
            self.after(0, self._build_done, False)
            return

        # 2. Install MapTile.h (optional)
        if tile_src:
            dest = fw_root / MAPTILE_DEST
            dest.parent.mkdir(parents=True, exist_ok=True)
            self._emit(f"Installing MapTile.h → {MAPTILE_DEST}", "muted")
            shutil.copy2(tile_src, dest)
        else:
            self._emit("No MapTile.h provided — building with existing repo file.", "warn")

        # 3. Build (and optionally flash) in a single pio run invocation.
        # Using two separate pio run calls would rebuild from scratch each time
        # because BUILD_EPOCH changes between invocations and invalidates SCons cache.
        self._emit(f"\nBuilding: {target['label']}", "head")
        self._emit(f"Env: {env}", "muted")
        if target["chip"] == "esp32s3":
            self._emit("Note: first build downloads ESP32 toolchain (~500 MB) if not cached.", "warn")
        else:
            self._emit("Note: first build downloads nRF52 toolchain (~300 MB) if not cached.", "warn")

        log_file = log_dir / f"{env}.log"
        t0 = time.time()

        pio_args = ["-e", env]
        if upload_port:
            self._emit(f"Will flash to {upload_port} after build.", "muted")
            self.after(0, lambda: self._status_var.set(f"Building + Flashing {target['label']}…"))
            pio_args += ["-t", "upload", f"--upload-port={upload_port}"]

        rc = self._run_pio(pio_args, fw_root, log_file)
        elapsed = time.time() - t0

        if rc != 0:
            label = "Build + Flash" if upload_port else "Build"
            self._emit(f"\n✗ {label} failed ({elapsed:.0f}s) — see {log_file}", "fail")
            self._tail_log(log_file)
            self.after(0, self._build_done, False)
            return

        if upload_port:
            self._emit(f"\n✓ Build + Flash complete ({elapsed:.0f}s)", "ok")
        else:
            self._emit(f"\n✓ Build succeeded ({elapsed:.0f}s)", "ok")

        out_dir.mkdir(exist_ok=True)
        for pattern in ("*.bin", "*.uf2", "*.hex", "*.mt.json"):
            for f in (fw_root / ".pio" / "build" / env).glob(pattern):
                dst = out_dir / f"{env}_{firmware_ref}_{f.name}"
                shutil.copy2(f, dst)
                self._emit(f"Saved: {dst.name}", "muted")

        self.after(0, self._build_done, True)

    def _fix_espidf_pyyaml(self) -> bool:
        """Install pyyaml into any .espidf-* venvs under CORE_DIR/penv if missing."""
        pio_penv = CORE_DIR / "penv"
        if not pio_penv.is_dir():
            return False
        fixed = False
        for venv in pio_penv.glob(".espidf-*"):
            py = venv / "Scripts" / "python.exe"
            if not py.exists():
                continue
            # Check if pyyaml is already present
            check = subprocess.run(
                [str(py), "-c", "import yaml"],
                creationflags=subprocess.CREATE_NO_WINDOW,
                capture_output=True,
            )
            if check.returncode == 0:
                continue
            self._emit(f"Auto-fixing: installing pyyaml into {venv.name}…", "warn")
            # Bootstrap pip if missing, then install pyyaml
            subprocess.run(
                [str(py), "-c", "import ensurepip; ensurepip.bootstrap()"],
                creationflags=subprocess.CREATE_NO_WINDOW,
                capture_output=True,
            )
            subprocess.run(
                [str(py), "-m", "pip", "install", "pyyaml", "-q"],
                creationflags=subprocess.CREATE_NO_WINDOW,
                capture_output=True,
            )
            self._emit(f"  pyyaml installed into {venv.name}", "ok")
            fixed = True
        return fixed

    def _kill_pio(self):
        """Kill the running PlatformIO process tree (terminates esptool children too)."""
        proc = self._pio_proc
        if proc and proc.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except Exception:
                proc.terminate()
        self._pio_proc = None

    def _run_pio(self, extra_args: list[str], cwd: Path, log_file: Path) -> int:
        cmd = [str(PYTHON_EXE), "-m", "platformio", "run"] + extra_args
        pio_env = os.environ.copy()
        pio_env["PYTHONIOENCODING"] = "utf-8"
        pio_env["PYTHONUTF8"] = "1"
        # Ignore %APPDATA%\Python\...\site-packages: an ambient user-level
        # platformio there would shadow the one bundled with this app.
        pio_env["PYTHONNOUSERSITE"] = "1"
        pio_env.pop("PYTHONPATH", None)
        pio_env.pop("PYTHONUSERBASE", None)
        pio_env["PLATFORMIO_CORE_DIR"] = str(CORE_DIR)
        # idf_tools.py refuses to install esptool if it sees MSYSTEM (Git Bash/MSYS2)
        # in the environment, even on a native Windows Python. Strip it so builds
        # succeed regardless of what shell launched this app.
        for var in ("MSYSTEM", "MSYSTEM_PREFIX", "MSYSTEM_CHOST", "MSYSTEM_CARCH"):
            pio_env.pop(var, None)
        for attempt in range(2):
            try:
                with open(log_file, "w", encoding="utf-8") as fh:
                    proc = subprocess.Popen(
                        cmd, cwd=cwd, env=pio_env,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True, encoding="utf-8", errors="replace",
                        creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
                    )
                    self._pio_proc = proc
                    log_lines = []
                    for line in proc.stdout:
                        line = line.rstrip()
                        fh.write(line + "\n")
                        fh.flush()
                        log_lines.append(line)
                        if line:
                            self._emit(line, "muted")
                        if self._cancel_flag.is_set():
                            self._kill_pio()
                            return -1
                    proc.wait()
                    self._pio_proc = None
                if proc.returncode != 0 and attempt == 0:
                    # Check for missing pyyaml in espidf venv
                    log_text = "\n".join(log_lines)
                    if "from yaml import" in log_text or "No module named 'yaml'" in log_text:
                        if self._fix_espidf_pyyaml():
                            self._emit("Retrying build after pyyaml fix…", "warn")
                            continue
                return proc.returncode
            except Exception as exc:
                self._emit(f"Error: {exc}", "fail")
                return -1
        return proc.returncode

    def _tail_log(self, log_file: Path, lines: int = 25):
        try:
            text = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
            for line in text[-lines:]:
                self._emit(f"  {line}", "fail")
        except Exception:
            pass

    def _build_done(self, success: bool):
        self._firmware_building = False
        self._build_btn.configure(state="normal")
        self._branch_combo.configure(state="readonly")
        self._device_combo.configure(state="disabled" if self._targets_loading else "readonly")
        self._release_refresh.configure(state="disabled" if self._releases_loading else "normal")
        self._upload_btn.configure(state="normal")
        self._cancel_btn.configure(state="disabled")
        self._progress.stop()
        self._progress.grid_remove()
        self._status_var.set("Done." if success else "Failed — check log.")


def main():
    app = BuilderApp()
    app.mainloop()


if __name__ == "__main__":
    main()
