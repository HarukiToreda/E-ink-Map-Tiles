"""Discover buildable InkHUD devices from a firmware ref's PlatformIO configuration."""
from __future__ import annotations

import configparser
import fnmatch
import hashlib
import json
import re
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from firmware_releases import _read_url

SUPPORTED_CHIPS = {"esp32s3", "nrf52840"}
ENV_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")


def discover_targets(files):
    """Resolve PlatformIO inheritance; an InkHUD-looking name alone is insufficient."""
    parser = configparser.ConfigParser(interpolation=None, strict=False,
                                       inline_comment_prefixes=(";", "#"))
    parser.read_string(files.get("platformio.ini", ""))
    patterns = parser.get("platformio", "extra_configs", fallback="").split()
    loaded = ["platformio.ini"] + sorted(path for path in files if path != "platformio.ini"
               and any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns))
    locations = {}
    for path in loaded:
        text = files[path]
        parser.read_string(text, source=path)
        for section in re.findall(r"^\s*\[([^\]]+)\]", text, re.M):
            locations[section] = path

    def parents(section):
        return re.findall(r"[^,\s]+", parser.get(section, "extends", fallback=""))

    def ancestry(section, seen=None):
        seen = set() if seen is None else seen
        if section in seen or not parser.has_section(section):
            return []
        seen.add(section)
        return [section] + [p for parent in parents(section) for p in ancestry(parent, seen)]

    def value(section, key, seen=None):
        seen = set() if seen is None else seen
        if section in seen or not parser.has_section(section):
            return ""
        seen.add(section)
        raw = parser.get(section, key, fallback="")
        if not raw:
            raw = next((v for parent in parents(section) if (v := value(parent, key, seen.copy()))), "")
        def resolve(match):
            ref = match.group(1)
            if "." not in ref:
                return ""
            target, option = ref.rsplit(".", 1)
            return value(target, option, seen.copy())
        return re.sub(r"\$\{([^}]+)\}", resolve, raw)

    targets = []
    for section in parser.sections():
        if not section.startswith("env:"):
            continue
        env = section[4:]
        if not ENV_NAME.fullmatch(env):
            continue
        lineage = ancestry(section)
        flags = value(section, "build_flags")
        if "inkhud" not in lineage and not re.search(r"-D\s*MESHTASTIC_INCLUDE_INKHUD(?:[\s=]|$)", flags):
            continue
        board = value(section, "board")
        base = "env:" + re.sub(r"[-_]inkhud$", "", env, flags=re.I)
        metadata = base if parser.has_section(base) else "env:" + board
        architecture = value(section, "custom_meshtastic_architecture") or value(metadata, "custom_meshtastic_architecture")
        clues = " ".join([architecture, locations.get(section, ""), *lineage]).lower().replace("-", "").replace("_", "")
        chip = next((chip for chip in sorted(SUPPORTED_CHIPS) if chip in clues), None)
        if not chip:
            continue  # A new CPU architecture needs a matching flash implementation.
        name = value(section, "custom_meshtastic_display_name") or value(metadata, "custom_meshtastic_display_name")
        name = " ".join((name or board or env).split())
        targets.append({"env": env, "label": name, "chip": chip})
    return sorted(targets, key=lambda t: (t["chip"], t["label"].casefold(), t["env"]))


def _catalog_path(cache_dir, ref):
    return Path(cache_dir) / (hashlib.sha256(ref.encode()).hexdigest() + ".json")


def load_cached_targets(cache_dir, ref):
    try:
        data = json.loads(_catalog_path(cache_dir, ref).read_text(encoding="utf-8"))
        return [t for t in data if isinstance(t, dict) and isinstance(t.get("env"), str)
                and ENV_NAME.fullmatch(t["env"]) and t.get("chip") in SUPPORTED_CHIPS
                and isinstance(t.get("label"), str)] if isinstance(data, list) else []
    except (OSError, ValueError, TypeError):
        return []


def fetch_targets(ref, cache_dir, read_url=_read_url):
    encoded = urllib.parse.quote(ref, safe="")
    tree = json.loads(read_url(f"https://api.github.com/repos/meshtastic/firmware/git/trees/{encoded}?recursive=1"))
    if tree.get("truncated") or not isinstance(tree.get("tree"), list):
        raise ValueError("Incomplete firmware file listing; device discovery was not updated")
    entries = [entry for entry in tree["tree"] if entry.get("type") == "blob" and entry["path"].endswith(".ini")]
    blobs = Path(cache_dir) / "config-blobs"
    blobs.mkdir(parents=True, exist_ok=True)

    def read(entry):
        sha = entry["sha"]
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError("Invalid firmware configuration identity")
        cached = blobs / sha
        def valid(text):
            data = text.encode("utf-8")
            return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest() == sha
        try:
            text = cached.read_bytes().decode("utf-8")
            if valid(text):
                return entry["path"], text
        except (OSError, UnicodeError):
            pass
        path = urllib.parse.quote(entry["path"], safe="/")
        text = read_url(f"https://raw.githubusercontent.com/meshtastic/firmware/{encoded}/{path}")
        if not valid(text):
            raise ValueError("Firmware changed during device discovery; refresh again")
        cached.write_bytes(text.encode("utf-8"))
        return entry["path"], text

    with ThreadPoolExecutor(max_workers=8) as executor:
        files = dict(executor.map(read, entries))
    if "platformio.ini" not in files:
        raise ValueError("Firmware configuration is missing")
    targets = discover_targets(files)
    catalog = _catalog_path(cache_dir, ref)
    temporary = catalog.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(targets), encoding="utf-8")
        temporary.replace(catalog)
    finally:
        temporary.unlink(missing_ok=True)
    return targets
