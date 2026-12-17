import json
import sys
import urllib.error
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import firmware_releases as releases
import build_inkhud_gui as gui


FIELDS = " ".join(releases.HEADER_FIELDS)


def release(tag="v2.8.1.8e6a88d", **kwargs):
    return {"tag_name": tag, "name": "Firmware Alpha", "published_at": "2026-10-01T17:19:05Z",
            "draft": False, "prerelease": True, **kwargs}


def test_releases_exclude_old_revoked_and_unpublished_versions():
    for r in [release("v2.7.26.54e0d8d"), release(name="Firmware Alpha (Revoked)"),
              release(draft=True), release(published_at=None), release("develop"),
              release("--upload-pack=bad")]:
        assert not releases.release_candidate(r)
    assert releases.release_candidate(release())
    assert releases.release_label(release()) == "v2.8.1.8e6a88d (Alpha)"


def test_catalog_checks_legacy_and_split_decoders_without_cloning():
    old = release()
    new = release("v2.8.3.65961e2", published_at="2026-11-30T00:54:48Z")
    no_maps = release("v2.8.2.d5f1619")
    requested = []
    def read(url):
        requested.append(url)
        if "api.github.com" in url:
            return json.dumps([old, new, no_maps, release(name="Revoked")])
        if no_maps["tag_name"] in url:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        if url.endswith("MapTile.h"):
            return FIELDS
        if old["tag_name"] in url:
            return FIELDS + " lz4_decompress"
        if url.endswith("MapTileUtils.cpp"):
            return 'int decompress(const uint8_t *source) {}'
        return FIELDS + ' MapTileUtils::decompress(source);'
    result = releases.fetch_map_releases(read)
    assert [r["tag_name"] for r in result] == [new["tag_name"], old["tag_name"]]
    assert any(url.endswith("MapTileUtils.cpp") for url in requested)


def test_network_error_is_not_reported_as_no_compatible_releases():
    def read(url):
        if "api.github.com" in url:
            return json.dumps([release()])
        raise urllib.error.HTTPError(url, 403, "Rate limit", {}, None)
    import pytest
    with pytest.raises(urllib.error.HTTPError):
        releases.fetch_map_releases(read)


def test_cache_and_checkout_compatibility(tmp_path):
    cache = tmp_path / "cache.json"
    assert releases.load_cached_releases(cache) == []
    releases.save_cached_releases(cache, [release()])
    assert releases.load_cached_releases(cache)[0]["tag_name"] == release()["tag_name"]
    cache.write_text("broken")
    assert releases.load_cached_releases(cache) == []
    directory = tmp_path / releases.MAP_DIR
    directory.mkdir(parents=True)
    (directory / "MapTile.h").write_text(FIELDS)
    (directory / "MapApplet.cpp").write_text(FIELDS + " lz4_decompress")
    assert releases.checkout_supports_maps(tmp_path)
    (directory / "MapApplet.cpp").write_text("no offline maps")
    assert not releases.checkout_supports_maps(tmp_path)
    variants = tmp_path / "variants" / "target"
    variants.mkdir(parents=True)
    (variants / "platformio.ini").write_text("[env:t-echo-inkhud]\n[env:t-echo]")
    assert releases.checkout_supports_target(tmp_path, "t-echo-inkhud")
    assert not releases.checkout_supports_target(tmp_path, "t-echo-plus-inkhud")


def test_sync_fetches_exact_tag_and_propagates_submodule_failure(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(gui, "FIRMWARE_DIR", tmp_path)
    monkeypatch.setattr(gui, "git_available", lambda: True)
    monkeypatch.setattr(gui, "_force_rmtree", lambda path: None)
    calls = []
    def git(args, cwd):
        calls.append(args)
        return 1 if args[0] in {"submodule", "clone"} else 0
    app = SimpleNamespace(_run_git=git, _emit=lambda *args: None, after=lambda *args: None)
    assert not gui.BuilderApp._sync_firmware(app, "v2.8.1.8e6a88d")
    assert calls[0] == ["fetch", "--depth=1", "origin", "refs/tags/v2.8.1.8e6a88d"]
    assert calls[1] == ["reset", "--hard", "FETCH_HEAD"]


def test_unsupported_device_stops_before_copying_header_or_building(monkeypatch, tmp_path):
    monkeypatch.setattr(gui, "FIRMWARE_DIR", tmp_path)
    monkeypatch.setattr(gui, "checkout_supports_maps", lambda root: True)
    monkeypatch.setattr(gui, "checkout_supports_target", lambda root, env: False)
    calls = []
    app = SimpleNamespace(_sync_firmware=lambda ref: True, _emit=lambda *args: calls.append(args),
                          after=lambda *args: calls.append(args), _build_done=lambda ok: None,
                          _cancel_flag=SimpleNamespace(is_set=lambda: False))
    gui.BuilderApp._run_build(app, tmp_path / "nonexistent.h", {"env": "new-device", "label": "New device"},
                              None, tmp_path, tmp_path, "v2.8.1.8e6a88d")
    assert any("not available" in str(call) for call in calls)
