from __future__ import annotations

import io
import hashlib
import json
import lz4.block
import math
import queue
import re
import struct
import threading
import time
import tkinter as tk
from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import redirect_stdout
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any

from . import core as cli
from .tutorial import Tutorial, should_show_tutorial


DEFAULT_OUTPUT_BASE = Path.home() / "Downloads" / "EinkMapTiles"
DESKTOP_RATE_LIMIT_SECONDS = 0.05
DESKTOP_TILE_LAYOUT = "inkhud-dev"
INKHUD_DEFAULT_BRIGHTNESS = 0.96
INKHUD_DEFAULT_CONTRAST = 0.96
MIN_PREVIEW_ZOOM = 2
MAX_PREVIEW_ZOOM = cli.TOPO_MAX_DETAIL_ZOOM
# Extra margin (px) rendered beyond the visible viewport on every side, so a drag
# reveals real map content instead of blank canvas until it exceeds this buffer.
PREVIEW_PAD_PX = 256
PREVIEW_CACHE_TILES = 192
INKHUD_TILE_CACHE_SIZE = 512
INKHUD_SIZE_WORKERS = 4
NAVIGATION_PREVIEW_DELAY_MS = 20
NORMAL_PREVIEW_MAX_ZOOM = cli.OPENFREEMAP_MAX_DETAIL_ZOOM
ELEMENT_LABELS = {
    "land": "Land",
    "water": "Water",
    "roads": "Roads",
    "highways": "Highways",
    "paths": "Paths",
    "buildings": "Buildings",
    "boundaries": "Boundaries",
    "labels": "Labels",
    "pois": "POI",
    "transit": "Transit",
}
USGS_TOPO_TEMPLATE = "https://basemap.nationalmap.gov/arcgis/rest/services/USGSTopo/MapServer/tile/{z}/{y}/{x}"
USGS_TOPO_MAX_ZOOM = 16

SOURCES = {
    "openfreemap-vector": {
        "label": "OpenFreeMap open vector tiles",
        "help": "Default open vector source. The app renders preview and export tiles locally.",
        "url_template": None,
        "max_zoom": MAX_PREVIEW_ZOOM,
    },
    "usgs-topo": {
        "label": "USGS National Map Topo (US only)",
        "help": "Public domain pre-rendered topo tiles from the USGS National Map. US coverage only.",
        "url_template": USGS_TOPO_TEMPLATE,
        "max_zoom": USGS_TOPO_MAX_ZOOM,
    },
}
DEFAULT_SOURCE_NAME = SOURCES["openfreemap-vector"]["label"]
DEFAULT_SOURCE_HELP = SOURCES["openfreemap-vector"]["help"]



class QueueWriter(io.TextIOBase):
    def __init__(self, messages: queue.Queue[str]) -> None:
        self.messages = messages

    def write(self, text: str) -> int:
        if text:
            self.messages.put(text)
        return len(text)

    def flush(self) -> None:
        return None


def _hex_to_rgb(h: str) -> tuple:
    h = h.lstrip("#")
    return tuple(int(h[i:i+2], 16) for i in (0, 2, 4))


