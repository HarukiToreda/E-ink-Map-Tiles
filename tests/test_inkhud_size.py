from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import queue
import random
import re
import threading
import tkinter as tk
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from eink_map_tiles.desktop_app import DesktopApp, INKHUD_SIZE_WORKERS
from eink_map_tiles import core


@pytest.fixture
def app(monkeypatch):
    root = tk.Tcl()
    monkeypatch.setattr(tk, "_default_root", root)
    app = DesktopApp.__new__(DesktopApp)
    app.vars = app.make_vars()
    app.map_canvas = SimpleNamespace(winfo_width=lambda: 727, winfo_height=lambda: 688)
    app.map_zoom, app.map_center_lon, app.map_center_lat = 12, -122.4194, 37.7749
    app.inkhud_omit_zooms, app.inkhud_zoom_grids, app.inkhud2_selected_tiles = set(), {}, {}
    app.markers, app.geojson_layers = [], []
    app._icon_cache, app._geojson_label_cache = {}, {}
    app.preview_tile_cache, app.preview_processed_cache, app.inkhud_tile_cache = (OrderedDict() for _ in range(3))
    app.preview_cache_lock = threading.Lock()
    app.inkhud_size_executor = ThreadPoolExecutor(max_workers=INKHUD_SIZE_WORKERS)
    app._inkhud_bytes_per_tile = app._inkhud_sample_job_key = app._inkhud_sample_after_id = None
    app._inkhud_sample_cancel = None
    app._inkhud_size_progress, app._inkhud_size_error = (0, 0), False
    app.syncing_view_bounds = app.applying_style_preset = app.applying_mode_defaults = False
    app.live_update_after_id = None
    timers = {}

    def after(delay, callback):
        name = f"timer-{len(timers)}"
        timers[name] = callback
        return name

    app.after, app.after_cancel = after, lambda timer: timers.pop(timer, None)
    app.draw_flash_bars = lambda *args, **kwargs: None
    yield app
    app.inkhud_size_executor.shutdown(wait=True, cancel_futures=True)
    timers.clear()
    app.vars.clear()  # Dispose Tcl variables on their owning thread.


def map_tile(tile, settings):
    image = Image.new("RGB", (256, 256), "white")
    # Duplicate content and solid tiles deliberately exercise deduplication.
    if tile.x % 3:
        draw = ImageDraw.Draw(image)
        draw.line((5, 0, 255, 240), fill="black", width=2)
        if "highways" in settings["elements"]["include"]:
            for row in range(0, 256, 9):
                draw.line((0, row, 255, 255 - row), fill="black", width=3)
    return image


def header_declared_bytes(header):
    """Independently count C scalar/array storage rather than trusting size helpers."""
    sizes = {"uint8_t": 1, "uint16_t": 2, "uint32_t": 4}
    total = 0
    for kind, array, value in re.findall(
        r"static const (uint\d+_t) \w+(\[\])?\s*=\s*(.*?);", header, re.S
    ):
        if array:
            value = re.sub(r"//[^\n]*", "", value).strip()[1:-1]
            total += sizes[kind] * len([part for part in value.split(",") if part.strip()])
        else:
            total += sizes[kind]
    return total


@pytest.mark.parametrize("layout", ["grid", "mixed", "sparse"])
def test_exact_calculation_matches_exported_header_arrays_and_cached_tiles(app, layout):
    app.vars["min_zoom"].set("12")
    app.vars["max_zoom"].set("13")
    app.vars["inkhud_grid"].set("2x2")
    if layout == "mixed":
        app.inkhud_zoom_grids[13] = 3
    if layout == "sparse":
        app.vars["mode"].set("inkhud2")
        app.inkhud2_selected_tiles = {12: {(654, 1583), (655, 1583)}, 13: {(1310, 3166)}}
    calls = []

    def render(tile, settings):
        calls.append(tile)
        return map_tile(tile, settings)

    app.render_preview_vector_tile = render
    job = app.prepare_inkhud_job(app.build_job())
    measured = app.calculate_inkhud_size(job, threading.Event())
    assert len(calls) == len(job["inkhud_tiles"])
    calls.clear()
    tile_data = [(z, x, y, app.render_inkhud_export_tile(core.Tile(z, x, y), job))
                 for z, x, y in job["inkhud_tiles"]]
    if layout == "grid":
        header, exported = app._build_grid_tile_header(tile_data, job["style"], "test", job["inkhud_specs"], 2, 2)
    else:
        header, exported = app._build_tile_header(tile_data, job["style"], "test")
    assert measured == exported == header_declared_bytes(header)
    assert calls == []  # Export and repeat measurement reuse the calculated pixels.
    assert app.calculate_inkhud_size(job, threading.Event()) == measured
    assert calls == []


