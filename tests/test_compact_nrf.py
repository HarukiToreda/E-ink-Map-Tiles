import json
import threading

import pytest
from PIL import Image, ImageDraw

from eink_map_tiles import core, desktop_app
from eink_map_tiles.desktop_app import DesktopApp
from test_inkhud_size import app as app, header_declared_bytes


def feature(road_class, subclass="", y=2048):
    return {"properties": {"class": road_class, "subclass": subclass},
            "geometry": {"type": "LineString", "coordinates": [[512, y], [3584, y]]}}


@pytest.mark.parametrize("road_class,subclass,elements", [
    ("footway", "", {"paths"}), ("steps", "", {"paths"}),
    ("cycleway", "", {"paths"}), ("path", "pedestrian", {"roads"}),
    ("minor", "", {"roads"}), ("service", "", {"roads"}),
    ("motorway", "", {"highways"}),
])
def test_compact_keeps_selected_walking_and_road_connections_close_up(road_class, subclass, elements):
    image = Image.new("RGB", (256, 256), "white")
    core.draw_compact_transportation(ImageDraw.Draw(image),
                                    {"transportation": {"features": [feature(road_class, subclass)]}}, 16, elements)
    assert image.getpixel((128, 128)) != (255, 255, 255)


def test_compact_simplifies_overview_without_changing_tile_resolution(monkeypatch):
    data = {"transportation": {"features": [feature("minor")]}}
    monkeypatch.setattr(core, "_cached_vector_data", lambda *args: data)
    overview = core.render_openfreemap_image(core.Tile(13, 1, 1), "test", 1, 1, ["roads"], compact_nrf=True)
    close = core.render_openfreemap_image(core.Tile(16, 1, 1), "test", 1, 1, ["roads"], compact_nrf=True)
    assert overview.size == close.size == (256, 256)
    assert overview.getpixel((128, 128)) == (247, 248, 244)
    assert close.getpixel((128, 128)) == (17, 17, 17)
    assert len(DesktopApp.pack_inkhud_pixels(core.inkhud_process(close, .96, .96))) == 8192


def test_pedestrian_streets_and_unknown_roads_obey_normal_layer_switches():
    for road_class, subclass in [("path", "pedestrian"), ("residential", "")]:
        data = {"transportation": {"features": [feature(road_class, subclass)]}}
        enabled = Image.new("RGB", (256, 256), "white")
        disabled = enabled.copy()
        core.draw_transportation(ImageDraw.Draw(enabled), data, 16, {"roads"})
        core.draw_transportation(ImageDraw.Draw(disabled), data, 16, set())
        assert enabled.tobytes() != disabled.tobytes()
        assert disabled.getextrema() == ((255, 255),) * 3


def test_compact_toggle_invalidates_every_cache_and_matches_export_size(app):
    app.vars["min_zoom"].set("14")
    app.vars["max_zoom"].set("14")
    app.vars["inkhud_grid"].set("1x1")
    calls = []

    def render(tile, settings):
        calls.append(settings["compact_nrf"])
        image = Image.new("RGB", (256, 256), "white")
        if settings["compact_nrf"]:
            ImageDraw.Draw(image).line((0, 0, 255, 255), fill="black", width=1)
        return image

    app.render_preview_vector_tile = render
    regular = app.prepare_inkhud_job(app.build_job())
    app.calculate_inkhud_size(regular, threading.Event())
    app.vars["compact_nrf"].set(True)
    compact = app.prepare_inkhud_job(app.build_job())
    tile = core.Tile(*compact["inkhud_tiles"][0])
    assert compact["inkhud_size_key"] != regular["inkhud_size_key"]
    assert app.preview_tile_key(tile, compact) != app.preview_tile_key(tile, regular)
    measured = app.calculate_inkhud_size(compact, threading.Event())
    raw = app.render_inkhud_export_tile(tile, compact)
    header, actual = app._build_grid_tile_header([(*compact["inkhud_tiles"][0], raw)], "osm-eink", "compact", compact["inkhud_specs"], 1, 1)
    assert measured == actual == header_declared_bytes(header)
    assert calls == [False, True]


def test_compact_session_round_trip_preserves_custom_conversion(app, tmp_path, monkeypatch):
    path = tmp_path / "map-session.json"
    app._inkhud_custom_expanded = False
    app.vars["compact_nrf"].set(True)
    app.vars["brightness"].set(core.DEFAULT_BRIGHTNESS)
    app.vars["contrast"].set(core.DEFAULT_CONTRAST)
    monkeypatch.setattr(desktop_app.filedialog, "asksaveasfilename", lambda **kwargs: str(path))
    monkeypatch.setattr(desktop_app.filedialog, "askopenfilename", lambda **kwargs: str(path))
    app.save_session()
    assert json.loads(path.read_text())["settings"]["compact_nrf"] is True
    app.vars["compact_nrf"].set(False)
    app.vars["brightness"].set(.8)
    app.marker_placing = False
    app.update_mode_sensitive_controls = lambda: None
    app.refresh_marker_list = app.refresh_geojson_list = app.sync_view_area = lambda: None
    app.schedule_preview = lambda **kwargs: None
    app.update_slider_labels = lambda: None
    app.load_session()
    app.apply_inkhud_defaults_if_unchanged()
    assert app.vars["compact_nrf"].get() is True
    assert app.vars["brightness"].get() == core.DEFAULT_BRIGHTNESS
    assert app.vars["contrast"].get() == core.DEFAULT_CONTRAST


