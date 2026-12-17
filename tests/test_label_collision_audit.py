from PIL import Image, ImageDraw

from eink_map_tiles import core
from eink_map_tiles.label_layout import LabelLayout


def line(name, road_class="river", y=2048, start=-4096, end=8192):
    return {"properties": {"name": name, "class": road_class},
            "geometry": {"type": "LineString", "coordinates": [[start, y], [end, y]]}}


def assert_valid_boxes(layout):
    for i, (left, top, right, bottom) in enumerate(layout.boxes):
        assert 3 <= left < right <= 253
        assert 3 <= top < bottom <= 253
        for other in layout.boxes[:i]:
            assert right + 2 <= other[0] or left >= other[2] + 2 or bottom + 2 <= other[1] or top >= other[3] + 2


def test_visible_short_part_of_long_river_can_be_named_without_clipping():
    image = Image.new("RGB", (256, 256), "white")
    layout = LabelLayout()
    data = {"waterway": {"features": [line("Long River", start=-100000, end=7000)]}}
    core.draw_waterway_names(image, ImageDraw.Draw(image), data, 13, core.load_label_font(13, True), layout)
    assert [record["text"] for record in layout.records] == ["Long River"]
    assert_valid_boxes(layout)


def test_long_named_brook_is_available_at_requested_zoom13():
    image = Image.new("RGB", (256, 256), "white")
    layout = LabelLayout()
    data = {"waterway": {"features": [line("Molly Ann Brook", "stream")]}}
    core.draw_waterway_names(image, ImageDraw.Draw(image), data, 13, core.load_label_font(13, True), layout)
    assert any(record["text"] == "Molly Ann Brook" for record in layout.records)
    assert_valid_boxes(layout)


def test_route_river_and_place_names_share_nonoverlapping_real_bounds():
    image = Image.new("RGB", (256, 256), "white")
    draw = ImageDraw.Draw(image)
    data = {"place": {"features": [{"properties": {"name": "Riverside", "class": "town"},
                                    "geometry": {"type": "Point", "coordinates": [600, 600]}}]},
            "waterway": {"features": [line("Broad River", y=2600)]},
            "transportation_name": {"features": [{"properties": {"ref": "208", "network": "US:NJ", "class": "trunk"},
                  "geometry": {"type": "LineString", "coordinates": [[3000, -5000], [3000, 9000]]}}]}}
    layout = core.draw_labels(draw, data, 13, core.load_label_font(13))
    core.draw_route_shields(image, draw, data, 13, core.load_label_font(13, True), layout, {"highways"})
    core.draw_waterway_names(image, draw, data, 13, core.load_label_font(13, True), layout)
    assert {item["kind"] for item in layout.records} == {"place", "route", "water"}
    assert_valid_boxes(layout)


def test_many_waterways_prioritize_major_river_and_keep_small_budget():
    image = Image.new("RGB", (256, 256), "white")
    layout = LabelLayout()
    features = [line(f"Stream {i}", "stream", y=300 + (i % 10) * 350) for i in range(100)]
    features.append(line("Main River", "river", y=2400))
    core.draw_waterway_names(image, ImageDraw.Draw(image), {"waterway": {"features": features}},
                            14, core.load_label_font(14, True), layout)
    assert any(item["text"] == "Main River" for item in layout.records)
    assert len(layout.records) <= 2
    assert_valid_boxes(layout)
