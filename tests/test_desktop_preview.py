from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from types import SimpleNamespace
import queue
import threading

import pytest
from PIL import Image, ImageDraw

from eink_map_tiles.desktop_app import DesktopApp, PREVIEW_CACHE_TILES, PREVIEW_PAD_PX


@pytest.fixture
def app():
    # Exercise the real preview pipeline without a display server or live network.
    instance = DesktopApp.__new__(DesktopApp)
    instance.preview_tile_cache = OrderedDict()
    instance.preview_processed_cache = OrderedDict()
    instance.preview_cache_lock = threading.Lock()
    instance.preview_executor = ThreadPoolExecutor(max_workers=12)
    instance.preview_prefetch_cancel = threading.Event()
    instance.preview_prefetch_after_id = None
    yield instance
    instance.preview_executor.shutdown(wait=True, cancel_futures=True)


@pytest.fixture
def job():
    return {
        "source": "openfreemap-vector", "urlTemplate": "https://example.test/{z}/{x}/{y}",
        "style": "osm-eink", "elements": {"include": ["roads", "water"]},
        "mode": "inkhud", "brightness": .96, "contrast": .96, "threshold": 120,
        "colors": 256, "canvas_width": 320, "canvas_height": 260,
        "preview_zoom": 12, "preview_lon": -122.4194, "preview_lat": 37.7749,
    }


def detailed_tile(tile, job):
    image = Image.new("RGB", (256, 256), (200, 200, 200))
    draw = ImageDraw.Draw(image)
    draw.line((tile.x % 53, 0, tile.x % 53, 255), fill="black", width=1)
    draw.line((0, tile.y % 59, 255, tile.y % 59), fill="black", width=1)
    return image


def test_cached_pan_and_zoom_keep_exact_processed_pixels(app, job):
    calls = []

    def render(tile, settings):
        calls.append(tile)
        return detailed_tile(tile, settings)

    app.render_preview_vector_tile = render
    original = app.make_preview_image(job)
    assert len(calls) > 0
    calls.clear()
    assert app.make_preview_image(job).tobytes() == original.tobytes()
    assert app.cached_preview_image(job).tobytes() == original.tobytes()
    assert calls == []

    # Every visible pixel comes from the requested zoom's original conversion.
    tile, x, y = next(item for item in app.preview_tiles(job)
                      if PREVIEW_PAD_PX <= item[1] < PREVIEW_PAD_PX + 200
                      and PREVIEW_PAD_PX <= item[2] < PREVIEW_PAD_PX + 100)
    exact = app.convert_preview_tile(detailed_tile(tile, job), job).convert("RGB")
    assert original.crop((x, y, x + 80, y + 80)).tobytes() == exact.crop((0, 0, 80, 80)).tobytes()

    adjacent = dict(job, preview_zoom=13, preview_pad=0)
    app.make_preview_image(adjacent)
    calls.clear()
    assert app.cached_preview_image(dict(job, preview_zoom=13)) is not None
    assert calls == []
    assert app.cached_preview_image(dict(job, preview_zoom=14)) is None


@pytest.mark.parametrize("field,value", [
    ("preview_zoom", 13), ("source", "xyz"), ("urlTemplate", "https://other.test/{z}"),
    ("style", "osm-eink-topo"), ("mode", "grayscale"), ("brightness", .8),
    ("contrast", 1.1), ("threshold", 170), ("colors", 16),
    ("elements", {"include": ["roads", "water", "land"]}),
])
def test_changed_settings_do_not_reuse_stale_pixels(app, job, field, value):
    app.render_preview_vector_tile = detailed_tile
    app.make_preview_image(job)
    changed = dict(job, **{field: value})
    assert app.cached_preview_image(changed) is None


def test_worker_uses_camera_snapshot(app, job):
    app.render_preview_vector_tile = detailed_tile
    app.map_zoom, app.map_center_lon, app.map_center_lat = 3, 0, 0
    app.make_preview_image(job)
    assert {key[2] for key in app.preview_processed_cache} == {12}


