from __future__ import annotations

import json
from bisect import bisect_left
import math
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from concurrent.futures import Future
from io import BytesIO
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .label_layout import (LabelLayout, label_fits, reserve_label, label_seen,
                           kind_count, visible_paths, path_length, line_candidates)

DEFAULT_URL_TEMPLATE = None
OPENFREEMAP_VECTOR_TEMPLATE = "https://tiles.openfreemap.org/planet/latest/{z}/{x}/{y}.pbf"
OPENFREEMAP_MAX_DETAIL_ZOOM = 14
OVERZOOM_MAX_DETAIL_ZOOM = 16
TOPO_MAX_DETAIL_ZOOM = OVERZOOM_MAX_DETAIL_ZOOM
TERRAIN_TERRARIUM_TEMPLATE = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
DEFAULT_USER_AGENT = (
    f"eink-map-tiles/{__version__} "
    "(+https://github.com/HarukiToreda/E-ink-Map-Tiles)"
)
MAX_MERCATOR_LAT = 85.05112878
VECTOR_EXTENT = 4096
MAP_ELEMENTS = ("land", "water", "roads", "highways", "paths", "buildings", "boundaries", "labels", "pois", "transit")
DEFAULT_STYLE = "osm-eink"
DEFAULT_BRIGHTNESS = 0.99
DEFAULT_CONTRAST = 1.15
DEFAULT_THRESHOLD = 120
DEFAULT_INCLUDE_ELEMENTS = [element for element in MAP_ELEMENTS if element not in {"buildings", "pois"}]
DEFAULT_TOPO_ELEMENTS = ["land", "water", "paths", "labels"]
DEFAULT_ATTRIBUTION = {
    "map_data": "© OpenStreetMap contributors",
    "map_data_license": "Open Database License (ODbL) 1.0",
    "openmaptiles": "© OpenMapTiles, if using OpenMapTiles schema/data",
    "terrain": "© Mapzen terrain tiles, if using topo style",
    "notes": "Verify and preserve attribution required by your tile source/provider.",
}


@dataclass(frozen=True)
class BBox:
    west: float
    south: float
    east: float
    north: float


@dataclass(frozen=True)
class Tile:
    z: int
    x: int
    y: int


def parse_zooms(value: str) -> list[int]:
    zooms: set[int] = set()
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start_text, end_text = part.split("-", 1)
            start = int(start_text)
            end = int(end_text)
            if end < start:
                raise ValueError(f"Invalid zoom range: {part}")
            zooms.update(range(start, end + 1))
        else:
            zooms.add(int(part))
    if not zooms:
        raise ValueError("At least one zoom level is required")
    if min(zooms) < 0 or max(zooms) > 20:
        raise ValueError("Zoom levels must be between 0 and 20")
    return sorted(zooms)


def bbox_from_center(lat: float, lon: float, radius_km: float) -> BBox:
    if not -90 <= lat <= 90:
        raise ValueError("lat must be between -90 and 90")
    if not -180 <= lon <= 180:
        raise ValueError("lon must be between -180 and 180")
    if radius_km <= 0:
        raise ValueError("radius_km must be greater than zero")
    lat_delta = radius_km / 111.32
    lon_scale = max(math.cos(math.radians(lat)), 0.01)
    lon_delta = radius_km / (111.32 * lon_scale)
    return BBox(
        west=normalize_lon(lon - lon_delta),
        south=max(lat - lat_delta, -90),
        east=normalize_lon(lon + lon_delta),
        north=min(lat + lat_delta, 90),
    )


def normalize_lon(lon: float) -> float:
    while lon < -180:
        lon += 360
    while lon > 180:
        lon -= 360
    return lon


