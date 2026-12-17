"""Published Meshtastic releases that consume our InkHUD map headers."""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

RELEASES_URL = "https://api.github.com/repos/meshtastic/firmware/releases"
MAP_DIR = "src/graphics/niche/InkHUD/Applets/Bases/Map/"
TAG_PATTERN = re.compile(r"^v(\d+)\.(\d+)\.(\d+)(?:\.[0-9a-f]+)?$")
HEADER_FIELDS = ("map_tile_layout", "map_tile_kinds", "map_tile_offsets", "map_tile_data")


def release_candidate(release):
    tag = release.get("tag_name") or ""
    match = TAG_PATTERN.fullmatch(tag)
    return bool(match and tuple(map(int, match.groups())) >= (2, 8, 0)
                and not release.get("draft") and release.get("published_at")
                and not re.search(r"\b(revoked|withdrawn)\b", release.get("name") or "", re.I))


def release_label(release):
    name = release.get("name") or ""
    channel = next((c for c in ("Alpha", "Beta") if re.search(rf"\b{c}\b", name, re.I)),
                   "Pre-release" if release.get("prerelease") else "Release")
    return f"{release['tag_name']} ({channel})"


def map_support(header, source):
    decoder = "lz4" in source.lower() or ("MapTileUtils::decompress" in source and "int decompress(" in source)
    return all(field in header and field in source for field in HEADER_FIELDS) and decoder


def _read_url(url):
    request = urllib.request.Request(url, headers={"User-Agent": "InkHUDBuilder (E-ink-Map-Tiles)"})
    with urllib.request.urlopen(request, timeout=15) as response:
        return response.read().decode("utf-8")


def _release_supports_maps(release, read_url):
    base = "https://raw.githubusercontent.com/meshtastic/firmware/" + urllib.parse.quote(release["tag_name"], safe="") + "/" + MAP_DIR
    try:
        header = read_url(base + "MapTile.h")
        source = read_url(base + "MapApplet.cpp")
        if map_support(header, source):
            return True  # 2.8.1 keeps the decoder in MapApplet.cpp.
        source += read_url(base + "MapTileUtils.cpp")
        return map_support(header, source)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise


def fetch_map_releases(read_url=_read_url):
    candidates = []
    page = 1
    while True:
        releases = json.loads(read_url(f"{RELEASES_URL}?per_page=100&page={page}"))
        if not isinstance(releases, list):
            raise ValueError("Unexpected GitHub release response")
        candidates.extend(r for r in releases if release_candidate(r))
        # Offline maps first appeared in 2.8; older releases cannot qualify.
        older = any((m := TAG_PATTERN.fullmatch(r.get("tag_name", "")))
                    and tuple(map(int, m.groups())) < (2, 8, 0) for r in releases)
        if older or len(releases) < 100:
            break
        page += 1
    with ThreadPoolExecutor(max_workers=4) as executor:
        supported = list(executor.map(lambda r: _release_supports_maps(r, read_url), candidates))
    result = [r for r, supported in zip(candidates, supported) if supported]
    return sorted(result, key=lambda r: r["published_at"], reverse=True)


def load_cached_releases(path):
    try:
        releases = json.loads(Path(path).read_text(encoding="utf-8"))
        return [r for r in releases if isinstance(r, dict) and release_candidate(r)] if isinstance(releases, list) else []
    except (OSError, ValueError, TypeError):
        return []


def save_cached_releases(path, releases):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    # Keep only display/identity metadata, not large release notes or asset lists.
    fields = ("tag_name", "name", "published_at", "prerelease", "draft")
    temporary.write_text(json.dumps([{k: r.get(k) for k in fields} for r in releases]), encoding="utf-8")
    temporary.replace(path)


def checkout_supports_maps(root):
    directory = Path(root) / MAP_DIR
    try:
        header = (directory / "MapTile.h").read_text(encoding="utf-8")
        source = (directory / "MapApplet.cpp").read_text(encoding="utf-8")
        utils = directory / "MapTileUtils.cpp"
        if utils.exists():
            source += utils.read_text(encoding="utf-8")
        return map_support(header, source)
    except OSError:
        return False


def checkout_supports_target(root, environment):
    declaration = re.compile(r"^\s*\[env:" + re.escape(environment) + r"\]\s*$", re.M)
    root = Path(root)
    files = [root / "platformio.ini", *(root / "variants").rglob("*.ini")]
    return any(declaration.search(p.read_text(encoding="utf-8")) for p in files if p.is_file())