@pytest.mark.parametrize("longitude,latitude,zoom", [(179.999, 0, 12), (-179.999, 0, 12),
                                                     (0, 85.05, 12), (0, -85.05, 12), (0, 0, 0)])
def test_edge_export_selection_has_valid_unique_tile_coordinates(app, longitude, latitude, zoom):
    app.map_center_lon, app.map_center_lat = longitude, latitude
    app.vars["min_zoom"].set(str(zoom))
    app.vars["max_zoom"].set(str(zoom))
    job = app.prepare_inkhud_job(app.build_job())
    assert len(job["inkhud_tiles"]) == len(set(job["inkhud_tiles"]))
    assert all(0 <= x < 2 ** z and 0 <= y < 2 ** z for z, x, y in job["inkhud_tiles"])
    app.render_preview_vector_tile = lambda *args: Image.new("RGB", (256, 256), "white")
    measured = app.calculate_inkhud_size(job, threading.Event())
    records = [(z, x, y, app.render_inkhud_export_tile(core.Tile(z, x, y), job)) for z, x, y in job["inkhud_tiles"]]
    if any(spec["wrap"] for spec in job["inkhud_specs"]):
        header, actual = app._build_tile_header(records, "osm-eink", "wrapped")
    else:
        g = job["inkhud_specs"][0]["grid"]
        header, actual = app._build_grid_tile_header(records, "osm-eink", "edge", job["inkhud_specs"], g, g)
    assert measured == actual == header_declared_bytes(header)


def test_line_label_position_interpolates_instead_of_snapping_to_endpoint():
    geometry = {"type": "LineString", "coordinates": [[0, 0], [3000, 0], [4000, 0]]}
    assert core._line_point_at(geometry, .5) == [2000, 0]
    geometry["coordinates"] = [[0, 0], [8000, 0]]
    assert core._line_point_at(geometry, .5) == [4000, 0]


@pytest.mark.parametrize("topo", [False, True])
def test_standard_strokes_keep_every_selected_feature_and_distinct_symbols(monkeypatch, topo):
    features = [feature(name) for name in ("motorway", "trunk", "primary", "secondary", "tertiary",
                                          "minor", "service", "footway", "steps", "cycleway", "rail", "ferry", "residential")]
    features.append(feature("path", "pedestrian"))
    records = []
    monkeypatch.setattr(core, "draw_geometry_lines", lambda draw, geometry, color, width, **kwargs:
                        records.append((geometry, width, kwargs)))
    core.draw_transportation(None, {"transportation": {"features": features}}, 16, set(core.MAP_ELEMENTS), topo)
    assert len(records) == len(features)  # One stroke per original feature, no extra casings.
    assert all(record[0] is item["geometry"] for record, item in zip(records, features))
    assert records[0][1] == 3 and records[5][1] == 1
    assert records[7][2]["dashed"] and records[10][2]["dashed"]
    assert not records[-1][2]["dashed"]


@pytest.mark.parametrize("style", ["osm-eink", "osm-eink-topo"])
@pytest.mark.parametrize("zoom", [14, 15, 16])
def test_compact_only_changes_overview_not_close_up_detail(monkeypatch, style, zoom):
    data = {"transportation": {"features": [feature("minor"), feature("footway", y=1024),
                                               feature("path", "pedestrian", y=3072)]},
            "boundary": {"features": [feature("boundary", y=512)]}}
    monkeypatch.setattr(core, "_cached_vector_data", lambda *args: data)
    terrain = []

    def topography(image, *args):
        terrain.append(True)
        ImageDraw.Draw(image).line((0, 16, 255, 16), fill="#888888")

    monkeypatch.setattr(core, "draw_topography", topography)
    selected = ["roads", "paths", "boundaries"]
    normal = core.render_openfreemap_image(core.Tile(zoom, 1, 1), "test", 1, 1, selected, style)
    compact = core.render_openfreemap_image(core.Tile(zoom, 1, 1), "test", 1, 1, selected, style, True)
    assert normal.tobytes() == compact.tobytes()
    assert len(terrain) == (2 if "topo" in style else 0)


def test_compact_option_applies_to_topo_vector_maps(app):
    app.vars["compact_nrf"].set(True)
    app.vars["style"].set("osm-eink-topo")
    assert app.build_job()["compact_nrf"] is True
    app.vars["source"].set("usgs-topo")
    assert app.build_job()["compact_nrf"] is False


@pytest.mark.parametrize("data", [[], {"map_center_lat": "NaN"}, {"settings": {"source": "unknown"}},
                                  {"settings": {"compact_nrf": "false"}}])
def test_invalid_session_is_rejected_before_changing_current_map(app, tmp_path, monkeypatch, data):
    path = tmp_path / "invalid.json"
    path.write_text(json.dumps(data))
    original = app.map_center_lat, app.map_center_lon, app.vars["compact_nrf"].get()
    errors = []
    monkeypatch.setattr(desktop_app.filedialog, "askopenfilename", lambda **kwargs: str(path))
    monkeypatch.setattr(desktop_app.messagebox, "showerror", lambda *args: errors.append(args))
    app.load_session()
    assert errors and original == (app.map_center_lat, app.map_center_lon, app.vars["compact_nrf"].get())