class ToggleSwitch(tk.Canvas):
    """Pill-shaped on/off toggle — PIL-rendered at 3× for smooth anti-aliased edges."""
    W, H, S = 42, 24, 3   # display size and supersampling scale

    def __init__(self, parent, variable: tk.BooleanVar, command=None, bg: str = "#1e293b"):
        super().__init__(parent, width=self.W, height=self.H,
                         background=bg, highlightthickness=1, highlightbackground=bg,
                         highlightcolor="#14b8a6", borderwidth=0, cursor="hand2", takefocus=True)
        self._var = variable
        self._cmd = command
        self._bg = bg
        self._photo = None
        self._var.trace_add("write", lambda *_: self.redraw())
        self.bind("<ButtonRelease-1>", self._toggle)
        self.bind("<space>", self._toggle)
        self.bind("<Return>", self._toggle)
        self.redraw()

    def _toggle(self, _e=None):
        if str(self.cget("state")) == "disabled":
            return "break"
        self._var.set(not self._var.get())
        if self._cmd:
            self._cmd()
        return "break"

    def redraw(self):
        from PIL import Image as _Image, ImageDraw, ImageTk
        s = self.S
        W, H = self.W * s, self.H * s
        on = bool(self._var.get())
        track = "#475569" if str(self.cget("state")) == "disabled" else ("#14b8a6" if on else "#334155")
        img = _Image.new("RGBA", (W, H), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        r = H // 2
        d.ellipse([0, 0, H - 1, H - 1], fill=track)
        d.ellipse([W - H, 0, W - 1, H - 1], fill=track)
        d.rectangle([r, 0, W - r, H], fill=track)
        pad = 4 * s
        tx = W - H + pad if on else pad
        d.ellipse([tx, pad, tx + H - pad * 2 - 1, H - pad - 1], fill="white")
        out = img.resize((self.W, self.H), _Image.LANCZOS)
        bg_img = _Image.new("RGBA", (self.W, self.H), _hex_to_rgb(self._bg) + (255,))
        final = _Image.alpha_composite(bg_img, out)
        self._photo = ImageTk.PhotoImage(final)
        self.delete("all")
        self.create_image(0, 0, image=self._photo, anchor="nw")


class PillSlider(tk.Canvas):
    """Pill-track slider — PIL-rendered at 3× for smooth anti-aliased edges."""
    H = 24
    TH = 6   # track thickness
    S = 3    # supersampling scale

    def __init__(self, parent, variable: tk.DoubleVar, from_: float, to: float,
                 command=None, bg: str = "#1e293b"):
        super().__init__(parent, height=self.H, width=80, background=bg,
                         highlightthickness=0, borderwidth=0, cursor="hand2")
        self._var = variable
        self._from = from_
        self._to = to
        self._cmd = command
        self._bg = bg
        self._photo = None
        self._dragging = False
        self._var.trace_add("write", lambda *_: self.redraw())
        self.bind("<Configure>", lambda _e: self.redraw())
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)

    def _frac(self):
        span = self._to - self._from
        return max(0.0, min(1.0, (self._var.get() - self._from) / span)) if span else 0.0

    def _set_from_x(self, x):
        w = max(self.winfo_width(), 1)
        pad = self.H // 2
        frac = max(0.0, min(1.0, (x - pad) / max(1, w - pad * 2)))
        self._var.set(round(self._from + frac * (self._to - self._from), 4))
        if self._cmd:
            self._cmd(self._var.get())

    def _on_press(self, e): self._dragging = True; self._set_from_x(e.x)
    def _on_drag(self, e):
        if self._dragging: self._set_from_x(e.x)
    def _on_release(self, e): self._dragging = False

    def redraw(self):
        from PIL import Image as _Image, ImageDraw, ImageTk
        s = self.S
        w = max(self.winfo_width(), 100)
        W, H = w * s, self.H * s
        th = self.TH * s
        pad = (self.H // 2) * s
        ty = H // 2
        frac = self._frac()
        fill_x = int(pad + frac * (W - pad * 2))

        img = _Image.new("RGBA", (W, H), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        # background track
        r = th // 2
        d.ellipse([pad - r, ty - r, pad + r, ty + r], fill="#334155")
        d.ellipse([W - pad - r, ty - r, W - pad + r, ty + r], fill="#334155")
        d.rectangle([pad, ty - r, W - pad, ty + r], fill="#334155")
        # filled track
        if fill_x > pad:
            d.ellipse([pad - r, ty - r, pad + r, ty + r], fill="#14b8a6")
            d.ellipse([fill_x - r, ty - r, fill_x + r, ty + r], fill="#14b8a6")
            d.rectangle([pad, ty - r, fill_x, ty + r], fill="#14b8a6")
        # thumb
        tr = (self.H // 2 - 2) * s
        d.ellipse([fill_x - tr, ty - tr, fill_x + tr, ty + tr], fill="white", outline="#14b8a6", width=s * 2)

        out = img.resize((w, self.H), _Image.LANCZOS)
        bg_rgb = _hex_to_rgb(self._bg) + (255,)
        bg_img = _Image.new("RGBA", (w, self.H), bg_rgb)
        final = _Image.alpha_composite(bg_img, out)
        self._photo = ImageTk.PhotoImage(final)
        self.delete("all")
        self.create_image(0, 0, image=self._photo, anchor="nw")


class RoundedButton(tk.Canvas):
    def __init__(
        self,
        parent: tk.Misc,
        text: str,
        command,
        background: str,
        foreground: str,
        activebackground: str,
        border: str,
        min_width: int,
        height: int,
        font: tuple[str, int, str] | tuple[str, int],
    ) -> None:
        try:
            parent_background = str(parent.cget("background"))  # type: ignore[attr-defined]
        except tk.TclError:
            parent_background = "#ffffff"
        super().__init__(
            parent,
            width=min_width,
            height=height,
            background=parent_background,
            highlightthickness=0,
            borderwidth=0,
            cursor="hand2",
        )
        self.button_text = text
        self.command = command
        self.fill = background
        self.foreground = foreground
        self.active_fill = activebackground
        self.border = border
        self.min_width = min_width
        self.button_height = height
        self.button_font = font
        self.state = "normal"
        self.is_hovered = False
        self.bind("<Configure>", lambda _event: self.redraw())
        self.bind("<Enter>", self.on_enter)
        self.bind("<Leave>", self.on_leave)
        self.bind("<ButtonRelease-1>", self.on_click)
        self.redraw()

    def configure(self, cnf=None, **kwargs):  # type: ignore[override]
        if "state" in kwargs:
            self.state = kwargs.pop("state")
        if "text" in kwargs:
            self.button_text = kwargs.pop("text")
        result = super().configure(cnf or {}, **kwargs)
        self.redraw()
        return result

    config = configure

    def on_enter(self, _event) -> None:
        self.is_hovered = True
        self.redraw()

    def on_leave(self, _event) -> None:
        self.is_hovered = False
        self.redraw()

    def on_click(self, _event) -> None:
        if self.state != "disabled" and self.command:
            self.command()

    def redraw(self) -> None:
        self.delete("all")
        width = max(self.winfo_width(), self.min_width)
        height = max(self.winfo_height(), self.button_height)
        radius = min(8, height // 2)
        fill = self.active_fill if self.is_hovered and self.state != "disabled" else self.fill
        text_fill = self.foreground if self.state != "disabled" else "#475569"
        if self.state == "disabled":
            fill = "#1e293b"
        self.round_rect(1, 1, width - 2, height - 2, radius, fill=fill, outline=self.border)
        self.create_text(width / 2, height / 2, text=self.button_text, fill=text_fill, font=self.button_font)

    def round_rect(self, x1: int, y1: int, x2: int, y2: int, radius: int, **kwargs) -> None:
        points = [
            x1 + radius,
            y1,
            x2 - radius,
            y1,
            x2,
            y1,
            x2,
            y1 + radius,
            x2,
            y2 - radius,
            x2,
            y2,
            x2 - radius,
            y2,
            x1 + radius,
            y2,
            x1,
            y2,
            x1,
            y2 - radius,
            x1,
            y1 + radius,
            x1,
            y1,
        ]
        self.create_polygon(points, smooth=True, splinesteps=12, **kwargs)


class DesktopApp(tk.Tk):
    INKHUD_LZ4_MODE = "high_compression"
    INKHUD_LZ4_LEVEL = 12
    INKHUD_TILE_LAYOUT_SPARSE = 0
    INKHUD_TILE_LAYOUT_GRID = 1
    INKHUD_TILE_KIND_LZ4 = 0
    INKHUD_TILE_KIND_WHITE = 1
    INKHUD_TILE_KIND_BLACK = 2

    def __init__(self) -> None:
        super().__init__()
        self.title("E-ink Map Tiles")
        self.geometry("1220x760")
        self.minsize(900, 560)
        self._apply_dark_titlebar()

        self.messages: queue.Queue[str] = queue.Queue()
        self.export_thread: threading.Thread | None = None
        self.preview_thread: threading.Thread | None = None
        self.preview_cancel = threading.Event()
        self.preview_executor = ThreadPoolExecutor(max_workers=12, thread_name_prefix="preview-tile")
        self.inkhud_size_executor = ThreadPoolExecutor(max_workers=INKHUD_SIZE_WORKERS, thread_name_prefix="tile-size")
        self.preview_results: queue.SimpleQueue = queue.SimpleQueue()
        self.preview_prefetch_cancel = threading.Event()
        self.preview_prefetch_after_id: str | None = None
        self._drag_image_origin = (-PREVIEW_PAD_PX, -PREVIEW_PAD_PX)
        self._drag_overlay_offset = (0, 0)
        self.last_output: Path | None = None
        self.preview_image: tk.PhotoImage | None = None
        self.map_center_lat = 39.5
        self.map_center_lon = -98.35
        self.map_zoom = 4
        self.map_drag_start: tuple[int, int] | None = None
        self.map_drag_center: tuple[float, float] | None = None
        self._wheel_zoom_anchor: tuple[int, int] | None = None
        self._wheel_zoom_reset_id: str | None = None
        self._last_drag_overlay_redraw = 0.0
        self._inkhud_coverage_items: list[tuple[int, int]] = []
        self.preview_render_id = 0
        self.preview_after_id: str | None = None
        self._inkhud_bytes_per_tile: int | None = None
        self._inkhud_sample_after_id: str | None = None
        self._inkhud_sample_job_key: tuple | None = None
        self._inkhud_sample_cancel: "threading.Event | None" = None
        self._inkhud_size_progress = (0, 0)
        self._inkhud_size_error = False
        self.inkhud_tile_cache: OrderedDict[tuple, bytes] = OrderedDict()
        self.inkhud_omit_zooms: set[int] = set()
        # Per-zoom grid overrides (e.g. {15: 4} to give z15 a 4x4 grid). Zooms
        # absent here use the global "inkhud_grid" value. When all active zooms
        # resolve to the same grid the export stays in the compact GRID layout;
        # when they differ it falls back to the SPARSE layout (per-tile origins).
        self.inkhud_zoom_grids: dict[int, int] = {}
        self._inkhud_custom_expanded: bool = False
        self.preview_rendered_width: int = 0
        self.preview_rendered_height: int = 0
        self.live_update_after_id: str | None = None
        self.preview_tile_cache: OrderedDict[tuple, Any] = OrderedDict()
        self.preview_processed_cache: OrderedDict[tuple, Any] = OrderedDict()
        self.preview_cache_lock = threading.Lock()
        self.export_total = 0
        self.collapsible_sections: dict[str, dict[str, Any]] = {}
        self.threshold_widgets: list[tk.Widget] = []
        self.threshold_grid_options: dict[tk.Widget, dict[str, Any]] = {}
        self.applying_style_preset = False
        self.syncing_view_bounds = False
        self.applying_mode_defaults = False
        self.brightness_user_changed = False
        self.contrast_user_changed = False
        self.inkhud2_selected_tiles: dict[int, set[tuple[int, int]]] = {}
        self.markers: list[dict] = []  # [{"lat", "lon", "icon", "min_zoom", "max_zoom"}]
        self.marker_placing = False
        self._editing_marker_index: int | None = None
        self._dragging_marker: bool = False
        self._suppress_marker_field_trace: bool = False
        self._icon_cache: dict[str, Any] = {}
        self._marker_photo_refs: list[Any] = []
        self.geojson_layers: list[dict] = []  # [{"name", "path", "visible", "show_labels", "primitives"}]
        self._geojson_label_photo_refs: list[Any] = []
        self._geojson_label_cache: dict[tuple[str, int], Any] = {}

        self._tutorial = None
        self.vars = self.make_vars()
        self.configure_styles()
        self.build_ui()
        self.update_mode_sensitive_controls()
        self.update_elements_state()
        self.bind_live_controls()
        self.sync_view_area(update_estimate=False)
        self.estimate_tiles()
        self.update_inkhud_flash_bars()
        self.after(700, self.refresh_preview)
        self.after(1000, self._maybe_show_tutorial)
        self.poll_messages()
        self.poll_preview_results()

    def destroy(self) -> None:
        if self._tutorial is not None:
            self._tutorial.close()
        self.preview_cancel.set()
        if self._inkhud_sample_cancel is not None:
            self._inkhud_sample_cancel.set()
        self.preview_prefetch_cancel.set()
        self.preview_executor.shutdown(wait=False, cancel_futures=True)
        self.inkhud_size_executor.shutdown(wait=False, cancel_futures=True)
        super().destroy()

    def make_vars(self) -> dict[str, tk.Variable]:
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        variables: dict[str, tk.Variable] = {
            "source": tk.StringVar(value="openfreemap-vector"),
            "source_help": tk.StringVar(value=DEFAULT_SOURCE_HELP),
            "url": tk.StringVar(value=cli.OPENFREEMAP_VECTOR_TEMPLATE),
            "permission": tk.BooleanVar(value=True),
            "west": tk.StringVar(value="-125.000000"),
            "south": tk.StringVar(value="24.000000"),
            "east": tk.StringVar(value="-66.000000"),
            "north": tk.StringVar(value="50.000000"),
            "search_query": tk.StringVar(value=""),
            "center_lat": tk.StringVar(value="39.500000"),
            "center_lon": tk.StringVar(value="-98.350000"),
            "radius_km": tk.StringVar(value="1500"),
            "min_zoom": tk.StringVar(value="4"),
            "max_zoom": tk.StringVar(value="8"),
            "style": tk.StringVar(value=cli.DEFAULT_STYLE),
            "mode": tk.StringVar(value="inkhud"),
            "compact_nrf": tk.BooleanVar(value=False),
            "brightness": tk.DoubleVar(value=cli.DEFAULT_BRIGHTNESS),
            "contrast": tk.DoubleVar(value=cli.DEFAULT_CONTRAST),
            "threshold": tk.DoubleVar(value=cli.DEFAULT_THRESHOLD),
            "output": tk.StringVar(value=str(DEFAULT_OUTPUT_BASE / f"osm-eink-{timestamp}")),
            "tile_count": tk.StringVar(value="Estimate: not calculated"),
            "progress_text": tk.StringVar(value="No export running"),
            "progress_value": tk.DoubleVar(value=0),
            "brightness_text": tk.StringVar(value=f"{cli.DEFAULT_BRIGHTNESS:.2f}"),
            "contrast_text": tk.StringVar(value=f"{cli.DEFAULT_CONTRAST:.2f}"),
            "threshold_text": tk.StringVar(value=f"{cli.DEFAULT_THRESHOLD:.0f}"),
            "collapse_map_source": tk.BooleanVar(value=False),
            "collapse_area": tk.BooleanVar(value=False),
            "collapse_export_settings": tk.BooleanVar(value=True),
            "collapse_map_elements": tk.BooleanVar(value=True),
            "show_inkhud_coverage": tk.BooleanVar(value=True),
            "inkhud_grid": tk.StringVar(value="4x4"),
            "marker_icon": tk.StringVar(value="parking"),
            "marker_min_zoom": tk.StringVar(value="14"),
            "marker_max_zoom": tk.StringVar(value="16"),
            "geojson_label_min_zoom": tk.StringVar(value="15"),
            "geojson_label_max_zoom": tk.StringVar(value="16"),
            "marker_label_text": tk.StringVar(value=""),
            "marker_label_font_size": tk.StringVar(value="12"),
            "collapse_markers": tk.BooleanVar(value=True),
        }
        for element in cli.MAP_ELEMENTS:
            variables[f"element_{element}"] = tk.BooleanVar(value=element in cli.DEFAULT_INCLUDE_ELEMENTS)
        return variables

    def _apply_dark_titlebar(self) -> None:
        try:
            import ctypes
            hwnd = self.winfo_id()
            # DWMWA_USE_IMMERSIVE_DARK_MODE = 20 (Windows 10 20H1+)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(ctypes.c_int(1)), 4)
        except Exception:
            pass

    # ── Design tokens ─────────────────────────────────────────────────────────
    C_BG        = "#0f172a"   # sidebar dark navy
    C_PANEL     = "#1e293b"   # sidebar card / section bg
    C_CARD      = "#1e293b"   # inner card bg
    C_BORDER    = "#334155"   # subtle border
    C_TEXT      = "#f1f5f9"   # primary text on dark
    C_MUTED     = "#94a3b8"   # secondary/hint text on dark
    C_ACCENT    = "#14b8a6"   # teal primary
    C_ACCENT_HV = "#0d9488"   # teal hover
    C_BTN       = "#334155"   # default button bg
    C_BTN_HV    = "#475569"   # default button hover
    C_DANGER    = "#ef4444"   # delete / warning
    C_MAP_BG    = "#f8fafc"   # map panel background

    def configure_styles(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.configure(background=self.C_BG)
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure(".", font=("Segoe UI", 9), background=self.C_BG, foreground=self.C_TEXT)
        style.configure("TFrame", background=self.C_BG)
        style.configure("Panel.TFrame", background=self.C_BG)
        style.configure("Card.TFrame", background=self.C_PANEL)
        style.configure("TLabelframe", background=self.C_PANEL, bordercolor=self.C_BORDER, relief="solid")
        style.configure("TLabelframe.Label", background=self.C_BG, foreground=self.C_TEXT, font=("Segoe UI", 10, "bold"))
        style.configure("TLabel", background=self.C_PANEL, foreground=self.C_TEXT, font=("Segoe UI", 9))
        style.configure("Shell.TLabel", background=self.C_BG, foreground=self.C_MUTED)
        style.configure("Title.TLabel", background=self.C_BG, foreground=self.C_TEXT, font=("Segoe UI", 15, "bold"))
        style.configure("Section.TLabel", background=self.C_PANEL, foreground=self.C_TEXT, font=("Segoe UI", 9, "bold"))
        style.configure("Hint.TLabel", background=self.C_PANEL, foreground=self.C_MUTED, wraplength=330)
        style.configure("MapHint.TLabel", background=self.C_MAP_BG, foreground="#475569", wraplength=620)
        style.configure("Accent.TButton", font=("Segoe UI", 10, "bold"))
        # Inputs
        style.configure("TEntry", fieldbackground=self.C_BTN, foreground=self.C_TEXT,
                        insertcolor=self.C_TEXT, bordercolor=self.C_BORDER, lightcolor=self.C_BORDER,
                        darkcolor=self.C_BORDER, relief="flat", padding=(6, 4))
        style.map("TEntry", fieldbackground=[("focus", self.C_BTN)],
                  bordercolor=[("focus", self.C_ACCENT)])
        style.configure("TSpinbox", fieldbackground=self.C_BTN, foreground=self.C_TEXT,
                        bordercolor=self.C_BORDER, arrowcolor=self.C_MUTED,
                        lightcolor=self.C_BORDER, darkcolor=self.C_BORDER, padding=(4, 3))
        style.configure("TCombobox", fieldbackground=self.C_BTN, foreground=self.C_TEXT,
                        selectbackground=self.C_BTN, selectforeground=self.C_TEXT,
                        bordercolor=self.C_BORDER, arrowcolor=self.C_MUTED,
                        lightcolor=self.C_BORDER, darkcolor=self.C_BORDER, padding=(6, 4))
        style.map("TCombobox",
                  fieldbackground=[("readonly", self.C_BTN), ("focus", self.C_BTN)],
                  bordercolor=[("focus", self.C_ACCENT)])
        # Checkbutton
        style.configure("TCheckbutton", background=self.C_PANEL, foreground=self.C_TEXT,
                        indicatorcolor=self.C_BG, indicatorrelief="flat")
        style.map("TCheckbutton",
                  background=[("active", self.C_PANEL)],
                  indicatorcolor=[("selected", self.C_ACCENT), ("!selected", self.C_BTN)])
        # Scale
        style.configure("TScale", background=self.C_PANEL, troughcolor=self.C_BTN,
                        slidercolor=self.C_ACCENT, bordercolor=self.C_BORDER)
        # Scrollbar
        style.configure("TScrollbar", background=self.C_BTN, troughcolor=self.C_PANEL,
                        bordercolor=self.C_BORDER, arrowcolor=self.C_MUTED)
        style.map("TScrollbar", background=[("active", self.C_BTN_HV)])

    def section_frame(self, parent: tk.Misc, title: str, hint: str = "") -> tk.Frame:
        frame = tk.Frame(parent, background=self.C_PANEL,
                         highlightbackground=self.C_BORDER, highlightthickness=1, borderwidth=0)
        frame.columnconfigure(0, weight=1)
        hdr = tk.Frame(frame, background=self.C_PANEL)
        hdr.grid(row=0, column=0, sticky="ew")
        hdr.columnconfigure(2, weight=1)
        accent = tk.Frame(hdr, background=self.C_ACCENT, width=3)
        accent.grid(row=0, column=0, sticky="ns", padx=(0, 8), pady=2)
        ttk.Label(hdr, text=title, style="Section.TLabel").grid(row=0, column=1, sticky="w", pady=(8, 6))
        if hint:
            ttk.Label(hdr, text=f"— {hint}", style="Hint.TLabel").grid(row=0, column=2, sticky="w", padx=(4, 0), pady=(8, 6))
        return frame

    def _add_section_hint(self, frame: tk.Frame, text: str) -> None:
        header = frame.winfo_children()[0]
        header.columnconfigure(2, weight=0)
        header.columnconfigure(3, weight=1)
        ttk.Label(header, text=f"— {text}", style="Hint.TLabel").grid(row=0, column=3, sticky="w", padx=(4, 0), pady=(7, 5))

    def collapsible_section(self, parent: tk.Misc, title: str, variable_name: str) -> tuple[tk.Frame, ttk.Frame]:
        frame = tk.Frame(parent, background=self.C_PANEL,
                         highlightbackground=self.C_BORDER, highlightthickness=1, borderwidth=0)
        frame.columnconfigure(0, weight=1)
        header = tk.Frame(frame, background=self.C_PANEL)
        header.grid(row=0, column=0, sticky="ew", pady=(2, 2))
        header.columnconfigure(2, weight=1)

        accent = tk.Frame(header, background=self.C_ACCENT, width=3)
        accent.grid(row=0, column=0, sticky="ns", padx=(0, 8), pady=2)

        expanded = bool(self.vars[variable_name].get())
        toggle = self.flat_button(header, "▾" if expanded else "▸", lambda: self.toggle_section(variable_name), width=2)
        toggle.grid(row=0, column=1, sticky="w", padx=(0, 4))
        ttk.Label(header, text=title, style="Section.TLabel").grid(row=0, column=2, sticky="w", pady=(7, 5))

        content = ttk.Frame(frame, style="Card.TFrame", padding=(12, 2, 12, 10))
        self.collapsible_sections[variable_name] = {"content": content, "toggle": toggle}
        if expanded:
            content.grid(row=1, column=0, sticky="ew")
        return frame, content

    def toggle_section(self, variable_name: str) -> None:
        self.vars[variable_name].set(not bool(self.vars[variable_name].get()))
        self.apply_section_state(variable_name)

    def apply_section_state(self, variable_name: str) -> None:
        section = self.collapsible_sections[variable_name]
        content = section["content"]
        toggle = section["toggle"]
        if bool(self.vars[variable_name].get()):
            content.grid(row=1, column=0, sticky="ew")
            toggle.configure(text="v")
        else:
            content.grid_remove()
            toggle.configure(text=">")
        if hasattr(self, "controls_canvas"):
            self.after_idle(lambda: self.controls_canvas.configure(scrollregion=self.controls_canvas.bbox("all")))

    def flat_button(self, parent: tk.Misc, text: str, command, primary: bool = False, width: int | None = None) -> tk.Button:
        bg     = self.C_ACCENT   if primary else self.C_BTN
        fg     = "#ffffff"       if primary else self.C_TEXT
        active = self.C_ACCENT_HV if primary else self.C_BTN_HV
        border = self.C_ACCENT   if primary else self.C_BORDER
        min_width = 28 if width else max(80, len(text) * 8 + 24)
        if width:
            min_width = max(28, width * 13 + 8)
        return RoundedButton(
            parent,
            text=text,
            command=command,
            background=bg,
            foreground=fg,
            activebackground=active,
            border=border,
            min_width=min_width,
            height=30,
            font=("Segoe UI", 9, "bold" if primary else "normal"),
        )

    def build_ui(self) -> None:
        root = ttk.Frame(self, padding=10)
        root.grid(row=0, column=0, sticky="nsew")
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)

        body = ttk.Frame(root)
        body.grid(row=0, column=0, sticky="nsew")
        body.columnconfigure(0, weight=3)
        body.columnconfigure(1, weight=0)
        body.rowconfigure(0, weight=1)

        preview_panel = tk.Frame(body, background=self.C_MAP_BG, bd=0)
        preview_panel.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        preview_panel.columnconfigure(0, weight=1)
        preview_panel.rowconfigure(0, weight=1)
        self.build_preview(preview_panel).grid(row=0, column=0, sticky="nsew")

        controls = self.build_scrollable_controls(body)
        controls.columnconfigure(0, weight=1)

        self.build_actions(controls).grid(row=0, column=0, sticky="ew", pady=(0, 6))
        self.build_source(controls).grid(row=1, column=0, sticky="ew", pady=(0, 6))
        self.build_area(controls).grid(row=2, column=0, sticky="ew", pady=(0, 6))
        self.build_settings(controls).grid(row=3, column=0, sticky="ew", pady=(0, 6))
        self.elements_outer, self.elements_content = self.build_elements(controls)
        self.elements_outer.grid(row=4, column=0, sticky="ew", pady=(0, 6))
        self.build_markers_section(controls).grid(row=5, column=0, sticky="ew", pady=(0, 6))
        self.tutorial_button = self.flat_button(controls, "See tutorial again", self.show_tutorial)
        self.tutorial_button.grid(row=6, column=0, sticky="ew", pady=(6, 12))
        self.tutorial_targets = {
            "search": [self.search_entry],
            "zoom": [self.zoom_range_entry_min, self.zoom_range_entry_max, self.inkhud2_zoom_frame],
            "grid": [self.grid_combo],
            "custom": [self.inkhud_custom_btn, self.inkhud_zoom_toggles_frame],
            "memory": [self.flash_bars_canvas],
            "compact": [self.compact_nrf_frame],
            "elements": [self.elements_content],
            "markers": [self.collapsible_sections["collapse_markers"]["content"]],
            "firmware": [self.inkhud_button],
            "sd": [self.inkhud_sd_button],
        }

    def _maybe_show_tutorial(self) -> None:
        if not should_show_tutorial():
            return
        if self.grab_current() is not None or self.state() == "iconic" or (self.export_thread and self.export_thread.is_alive()):
            self.after(1000, self._maybe_show_tutorial)
            return
        self.show_tutorial()

    def show_tutorial(self) -> None:
        if self._tutorial is not None:
            self._tutorial.window.lift()
            return
        self._tutorial = Tutorial(self)

    def bind_live_controls(self) -> None:
        preview_keys = ("mode", "brightness", "contrast", "threshold", "source", "url", "style", "compact_nrf")
        for key in preview_keys:
            self.vars[key].trace_add("write", lambda *_args: self.queue_live_update(preview=True, estimate=True))
        self.vars["brightness"].trace_add("write", lambda *_args: self.on_brightness_changed())
        self.vars["contrast"].trace_add("write", lambda *_args: self.on_contrast_changed())
        self.vars["threshold"].trace_add("write", lambda *_args: self.update_slider_labels())
        self.vars["mode"].trace_add("write", lambda *_args: self.update_mode_sensitive_controls())
        self.vars["mode"].trace_add("write", lambda *_args: self.update_inkhud_flash_bars())
        self.vars["mode"].trace_add("write", lambda *_args: self.draw_inkhud_coverage_overlay())
        self.vars["style"].trace_add("write", lambda *_args: self.apply_style_preset())
        for key in ("source", "style"):
            self.vars[key].trace_add("write", lambda *_args: self.update_compact_controls())

        export_keys = ("min_zoom", "max_zoom", "inkhud_grid")
        for key in export_keys:
            self.vars[key].trace_add("write", lambda *_args: self.queue_live_update(preview=False, estimate=True))
            self.vars[key].trace_add("write", lambda *_args: self.update_inkhud_flash_bars())
            self.vars[key].trace_add("write", lambda *_args: self.draw_inkhud_coverage_overlay())
        for key in ("min_zoom", "max_zoom"):
            self.vars[key].trace_add("write", lambda *_args: self._on_zoom_range_changed())
        # Refresh the per-zoom grid dropdowns' shown defaults when the global grid changes
        self.vars["inkhud_grid"].trace_add("write", lambda *_args: self._on_zoom_range_changed())

        area_keys = ("west", "south", "east", "north")
        for key in area_keys:
            self.vars[key].trace_add("write", lambda *_args: self.queue_live_update(preview=True, estimate=True))

        # When a placed marker is selected in the list, editing these fields updates
        # that marker live (visible zoom range, and label text/size for text markers).
        for key in ("marker_min_zoom", "marker_max_zoom", "marker_label_text", "marker_label_font_size"):
            self.vars[key].trace_add("write", lambda *_args: self._on_marker_field_changed())

        for element in cli.MAP_ELEMENTS:
            self.vars[f"element_{element}"].trace_add("write", lambda *_args: self.element_changed())

    def element_changed(self) -> None:
        if not self.applying_style_preset:
            self.queue_live_update(preview=True, estimate=True)

    def apply_style_preset(self) -> None:
        style = self.vars["style"].get()
        selected = cli.DEFAULT_TOPO_ELEMENTS if cli.is_topo_style(style) else cli.DEFAULT_INCLUDE_ELEMENTS
        self.map_zoom = min(self.map_zoom, self.max_preview_zoom_for_style(style))
        self.applying_style_preset = True
        try:
            for element in cli.MAP_ELEMENTS:
                self.vars[f"element_{element}"].set(element in selected)
        finally:
            self.applying_style_preset = False
        self.queue_live_update(preview=True, estimate=True)

    def queue_live_update(self, preview: bool, estimate: bool) -> None:
        if self.syncing_view_bounds:
            return
        if estimate and not self.applying_style_preset:
            self.update_inkhud_flash_bars()
        if self.live_update_after_id is not None:
            try:
                self.after_cancel(self.live_update_after_id)
            except tk.TclError:
                pass

        def run_update() -> None:
            self.live_update_after_id = None
            if estimate:
                self.estimate_tiles(show_errors=False)
            if preview:
                self.schedule_preview(delay_ms=180)

        self.live_update_after_id = self.after(250, run_update)

    def max_preview_zoom_for_style(self, style: str | None = None) -> int:
        source = self.vars["source"].get()
        if source != "openfreemap-vector":
            return SOURCES.get(source, {}).get("max_zoom", MAX_PREVIEW_ZOOM)
        style = self.vars["style"].get() if style is None else style
        return MAX_PREVIEW_ZOOM if cli.supports_vector_overzoom(style) else NORMAL_PREVIEW_MAX_ZOOM

    def update_slider_labels(self) -> None:
        self.vars["brightness_text"].set(f"{float(self.vars['brightness'].get()):.2f}")
        self.vars["contrast_text"].set(f"{float(self.vars['contrast'].get()):.2f}")
        if self.vars["mode"].get() == "mono":
            self.vars["threshold_text"].set(f"{float(self.vars['threshold'].get()):.0f}")
        else:
            self.vars["threshold_text"].set("")

    def on_brightness_changed(self) -> None:
        if not self.applying_mode_defaults:
            self.brightness_user_changed = True
        self.update_slider_labels()

    def on_contrast_changed(self) -> None:
        if not self.applying_mode_defaults:
            self.contrast_user_changed = True
        self.update_slider_labels()

    def should_apply_brightness_default(self) -> bool:
        return not self.brightness_user_changed

    def should_apply_contrast_default(self) -> bool:
        return not self.contrast_user_changed

    def apply_inkhud_defaults_if_unchanged(self) -> None:
        apply_brightness = self.should_apply_brightness_default()
        apply_contrast = self.should_apply_contrast_default()
        if not apply_brightness and not apply_contrast:
            return

        prev = self.applying_mode_defaults
        self.applying_mode_defaults = True
        try:
            if apply_brightness:
                self.vars["brightness"].set(INKHUD_DEFAULT_BRIGHTNESS)
                self.brightness_user_changed = False
            if apply_contrast:
                self.vars["contrast"].set(INKHUD_DEFAULT_CONTRAST)
                self.contrast_user_changed = False
        finally:
            self.applying_mode_defaults = prev
        self.update_slider_labels()

    def update_mode_sensitive_controls(self) -> None:
        mode = self.vars["mode"].get()
        visible = mode == "mono"
        for widget in self.threshold_widgets:
            if visible:
                widget.grid(**self.threshold_grid_options[widget])
            else:
                widget.grid_remove()
        # InkHUD / InkHUD2 mode: uncheck Land so water renders through (matches export behavior)
        if mode in ("inkhud", "inkhud2"):
            self.apply_inkhud_defaults_if_unchanged()
            self.vars["show_inkhud_coverage"].set(True)
            self.vars["element_land"].set(False)
            if not self.applying_mode_defaults:
                self.vars["min_zoom"].set("11")
                self.vars["max_zoom"].set("15")
        # InkHUD2: hide min/max zoom fields, show zoom checkboxes instead
        is_inkhud2 = mode == "inkhud2"
        for widget in getattr(self, "zoom_range_widgets", []):
            if is_inkhud2:
                widget.grid_remove()
            else:
                widget.grid()
        if hasattr(self, "inkhud2_zoom_frame"):
            if is_inkhud2:
                self.inkhud2_zoom_frame.grid()
                self.update_inkhud2_info()
            else:
                self.inkhud2_zoom_frame.grid_remove()
                self.map_canvas.delete("tile-selection", "tile-grid")
        # Show Grid row and Coverage toggle only in inkhud/inkhud2 mode
        is_inkhud = mode in ("inkhud", "inkhud2")
        self.update_compact_controls()
        if hasattr(self, "export_button"):
            self.export_button.grid_remove() if is_inkhud else self.export_button.grid()
        for widget in [getattr(self, w, None) for w in ("grid_label", "grid_combo")]:
            if widget:
                widget.grid() if is_inkhud else widget.grid_remove()
        if hasattr(self, "coverage_toggle"):
            self.coverage_toggle.master.grid() if is_inkhud else self.coverage_toggle.master.grid_remove()
        # Show Custom zoom button only in inkhud mode
        if hasattr(self, "inkhud_custom_btn"):
            if mode == "inkhud":
                self.inkhud_custom_btn.grid()
            else:
                self.inkhud_custom_btn.grid_remove()
                self._inkhud_custom_expanded = False
                if hasattr(self, "inkhud_zoom_toggles_frame"):
                    self.inkhud_zoom_toggles_frame.grid_remove()
                self.inkhud_omit_zooms.clear()
        # Show/hide and label the InkHUD export buttons
        if hasattr(self, "inkhud_button"):
            if is_inkhud:
                label = "⬡ Export for InkHUD2" if is_inkhud2 else "⬡ Export for InkHUD"
                self.inkhud_button.configure(text=label)
                self.inkhud_button.grid()
            else:
                self.inkhud_button.grid_remove()
        if hasattr(self, "inkhud_sd_button"):
            if is_inkhud:
                sd_label = "⬡ Export for InkHUD2 (SD Card)" if is_inkhud2 else "⬡ Export for InkHUD (SD Card)"
                self.inkhud_sd_button.configure(text=sd_label)
                self.inkhud_sd_button.grid()
            else:
                self.inkhud_sd_button.grid_remove()
        if hasattr(self, "flash_bars_canvas"):
            if mode in ("inkhud", "inkhud2"):
                self.flash_bars_canvas.grid()
            else:
                self.flash_bars_canvas.grid_remove()
        self.update_slider_labels()

    def update_compact_controls(self) -> None:
        if not hasattr(self, "compact_nrf_frame"):
            return
        ink = self.vars["mode"].get() in ("inkhud", "inkhud2")
        self.compact_nrf_frame.grid() if ink else self.compact_nrf_frame.grid_remove()
        available = self.vars["source"].get() == "openfreemap-vector"
        self.compact_nrf_toggle.configure(state="normal" if available else "disabled",
                                          cursor="hand2" if available else "arrow")
        self.compact_nrf_toggle.redraw()
        self.compact_nrf_hint.configure(text="Fit more tiles by hiding small roads and paths in overview zooms. Close-up detail stays."
                                       if available else "Unavailable for pre-rendered maps. Choose OpenFreeMap to reduce overview detail.")

    def update_inkhud2_info(self) -> None:
        if not hasattr(self, "inkhud2_zoom_frame"):
            return
        frame = self.inkhud2_zoom_frame
        for child in frame.winfo_children():
            child.destroy()

        total = sum(len(v) for v in self.inkhud2_selected_tiles.values())
        zoom_count = sum(1 for v in self.inkhud2_selected_tiles.values() if v)
        kb = total * 1500 // 1024  # ~1.5 KB/tile after LZ4 compression (est.)

        ttk.Label(frame, text="Click tiles on the map to select areas for export.", style="Hint.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w"
        )
        summary = f"{total} tile(s) across {zoom_count} zoom(s) — ~{kb} KB" if total else "No tiles selected."
        ttk.Label(frame, text=summary, style="Hint.TLabel").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(1, 4)
        )
        grid_label = f"Add {self.vars['inkhud_grid'].get()} here"
        self.flat_button(frame, grid_label, self._add_grid_tiles).grid(row=2, column=0, sticky="ew", padx=(0, 3))
        self.flat_button(frame, "Clear all", self._clear_inkhud2_tiles).grid(row=2, column=1, sticky="ew", padx=(3, 0))

    def build_scrollable_controls(self, parent: ttk.Frame) -> ttk.Frame:
        shell = ttk.Frame(parent, style="Panel.TFrame")
        shell.grid(row=0, column=1, sticky="nsew")
        shell.columnconfigure(0, weight=1)
        shell.rowconfigure(0, weight=1)

        canvas = tk.Canvas(shell, background=self.C_BG, highlightthickness=0, borderwidth=0, width=420)
        scrollbar = ttk.Scrollbar(shell, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")

        controls = ttk.Frame(canvas, style="Panel.TFrame", padding=(6, 6, 6, 6))
        window_id = canvas.create_window((0, 0), window=controls, anchor="nw")

        def resize_controls(_event=None) -> None:
            canvas.itemconfigure(window_id, width=canvas.winfo_width())
            canvas.configure(scrollregion=canvas.bbox("all"))

        controls.bind("<Configure>", resize_controls)
        canvas.bind("<Configure>", resize_controls)

        def wheel(event) -> None:
            canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        canvas.bind("<Enter>", lambda _event: canvas.bind_all("<MouseWheel>", wheel))
        canvas.bind("<Leave>", lambda _event: canvas.unbind_all("<MouseWheel>"))
        self.controls_canvas = canvas
        return controls

    def build_source(self, parent: ttk.Frame) -> ttk.LabelFrame:
        frame, content = self.collapsible_section(parent, "Map Source", "collapse_map_source")
        self._add_section_hint(frame, "where tile data comes from")
        content.columnconfigure(0, weight=1)

        source_combo = ttk.Combobox(
            content,
            values=[info["label"] for info in SOURCES.values()],
            state="readonly",
        )
        self.source_combo = source_combo
        source_combo.set(SOURCES[self.vars["source"].get()]["label"])
        source_combo.grid(row=0, column=0, sticky="ew", pady=(0, 2))

        def on_source_selected(_event):
            label = source_combo.get()
            key = next(k for k, v in SOURCES.items() if v["label"] == label)
            self.vars["source"].set(key)
            self.vars["source_help"].set(SOURCES[key]["help"])
            self.map_zoom = min(self.map_zoom, SOURCES[key]["max_zoom"])
            self.update_elements_state()
            self.queue_live_update(preview=True, estimate=True)

        source_combo.bind("<<ComboboxSelected>>", on_source_selected)

        ttk.Label(content, textvariable=self.vars["source_help"], style="Hint.TLabel").grid(row=1, column=0, sticky="ew", pady=(0, 4))

        perm_row = ttk.Frame(content, style="Card.TFrame")
        perm_row.grid(row=2, column=0, sticky="w", pady=(6, 0))
        ToggleSwitch(perm_row, variable=self.vars["permission"], bg=self.C_PANEL).grid(row=0, column=0, padx=(0, 8))
        ttk.Label(perm_row, text="I will keep required map attribution.", style="Hint.TLabel").grid(row=0, column=1, sticky="w")

        sep = ttk.Separator(content, orient="horizontal")
        sep.grid(row=3, column=0, sticky="ew", pady=(8, 6))

        ttk.Label(content, text="GeoJSON overlays", style="Section.TLabel").grid(row=4, column=0, sticky="w")
        self.flat_button(content, "Import GeoJSON...", self.import_geojson_layer).grid(row=5, column=0, sticky="ew", pady=(2, 4))
        ttk.Label(
            content,
            text="Points, lines, and polygons from a .geojson file are drawn on the map and baked into InkHUD exports.",
            style="Hint.TLabel",
        ).grid(row=6, column=0, sticky="ew", pady=(0, 4))

        self.geojson_list_frame = ttk.Frame(content, style="Card.TFrame")
        self.geojson_list_frame.grid(row=7, column=0, sticky="ew")
        self.geojson_list_frame.columnconfigure(0, weight=1)
        self.refresh_geojson_list()

        label_zoom_row = ttk.Frame(content, style="Card.TFrame")
        label_zoom_row.grid(row=8, column=0, sticky="ew", pady=(4, 2))
        ttk.Label(label_zoom_row, text="Show labels at zoom:").grid(row=0, column=0, sticky="w", padx=(0, 6))
        geojson_label_min_spin = ttk.Spinbox(
            label_zoom_row, textvariable=self.vars["geojson_label_min_zoom"], from_=0, to=20, width=4)
        geojson_label_min_spin.grid(row=0, column=1)
        ttk.Label(label_zoom_row, text="–").grid(row=0, column=2, padx=4)
        geojson_label_max_spin = ttk.Spinbox(
            label_zoom_row, textvariable=self.vars["geojson_label_max_zoom"], from_=0, to=20, width=4)
        geojson_label_max_spin.grid(row=0, column=3)
        for spin in (geojson_label_min_spin, geojson_label_max_spin):
            spin.bind("<KeyRelease>", lambda _e: self._on_geojson_label_zoom_range_changed())
            spin.bind("<<Increment>>", lambda _e: self._on_geojson_label_zoom_range_changed())
            spin.bind("<<Decrement>>", lambda _e: self._on_geojson_label_zoom_range_changed())
            spin.bind("<FocusOut>", lambda _e: self._on_geojson_label_zoom_range_changed())

        self.flat_button(content, "Fit view to GeoJSON extent", self.fit_view_to_geojson_extent).grid(
            row=9, column=0, sticky="ew", pady=(6, 2))
        self.flat_button(
            content, "Select same-box InkHUD2 tiles (Min–Max zoom)", self.select_inkhud2_tiles_for_geojson_area,
        ).grid(row=10, column=0, sticky="ew", pady=(2, 2))
        ttk.Label(
            content,
            text=(
                "\"Same-box\" only applies to the InkHUD2 (sparse tile) export mode — it selects exactly the "
                "tiles needed to cover the GeoJSON extent at every zoom in Min–Max zoom, so e.g. z15 and z16 "
                "show the same area. The classic InkHUD grid export uses a fixed N×N tile count per zoom "
                "(a firmware format constraint), so its area still shrinks as zoom increases."
            ),
            style="Hint.TLabel",
        ).grid(row=11, column=0, sticky="ew", pady=(0, 4))
        return frame

    def _on_geojson_label_zoom_range_changed(self) -> None:
        self.draw_geojson_overlay()
        self.queue_live_update(preview=True, estimate=True)

    def _geojson_combined_bbox(self, visible_only: bool = True) -> tuple[float, float, float, float] | None:
        lons: list[float] = []
        lats: list[float] = []
        for layer in self.geojson_layers:
            if visible_only and not layer["visible"]:
                continue
            for prim in layer["primitives"]:
                if prim["kind"] == "point":
                    lons.append(prim["lon"])
                    lats.append(prim["lat"])
                elif prim["kind"] == "line":
                    for lon, lat in prim["coords"]:
                        lons.append(lon)
                        lats.append(lat)
                elif prim["kind"] == "polygon":
                    for ring in prim["rings"]:
                        for lon, lat in ring:
                            lons.append(lon)
                            lats.append(lat)
        if not lons:
            return None
        return min(lons), min(lats), max(lons), max(lats)

    def fit_view_to_geojson_extent(self) -> None:
        bbox = self._geojson_combined_bbox()
        if bbox is None:
            messagebox.showinfo("No GeoJSON data", "Import a visible GeoJSON layer first.")
            return
        west, south, east, north = bbox
        self.map_center_lon = (west + east) / 2
        self.map_center_lat = (south + north) / 2
        span = max(east - west, north - south, 1e-6)
        zoom = max(MIN_PREVIEW_ZOOM, min(MAX_PREVIEW_ZOOM, int(math.log2(360 / span)) - 1))
        self.map_zoom = zoom
        self.vars["center_lat"].set(f"{self.map_center_lat:.6f}")
        self.vars["center_lon"].set(f"{self.map_center_lon:.6f}")
        self.sync_view_area()
        self.schedule_preview(delay_ms=250)

    def select_inkhud2_tiles_for_geojson_area(self) -> None:
        bbox = self._geojson_combined_bbox()
        if bbox is None:
            messagebox.showinfo("No GeoJSON data", "Import a visible GeoJSON layer first.")
            return
        west, south, east, north = bbox
        try:
            min_zoom = int(self.vars["min_zoom"].get())
            max_zoom = int(self.vars["max_zoom"].get())
        except ValueError:
            messagebox.showerror("Invalid zoom range", "Set valid Min zoom / Max zoom values in Export Settings first.")
            return
        if min_zoom > max_zoom:
            min_zoom, max_zoom = max_zoom, min_zoom
        cli_bbox = cli.BBox(west=west, south=south, east=east, north=north)
        per_zoom_tiles: dict[int, set[tuple[int, int]]] = {}
        for z in range(min_zoom, max_zoom + 1):
            tiles: set[tuple[int, int]] = set()
            for x_min, x_max, y_min, y_max in cli.tile_ranges_for_bbox(cli_bbox, z):
                for x in range(x_min, x_max + 1):
                    for y in range(y_min, y_max + 1):
                        tiles.add((x, y))
            per_zoom_tiles[z] = tiles
        projected_total = sum(
            len(self.inkhud2_selected_tiles.get(z, set()) | tiles) for z, tiles in per_zoom_tiles.items()
        )
        if projected_total > 4000:
            if not messagebox.askyesno(
                "Large tile selection",
                f"This selects {projected_total:,} tiles total across zooms {min_zoom}-{max_zoom} to cover "
                f"the same area at every zoom. Large exports take longer and use more flash. Continue?",
            ):
                return
        for z, tiles in per_zoom_tiles.items():
            self.inkhud2_selected_tiles.setdefault(z, set()).update(tiles)
        self.vars["mode"].set("inkhud2")
        self.update_mode_sensitive_controls()
        self.draw_tile_selection_overlay()
        self.draw_tile_grid_overlay()
        self.update_inkhud_flash_bars()
        self.update_inkhud2_info()
        self.queue_live_update(preview=True, estimate=True)

    def import_geojson_layer(self) -> None:
        paths = filedialog.askopenfilenames(
            title="Import GeoJSON",
            filetypes=[("GeoJSON files", "*.geojson *.json"), ("All files", "*.*")],
        )
        if not paths:
            return
        for path in paths:
            try:
                primitives = self._parse_geojson_file(path)
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("Import failed", f"{Path(path).name}: {exc}")
                continue
            if not primitives:
                messagebox.showwarning("Empty layer", f"{Path(path).name} contains no supported geometry.")
                continue
            has_labels = any(p.get("label") for p in primitives)
            self.geojson_layers.append({
                "name": Path(path).stem,
                "path": str(path),
                "visible": True,
                "show_labels": has_labels,
                "min_zoom": 0,
                "max_zoom": 20,
                "primitives": primitives,
            })
        self.refresh_geojson_list()
        self.draw_geojson_overlay()
        self.queue_live_update(preview=True, estimate=True)

    LABEL_PROPERTY_KEYS = ("name", "NAME", "Name", "label", "LABEL", "title")

    @classmethod
    def _parse_geojson_file(cls, path: str) -> list[dict]:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        primitives: list[dict] = []

        def label_for(properties: dict | None) -> str | None:
            if not properties:
                return None
            for key in cls.LABEL_PROPERTY_KEYS:
                value = properties.get(key)
                if value:
                    return str(value)
            return None

        def add_geometry(geom: dict | None, label: str | None) -> None:
            if not geom:
                return
            gtype = geom.get("type")
            coords = geom.get("coordinates")
            if gtype == "Point":
                primitives.append({"kind": "point", "lon": coords[0], "lat": coords[1], "label": label})
            elif gtype == "MultiPoint":
                for c in coords:
                    primitives.append({"kind": "point", "lon": c[0], "lat": c[1], "label": label})
            elif gtype == "LineString":
                primitives.append({"kind": "line", "coords": [(c[0], c[1]) for c in coords], "label": label})
            elif gtype == "MultiLineString":
                for line in coords:
                    primitives.append({"kind": "line", "coords": [(c[0], c[1]) for c in line], "label": label})
            elif gtype == "Polygon":
                primitives.append({
                    "kind": "polygon",
                    "rings": [[(c[0], c[1]) for c in ring] for ring in coords],
                    "label": label,
                })
            elif gtype == "MultiPolygon":
                for poly in coords:
                    primitives.append({
                        "kind": "polygon",
                        "rings": [[(c[0], c[1]) for c in ring] for ring in poly],
                        "label": label,
                    })
            elif gtype == "GeometryCollection":
                for g in geom.get("geometries", []):
                    add_geometry(g, label)

        top_type = data.get("type")
        if top_type == "FeatureCollection":
            for feature in data.get("features", []):
                add_geometry(feature.get("geometry"), label_for(feature.get("properties")))
        elif top_type == "Feature":
            add_geometry(data.get("geometry"), label_for(data.get("properties")))
        else:
            add_geometry(data, None)
        return primitives

    def _geojson_label_zoom_in_range(self, z: int) -> bool:
        try:
            lo = int(self.vars["geojson_label_min_zoom"].get())
            hi = int(self.vars["geojson_label_max_zoom"].get())
        except ValueError:
            return True
        if lo > hi:
            lo, hi = hi, lo
        return lo <= z <= hi

    @staticmethod
    def _geojson_layer_zoom_in_range(layer: dict, z: int) -> bool:
        lo = layer.get("min_zoom", 0)
        hi = layer.get("max_zoom", 20)
        if lo > hi:
            lo, hi = hi, lo
        return lo <= z <= hi

    @staticmethod
    def _geojson_label_anchor(prim: dict) -> tuple[float, float] | None:
        if prim["kind"] == "point":
            return prim["lon"], prim["lat"]
        if prim["kind"] == "line":
            coords = prim["coords"]
            if not coords:
                return None
            return coords[len(coords) // 2]
        if prim["kind"] == "polygon":
            ring = prim["rings"][0] if prim["rings"] else None
            if not ring:
                return None
            xs = [c[0] for c in ring]
            ys = [c[1] for c in ring]
            return sum(xs) / len(xs), sum(ys) / len(ys)
        return None

    def refresh_geojson_list(self) -> None:
        if not hasattr(self, "geojson_list_frame"):
            return
        for widget in self.geojson_list_frame.winfo_children():
            widget.destroy()
        if not self.geojson_layers:
            ttk.Label(self.geojson_list_frame, text="No GeoJSON layers imported.", style="Hint.TLabel").grid(
                row=0, column=0, sticky="w")
            return
        for i, layer in enumerate(self.geojson_layers):
            card = ttk.Frame(self.geojson_list_frame, style="Card.TFrame")
            card.grid(row=i, column=0, sticky="ew", pady=(1, 3))
            card.columnconfigure(0, weight=1)

            row = ttk.Frame(card, style="Card.TFrame")
            row.grid(row=0, column=0, sticky="ew")
            row.columnconfigure(1, weight=1)
            visible_var = tk.BooleanVar(value=layer["visible"])

            def on_toggle(idx=i, v=visible_var):
                self.geojson_layers[idx]["visible"] = v.get()
                self.draw_geojson_overlay()
                self.queue_live_update(preview=True, estimate=True)

            ttk.Checkbutton(row, variable=visible_var, command=on_toggle).grid(row=0, column=0, padx=(0, 4))
            count = len(layer["primitives"])
            ttk.Label(row, text=f"{layer['name']} ({count})", style="Hint.TLabel").grid(row=0, column=1, sticky="w")
            has_labels = any(p.get("label") for p in layer["primitives"])
            if has_labels:
                labels_var = tk.BooleanVar(value=layer.get("show_labels", True))

                def on_toggle_labels(idx=i, v=labels_var):
                    self.geojson_layers[idx]["show_labels"] = v.get()
                    self.draw_geojson_overlay()
                    self.queue_live_update(preview=True, estimate=True)

                ttk.Checkbutton(
                    row, text="labels", variable=labels_var, command=on_toggle_labels,
                ).grid(row=0, column=2, padx=(4, 4))
            self.flat_button(row, "✕", lambda idx=i: self.remove_geojson_layer(idx)).grid(row=0, column=3, padx=(4, 0))

            zoom_row = ttk.Frame(card, style="Card.TFrame")
            zoom_row.grid(row=1, column=0, sticky="w", pady=(2, 0))
            ttk.Label(zoom_row, text="Show geometry at zoom:", style="Hint.TLabel").grid(row=0, column=0, padx=(20, 4))
            layer_min_var = tk.StringVar(value=str(layer.get("min_zoom", 0)))
            layer_max_var = tk.StringVar(value=str(layer.get("max_zoom", 20)))

            def on_layer_zoom_changed(idx=i, min_v=layer_min_var, max_v=layer_max_var):
                try:
                    self.geojson_layers[idx]["min_zoom"] = int(min_v.get())
                    self.geojson_layers[idx]["max_zoom"] = int(max_v.get())
                except ValueError:
                    return
                self.draw_geojson_overlay()
                self.queue_live_update(preview=True, estimate=True)

            min_spin = ttk.Spinbox(zoom_row, textvariable=layer_min_var, from_=0, to=20, width=4)
            min_spin.grid(row=0, column=1)
            ttk.Label(zoom_row, text="–", style="Hint.TLabel").grid(row=0, column=2, padx=3)
            max_spin = ttk.Spinbox(zoom_row, textvariable=layer_max_var, from_=0, to=20, width=4)
            max_spin.grid(row=0, column=3)
            for spin in (min_spin, max_spin):
                spin.bind("<KeyRelease>", lambda _e, cb=on_layer_zoom_changed: cb())
                spin.bind("<<Increment>>", lambda _e, cb=on_layer_zoom_changed: cb())
                spin.bind("<<Decrement>>", lambda _e, cb=on_layer_zoom_changed: cb())
                spin.bind("<FocusOut>", lambda _e, cb=on_layer_zoom_changed: cb())

    def remove_geojson_layer(self, index: int) -> None:
        if 0 <= index < len(self.geojson_layers):
            self.geojson_layers.pop(index)
        self.refresh_geojson_list()
        self.draw_geojson_overlay()
        self.queue_live_update(preview=True, estimate=True)

    def draw_geojson_overlay(self) -> None:
        from PIL import ImageTk
        self.map_canvas.delete("geojson-overlay")
        self._geojson_label_photo_refs.clear()
        if not self.geojson_layers:
            return
        z = self.map_zoom
        canvas_w = max(self.preview_rendered_width, 1)
        canvas_h = max(self.preview_rendered_height, 1)
        cx_view, cy_view = self.lon_lat_to_world_pixel(self.map_center_lon, self.map_center_lat, z)
        base_fs = 11
        scaled_fs = max(6, int(base_fs * 2 ** (z - 16)))

        def to_canvas(lon: float, lat: float) -> tuple[float, float]:
            px, py = self.lon_lat_to_world_pixel(lon, lat, z)
            return px - cx_view + canvas_w / 2, py - cy_view + canvas_h / 2

        # Pass 1: all geometry for every layer, so later layers can't paint over earlier labels.
        for layer in self.geojson_layers:
            if not layer["visible"] or not self._geojson_layer_zoom_in_range(layer, z):
                continue
            for prim in layer["primitives"]:
                if prim["kind"] == "point":
                    x, y = to_canvas(prim["lon"], prim["lat"])
                    r = 1
                    self.map_canvas.create_oval(
                        x - r, y - r, x + r, y + r, fill="#000000", outline="#ffffff", tags=("geojson-overlay",))
                elif prim["kind"] == "line":
                    pts = [c for lon, lat in prim["coords"] for c in to_canvas(lon, lat)]
                    if len(pts) >= 4:
                        self.map_canvas.create_line(*pts, fill="#000000", width=1, tags=("geojson-overlay",))
                elif prim["kind"] == "polygon":
                    for ring in prim["rings"]:
                        pts = [c for lon, lat in ring for c in to_canvas(lon, lat)]
                        if len(pts) >= 6:
                            self.map_canvas.create_line(*pts, fill="#000000", width=1, tags=("geojson-overlay",))

        # Pass 2: labels on top of all geometry (only within the configured label zoom range).
        if self._geojson_label_zoom_in_range(z):
            for layer in self.geojson_layers:
                if not layer["visible"] or not layer.get("show_labels", True) or not self._geojson_layer_zoom_in_range(layer, z):
                    continue
                for prim in layer["primitives"]:
                    if not prim.get("label"):
                        continue
                    anchor = self._geojson_label_anchor(prim)
                    if anchor is None:
                        continue
                    x, y = to_canvas(anchor[0], anchor[1])
                    label_img = self._get_geojson_label_image(prim["label"], scaled_fs)
                    photo = ImageTk.PhotoImage(label_img)
                    self._geojson_label_photo_refs.append(photo)
                    w, h = label_img.size
                    self.map_canvas.create_image(
                        int(x - w / 2), int(y - h / 2), image=photo, anchor="nw", tags=("geojson-overlay",))

        # Canvas stacking is by item creation order, not draw-call order — the
        # geojson items just created above would otherwise sit on top of markers
        # drawn earlier. Re-raise markers so they're always on top regardless of
        # which overlay was redrawn most recently.
        try:
            self.map_canvas.tag_raise("marker-overlay")
        except tk.TclError:
            pass  # no marker items exist yet

    def _draw_geojson_on_tile(self, rgb_image, z: int, tx: int, ty: int) -> None:
        if not self.geojson_layers:
            return
        from PIL import ImageDraw
        n = 2 ** z
        draw = ImageDraw.Draw(rgb_image)

        def to_px(lon: float, lat: float) -> tuple[float, float]:
            fx = (lon + 180.0) / 360.0 * n
            lat_rad = math.radians(lat)
            fy = (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * n
            return (fx - tx) * 256, (fy - ty) * 256

        margin = 256
        def intersects_tile(points) -> bool:
            # A route can cross a tile even when all its vertices lie outside it.
            return bool(points) and (max(x for x, _ in points) >= -margin
                                     and min(x for x, _ in points) <= 256 + margin
                                     and max(y for _, y in points) >= -margin
                                     and min(y for _, y in points) <= 256 + margin)

        base_fs = 11
        scaled_fs = max(6, int(base_fs * 2 ** (z - 16)))
        # Pass 1: all geometry for every layer, so later layers can't paint over earlier labels.
        for layer in self.geojson_layers:
            if not layer["visible"] or not self._geojson_layer_zoom_in_range(layer, z):
                continue
            for prim in layer["primitives"]:
                if prim["kind"] == "point":
                    x, y = to_px(prim["lon"], prim["lat"])
                    if -margin <= x <= 256 + margin and -margin <= y <= 256 + margin:
                        r = 1
                        draw.ellipse([x - r, y - r, x + r, y + r], fill=(0, 0, 0))
                elif prim["kind"] == "line":
                    pts = [to_px(lon, lat) for lon, lat in prim["coords"]]
                    if len(pts) >= 2 and intersects_tile(pts):
                        draw.line(pts, fill=(0, 0, 0), width=1)
                elif prim["kind"] == "polygon":
                    for ring in prim["rings"]:
                        pts = [to_px(lon, lat) for lon, lat in ring]
                        if len(pts) >= 2 and intersects_tile(pts):
                            draw.line(pts + [pts[0]], fill=(0, 0, 0), width=1)

        # Pass 2: labels on top of all geometry (only within the configured label zoom range).
        if self._geojson_label_zoom_in_range(z):
            for layer in self.geojson_layers:
                if (not layer["visible"] or not layer.get("show_labels", True)
                        or not self._geojson_layer_zoom_in_range(layer, z)):
                    continue
                for prim in layer["primitives"]:
                    if not prim.get("label"):
                        continue
                    anchor = self._geojson_label_anchor(prim)
                    if anchor is None:
                        continue
                    x, y = to_px(anchor[0], anchor[1])
                    icon = self._get_geojson_label_image(prim["label"], scaled_fs)
                    iw, ih = icon.size
                    if x < -iw or x > 256 + iw or y < -ih or y > 256 + ih:
                        continue
                    paste_x, paste_y = int(x - iw / 2), int(y - ih / 2)
                    x0, y0 = max(paste_x, 0), max(paste_y, 0)
                    x1, y1 = min(paste_x + iw, 256), min(paste_y + ih, 256)
                    if x1 <= x0 or y1 <= y0:
                        continue
                    crop = icon.crop((x0 - paste_x, y0 - paste_y, x1 - paste_x, y1 - paste_y))
                    rgb_image.paste(crop, (x0, y0), crop)

    def search_location(self) -> None:
        raw = self.search_entry.get() if hasattr(self, "search_entry") else self.vars["search_query"].get()
        query = raw.strip()
        if not query or query == "City, address, zip code, landmark…":
            return
        import urllib.request, urllib.parse, json as _json
        url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode({
            "q": query, "format": "json", "limit": 1
        })
        try:
            req = urllib.request.Request(url, headers={"User-Agent": cli.DEFAULT_USER_AGENT})
            with urllib.request.urlopen(req, timeout=8) as resp:
                results = _json.loads(resp.read())
            if not results:
                return
            r = results[0]
            lat, lon = float(r["lat"]), float(r["lon"])
            self.map_center_lat = lat
            self.map_center_lon = lon
            self.vars["center_lat"].set(f"{lat:.6f}")
            self.vars["center_lon"].set(f"{lon:.6f}")
            # Fit zoom to the bounding box returned by Nominatim
            bb = r.get("boundingbox")  # [south, north, west, east]
            if bb:
                import math as _math
                lat_span = abs(float(bb[1]) - float(bb[0]))
                lon_span = abs(float(bb[3]) - float(bb[2]))
                span = max(lat_span, lon_span)
                zoom = max(4, min(14, int(_math.log2(360 / span)) - 1))
                self.map_zoom = zoom
            self.schedule_preview()
        except Exception:  # noqa: BLE001
            pass

    def build_area(self, parent: ttk.Frame) -> ttk.LabelFrame:
        frame, content = self.collapsible_section(parent, "Area", "collapse_area")
        self._add_section_hint(frame, "map center and bounding box")
        content.columnconfigure(1, weight=1, uniform="halves")
        content.columnconfigure(3, weight=1, uniform="halves")

        ttk.Label(content, text="Center lat").grid(row=0, column=0, sticky="w")
        ttk.Entry(content, textvariable=self.vars["center_lat"]).grid(row=0, column=1, sticky="ew", padx=(6, 10))
        ttk.Label(content, text="Center lon").grid(row=0, column=2, sticky="w")
        ttk.Entry(content, textvariable=self.vars["center_lon"]).grid(row=0, column=3, sticky="ew", padx=(6, 0))

        ttk.Label(content, text="Radius km").grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Entry(content, textvariable=self.vars["radius_km"]).grid(row=1, column=1, sticky="ew", padx=(6, 10), pady=(4, 0))
        self.flat_button(content, "Fit Center Area", self.set_bbox_from_center).grid(
            row=1, column=2, columnspan=2, sticky="ew", pady=(4, 0))

        ttk.Label(content, text="Visible BBox").grid(row=2, column=0, sticky="w", pady=(6, 0))
        bbox_grid = ttk.Frame(content, style="Card.TFrame")
        bbox_grid.grid(row=3, column=0, columnspan=4, sticky="ew", pady=(2, 0))
        for column in range(4):
            bbox_grid.columnconfigure(column, weight=1)
        for index, (label, key) in enumerate((("W", "west"), ("S", "south"), ("E", "east"), ("N", "north"))):
            ttk.Label(bbox_grid, text=label).grid(row=0, column=index, sticky="w")
            ttk.Entry(bbox_grid, textvariable=self.vars[key], width=10, state="readonly").grid(
                row=1,
                column=index,
                sticky="ew",
                padx=(0 if index == 0 else 4, 4),
            )
        return frame

    def build_settings(self, parent: ttk.Frame) -> ttk.LabelFrame:
        frame, content = self.collapsible_section(parent, "Export Settings", "collapse_export_settings")
        self._add_section_hint(frame, "zoom, mode, grid, and image options")
        content.columnconfigure(1, weight=1, uniform="halves")
        content.columnconfigure(3, weight=1, uniform="halves")

        self.zoom_range_label_min = ttk.Label(content, text="Min zoom")
        self.zoom_range_label_min.grid(row=0, column=0, sticky="w")
        self.zoom_range_entry_min = ttk.Entry(content, textvariable=self.vars["min_zoom"])
        self.zoom_range_entry_min.grid(row=0, column=1, sticky="ew", padx=(6, 10))
        self.zoom_range_label_max = ttk.Label(content, text="Max zoom")
        self.zoom_range_label_max.grid(row=0, column=2, sticky="w")
        self.zoom_range_entry_max = ttk.Entry(content, textvariable=self.vars["max_zoom"])
        self.zoom_range_entry_max.grid(row=0, column=3, sticky="ew", padx=(6, 0))
        self.zoom_range_widgets = [
            self.zoom_range_label_min, self.zoom_range_entry_min,
            self.zoom_range_label_max, self.zoom_range_entry_max,
        ]

        # InkHUD2: zoom checkboxes (hidden by default, shown when mode=inkhud2)
        self.inkhud2_zoom_frame = ttk.Frame(content, style="Card.TFrame")
        self.inkhud2_zoom_frame.grid(row=0, column=0, columnspan=4, sticky="ew")
        self.inkhud2_zoom_frame.grid_remove()

        ttk.Label(content, text="Mode").grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Combobox(
            content,
            textvariable=self.vars["mode"],
            values=["mono", "grayscale", "inkhud", "inkhud2", "palette", "original"],
            state="readonly",
        ).grid(row=1, column=1, sticky="ew", padx=(6, 10), pady=(4, 0))

        ttk.Label(content, text="Style").grid(row=1, column=2, sticky="w", pady=(4, 0))
        ttk.Combobox(
            content,
            textvariable=self.vars["style"],
            values=["osm-eink", "osm-eink-topo"],
            state="readonly",
        ).grid(row=1, column=3, sticky="ew", padx=(6, 0), pady=(4, 0))

        self.grid_label = ttk.Label(content, text="Grid")
        self.grid_label.grid(row=2, column=0, sticky="w", pady=(4, 0))
        self.grid_combo = ttk.Combobox(
            content, textvariable=self.vars["inkhud_grid"],
            values=["8x8", "6x6", "5x5", "4x4", "3x3", "2x2", "1x1"], state="readonly",
        )
        self.grid_combo.grid(row=2, column=1, sticky="w", padx=(6, 10), pady=(4, 0))
        self.inkhud_custom_btn = self.flat_button(content, "Custom", self._toggle_inkhud_custom)
        self.inkhud_custom_btn.grid(row=2, column=2, sticky="w", pady=(4, 0))
        cov_frame = ttk.Frame(content, style="Card.TFrame")
        cov_frame.grid(row=2, column=3, sticky="w", padx=(6, 0), pady=(4, 0))
        self.coverage_toggle = ToggleSwitch(cov_frame, variable=self.vars["show_inkhud_coverage"],
                                            command=self.draw_inkhud_coverage_overlay, bg=self.C_PANEL)
        self.coverage_toggle.grid(row=0, column=0, rowspan=2, padx=(0, 4))
        ttk.Label(cov_frame, text="Coverage", style="Hint.TLabel").grid(row=0, column=1, sticky="sw")
        ttk.Label(cov_frame, text="Boxes", style="Hint.TLabel").grid(row=1, column=1, sticky="nw")

        # Per-zoom toggle frame (hidden by default)
        self.inkhud_zoom_toggles_frame = tk.Frame(content, background=self.C_PANEL)
        self.inkhud_zoom_toggles_frame.grid(row=3, column=0, columnspan=4, sticky="ew", pady=(4, 0))
        self.inkhud_zoom_toggles_frame.grid_remove()

        ttk.Label(content, text="Brightness").grid(row=4, column=0, sticky="w", pady=(6, 0))
        PillSlider(content, variable=self.vars["brightness"], from_=0.6, to=1.6, bg=self.C_PANEL).grid(
            row=4, column=1, columnspan=2, sticky="ew", padx=(6, 10), pady=(6, 0))
        ttk.Label(content, textvariable=self.vars["brightness_text"]).grid(row=4, column=3, sticky="w", pady=(6, 0))

        ttk.Label(content, text="Contrast").grid(row=5, column=0, sticky="w", pady=(6, 0))
        PillSlider(content, variable=self.vars["contrast"], from_=0.6, to=3.0, bg=self.C_PANEL).grid(
            row=5, column=1, columnspan=2, sticky="ew", padx=(6, 10), pady=(6, 0))
        ttk.Label(content, textvariable=self.vars["contrast_text"]).grid(row=5, column=3, sticky="w", pady=(6, 0))

        threshold_label = ttk.Label(content, text="Mono threshold")
        threshold_label.grid(row=6, column=0, sticky="w", pady=(6, 0))
        threshold_scale = PillSlider(content, variable=self.vars["threshold"], from_=80, to=230, bg=self.C_PANEL)
        threshold_scale.grid(row=6, column=1, columnspan=2, sticky="ew", padx=(6, 10), pady=(6, 0))
        threshold_value = ttk.Label(content, textvariable=self.vars["threshold_text"])
        threshold_value.grid(row=6, column=3, sticky="w", pady=(6, 0))
        self.threshold_widgets = [threshold_label, threshold_scale, threshold_value]
        self.threshold_grid_options = {
            threshold_label: {"row": 6, "column": 0, "sticky": "w", "pady": (6, 0)},
            threshold_scale: {"row": 6, "column": 1, "columnspan": 2, "sticky": "ew", "padx": (6, 10), "pady": (6, 0)},
            threshold_value: {"row": 6, "column": 3, "sticky": "w", "pady": (6, 0)},
        }

        return frame

    def build_elements(self, parent: ttk.Frame) -> tuple[tk.Frame, ttk.Frame]:
        frame, content = self.collapsible_section(parent, "Map Elements", "collapse_map_elements")
        self._add_section_hint(frame, "toggle which layers appear in tiles")
        element_columns = 3
        for column in range(element_columns):
            content.columnconfigure(column, weight=1)

        for index, element in enumerate(cli.MAP_ELEMENTS):
            cell = ttk.Frame(content, style="Card.TFrame")
            cell.grid(row=index // element_columns, column=index % element_columns, sticky="w", pady=3)
            ToggleSwitch(cell, variable=self.vars[f"element_{element}"],
                         bg=self.C_PANEL).grid(row=0, column=0, padx=(0, 6))
            ttk.Label(cell, text=ELEMENT_LABELS.get(element, element.title()),
                      style="Hint.TLabel").grid(row=0, column=1, sticky="w")

        buttons = ttk.Frame(content, style="Card.TFrame")
        buttons.grid(row=math.ceil(len(cli.MAP_ELEMENTS) / element_columns), column=0, columnspan=element_columns, sticky="ew", pady=(4, 0))
        buttons.columnconfigure(0, weight=1)
        buttons.columnconfigure(1, weight=1)
        self.flat_button(buttons, "All", lambda: self.set_all_elements(True), primary=True).grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.flat_button(buttons, "None", lambda: self.set_all_elements(False)).grid(row=0, column=1, sticky="ew", padx=(6, 0))
        return frame, content

    def build_preview(self, parent: ttk.Frame) -> ttk.LabelFrame:
        frame = tk.Frame(parent, background=self.C_PANEL,
                         highlightbackground=self.C_BORDER, highlightthickness=1, borderwidth=0)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)

        # Single compact header row: accent bar + title + zoom buttons
        hdr = tk.Frame(frame, background=self.C_PANEL)
        hdr.grid(row=0, column=0, sticky="ew", padx=0)
        hdr.columnconfigure(2, weight=1)  # search entry expands
        accent = tk.Frame(hdr, background=self.C_ACCENT, width=3)
        accent.grid(row=0, column=0, sticky="ns", padx=(0, 8), pady=2)
        ttk.Label(hdr, text="Map Preview", style="Section.TLabel").grid(row=0, column=1, sticky="w", pady=(6, 4), padx=(0, 10))
        _SEARCH_PLACEHOLDER = "City, address, zip code, landmark…"
        self.search_entry = ttk.Entry(hdr, foreground=self.C_MUTED)
        self.search_entry.insert(0, _SEARCH_PLACEHOLDER)
        def _search_focus_in(_e):
            if self.search_entry.get() == _SEARCH_PLACEHOLDER:
                self.search_entry.delete(0, "end")
                self.search_entry.configure(foreground=self.C_TEXT)
        def _search_focus_out(_e):
            if not self.search_entry.get().strip():
                self.search_entry.configure(foreground=self.C_MUTED)
                self.search_entry.insert(0, _SEARCH_PLACEHOLDER)
        self.search_entry.bind("<FocusIn>", _search_focus_in)
        self.search_entry.bind("<FocusOut>", _search_focus_out)
        self.search_entry.grid(row=0, column=2, sticky="ew", pady=(4, 2), padx=(0, 4))
        self.search_entry.bind("<Return>", lambda _e: self.search_location())
        self.flat_button(hdr, "Search", self.search_location).grid(row=0, column=3, pady=(4, 2), padx=(0, 4))
        self.flat_button(hdr, "-", lambda: self.zoom_map(-1), width=3).grid(row=0, column=4, padx=(0, 3), pady=(4, 2))
        self.flat_button(hdr, "+", lambda: self.zoom_map(1), width=3).grid(row=0, column=5, padx=3, pady=(4, 2))
        self.preview_button = self.flat_button(hdr, "Refresh", self.refresh_preview)
        self.preview_button.grid(row=0, column=6, padx=(3, 10), pady=(4, 2))

        self.map_canvas = tk.Canvas(
            frame,
            background="#dfe5df",
            highlightthickness=0,
            borderwidth=0,
        )
        self.map_canvas.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 14))
        self.map_canvas.create_text(360, 260, text="Loading OpenFreeMap preview...", fill="#17211b", tags=("loading",))
        self.map_canvas.bind("<ButtonPress-1>", self.start_map_drag)
        self.map_canvas.bind("<B1-Motion>", self.drag_map)
        self.map_canvas.bind("<ButtonRelease-1>", self.end_map_drag)
        self.map_canvas.bind("<MouseWheel>", self.on_mouse_wheel)
        self.map_canvas.bind("<Configure>", lambda _event: self.schedule_preview())
        return frame

    def build_actions(self, parent: ttk.Frame) -> ttk.Frame:
        frame = self.section_frame(parent, "Export", "tile count, flash estimate, and output")
        header = frame.winfo_children()[0]
        self.about_link = tk.Label(header, text="About", background=self.C_PANEL,
                                   foreground=self.C_MUTED, font=("Segoe UI", 9),
                                   cursor="hand2", takefocus=True, borderwidth=0,
                                   highlightthickness=1, highlightbackground=self.C_PANEL,
                                   highlightcolor=self.C_ACCENT)
        self.about_link.grid(row=0, column=3, sticky="e", padx=(8, 10), pady=(6, 4))
        for event in ("<Button-1>", "<Return>", "<space>"):
            self.about_link.bind(event, lambda _event: self.show_about_licenses())
        self.about_link.bind("<Enter>", lambda _event: self.about_link.configure(foreground=self.C_ACCENT))
        self.about_link.bind("<Leave>", lambda _event: self.about_link.configure(foreground=self.C_MUTED))
        content = ttk.Frame(frame, style="Card.TFrame", padding=(10, 0, 10, 8))
        content.grid(row=1, column=0, sticky="ew")
        for column in range(4):
            content.columnconfigure(column, weight=1)
        ttk.Label(content, textvariable=self.vars["tile_count"], style="Hint.TLabel").grid(row=0, column=0, columnspan=4, sticky="ew", pady=(0, 2))
        self.flash_bars_canvas = tk.Canvas(content, height=80, background=self.C_PANEL, highlightthickness=0)
        self.flash_bars_canvas.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(0, 4))
        self.flash_bars_canvas.grid_remove()
        self.flash_bars_canvas.bind("<Configure>", lambda _e: self.draw_flash_bars(None))
        self.export_button = self.flat_button(content, "Export Tiles", self.export_tiles, primary=True)
        self.export_button.grid(row=3, column=0, columnspan=4, sticky="ew")
        self.compact_nrf_frame = tk.Frame(content, background=self.C_PANEL,
                                         highlightbackground=self.C_ACCENT, highlightthickness=1)
        self.compact_nrf_frame.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(5, 2))
        self.compact_nrf_frame.columnconfigure(1, weight=1)
        self.compact_nrf_toggle = ToggleSwitch(self.compact_nrf_frame, self.vars["compact_nrf"], bg=self.C_PANEL)
        self.compact_nrf_toggle.grid(row=0, column=0, rowspan=2, padx=(9, 10), pady=8)
        title = tk.Label(self.compact_nrf_frame, text="nRF Compact", font=("Segoe UI", 10, "bold"),
                         foreground=self.C_ACCENT, background=self.C_PANEL, cursor="hand2", anchor="w")
        title.grid(row=0, column=1, sticky="ew", padx=(0, 8), pady=(6, 0))
        title.bind("<Button-1>", self.compact_nrf_toggle._toggle)
        self.compact_nrf_hint = tk.Label(self.compact_nrf_frame, background=self.C_PANEL,
                                         foreground=self.C_TEXT, font=("Segoe UI", 9),
                                         wraplength=310, justify="left", anchor="w")
        self.compact_nrf_hint.grid(row=1, column=1, sticky="ew", padx=(0, 8), pady=(0, 7))
        self.inkhud_button = self.flat_button(content, "⬡ Export for InkHUD", self.export_for_inkhud)
        self.inkhud_button.grid(row=4, column=0, columnspan=4, sticky="ew", pady=(6, 0))
        self.inkhud_sd_button = self.flat_button(content, "⬡ Export for InkHUD (SD Card)", self.export_for_inkhud_sd)
        self.inkhud_sd_button.grid(row=5, column=0, columnspan=4, sticky="ew", pady=(4, 0))
        self.progress_bar = ttk.Progressbar(content, variable=self.vars["progress_value"], maximum=1, mode="determinate")
        self.progress_bar.grid(row=6, column=0, columnspan=3, sticky="ew", pady=(8, 2))
        self.progress_bar.grid_remove()
        self.cancel_button = self.flat_button(content, "Cancel", self.cancel_export)
        self.cancel_button.grid(row=6, column=3, sticky="ew", padx=(5, 0), pady=(8, 2))
        self.cancel_button.grid_remove()
        ttk.Label(content, textvariable=self.vars["progress_text"], style="Hint.TLabel").grid(row=7, column=0, columnspan=4, sticky="ew")
        self.log = tk.Text(
            content,
            height=3,
            wrap="word",
            font=("Consolas", 8),
            background="#f7faf7",
            relief="flat",
            borderwidth=0,
        )
        self.log.grid(row=8, column=0, columnspan=4, sticky="ew", pady=(6, 0))
        self.log.grid_remove()
        session_row = ttk.Frame(content, style="Card.TFrame")
        session_row.grid(row=9, column=0, columnspan=4, sticky="ew", pady=(6, 0))
        session_row.columnconfigure(0, weight=1)
        session_row.columnconfigure(1, weight=1)
        self.flat_button(session_row, "Save Session", self.save_session).grid(row=0, column=0, sticky="ew", padx=(0, 3))
        self.flat_button(session_row, "Load Session", self.load_session).grid(row=0, column=1, sticky="ew", padx=(3, 0))
        return frame

    def selected_elements(self) -> list[str]:
        return [element for element in cli.MAP_ELEMENTS if bool(self.vars[f"element_{element}"].get())]

    def set_all_elements(self, enabled: bool) -> None:
        for element in cli.MAP_ELEMENTS:
            self.vars[f"element_{element}"].set(enabled)
        self.queue_live_update(preview=True, estimate=True)

    def update_elements_state(self) -> None:
        source = self.vars["source"].get()
        if source == "openfreemap-vector":
            self.elements_outer.grid(row=4, column=0, sticky="ew", pady=(0, 6))
        else:
            self.elements_outer.grid_remove()

    def show_about_licenses(self) -> None:
        messagebox.showinfo(
            "About / Licenses",
            "\n".join(
                [
                    "E-ink Map Tiles is MIT licensed.",
                    "",
                    "Map data is derived from OpenStreetMap and must retain attribution:",
                    "(c) OpenStreetMap contributors, ODbL 1.0.",
                    "",
                    "Default exports use OpenFreeMap vector tiles and local rendering.",
                    "The preview uses the same local vector renderer as OpenFreeMap exports.",
                    "",
                    "Bundled libraries include Pillow, mapbox-vector-tile, Shapely, pyclipper, protobuf, and NumPy.",
                    "See NOTICE.md in the repository or release folder for dependency license notes.",
                    "",
                    "Each exported bundle includes manifest.json and ATTRIBUTION.txt.",
                ]
            ),
        )

    def set_bbox_from_center(self) -> None:
        try:
            bbox = cli.bbox_from_center(
                float(self.vars["center_lat"].get()),
                float(self.vars["center_lon"].get()),
                float(self.vars["radius_km"].get()),
            )
        except Exception as exc:  # noqa: BLE001 - show validation errors in GUI.
            messagebox.showerror("Invalid center area", str(exc))
            return
        self.map_center_lat = (bbox.south + bbox.north) / 2
        self.map_center_lon = self.center_lon(bbox)
        self.map_zoom = self.zoom_to_fit_bbox(bbox)
        self.sync_view_area()
        self.schedule_preview()

    def sync_view_area(self, update_estimate: bool = True) -> None:
        if not hasattr(self, "map_canvas"):
            return
        bbox = self.current_map_bbox()
        self.syncing_view_bounds = True
        try:
            self.vars["west"].set(f"{bbox.west:.6f}")
            self.vars["south"].set(f"{bbox.south:.6f}")
            self.vars["east"].set(f"{bbox.east:.6f}")
            self.vars["north"].set(f"{bbox.north:.6f}")
            self.vars["center_lat"].set(f"{self.map_center_lat:.6f}")
            self.vars["center_lon"].set(f"{self.map_center_lon:.6f}")
        finally:
            self.syncing_view_bounds = False
        if update_estimate:
            if self.vars["mode"].get() == "inkhud2":
                self.update_inkhud2_info()
            elif self.vars["mode"].get() == "inkhud":
                self.update_inkhud_flash_bars()
            self.estimate_tiles(show_errors=False)

    def zoom_to_fit_bbox(self, bbox: cli.BBox) -> int:
        width = max(self.map_canvas.winfo_width(), 320)
        height = max(self.map_canvas.winfo_height(), 260)
        max_zoom = self.max_preview_zoom_for_style()
        for zoom in range(max_zoom, MIN_PREVIEW_ZOOM - 1, -1):
            left, top = self.lon_lat_to_world_pixel(bbox.west, bbox.north, zoom)
            right, bottom = self.lon_lat_to_world_pixel(bbox.east, bbox.south, zoom)
            if bbox.east < bbox.west:
                right += 256 * (2**zoom)
            if abs(right - left) <= width * 0.86 and abs(bottom - top) <= height * 0.86:
                return zoom
        return MIN_PREVIEW_ZOOM

    def zoom_map(self, delta: int, anchor: tuple[int, int] | None = None) -> None:
        old_zoom = self.map_zoom
        new_zoom = cli.clamp(old_zoom + delta, MIN_PREVIEW_ZOOM, self.max_preview_zoom_for_style())
        if new_zoom == old_zoom:
            return
        self._pause_inkhud_sample_for_interaction()
        self.cancel_preview_prefetch()

        if anchor is not None:
            width = self.preview_rendered_width or max(self.map_canvas.winfo_width(), 320)
            height = self.preview_rendered_height or max(self.map_canvas.winfo_height(), 260)
            anchor_x, anchor_y = anchor
            # Find the lon/lat currently under the cursor (at old_zoom)...
            old_center_x, old_center_y = self.lon_lat_to_world_pixel(self.map_center_lon, self.map_center_lat, old_zoom)
            anchor_world_x = old_center_x - width / 2 + anchor_x
            anchor_world_y = old_center_y - height / 2 + anchor_y
            anchor_lon, anchor_lat = self.world_pixel_to_lon_lat(anchor_world_x, anchor_world_y, old_zoom)
            # ...then solve for the new center that keeps that same lon/lat under the
            # cursor at new_zoom, instead of snapping it to screen center. The old code
            # set map_center = anchor point directly, which moves the hovered location
            # to the middle of the screen every tick — for an off-center cursor this
            # compounds into a runaway drift across a multi-tick scroll burst.
            new_anchor_x, new_anchor_y = self.lon_lat_to_world_pixel(anchor_lon, anchor_lat, new_zoom)
            new_center_x = new_anchor_x - anchor_x + width / 2
            new_center_y = new_anchor_y - anchor_y + height / 2
            new_center_lon, new_center_lat = self.world_pixel_to_lon_lat(new_center_x, new_center_y, new_zoom)
            self.map_center_lon = cli.normalize_lon(new_center_lon)
            self.map_center_lat = max(min(new_center_lat, cli.MAX_MERCATOR_LAT), -cli.MAX_MERCATOR_LAT)

        self.map_zoom = new_zoom
        self.sync_view_area(update_estimate=False)
        if self.preview_image is None:
            self.draw_preview_placeholder(f"Rendering export preview z{self.map_zoom}...")
        else:
            self.draw_zoom_badge()
            self.draw_center_marker()
        self.schedule_preview(delay_ms=NAVIGATION_PREVIEW_DELAY_MS)
        job = self.build_job()
        image = self.cached_preview_image(job)
        if image is not None:
            self.show_preview_image(image, self.preview_render_id, job)

    def start_map_drag(self, event) -> None:
        self._pause_inkhud_sample_for_interaction()
        self.cancel_preview_prefetch()
        self.preview_render_id += 1
        self.preview_cancel.set()
        if self.preview_after_id is not None:
            self.after_cancel(self.preview_after_id)
            self.preview_after_id = None
        origin = self.map_canvas.coords("map-image")
        self._drag_image_origin = tuple(origin) if origin else (-PREVIEW_PAD_PX, -PREVIEW_PAD_PX)
        self._drag_overlay_offset = (0, 0)
        self.map_drag_start = (event.x, event.y)
        self.map_drag_center = (self.map_center_lon, self.map_center_lat)
        # Check if click is near selected marker → start marker drag
        self._dragging_marker = False
        idx = self._editing_marker_index
        if idx is not None and 0 <= idx < len(self.markers):
            mx, my = self._canvas_marker_screen_pos(idx)
            if abs(event.x - mx) < 30 and abs(event.y - my) < 30:
                self._dragging_marker = True

    def drag_map(self, event) -> None:
        if not self.map_drag_start:
            return
        if self._dragging_marker and self._editing_marker_index is not None:
            # Move the selected marker to cursor position
            lon, lat = self._canvas_pixel_to_lon_lat(event.x, event.y)
            m = self.markers[self._editing_marker_index]
            m["lat"] = round(lat, 7)
            m["lon"] = round(lon, 7)
            self.draw_markers_overlay()
            self._update_marker_list_display()
            return
        start_x, start_y = self.map_drag_start
        center_lon, center_lat = self.map_drag_center
        center_px, center_py = self.lon_lat_to_world_pixel(center_lon, center_lat, self.map_zoom)
        new_lon, new_lat = self.world_pixel_to_lon_lat(center_px - (event.x - start_x), center_py - (event.y - start_y), self.map_zoom)
        self.map_center_lon = cli.normalize_lon(new_lon)
        self.map_center_lat = max(min(new_lat, cli.MAX_MERCATOR_LAT), -cli.MAX_MERCATOR_LAT)
        self.shift_current_preview(event.x - start_x, event.y - start_y)

    def end_map_drag(self, event) -> None:
        if self._dragging_marker:
            self._dragging_marker = False
            self.map_drag_start = None
            self.map_drag_center = None
            self.refresh_marker_list()
            self.draw_markers_overlay()
            self.schedule_preview(delay_ms=NAVIGATION_PREVIEW_DELAY_MS)
            return
        if self.map_drag_start is not None:
            dx = event.x - self.map_drag_start[0]
            dy = event.y - self.map_drag_start[1]
            moved = (dx * dx + dy * dy) ** 0.5
            self.map_drag_start = None
            self.map_drag_center = None
            if moved < 5 and self.marker_placing:
                self.add_marker_at_canvas(event.x, event.y)
                self.schedule_preview(delay_ms=NAVIGATION_PREVIEW_DELAY_MS)
                return
            if moved < 5 and self.vars["mode"].get() == "inkhud2":
                self.toggle_inkhud2_tile(event.x, event.y)
                self.schedule_preview(delay_ms=NAVIGATION_PREVIEW_DELAY_MS)
                return
        else:
            self.map_drag_start = None
            self.map_drag_center = None
        self.sync_view_area()
        self.schedule_preview(delay_ms=NAVIGATION_PREVIEW_DELAY_MS)

    def _canvas_pixel_to_lon_lat(self, x: int, y: int):
        canvas_w = max(self.preview_rendered_width, 1)
        canvas_h = max(self.preview_rendered_height, 1)
        cx_view, cy_view = self.lon_lat_to_world_pixel(self.map_center_lon, self.map_center_lat, self.map_zoom)
        world_x = cx_view + x - canvas_w / 2
        world_y = cy_view + y - canvas_h / 2
        return self.world_pixel_to_lon_lat(world_x, world_y, self.map_zoom)

    def on_mouse_wheel(self, event) -> None:
        # Lock the anchor to wherever the cursor was when this scroll burst started,
        # so rapid ticks zoom in/out around that one point instead of drifting with
        # small mouse movements between ticks. The anchor resets once scrolling pauses.
        if self._wheel_zoom_anchor is None:
            self._wheel_zoom_anchor = (event.x, event.y)
        if self._wheel_zoom_reset_id:
            self.after_cancel(self._wheel_zoom_reset_id)
        self._wheel_zoom_reset_id = self.after(500, self._end_wheel_zoom_session)
        self.zoom_map(1 if event.delta > 0 else -1, anchor=self._wheel_zoom_anchor)

    def _end_wheel_zoom_session(self) -> None:
        self._wheel_zoom_anchor = None
        self._wheel_zoom_reset_id = None

    def schedule_preview(self, delay_ms: int = 350) -> None:
        self.sync_view_area(update_estimate=False)
        self.update_inkhud_flash_bars()
        self.preview_render_id += 1
        self.preview_cancel.set()
        self.cancel_preview_prefetch()
        if self.preview_after_id is not None:
            try:
                self.after_cancel(self.preview_after_id)
            except tk.TclError:
                pass
        self.preview_after_id = self.after(delay_ms, self.refresh_preview)

    def build_job(self) -> dict[str, Any]:
        bbox = self.current_map_bbox()
        zooms = [z for z in cli.parse_zooms(f"{self.vars['min_zoom'].get()}-{self.vars['max_zoom'].get()}")
                 if z not in self.inkhud_omit_zooms]
        if not zooms:
            raise ValueError("No zoom levels selected — enable at least one zoom in Custom settings.")
        source = self.vars["source"].get()
        url_template = SOURCES.get(source, {}).get("url_template") or self.vars["url"].get().strip() or None
        return {
            "bbox": {"west": bbox.west, "south": bbox.south, "east": bbox.east, "north": bbox.north},
            "zooms": zooms,
            "style": self.vars["style"].get().strip() or "osm-eink",
            "source": "xyz" if source != "openfreemap-vector" else source,
            "mode": self.vars["mode"].get(),
            "compact_nrf": (bool(self.vars["compact_nrf"].get())
                            and self.vars["mode"].get() in ("inkhud", "inkhud2")
                            and source == "openfreemap-vector"),
            "brightness": float(self.vars["brightness"].get()),
            "contrast": float(self.vars["contrast"].get()),
            "threshold": int(float(self.vars["threshold"].get())),
            "colors": 256,
            "elements": {
                "include": self.selected_elements(),
                "exclude": [element for element in cli.MAP_ELEMENTS if element not in self.selected_elements()],
            },
            "layout": DESKTOP_TILE_LAYOUT,
            "urlTemplate": url_template,
            "attribution": cli.DEFAULT_ATTRIBUTION,
            "canvas_width": max(self.map_canvas.winfo_width(), 320),
            "canvas_height": max(self.map_canvas.winfo_height(), 260),
            "preview_zoom": self.map_zoom,
            "preview_lon": self.map_center_lon,
            "preview_lat": self.map_center_lat,
        }

    # Flash budgets: (available_for_tiles_bytes, label)
    # ESP32-S3 16 MB: app0 = 0x640000 (6,553,600 B), firmware size unknown → estimated
    # ESP32-S3  8 MB: app0 = 0x330000 (3,342,336 B), firmware size unknown → estimated
    # ESP32-S3  4 MB: app0 = 0x250000 (2,424,832 B), firmware = 2,369,879 B → 54,953 B free (T3S3 InkHUD build)
    # nRF52840  1 MB: total = 815,104 B, firmware = 766,704 B → 48,400 B free (L1 InkHUD build)
    FLASH_TARGETS = [
        (4_246_733, "ESP32-S3 (16 MB flash)"),  # estimated
        (1_035_469, "ESP32-S3 (8 MB flash)"),   # estimated
        (   54_953, "ESP32-S3 (4 MB flash)"),
        (   48_400, "nRF52840 (1 MB flash)"),
    ]

    def draw_flash_bars(self, tile_bytes: int | None = None, upper_bound: bool = False, calculating: bool = False) -> None:
        c = self.flash_bars_canvas
        c.delete("all")
        w = c.winfo_width()
        if w < 10:
            return
        if tile_bytes is None:
            tile_bytes = getattr(self, "_last_tile_bytes", None)
            upper_bound = getattr(self, "_last_tile_upper_bound", False)
            calculating = getattr(self, "_last_tile_calculating", False)
        if tile_bytes is None:
            return
        self._last_tile_bytes = tile_bytes
        self._last_tile_upper_bound = upper_bound
        self._last_tile_calculating = calculating

        bar_h = 14
        label_w = 140
        bar_w = w - label_w - 8
        y0 = 2

        for available, label in self.FLASH_TARGETS:
            fill_ratio = min(tile_bytes / available, 1.0)
            used_px = int(fill_ratio * bar_w)

            if fill_ratio < 0.6:
                color = "#3a9e5f"
            elif fill_ratio < 0.85:
                color = "#e0a020"
            else:
                color = "#c0392b"

            if calculating:
                size_text = "Calculating…"
            else:
                kb = tile_bytes / 1024
                avail_kb = available / 1024
                pct = (tile_bytes / available) * 100
                bound_tag = "≤ " if upper_bound else ""
                size_text = f"{bound_tag}{kb:.1f} / {avail_kb:.0f} KB ({bound_tag}{pct:.1f}%)"

            # Label left of bar
            c.create_text(0, y0 + bar_h // 2, anchor="w", text=label,
                          font=("Segoe UI", 8), fill="#536158")
            # Background track
            c.create_rectangle(label_w, y0, label_w + bar_w, y0 + bar_h,
                                fill="#e8ede9", outline="#d3ddd5")
            # Fill
            if used_px > 0:
                c.create_rectangle(label_w, y0, label_w + used_px, y0 + bar_h,
                                   fill=color, outline="")
            # Size text centered inside the bar track
            c.create_text(label_w + bar_w // 2, y0 + bar_h // 2, anchor="center",
                          text=size_text, font=("Segoe UI", 8), fill="#1a2e22")

            y0 += bar_h + 5

    def _on_zoom_range_changed(self) -> None:
        if self._inkhud_custom_expanded and hasattr(self, "inkhud_zoom_toggles_frame"):
            self._rebuild_inkhud_zoom_toggles()

    def _toggle_inkhud_custom(self) -> None:
        self._inkhud_custom_expanded = not self._inkhud_custom_expanded
        if self._inkhud_custom_expanded:
            self._rebuild_inkhud_zoom_toggles()
            self.inkhud_zoom_toggles_frame.grid()
        else:
            self.inkhud_zoom_toggles_frame.grid_remove()

    def _rebuild_inkhud_zoom_toggles(self) -> None:
        for w in self.inkhud_zoom_toggles_frame.winfo_children():
            w.destroy()
        try:
            min_z = int(self.vars["min_zoom"].get())
            max_z = int(self.vars["max_zoom"].get())
        except ValueError:
            return
        # Remove any omitted zooms / grid overrides that are no longer in range
        self.inkhud_omit_zooms = {z for z in self.inkhud_omit_zooms if min_z <= z <= max_z}
        self.inkhud_zoom_grids = {z: g for z, g in self.inkhud_zoom_grids.items() if min_z <= z <= max_z}
        # Each column now carries a grid dropdown (~50px wide), so fewer fit per row
        # than the old toggle-only layout — wrap at 5 so bands don't clip on the right.
        COLS_PER_ROW = 5
        GRID_VALUES = ["8x8", "6x6", "5x5", "4x4", "3x3", "2x2", "1x1"]
        ttk.Label(self.inkhud_zoom_toggles_frame,
                  text="Include zooms & per-zoom grid (centered on the map center):",
                  style="Hint.TLabel", wraplength=260, justify="left").grid(
                      row=0, column=0, columnspan=COLS_PER_ROW, sticky="w", pady=(0, 2))
        # 3 rows per band: toggle, z-label, grid dropdown
        for idx, z in enumerate(range(min_z, max_z + 1)):
            col = idx % COLS_PER_ROW
            band = idx // COLS_PER_ROW
            var = tk.BooleanVar(value=(z not in self.inkhud_omit_zooms))
            def on_toggle(zoom=z, v=var):
                if not v.get():
                    self.inkhud_omit_zooms.add(zoom)
                else:
                    self.inkhud_omit_zooms.discard(zoom)
                self._inkhud_bytes_per_tile = None
                self._inkhud_sample_job_key = None
                self.update_inkhud_flash_bars()
                self.draw_inkhud_coverage_overlay()
            toggle = ToggleSwitch(self.inkhud_zoom_toggles_frame, variable=var, command=on_toggle, bg=self.C_PANEL)
            toggle.grid(row=1 + band * 3, column=col, padx=(0, 4))
            ttk.Label(self.inkhud_zoom_toggles_frame, text=f"z{z}", style="Hint.TLabel").grid(
                row=2 + band * 3, column=col, padx=(0, 4)
            )
            gvar = tk.StringVar(value=f"{self._grid_for_zoom(z)}x{self._grid_for_zoom(z)}")
            def on_grid(zoom=z, gv=gvar):
                try:
                    new_g = int(gv.get().split("x")[0])
                except (ValueError, IndexError):
                    return
                # Only store an override when it differs from the global grid, so an
                # all-default setup stays in the compact GRID export layout.
                if new_g == self._global_grid():
                    self.inkhud_zoom_grids.pop(zoom, None)
                else:
                    self.inkhud_zoom_grids[zoom] = new_g
                self._inkhud_bytes_per_tile = None
                self._inkhud_sample_job_key = None
                self.update_inkhud_flash_bars()
                self.draw_inkhud_coverage_overlay()
            combo = ttk.Combobox(self.inkhud_zoom_toggles_frame, textvariable=gvar,
                                 values=GRID_VALUES, state="readonly", width=4)
            combo.grid(row=3 + band * 3, column=col, padx=(0, 4), pady=(0, 4))
            combo.bind("<<ComboboxSelected>>", lambda _e, f=on_grid: f())

    def prepare_inkhud_job(self, job: dict) -> dict:
        """Snapshot the exact export selection and overlays on the Tk thread."""
        job = dict(job)
        if job["mode"] == "inkhud2":
            specs = []
            selected = set()
            for z, coordinates in self.inkhud2_selected_tiles.items():
                if not 0 <= z <= cli.OVERZOOM_MAX_DETAIL_ZOOM:
                    raise ValueError("Selected tile zoom is outside the supported map range.")
                for x, y in coordinates:
                    if not 0 <= y < 2 ** z:
                        raise ValueError("Selected tile is outside the map's latitude range.")
                    selected.add((z, x % (2 ** z), y))
            tiles = tuple(sorted(selected))
        else:
            specs = []
            for z in job["zooms"]:
                g = self._grid_for_zoom(z)
                x, y = self._inkhud_grid_origin(job["preview_lon"], job["preview_lat"], z, g)
                n = 2 ** z
                west, north = self.world_pixel_to_lon_lat(x * 256, y * 256, z)
                # Retain the unwrapped east edge when a grid crosses the dateline.
                east = (x + g) / n * 360 - 180 - 1e-6
                _, south = self.world_pixel_to_lon_lat(x * 256, (y + g) * 256, z)
                specs.append({"zoom": z, "tx": x % n, "ty": y, "grid": g,
                              "wrap": x < 0 or x + g > n,
                              "bbox": {"west": west, "south": south + 1e-6,
                                       "east": cli.normalize_lon(east), "north": north}})
            tiles = tuple((s["zoom"], (s["tx"] + dx) % (2 ** s["zoom"]), s["ty"] + dy)
                          for s in specs for dx in range(s["grid"]) for dy in range(s["grid"]))

        overlay = DesktopApp.__new__(DesktopApp)
        overlay.markers = [dict(marker) for marker in self.markers]
        # Parsed GeoJSON primitives are immutable; layer controls are copied.
        for layer in self.geojson_layers:
            if "_inkhud_geometry_key" not in layer:
                layer["_inkhud_geometry_key"] = hashlib.sha256(
                    json.dumps(layer["primitives"], sort_keys=True, separators=(",", ":")).encode("utf-8")
                ).digest()
        overlay.geojson_layers = [dict(layer) for layer in self.geojson_layers]
        overlay._icon_cache = self._icon_cache
        overlay._geojson_label_cache = self._geojson_label_cache
        try:
            label_range = tuple(sorted((int(self.vars["geojson_label_min_zoom"].get()),
                                        int(self.vars["geojson_label_max_zoom"].get()))))
        except ValueError:
            label_range = (0, 99)
        overlay._geojson_label_zoom_in_range = lambda z: label_range[0] <= z <= label_range[1]
        overlay_key = (tuple(tuple(sorted(marker.items())) for marker in overlay.markers),
                       tuple((layer["_inkhud_geometry_key"], layer["visible"], layer.get("show_labels", True),
                              layer.get("min_zoom", 0), layer.get("max_zoom", 20))
                             for layer in overlay.geojson_layers), label_range)
        job["inkhud_tiles"] = tiles
        job["inkhud_specs"] = specs
        job["inkhud_overlay"] = overlay
        job["inkhud_overlay_key"] = overlay_key
        job["inkhud_size_key"] = self.inkhud_size_key(job)
        return job

    @staticmethod
    def inkhud_size_key(job: dict) -> tuple:
        return (job["mode"], job["source"], job.get("urlTemplate"), job["style"],
                bool(job.get("compact_nrf", False)),
                job["inkhud_tiles"], tuple(s["grid"] for s in job["inkhud_specs"]),
                tuple(sorted(job["elements"]["include"])), job["contrast"], job["brightness"],
                job["inkhud_overlay_key"])

    def update_inkhud_flash_bars(self) -> None:
        mode = self.vars["mode"].get()
        if mode not in ("inkhud", "inkhud2"):
            if self._inkhud_sample_cancel is not None:
                self._inkhud_sample_cancel.set()
            if self._inkhud_sample_after_id is not None:
                self.after_cancel(self._inkhud_sample_after_id)
                self._inkhud_sample_after_id = None
            self._inkhud_sample_job_key = None
            return
        self._schedule_inkhud_sample()
        completed, count = self._inkhud_size_progress
        name = "InkHUD2" if mode == "inkhud2" else "InkHUD"
        size = self._inkhud_bytes_per_tile
        if size is not None:
            self.draw_flash_bars(size)
            label = f"{name}: {count:,} tiles — {size:,} bytes"
        elif self._inkhud_size_error:
            self.draw_flash_bars(0, calculating=True)
            label = f"{name}: size unavailable — click Refresh to retry"
        else:
            self.draw_flash_bars(0, calculating=True)
            label = f"{name}: calculating {completed:,} / {count:,} tiles…"
        self.vars["tile_count"].set(label)

    def _pause_inkhud_sample_for_interaction(self) -> None:
        if self._inkhud_sample_cancel is not None:
            self._inkhud_sample_cancel.set()
        if self._inkhud_sample_after_id is not None:
            self.after_cancel(self._inkhud_sample_after_id)
            self._inkhud_sample_after_id = None
        # Completed results remain valid when navigation stays in the same export grid.
        if self._inkhud_bytes_per_tile is None:
            self._inkhud_sample_job_key = None

    def _schedule_inkhud_sample(self) -> None:
        try:
            job = self.prepare_inkhud_job(self.build_job())
            key = job["inkhud_size_key"]
        except (ValueError, tk.TclError):
            return
        if key == self._inkhud_sample_job_key:
            return
        self._pause_inkhud_sample_for_interaction()
        self._inkhud_sample_job_key = key
        self._inkhud_bytes_per_tile = None
        self._inkhud_size_error = False
        self._inkhud_size_progress = (0, len(job["inkhud_tiles"]))
        if not job["inkhud_tiles"]:
            self._inkhud_bytes_per_tile = 0
            return
        self._inkhud_sample_after_id = self.after(0 if self.inkhud_tiles_cached(job) else 350,
                                                  lambda: self._run_inkhud_sample(key, job))

    def inkhud_tiles_cached(self, job: dict) -> bool:
        return all(self._preview_cache_get(
            self.inkhud_tile_cache, self.inkhud_export_tile_key(cli.Tile(z, x, y), job)) is not None
            for z, x, y in job["inkhud_tiles"])

    @staticmethod
    def inkhud_export_tile_key(tile: cli.Tile, job: dict) -> tuple:
        return DesktopApp.preview_tile_key(tile, job) + (job["inkhud_overlay_key"],)

    @staticmethod
    def pack_inkhud_pixels(image) -> bytes:
        import numpy as np
        grouped = (np.asarray(image) == 0).reshape(256, 32, 8)
        return np.packbits(grouped, axis=2, bitorder="little").squeeze(-1).T.tobytes()

    def render_inkhud_export_tile(self, tile: cli.Tile, job: dict, cancel=None) -> bytes | None:
        """One pixel/packing path shared by size calculation and both InkHUD exports."""
        from PIL import Image

        if cancel is not None and cancel.is_set():
            return None
        key = self.inkhud_export_tile_key(tile, job)
        raw = self._preview_cache_get(self.inkhud_tile_cache, key)
        if raw is not None:
            return raw
        overlay = job["inkhud_overlay"]
        image = None
        if not overlay.markers and not overlay.geojson_layers:
            image = self._preview_cache_get(self.preview_processed_cache, self.preview_tile_key(tile, job))
        if image is None:
            if job["source"] == "openfreemap-vector":
                rgba = self.render_preview_vector_tile(tile, job).convert("RGBA")
            else:
                rgba = self.render_preview_raster_tile(tile, job).convert("RGBA")
            rgb = Image.alpha_composite(Image.new("RGBA", rgba.size, "white"), rgba).convert("RGB")
            if cancel is not None and cancel.is_set():
                return None
            overlay._draw_geojson_on_tile(rgb, tile.z, tile.x, tile.y)
            overlay._draw_markers_on_tile(rgb, tile.z, tile.x, tile.y)
            image = cli.inkhud_process(rgb, float(job["contrast"]), float(job["brightness"]),
                                       protect_land="land" in job["elements"]["include"])
        raw = self.pack_inkhud_pixels(image.convert("L"))
        self._preview_cache_put(self.inkhud_tile_cache, key, raw, INKHUD_TILE_CACHE_SIZE)
        return raw

    def calculate_inkhud_size(self, job: dict, cancel: threading.Event, progress=None) -> int | None:
        positions = iter(job["inkhud_tiles"])
        pending = {}
        tile_data = []
        last_progress = 0.0
        try:
            while True:
                if cancel.is_set():
                    return None
                while len(pending) < INKHUD_SIZE_WORKERS:
                    position = next(positions, None)
                    if position is None:
                        break
                    z, x, y = position
                    future = self.inkhud_size_executor.submit(self.render_inkhud_export_tile,
                                                              cli.Tile(z=z, x=x, y=y), job, cancel)
                    pending[future] = position
                if not pending:
                    break
                done, _ = wait(pending, timeout=0.025, return_when=FIRST_COMPLETED)
                for future in done:
                    position = pending.pop(future)
                    raw = future.result()
                    if raw is None or cancel.is_set():
                        return None
                    tile_data.append((*position, raw))
                if done and progress is not None and time.monotonic() - last_progress >= 0.1:
                    progress(len(tile_data))
                    last_progress = time.monotonic()
        finally:
            for future in pending:
                future.cancel()
        if cancel.is_set():
            return None
        tile_data.sort(key=lambda item: item[:3])
        specs = job["inkhud_specs"]
        uniform = specs and len({s["grid"] for s in specs}) == 1 and not any(s.get("wrap") for s in specs)
        payloads = self._prepare_tile_payloads(tile_data)
        return self._inkhud_storage_bytes(tile_data, payloads, specs if uniform else None)

    def _run_inkhud_sample(self, key: tuple, job: dict) -> None:
        self._inkhud_sample_after_id = None
        if key != self._inkhud_sample_job_key:
            return
        interacting = self.map_drag_start is not None or (self.preview_thread and self.preview_thread.is_alive())
        if interacting and not self.inkhud_tiles_cached(job):
            self._inkhud_sample_after_id = self.after(150, lambda: self._run_inkhud_sample(key, job))
            return
        cancel = threading.Event()
        self._inkhud_sample_cancel = cancel

        def worker():
            try:
                def progress(done):
                    self.preview_results.put(("inkhud-progress", key, done, None))
                size = self.calculate_inkhud_size(job, cancel, progress)
                if size is not None and not cancel.is_set():
                    self.preview_results.put(("inkhud-size", key, size, None))
            except Exception as exc:
                if not cancel.is_set():
                    self.preview_results.put(("inkhud-error", key, str(exc), None))

        threading.Thread(target=worker, daemon=True, name="tile-size").start()

    def _apply_inkhud_sample(self, key: tuple, total_bytes: int) -> None:
        if key != self._inkhud_sample_job_key:
            return
        self._inkhud_bytes_per_tile = total_bytes
        count = self._inkhud_size_progress[1]
        self._inkhud_size_progress = (count, count)
        self.update_inkhud_flash_bars()

    def estimate_tiles(self, show_errors: bool = True, update_bars: bool = False) -> None:
        try:
            job = self.build_job()
            bbox = cli.BBox(**job["bbox"])
            tile_count = cli.count_tiles_for_bbox(bbox, job["zooms"])
        except Exception as exc:  # noqa: BLE001 - show validation errors in GUI.
            if show_errors:
                messagebox.showerror("Invalid export settings", str(exc))
            return

        if self.vars["mode"].get() in ("inkhud", "inkhud2"):
            self.update_inkhud_flash_bars()
            return
        else:
            self.vars["tile_count"].set(f"Estimate: {tile_count:,} tiles across zooms {job['zooms'][0]}-{job['zooms'][-1]}")
        # Flash bars update only on explicit Estimate click (InkHUD/InkHUD2 bars use a separate live path)
        if update_bars and self.vars["mode"].get() not in ("inkhud", "inkhud2"):
            self.draw_flash_bars(tile_count * 256 * 256 // 8)

    def refresh_preview(self) -> None:
        if self._inkhud_size_error:
            self._inkhud_sample_job_key = None
            self.update_inkhud_flash_bars()
        if self.preview_after_id is not None:
            self.after_cancel(self.preview_after_id)
        self.preview_after_id = None
        self.preview_cancel.set()
        try:
            job = self.build_job()
        except Exception as exc:  # noqa: BLE001 - show validation errors in GUI.
            messagebox.showerror("Cannot preview", str(exc))
            return

        self.preview_button.configure(state="disabled")
        self.preview_render_id += 1
        render_id = self.preview_render_id
        self.preview_cancel = threading.Event()
        self.preview_thread = threading.Thread(target=self.load_preview, args=(job, render_id, self.preview_cancel), daemon=True)
        self.preview_thread.start()

    def load_preview(self, job: dict[str, Any], render_id: int, cancel: threading.Event) -> None:
        try:
            def progress(image):
                self.preview_results.put(("image", render_id, image, job))

            image = self.make_preview_image(job, cancel, progress)
            if image is not None and not cancel.is_set():
                self.preview_results.put(("image", render_id, image, job))
        except Exception:  # noqa: BLE001 - report worker errors in GUI.
            if not cancel.is_set():
                self.preview_results.put(("error", render_id, None, job))
        finally:
            self.preview_results.put(("done", render_id, None, job))

    def poll_preview_results(self) -> None:
        # Workers never touch Tk. Discard stale results and coalesce partial frames.
        latest = None
        while not self.preview_results.empty():
            result = self.preview_results.get_nowait()
            kind, render_id, image, job = result
            if kind.startswith("inkhud-"):
                if render_id != self._inkhud_sample_job_key:
                    continue
                if kind == "inkhud-size":
                    self._apply_inkhud_sample(render_id, image)
                elif kind == "inkhud-progress":
                    self._inkhud_size_progress = (image, self._inkhud_size_progress[1])
                    self.update_inkhud_flash_bars()
                elif kind == "inkhud-error":
                    self._inkhud_size_error = True
                    self.messages.put(f"\nMap size calculation failed: {image}\n")
                    self.update_inkhud_flash_bars()
                continue
            if render_id != self.preview_render_id:
                continue
            if kind == "image":
                latest = result
            elif kind == "error":
                self.preview_failed()
            elif kind == "done":
                self.preview_button.configure(state="normal")
                self.schedule_preview_prefetch(job, render_id)
        if latest is not None:
            _, render_id, image, job = latest
            self.show_preview_image(image, render_id, job)
        self.after(16, self.poll_preview_results)

    def make_preview_image(self, job: dict[str, Any], cancel: threading.Event | None = None, progress=None):
        from PIL import Image

        cancel = cancel or threading.Event()
        width = job["canvas_width"]
        height = job["canvas_height"]
        pad = job.get("preview_pad", PREVIEW_PAD_PX)
        padded_width = width + 2 * pad
        padded_height = height + 2 * pad
        canvas = Image.new("RGB", (padded_width, padded_height), "#dfe5df")
        tile_jobs = self.preview_tiles(job)
        missing = []
        visible_missing = set()
        for tile_id, paste_x, paste_y in tile_jobs:
            image = self._preview_cache_get(self.preview_processed_cache, self.preview_tile_key(tile_id, job))
            if image is None:
                missing.append((tile_id, paste_x, paste_y))
                if self.preview_tile_visible(paste_x, paste_y, job):
                    visible_missing.add((paste_x, paste_y))
            else:
                canvas.paste(image, (paste_x, paste_y))

        def render_tile(tile_job):
            if cancel.is_set():
                return None
            tile_id, paste_x, paste_y = tile_job
            if job.get("source", "openfreemap-vector") == "openfreemap-vector":
                image = self.render_preview_vector_tile(tile_id, job)
            else:
                image = self.render_preview_raster_tile(tile_id, job)
            if cancel.is_set():
                return None
            image = self.convert_preview_tile(image, job).convert("RGB")
            self._preview_cache_put(self.preview_processed_cache, self.preview_tile_key(tile_id, job), image)
            return paste_x, paste_y, image

        # Bound in-flight work so cancelled views and speculative prefetch cannot
        # fill the executor queue ahead of the next navigation request.
        pending = set()
        remaining = iter(missing)
        published = False
        try:
            while True:
                if cancel.is_set():
                    return None
                if missing and not visible_missing and not published and progress is not None:
                    ready = canvas.copy()
                    self.draw_preview_attribution(ready, pad, width, height)
                    progress(ready)
                    published = True
                while len(pending) < job.get("preview_workers", 8):
                    tile_job = next(remaining, None)
                    if tile_job is None:
                        break
                    pending.add(self.preview_executor.submit(render_tile, tile_job))
                if not pending:
                    break
                done, pending = wait(pending, timeout=0.025, return_when=FIRST_COMPLETED)
                for future in done:
                    result = future.result()
                    if result is not None:
                        paste_x, paste_y, tile_image = result
                        canvas.paste(tile_image, (paste_x, paste_y))
                        visible_missing.discard((paste_x, paste_y))
        finally:
            for future in pending:
                future.cancel()

        self.draw_preview_attribution(canvas, pad, width, height)
        return canvas

    @staticmethod
    def preview_tile_visible(x: int, y: int, job: dict) -> bool:
        pad = job.get("preview_pad", PREVIEW_PAD_PX)
        return x < pad + job["canvas_width"] and x + 256 > pad and y < pad + job["canvas_height"] and y + 256 > pad

    @staticmethod
    def preview_tiles(job: dict) -> list:
        zoom = job["preview_zoom"]
        pad = job.get("preview_pad", PREVIEW_PAD_PX)
        width = job["canvas_width"] + 2 * pad
        height = job["canvas_height"] + 2 * pad
        cx, cy = DesktopApp.lon_lat_to_world_pixel(job["preview_lon"], job["preview_lat"], zoom)
        left, top = cx - width / 2, cy - height / 2
        n = 2 ** zoom
        tiles = []
        for x in range(math.floor(left / 256), math.ceil((left + width) / 256)):
            for y in range(max(0, math.floor(top / 256)), min(n, math.ceil((top + height) / 256))):
                tiles.append((cli.Tile(z=zoom, x=x % n, y=y), round(x * 256 - left), round(y * 256 - top)))
        tiles.sort(key=lambda item: (not DesktopApp.preview_tile_visible(item[1], item[2], job),
                                    (item[1] + 128 - width / 2) ** 2 + (item[2] + 128 - height / 2) ** 2))
        return tiles

    def cached_preview_image(self, job: dict):
        from PIL import Image

        pad = job.get("preview_pad", PREVIEW_PAD_PX)
        canvas = Image.new("RGB", (job["canvas_width"] + 2 * pad, job["canvas_height"] + 2 * pad), "#dfe5df")
        for tile, x, y in self.preview_tiles(job):
            image = self._preview_cache_get(self.preview_processed_cache, self.preview_tile_key(tile, job))
            if image is None:
                if self.preview_tile_visible(x, y, job):
                    return None
            else:
                canvas.paste(image, (x, y))
        self.draw_preview_attribution(canvas, pad, job["canvas_width"], job["canvas_height"])
        return canvas

    def cancel_preview_prefetch(self) -> None:
        self.preview_prefetch_cancel.set()
        if self.preview_prefetch_after_id is not None:
            self.after_cancel(self.preview_prefetch_after_id)
            self.preview_prefetch_after_id = None

    def schedule_preview_prefetch(self, job: dict, render_id: int) -> None:
        self.cancel_preview_prefetch()
        self.preview_prefetch_cancel = threading.Event()
        cancel = self.preview_prefetch_cancel
        max_zoom = self.max_preview_zoom_for_style(job["style"])

        def start():
            self.preview_prefetch_after_id = None
            if render_id != self.preview_render_id or cancel.is_set():
                return

            def worker():
                for delta in (1, -1, 2, -2):
                    zoom = job["preview_zoom"] + delta
                    if cancel.is_set():
                        return
                    if MIN_PREVIEW_ZOOM <= zoom <= max_zoom:
                        nearby = dict(job, preview_zoom=zoom, preview_pad=0, preview_workers=4)
                        try:
                            self.make_preview_image(nearby, cancel)
                        except Exception:
                            return  # Speculative work must never affect the visible map.

            threading.Thread(target=worker, daemon=True, name="preview-prefetch").start()

        self.preview_prefetch_after_id = self.after(250, start)

    @staticmethod
    def preview_tile_key(tile: cli.Tile, job: dict) -> tuple:
        return (job.get("source"), job.get("urlTemplate"), tile.z, tile.x, tile.y,
                job.get("style"), tuple(sorted(job["elements"]["include"])),
                job["mode"], job["brightness"], job["contrast"], job["threshold"], job.get("colors", 256),
                bool(job.get("compact_nrf", False)))

    def _preview_cache_get(self, cache: OrderedDict, key: tuple):
        with self.preview_cache_lock:
            image = cache.get(key)
            if image is not None:
                cache.move_to_end(key)
            return image

    def _preview_cache_put(self, cache: OrderedDict, key: tuple, image, limit: int = PREVIEW_CACHE_TILES) -> None:
        with self.preview_cache_lock:
            cache[key] = image
            cache.move_to_end(key)
            while len(cache) > limit:
                cache.popitem(last=False)

    def draw_preview_attribution(self, canvas, pad: int = 0, viewport_width: int | None = None,
                                  viewport_height: int | None = None) -> None:
        from PIL import ImageDraw, ImageFont

        draw = ImageDraw.Draw(canvas)
        text = "(c) OpenStreetMap contributors - export preview"
        font = ImageFont.load_default()
        box = draw.textbbox((0, 0), text, font=font)
        width = box[2] - box[0] + 10
        height = box[3] - box[1] + 8
        # Anchor to the visible viewport's corner, not the padded canvas's corner —
        # otherwise this would sit in the hidden margin, off-screen until dragged into view.
        vw = viewport_width if viewport_width is not None else canvas.width - 2 * pad
        vh = viewport_height if viewport_height is not None else canvas.height - 2 * pad
        x = pad + vw - width - 8
        y = pad + vh - height - 8
        draw.rectangle([x, y, x + width, y + height], fill="#ffffff", outline="#b8c4bc")
        draw.text((x + 5, y + 4), text, fill="#17211b", font=font)

    @staticmethod
    def lon_lat_to_world_pixel(lon: float, lat: float, z: int) -> tuple[float, float]:
        lat = max(min(lat, cli.MAX_MERCATOR_LAT), -cli.MAX_MERCATOR_LAT)
        scale = 256 * (2**z)
        x = (lon + 180.0) / 360.0 * scale
        lat_rad = math.radians(lat)
        y = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * scale
        return x, y

    @staticmethod
    def world_pixel_to_lon_lat(x: float, y: float, z: int) -> tuple[float, float]:
        scale = 256 * (2**z)
        lon = (x / scale) * 360.0 - 180.0
        mercator = math.pi * (1 - 2 * y / scale)
        lat = math.degrees(math.atan(math.sinh(mercator)))
        return cli.normalize_lon(lon), lat

    def current_map_bbox(self) -> cli.BBox:
        return self.map_bbox_at_zoom(self.map_zoom)

    def toggle_inkhud2_tile(self, cx: int, cy: int) -> None:
        zoom = self.map_zoom
        width = max(self.map_canvas.winfo_width(), 320)
        height = max(self.map_canvas.winfo_height(), 260)
        cx_world, cy_world = self.lon_lat_to_world_pixel(self.map_center_lon, self.map_center_lat, zoom)
        tx = int(math.floor((cx_world - width / 2 + cx) / 256))
        ty = int(math.floor((cy_world - height / 2 + cy) / 256))
        if not 0 <= ty < 2 ** zoom:
            return
        tx %= 2 ** zoom
        tiles = self.inkhud2_selected_tiles.setdefault(zoom, set())
        tile = (tx, ty)
        if tile in tiles:
            tiles.discard(tile)
            if not tiles:
                del self.inkhud2_selected_tiles[zoom]
        else:
            tiles.add(tile)
        self.draw_tile_selection_overlay()
        self.draw_tile_grid_overlay()
        self.update_inkhud_flash_bars()
        self.update_inkhud2_info()

    def _add_grid_tiles(self) -> None:
        z = self.map_zoom
        n = self._grid_for_zoom(z)
        start_tx, start_ty = self._inkhud_grid_origin(self.map_center_lon, self.map_center_lat, z, n)
        tiles = self.inkhud2_selected_tiles.setdefault(z, set())
        for ddx in range(n):
            for ddy in range(n):
                tiles.add(((start_tx + ddx) % (2 ** z), start_ty + ddy))
        self.draw_tile_selection_overlay()
        self.draw_tile_grid_overlay()
        self.update_inkhud_flash_bars()
        self.update_inkhud2_info()

    def _clear_inkhud2_tiles(self) -> None:
        self.inkhud2_selected_tiles.clear()
        self.map_canvas.delete("tile-selection")
        self.update_inkhud_flash_bars()
        self.update_inkhud2_info()

    def draw_tile_grid_overlay(self) -> None:
        self.map_canvas.delete("tile-grid")
        if self.vars["mode"].get() != "inkhud2":
            return
        zoom = self.map_zoom
        width = max(self.map_canvas.winfo_width(), 320)
        height = max(self.map_canvas.winfo_height(), 260)
        cx_world, cy_world = self.lon_lat_to_world_pixel(self.map_center_lon, self.map_center_lat, zoom)
        left_world = cx_world - width / 2
        top_world  = cy_world - height / 2
        tx_min = int(left_world / 256)
        ty_min = int(top_world / 256)
        tx_max = int((left_world + width) / 256) + 1
        ty_max = int((top_world + height) / 256) + 1
        for tx in range(tx_min, tx_max + 1):
            x = tx * 256 - left_world
            self.map_canvas.create_line(x, 0, x, height, fill="#777777", width=1, dash=(3, 6), tags=("tile-grid",))
        for ty in range(ty_min, ty_max + 1):
            y = ty * 256 - top_world
            self.map_canvas.create_line(0, y, width, y, fill="#777777", width=1, dash=(3, 6), tags=("tile-grid",))

    def draw_tile_selection_overlay(self) -> None:
        self.map_canvas.delete("tile-selection")
        if self.vars["mode"].get() != "inkhud2" or not self.inkhud2_selected_tiles:
            return
        view_zoom = self.map_zoom
        width = max(self.map_canvas.winfo_width(), 320)
        height = max(self.map_canvas.winfo_height(), 260)
        cx_world, cy_world = self.lon_lat_to_world_pixel(self.map_center_lon, self.map_center_lat, view_zoom)
        left_world = cx_world - width / 2
        top_world  = cy_world - height / 2
        for z, tiles in self.inkhud2_selected_tiles.items():
            if z < view_zoom:
                continue  # hide zoomed-out tiles when viewing at finer detail
            scale = 2 ** (view_zoom - z)  # >1 when zoomed in past tile zoom, <1 when zoomed out
            tile_px = 256 * scale
            for tx, ty in tiles:
                x0 = tx * tile_px - left_world
                y0 = ty * tile_px - top_world
                x1, y1 = x0 + tile_px, y0 + tile_px
                if x1 < 0 or x0 > width or y1 < 0 or y0 > height:
                    continue
                self.map_canvas.create_rectangle(
                    x0, y0, x1, y1,
                    fill="#3a9e5f", stipple="gray25", outline="#1a6e40", width=2,
                    tags=("tile-selection",)
                )
                if tile_px > 24:
                    self.map_canvas.create_text(
                        max(x0 + 3, 0), max(y0 + 2, 0), anchor="nw",
                        text=f"z{z}", fill="#0a4020", font=("Segoe UI", 8, "bold"),
                        tags=("tile-selection",)
                    )

    @staticmethod
    def _compress_inkhud_lz4(raw: bytes | bytearray | list[int]) -> bytes:
        return DesktopApp._cached_inkhud_lz4(bytes(raw))

    @staticmethod
    @lru_cache(maxsize=INKHUD_TILE_CACHE_SIZE)
    def _cached_inkhud_lz4(raw_bytes: bytes) -> bytes:
        return lz4.block.compress(
            raw_bytes,
            mode=DesktopApp.INKHUD_LZ4_MODE,
            compression=DesktopApp.INKHUD_LZ4_LEVEL,
            store_size=False,
        )

    @staticmethod
    def _encode_inkhud_tile(raw: bytes | bytearray | list[int]) -> tuple[int, bytes]:
        raw_bytes = raw if isinstance(raw, (bytes, bytearray)) else bytes(raw)
        if raw_bytes and raw_bytes.count(0x00) == len(raw_bytes):
            return DesktopApp.INKHUD_TILE_KIND_WHITE, b""
        if raw_bytes and raw_bytes.count(0xFF) == len(raw_bytes):
            return DesktopApp.INKHUD_TILE_KIND_BLACK, b""
        return DesktopApp.INKHUD_TILE_KIND_LZ4, DesktopApp._compress_inkhud_lz4(raw_bytes)

    @staticmethod
    def _smallest_uint_type(values: list[int]) -> str:
        max_value = max(values, default=0)
        if max_value <= 0xFF:
            return "uint8_t"
        if max_value <= 0xFFFF:
            return "uint16_t"
        return "uint32_t"

    @staticmethod
    def _tile_count_type(tile_count: int) -> str:
        if tile_count <= 0xFFFF:
            return "uint16_t"
        return "uint32_t"

    @staticmethod
    def _ctype_size(type_name: str) -> int:
        return {
            "uint8_t": 1,
            "uint16_t": 2,
            "uint32_t": 4,
        }[type_name]

    @staticmethod
    def _prepare_tile_payloads(tile_data: list[tuple[int, int, int, list[int]]]) -> dict[str, Any]:
        unique_payloads: list[bytes] = []
        payload_index_by_bytes: dict[bytes, int] = {}
        tile_kinds: list[int] = []
        compressed_indexes: list[int | None] = []
        compressed_sizes: list[int] = []

        for _, _, _, raw in tile_data:
            kind, compressed = DesktopApp._encode_inkhud_tile(raw)
            tile_kinds.append(kind)
            if kind != DesktopApp.INKHUD_TILE_KIND_LZ4:
                compressed_indexes.append(None)
                compressed_sizes.append(0)
                continue
            payload_index = payload_index_by_bytes.get(compressed)
            if payload_index is None:
                payload_index = len(unique_payloads)
                payload_index_by_bytes[compressed] = payload_index
                unique_payloads.append(compressed)
            compressed_indexes.append(payload_index)
            compressed_sizes.append(len(compressed))

        payload_offsets: list[int] = []
        running_offset = 0
        for payload in unique_payloads:
            payload_offsets.append(running_offset)
            running_offset += len(payload)

        tile_offsets = [payload_offsets[idx] if idx is not None else 0 for idx in compressed_indexes]
        total_payload_bytes = sum(len(payload) for payload in unique_payloads)
        compressed_tile_count = sum(1 for kind in tile_kinds if kind == DesktopApp.INKHUD_TILE_KIND_LZ4)
        white_tiles = sum(1 for kind in tile_kinds if kind == DesktopApp.INKHUD_TILE_KIND_WHITE)
        black_tiles = sum(1 for kind in tile_kinds if kind == DesktopApp.INKHUD_TILE_KIND_BLACK)

        return {
            "unique_payloads": unique_payloads,
            "payload_offsets": payload_offsets,
            "tile_kinds": tile_kinds,
            "compressed_sizes": compressed_sizes,
            "tile_offsets": tile_offsets,
            "total_payload_bytes": total_payload_bytes,
            "compressed_tile_count": compressed_tile_count,
            "white_tiles": white_tiles,
            "black_tiles": black_tiles,
        }

    @staticmethod
    def _payload_storage_bytes(unique_payloads: list[bytes], total_payload_bytes: int) -> int:
        return total_payload_bytes if unique_payloads else 1

    @staticmethod
    def _inkhud_storage_bytes(tile_data, payloads: dict, zoom_specs=None) -> int:
        """Exact declared map-data bytes, using the exporter's deduplicated offsets."""
        if zoom_specs is not None:
            positions = [[int(spec[name]) for spec in zoom_specs] for name in ("zoom", "tx", "ty")]
        else:
            positions = [[int(tile[index]) for tile in tile_data] for index in (0, 1, 2)]
        arrays = positions + [payloads["tile_kinds"], payloads["compressed_sizes"], payloads["tile_offsets"]]
        return (4 + DesktopApp._ctype_size(DesktopApp._tile_count_type(len(tile_data)))
                + sum(len(values) * DesktopApp._ctype_size(DesktopApp._smallest_uint_type(values))
                      for values in arrays)
                + DesktopApp._payload_storage_bytes(payloads["unique_payloads"], payloads["total_payload_bytes"]))

    @staticmethod
    def _build_tile_header(tile_data: list[tuple[int, int, int, list[int]]], style: str, label: str, extra_comments: list[str] | None = None) -> tuple[str, int]:
        """Compress tile_data with LZ4 and return (header_text, total_compressed_bytes).

        tile_data: list of (zoom, tx, ty, raw_bytes)
        Returns the full MapTile.h content and the total compressed byte count.
        """
        zoom_set = sorted(set(t[0] for t in tile_data))
        payloads = DesktopApp._prepare_tile_payloads(tile_data)
        unique_payloads = payloads["unique_payloads"]
        payload_offsets = payloads["payload_offsets"]
        tile_kinds = payloads["tile_kinds"]
        compressed_sizes = payloads["compressed_sizes"]
        tile_offsets = payloads["tile_offsets"]
        total_payload_bytes = payloads["total_payload_bytes"]
        compressed_tile_count = payloads["compressed_tile_count"]
        white_tiles = payloads["white_tiles"]
        black_tiles = payloads["black_tiles"]

        zoom_arr = ", ".join(str(int(t[0])) for t in tile_data)
        tx_arr = ", ".join(str(int(t[1])) for t in tile_data)
        ty_arr = ", ".join(str(int(t[2])) for t in tile_data)
        kind_arr = ", ".join(str(kind) for kind in tile_kinds)
        size_arr = ", ".join(str(size) for size in compressed_sizes)
        offset_arr = ", ".join(str(offset) for offset in tile_offsets)

        count_type = DesktopApp._tile_count_type(len(tile_data))
        zoom_type = DesktopApp._smallest_uint_type([int(t[0]) for t in tile_data])
        tx_type = DesktopApp._smallest_uint_type([int(t[1]) for t in tile_data])
        ty_type = DesktopApp._smallest_uint_type([int(t[2]) for t in tile_data])
        kind_type = DesktopApp._smallest_uint_type(tile_kinds)
        size_type = DesktopApp._smallest_uint_type(compressed_sizes)
        offset_type = DesktopApp._smallest_uint_type(tile_offsets)
        deduped_tiles = compressed_tile_count - len(unique_payloads)
        total_bytes = DesktopApp._inkhud_storage_bytes(tile_data, payloads)

        lines = [
            "#pragma once",
            "#include <stdint.h>",
            "",
            f"// {style} {label}: {len(tile_data)} tiles, zooms [{', '.join(str(z) for z in zoom_set)}]",
            f"// Each tile is 256x256px = 8192 bytes uncompressed, stored here as raw LZ4 blocks.",
            f"// LZ4 uses high-compression mode in the exporter; the firmware decoder is unchanged.",
            f"// Byte layout is COLUMN-MAJOR: bytes are packed as [bx=0..31][y=0..255], not row-major.",
            f"// To read pixel (px, py): byte = tile[(px/8)*256 + py], bit = px%8",
            f"// map_tile_kinds: 0=LZ4 payload, 1=all-white tile, 2=all-black tile",
            f"// Identical compressed tiles are stored once and referenced by offset.",
            f"// unique payloads: {len(unique_payloads)} / {compressed_tile_count} compressed tiles ({deduped_tiles} deduplicated)",
            f"// sentinels: {white_tiles} white, {black_tiles} black",
            f"// Firmware: search map_tile_zooms/tx/ty for (zoom,tx,ty), then decompress",
            f"// map_tile_data + map_tile_offsets[i] using map_tile_sizes[i] bytes into an 8192-byte buffer,",
            f"// or synthesize a solid tile when map_tile_kinds[i] is a sentinel.",
        ]
        if extra_comments:
            lines.extend(f"// {c}" for c in extra_comments)
        lines += [
            "",
            f"static const uint8_t map_tile_layout = {DesktopApp.INKHUD_TILE_LAYOUT_SPARSE};",
            "static const uint8_t map_tile_grid_cols = 0;",
            "static const uint8_t map_tile_grid_rows = 0;",
            "static const uint8_t map_tile_block_count = 0;",
            f"static const {count_type} map_tile_count = {len(tile_data)};",
            f"static const {zoom_type} map_tile_zooms[]     = {{ {zoom_arr} }};",
            f"static const {tx_type} map_tile_tx[]        = {{ {tx_arr} }};",
            f"static const {ty_type} map_tile_ty[]        = {{ {ty_arr} }};",
            "static const uint8_t map_tile_block_zooms[] = {};",
            "static const uint16_t map_tile_block_tx[] = {};",
            "static const uint16_t map_tile_block_ty[] = {};",
            f"static const {kind_type} map_tile_kinds[]     = {{ {kind_arr} }};",
            f"static const {size_type} map_tile_sizes[]     = {{ {size_arr} }};",
            f"static const {offset_type} map_tile_offsets[] = {{ {offset_arr} }};",
            "",
            "static const uint8_t map_tile_data[] = {",
        ]
        if unique_payloads:
            for idx, payload in enumerate(unique_payloads):
                lines.append(f"    // blob {idx}, offset {payload_offsets[idx]}, {len(payload)} bytes")
                for i in range(0, len(payload), 16):
                    lines.append("    " + ", ".join(f"0x{b:02X}" for b in payload[i : i + 16]) + ",")
        else:
            lines.append("    0x00,  // padding byte when all tiles are sentinel-filled")
        lines.append("};")

        return "\n".join(lines), total_bytes

    # Map/MapTile.bin binary format (little-endian), read by MapTileSD.cpp on the device.
    _BIN_MAGIC = b"MTB1"
    _BIN_HEADER = "<4sBBBBII"  # magic, layout, gridCols, gridRows, blockCount, tileCount, dataSize
    _BIN_POSITION = "<BHH"  # zoom, tx, ty
    _BIN_PAYLOAD = "<BHI"  # kind, size, offset

    @staticmethod
    def _build_tile_binary(tile_data: list[tuple[int, int, int, list[int]]]) -> bytes:
        """Sparse-layout equivalent of _build_tile_header, as Map/MapTile.bin bytes."""
        payloads = DesktopApp._prepare_tile_payloads(tile_data)
        data_blob = b"".join(payloads["unique_payloads"])

        out = bytearray()
        out += struct.pack(
            DesktopApp._BIN_HEADER, DesktopApp._BIN_MAGIC,
            DesktopApp.INKHUD_TILE_LAYOUT_SPARSE, 0, 0, 0, len(tile_data), len(data_blob),
        )
        for zoom, tx, ty, _ in tile_data:
            out += struct.pack(DesktopApp._BIN_POSITION, zoom, tx, ty)
        for kind, size, offset in zip(payloads["tile_kinds"], payloads["compressed_sizes"], payloads["tile_offsets"]):
            out += struct.pack(DesktopApp._BIN_PAYLOAD, kind, size, offset)
        out += data_blob
        return bytes(out)

    @staticmethod
    def _build_grid_tile_binary(
        tile_data: list[tuple[int, int, int, list[int]]],
        zoom_specs: list[dict[str, Any]],
        cols: int,
        rows: int,
    ) -> bytes:
        """Grid-layout equivalent of _build_grid_tile_header, as Map/MapTile.bin bytes."""
        payloads = DesktopApp._prepare_tile_payloads(tile_data)
        data_blob = b"".join(payloads["unique_payloads"])

        out = bytearray()
        out += struct.pack(
            DesktopApp._BIN_HEADER, DesktopApp._BIN_MAGIC,
            DesktopApp.INKHUD_TILE_LAYOUT_GRID, cols, rows, len(zoom_specs), len(tile_data), len(data_blob),
        )
        for spec in zoom_specs:
            out += struct.pack(DesktopApp._BIN_POSITION, int(spec["zoom"]), int(spec["tx"]), int(spec["ty"]))
        for kind, size, offset in zip(payloads["tile_kinds"], payloads["compressed_sizes"], payloads["tile_offsets"]):
            out += struct.pack(DesktopApp._BIN_PAYLOAD, kind, size, offset)
        out += data_blob
        return bytes(out)

    @staticmethod
    def _build_grid_tile_header(
        tile_data: list[tuple[int, int, int, list[int]]],
        style: str,
        label: str,
        zoom_specs: list[dict[str, Any]],
        cols: int,
        rows: int,
        extra_comments: list[str] | None = None,
    ) -> tuple[str, int]:
        zoom_set = sorted(set(t[0] for t in tile_data))
        payloads = DesktopApp._prepare_tile_payloads(tile_data)
        unique_payloads = payloads["unique_payloads"]
        payload_offsets = payloads["payload_offsets"]
        tile_kinds = payloads["tile_kinds"]
        compressed_sizes = payloads["compressed_sizes"]
        tile_offsets = payloads["tile_offsets"]
        total_payload_bytes = payloads["total_payload_bytes"]
        compressed_tile_count = payloads["compressed_tile_count"]
        white_tiles = payloads["white_tiles"]
        black_tiles = payloads["black_tiles"]

        block_zooms = [int(spec["zoom"]) for spec in zoom_specs]
        block_tx = [int(spec["tx"]) for spec in zoom_specs]
        block_ty = [int(spec["ty"]) for spec in zoom_specs]

        kind_arr = ", ".join(str(kind) for kind in tile_kinds)
        size_arr = ", ".join(str(size) for size in compressed_sizes)
        offset_arr = ", ".join(str(offset) for offset in tile_offsets)
        block_zoom_arr = ", ".join(str(z) for z in block_zooms)
        block_tx_arr = ", ".join(str(tx) for tx in block_tx)
        block_ty_arr = ", ".join(str(ty) for ty in block_ty)

        count_type = DesktopApp._tile_count_type(len(tile_data))
        block_zoom_type = DesktopApp._smallest_uint_type(block_zooms)
        block_tx_type = DesktopApp._smallest_uint_type(block_tx)
        block_ty_type = DesktopApp._smallest_uint_type(block_ty)
        kind_type = DesktopApp._smallest_uint_type(tile_kinds)
        size_type = DesktopApp._smallest_uint_type(compressed_sizes)
        offset_type = DesktopApp._smallest_uint_type(tile_offsets)
        deduped_tiles = compressed_tile_count - len(unique_payloads)
        total_bytes = DesktopApp._inkhud_storage_bytes(tile_data, payloads, zoom_specs)

        lines = [
            "#pragma once",
            "#include <stdint.h>",
            "",
            f"// {style} {label}: {len(tile_data)} tiles, zooms [{', '.join(str(z) for z in zoom_set)}]",
            f"// Each tile is 256x256px = 8192 bytes uncompressed, stored here as raw LZ4 blocks.",
            f"// LZ4 uses high-compression mode in the exporter; the firmware decoder is unchanged.",
            f"// Byte layout is COLUMN-MAJOR: bytes are packed as [bx=0..31][y=0..255], not row-major.",
            f"// To read pixel (px, py): byte = tile[(px/8)*256 + py], bit = px%8",
            f"// Compact fixed-grid metadata layout: one block origin per zoom, tile positions reconstructed on device.",
            f"// map_tile_kinds: 0=LZ4 payload, 1=all-white tile, 2=all-black tile",
            f"// grid: {cols}x{rows}, blocks: {len(zoom_specs)}",
            f"// unique payloads: {len(unique_payloads)} / {compressed_tile_count} compressed tiles ({deduped_tiles} deduplicated)",
            f"// sentinels: {white_tiles} white, {black_tiles} black",
            f"// Firmware: block i starts at tile index i * (grid_cols * grid_rows) with local order tx-major, ty-minor.",
        ]
        if extra_comments:
            lines.extend(f"// {c}" for c in extra_comments)
        lines += [
            "",
            f"static const uint8_t map_tile_layout = {DesktopApp.INKHUD_TILE_LAYOUT_GRID};",
            f"static const uint8_t map_tile_grid_cols = {cols};",
            f"static const uint8_t map_tile_grid_rows = {rows};",
            f"static const uint8_t map_tile_block_count = {len(zoom_specs)};",
            f"static const {count_type} map_tile_count = {len(tile_data)};",
            "static const uint8_t map_tile_zooms[] = {};",
            "static const uint16_t map_tile_tx[] = {};",
            "static const uint16_t map_tile_ty[] = {};",
            f"static const {block_zoom_type} map_tile_block_zooms[] = {{ {block_zoom_arr} }};",
            f"static const {block_tx_type} map_tile_block_tx[] = {{ {block_tx_arr} }};",
            f"static const {block_ty_type} map_tile_block_ty[] = {{ {block_ty_arr} }};",
            f"static const {kind_type} map_tile_kinds[]     = {{ {kind_arr} }};",
            f"static const {size_type} map_tile_sizes[]     = {{ {size_arr} }};",
            f"static const {offset_type} map_tile_offsets[] = {{ {offset_arr} }};",
            "",
            "static const uint8_t map_tile_data[] = {",
        ]
        if unique_payloads:
            for idx, payload in enumerate(unique_payloads):
                lines.append(f"    // blob {idx}, offset {payload_offsets[idx]}, {len(payload)} bytes")
                for i in range(0, len(payload), 16):
                    lines.append("    " + ", ".join(f"0x{b:02X}" for b in payload[i : i + 16]) + ",")
        else:
            lines.append("    0x00,  // padding byte when all tiles are sentinel-filled")
        lines.append("};")

        return "\n".join(lines), total_bytes

    def _global_grid(self) -> int:
        try:
            return int(self.vars["inkhud_grid"].get()[0])
        except (ValueError, IndexError, KeyError):
            return 4

    def _grid_for_zoom(self, z: int) -> int:
        """Grid size (g, meaning a gxg tile block) for zoom z: the per-zoom
        override if one is set, otherwise the global grid value."""
        return min(max(1, int(self.inkhud_zoom_grids.get(z, self._global_grid()))), 8, 2 ** z)

    @staticmethod
    def _inkhud_grid_origin(lon: float, lat: float, z: int, g: int = 4, anchor_z: int | None = None) -> tuple[int, int]:
        """Return (gx0, gy0) — top-left tile of the gxg export grid at zoom z.

        Uses floor(ftx - g/2 + 0.5) so the tile containing the center point is
        always inside the grid and the grid is as symmetric as possible around it.
        anchor_z is accepted for API compatibility but ignored — per-zoom computation
        avoids cross-zoom integer truncation errors that cause coverage gaps.
        """
        n = 2 ** z
        g = min(max(1, g), n)
        lat = max(-cli.MAX_MERCATOR_LAT, min(cli.MAX_MERCATOR_LAT, lat))
        lon = cli.normalize_lon(lon)
        cx = (lon + 180.0) / 360.0 * n
        cy = (1.0 - math.log(math.tan(math.radians(lat)) + 1.0 / math.cos(math.radians(lat))) / math.pi) / 2.0 * n
        gx0 = int(math.floor(cx - g / 2.0 + 0.5))
        gy0 = max(0, min(n - g, int(math.floor(cy - g / 2.0 + 0.5))))
        return gx0, gy0

    def draw_inkhud_coverage_overlay(self) -> None:
        # create_text()/create_rectangle() involve GDI font rasterization that's
        # expensive enough (measured up to ~400ms with a wide zoom range) to cause
        # visible drag jitter if redone from scratch on every call. Reuse existing
        # canvas items via coords()/itemconfigure() when the zoom count is unchanged
        # — this is the common case during a drag, where only position changes.
        items = self._inkhud_coverage_items
        # Cached ids go stale whenever something else does map_canvas.delete("all")
        # (e.g. a full preview re-render) — detect that instead of silently failing
        # to redraw (coords()/itemconfigure() on a deleted id is a harmless no-op).
        if items and self.map_canvas.type(items[0][0]) is None:
            items = []
        if self.vars["mode"].get() != "inkhud" or not self.vars["show_inkhud_coverage"].get():
            for rect_id, text_id in items:
                self.map_canvas.delete(rect_id, text_id)
            self._inkhud_coverage_items = []
            return
        try:
            min_zoom = int(self.vars["min_zoom"].get())
            max_zoom = int(self.vars["max_zoom"].get())
        except (ValueError, Exception):
            return

        view_zoom = self.map_zoom
        width = max(self.map_canvas.winfo_width(), 320)
        height = max(self.map_canvas.winfo_height(), 260)
        cx_world, cy_world = self.lon_lat_to_world_pixel(self.map_center_lon, self.map_center_lat, view_zoom)
        left_world = cx_world - width / 2
        top_world  = cy_world - height / 2

        colors = ["#e63946", "#f4a261", "#2a9d8f", "#457b9d", "#6a4c93", "#e9c46a"]

        active_zooms = [z for z in range(min_zoom, max_zoom + 1) if z not in self.inkhud_omit_zooms]

        # Item count changed (zoom range/omits edited) — rebuild from scratch.
        if len(items) != len(active_zooms):
            for rect_id, text_id in items:
                self.map_canvas.delete(rect_id, text_id)
            items = []
            for _ in active_zooms:
                rect_id = self.map_canvas.create_rectangle(0, 0, 0, 0, fill="", tags=("inkhud-coverage",))
                text_id = self.map_canvas.create_text(0, 0, anchor="nw", font=("Segoe UI", 9, "bold"), tags=("inkhud-coverage",))
                items.append((rect_id, text_id))
            self._inkhud_coverage_items = items

        # Anchor to max_zoom: snapping error is 0.5 tiles at max_zoom = tiny at coarser views.
        for i, z in enumerate(active_zooms):
            g = self._grid_for_zoom(z)
            gx0, gy0 = self._inkhud_grid_origin(self.map_center_lon, self.map_center_lat, z, g, anchor_z=max_zoom)
            gx1, gy1 = gx0 + g, gy0 + g

            scale = 2 ** (view_zoom - z)
            tile_px = 256 * scale

            x0 = gx0 * tile_px - left_world
            y0 = gy0 * tile_px - top_world
            x1 = gx1 * tile_px - left_world
            y1 = gy1 * tile_px - top_world

            color = colors[i % len(colors)]
            rect_id, text_id = items[i]
            self.map_canvas.coords(rect_id, x0, y0, x1, y1)
            self.map_canvas.itemconfigure(rect_id, outline=color, width=2)
            label_x = max(x0 + 4, 2)
            label_y = max(y0 + 2, 2)
            self.map_canvas.coords(text_id, label_x, label_y)
            self.map_canvas.itemconfigure(text_id, text=f"z{z}", fill=color)

    def _inkhud2_coverage_bbox(self, base_zoom: int) -> cli.BBox:
        """The 3x3 tile geographic bbox centered on the map center at base_zoom — identical to what InkHUD exports."""
        clng, clat = self.map_center_lon, self.map_center_lat
        tx, ty = cli.lonlat_to_tile(clng, clat, base_zoom)
        n = 2 ** base_zoom
        eps = 1e-6
        west  = (tx - 1) / n * 360 - 180
        east  = (tx + 2) / n * 360 - 180 - eps
        north = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (ty - 1) / n))))
        south = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (ty + 2) / n)))) + eps
        return cli.BBox(west=west, south=south, east=east, north=north)

    def map_bbox_at_zoom(self, zoom: int) -> cli.BBox:
        width = max(self.map_canvas.winfo_width(), 320)
        height = max(self.map_canvas.winfo_height(), 260)
        center_x, center_y = self.lon_lat_to_world_pixel(self.map_center_lon, self.map_center_lat, zoom)
        west, north = self.world_pixel_to_lon_lat(center_x - width / 2, center_y - height / 2, zoom)
        east, south = self.world_pixel_to_lon_lat(center_x + width / 2, center_y + height / 2, zoom)
        return cli.BBox(west=west, south=south, east=east, north=north)

    def draw_preview_placeholder(self, text: str) -> None:
        self.map_canvas.delete("all")
        width = max(self.map_canvas.winfo_width(), 320)
        height = max(self.map_canvas.winfo_height(), 260)
        self.map_canvas.create_rectangle(0, 0, width, height, fill="#edf2ee", outline="")
        self.map_canvas.create_text(width / 2, height / 2, text=text, fill="#102019", font=("Segoe UI", 11), justify="center")

    def draw_zoom_badge(self) -> None:
        self.map_canvas.delete("zoom-badge")
        self.map_canvas.create_oval(12, 12, 48, 48, fill="#ffffff", outline="#d7e2db", width=1, tags=("zoom-badge",))
        self.map_canvas.create_text(30, 30, text=str(self.map_zoom), fill="#102019", font=("Segoe UI", 12, "bold"), tags=("zoom-badge",))

    def draw_center_marker(self) -> None:
        self.map_canvas.delete("center-marker")
        width = max(self.map_canvas.winfo_width(), 320)
        height = max(self.map_canvas.winfo_height(), 260)
        x = width / 2
        y = height / 2
        self.map_canvas.create_oval(x - 6, y - 6, x + 6, y + 6, outline="#0f766e", width=2, tags=("center-marker",))
        self.map_canvas.create_line(x - 14, y, x - 8, y, fill="#0f766e", width=2, tags=("center-marker",))
        self.map_canvas.create_line(x + 8, y, x + 14, y, fill="#0f766e", width=2, tags=("center-marker",))
        self.map_canvas.create_line(x, y - 14, x, y - 8, fill="#0f766e", width=2, tags=("center-marker",))
        self.map_canvas.create_line(x, y + 8, x, y + 14, fill="#0f766e", width=2, tags=("center-marker",))

    def shift_current_preview(self, dx: int, dy: int) -> None:
        if self.preview_image is None:
            self.draw_preview_placeholder("Release to render map...")
            return
        origin_x, origin_y = self._drag_image_origin
        self.map_canvas.coords("map-image", dx + origin_x, dy + origin_y)
        # Move existing geographic overlays rather than recreating PhotoImages
        # and reprojecting every GeoJSON vertex on each pointer event.
        previous_dx, previous_dy = self._drag_overlay_offset
        for tag in ("tile-grid", "tile-selection", "geojson-overlay", "marker-overlay"):
            self.map_canvas.move(tag, dx - previous_dx, dy - previous_dy)
        self._drag_overlay_offset = (dx, dy)
        # Coverage follows the export center, so recompute its small set of boxes.
        now = time.monotonic()
        if now - self._last_drag_overlay_redraw < 0.05:
            return
        self._last_drag_overlay_redraw = now
        self.draw_inkhud_coverage_overlay()

    def render_preview_vector_tile(self, tile: cli.Tile, job: dict[str, Any]):
        elements = tuple(job["elements"]["include"])
        cache_key = ("openfreemap-vector", tile.z, tile.x, tile.y, job.get("style", "osm-eink"), elements,
                     bool(job.get("compact_nrf", False)))
        cached = self._preview_cache_get(self.preview_tile_cache, cache_key)
        if cached is not None:
            return cached.copy()

        rendered = cli.render_openfreemap_image(
            tile,
            cli.DEFAULT_USER_AGENT,
            timeout=12,
            retries=2,
            elements=list(elements),
            style=str(job.get("style", "osm-eink")),
            compact_nrf=bool(job.get("compact_nrf", False)),
        ).convert("RGBA")
        self._preview_cache_put(self.preview_tile_cache, cache_key, rendered.copy())
        return rendered

    def render_preview_raster_tile(self, tile: cli.Tile, job: dict[str, Any]):
        from PIL import Image
        from io import BytesIO

        source = job.get("source", "usgs-topo")
        url_template = job.get("urlTemplate") or SOURCES.get(source, {}).get("url_template", "")
        cache_key = (source, url_template, tile.z, tile.x, tile.y)
        cached = self._preview_cache_get(self.preview_tile_cache, cache_key)
        if cached is not None:
            return cached.copy()

        url = url_template.format(z=tile.z, x=tile.x, y=tile.y)
        data = cli.fetch_bytes(url, cli.DEFAULT_USER_AGENT, timeout=12, retries=2)
        image = Image.open(BytesIO(data)).convert("RGBA")

        self._preview_cache_put(self.preview_tile_cache, cache_key, image.copy())
        return image

    def convert_preview_tile(self, image, job: dict[str, Any]):
        from PIL import Image, ImageEnhance

        image = image.convert("RGBA")
        background = Image.new("RGBA", image.size, (255, 255, 255, 255))
        image = Image.alpha_composite(background, image).convert("RGB")
        mode = job["mode"]

        if mode in ("inkhud", "inkhud2"):
            protect_land = "land" in set(job.get("elements", {}).get("include", []))
            return cli.inkhud_process(image, float(job["contrast"]), float(job["brightness"]), protect_land=protect_land).convert("RGB")

        image = ImageEnhance.Brightness(image).enhance(float(job["brightness"]))
        image = ImageEnhance.Contrast(image).enhance(float(job["contrast"]))
        gray = image.convert("L")
        if mode == "mono":
            threshold = int(job["threshold"])
            return gray.point(lambda pixel: 255 if pixel >= threshold else 0, mode="1")
        if mode == "grayscale":
            return gray
        if mode == "palette":
            colors = max(2, min(int(job.get("colors", 256)), 256))
            return image.quantize(colors=colors)
        return image

    def _present_preview(self, image) -> None:
        from PIL import ImageTk

        pad = PREVIEW_PAD_PX
        self.preview_image = ImageTk.PhotoImage(image)
        self.preview_rendered_width = image.width - 2 * pad
        self.preview_rendered_height = image.height - 2 * pad
        self.map_canvas.delete("loading")
        self.map_canvas.delete("preview-error")
        if self.map_canvas.find_withtag("map-image"):
            self.map_canvas.itemconfigure("map-image", image=self.preview_image)
            self.map_canvas.coords("map-image", -pad, -pad)
        else:
            self.map_canvas.delete("all")
            self._inkhud_coverage_items = []
            self.map_canvas.create_image(-pad, -pad, image=self.preview_image, anchor="nw", tags=("map-image",))
        self.map_canvas.tag_lower("map-image")

    def show_preview_image(self, image, render_id: int, job: dict) -> None:
        if render_id != self.preview_render_id:
            return
        self._present_preview(image)
        self.draw_zoom_badge()
        self.draw_center_marker()
        self.draw_tile_grid_overlay()
        self.draw_tile_selection_overlay()
        self.draw_inkhud_coverage_overlay()
        self.draw_geojson_overlay()
        self.draw_markers_overlay()

    def preview_failed(self) -> None:
        if self.preview_image is not None:
            self.map_canvas.delete("preview-error")
            self.map_canvas.create_text(max(self.map_canvas.winfo_width(), 320) / 2, 24,
                                        text="Map update failed. Click Refresh to retry.",
                                        fill="#b91c1c", font=("Segoe UI", 11, "bold"), tags=("preview-error",))
            return
        self.draw_preview_placeholder("Preview unavailable.\n\nCheck your internet connection, then click Refresh.")
        self.preview_image = None

    def center_lon(self, bbox: cli.BBox) -> float:
        if bbox.west <= bbox.east:
            return (bbox.west + bbox.east) / 2
        return cli.normalize_lon((bbox.west + bbox.east + 360) / 2)

    def cancel_export(self) -> None:
        if hasattr(self, "_cancel_event"):
            self._cancel_event.set()
        self.cancel_button.grid_remove()

    def export_tiles(self) -> None:
        if self.export_thread and self.export_thread.is_alive():
            return
        try:
            job = self.build_job()
            self.validate_export(job)
        except Exception as exc:  # noqa: BLE001 - show validation errors in GUI.
            messagebox.showerror("Cannot export", str(exc))
            return

        initial = Path(self.vars["output"].get()).expanduser()
        chosen = filedialog.askdirectory(title="Choose output folder", initialdir=str(initial) if initial.exists() else str(DEFAULT_OUTPUT_BASE))
        if not chosen:
            return
        output = Path(chosen)
        self.vars["output"].set(str(output))
        self.last_output = output
        self.log.delete("1.0", "end")
        self.log.grid()
        self.reset_export_progress(job)
        self._cancel_event = threading.Event()
        self.export_button.configure(state="disabled")
        self.progress_bar.grid()
        self.cancel_button.grid()
        self.export_thread = threading.Thread(target=self.run_export, args=(job, output, self._cancel_event), daemon=True)
        self.export_thread.start()

    def reset_export_progress(self, job: dict[str, Any]) -> None:
        import time as _time
        bbox = cli.BBox(**job["bbox"])
        self.export_total = cli.count_tiles_for_bbox(bbox, job["zooms"])
        self.export_start_time = _time.monotonic()
        self.vars["progress_value"].set(0)
        self.progress_bar.configure(maximum=max(self.export_total, 1), mode="determinate")
        self.vars["progress_text"].set(f"Exporting 0 / {self.export_total:,} tiles...")

    def validate_export(self, job: dict[str, Any]) -> None:
        if not bool(self.vars["permission"].get()):
            raise ValueError("Confirm that exported tiles will keep required attribution.")
        source = self.vars["source"].get()
        max_zoom = max(job["zooms"])
        if source == "openfreemap-vector":
            if not cli.supports_vector_overzoom(job["style"]) and max_zoom > cli.OPENFREEMAP_MAX_DETAIL_ZOOM:
                raise ValueError(
                    "OpenFreeMap map detail currently stops at zoom 14. "
                    "Use osm-eink for crisp generalized map overzoom, "
                    "or osm-eink-topo for terrain-focused exports."
                )
            if cli.supports_vector_overzoom(job["style"]) and max_zoom > MAX_PREVIEW_ZOOM:
                raise ValueError(f"Overzoom exports are supported up to zoom {cli.OVERZOOM_MAX_DETAIL_ZOOM}.")
        else:
            source_max = SOURCES.get(source, {}).get("max_zoom", MAX_PREVIEW_ZOOM)
            if max_zoom > source_max:
                raise ValueError(f"{SOURCES[source]['label']} supports up to zoom {source_max}.")

    def run_export(self, job: dict[str, Any], output: Path, cancel_event: threading.Event) -> None:
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
            writer = QueueWriter(self.messages)
            with redirect_stdout(writer):
                exit_code = cli.download_tiles(
                    job, output, cancel_event=cancel_event,
                    rate_limit=DESKTOP_RATE_LIMIT_SECONDS, zip_output=True,
                    print_fn=lambda s: writer.write(s + "\n"),
                )
            if exit_code == 2:
                self.after(0, self.finish_export_cancelled)
                return
            if exit_code:
                raise RuntimeError(f"Export failed with exit code {exit_code}")
            self.messages.put(f"\nDone. Output: {output}\nZIP: {output.with_suffix('.zip')}\n")
            self.after(0, self.finish_export_success)
        except Exception as exc:  # noqa: BLE001 - report worker errors in GUI.
            self.messages.put(f"\nExport failed: {exc}\n")
            self.after(0, lambda error=str(exc): self.finish_export_failed(error))
        finally:
            self.after(0, lambda: self.export_button.configure(state="normal"))
            self.after(0, self.cancel_button.grid_remove)
            self.after(0, self.progress_bar.grid_remove)

    def finish_export_success(self) -> None:
        self.vars["progress_value"].set(self.export_total)
        self.vars["progress_text"].set(f"Complete: {self.export_total:,} tiles exported")

    def finish_export_cancelled(self) -> None:
        self.vars["progress_text"].set("Export cancelled")

    def finish_export_failed(self, error: str) -> None:
        self.vars["progress_text"].set(f"Export failed: {error}")

    def export_for_inkhud_sd(self) -> None:
        """Same as export_for_inkhud(), but writes Map/MapTile.bin for the SD card."""
        self.export_for_inkhud(binary=True)

    def export_for_inkhud(self, binary: bool = False) -> None:
        if self.export_thread and self.export_thread.is_alive():
            return
        if self.vars["mode"].get() == "inkhud2":
            self.export_for_inkhud2(binary=binary)
            return

        self.apply_inkhud_defaults_if_unchanged()
        try:
            job = self.prepare_inkhud_job(self.build_job())
            self.validate_export(job)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Cannot export", str(exc))
            return
        zoom_specs = job["inkhud_specs"]
        job["bbox"] = zoom_specs[0]["bbox"]
        job["layout"] = DESKTOP_TILE_LAYOUT

        # Ask where to save MapTile.h (or MapTile.bin for the SD card)
        if binary:
            save_path = filedialog.asksaveasfilename(
                title="Save MapTile.bin for the SD card",
                defaultextension=".bin",
                initialfile="MapTile.bin",
                initialdir=str(Path.home()),
                filetypes=[("Binary files", "*.bin")],
            )
        else:
            fw_default = Path(r"C:\firmware\src\graphics\niche\InkHUD\Applets\Bases\Map")
            initial_dir = str(fw_default) if fw_default.exists() else str(Path.home())
            save_path = filedialog.asksaveasfilename(
                title="Save MapTile.h for InkHUD firmware",
                defaultextension=".h",
                initialfile="MapTile.h",
                initialdir=initial_dir,
                filetypes=[("C header files", "*.h")],
            )
        if not save_path:
            return

        self.log.delete("1.0", "end")
        self.log.grid()
        inkhud_tile_count = sum(spec["grid"] * spec["grid"] for spec in zoom_specs)
        self.export_total = inkhud_tile_count
        self.vars["progress_value"].set(0)
        self.progress_bar.configure(maximum=max(inkhud_tile_count, 1), mode="determinate")
        self.vars["progress_text"].set(f"Exporting 0 / {inkhud_tile_count} tiles...")
        self._cancel_event = threading.Event()
        self.inkhud_button.configure(state="disabled")
        self.inkhud_sd_button.configure(state="disabled")
        self.export_button.configure(state="disabled")
        self.progress_bar.grid()
        self.cancel_button.grid()
        self.export_thread = threading.Thread(
            target=self._run_inkhud_export,
            args=(job, zoom_specs, Path(save_path), self._cancel_event, binary),
            daemon=True,
        )
        self.export_thread.start()

    def export_for_inkhud2(self, binary: bool = False) -> None:
        self.apply_inkhud_defaults_if_unchanged()

        if not any(self.inkhud2_selected_tiles.values()):
            messagebox.showwarning("No tiles selected", "Click tiles on the map to select areas for export.")
            return

        # Compute bbox covering all selected tiles so the downloader fetches everything needed
        west = south = east = north = None
        all_zooms = sorted(self.inkhud2_selected_tiles.keys())
        for z, tiles in self.inkhud2_selected_tiles.items():
            n = 2 ** z
            for tx, ty in tiles:
                w = tx / n * 360 - 180
                e = (tx + 1) / n * 360 - 180
                nn = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * ty / n))))
                ss = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (ty + 1) / n))))
                west  = min(west,  w)  if west  is not None else w
                east  = max(east,  e)  if east  is not None else e
                north = max(north, nn) if north is not None else nn
                south = min(south, ss) if south is not None else ss

        try:
            job = self.prepare_inkhud_job(self.build_job())
            job["bbox"]  = {"west": west, "south": south, "east": east, "north": north}
            job["zooms"] = all_zooms
            self.validate_export(job)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Cannot export", str(exc))
            return
        job["layout"] = DESKTOP_TILE_LAYOUT

        if binary:
            save_path = filedialog.asksaveasfilename(
                title="Save MapTile.bin for the SD card",
                defaultextension=".bin",
                initialfile="MapTile.bin",
                initialdir=str(Path.home()),
                filetypes=[("Binary files", "*.bin")],
            )
        else:
            fw_default = Path(r"C:\firmware\src\graphics\niche\InkHUD\Applets\Bases\Map")
            initial_dir = str(fw_default) if fw_default.exists() else str(Path.home())
            save_path = filedialog.asksaveasfilename(
                title="Save MapTile.h for InkHUD2 firmware",
                defaultextension=".h",
                initialfile="MapTile.h",
                initialdir=initial_dir,
                filetypes=[("C header files", "*.h")],
            )
        if not save_path:
            return

        total_tiles = sum(len(v) for v in self.inkhud2_selected_tiles.values())
        self.log.delete("1.0", "end")
        self.log.grid()
        self.export_total = total_tiles
        self.vars["progress_value"].set(0)
        self.progress_bar.configure(maximum=max(total_tiles, 1), mode="determinate")
        self.vars["progress_text"].set(f"Exporting 0 / {total_tiles:,} tiles...")
        self._cancel_event = threading.Event()
        self.inkhud_button.configure(state="disabled")
        self.inkhud_sd_button.configure(state="disabled")
        self.export_button.configure(state="disabled")
        self.progress_bar.grid()
        self.cancel_button.grid()
        selected_snapshot = {z: set(tiles) for z, tiles in self.inkhud2_selected_tiles.items()}
        self.export_thread = threading.Thread(
            target=self._run_inkhud2_export,
            args=(job, selected_snapshot, Path(save_path), self._cancel_event, binary),
            daemon=True,
        )
        self.export_thread.start()

    def _run_inkhud2_export(self, job: dict[str, Any], selected: dict[int, set[tuple[int, int]]], save_path: Path, cancel_event: threading.Event | None = None, binary: bool = False) -> None:
        style = job["style"]
        # Flatten to sorted list: (zoom, tx, ty)
        tile_list = [(z, tx, ty) for z in sorted(selected) for tx, ty in sorted(selected[z])]

        try:
            tile_data = []
            with ThreadPoolExecutor(max_workers=8) as executor:
                futures = {executor.submit(self.render_inkhud_export_tile,
                                           cli.Tile(z=z, x=x, y=y), job, cancel_event): (z, x, y)
                           for z, x, y in tile_list}
                while futures:
                    if cancel_event and cancel_event.is_set():
                        for future in futures:
                            future.cancel()
                        self.after(0, self.finish_export_cancelled)
                        return
                    done, _ = wait(futures, timeout=0.05, return_when=FIRST_COMPLETED)
                    for future in done:
                        position = futures.pop(future)
                        raw = future.result()
                        if raw is None:
                            self.after(0, self.finish_export_cancelled)
                            return
                        tile_data.append((*position, raw))
                        self.messages.put(f"  [{len(tile_data)}/{len(tile_list)}] tiles rendered\n")
            tile_data.sort(key=lambda tile: tile[:3])

            if binary:
                data = self._build_tile_binary(tile_data)
                total_bytes = len(data)
            else:
                header, total_bytes = self._build_tile_header(tile_data, style, "InkHUD2 sparse export")
            uncompressed = len(tile_data) * 8192
            ratio = total_bytes / uncompressed * 100 if uncompressed else 100
            self.messages.put(f"  compressed: {total_bytes:,} bytes ({ratio:.0f}% of {uncompressed:,} uncompressed)\n")

            if binary:
                save_path.write_bytes(data)
                saved_name = "MapTile.bin"
            else:
                save_path.write_text(header, encoding="utf-8")
                saved_name = "MapTile.h"
            flash_bytes = self._inkhud_storage_bytes(tile_data, self._prepare_tile_payloads(tile_data))
            self.preview_results.put(("inkhud-size", job["inkhud_size_key"], flash_bytes, None))
            self.messages.put(f"\n{saved_name} saved to: {save_path}\n")
            self.after(0, self.finish_export_success)
            if binary:
                self.after(0, lambda: messagebox.showinfo(
                    "InkHUD2 SD Export Complete",
                    f"MapTile.bin saved to:\n{save_path}\n\n{len(tile_data)} tiles exported.\n"
                    f"Copy this file to Map/MapTile.bin on your device's SD card.",
                ))
            else:
                self.after(0, lambda: messagebox.showinfo(
                    "InkHUD2 Export Complete",
                    f"MapTile.h saved to:\n{save_path}\n\n{len(tile_data)} tiles exported.\nRebuild and flash your InkHUD2 firmware to apply.",
                ))
        except Exception as exc:  # noqa: BLE001
            self.messages.put(f"\nInkHUD2 export failed: {exc}\n")
            self.after(0, lambda error=str(exc): self.finish_export_failed(error))
        finally:
            self.after(0, lambda: self.inkhud_button.configure(state="normal"))
            self.after(0, lambda: self.inkhud_sd_button.configure(state="normal"))
            self.after(0, lambda: self.export_button.configure(state="normal"))
            self.after(0, self.cancel_button.grid_remove)
            self.after(0, self.progress_bar.grid_remove)

    def _inkhud_process(self, rgb_image: "Image.Image", contrast: float, brightness: float) -> "Image.Image":
        """Shared inkhud pipeline used by both preview and export — always identical."""
        return cli.inkhud_process(rgb_image, contrast, brightness)

    def _run_inkhud_export(self, job: dict[str, Any], zoom_specs: list[dict], save_path: Path, cancel_event: threading.Event | None = None, binary: bool = False) -> None:
        clat = job["preview_lat"]
        clng = job["preview_lon"]
        # Each zoom carries its own grid size (spec["grid"]). When they all match,
        # the compact GRID layout is used; when they differ, the exporter falls back
        # to the SPARSE layout (explicit per-tile origins), which the firmware reads
        # via map_tile_zooms/tx/ty. Both layouts run on the current firmware.
        grid_sizes = {int(spec["grid"]) for spec in zoom_specs}
        uniform_grid = len(grid_sizes) == 1 and not any(spec.get("wrap") for spec in zoom_specs)
        style = job["style"]
        try:
            from concurrent.futures import ThreadPoolExecutor, as_completed as futures_as_completed

            total_tiles = len(job["inkhud_tiles"])
            completed_count = 0

            def process_tile(z, tx, ty):
                raw = self.render_inkhud_export_tile(cli.Tile(z=z, x=tx, y=ty), job, cancel_event)
                return (z, tx, ty, raw) if raw is not None else None

            self.messages.put(f"Rendering {total_tiles} tiles across {len(zoom_specs)} zoom(s)...\n")
            tile_data: list[tuple[int, int, int, list[int]]] = []
            with ThreadPoolExecutor(max_workers=8) as executor:
                future_map = {}
                for z, tx, ty in job["inkhud_tiles"]:
                    future_map[executor.submit(process_tile, z, tx, ty)] = (z, tx, ty)

                for future in futures_as_completed(future_map):
                    if cancel_event and cancel_event.is_set():
                        self.after(0, self.finish_export_cancelled)
                        return
                    result = future.result()
                    if result is not None:
                        tile_data.append(result)
                    completed_count += 1
                    self.messages.put(f"  {completed_count}/{total_tiles} tiles rendered\n")

            # Sort to deterministic order: zoom asc, tx asc, ty asc. For the GRID
            # layout the firmware reconstructs each block's tiles as tx-major/ty-minor,
            # which this ordering matches; the SPARSE layout stores tx/ty explicitly so
            # ordering only affects readability there.
            tile_data.sort(key=lambda t: (t[0], t[1], t[2]))

            center_comment = f"center: lat={clat:.6f} lng={clng:.6f}"
            if uniform_grid:
                cols = rows = grid_sizes.pop()
                if binary:
                    data = self._build_grid_tile_binary(tile_data, zoom_specs, cols, rows)
                    total_bytes = len(data)
                else:
                    header, total_bytes = self._build_grid_tile_header(
                        tile_data, style, "InkHUD grid export", zoom_specs, cols, rows,
                        extra_comments=[center_comment],
                    )
            else:
                # Mixed per-zoom grids can't use the compact block layout — fall back
                # to the SPARSE layout, which stores an explicit position per tile.
                grid_desc = ", ".join(f"z{spec['zoom']}={spec['grid']}x{spec['grid']}" for spec in zoom_specs)
                self.messages.put(f"  mixed per-zoom grids ({grid_desc}) — using sparse layout\n")
                if binary:
                    data = self._build_tile_binary(tile_data)
                    total_bytes = len(data)
                else:
                    header, total_bytes = self._build_tile_header(
                        tile_data, style, "InkHUD per-zoom grid export",
                        extra_comments=[center_comment, f"per-zoom grids: {grid_desc}"],
                    )
            uncompressed = len(tile_data) * 8192
            ratio = total_bytes / uncompressed * 100 if uncompressed else 100
            self.messages.put(f"  compressed: {total_bytes:,} bytes ({ratio:.0f}% of {uncompressed:,} uncompressed)\n")

            if binary:
                save_path.write_bytes(data)
                saved_name = "MapTile.bin"
            else:
                save_path.write_text(header, encoding="utf-8")
                saved_name = "MapTile.h"
            flash_bytes = self._inkhud_storage_bytes(tile_data, self._prepare_tile_payloads(tile_data),
                                                      zoom_specs if uniform_grid else None)
            self.preview_results.put(("inkhud-size", job["inkhud_size_key"], flash_bytes, None))
            self.messages.put(f"\n{saved_name} saved to: {save_path}\n")
            self.after(0, self.finish_export_success)
            if binary:
                self.after(0, lambda: messagebox.showinfo(
                    "InkHUD SD Export Complete",
                    f"MapTile.bin saved to:\n{save_path}\n\nCopy this file to Map/MapTile.bin on your device's SD card.",
                ))
            else:
                self.after(0, lambda: messagebox.showinfo(
                    "InkHUD Export Complete",
                    f"MapTile.h saved to:\n{save_path}\n\nRebuild and flash your InkHUD firmware to apply.",
                ))
        except Exception as exc:  # noqa: BLE001
            self.messages.put(f"\nInkHUD export failed: {exc}\n")
            self.after(0, lambda error=str(exc): self.finish_export_failed(error))
        finally:
            self.after(0, lambda: self.inkhud_button.configure(state="normal"))
            self.after(0, lambda: self.inkhud_sd_button.configure(state="normal"))
            self.after(0, lambda: self.export_button.configure(state="normal"))
            self.after(0, self.cancel_button.grid_remove)
            self.after(0, self.progress_bar.grid_remove)

    # ── Markers ──────────────────────────────────────────────────────────────

    MARKER_ICONS = ["parking", "sun", "star", "home", "fish", "bridge", "picnic", "bathroom", "binoculars", "hunting",
                    "tent", "rv", "tree", "group", "car", "campfire", "hospital", "toilet", "heart"]

    def build_markers_section(self, parent: ttk.Frame) -> ttk.Frame:
        from PIL import Image as _Image, ImageTk
        frame, content = self.collapsible_section(parent, "Markers", "collapse_markers")
        self._add_section_hint(frame, "custom icons & labels baked into map tiles")
        content.columnconfigure(0, weight=1)

        # Icon picker grid — click to select & enter placement mode
        picker = ttk.Frame(content, style="Card.TFrame")
        picker.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        self._icon_button_photos: dict[str, Any] = {}
        self._icon_buttons: dict[str, tk.Button] = {}
        icons_per_row = 8
        for i, icon_name in enumerate(self.MARKER_ICONS):
            icon_pil = self._get_icon_image(icon_name)
            photo = ImageTk.PhotoImage(icon_pil.resize((32, 32), _Image.NEAREST))
            self._icon_button_photos[icon_name] = photo
            btn = tk.Button(
                picker, image=photo, relief="flat", bd=2, cursor="hand2",
                command=lambda n=icon_name: self.select_icon_and_place(n),
            )
            btn.grid(row=i // icons_per_row, column=i % icons_per_row, padx=2, pady=2)
            self._icon_buttons[icon_name] = btn

        # Label text row
        label_row = ttk.Frame(content, style="Card.TFrame")
        label_row.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        ttk.Label(label_row, text="Label text:").grid(row=0, column=0, sticky="w", padx=(0, 6))
        ttk.Entry(label_row, textvariable=self.vars["marker_label_text"], width=14).grid(row=0, column=1, sticky="ew")
        ttk.Label(label_row, text="pt:").grid(row=0, column=2, padx=(6, 2))
        ttk.Spinbox(label_row, textvariable=self.vars["marker_label_font_size"], from_=6, to=72, width=4).grid(row=0, column=3)
        self.flat_button(label_row, "Place Label", self._place_label_marker).grid(row=0, column=4, padx=(6, 0))
        label_row.columnconfigure(1, weight=1)

        # Zoom range
        zoom_row = ttk.Frame(content, style="Card.TFrame")
        zoom_row.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        ttk.Label(zoom_row, text="Show at zoom:").grid(row=0, column=0, sticky="w", padx=(0, 6))
        ttk.Spinbox(zoom_row, textvariable=self.vars["marker_min_zoom"], from_=0, to=20, width=4).grid(row=0, column=1)
        ttk.Label(zoom_row, text="–").grid(row=0, column=2, padx=4)
        ttk.Spinbox(zoom_row, textvariable=self.vars["marker_max_zoom"], from_=0, to=20, width=4).grid(row=0, column=3)

        self.marker_status_label = ttk.Label(
            content,
            text="Click an icon, then click the map to place it at those coordinates.",
            style="Hint.TLabel", wraplength=280, justify="left",
        )
        self.marker_status_label.grid(row=3, column=0, columnspan=2, sticky="w", pady=(0, 4))

        self.marker_list_frame = ttk.Frame(content, style="Card.TFrame")
        self.marker_list_frame.grid(row=4, column=0, sticky="ew")
        self.marker_list_frame.columnconfigure(0, weight=1)
        self.refresh_marker_list()
        return frame

    def _place_label_marker(self) -> None:
        text = self.vars["marker_label_text"].get().strip()
        if not text:
            return
        if self.marker_placing and self.vars["marker_icon"].get() == "__label__":
            self._exit_marker_placing()
            return
        self.vars["marker_icon"].set("__label__")
        self.marker_placing = True
        self.map_canvas.configure(cursor="crosshair")
        if hasattr(self, "_icon_buttons"):
            for btn in self._icon_buttons.values():
                btn.configure(relief="flat")
        if hasattr(self, "marker_status_label"):
            self.marker_status_label.configure(text=f"Click map to place label \"{text}\"  (click Place Label again to cancel)")

    def select_icon_and_place(self, icon_name: str) -> None:
        # If already placing this icon, cancel
        if self.marker_placing and self.vars["marker_icon"].get() == icon_name:
            self._exit_marker_placing()
            return
        self.vars["marker_icon"].set(icon_name)
        self.marker_placing = True
        self.map_canvas.configure(cursor="crosshair")
        for name, btn in self._icon_buttons.items():
            btn.configure(relief="sunken" if name == icon_name else "flat")
        if hasattr(self, "marker_status_label"):
            self.marker_status_label.configure(text=f"Click map to place {icon_name.title()}  (click icon again to cancel)")

    def _exit_marker_placing(self) -> None:
        self.marker_placing = False
        self._editing_marker_index = None
        self.map_canvas.configure(cursor="")
        if hasattr(self, "_icon_buttons"):
            for btn in self._icon_buttons.values():
                btn.configure(relief="flat")
        if hasattr(self, "marker_status_label"):
            self.marker_status_label.configure(text="Click an icon, then click the map to place it at those coordinates.")

    def toggle_marker_placing(self) -> None:
        if self.marker_placing:
            self._exit_marker_placing()
        else:
            self.marker_placing = True
            self.map_canvas.configure(cursor="crosshair")

    def add_marker_at_canvas(self, x: int, y: int) -> None:
        canvas_w = max(self.preview_rendered_width, 1)
        canvas_h = max(self.preview_rendered_height, 1)
        cx_view, cy_view = self.lon_lat_to_world_pixel(self.map_center_lon, self.map_center_lat, self.map_zoom)
        world_x = cx_view + x - canvas_w / 2
        world_y = cy_view + y - canvas_h / 2
        lon, lat = self.world_pixel_to_lon_lat(world_x, world_y, self.map_zoom)
        try:
            min_zoom = int(self.vars["marker_min_zoom"].get())
            max_zoom = int(self.vars["marker_max_zoom"].get())
        except ValueError:
            min_zoom = max_zoom = self.map_zoom
        icon = self.vars["marker_icon"].get()
        entry = {
            "lat": round(lat, 7),
            "lon": round(lon, 7),
            "icon": icon,
            "min_zoom": min_zoom,
            "max_zoom": max_zoom,
        }
        if icon == "__label__":
            entry["label_text"] = self.vars["marker_label_text"].get().strip()
            try:
                entry["font_size"] = max(6, int(self.vars["marker_label_font_size"].get()))
            except ValueError:
                entry["font_size"] = 12
        editing_idx = getattr(self, "_editing_marker_index", None)
        if editing_idx is not None and 0 <= editing_idx < len(self.markers):
            # Preserve icon/label_text/font_size from existing marker if not a label placement
            existing = self.markers[editing_idx]
            entry["icon"] = existing["icon"]
            if existing["icon"] == "__label__":
                entry["label_text"] = self.vars["marker_label_text"].get().strip() or existing.get("label_text", "")
                try:
                    entry["font_size"] = max(6, int(self.vars["marker_label_font_size"].get()))
                except ValueError:
                    entry["font_size"] = existing.get("font_size", 12)
            self.markers[editing_idx] = entry
            self._editing_marker_index = None
        else:
            self.markers.append(entry)
        self._exit_marker_placing()
        self.refresh_marker_list()
        self.draw_markers_overlay()

    def delete_marker(self, index: int) -> None:
        if 0 <= index < len(self.markers):
            self.markers.pop(index)
        self.refresh_marker_list()
        self.draw_markers_overlay()

    def _update_marker_list_display(self) -> None:
        """Update marker row labels in-place without rebuilding — preserves scroll position."""
        if not hasattr(self, "marker_list_frame"):
            return
        rows = self.marker_list_frame.winfo_children()
        editing_idx = getattr(self, "_editing_marker_index", None)
        for i, m in enumerate(self.markers):
            if i >= len(rows):
                break
            row = rows[i]
            children = row.winfo_children()
            if not children:
                continue
            lbl = children[0]
            if m["icon"] == "__label__":
                display = f"\"{m.get('label_text', '')}\"  {m.get('font_size', 12)}pt  z{m['min_zoom']}–{m['max_zoom']}  ({m['lat']:.5f}, {m['lon']:.5f})"
            else:
                display = f"{m['icon'].title()}  z{m['min_zoom']}–{m['max_zoom']}  ({m['lat']:.5f}, {m['lon']:.5f})"
            try:
                lbl.configure(text=display,
                              style="TLabel" if i == editing_idx else "Hint.TLabel")
            except Exception:
                pass

    def _preserve_scroll(self, fn):
        """Call fn(), then restore the sidebar scroll position after layout settles."""
        scroll_pos = self.controls_canvas.yview()[0] if hasattr(self, "controls_canvas") else 0
        fn()
        if hasattr(self, "controls_canvas"):
            self.after(50, lambda: self.controls_canvas.yview_moveto(scroll_pos))

    def refresh_marker_list(self) -> None:
        self.update_inkhud_flash_bars()
        if not hasattr(self, "marker_list_frame"):
            return
        for w in self.marker_list_frame.winfo_children():
            w.destroy()
        if not self.markers:
            ttk.Label(self.marker_list_frame, text="No markers placed.", style="Hint.TLabel").grid(
                row=0, column=0, sticky="w", padx=4, pady=2)
            return
        editing_idx = getattr(self, "_editing_marker_index", None)
        for i, m in enumerate(self.markers):
            is_editing = (i == editing_idx)
            row = ttk.Frame(self.marker_list_frame,
                            style="Card.TFrame" if not is_editing else "TFrame")
            row.grid(row=i, column=0, sticky="ew", pady=1)
            row.columnconfigure(0, weight=1)
            if m["icon"] == "__label__":
                display = f"\"{m.get('label_text', '')}\"  {m.get('font_size', 12)}pt  z{m['min_zoom']}–{m['max_zoom']}  ({m['lat']:.5f}, {m['lon']:.5f})"
            else:
                display = f"{m['icon'].title()}  z{m['min_zoom']}–{m['max_zoom']}  ({m['lat']:.5f}, {m['lon']:.5f})"
            lbl = ttk.Label(row, text=display,
                            style="Hint.TLabel" if not is_editing else "TLabel",
                            cursor="hand2")
            lbl.grid(row=0, column=0, sticky="w", padx=4)
            lbl.bind("<Button-1>", lambda e, idx=i: self._select_edit_marker(idx))
            row.bind("<Button-1>", lambda e, idx=i: self._select_edit_marker(idx))
            self.flat_button(row, "×", lambda idx=i: self.delete_marker(idx), width=2).grid(row=0, column=1, padx=(0, 2))

    def _select_edit_marker(self, index: int) -> None:
        # Toggle off if already selected
        if self._editing_marker_index == index:
            self._editing_marker_index = None
            self._dragging_marker = False
            self.map_canvas.configure(cursor="")
            if hasattr(self, "marker_status_label"):
                self.marker_status_label.configure(text="Click an icon, then click the map to place it at those coordinates.")
            self._update_marker_list_display()
            self.draw_markers_overlay()
            return
        m = self.markers[index]
        self._editing_marker_index = index
        self._dragging_marker = False
        # Populate controls from the marker without the field traces writing back.
        self._suppress_marker_field_trace = True
        try:
            if m["icon"] == "__label__":
                self.vars["marker_label_text"].set(m.get("label_text", ""))
                self.vars["marker_label_font_size"].set(str(m.get("font_size", 12)))
            self.vars["marker_min_zoom"].set(str(m["min_zoom"]))
            self.vars["marker_max_zoom"].set(str(m["max_zoom"]))
            self.vars["marker_icon"].set(m["icon"])
        finally:
            self._suppress_marker_field_trace = False
        self.map_canvas.configure(cursor="fleur")
        if hasattr(self, "marker_status_label"):
            name = f"\"{m.get('label_text', '')}\"" if m["icon"] == "__label__" else m["icon"].title()
            self.marker_status_label.configure(
                text=f"Editing {name}: change the zoom range or drag it on the map. Click the row again to deselect."
            )
        self._update_marker_list_display()
        self.draw_markers_overlay()

    def _on_marker_field_changed(self) -> None:
        """Apply live edits from the marker fields to the currently selected marker."""
        if self._suppress_marker_field_trace:
            return
        idx = self._editing_marker_index
        if idx is None or not (0 <= idx < len(self.markers)):
            return
        m = self.markers[idx]
        try:
            m["min_zoom"] = int(self.vars["marker_min_zoom"].get())
            m["max_zoom"] = int(self.vars["marker_max_zoom"].get())
        except ValueError:
            return  # mid-edit / empty field — ignore until valid
        if m["icon"] == "__label__":
            m["label_text"] = self.vars["marker_label_text"].get().strip() or m.get("label_text", "")
            try:
                m["font_size"] = max(6, int(self.vars["marker_label_font_size"].get()))
            except ValueError:
                pass
        self.refresh_marker_list()
        self.draw_markers_overlay()

    def _canvas_marker_screen_pos(self, index: int):
        """Return (px, py) canvas pixel of marker[index] at current zoom."""
        m = self.markers[index]
        z = self.map_zoom
        canvas_w = max(self.preview_rendered_width, 1)
        canvas_h = max(self.preview_rendered_height, 1)
        cx_view, cy_view = self.lon_lat_to_world_pixel(self.map_center_lon, self.map_center_lat, z)
        mx, my = self.lon_lat_to_world_pixel(m["lon"], m["lat"], z)
        return int(mx - cx_view + canvas_w / 2), int(my - cy_view + canvas_h / 2)

    @staticmethod
    def _marker_icon_size(z: int) -> int:
        # z16 is the reference size (18px — small enough not to swamp a street block),
        # doubling above z16. Below that, sizes taper explicitly so z13/z14 stay
        # visible instead of collapsing to an indistinguishable floor.
        if z >= 16:
            return int(18 * 2 ** (z - 16))
        if z == 15:
            return 13
        if z == 14:
            return 10
        if z == 13:
            return 8
        return 6

    def draw_markers_overlay(self) -> None:
        from PIL import Image as _Image, ImageTk
        self.map_canvas.delete("marker-overlay")
        self._marker_photo_refs.clear()
        if not self.markers:
            return
        z = self.map_zoom
        size = self._marker_icon_size(z)
        half = size // 2
        canvas_w = max(self.preview_rendered_width, 1)
        canvas_h = max(self.preview_rendered_height, 1)
        cx_view, cy_view = self.lon_lat_to_world_pixel(self.map_center_lon, self.map_center_lat, z)
        editing_idx = self._editing_marker_index
        for i, marker in enumerate(self.markers):
            if not (marker["min_zoom"] <= z <= marker["max_zoom"]):
                continue
            mx, my = self.lon_lat_to_world_pixel(marker["lon"], marker["lat"], z)
            px = int(mx - cx_view + canvas_w / 2)
            py = int(my - cy_view + canvas_h / 2)
            if marker["icon"] == "__label__":
                base_fs = marker.get("font_size", 12)
                scaled_fs = max(6, int(base_fs * 2 ** (z - 16)))
                icon_pil = self._get_label_image(marker.get("label_text", "?"), scaled_fs)
            else:
                icon_pil = self._get_icon_image(marker["icon"])
                icon_pil = icon_pil.resize((size, size), _Image.NEAREST)
            photo = ImageTk.PhotoImage(icon_pil)
            self._marker_photo_refs.append(photo)
            w, h = icon_pil.size
            x0, y0 = px - w // 2, py - h // 2
            self.map_canvas.create_image(x0, y0, image=photo, anchor="nw", tags=("marker-overlay",))
            if i == editing_idx:
                pad = 3
                self.map_canvas.create_rectangle(
                    x0 - pad, y0 - pad, x0 + w + pad, y0 + h + pad,
                    outline="#00AAFF", width=2, tags=("marker-overlay",)
                )

    def _get_icon_image(self, name: str):
        from PIL import Image as _Image, ImageDraw, ImageFont
        if name in self._icon_cache:
            return self._icon_cache[name]
        # All icons: white symbol on black square (sign-board style)
        img = _Image.new("RGB", (16, 16), (0, 0, 0))
        d = ImageDraw.Draw(img)
        W = (255, 255, 255)
        B = (0, 0, 0)
        if name == "parking":
            # Bold white P on black
            d.rectangle([3, 2, 5, 13], fill=W)   # stem
            d.rectangle([5, 2, 10, 4], fill=W)   # top of bowl
            d.rectangle([5, 7, 10, 9], fill=W)   # bottom of bowl
            d.rectangle([10, 2, 12, 9], fill=W)  # right of bowl
        elif name == "sun":
            cx, cy = 7, 7
            d.ellipse([cx - 2, cy - 2, cx + 2, cy + 2], fill=W)
            for deg in range(0, 360, 45):
                rad = math.radians(deg)
                x1 = int(cx + 4 * math.cos(rad))
                y1 = int(cy + 4 * math.sin(rad))
                x2 = int(cx + 6 * math.cos(rad))
                y2 = int(cy + 6 * math.sin(rad))
                d.line([x1, y1, x2, y2], fill=W, width=1)
        elif name == "star":
            cx, cy = 7, 7
            pts = []
            for i in range(10):
                a = math.radians(-90 + i * 36)
                r = 7 if i % 2 == 0 else 3
                pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
            d.polygon(pts, fill=W)
        elif name == "home":
            d.polygon([(7, 2), (1, 7), (13, 7)], fill=W)   # roof
            d.rectangle([3, 7, 11, 13], fill=W)             # walls
            d.rectangle([5, 9, 9, 13], fill=B)              # door
        elif name == "fish":
            d.ellipse([4, 5, 14, 11], fill=W)
            d.polygon([(4, 8), (0, 5), (0, 11)], fill=W)   # tail
            d.ellipse([10, 6, 12, 8], fill=B)              # eye
        elif name == "bridge":
            # Deck
            d.rectangle([0, 8, 15, 10], fill=W)
            # Arch above deck
            d.arc([1, 3, 14, 11], start=180, end=0, fill=W, width=2)
            # Pillars below deck
            d.rectangle([2, 10, 4, 14], fill=W)
            d.rectangle([11, 10, 13, 14], fill=W)
        elif name == "picnic":
            # Table top
            d.rectangle([2, 5, 13, 7], fill=W)
            # Crossed legs
            d.line([(4, 7), (3, 12)], fill=W, width=1)
            d.line([(11, 7), (12, 12)], fill=W, width=1)
            # Benches
            d.rectangle([0, 9, 5, 11], fill=W)
            d.rectangle([10, 9, 15, 11], fill=W)
        elif name == "bathroom":
            # Two stick figures side by side
            d.ellipse([2, 2, 5, 5], fill=W)
            d.line([(3, 5), (3, 9)], fill=W, width=1)
            d.line([(1, 7), (5, 7)], fill=W, width=1)
            d.line([(3, 9), (1, 13)], fill=W, width=1)
            d.line([(3, 9), (5, 13)], fill=W, width=1)
            d.ellipse([10, 2, 13, 5], fill=W)
            d.line([(11, 5), (11, 9)], fill=W, width=1)
            d.line([(9, 7), (13, 7)], fill=W, width=1)
            d.line([(11, 9), (9, 13)], fill=W, width=1)
            d.line([(11, 9), (13, 13)], fill=W, width=1)
        elif name == "binoculars":
            d.ellipse([1, 4, 7, 12], fill=W)
            d.ellipse([2, 5, 6, 11], fill=B)
            d.ellipse([8, 4, 14, 12], fill=W)
            d.ellipse([9, 5, 13, 11], fill=B)
            d.rectangle([6, 7, 9, 9], fill=W)
        elif name == "hunting":
            cx, cy = 7, 7
            d.ellipse([cx - 5, cy - 5, cx + 5, cy + 5], outline=W, width=1)
            d.line([cx, 0, cx, cy - 6], fill=W, width=1)
            d.line([cx, cy + 6, cx, 15], fill=W, width=1)
            d.line([0, cy, cx - 6, cy], fill=W, width=1)
            d.line([cx + 6, cy, 15, cy], fill=W, width=1)
        elif name == "tent":
            # Triangle tent with ground line
            d.polygon([(7, 2), (0, 13), (14, 13)], fill=W)
            d.rectangle([0, 13, 15, 14], fill=W)   # ground
            d.polygon([(7, 6), (4, 13), (10, 13)], fill=B)  # door opening
        elif name == "rv":
            # Boxy camper/RV profile
            d.rectangle([1, 5, 14, 11], fill=W)    # body
            d.rectangle([1, 3, 6, 5], fill=W)      # cab roof
            d.rectangle([1, 5, 4, 11], fill=W)     # cab front
            d.rectangle([2, 6, 3, 10], fill=B)     # cab window
            d.rectangle([7, 6, 13, 10], fill=B)    # RV window
            d.ellipse([2, 10, 6, 14], fill=W)      # rear wheel
            d.ellipse([3, 11, 5, 13], fill=B)
            d.ellipse([9, 10, 13, 14], fill=W)     # front wheel
            d.ellipse([10, 11, 12, 13], fill=B)
        elif name == "tree":
            # Pine tree — three stacked triangles
            d.polygon([(7, 1), (2, 6), (12, 6)], fill=W)
            d.polygon([(7, 4), (1, 10), (13, 10)], fill=W)
            d.polygon([(7, 7), (1, 14), (13, 14)], fill=W)
            d.rectangle([5, 13, 9, 15], fill=W)   # trunk
        elif name == "group":
            # Three figures — left, center (slightly taller), right
            for cx in [3, 8, 12]:
                d.ellipse([cx - 1, 2, cx + 1, 4], fill=W)
                d.line([cx, 4, cx, 9], fill=W, width=1)
                d.line([cx - 2, 6, cx + 2, 6], fill=W, width=1)
                d.line([cx, 9, cx - 2, 13], fill=W, width=1)
                d.line([cx, 9, cx + 2, 13], fill=W, width=1)
        elif name == "car":
            # Simple car side profile
            d.rectangle([1, 8, 14, 12], fill=W)    # body
            d.polygon([(3, 8), (4, 4), (11, 4), (13, 8)], fill=W)  # roof
            d.rectangle([5, 5, 8, 8], fill=B)      # front window
            d.rectangle([9, 5, 12, 8], fill=B)     # rear window
            d.ellipse([2, 11, 6, 14], fill=W)      # rear wheel
            d.ellipse([3, 12, 5, 14], fill=B)
            d.ellipse([9, 11, 13, 14], fill=W)     # front wheel
            d.ellipse([10, 12, 12, 14], fill=B)
        elif name == "campfire":
            # Logs at base, flame above
            d.rectangle([2, 11, 13, 13], fill=W)   # log 1
            d.line([4, 9, 11, 13], fill=W, width=1)  # log 2 diagonal
            d.line([11, 9, 4, 13], fill=W, width=1)  # log 3 diagonal
            # Flame: teardrop polygon
            d.polygon([(7, 2), (4, 7), (5, 10), (9, 10), (10, 7)], fill=W)
            d.polygon([(7, 5), (6, 8), (8, 8)], fill=B)  # inner dark core
        elif name == "hospital":
            d.rectangle([6, 2, 9, 13], fill=W)   # vertical bar
            d.rectangle([2, 6, 13, 9], fill=W)   # horizontal bar
        elif name == "toilet":
            # Tank + bowl profile, side view
            d.rectangle([2, 1, 7, 7], fill=W)      # tank
            d.ellipse([2, 6, 13, 12], fill=W)      # bowl
            d.rectangle([2, 6, 7, 8], fill=W)      # seam between tank and bowl
            d.line([(2, 7), (7, 7)], fill=B)       # divider: tank from bowl
            d.rectangle([6, 12, 9, 14], fill=W)    # base
        elif name == "heart":
            cx = 7.5
            d.polygon(
                [(cx, 13), (1, 6.5), (1, 4), (3, 2), (cx, 5.5), (12, 2), (14, 4), (14, 6.5)],
                fill=W,
            )
            d.pieslice([1, 1, 8, 8], 180, 360, fill=W)
            d.pieslice([7, 1, 14, 8], 180, 360, fill=W)
        self._icon_cache[name] = img
        return img

    @staticmethod
    def _load_label_font(font_size: int):
        from PIL import ImageFont
        candidates = [
            "arial.ttf",  # Windows
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",  # Debian/Ubuntu
            "/usr/share/fonts/TTF/DejaVuSans.ttf",  # Arch
            "/usr/share/fonts/dejavu/DejaVuSans.ttf",  # Fedora
            "/System/Library/Fonts/Helvetica.ttc",  # macOS
        ]
        for candidate in candidates:
            try:
                return ImageFont.truetype(candidate, font_size)
            except Exception:
                continue
        return ImageFont.load_default()

    def _get_label_image(self, text: str, font_size: int):
        from PIL import Image as _Image, ImageDraw
        font_size = max(6, font_size)
        font = self._load_label_font(font_size)
        tmp = _Image.new("RGB", (1, 1))
        td = ImageDraw.Draw(tmp)
        bbox = td.textbbox((0, 0), text, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        pad = max(2, font_size // 6)
        img = _Image.new("RGB", (tw + pad * 2, th + pad * 2), (255, 255, 255))
        d = ImageDraw.Draw(img)
        d.rectangle([0, 0, tw + pad * 2 - 1, th + pad * 2 - 1], outline=(0, 0, 0), width=1)
        d.text((pad - bbox[0], pad - bbox[1]), text, fill=(0, 0, 0), font=font)
        return img

    def _get_geojson_label_image(self, text: str, font_size: int):
        """Halo-style label: black text with a white stroke, transparent background, no box."""
        from PIL import Image as _Image, ImageDraw
        cache_key = (text, font_size)
        cached = self._geojson_label_cache.get(cache_key)
        if cached is not None:
            return cached
        font_size = max(6, font_size)
        font = self._load_label_font(font_size)
        stroke_width = max(1, font_size // 7)
        tmp = _Image.new("RGBA", (1, 1))
        td = ImageDraw.Draw(tmp)
        bbox = td.textbbox((0, 0), text, font=font, stroke_width=stroke_width)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        pad = stroke_width + 1
        img = _Image.new("RGBA", (tw + pad * 2, th + pad * 2), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.text(
            (pad - bbox[0], pad - bbox[1]), text, font=font,
            fill=(0, 0, 0, 255), stroke_width=stroke_width, stroke_fill=(255, 255, 255, 255),
        )
        self._geojson_label_cache[cache_key] = img
        return img

    def _draw_markers_on_tile(self, rgb_image, z: int, tx: int, ty: int) -> None:
        n = 2 ** z
        size = self._marker_icon_size(z)
        for marker in self.markers:
            if not (marker["min_zoom"] <= z <= marker["max_zoom"]):
                continue
            fx = (marker["lon"] + 180.0) / 360.0 * n
            lat_rad = math.radians(marker["lat"])
            fy = (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * n
            px = int((fx - tx) * 256)
            py = int((fy - ty) * 256)
            if marker["icon"] == "__label__":
                base_fs = marker.get("font_size", 12)
                scaled_fs = max(6, int(base_fs * 2 ** (z - 16)))
                icon = self._get_label_image(marker.get("label_text", "?"), scaled_fs)
            else:
                icon = self._get_icon_image(marker["icon"]).resize((size, size))
            iw, ih = icon.size
            if px < -iw or px > 256 + iw or py < -ih or py > 256 + ih:
                continue
            paste_x, paste_y = px - iw // 2, py - ih // 2
            x0 = max(paste_x, 0)
            y0 = max(paste_y, 0)
            x1 = min(paste_x + iw, 256)
            y1 = min(paste_y + ih, 256)
            if x1 <= x0 or y1 <= y0:
                continue
            crop = icon.crop((x0 - paste_x, y0 - paste_y, x1 - paste_x, y1 - paste_y))
            rgb_image.paste(crop, (x0, y0))

    # ── Session save / load ───────────────────────────────────────────────────

    def save_session(self) -> None:
        import json
        path = filedialog.asksaveasfilename(
            title="Save session",
            defaultextension=".json",
            filetypes=[("Session files", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return
        session = {
            "version": 1,
            "map_center_lat": self.map_center_lat,
            "map_center_lon": self.map_center_lon,
            "map_zoom": self.map_zoom,
            "settings": {
                k: self.vars[k].get()
                for k in [
                    "source", "url",
                    "min_zoom", "max_zoom", "mode", "style", "inkhud_grid",
                    "brightness", "contrast", "threshold",
                    "output",
                    "center_lat", "center_lon", "radius_km",
                    "marker_icon", "marker_min_zoom", "marker_max_zoom", "marker_label_text", "marker_label_font_size",
                    "geojson_label_min_zoom", "geojson_label_max_zoom",
                    "show_inkhud_coverage", "permission", "compact_nrf",
                    "collapse_map_source", "collapse_area", "collapse_export_settings",
                    "collapse_map_elements", "collapse_markers",
                ]
            },
            "inkhud_omit_zooms": sorted(self.inkhud_omit_zooms),
            "inkhud_zoom_grids": {str(z): g for z, g in sorted(self.inkhud_zoom_grids.items())},
            "inkhud_custom_expanded": self._inkhud_custom_expanded,
            "elements": {e: bool(self.vars[f"element_{e}"].get()) for e in cli.MAP_ELEMENTS},
            "markers": self.markers,
            "geojson_layers": [
                {
                    "name": layer["name"],
                    "path": layer["path"],
                    "visible": layer["visible"],
                    "show_labels": layer.get("show_labels", True),
                    "min_zoom": layer.get("min_zoom", 0),
                    "max_zoom": layer.get("max_zoom", 20),
                }
                for layer in self.geojson_layers
            ],
            "inkhud2_selected_tiles": {
                str(z): [[tx, ty] for tx, ty in sorted(tiles)]
                for z, tiles in self.inkhud2_selected_tiles.items()
            },
        }
        Path(path).write_text(json.dumps(session, indent=2), encoding="utf-8")

    def load_session(self) -> None:
        import json
        path = filedialog.askopenfilename(
            title="Load session",
            filetypes=[("Session files", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("settings", {}), dict):
                raise ValueError("The session must contain a map settings object.")
            latitude = float(data.get("map_center_lat", self.map_center_lat))
            longitude = float(data.get("map_center_lon", self.map_center_lon))
            zoom = int(data.get("map_zoom", self.map_zoom))
            if not math.isfinite(latitude) or not math.isfinite(longitude) or not -90 <= latitude <= 90 or not 0 <= zoom <= MAX_PREVIEW_ZOOM:
                raise ValueError("The session has an invalid map position or zoom.")
            settings = data.get("settings", {})
            if settings.get("source", self.vars["source"].get()) not in SOURCES:
                raise ValueError("The session has an unknown map source.")
            if settings.get("mode", self.vars["mode"].get()) not in {"inkhud", "inkhud2", "grayscale", "mono", "palette", "original"}:
                raise ValueError("The session has an unknown export mode.")
            for name in ("brightness", "contrast", "threshold"):
                if name in settings and (not math.isfinite(float(settings[name])) or float(settings[name]) <= 0):
                    raise ValueError(f"The session has an invalid {name} value.")
            if "compact_nrf" in settings and not isinstance(settings["compact_nrf"], bool):
                raise ValueError("The compact map setting must be true or false.")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("Load failed", str(exc))
            return
        self.map_center_lat = cli.clamp(latitude, -cli.MAX_MERCATOR_LAT, cli.MAX_MERCATOR_LAT)
        self.map_center_lon = cli.normalize_lon(longitude)
        self.map_zoom = zoom
        settings = data.get("settings", {})
        # Suppress mode-change callbacks that clobber zoom/element values during load
        self.applying_mode_defaults = True
        try:
            for k in ["source", "url",
                      "mode", "style", "inkhud_grid",
                      "min_zoom", "max_zoom",
                      "output",
                      "center_lat", "center_lon", "radius_km",
                      "marker_icon", "marker_min_zoom", "marker_max_zoom", "marker_label_text", "marker_label_font_size",
                      "geojson_label_min_zoom", "geojson_label_max_zoom"]:
                if k in settings and k in self.vars:
                    self.vars[k].set(str(settings[k]))
            for k in ["brightness", "contrast", "threshold"]:
                if k in settings and k in self.vars:
                    self.vars[k].set(float(settings[k]))
            # Older sessions predate the compact toggle.
            self.vars["compact_nrf"].set(bool(settings.get("compact_nrf", False)))
            for k in ["show_inkhud_coverage", "permission", "compact_nrf",
                      "collapse_map_source", "collapse_area", "collapse_export_settings",
                      "collapse_map_elements", "collapse_markers"]:
                if k in settings and k in self.vars:
                    self.vars[k].set(bool(settings[k]))
            for e in cli.MAP_ELEMENTS:
                elems = data.get("elements", {})
                if e in elems:
                    self.vars[f"element_{e}"].set(bool(elems[e]))
            self.inkhud_omit_zooms = set(data.get("inkhud_omit_zooms", []))
            self.inkhud_zoom_grids = {int(z): int(g) for z, g in data.get("inkhud_zoom_grids", {}).items()}
            self._inkhud_custom_expanded = bool(data.get("inkhud_custom_expanded", False))
            self.markers = data.get("markers", [])
            self.geojson_layers = []
            for saved in data.get("geojson_layers", []):
                path = saved.get("path", "")
                if not path or not Path(path).exists():
                    continue
                try:
                    primitives = self._parse_geojson_file(path)
                except Exception:  # noqa: BLE001
                    continue
                self.geojson_layers.append({
                    "name": saved.get("name", Path(path).stem),
                    "path": path,
                    "visible": bool(saved.get("visible", True)),
                    "show_labels": bool(saved.get("show_labels", True)),
                    "min_zoom": int(saved.get("min_zoom", 0)),
                    "max_zoom": int(saved.get("max_zoom", 20)),
                    "primitives": primitives,
                })
            raw = data.get("inkhud2_selected_tiles", {})
            self.inkhud2_selected_tiles = {int(z): {(tx, ty) for tx, ty in tiles} for z, tiles in raw.items()}
            # Rebuild UI that depends on the loaded values, still inside the guard
            self.update_mode_sensitive_controls()
            if self._inkhud_custom_expanded:
                self._rebuild_inkhud_zoom_toggles()
            self.update_inkhud_flash_bars()
        finally:
            self.applying_mode_defaults = False
        self.brightness_user_changed = "brightness" in settings
        self.contrast_user_changed = "contrast" in settings
        source = self.vars["source"].get()
        self.vars["source_help"].set(SOURCES[source]["help"])
        if "source_combo" in self.__dict__:
            self.source_combo.set(SOURCES[source]["label"])
        if "elements_outer" in self.__dict__:
            self.update_elements_state()
        if self.marker_placing:
            self._exit_marker_placing()
        self.refresh_marker_list()
        self.refresh_geojson_list()
        self.sync_view_area()
        self.schedule_preview(delay_ms=250)

    def poll_messages(self) -> None:
        while True:
            try:
                message = self.messages.get_nowait()
            except queue.Empty:
                break
            if not self.log.grid_info():
                self.log.grid()
            self.log.insert("end", message)
            self.log.see("end")
            self.update_export_progress_from_message(message)
        self.after(100, self.poll_messages)

    def _eta_string(self, completed: int, total: int) -> str:
        import time as _time
        if completed <= 0:
            return ""
        elapsed = _time.monotonic() - getattr(self, "export_start_time", _time.monotonic())
        if elapsed < 1:
            return ""
        remaining_secs = elapsed / completed * (total - completed)
        if remaining_secs < 60:
            return f" — ~{int(remaining_secs)}s left"
        mins, secs = divmod(int(remaining_secs), 60)
        return f" — ~{mins}m {secs:02d}s left"

    def update_export_progress_from_message(self, message: str) -> None:
        for completed_text, total_text in re.findall(r"\[(\d+)/(\d+)\]", message):
            completed = int(completed_text)
            total = int(total_text)
            self.export_total = total
            self.progress_bar.configure(maximum=max(total, 1), mode="determinate")
            self.vars["progress_value"].set(completed)
            eta = self._eta_string(completed, total)
            self.vars["progress_text"].set(f"Exporting {completed:,} / {total:,} tiles{eta}")


def main() -> int:
    app = DesktopApp()
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
