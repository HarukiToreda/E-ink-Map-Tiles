"""First-run InkHUD walkthrough, anchored to the real application controls."""
from __future__ import annotations

import json
import os
import tkinter as tk
import uuid
from dataclasses import dataclass
from pathlib import Path
from tkinter import ttk

TUTORIAL_VERSION = 1


def preferences_path():
    base = os.environ.get("APPDATA") or os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "EinkMapTiles" / "preferences.json"


def _preferences(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def should_show_tutorial(path=None):
    return _preferences(path or preferences_path()).get("map_tutorial_seen") != TUTORIAL_VERSION


def mark_tutorial_seen(path=None):
    path = Path(path or preferences_path())
    data = _preferences(path)
    data["map_tutorial_seen"] = TUTORIAL_VERSION
    temporary = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
        temporary.replace(path)
        return True
    except OSError:
        return False  # Help remains usable even when preferences cannot be saved.
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


@dataclass(frozen=True)
class Step:
    title: str
    body: str
    target: str
    section: str | None = None


STEPS = (
    Step("Find your area",
         "Enter a ZIP code, city, address, or landmark here, then press Search. Drag the map to center the area you want.\n\n"
         "This guide covers InkHUD exports. You can try the controls while it stays open; choose Next when ready.", "search"),
    Step("Choose your zoom levels",
         "In Export Settings, Min zoom and Max zoom choose which levels go into your export. Lower levels show an overview; higher levels show nearby detail.\n\n"
         "More levels need more storage. The preview's + and − buttons change what you see, not the export range.",
         "zoom", "collapse_export_settings"),
    Step("Choose how much ground to cover",
         "Grid sets the number of tiles around the map center at each zoom: 2×2 means four tiles per level.\n\n"
         "For a device with little map storage, start with 1×1 or 2×2. Larger grids cover more ground and use more space. The same grid covers less ground at higher zooms.",
         "grid", "collapse_export_settings"),
    Step("Use Custom to keep only what you need",
         "Open Custom to see each zoom level. Turn off a level to omit it from the export, or choose a different grid for that level.\n\n"
         "Keep a useful overview and the close-up levels you need. Dropping an unused level can save space without changing the other levels.",
         "custom", "collapse_export_settings"),
    Step("Check your device's available map space",
         "Check your exact device model, hardware variant, and Meshtastic firmware version. Total advertised flash is not free map storage: firmware already uses part of it.\n\n"
         "Watch the matching flash estimate here. These are reference budgets; available space varies by firmware build. Reduce grids or omit levels if your map will not fit.", "memory"),
    Step("Give small nRF devices more room",
         "For nRF52840 devices, try nRF Compact. It can fit more tiles by hiding small roads and paths in overview levels (zoom 13 and below).\n\n"
         "Close-up detail at zooms 14–16 stays the same. Check the preview and size estimate before exporting. This option works with OpenFreeMap street and topo maps.", "compact"),
    Step("Choose the details that matter to you",
         "Map Elements lets you turn highways, boundaries, water, paths, buildings, labels, and other layers on or off for OpenFreeMap maps.\n\n"
         "Simpler maps usually need less space, so you may fit more tiles. Keep the roads, water, or walking paths you need for navigation, and check the preview as you make changes.",
         "elements", "collapse_map_elements"),
    Step("Add your own markers and labels",
         "Choose an icon, then click the map to place it. For text, enter Label text, choose Place Label, then click the map.\n\n"
         "Show at zoom controls when each marker appears. These additions are included in the exported tiles. Save Session keeps your area, settings, markers, and labels for later.",
         "markers", "collapse_markers"),
    Step("Export for the Firmware Builder",
         "Use Export for InkHUD to create MapTile.h when you want the map built into firmware. Select that file in InkHUD Firmware Builder, then choose your device and a compatible Meshtastic version.\n\n"
         "Before exporting, check your area, included zooms, and flash estimate. Exporting here saves a file; it does not flash your device.", "firmware"),
    Step("Or export to a supported SD card device",
         "Use Export for InkHUD (SD Card) to create MapTile.bin, then copy it to /Map/MapTile.bin on the SD card.\n\n"
         "This needs InkHUD firmware with SD maps enabled, on supported hardware such as a T-Deck Pro or T5 E-Paper S3. Having a card slot alone is not enough. SD maps avoid baking the tile data into firmware.\n\n"
         "You can reopen this guide with See tutorial again at the bottom of the controls.", "sd"),
)


def step_body(step, mode, source):
    body = step.body
    if step.target == "custom" and mode == "inkhud2":
        return ("InkHUD2 uses zoom checkboxes and tile selections on the map instead of the Custom panel. "
                "Enable only the zooms you need, then select tiles for those levels. "
                "Switch Mode to inkhud if you prefer centered grids and per-level Custom controls.")
    if step.target in {"grid", "custom", "memory", "compact", "firmware", "sd"} and mode not in {"inkhud", "inkhud2"}:
        body = "For this step, choose Mode → inkhud in Export Settings to show the InkHUD controls.\n\n" + body
    if step.target in {"elements", "compact"} and source != "openfreemap-vector":
        body = "Choose OpenFreeMap under Map Source to use these controls; raster maps already contain their detail.\n\n" + body
    return body


class Tutorial:
    def __init__(self, app):
        self.app = app
        self.index = 0
        self.closed = False
        self.timer = None
        self.target = []
        self.root_geometry = None
        self.bounds = None
        self.window = tk.Toplevel(app)
        self.window.title("Map tiles tutorial")
        self.window.transient(app)
        self.window.configure(background=app.C_PANEL)
        self.window.resizable(False, False)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Escape>", lambda _event: self.close())
        panel = tk.Frame(self.window, background=app.C_PANEL, padx=18, pady=16)
        panel.pack(fill="both", expand=True)
        self.counter = tk.Label(panel, background=app.C_PANEL, foreground=app.C_ACCENT,
                                font=("Segoe UI", 9, "bold"), anchor="w")
        self.counter.pack(fill="x")
        self.heading = tk.Label(panel, background=app.C_PANEL, foreground=app.C_TEXT,
                                font=("Segoe UI", 14, "bold"), justify="left", anchor="w", wraplength=414)
        self.heading.pack(fill="x", pady=(8, 10))
        self.body = tk.Label(panel, background=app.C_PANEL, foreground=app.C_TEXT,
                             font=("Segoe UI", 10), justify="left", anchor="w", wraplength=414)
        self.body.pack(fill="x")
        tk.Label(panel, text="Use the app or move this guide while it is open.",
                 background=app.C_PANEL, foreground=app.C_MUTED, font=("Segoe UI", 8)).pack(anchor="w", pady=(12, 8))
        self.progress = ttk.Progressbar(panel, maximum=len(STEPS), mode="determinate")
        self.progress.pack(fill="x", pady=(0, 12))
        buttons = tk.Frame(panel, background=app.C_PANEL)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Close tutorial", command=self.close).pack(side="left")
        self.next_button = ttk.Button(buttons, text="Next", command=self.next)
        self.next_button.pack(side="right")
        self.back_button = ttk.Button(buttons, text="Back", command=self.back)
        self.back_button.pack(side="right", padx=(0, 6))
        # Four thin edges highlight the control without intercepting its input.
        self.edges = [tk.Frame(app, background=app.C_ACCENT) for _ in range(4)]
        self.show_step()
        self._tick()

    def show_step(self):
        step = STEPS[self.index]
        app = self.app
        if step.section:
            app.vars[step.section].set(True)
            app.apply_section_state(step.section)
        mode = app.vars["mode"].get()
        if step.target == "custom" and mode == "inkhud" and not app._inkhud_custom_expanded:
            app._toggle_inkhud_custom()
        widgets = app.tutorial_targets[step.target]
        self.target = [w for w in widgets if w.winfo_ismapped()]
        app.update_idletasks()
        # Grid visibility can change after expanding a section.
        self.target = [w for w in widgets if w.winfo_ismapped()]
        if not self.target:
            self.target = [app.zoom_range_entry_min.master]
        target = self.target[0]
        canvas = app.controls_canvas
        if step.target != "search":
            region = canvas.bbox("all")
            if region and region[3] > 0:
                position = target.winfo_rooty() - canvas.winfo_rooty() + canvas.canvasy(0) - 12
                canvas.yview_moveto(max(0, position) / region[3])
        self.counter.configure(text=f"INKHUD QUICKSTART  ·  {self.index + 1} of {len(STEPS)}")
        self.heading.configure(text=step.title)
        self.body.configure(text=step_body(step, mode, app.vars["source"].get()))
        self.progress.configure(value=self.index + 1)
        self.back_button.configure(state="disabled" if self.index == 0 else "normal")
        self.next_button.configure(text="Finish" if self.index == len(STEPS) - 1 else "Next")
        self.window.update_idletasks()
        self._position()
        self._highlight()
        self.window.lift()

    def _position(self):
        app = self.app
        self.root_geometry = (app.winfo_rootx(), app.winfo_rooty(), app.winfo_width(), app.winfo_height())
        width = min(450, max(350, app.controls_canvas.winfo_rootx() - app.winfo_rootx() - 48))
        for label in (self.heading, self.body):
            label.configure(wraplength=width - 36)
        self.window.update_idletasks()
        height = self.window.winfo_reqheight()
        chrome = max(0, app.winfo_rooty() - app.winfo_y())
        x = max(0, app.winfo_rootx() + 24)
        y = max(0, app.winfo_rooty() + app.winfo_height() - height - chrome - 24)
        self.window.geometry(f"{width}x{height}+{x}+{y}")

    def _highlight(self):
        visible = [w for w in self.target if w.winfo_ismapped()]
        if not visible:
            self.bounds = None
            for edge in self.edges:
                edge.place_forget()
            return
        app = self.app
        x = min(w.winfo_rootx() for w in visible) - app.winfo_rootx() - 3
        y = min(w.winfo_rooty() for w in visible) - app.winfo_rooty() - 3
        right = max(w.winfo_rootx() + w.winfo_width() for w in visible) - app.winfo_rootx() + 3
        bottom = max(w.winfo_rooty() + w.winfo_height() for w in visible) - app.winfo_rooty() + 3
        if STEPS[self.index].target != "search":
            canvas = app.controls_canvas
            y = max(y, canvas.winfo_rooty() - app.winfo_rooty())
            bottom = min(bottom, canvas.winfo_rooty() - app.winfo_rooty() + canvas.winfo_height())
        x, y = max(0, x), max(0, y)
        right, bottom = min(app.winfo_width(), right), min(app.winfo_height(), bottom)
        width, height = right - x, bottom - y
        if width <= 0 or height <= 0:
            self.bounds = None
            for edge in self.edges:
                edge.place_forget()
            return
        bounds = (x, y, width, height)
        if bounds == self.bounds:
            return
        self.bounds = bounds
        for edge, geometry in zip(self.edges, ((x,y,width,3), (x,bottom-3,width,3), (x,y,3,height), (right-3,y,3,height))):
            left, top, w, h = geometry
            edge.place(x=left, y=top, width=w, height=h)
            edge.lift()

    def _tick(self):
        if self.closed:
            return
        self._highlight()
        app = self.app
        geometry = (app.winfo_rootx(), app.winfo_rooty(), app.winfo_width(), app.winfo_height())
        if geometry != self.root_geometry:
            self._position()
        self.timer = app.after(150, self._tick)

    def next(self):
        if self.index == len(STEPS) - 1:
            self.close()
        else:
            self.index += 1
            self.show_step()

    def back(self):
        if self.index:
            self.index -= 1
            self.show_step()

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.timer is not None:
            self.app.after_cancel(self.timer)
        for edge in self.edges:
            edge.destroy()
        self.window.destroy()
        self.app._tutorial = None
        mark_tutorial_seen()
