from PIL import Image
import queue
import threading
from types import SimpleNamespace

import pytest

from eink_map_tiles.desktop_app import DesktopApp
from eink_map_tiles import core
from test_inkhud_size import app as app


def overlay_app(layers):
    app = DesktopApp.__new__(DesktopApp)
    app.geojson_layers = layers
    app._geojson_label_zoom_in_range = lambda z: True
    app._get_geojson_label_image = lambda text, size: Image.new("RGBA", (4, 4), "black")
    return app


def coordinate(z, x, y, px, py):
    return DesktopApp.world_pixel_to_lon_lat(x * 256 + px, y * 256 + py, z)


def test_geojson_segment_crossing_tile_is_visible_with_distant_endpoints():
    z, x, y = 12, 655, 1583
    line = {"kind": "line", "coords": [coordinate(z, x, y, -1000, 128),
                                           coordinate(z, x, y, 1256, 128)]}
    app = overlay_app([{"visible": True, "show_labels": False, "primitives": [line]}])
    image = Image.new("RGB", (256, 256), "white")
    app._draw_geojson_on_tile(image, z, x, y)
    assert any(image.getpixel((128, row)) == (0, 0, 0) for row in (127, 128, 129))


def test_geojson_labels_respect_layer_zoom_range():
    z, x, y = 12, 655, 1583
    lon, lat = coordinate(z, x, y, 128, 128)
    point = {"kind": "point", "lon": lon, "lat": lat, "label": "Nearby"}
    app = overlay_app([{"visible": True, "show_labels": True, "min_zoom": 14,
                        "max_zoom": 16, "primitives": [point]}])
    image = Image.new("RGB", (256, 256), "white")
    app._draw_geojson_on_tile(image, z, x, y)
    assert image.getextrema() == ((255, 255), (255, 255), (255, 255))


@pytest.mark.parametrize("kind", ["regular", "grid", "sparse"])
def test_export_failure_message_survives_deferred_ui_callback(app, tmp_path, monkeypatch, kind):
    callbacks, failures = [], []
    app.after = lambda delay, callback: callbacks.append(callback)
    app.finish_export_failed = lambda error: failures.append(error)
    app.messages, app.preview_results = queue.Queue(), queue.SimpleQueue()
    app.cancel_button = app.progress_bar = SimpleNamespace(grid_remove=lambda: None)
    app.vars["min_zoom"].set("12")
    app.vars["max_zoom"].set("12")
    app.vars["inkhud_grid"].set("1x1")

    def unavailable(*args, **kwargs):
        raise OSError("Map provider unavailable")

    if kind == "regular":
        monkeypatch.setattr(core, "download_tiles", unavailable)
        app.run_export(app.build_job(), tmp_path / "maps", threading.Event())
    else:
        app.render_inkhud_export_tile = unavailable
        if kind == "sparse":
            app.vars["mode"].set("inkhud2")
            app.inkhud2_selected_tiles = {12: {(655, 1583)}}
        job = app.prepare_inkhud_job(app.build_job())
        if kind == "sparse":
            app._run_inkhud2_export(job, app.inkhud2_selected_tiles, tmp_path / "MapTile.h")
        else:
            app._run_inkhud_export(job, job["inkhud_specs"], tmp_path / "MapTile.h")
    assert callbacks
    callbacks[0]()  # Run after the worker's except block has ended.
    assert failures == ["Map provider unavailable"]
