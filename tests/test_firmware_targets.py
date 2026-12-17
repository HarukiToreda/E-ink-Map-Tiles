import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import firmware_targets as discovery
import build_inkhud_gui as gui


def configs():
    return {
        "platformio.ini": "[platformio]\nextra_configs = variants/*/platformio.ini\n[inkhud]\nbuild_flags = -D MESHTASTIC_INCLUDE_INKHUD\n",
        "variants/esp32s3/platformio.ini": """[env:new-device]
custom_meshtastic_display_name = Newly added device
custom_meshtastic_architecture = esp32-s3
board = new-board
[env:new-device-inkhud]
extends = env:new-device, inkhud
build_flags = ${inkhud.build_flags}
[env:fake-inkhud]
board = ordinary-board
""",
        "variants/nrf52840/platformio.ini": """[walking]
extends = inkhud
[env:new-walker]
extends = walking
board = new-walker-board
""",
        "unused.ini": "[env:not-loaded-inkhud]\nextends = inkhud\ncustom_meshtastic_architecture = esp32-s3",
    }


def test_new_devices_are_discovered_without_static_names_and_follow_config_inheritance():
    targets = discovery.discover_targets(configs())
    assert {t["env"] for t in targets} == {"new-device-inkhud", "new-walker"}
    assert next(t for t in targets if t["chip"] == "esp32s3")["label"] == "Newly added device"
    assert next(t for t in targets if t["chip"] == "nrf52840")["label"] == "new-walker-board"


def test_cyclic_inheritance_and_unknown_architecture_are_not_listed():
    files = configs()
    files["platformio.ini"] += "\n[cycle]\nextends = cycle\n[env:loop]\nextends = cycle\n[env:future-cpu]\nextends = inkhud\ncustom_meshtastic_architecture = unknown\n"
    assert len(discovery.discover_targets(files)) == 2


def test_inherited_or_interpolated_flags_can_enable_inkhud_without_matching_name():
    files = {"platformio.ini": """[platformio]
[flags]
build_flags = -DMESHTASTIC_INCLUDE_INKHUD=1
[env:custom-target]
custom_meshtastic_architecture = nrf52840
build_flags = ${flags.build_flags}
custom_meshtastic_display_name = Custom walkie
"""}
    assert discovery.discover_targets(files) == [{"env": "custom-target", "label": "Custom walkie", "chip": "nrf52840"}]


def git_blob(text):
    data = text.encode()
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def test_ref_specific_catalogs_share_unchanged_configuration_downloads(tmp_path):
    files = configs()
    calls = []
    tree = {"tree": [{"type": "blob", "path": path, "sha": git_blob(text)} for path, text in files.items()]}
    def read(url):
        calls.append(url)
        if "api.github.com" in url:
            return json.dumps(tree)
        return next(files[path] for path in sorted(files, key=len, reverse=True) if url.endswith('/' + path))
    first = discovery.fetch_targets("v2.8.1.8e6a88d", tmp_path, read)
    assert len(first) == 2
    raw_count = sum("raw.githubusercontent" in call for call in calls)
    discovery.fetch_targets("develop", tmp_path, read)
    assert sum("raw.githubusercontent" in call for call in calls) == raw_count
    assert discovery.load_cached_targets(tmp_path, "develop") == first
    assert discovery.load_cached_targets(tmp_path, "master") == []


def test_inconsistent_tree_or_branch_movement_preserves_previous_catalog(tmp_path):
    path = discovery._catalog_path(tmp_path, "develop")
    original = [{"env": "old", "label": "Old", "chip": "esp32s3"}]
    path.write_text(json.dumps(original))
    def read(url):
        return json.dumps({"tree": [{"type": "blob", "path": "platformio.ini", "sha": git_blob("old data")}]}) if "api.github.com" in url else "different data"
    with pytest.raises(ValueError, match="changed"):
        discovery.fetch_targets("develop", tmp_path, read)
    assert discovery.load_cached_targets(tmp_path, "develop") == original
    with pytest.raises(ValueError, match="Incomplete"):
        discovery.fetch_targets("develop", tmp_path, lambda url: '{"tree":[],"truncated":true}')


def test_stale_device_response_cannot_overwrite_new_version_selection():
    app = SimpleNamespace(_target_request_id=2)
    # No other UI members exist: touching them would mean stale state was applied.
    gui.BuilderApp._targets_ready(app, 1, "older-version", [])


def test_device_selection_is_preserved_only_if_environment_exists_in_new_catalog():
    class Variable:
        def set(self, value):
            self.value = value
    app = SimpleNamespace(_device_var=Variable(), _device_combo=SimpleNamespace(configure=lambda **kw: None))
    targets = discovery.discover_targets(configs())
    gui.BuilderApp._set_targets(app, targets, "new-device-inkhud")
    assert app._selected_target["env"] == "new-device-inkhud"
    gui.BuilderApp._set_targets(app, targets, "removed-device")
    assert app._selected_target is None and app._device_var.value == ""
