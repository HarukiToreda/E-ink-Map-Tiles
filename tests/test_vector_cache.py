from concurrent.futures import ThreadPoolExecutor
import threading

import pytest
from eink_map_tiles import core


def test_concurrent_tiles_share_one_download_and_decode(monkeypatch):
    from mapbox_vector_tile import encode
    raw = encode({"name": "place", "features": [{"properties": {"name": "Test"},
                  "geometry": {"type": "Point", "coordinates": [100, 100]}}]})
    calls, entered, release = [], threading.Event(), threading.Event()
    tile = core.Tile(4, 2, 3)
    core._VECTOR_DATA_CACHE.clear()

    def fetch(*args):
        calls.append(args[0])
        entered.set()
        assert release.wait(2)
        return raw

    monkeypatch.setattr(core, "fetch_bytes", fetch)
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(core._cached_vector_data, tile, "test", 1, 1, False) for _ in range(4)]
        assert entered.wait(1)
        release.set()
        values = [future.result() for future in futures]
    assert len(calls) == 1
    assert all(value is values[0] for value in values)
    assert not core._VECTOR_DATA_INFLIGHT
    core._VECTOR_DATA_CACHE.clear()


def test_overzoom_siblings_share_the_same_parent(monkeypatch):
    calls = []
    core._VECTOR_DATA_CACHE.clear()
    monkeypatch.setattr(core, "fetch_bytes", lambda *args: calls.append(args[0]) or b"")
    for x in range(4):
        for y in range(4):
            assert core._cached_vector_data(core.Tile(16, 1200 + x, 1600 + y), "test", 1, 1, True) == {}
    assert len(calls) == 1  # Sixteen tiles use one unchanged source parent.
    core._VECTOR_DATA_CACHE.clear()


def test_failed_shared_fetch_can_be_retried(monkeypatch):
    core._VECTOR_DATA_CACHE.clear()
    calls = []

    def fetch(*args):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("Offline")
        return b""

    monkeypatch.setattr(core, "fetch_bytes", fetch)
    tile = core.Tile(4, 3, 2)
    with pytest.raises(RuntimeError, match="Offline"):
        core._cached_vector_data(tile, "test", 1, 1, False)
    assert core._cached_vector_data(tile, "test", 1, 1, False) == {}
    assert len(calls) == 2 and not core._VECTOR_DATA_INFLIGHT
    core._VECTOR_DATA_CACHE.clear()