def test_cancelled_network_work_does_not_block_newest_view(app, job):
    blocked = threading.Event()
    release = threading.Event()
    cancel = threading.Event()
    results = []

    def render(tile, settings):
        if settings["preview_zoom"] == 12:
            blocked.set()
            assert release.wait(5)
        return detailed_tile(tile, settings)

    app.render_preview_vector_tile = render
    worker = threading.Thread(target=lambda: results.append(app.make_preview_image(job, cancel)))
    worker.start()
    try:
        assert blocked.wait(2)
        cancel.set()
        worker.join(1)
        assert not worker.is_alive()
        assert results == [None]
        # Old requests are still blocked, but the new view has available workers.
        assert app.make_preview_image(dict(job, preview_zoom=13)) is not None
    finally:
        release.set()
        worker.join(2)


def test_publish_only_complete_full_quality_viewport_before_margin(app, job):
    release_margin = threading.Event()
    viewport_ready = threading.Event()
    ready_images = []
    positions = {(tile.z, tile.x, tile.y): (x, y) for tile, x, y in app.preview_tiles(job)}

    def render(tile, settings):
        x, y = positions[(tile.z, tile.x, tile.y)]
        if not app.preview_tile_visible(x, y, job):
            assert release_margin.wait(5)
        return detailed_tile(tile, settings)

    def progress(image):
        ready_images.append(image)
        viewport_ready.set()

    app.render_preview_vector_tile = render
    worker = threading.Thread(target=lambda: app.make_preview_image(job, progress=progress))
    worker.start()
    try:
        assert viewport_ready.wait(2)
        assert worker.is_alive()  # Offscreen margin is still loading.
        for tile, x, y in app.preview_tiles(job):
            if app.preview_tile_visible(x, y, job):
                assert app._preview_cache_get(app.preview_processed_cache, app.preview_tile_key(tile, job)) is not None
        assert len(ready_images) == 1
    finally:
        release_margin.set()
        worker.join(2)


def test_preview_caches_are_bounded_and_keep_recent_tiles(app):
    cache = app.preview_processed_cache
    for number in range(PREVIEW_CACHE_TILES):
        app._preview_cache_put(cache, (number,), number)
    assert app._preview_cache_get(cache, (0,)) == 0
    app._preview_cache_put(cache, (PREVIEW_CACHE_TILES,), 999)
    assert len(cache) == PREVIEW_CACHE_TILES
    assert (0,) in cache and (1,) not in cache


def test_stale_frames_and_completion_cannot_replace_current_view(app, job):
    app.preview_render_id = 2
    app.preview_results = queue.SimpleQueue()
    displayed, prefetched = [], []
    app.preview_button = SimpleNamespace(configure=lambda **kwargs: None)
    app.after = lambda *args: None
    app.show_preview_image = lambda image, render_id, settings: displayed.append(image)
    app.schedule_preview_prefetch = lambda settings, render_id: prefetched.append(render_id)
    for kind, render_id, image in [("image", 2, "current"), ("image", 1, "stale"),
                                   ("error", 1, None), ("done", 1, None), ("done", 2, None)]:
        app.preview_results.put((kind, render_id, image, deepcopy(job)))
    app.poll_preview_results()
    assert displayed == ["current"]
    assert prefetched == [2]


@pytest.mark.parametrize("zoom,expected", [(12, [13, 11, 14, 10]), (2, [3, 4]), (16, [15, 14])])
def test_idle_prefetch_prepares_two_full_quality_zooms_each_direction(app, job, zoom, expected):
    job = dict(job, preview_zoom=zoom)
    app.render_preview_vector_tile = detailed_tile
    app.preview_render_id = 7
    app.max_preview_zoom_for_style = lambda style: 16
    callbacks = []
    app.after = lambda delay, callback: callbacks.append(callback) or "prefetch-timer"
    app.after_cancel = lambda timer: None
    completed = threading.Event()
    rendered_zooms = []
    render = app.make_preview_image

    def track(settings, cancel):
        result = render(settings, cancel)
        rendered_zooms.append(settings["preview_zoom"])
        if len(rendered_zooms) == len(expected):
            completed.set()
        return result

    app.make_preview_image = track
    app.schedule_preview_prefetch(job, 7)
    callbacks.pop()()
    assert completed.wait(2)
    assert rendered_zooms == expected
    for nearby_zoom in expected:
        assert app.cached_preview_image(dict(job, preview_zoom=nearby_zoom)) is not None

    app.preview_render_id = 8
    previous_keys = list(app.preview_processed_cache)
    app.schedule_preview_prefetch(dict(job, preview_zoom=7), 7)
    callbacks.pop()()  # An obsolete timer must not start speculative rendering.
    assert list(app.preview_processed_cache) == previous_keys
