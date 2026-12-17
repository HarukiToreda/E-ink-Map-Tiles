from PIL import Image, ImageDraw
from eink_map_tiles import core
from eink_map_tiles.label_layout import LabelLayout, label_fits, reserve_label, visible_paths


def feature(name, cls, coords, **props):
    return {"properties": {"name": name, "class": cls, **props},
            "geometry": {"type": "LineString", "coordinates": coords}}


def render(data, zoom=13):
    image = Image.new("RGB", (256, 256), "white")
    draw, placed = ImageDraw.Draw(image), LabelLayout()
    font = core.load_label_font(zoom, small=True)
    core.draw_route_shields(image, draw, data, zoom, font, placed, {"highways"})
    core.draw_waterway_names(image, draw, data, zoom, font, placed)
    return placed


def test_angled_rivers_group_fragments_and_stay_on_visible_stretch():
    river = feature("Passaic River", "river", [[-8192, -8192], [8192, 8192]])
    placed = render({"waterway": {"features": [river, river]}})
    assert len(placed.records) == 1
    record = placed.records[0]
    assert 40 < record["anchor"][2] < 50
    assert all(3 <= n <= 253 for n in record["box"])
    x, y, _ = record["anchor"]
    assert abs(x - y) < 1


def test_vertical_river_upright_and_major_river_not_starved_by_minor_streams():
    small = [feature(f"Ditch {i}", "ditch", [[0, i * 120], [4096, i * 120]]) for i in range(15)]
    main = feature("Main River", "river", [[2048, -1000], [2048, 10000]])
    placed = render({"waterway": {"features": small + [main]}})
    assert [r["text"] for r in placed.records] == ["Main River"]
    assert abs(placed.records[0]["anchor"][2]) == 90


def test_route_priority_network_identity_and_sparse_caps():
    roads = [feature("", "primary", [[0, 500], [4096, 500]], ref="504", network="US:NJ:county"),
             feature("", "motorway", [[0, 2000], [4096, 2000]], ref="80", network="US:I"),
             feature("", "trunk", [[0, 3500], [4096, 3500]], ref="208", network="US:NJ")]
    placed = render({"transportation_name": {"features": roads + roads}})
    assert [r["text"] for r in placed.records] == ["I-80", "NJ 208"]
    assert core._route_identity({"ref": "46", "network": "US:US"})[1] == "US 46"
    assert core._route_identity(roads[0]["properties"])[1] == "CR 504"
    assert core._route_identity({"ref": "208", "network": "us-state", "route_1_network": "US:NJ"})[1] == "NJ 208"


def test_all_label_types_share_padded_bounds():
    image = Image.new("RGB", (256, 256), "white")
    draw, placed = ImageDraw.Draw(image), LabelLayout()
    reserve_label(placed, (90, 115, 165, 140), "poi", "Museum")
    data = {"waterway": {"features": [feature("Main River", "river", [[0, 2048], [4096, 2048]])]},
            "transportation_name": {"features": [feature("", "motorway", [[0, 2048], [4096, 2048]], ref="I-80")]}}
    font = core.load_label_font(13, small=True)
    core.draw_route_shields(image, draw, data, 13, font, placed, {"highways"})
    core.draw_waterway_names(image, draw, data, 13, font, placed)
    boxes = list(placed.boxes)
    for i, box in enumerate(boxes):
        rest = LabelLayout()
        rest.boxes = boxes[:i] + boxes[i+1:]
        assert label_fits(rest, box)


def test_routes_respect_highways_and_overview_zoom():
    data = {"transportation_name": {"features": [feature("", "motorway", [[0, 2048], [4096, 2048]], ref="I-80")]}}
    for z, selected in ((12, {"highways"}), (13, {"roads"})):
        image, placed = Image.new("RGB", (256, 256), "white"), LabelLayout()
        core.draw_route_shields(image, ImageDraw.Draw(image), data, z, core.load_label_font(z), placed, selected)
        assert not placed


def test_visible_geometry_clips_crossing_segment_with_off_tile_midpoint():
    paths = visible_paths({"type": "LineString", "coordinates": [[-100000, 2048], [4200, 2048]]})
    assert len(paths) == 1 and paths[0][0] == (2, 128) and paths[0][-1] == (254, 128)