def lonlat_to_tile(lon: float, lat: float, z: int) -> tuple[int, int]:
    lat = max(min(lat, MAX_MERCATOR_LAT), -MAX_MERCATOR_LAT)
    n = 2**z
    x = int(math.floor((lon + 180.0) / 360.0 * n))
    lat_rad = math.radians(lat)
    y = int(math.floor((1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n))
    return clamp(x, 0, n - 1), clamp(y, 0, n - 1)


def clamp(value: int, low: int, high: int) -> int:
    return max(low, min(value, high))


def tiles_for_bbox(bbox: BBox, zooms: list[int]) -> list[Tile]:
    tiles: list[Tile] = []
    for z in zooms:
        seen: set[tuple[int, int, int]] = set()
        for x_min, x_max, y_min, y_max in tile_ranges_for_bbox(bbox, z):
            for x in range(x_min, x_max + 1):
                for y in range(y_min, y_max + 1):
                    key = (z, x, y)
                    if key not in seen:
                        seen.add(key)
                        tiles.append(Tile(z=z, x=x, y=y))
    return tiles


def tile_ranges_for_bbox(bbox: BBox, z: int) -> list[tuple[int, int, int, int]]:
    lon_spans = [(bbox.west, bbox.east)]
    if bbox.west > bbox.east:
        lon_spans = [(bbox.west, 180.0), (-180.0, bbox.east)]
    ranges = []
    for west, east in lon_spans:
        x_min, y_min = lonlat_to_tile(west, bbox.north, z)
        x_max, y_max = lonlat_to_tile(east, bbox.south, z)
        ranges.append((min(x_min, x_max), max(x_min, x_max), min(y_min, y_max), max(y_min, y_max)))
    return ranges


def count_tiles_for_bbox(bbox: BBox, zooms: list[int]) -> int:
    total = 0
    for z in zooms:
        for x_min, x_max, y_min, y_max in tile_ranges_for_bbox(bbox, z):
            total += (x_max - x_min + 1) * (y_max - y_min + 1)
    return total


def first_tile_for_bbox(bbox: BBox, zooms: list[int]) -> Tile | None:
    if not zooms:
        return None
    ranges = tile_ranges_for_bbox(bbox, zooms[0])
    if not ranges:
        return None
    x_min, _x_max, y_min, _y_max = ranges[0]
    return Tile(z=zooms[0], x=x_min, y=y_min)


def tile_output_path(output_root: Path, style: str, layout: str, tile: Tile) -> Path:
    if layout == "single-map":
        base = output_root / "map"
    elif layout == "meshtastic-sd":
        base = output_root / "maps" / style
    elif layout == "style-root":
        base = output_root / style
    else:
        base = output_root / "tiles" / style
    return base / str(tile.z) / str(tile.x) / f"{tile.y}.png"


def tile_url(template: str, tile: Tile) -> str:
    return template.format(z=tile.z, x=tile.x, y=tile.y)


def fetch_tile(url: str, destination: Path, user_agent: str, timeout: float, retries: int) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": user_agent})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                if response.status != 200:
                    raise RuntimeError(f"HTTP {response.status}")
                with tempfile.NamedTemporaryFile(delete=False, suffix=".tile") as temp_file:
                    shutil.copyfileobj(response, temp_file)
                    temp_path = Path(temp_file.name)
            temp_path.replace(destination)
            return
        except (OSError, urllib.error.URLError, RuntimeError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(min(2**attempt, 10))
    raise RuntimeError(f"Failed to fetch {url}: {last_error}")


def fetch_bytes(url: str, user_agent: str, timeout: float, retries: int) -> bytes:
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": user_agent})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                if response.status != 200:
                    raise RuntimeError(f"HTTP {response.status}")
                return response.read()
        except (OSError, urllib.error.URLError, RuntimeError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(min(2**attempt, 10))
    raise RuntimeError(f"Failed to fetch {url}: {last_error}")


def render_openfreemap_tile(
    tile: Tile,
    destination: Path,
    user_agent: str,
    timeout: float,
    retries: int,
    elements: list[str] | tuple[str, ...] | None = None,
    style: str = "osm-eink",
    compact_nrf: bool = False,
) -> None:
    image = render_openfreemap_image(tile, user_agent, timeout, retries, elements, style, compact_nrf)
    destination.parent.mkdir(parents=True, exist_ok=True)
    image.save(destination, format="PNG", optimize=True)


_VECTOR_DATA_CACHE: "OrderedDict[tuple, dict]" = OrderedDict()
_VECTOR_DATA_CACHE_MAX = 160
_VECTOR_DATA_CACHE_LOCK = threading.Lock()
_VECTOR_DATA_INFLIGHT: dict[tuple, Future] = {}


def _cached_vector_data(tile: Tile, user_agent: str, timeout: float, retries: int, overzoom: bool) -> dict:
    """Share decoded tiles and in-flight requests across preview, estimate and export."""
    key = (tile.z, tile.x, tile.y, overzoom)
    with _VECTOR_DATA_CACHE_LOCK:
        cached = _VECTOR_DATA_CACHE.get(key)
        if cached is not None:
            _VECTOR_DATA_CACHE.move_to_end(key)
            return cached
        pending = _VECTOR_DATA_INFLIGHT.get(key)
        owner = pending is None
        if owner:
            pending = Future()
            _VECTOR_DATA_INFLIGHT[key] = pending
    if not owner:
        return pending.result()
    try:
        if overzoom:
            data = fetch_overzoomed_openfreemap_data(tile, user_agent, timeout, retries)
        else:
            from mapbox_vector_tile import decode
            raw = fetch_bytes(tile_url(OPENFREEMAP_VECTOR_TEMPLATE, tile), user_agent, timeout, retries)
            data = decode(raw, default_options={"y_coord_down": True}) if raw else {}
        with _VECTOR_DATA_CACHE_LOCK:
            _VECTOR_DATA_CACHE[key] = data
            _VECTOR_DATA_CACHE.move_to_end(key)
            while len(_VECTOR_DATA_CACHE) > _VECTOR_DATA_CACHE_MAX:
                _VECTOR_DATA_CACHE.popitem(last=False)
        pending.set_result(data)
        return data
    except BaseException as exc:
        pending.set_exception(exc)
        raise
    finally:
        with _VECTOR_DATA_CACHE_LOCK:
            _VECTOR_DATA_INFLIGHT.pop(key, None)


def render_openfreemap_image(
    tile: Tile,
    user_agent: str,
    timeout: float,
    retries: int,
    elements: list[str] | tuple[str, ...] | None = None,
    style: str = "osm-eink",
    compact_nrf: bool = False,
):
    from PIL import Image, ImageDraw

    selected = set(elements if elements is not None else MAP_ELEMENTS)
    topo = is_topo_style(style)
    overzoom = supports_vector_overzoom(style) and tile.z > OPENFREEMAP_MAX_DETAIL_ZOOM
    data = _cached_vector_data(tile, user_agent, timeout, retries, overzoom)
    image = Image.new("RGB", (256, 256), "#f7f8f4")
    draw = ImageDraw.Draw(image)

    if "land" in selected:
        draw_polygon_layer(draw, data, "landcover", "#c4cbc4", "#a7b1aa")
        draw_polygon_layer(draw, data, "landuse", "#e5e6e1", "#888888")
        draw_polygon_layer(draw, data, "park", "#b8c2b9", "#9ba89e")
    if topo:
        draw_topography(image, tile, user_agent, timeout, retries)
    if "water" in selected:
        draw_polygon_layer(draw, data, "water", "#404040", "#222222")
        draw_waterways(draw, data, tile.z, "#6f7d77")
    if "buildings" in selected and not topo:
        draw_polygon_layer(draw, data, "building", "#d0d5cf", "#222222")
    if "boundaries" in selected and (not compact_nrf or tile.z <= 10 or tile.z >= 14):
        draw_line_layer(draw, data, "boundary", "#7d8781" if tile.z <= 6 else "#929c96", width=1)
    if {"roads", "highways", "paths", "transit"} & selected:
        if compact_nrf:
            draw_compact_transportation(draw, data, tile.z, selected, topo=topo)
        else:
            draw_transportation(draw, data, tile.z, selected, topo=topo)
    shared_placed = LabelLayout()
    if "pois" in selected and tile.z >= 13:
        # Reserve marker ink before any text so labels cannot cover useful POI dots.
        for feature in data.get("poi", {}).get("features", []):
            point = representative_point(feature.get("geometry", {}))
            if point and label_text(feature.get("properties", {})):
                x, y = scale_point(point)
                if 0 <= x < 256 and 0 <= y < 256:
                    reserve_label(shared_placed, (x - 2, y - 2, x + 2, y + 2), "poi-dot", "", anchor=(x, y))
    if "labels" in selected:
        draw_labels(draw, data, tile.z, load_label_font(tile.z), include_water="water" in selected, placed=shared_placed)
    if "pois" in selected:
        draw_pois(draw, data, tile.z, load_label_font(tile.z, small=True), shared_placed)
    if "labels" in selected:
        font = load_label_font(tile.z, small=True)
        draw_route_shields(image, draw, data, tile.z, font, shared_placed, selected)
        if "water" in selected:
            draw_waterway_names(image, draw, data, tile.z, font, shared_placed)
        draw_street_names(image, draw, data, tile.z, font, shared_placed, selected)
        if "paths" in selected:
            draw_transportation_names(image, draw, data, tile.z, font, shared_placed)
    return image


def is_topo_style(style: str | None) -> bool:
    return "topo" in (style or "").lower()


def supports_vector_overzoom(style: str | None) -> bool:
    style_name = (style or DEFAULT_STYLE).lower()
    return style_name == DEFAULT_STYLE or is_topo_style(style_name)


def fetch_overzoomed_openfreemap_data(tile: Tile, user_agent: str, timeout: float, retries: int) -> dict:
    scale = 2 ** (tile.z - OPENFREEMAP_MAX_DETAIL_ZOOM)
    parent = Tile(z=OPENFREEMAP_MAX_DETAIL_ZOOM, x=tile.x // scale, y=tile.y // scale)
    data = _cached_vector_data(parent, user_agent, timeout, retries, False)
    return overzoom_vector_data(data, tile, scale)


def overzoom_vector_data(data: dict, tile: Tile, scale: int) -> dict:
    offset_x = (tile.x % scale) * VECTOR_EXTENT / scale
    offset_y = (tile.y % scale) * VECTOR_EXTENT / scale
    transformed: dict[str, dict] = {}
    for layer_name, layer in data.items():
        features = []
        for feature in layer.get("features", []):
            geometry = feature.get("geometry", {})
            features.append(
                {
                    **feature,
                    "geometry": {
                        **geometry,
                        "coordinates": overzoom_coordinates(geometry.get("coordinates", []), offset_x, offset_y, scale),
                    },
                }
            )
        transformed[layer_name] = {**layer, "features": features}
    return transformed


def overzoom_coordinates(value, offset_x: float, offset_y: float, scale: int):
    if (
        isinstance(value, (list, tuple))
        and len(value) >= 2
        and isinstance(value[0], (int, float))
        and isinstance(value[1], (int, float))
    ):
        return [(value[0] - offset_x) * scale, (value[1] - offset_y) * scale]
    if isinstance(value, list):
        return [overzoom_coordinates(item, offset_x, offset_y, scale) for item in value]
    if isinstance(value, tuple):
        return tuple(overzoom_coordinates(item, offset_x, offset_y, scale) for item in value)
    return value


def draw_topography(image, tile: Tile, user_agent: str, timeout: float, retries: int) -> None:
    from PIL import ImageDraw

    if tile.z < 4:
        return
    try:
        terrain = fetch_terrain_image(tile, user_agent, timeout, retries)
    except RuntimeError:
        return
    elevations = decode_terrarium(terrain)
    apply_hillshade(image, elevations)
    draw_contours(ImageDraw.Draw(image), elevations, tile.z)


def fetch_terrain_image(tile: Tile, user_agent: str, timeout: float, retries: int):
    from PIL import Image

    terrain_z = min(tile.z, 15)
    scale = 2 ** max(tile.z - terrain_z, 0)
    terrain_tile = Tile(z=terrain_z, x=tile.x // scale, y=tile.y // scale)
    data = fetch_bytes(tile_url(TERRAIN_TERRARIUM_TEMPLATE, terrain_tile), user_agent, timeout, retries)
    with Image.open(BytesIO(data)) as image:
        terrain = image.convert("RGB")
    if scale > 1:
        crop_size = max(1, 256 // scale)
        offset_x = (tile.x % scale) * crop_size
        offset_y = (tile.y % scale) * crop_size
        terrain = terrain.crop((offset_x, offset_y, offset_x + crop_size, offset_y + crop_size)).resize((256, 256), Image.Resampling.BILINEAR)
    return terrain


def decode_terrarium(image) -> list[list[float]]:
    pixels = image.load()
    elevations: list[list[float]] = []
    for y in range(256):
        row = []
        for x in range(256):
            red, green, blue = pixels[x, y]
            row.append((red * 256 + green + blue / 256) - 32768)
        elevations.append(row)
    return elevations


def apply_hillshade(image, elevations: list[list[float]]) -> None:
    from PIL import Image

    shade = Image.new("L", (256, 256), 225)
    shade_pixels = shade.load()
    for y in range(1, 255):
        prev_row = elevations[y - 1]
        row = elevations[y]
        next_row = elevations[y + 1]
        for x in range(1, 255):
            east_west = row[x + 1] - row[x - 1]
            north_south = next_row[x] - prev_row[x]
            relief = max(-42, min(42, (east_west + north_south) * 0.42))
            slope = min(26, (abs(east_west) + abs(north_south)) * 0.09)
            shade_pixels[x, y] = int(max(168, min(244, 222 + relief - slope)))
    shaded = Image.blend(image.convert("RGB"), shade.convert("RGB"), 0.28)
    image.paste(shaded)


def draw_contours(draw, elevations: list[list[float]], z: int) -> None:
    step = 4 if z < 10 else 2
    if z < 7:
        interval = 500
    elif z < 10:
        interval = 250
    elif z < 13:
        interval = 100
    else:
        interval = 40
    index_interval = interval * 5
    for y in range(0, 255, step):
        for x in range(0, 255, step):
            e00 = elevations[y][x]
            e10 = elevations[y][min(x + step, 255)]
            e11 = elevations[min(y + step, 255)][min(x + step, 255)]
            e01 = elevations[min(y + step, 255)][x]
            minimum = min(e00, e10, e11, e01)
            maximum = max(e00, e10, e11, e01)
            if maximum - minimum < 1:
                continue
            start = math.floor(minimum / interval) + 1
            end = math.floor(maximum / interval)
            for level_index in range(start, end + 1):
                level = level_index * interval
                points = contour_intersections(x, y, step, e00, e10, e11, e01, level)
                if len(points) >= 2:
                    color = "#87918b" if level % index_interval == 0 else "#a9b2ac"
                    draw.line(points[:2], fill=color, width=1)
                if len(points) == 4:
                    color = "#87918b" if level % index_interval == 0 else "#a9b2ac"
                    draw.line(points[2:4], fill=color, width=1)


def contour_intersections(
    x: int, y: int, step: int,
    e00: float, e10: float, e11: float, e01: float,
    level: float,
) -> list[tuple[float, float]]:
    points: list[tuple[float, float]] = []
    add_contour_point(points, e00, e10, level, (x, y), (x + step, y))
    add_contour_point(points, e10, e11, level, (x + step, y), (x + step, y + step))
    add_contour_point(points, e11, e01, level, (x + step, y + step), (x, y + step))
    add_contour_point(points, e01, e00, level, (x, y + step), (x, y))
    return points


def add_contour_point(
    points: list[tuple[float, float]],
    a: float, b: float, level: float,
    start: tuple[int, int], end: tuple[int, int],
) -> None:
    if (a < level <= b) or (b < level <= a):
        fraction = 0.5 if a == b else (level - a) / (b - a)
        points.append((start[0] + (end[0] - start[0]) * fraction, start[1] + (end[1] - start[1]) * fraction))


def draw_polygon_layer(draw, data: dict, layer_name: str, fill: str, outline: str | None) -> None:
    for feature in data.get(layer_name, {}).get("features", []):
        geometry = feature.get("geometry", {})
        geometry_type = geometry.get("type")
        coordinates = geometry.get("coordinates", [])
        if geometry_type == "Polygon":
            draw_polygon(draw, coordinates, fill, outline)
        elif geometry_type == "MultiPolygon":
            for polygon in coordinates:
                draw_polygon(draw, polygon, fill, outline)


def draw_polygon(draw, rings: list, fill: str, outline: str | None) -> None:
    if not rings:
        return
    from PIL import Image, ImageDraw

    scaled = [[scale_point(point) for point in ring] for ring in rings]
    if len(scaled[0]) < 3:
        return
    # Rasterize the whole polygon as a mask so holes preserve underlying land,
    # roads, and other layers instead of painting them as water/buildings.
    mask = Image.new("1", (256, 256), 0)
    mask_draw = ImageDraw.Draw(mask)
    mask_draw.polygon(scaled[0], fill=1)
    for hole in scaled[1:]:
        if len(hole) >= 3:
            mask_draw.polygon(hole, fill=0)
    draw.bitmap((0, 0), mask, fill=fill)
    if outline is not None:
        for ring in scaled:
            if len(ring) >= 3:
                draw.line(ring + [ring[0]], fill=outline, width=1)


def draw_line_layer(draw, data: dict, layer_name: str, color: str, width: int = 1) -> None:
    for feature in data.get(layer_name, {}).get("features", []):
        draw_geometry_lines(draw, feature.get("geometry", {}), color, width)


def draw_waterways(draw, data: dict, z: int, color: str) -> None:
    # Real-world typical widths in metres by class.
    # Rivers/canals have polygon water areas already rendered — keep centerline thin (max 3px).
    # Streams/drains have no polygon, so width can represent their actual span.
    real_width_m = {
        "river":  10,   # polygon already fills the body; centerline stays thin
        "canal":   8,
        "stream":  5,
        "drain":   2,
        "ditch":   1,
    }
    import math as _math
    metres_per_px = 40075016.686 / (256 * (2 ** z))
    for feature in data.get("waterway", {}).get("features", []):
        props = feature.get("properties", {})
        wclass = props.get("class", props.get("brunnel", "stream"))
        real_m = real_width_m.get(wclass)
        if real_m is None:
            continue
        width = max(1, round(real_m / metres_per_px))
        draw_geometry_lines(draw, feature.get("geometry", {}), color, width)


def draw_transportation(draw, data: dict, z: int, elements: set[str], topo: bool = False) -> None:
    if z <= 5 and not topo:
        return
    # Stroke optimization is standard, independent of the optional detail filter.
    # Keep class hierarchy and trail/transit symbols without duplicate casings.
    path_style = ("#111111", None, 1, 0)
    class_styles = {
        "motorway": ("#111111", None, 1 if z < 12 else 3, 0),
        "trunk": ("#111111", None, 1 if z < 12 else 3, 0),
        "primary": ("#111111", None, 1 if z < 12 else 2, 0),
        "secondary": ("#111111", None, 2, 0),
        "tertiary": ("#111111", None, 2, 0),
        "minor": ("#111111", None, 1, 0),
        "service": ("#111111", None, 1, 0),
        "track": path_style, "path": path_style, "footway": path_style,
        "cycleway": path_style, "bridleway": path_style, "steps": path_style,
        "rail": ("#111111", None, 1, 0),
    }
    line_jobs = []
    path_classes = {"track", "path", "footway", "cycleway", "bridleway", "steps"}
    for feature in data.get("transportation", {}).get("features", []):
        properties = feature.get("properties", {})
        road_class = properties.get("class", "")
        subclass = properties.get("subclass", "")
        # Pedestrian streets are solid; walking trails keep their dashed symbol.
        pedestrian_street = road_class == "path" and subclass == "pedestrian"
        if z < 12 and road_class not in {"motorway", "trunk", "primary"} and not (topo and road_class in path_classes):
            continue
        if road_class in {"motorway", "trunk", "primary"} and "highways" not in elements:
            continue
        if road_class in {"secondary", "tertiary", "minor", "service"} and "roads" not in elements:
            continue
        if pedestrian_street and not ({"roads", "paths"} & elements):
            continue
        if road_class in path_classes and not pedestrian_street and "paths" not in elements:
            continue
        if road_class in {"rail", "ferry", "aerialway", "cable_car"} and "transit" not in elements:
            continue
        if road_class not in class_styles and road_class not in {"ferry", "aerialway", "cable_car"} and "roads" not in elements:
            continue
        casing, fill, casing_width, fill_width = class_styles.get(road_class, ("#111111", None, 1, 0))
        if pedestrian_street:
            casing_width = 2 if z >= 15 else 1
        transit = road_class in {"rail", "ferry", "aerialway", "cable_car"}
        dashed = (road_class in path_classes and not pedestrian_street) or transit
        dash = 4 if transit else (2 if topo and dashed else 1)
        gap = 2 if transit else (4 if topo and dashed else 5)
        line_jobs.append((feature.get("geometry", {}), casing, fill, casing_width, fill_width, dashed, dash, gap))

    for geometry, casing, _fill, casing_width, _fill_width, dashed, dash, gap in line_jobs:
        draw_geometry_lines(draw, geometry, casing, casing_width, dashed=dashed, dash=dash, gap=gap)
    for geometry, _casing, fill, _casing_width, fill_width, dashed, dash, gap in line_jobs:
        if fill and fill_width > 0:
            draw_geometry_lines(draw, geometry, fill, fill_width, dashed=dashed, dash=dash, gap=gap)


def draw_compact_transportation(draw, data: dict, z: int, elements: set[str], topo: bool = False) -> None:
    """Optional overview detail reduction; close views use the standard renderer."""
    if z >= 14:
        draw_transportation(draw, data, z, elements, topo=topo)
        return
    overview_classes = {"motorway", "trunk", "primary", "secondary", "tertiary"}
    features = []
    for feature in data.get("transportation", {}).get("features", []):
        properties = feature.get("properties", {})
        pedestrian = properties.get("class") == "path" and properties.get("subclass") == "pedestrian"
        if properties.get("class") in overview_classes or pedestrian:
            features.append(feature)
    filtered = {"transportation": {"features": features}}
    draw_transportation(draw, filtered, z, elements, topo=topo)


def draw_geometry_lines(
    draw, geometry: dict, color: str, width: int,
    dashed: bool = False, dash: int = 1, gap: int = 5,
) -> None:
    geometry_type = geometry.get("type")
    coordinates = geometry.get("coordinates", [])
    if geometry_type == "LineString":
        draw_line(draw, coordinates, color, width, dashed=dashed, dash=dash, gap=gap)
    elif geometry_type == "MultiLineString":
        for line in coordinates:
            draw_line(draw, line, color, width, dashed=dashed, dash=dash, gap=gap)
    elif geometry_type == "Polygon":
        for ring in coordinates:
            draw_line(draw, ring, color, width, dashed=dashed, dash=dash, gap=gap)
    elif geometry_type == "MultiPolygon":
        for polygon in coordinates:
            for ring in polygon:
                draw_line(draw, ring, color, width, dashed=dashed, dash=dash, gap=gap)


def draw_line(draw, points: list, color: str, width: int, dashed: bool = False, dash: int = 1, gap: int = 5) -> None:
    scaled = [scale_point(point) for point in points]
    if len(scaled) >= 2:
        if dashed:
            draw_dashed_line(draw, scaled, color, width, dash=dash, gap=gap)
        else:
            draw.line(scaled, fill=color, width=width, joint="curve")


def draw_dashed_line(draw, points: list[tuple[int, int]], color: str, width: int, dash: int = 1, gap: int = 5) -> None:
    for start, end in zip(points, points[1:]):
        x1, y1 = start
        x2, y2 = end
        dx = x2 - x1
        dy = y2 - y1
        length = math.hypot(dx, dy)
        if length <= 0:
            continue
        distance = 0.0
        while distance < length:
            segment_end = min(distance + dash, length)
            sx = x1 + dx * (distance / length)
            sy = y1 + dy * (distance / length)
            ex = x1 + dx * (segment_end / length)
            ey = y1 + dy * (segment_end / length)
            draw.line([(sx, sy), (ex, ey)], fill=color, width=width)
            distance += dash + gap


def draw_labels(draw, data: dict, z: int, font, include_water: bool = True, placed=None) -> list:
    placed = LabelLayout() if placed is None else placed
    if z < 4:
        return placed
    candidates = []
    for layer in ("place", "water_name") if include_water else ("place",):
        for feature in data.get(layer, {}).get("features", []):
            props = feature.get("properties", {})
            point = representative_point(feature.get("geometry", {}))
            name = label_text(props, limit=10_000)
            if point and name:
                candidates.append((layer != "place", label_priority(props, z),
                                   props.get("rank", 99), name, point, layer))
    for _, _, _, name, point, layer in sorted(candidates):
        kind = "place" if layer == "place" else "water"
        if label_seen(placed, kind, name.casefold()) or kind_count(placed, kind) >= (14 if kind == "place" else 2):
            continue
        x, y = scale_point(point)
        # Keep the full name near its true anchor, never clipped at a tile boundary.
        for dx, dy in ((0, 0), (-_text_size(font, name)[0] / 2, 0), (0, -14)):
            anchor = (round(x + dx), round(y + dy))
            b = draw.textbbox(anchor, name, font=font, stroke_width=2)
            if not label_fits(placed, b):
                continue
            draw_readable_text(draw, anchor, name, font, fill="#111111", stroke_width=2)
            reserve_label(placed, b, kind, name, anchor=(x, y))
            break
    return placed


def label_priority(properties: dict, z: int) -> int:
    label_class = properties.get("class", "")
    if z <= 6:
        return {
            "country": 0, "state": 1, "aboriginal_lands": 2,
            "city": 3, "town": 4, "village": 5,
        }.get(label_class, 6)
    return {
        "city": 0, "town": 1, "state": 2, "village": 3, "country": 4,
    }.get(label_class, 5)


def _boxes_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int], pad: int = 2) -> bool:
    return not (a[2] + pad < b[0] or a[0] - pad > b[2] or a[3] + pad < b[1] or a[1] - pad > b[3])


def _text_size(font, text: str) -> tuple[int, int]:
    try:
        b = font.getbbox(text)
        return b[2] - b[0], b[3] - b[1]
    except AttributeError:
        return len(text) * 6, 11


def _wrap_label(name: str, font, max_w: int = 84, max_lines: int | None = None) -> list[str]:
    """Greedily wrap a name into lines each no wider than max_w px, so POI labels stack
    under the marker like the OpenStreetMap style. With max_lines=None the full name is
    always shown (no truncation); with a limit the last line is ellipsized if words remain."""
    words = name.split()
    lines: list[str] = []
    i, n = 0, len(words)
    while i < n and (max_lines is None or len(lines) < max_lines):
        cur = words[i]
        i += 1
        while i < n and _text_size(font, cur + " " + words[i])[0] <= max_w:
            cur += " " + words[i]
            i += 1
        lines.append(cur)
    if i < n and lines:  # hit the line limit with words left — ellipsize the last line
        lines[-1] = lines[-1] + "…"
        while _text_size(font, lines[-1])[0] > max_w and " " in lines[-1]:
            lines[-1] = lines[-1][: lines[-1].rfind(" ")].rstrip() + "…"
    return lines


def draw_pois(draw, data: dict, z: int, font, shared_placed=None) -> None:
    if z < 13:
        return
    shared_placed = LabelLayout() if shared_placed is None else shared_placed
    # Draw the most important POIs first (lower rank = more important) so that when
    # labels collide the significant camps/landmarks keep their name and minor ones
    # fall back to a plain dot. Keeps dense areas (e.g. Black Rock City) legible.
    features = data.get("poi", {}).get("features", [])
    features = sorted(features, key=lambda f: f.get("properties", {}).get("rank", 999))
    placed: list[tuple[int, int, int, int]] = []
    labels_drawn = 0
    line_h = max(_text_size(font, "Ag")[1], 8)
    leading = 1  # extra px between wrapped lines
    for feature in features:
        geometry = feature.get("geometry", {})
        point = representative_point(geometry)
        if not point:
            continue
        # Use the full name (no 28-char cap) — POI labels wrap onto as many lines as
        # needed and are never truncated.
        name = label_text(feature.get("properties", {}), limit=10_000)
        if not name:
            continue
        x, y = scale_point(point)
        if not (0 <= x < 256 and 0 <= y < 256):
            continue
        # Always mark the location with a dot; place the label only if it fits.
        draw.ellipse([x - 2, y - 2, x + 2, y + 2], fill="#111111", outline="#ffffff")
        if labels_drawn >= 18:
            continue
        lines = _wrap_label(name, font)
        if not lines:
            continue
        block_w = max(_text_size(font, ln)[0] for ln in lines)
        block_h = line_h * len(lines) + leading * (len(lines) - 1)
        if block_w > 246 or block_h > 240:
            continue  # too wide for a tile even wrapped — dot only
        # Center the block horizontally under the dot, clamped inside the tile.
        half = block_w / 2
        cx = max(1 + half, min(float(x), 255 - half))
        # Prefer stacking below the marker; flip above if it would run off the bottom.
        top = y + 3 + 2  # below the dot (radius ~2) with a small gap
        if top + block_h > 255:
            top = y - 3 - 2 - block_h
        top = int(max(1, min(top, 255 - block_h)))
        box = (int(cx - half), top, int(cx + half), top + block_h)
        box = (box[0] - 2, box[1] - 2, box[2] + 2, box[3] + 2)
        if not label_fits(shared_placed, box) or any(_boxes_overlap(box, pb) for pb in placed):
            continue  # would collide with an already-placed label — dot only
        cur_y = top
        for ln in lines:
            lw = _text_size(font, ln)[0]
            draw_readable_text(draw, (int(cx - lw / 2), cur_y), ln, font, fill="#111111", stroke_width=2)
            cur_y += line_h + leading
        placed.append(box)
        reserve_label(shared_placed, box, "poi", name, anchor=(x, y))
        labels_drawn += 1


def _geometry_angle(geometry: dict, frac: float = 0.5) -> float:
    """Tangent angle at an actual distance along the line, kept upright for text."""
    p1 = _line_point_at(geometry, max(0.0, frac - .02))
    p2 = _line_point_at(geometry, min(1.0, frac + .02))
    if p1 is None or p2 is None:
        return 0.0
    dx, dy = p2[0] - p1[0], p2[1] - p1[1]
    angle = math.degrees(math.atan2(dy, dx)) if dx or dy else 0.0
    if angle > 90:
        angle -= 180
    elif angle < -90:
        angle += 180
    return angle


def _line_text(image, name, paths, font, placed, kind):
    """Fit actual rotated ink bounds to a straight visible stretch of the feature."""
    from PIL import Image, ImageDraw
    bbox = font.getbbox(name)
    width, height = bbox[2] - bbox[0], bbox[3] - bbox[1]
    if width > 174 or not width:
        return False
    for _, x, y, angle, _ in line_candidates(paths, width + 4, curved=True):
        sprite = Image.new("RGBA", (width + 8, height + 8))
        ImageDraw.Draw(sprite).text((4 - bbox[0], 4 - bbox[1]), name, font=font,
                                   fill="#111111", stroke_width=1, stroke_fill="white")
        sprite = sprite.rotate(-angle, expand=True, resample=Image.Resampling.BICUBIC)
        sprite = sprite.crop(sprite.getbbox())
        # A small normal offset keeps a river name associated with its watercourse.
        for offset in (0, 8, -8) if kind == "water" else (0,):
            cx = x - math.sin(math.radians(angle)) * offset
            cy = y + math.cos(math.radians(angle)) * offset
            left, top = round(cx - sprite.width / 2), round(cy - sprite.height / 2)
            box = (left, top, left + sprite.width, top + sprite.height)
            if label_fits(placed, box):
                image.paste(sprite, (left, top), sprite)
                reserve_label(placed, box, kind, name, anchor=(x, y, angle))
                return True
    return False


def _named_lines(data, layer, allowed):
    groups = {}
    for feature in data.get(layer, {}).get("features", []):
        props = feature.get("properties", {})
        if not allowed(props):
            continue
        name = label_text(props, limit=10_000)
        paths = visible_paths(feature.get("geometry", {}))
        if name and paths:
            groups.setdefault(name, []).extend(paths)
    return sorted(groups.items(), key=lambda pair: (-sum(path_length(p) for p in pair[1]), pair[0]))


def draw_street_names(image, draw, data: dict, z: int, font, placed_all=None, elements=None) -> None:
    if z < 15:
        return
    placed_all = LabelLayout() if placed_all is None else placed_all
    selected = set(MAP_ELEMENTS) if elements is None else set(elements)
    def allowed(props):
        cls = props.get("class", "")
        if cls in {"motorway", "trunk", "primary"}:
            return "highways" in selected
        if cls in {"path", "track", "footway", "cycleway", "bridleway", "steps"}:
            return props.get("subclass") == "pedestrian" and bool({"roads", "paths"} & selected)
        return cls not in {"rail", "ferry", "aerialway", "cable_car"} and "roads" in selected
    count = 0
    for name, paths in _named_lines(data, "transportation_name", allowed):
        if _line_text(image, name, paths, font, placed_all, "street"):
            count += 1
            if count >= 3:
                break


def draw_transportation_names(image, draw, data: dict, z: int, font, placed_all=None) -> None:
    if z < 15:
        return
    placed_all = LabelLayout() if placed_all is None else placed_all
    count = 0
    for name, paths in _named_lines(data, "transportation_name", lambda p:
            p.get("class") in {"path", "track", "footway", "cycleway", "bridleway", "steps"}
            and p.get("subclass") != "pedestrian"):
        if _line_text(image, name, paths, font, placed_all, "trail"):
            count += 1
            if count >= 2:
                break


def draw_waterway_names(image, draw, data: dict, z: int, font, placed_all: list) -> None:
    if z < 13:
        return
    allowed = {"river", "canal", "stream"}
    groups = _named_lines(data, "waterway", lambda p: p.get("class", "river") in allowed)
    # Main rivers take precedence over small streams regardless of source order.
    priorities = {}
    for f in data.get("waterway", {}).get("features", []):
        name = label_text(f.get("properties", {}), limit=10_000)
        priority = {"river": 0, "canal": 1}.get(f.get("properties", {}).get("class", "river"), 2)
        priorities[name] = min(priority, priorities.get(name, 9))
    count = kind_count(placed_all, "water")
    for name, paths in sorted(groups, key=lambda p: (priorities[p[0]], -sum(path_length(x) for x in p[1]), p[0])):
        if count >= 2:
            break
        if z == 13 and priorities[name] == 2 and max(map(path_length, paths)) < 100:
            continue  # Only substantial named streams need overview labels.
        if not label_seen(placed_all, "water", name.casefold()) and _line_text(image, name, paths, font, placed_all, "water"):
            count += 1


def _route_identity(props):
    ref = str(props.get("ref") or props.get("route_1_ref") or "").strip()
    # Keep one concise identity for a shared route, retaining supplied network prefixes.
    ref = ref.split(";")[0].strip()
    network = str(props.get("route_1_network") or props.get("network") or "")
    if not ref or len(ref) > 12:
        return None
    if ref.isdigit():
        parts = network.split(":")
        if network == "US:I":
            ref = "I-" + ref
        elif network == "US:US":
            ref = "US " + ref
        elif len(parts) >= 2 and parts[0] == "US" and len(parts[1]) == 2:
            ref = ("CR " if len(parts) > 2 else parts[1] + " ") + ref
    return network, ref


def draw_route_shields(image, draw, data, z, font, placed, elements=None):
    if z < 13 or (elements is not None and "highways" not in elements):
        return
    groups = {}
    for f in data.get("transportation_name", {}).get("features", []):
        props = f.get("properties", {})
        priority = {"motorway": 0, "trunk": 1, "primary": 2}.get(props.get("class"))
        identity = _route_identity(props)
        if priority is None or identity is None:
            continue
        paths = visible_paths(f.get("geometry", {}))
        group = groups.setdefault(identity, [priority, []])
        group[0] = min(priority, group[0])
        group[1].extend(paths)
    count = 0
    for identity, (priority, paths) in sorted(groups.items(), key=lambda p: (p[1][0], -sum(path_length(x) for x in p[1][1]), p[0])):
        text = identity[1]
        bbox = font.getbbox(text)
        width, height = bbox[2] - bbox[0] + 6, bbox[3] - bbox[1] + 6
        for _, x, y, _, _ in line_candidates(paths):
            if any(r["kind"] == "route" and math.dist((x, y), r["anchor"][:2]) < 95 for r in getattr(placed, "records", [])):
                continue
            left, top = round(x - width / 2), round(y - height / 2)
            box = (left, top, left + width, top + height)
            if not label_fits(placed, box):
                continue
            draw.rounded_rectangle(box, radius=2, fill="white", outline="#111111", width=1)
            draw.text((left + 3 - bbox[0], top + 3 - bbox[1]), text, font=font, fill="#111111")
            reserve_label(placed, box, "route", text, key=identity, anchor=(x, y))
            count += 1
            break
        if count >= 2:
            break


def load_label_font(z: int, small: bool = False):
    from PIL import ImageFont

    size = 10 if small else 11
    if z >= 12:
        size += 1
    if z >= 14:
        size += 1
    if small and z < 16:
        size -= 2
    for font_name in ("arial.ttf", "segoeui.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(font_name, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def draw_readable_text(draw, xy: tuple[int, int], text: str, font, fill: str, stroke_width: int) -> None:
    try:
        draw.text(xy, text, fill=fill, font=font, stroke_width=stroke_width, stroke_fill="#ffffff")
    except TypeError:
        x, y = xy
        for dx in range(-stroke_width, stroke_width + 1):
            for dy in range(-stroke_width, stroke_width + 1):
                if dx or dy:
                    draw.text((x + dx, y + dy), text, fill="#ffffff", font=font)
        draw.text(xy, text, fill=fill, font=font)


def _line_point_at(geometry: dict, frac: float) -> list[float] | None:
    """Interpolate by distance, so two-vertex streets can be labeled in the middle."""
    coordinates = geometry.get("coordinates", [])
    if geometry.get("type") == "LineString":
        lines = [coordinates]
    elif geometry.get("type") == "MultiLineString":
        lines = coordinates
    else:
        return None
    cached = geometry.get("_label_line_metrics")
    if cached is not None and cached[0] is coordinates:
        _, points, distances = cached
    else:
        measured = []
        for line in lines:
            if len(line) < 2:
                continue
            distances = [0.0]
            for first, second in zip(line, line[1:]):
                distances.append(distances[-1] + math.hypot(second[0] - first[0], second[1] - first[1]))
            measured.append((line, distances))
        if not measured:
            return None
        points, distances = max(measured, key=lambda item: item[1][-1])
        # Coordinate identity prevents a parent's cached metrics being reused for
        # an overzoomed child's transformed geometry. Semantic source data is unchanged.
        geometry["_label_line_metrics"] = (coordinates, points, distances)
    target = max(0.0, min(1.0, frac)) * distances[-1]
    index = max(1, min(len(points) - 1, bisect_left(distances, target)))
    first, second = points[index - 1], points[index]
    segment = distances[index] - distances[index - 1]
    fraction = (target - distances[index - 1]) / segment if segment else 0.0
    return [first[0] + fraction * (second[0] - first[0]),
            first[1] + fraction * (second[1] - first[1])]


def representative_point(geometry: dict) -> list[float] | None:
    geometry_type = geometry.get("type")
    coordinates = geometry.get("coordinates", [])
    if geometry_type == "Point":
        return coordinates
    if geometry_type == "LineString" and coordinates:
        return coordinates[len(coordinates) // 2]
    if geometry_type == "MultiLineString" and coordinates and coordinates[0]:
        line = coordinates[0]
        return line[len(line) // 2]
    return None


def label_text(properties: dict, limit: int = 28) -> str:
    text = properties.get("name:en") or properties.get("name_int") or properties.get("name")
    if not text:
        return ""
    text = str(text).strip()
    if len(text) <= limit:
        return text
    # Truncate on a word boundary and add an ellipsis so long names read cleanly
    # (e.g. "Black Rock City Emergency…") instead of being chopped mid-word.
    clipped = text[:limit].rstrip()
    if " " in clipped and not text[limit].isspace():
        clipped = clipped[:clipped.rfind(" ")].rstrip()
    return clipped + "…"


def scale_point(point: list[float] | tuple[float, float]) -> tuple[int, int]:
    x = int(round(float(point[0]) / VECTOR_EXTENT * 256))
    y = int(round(float(point[1]) / VECTOR_EXTENT * 256))
    return x, y


def optimize_tile(
    source: Path, destination: Path,
    mode: str, colors: int, brightness: float, contrast: float, threshold: int,
) -> None:
    if mode == "original" and brightness == 1.0 and contrast == 1.0:
        destination.parent.mkdir(parents=True, exist_ok=True)
        source.replace(destination)
        return
    from PIL import Image, ImageEnhance

    with Image.open(source) as image:
        image = image.convert("RGBA")
        background = Image.new("RGBA", image.size, (255, 255, 255, 255))
        image = Image.alpha_composite(background, image).convert("RGB")
        if brightness != 1.0:
            image = ImageEnhance.Brightness(image).enhance(brightness)
        if contrast != 1.0:
            image = ImageEnhance.Contrast(image).enhance(contrast)
        if mode == "palette":
            converted = image.quantize(colors=max(2, min(colors, 256)))
        elif mode == "grayscale":
            converted = image.convert("L")
        elif mode == "mono":
            converted = image.convert("L").point(lambda pixel: 255 if pixel >= threshold else 0, mode="1")
        else:
            converted = image
        destination.parent.mkdir(parents=True, exist_ok=True)
        converted.save(destination, format="PNG", optimize=True)
    source.unlink(missing_ok=True)


def make_zip(output_root: Path) -> Path:
    archive_base = output_root.with_suffix("")
    zip_path = Path(shutil.make_archive(str(archive_base), "zip", root_dir=output_root))
    return zip_path


def write_manifest(output_root: Path, job: dict, bbox: BBox, tiles: list[Tile]) -> None:
    style = job.get("style", DEFAULT_STYLE)
    layout = job.get("layout", "inkhud-dev")
    source = job.get("source", "openfreemap-vector")
    url_template = job.get("urlTemplate") or job.get("url_template")
    mode = job.get("mode", "grayscale")
    colors = int(job.get("colors", 256))
    brightness = float(job.get("brightness", DEFAULT_BRIGHTNESS))
    contrast = float(job.get("contrast", DEFAULT_CONTRAST))
    threshold = int(job.get("threshold", DEFAULT_THRESHOLD))
    elements_d = job.get("elements", {})
    include_elements = elements_d.get("include") if isinstance(elements_d, dict) else list(DEFAULT_INCLUDE_ELEMENTS)
    zooms = sorted({t.z for t in tiles})

    layout_path = {
        "inkhud-dev": f"/tiles/{style}",
        "style-root": f"/{style}",
        "single-map": "/map",
        "meshtastic-sd": f"/maps/{style}",
    }.get(layout, f"/tiles/{style}")

    attribution = dict(DEFAULT_ATTRIBUTION)
    if not is_topo_style(style):
        attribution.pop("terrain", None)

    manifest = {
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "layout": layout,
        "layout_path": layout_path,
        "style": style,
        "bbox": {"west": bbox.west, "south": bbox.south, "east": bbox.east, "north": bbox.north},
        "zooms": zooms,
        "tile_count": len(tiles),
        "source": source,
        "url_template": url_template,
        "mode": mode,
        "colors": colors if mode == "palette" else None,
        "brightness": brightness,
        "contrast": contrast,
        "threshold": threshold if mode == "mono" else None,
        "topography": is_topo_style(style),
        "elements": {
            "include": include_elements,
            "exclude": [e for e in MAP_ELEMENTS if e not in (include_elements or [])],
        },
        "attribution": attribution,
    }
    output_root.mkdir(parents=True, exist_ok=True)
    (output_root / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    _write_attribution_file(output_root, source, url_template, is_topo_style(style))


def _write_attribution_file(output_root: Path, source: str, url_template: str | None, topo: bool) -> None:
    terrain_section = ""
    if topo:
        terrain_section = """
Terrain data:
  (c) Mapzen terrain tiles, if using topo style.
  Terrain Tiles were accessed from https://registry.opendata.aws/terrain-tiles/.
  See source data attribution: https://github.com/tilezen/joerd/blob/master/docs/attribution.md
"""
    text = f"""E-ink Map Tiles export attribution

Map data:
  (c) OpenStreetMap contributors
  OpenStreetMap data is available under the Open Database License (ODbL) 1.0.
  https://www.openstreetmap.org/copyright
  https://opendatacommons.org/licenses/odbl/1-0/

OpenMapTiles schema/data:
  (c) OpenMapTiles, if using OpenMapTiles-derived schema or data.
  https://openmaptiles.org/
{terrain_section}
Export source:
  source: {source}
  url_template: {url_template}

Keep this file and manifest.json with the exported tiles. Additional attribution may be required by
your tile source, local renderer, or downstream use case.
"""
    (output_root / "ATTRIBUTION.txt").write_text(text, encoding="utf-8")


def inkhud_quantize(rgb_image, contrast: float, brightness: float):
    """InkHUD 3-level quantize WITHOUT Bayer dither. Returns grayscale image with values {0, 128, 255}.
    Used for tile export so firmware can downsample in grayscale then dither on-device."""
    import numpy as np
    from PIL import Image as _Image, ImageEnhance, ImageFilter

    arr_rgb = np.array(rgb_image.convert("RGB"), dtype=np.int16)
    water_mask = (arr_rgb[:, :, 2] - arr_rgb[:, :, 0]) > 25
    gray = rgb_image.convert("L")
    gray = ImageEnhance.Contrast(gray).enhance(contrast)
    gray = ImageEnhance.Brightness(gray).enhance(brightness)
    sharp = gray.filter(ImageFilter.UnsharpMask(radius=1, percent=150, threshold=2))
    arr = np.array(sharp, dtype=np.float32)
    quantized = np.where(arr <= 175, 0, np.where(arr <= 215, 128, 255)).astype(np.uint8)
    quantized[water_mask] = 0
    return _Image.fromarray(quantized, mode="L")


def inkhud_process(rgb_image, contrast: float, brightness: float, protect_land: bool = False):
    """InkHUD 1-bit pipeline. Ordered Bayer dither at a light gray level so land appears soft gray.
    Regular 4x4 pattern preserves LZ4 compression. Preview and device see the same 1-bit pixels."""
    import numpy as np
    from PIL import Image as _Image, ImageEnhance, ImageFilter

    arr_rgb = np.array(rgb_image.convert("RGB"), dtype=np.int16)
    water_mask = (arr_rgb[:, :, 2] - arr_rgb[:, :, 0]) > 25
    gray = rgb_image.convert("L")
    arr_raw = np.array(gray, dtype=np.float32)
    gray = ImageEnhance.Contrast(gray).enhance(contrast)
    gray = ImageEnhance.Brightness(gray).enhance(brightness)
    sharp = gray.filter(ImageFilter.UnsharpMask(radius=1, percent=150, threshold=2))

    # Rows reordered so the two black dots fall at y≡0 and y≡2 (mod 4).
    # The original matrix placed dots at y≡1 and y≡3, which firmware point-sampling
    # at 2x or 4x downscale always skips — land appeared solid white on device.
    bayer = np.array([
        [15,  7, 13,  5],
        [ 3, 11,  1,  9],
        [12,  4, 14,  6],
        [ 0,  8,  2, 10],
    ], dtype=np.float32) * (255.0 / 16.0)
    arr = np.array(sharp, dtype=np.float32)
    h, w = arr.shape
    pattern = np.tile(bayer, (h // 4 + 1, w // 4 + 1))[:h, :w]

    # ≤175 → solid black, 175–215 → soft Bayer dither at level 220 (~12.5% dots), >215 → solid white
    # Use raw gray to classify dither zone so land always dithers regardless of contrast setting.
    quantized = np.where(arr <= 175, 0.0, np.where(arr <= 215, 220.0, 255.0))
    if protect_land:
        quantized = np.where((arr_raw > 175) & (arr_raw <= 215), 220.0, quantized)
    dithered = np.where(quantized <= 0, 0,
               np.where(quantized >= 255, 255,
               np.where(quantized >= pattern, 255, 0))).astype(np.uint8)
    dithered[water_mask] = 0
    return _Image.fromarray(dithered, mode="L")


def download_tiles(
    job: dict,
    output_dir: Path,
    cancel_event=None,
    rate_limit: float = 1.0,
    overwrite: bool = False,
    zip_output: bool = False,
    print_fn=print,
) -> int:
    """Download and render tiles from a job dict to output_dir. Returns 0 on success, 2 on cancel."""
    bbox_d = job["bbox"]
    bbox = BBox(
        west=float(bbox_d["west"]), south=float(bbox_d["south"]),
        east=float(bbox_d["east"]), north=float(bbox_d["north"]),
    )
    zooms = [int(z) for z in job["zooms"]]
    style = job.get("style", DEFAULT_STYLE)
    source = job.get("source", "openfreemap-vector")
    layout = job.get("layout", "inkhud-dev")
    mode = job.get("mode", "grayscale")
    brightness = float(job.get("brightness", DEFAULT_BRIGHTNESS))
    contrast = float(job.get("contrast", DEFAULT_CONTRAST))
    threshold = int(job.get("threshold", DEFAULT_THRESHOLD))
    url_template = job.get("urlTemplate") or job.get("url_template") or DEFAULT_URL_TEMPLATE
    colors = int(job.get("colors", 256))
    elements_d = job.get("elements", {})
    include_elements = elements_d.get("include") if isinstance(elements_d, dict) else None
    if include_elements is None:
        include_elements = list(DEFAULT_TOPO_ELEMENTS if is_topo_style(style) else DEFAULT_INCLUDE_ELEMENTS)

    tiles = tiles_for_bbox(bbox, zooms)
    print_fn(f"Area: west={bbox.west:.6f}, south={bbox.south:.6f}, east={bbox.east:.6f}, north={bbox.north:.6f}")
    print_fn(f"Tiles: {len(tiles)} across zooms {','.join(map(str, zooms))}")

    completed = 0
    for tile in tiles:
        if cancel_event and cancel_event.is_set():
            print_fn("Export cancelled.")
            return 2
        destination = tile_output_path(output_dir, style, layout, tile)
        if destination.exists() and not overwrite:
            completed += 1
            continue
        with tempfile.NamedTemporaryFile(delete=False, suffix=".png") as temp_file:
            temp_path = Path(temp_file.name)
        if source == "openfreemap-vector":
            render_openfreemap_tile(tile, temp_path, DEFAULT_USER_AGENT, 30.0, 3, include_elements,
                                    style=style, compact_nrf=bool(job.get("compact_nrf", False)))
        else:
            if not url_template:
                raise RuntimeError("url_template is required for XYZ source")
            fetch_tile(tile_url(url_template, tile), temp_path, DEFAULT_USER_AGENT, 30.0, 3)
        optimize_tile(temp_path, destination, mode, colors, brightness, contrast, threshold)
        completed += 1
        print_fn(f"[{completed}/{len(tiles)}] {destination}")
        if rate_limit and completed < len(tiles):
            time.sleep(rate_limit)

    write_manifest(output_dir, job, bbox, tiles)
    print_fn(f"Wrote manifest: {output_dir / 'manifest.json'}")
    if zip_output:
        zip_path = make_zip(output_dir)
        print_fn(f"Wrote ZIP: {zip_path}")
    return 0
