from PIL import Image, ImageDraw, ImageFont

from eink_map_tiles import core


def line_feature(name="Oak Street", road_class="minor", y=2048):
    return {"properties": {"name": name, "class": road_class},
            "geometry": {"type": "LineString", "coordinates": [[0, y], [4096, y]]}}


def test_polygon_island_preserves_underlying_land():
    image = Image.new("RGB", (256, 256), "green")
    outer = [[0, 0], [4096, 0], [4096, 4096], [0, 4096], [0, 0]]
    island = [[1024, 1024], [3072, 1024], [3072, 3072], [1024, 3072], [1024, 1024]]
    core.draw_polygon(ImageDraw.Draw(image), [outer, island], "blue", "black")
    assert image.getpixel((20, 20)) == (0, 0, 255)
    assert image.getpixel((128, 128)) == (0, 128, 0)
    assert image.getpixel((64, 128)) == (0, 0, 0)


def test_hidden_water_names_do_not_leave_floating_labels():
    image = Image.new("RGB", (256, 256), "white")
    data = {"water_name": {"features": [{"properties": {"name": "Lake"},
                                         "geometry": {"type": "Point", "coordinates": [2048, 2048]}}]}}
    placed = core.draw_labels(ImageDraw.Draw(image), data, 16, ImageFont.load_default(), include_water=False)
    assert placed == []
    assert image.getextrema() == ((255, 255),) * 3


def test_river_label_stays_fully_inside_tile(monkeypatch):
    image = Image.new("RGB", (256, 256), "white")
    positions = []
    original = Image.Image.paste

    def paste(self, source, box=None, mask=None):
        if self is image:
            positions.append(box)
        return original(self, source, box, mask)

    monkeypatch.setattr(Image.Image, "paste", paste)
    data = {"waterway": {"features": [line_feature("Willow Creek", "river")]}}
    core.draw_waterway_names(image, ImageDraw.Draw(image), data, 16, ImageFont.load_default(), [])
    assert positions and all(x >= 3 and y >= 3 for x, y in positions)


def test_close_street_names_respect_layers_and_overview_zoom():
    data = {"transportation_name": {"features": [line_feature()]}}
    font = ImageFont.load_default()
    for zoom, elements, expected in [(14, {"roads"}, False), (16, {"highways"}, False),
                                      (16, {"roads"}, True)]:
        image = Image.new("RGB", (256, 256), "white")
        placed = []
        core.draw_street_names(image, ImageDraw.Draw(image), data, zoom, font, placed, elements)
        assert bool(placed) == expected
        assert (image.getextrema() != ((255, 255),) * 3) == expected


def test_close_street_labels_avoid_place_labels_and_do_not_repeat_names():
    image = Image.new("RGB", (256, 256), "white")
    placed = [(128, 128)]
    data = {"transportation_name": {"features": [line_feature(), line_feature()]}}
    core.draw_street_names(image, ImageDraw.Draw(image), data, 16, ImageFont.load_default(), placed, {"roads"})
    # The name cannot sit over the existing place label, and duplicate geometry
    # cannot produce another label for the same street in this tile.
    assert len(placed) <= 2
    assert placed[0] == (128, 128)