def test_highways_toggle_immediately_invalidates_result_and_recalculates(app):
    app.bind_live_controls()
    app.render_preview_vector_tile = map_tile
    app.update_inkhud_flash_bars()
    previous_key = app._inkhud_sample_job_key
    job = app.prepare_inkhud_job(app.build_job())
    previous_size = app.calculate_inkhud_size(job, threading.Event())
    app._apply_inkhud_sample(previous_key, previous_size)
    app._inkhud_sample_cancel = threading.Event()
    app.vars["element_highways"].set(False)
    assert app._inkhud_sample_cancel.is_set()
    assert app._inkhud_sample_job_key != previous_key
    assert app._inkhud_bytes_per_tile is None
    assert "calculating" in app.vars["tile_count"].get()
    new_job = app.prepare_inkhud_job(app.build_job())
    assert "highways" not in new_job["elements"]["include"]
    new_size = app.calculate_inkhud_size(new_job, threading.Event())
    assert new_size != previous_size
    app._apply_inkhud_sample(previous_key, previous_size)  # An obsolete worker cannot restore it.
    assert app._inkhud_bytes_per_tile is None
    app._apply_inkhud_sample(app._inkhud_sample_job_key, new_size)
    assert f"{new_size:,} bytes" in app.vars["tile_count"].get()


def test_grid_and_overlay_snapshot_affect_estimate_and_ignore_later_edits(app):
    app.render_preview_vector_tile = lambda tile, job: Image.new("RGB", (256, 256), "white")
    app.vars["min_zoom"].set("16")
    app.vars["max_zoom"].set("16")
    app.vars["inkhud_grid"].set("1x1")
    baseline = app.prepare_inkhud_job(app.build_job())
    empty_size = app.calculate_inkhud_size(baseline, threading.Event())
    app.markers = [{"icon": "__label__", "label_text": "Test", "font_size": 12,
                    "lat": app.map_center_lat, "lon": app.map_center_lon, "min_zoom": 0, "max_zoom": 20}]
    app.geojson_layers = [{"visible": True, "show_labels": True,
                          "primitives": [{"kind": "point", "lat": app.map_center_lat + .0002,
                                          "lon": app.map_center_lon + .0002, "label": "Point"}]}]
    decorated = app.prepare_inkhud_job(app.build_job())
    assert decorated["inkhud_tiles"] == baseline["inkhud_tiles"]
    assert decorated["inkhud_size_key"] != baseline["inkhud_size_key"]
    app.markers[0]["label_text"] = "Changed after snapshot"
    app.geojson_layers[0]["visible"] = False
    assert decorated["inkhud_overlay"].markers[0]["label_text"] == "Test"
    assert decorated["inkhud_overlay"].geojson_layers[0]["visible"] is True
    assert app.calculate_inkhud_size(decorated, threading.Event()) > empty_size


def test_estimator_uses_export_grid_origin_not_viewport_bbox_center(app):
    job = app.prepare_inkhud_job(app.build_job())
    for spec in job["inkhud_specs"]:
        x, y = app._inkhud_grid_origin(app.map_center_lon, app.map_center_lat, spec["zoom"], spec["grid"])
        assert (spec["tx"], spec["ty"]) == (x, y)
        assert len([tile for tile in job["inkhud_tiles"] if tile[0] == spec["zoom"]]) == spec["grid"] ** 2
    # A tiny pan within the same export tiles keeps the already-computed result valid.
    app.map_center_lon += 1e-9
    assert app.prepare_inkhud_job(app.build_job())["inkhud_size_key"] == job["inkhud_size_key"]


def test_packbits_matches_firmware_column_major_order():
    rng = random.Random(42)
    pixels = bytes(0 if rng.getrandbits(1) else 255 for _ in range(256 * 256))
    image = Image.frombytes("L", (256, 256), pixels)
    expected = bytes(sum((pixels[y * 256 + bx * 8 + bit] == 0) << bit for bit in range(8))
                     for bx in range(32) for y in range(256))
    assert DesktopApp.pack_inkhud_pixels(image) == expected


def test_offset_width_uses_actual_deduplicated_offsets_not_total_payload_size():
    raw = random.Random(17).randbytes(8192)
    tile_data = [(12, 600 + i, 1500, raw) for i in range(4)]
    header, measured = DesktopApp._build_tile_header(tile_data, "osm-eink", "duplicate test")
    assert "uint8_t map_tile_offsets[]" in header  # All offsets are zero despite an 8 KiB blob.
    assert measured == header_declared_bytes(header)
    payloads = DesktopApp._prepare_tile_payloads(tile_data)
    assert len(payloads["unique_payloads"]) == 1


def test_cancelled_size_work_returns_without_waiting_for_blocked_network(app):
    entered, release, cancel = threading.Event(), threading.Event(), threading.Event()
    results = []

    def render(tile, job):
        entered.set()
        assert release.wait(5)
        return map_tile(tile, job)

    app.render_preview_vector_tile = render
    job = app.prepare_inkhud_job(app.build_job())
    worker = threading.Thread(target=lambda: results.append(app.calculate_inkhud_size(job, cancel)))
    worker.start()
    try:
        assert entered.wait(2)
        cancel.set()
        worker.join(1)
        assert not worker.is_alive()
        assert results == [None]
    finally:
        release.set()
        worker.join(2)


@pytest.mark.parametrize("layout", ["grid", "mixed", "sparse"])
@pytest.mark.parametrize("binary", [False, True])
def test_export_files_keep_measured_flash_size_including_sd_exports(app, tmp_path, layout, binary):
    app.vars["min_zoom"].set("12")
    app.vars["max_zoom"].set("13")
    app.vars["inkhud_grid"].set("2x2")
    if layout == "mixed":
        app.inkhud_zoom_grids[13] = 3
    if layout == "sparse":
        app.vars["mode"].set("inkhud2")
        app.inkhud2_selected_tiles = {12: {(654, 1583), (655, 1583)}, 13: {(1310, 3166)}}
    app.messages, app.preview_results = queue.Queue(), queue.SimpleQueue()
    app.cancel_button = app.progress_bar = SimpleNamespace(grid_remove=lambda: None)
    app.render_preview_vector_tile = map_tile
    job = app.prepare_inkhud_job(app.build_job())
    measured = app.calculate_inkhud_size(job, threading.Event())
    destination = tmp_path / ("MapTile.bin" if binary else "MapTile.h")
    if layout == "sparse":
        app._run_inkhud2_export(job, app.inkhud2_selected_tiles, destination, binary=binary)
    else:
        app._run_inkhud_export(job, job["inkhud_specs"], destination, binary=binary)
    messages = list(app.messages.queue)
    assert not any("failed" in message for message in messages), messages
    assert destination.exists()
    kind, key, actual, _ = app.preview_results.get_nowait()
    assert kind == "inkhud-size" and key == job["inkhud_size_key"]
    assert actual == measured
    if binary:
        assert destination.read_bytes().startswith(b"MTB1")
        assert destination.stat().st_size != measured  # SD container overhead is not firmware flash usage.
    else:
        assert header_declared_bytes(destination.read_text()) == measured


def test_failed_download_does_not_cache_a_false_small_size(app):
    def unavailable(tile, settings):
        raise RuntimeError("Network unavailable")

    app.render_preview_vector_tile = unavailable
    job = app.prepare_inkhud_job(app.build_job())
    with pytest.raises(RuntimeError, match="Network unavailable"):
        app.calculate_inkhud_size(job, threading.Event())
    assert len(app.inkhud_tile_cache) == 0


def test_transparent_raster_tiles_match_cached_preview_pixels(app):
    app.vars["source"].set("usgs-topo")
    job = app.prepare_inkhud_job(app.build_job())
    tile = core.Tile(*job["inkhud_tiles"][0])
    rgba = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    ImageDraw.Draw(rgba).line((0, 0, 255, 255), fill=(0, 0, 0, 255), width=2)
    app.render_preview_raster_tile = lambda tile, settings: rgba.copy()
    without_preview = app.render_inkhud_export_tile(tile, job)
    app.inkhud_tile_cache.clear()
    app.preview_processed_cache[app.preview_tile_key(tile, job)] = app.convert_preview_tile(rgba, job).convert("RGB")
    assert app.render_inkhud_export_tile(tile, job) == without_preview


def test_cached_size_does_not_wait_for_unrelated_preview_work(app):
    app.render_preview_vector_tile = map_tile
    job = app.prepare_inkhud_job(app.build_job())
    expected = app.calculate_inkhud_size(job, threading.Event())
    app._inkhud_sample_job_key = job["inkhud_size_key"]
    app.map_drag_start = None
    app.preview_thread = SimpleNamespace(is_alive=lambda: True)
    app.preview_results = queue.SimpleQueue()
    app._run_inkhud_sample(job["inkhud_size_key"], job)
    while True:
        kind, key, size, _ = app.preview_results.get(timeout=2)
        if kind == "inkhud-size":
            assert key == job["inkhud_size_key"] and size == expected
            break
