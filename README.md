# E-ink Map Tiles

[Version 2.3.0](https://github.com/HarukiToreda/E-ink-Map-Tiles/releases/download/v2.3.0/EinkMapTiles-windows.exe) | [Electron desktop downloads](https://github.com/HarukiToreda/E-ink-Map-Tiles/releases/tag/v2.3.0)

Local-only desktop app for generating e-paper-friendly offline map tiles for InkHUD in the Meshtastic firmware repo. Runs on Windows (pre-built `.exe`) and Linux/macOS (from source).

> **Also in this repo:** [InkHUD Firmware Builder](README-firmware-builder.md) — standalone Windows tool for building and flashing Meshtastic InkHUD firmware. Use both together: generate `MapTile.h` here, then flash it with the builder.

Exports normal XYZ tile folders with attribution and a manifest, InkHUD firmware headers (`MapTile.h`) with LZ4-compressed column-major tiles ready for ESP32-S3 and nRF52840 targets, and `MapTile.bin` for devices that read map tiles from an SD card instead of flash.

## Browser Web UI

The repository also includes an independent browser-native application. It runs alongside the existing Python/Tk desktop application and does not require a Python backend.

```bash
./scripts/eink-map-tiles.sh --ui=web
```

On Windows:

```powershell
.\scripts\eink-map-tiles.ps1 --ui=web
```

Node.js 22 or newer is required. The launcher installs locked dependencies with `npm ci` when needed, builds the Web UI, and starts it locally on `127.0.0.1:8765`. Use `--no-open` on a headless machine or `--port PORT` to choose another port.

The Web UI produces these files:

- `MUI-Tiles.zip` for MUI XYZ tiles under `maps/liberty/` or `maps/liberty-topo/`.
- `liberty.pmtiles` or `liberty-topo.pmtiles` for MUI PMTiles storage.
- `MapTile.h` for compiling InkHUD tiles into firmware.
- `MapTile.bin` for InkHUD SD-card storage.
- `eink-map-session.json` for moving a browser project between computers.

The browser architecture and development workflow are documented in the [developer handbook](docs/README.md).

## What It Does

- Pan and zoom an interactive map preview with cursor-anchored scroll wheel zoom.
- Export the visible map area as e-paper-ready PNG tiles rendered locally from OpenFreeMap vector data.
- Export InkHUD firmware headers (`MapTile.h`) with LZ4-compressed tiles for direct inclusion in Meshtastic firmware.
- Export the same tile data as `MapTile.bin` for devices that load map tiles from an SD card at runtime instead of compiling them into flash.
- Configurable InkHUD grid sizes (1×1, 2×2, 3×3, 4×4, 5×5, 6×6, 8×8) to fit flash budgets on nRF52840 and ESP32-S3 — set globally or per zoom level so coarser zooms can cover the same footprint as finer ones.
- InkHUD2 mode for sparse per-tile selection across multiple zoom levels.
- Coverage overlay showing the exact tile footprint per zoom level before export.
- Flash usage bars showing how much of the available firmware flash the tiles will consume on ESP32-S3 and nRF52840.
- Custom map markers — place icons on the map that get baked into exported tiles. No firmware changes required.
- GeoJSON overlays — import points/lines/polygons from a `.geojson` file, with per-layer zoom ranges and labels, baked into exported tiles the same way as markers.
- Session save/load — save and restore the full tool state (map position, settings, markers, GeoJSON layers, tile selection) to a JSON file.
- Map element toggles: land, water, roads, highways, paths, buildings, boundaries, labels, POI, transit.
- A first-run InkHUD tutorial highlights location search, zooms, grids, Custom, device storage, nRF Compact, map elements, markers, and firmware/SD exports. It leaves the app usable while you follow along; use **See tutorial again** at the bottom of the controls to replay it. Dismissing or finishing it is remembered on this computer, separately from saved map sessions.
- Desktop vector maps show sparse route numbers and river names from zoom 13, with river text following suitable bends and shared label collision checks. Water and Highways toggles also hide their labels.
- Grayscale, mono, palette, and original output modes.
- Regular map overzoom and a topo style with hillshade and contour lines.

The workflow is fully local and does not require a separate tile server.

## Running on Linux / macOS

No pre-built binary is provided for Linux or macOS. Run from source:

```bash
# Install dependencies (Python 3.10+ required)
pip install -r requirements.txt

# Also install tkinter if not present (Linux)
# Debian/Ubuntu: sudo apt install python3-tk
# Arch:          sudo pacman -S tk
# Fedora:        sudo dnf install python3-tkinter

./run.sh
# or: python3 launch.py
```

To build your own binary on Linux:

```bash
pip install pyinstaller
pyinstaller EinkMapTiles-linux.spec
# Output: dist/EinkMapTiles
```

**Notes:**
- The Windows-style dark title bar is skipped on Linux/macOS — the system theme applies instead.
- Label font falls back to DejaVu Sans if Arial is not installed.

## Basic Flow

1. Run `EinkMapTiles.exe` (Windows) or `./run.sh` (Linux/macOS).
2. Pan and zoom the map preview to your area of interest.
3. Check the attribution checkbox in **Map Source**.
4. In **Export Settings**, choose zoom range, mode, style, and grid size.
5. Click **Export Tiles** for a normal PNG tile bundle — a folder picker will open to choose where to save.
6. In InkHUD/InkHUD2 mode, click **⬡ Export for InkHUD** to generate a firmware header, or **⬡ Export for InkHUD (SD Card)** to generate a `MapTile.bin` for a device's SD card.

Tile count and flash estimates update automatically as you change settings.

## Map Preview

The preview uses the same local vector renderer and e-paper conversion as exports — what you see matches the exported tiles. From zoom 13, sparse river and creek names follow suitable stretches of the waterway, including angled and vertical stretches.

Controls:

- **Search** — type a city, address, zip code, landmark, or any location in the search bar and press Enter or click Search to jump the map there. The map zooms automatically to fit the result.
- **Drag** to pan.
- **Scroll wheel** zooms in or out, re-centering on the cursor position.
- **Refresh** re-renders the preview at the current view.
- The bullseye marker shows the current map center, which is used as the InkHUD export anchor.

The visible map area is the export area for normal tile exports. For InkHUD exports, the center marker position and the configured grid size determine which tiles are exported.

## Map Source

The **Map Source** dropdown selects where tiles come from:

**OpenFreeMap open vector tiles** (default)
- Downloads OpenFreeMap vector tiles and renders e-paper PNG output locally.
- No API key or separate tile server needed.
- Supports `osm-eink` and `osm-eink-topo` styles up to zoom 16.

**USGS National Map Topo (US only)**
- Downloads pre-rendered topo tiles directly from the USGS National Map REST API.
- Public domain, no API key required, US coverage only.
- Supports up to zoom 16.
- Same style as USGS 7.5-minute quad maps: dense contour lines, hillshade, elevation labels, roads, and boundaries.
- Works with all export modes including InkHUD.

Check **I will keep required map attribution with exported tiles** before exporting. The generated `ATTRIBUTION.txt` and `manifest.json` must travel with any shared tile bundle.

### GeoJSON overlays

Click **Import GeoJSON...** (below Map Source) to draw points, lines, and polygons from a `.geojson`/`.json` file on the map. Supports Point, MultiPoint, LineString, MultiLineString, Polygon, MultiPolygon, and GeometryCollection geometry. Like markers, overlays are baked directly into exported tiles.

- Each imported layer gets a **visibility** toggle, a **labels** toggle (if the file has a `name`/`NAME`/`label`/`title` property on its features), and a **min–max zoom** range that controls when its geometry draws.
- A separate **Show labels at zoom** range (below the layer list) controls when labels appear, independent of each layer's own zoom range.
- **Fit view to GeoJSON extent** centers/zooms the map to a layer's bounding box. **Select same-box InkHUD2 tiles** picks exactly the tiles needed to cover that box at every zoom in your Min–Max zoom range — useful when you want e.g. z15 and z16 to show the same area. (The classic InkHUD grid can also do this now via per-zoom grid sizes in **Custom** — see the InkHUD export section.)

## Export Settings

| Setting | Default | Notes |
|---|---|---|
| Min zoom | 4 (11 in InkHUD/InkHUD2 mode) | |
| Max zoom | 8 (15 in InkHUD/InkHUD2 mode) | |
| Mode | `inkhud` | Desktop app and Windows executable |
| Style | `osm-eink` | |
| Grid | `4×4` | InkHUD/InkHUD2 only. Options: 1×1, 2×2, 3×3, 4×4, 5×5, 6×6, 8×8 |
| Brightness | 0.99 | InkHUD defaults to 0.96 |
| Contrast | 1.15 | InkHUD defaults to 0.96 |
| Mono threshold | 120 | `mono` mode only, hidden otherwise |

**Output modes:**

- `grayscale` — 8-bit grayscale PNGs.
- `mono` — 1-bit black/white PNGs.
- `inkhud` — Bayer-dithered 1-bit processing matching the InkHUD firmware pipeline. Brightness and contrast default to InkHUD values when sliders are unchanged. Use **⬡ Export for InkHUD** to generate `MapTile.h`.
- `inkhud2` — Same pipeline as `inkhud`, but tiles are selected individually by clicking on the map instead of using a fixed grid. Use **⬡ Export for InkHUD** to export the selected set.
- `palette` — Indexed-color PNGs.
- `original` — Rendered PNGs with no e-paper conversion.

**Map styles:**

- `osm-eink` — Clean e-paper map. Exports through zoom 16 by clipping and redrawing zoom-14 vector data into deeper tiles — stays sharp but adds no new detail beyond zoom 14. Very small features osm.org shows only at native z16 (e.g. the plaza circles around the Man and Temple) aren't in the z14 source and won't render.
- `osm-eink-topo` — Topo map with hillshade and contour lines from Mapzen Terrain Tiles on AWS Open Data. Roads, buildings, POI, and transit are off by default; boundaries can be re-enabled in **Map Elements**.

**Label & street rendering:**

- Pedestrian ways (`highway=path`/`pedestrian`, e.g. Black Rock City's grid) render as solid streets; true trails stay dashed.
- POI labels wrap and center below the marker (OSM style), are never truncated, skip overlaps, and stay inside the tile.

## Map Elements

This section is only shown when **OpenFreeMap** is selected as the map source. It is hidden when USGS National Map Topo is selected, since USGS tiles are pre-rendered and layer composition cannot be changed.

Toggle which layers appear in the preview and exported tiles:

| Element | Default |
|---|---|
| Land | On |
| Water | On |
| Roads | On |
| Highways | On |
| Paths | On |
| Buildings | **Off** |
| Boundaries | On |
| Labels | On |
| POI | **Off** |
| Transit | On |

Buildings and POI are off by default to reduce clutter on e-paper.

## Export Panel

The **Export** section contains:

- Tile count and flash estimate label (updates automatically as settings change).
- Flash usage bars for four InkHUD targets — ESP32-S3 16 MB, 8 MB, and 4 MB, plus nRF52840 1 MB (shown in InkHUD/InkHUD2 mode). Bars show "Calculating…" while measuring the selected tiles and turn yellow above 60%, red above 85%.
- **Export Tiles** — opens a folder picker, then downloads and renders the tile bundle to the chosen folder.
- **About** — license and attribution summary.
- **Road rendering** — simpler single strokes are standard on desktop street/topo maps and browser e-ink maps. Road hierarchy, pedestrian streets, dashed walking paths, transit symbols, labels, and selected map layers remain represented at full resolution.
- **nRF Compact** — an optional switch above the InkHUD export buttons: **Fit more tiles by hiding small roads and paths in overview zooms. Close-up detail stays.** It adds overview detail reduction at zoom 13 and below; closer views (14–16) use the same detail as normal rendering. Supports OpenFreeMap street and topo maps while retaining terrain. The choice is saved with sessions and applied to preview, size calculation, and export. Map Elements controls POIs, transit, and walking paths; check the measured size against your device's budget.
- **⬡ Export for InkHUD** — generates `MapTile.h` for firmware inclusion (shown in InkHUD/InkHUD2 mode only).
- **⬡ Export for InkHUD (SD Card)** — generates `MapTile.bin`, the same tile data in a binary format for a device's SD card instead of a compiled-in header (shown in InkHUD/InkHUD2 mode only).
- **Coverage Boxes** toggle — draws solid per-zoom bounding boxes on the map preview showing the exact InkHUD tile footprint (shown in InkHUD/InkHUD2 mode only, located in Export Settings next to the Custom button; on by default when switching to InkHUD mode).
- Progress bar and **Cancel** button (appear only while an export is running).
- Export log showing downloaded tile paths and progress.
- **Save Session** / **Load Session** — save and restore the full tool state to a JSON file.

## Area

The **Area** section lets you navigate to a specific location:

- Enter **Center lat**, **Center lon**, and **Radius km**, then click **Fit Center Area** to jump the map to that location.
- **Visible BBox** shows the current west/south/east/north bounds of the map view (read-only).

For InkHUD exports, only the center lat/lon matters — the grid of tiles is always centered on the bullseye.

## Output

Normal exports are saved to:

```
%USERPROFILE%\Downloads\EinkMapTiles\{export-name}\
```

Each normal export produces:

```
tiles/{style}/{z}/{x}/{y}.png
manifest.json
ATTRIBUTION.txt
{export-name}.zip
```

InkHUD header exports save `MapTile.h`. SD-card exports save `MapTiles.zip`, ready to extract at the SD-card root.

## InkHUD Firmware Export

**⬡ Export for InkHUD** generates a `MapTile.h` C header for direct inclusion in the Meshtastic firmware.

Once you have `MapTile.h`, you have two options to get it into firmware:

- **[InkHUD Firmware Builder](README-firmware-builder.md)** *(recommended — no setup required)* — open `InkHUDBuilder.exe`, paste the path to your `MapTile.h`, select your device, and click **Build**. The tool handles everything: cloning the firmware repo, running PlatformIO, and optionally flashing to your device over USB.
- **Build from source** — copy `MapTile.h` into `src/graphics/niche/InkHUD/Applets/Bases/Map/` inside your local [meshtastic/firmware](https://github.com/meshtastic/firmware) clone and run `pio run -e <your-env>`.

### SD card export

**⬡ Export for InkHUD (SD Card)** generates `MapTiles.zip`. Extract it at the SD-card root to install `Map/MapTile.bin`, `LICENSE.txt`, and `ATTRIBUTION.txt`. The attribution file records the selected source, style, bit depth, tile count, zooms, enabled map elements, terrain setting, and required provider credits so the map applet can display the correct notice for the installed map.

### Image pipeline

Before compression, each tile goes through the InkHUD image pipeline:

1. Water detection — pixels where blue significantly exceeds red are forced black (water bodies render solid).
2. Contrast and brightness adjustment using the configured slider values.
3. Unsharp mask to sharpen edges before dithering.
4. 3-zone Bayer dithering — pixels ≤175 go solid black, pixels in 175–215 are dithered with a 4×4 Bayer matrix at level 220 (~8% black dots), and pixels >215 go solid white. When the Land layer is enabled, pixels in the 175–215 range are locked to the dither zone so parks and landcover never crush to solid black at high contrast settings. The ordered pattern compresses better than error-diffusion dithering and produces the same result on both the preview and the e-ink display.

### Tile format and compression

Each 256×256 tile is packed to 1 bit per pixel using **column-major byte layout**: bytes are stored as `[bx=0..31][y=0..255]` rather than the usual row-major `[y=0..255][bx=0..31]`. This means each byte covers 8 horizontally adjacent pixels in a single column.

Column-major layout is chosen specifically to help LZ4. Map tiles have strong vertical structure — roads run top-to-bottom, building edges are vertical, water fills columns uniformly. In column-major order these features become long identical runs in memory, which LZ4's literal/match encoding compresses efficiently. Row-major order breaks those runs into 32-byte fragments (one row width), cutting compression ratio roughly in half.

Each packed tile is then compressed as a **raw LZ4 block** (no frame header). The exporter uses LZ4 high-compression mode, which keeps the exact same firmware decoder and tile bytes after decompression while usually shaving a bit more flash off the final header. Typical results on dense urban map tiles:

| Layout | Compressed size per 4×4 zoom |
|---|---|
| Row-major + LZ4 | ~78–81 KB |
| Column-major + LZ4 | ~53–57 KB |

The firmware reads pixel `(px, py)` from a decompressed buffer as:

```c
buf[(px / 8) * 256 + py] & (1 << (px % 8))
```

### Header format

The header uses parallel arrays. Sparse exports keep one metadata record per tile:

```c
map_tile_count      // total number of tiles
map_tile_zooms[]    // zoom level for each tile
map_tile_tx[]       // tile X index
map_tile_ty[]       // tile Y index
map_tile_kinds[]    // 0=LZ4 payload, 1=all-white tile, 2=all-black tile
map_tile_sizes[]    // compressed byte count for each tile
map_tile_offsets[]  // byte offset into the shared LZ4 blob
map_tile_data[]     // shared byte blob holding all unique compressed tiles
```

If two tiles compress to identical bytes, the exporter stores that payload once and reuses it via `map_tile_offsets[]`. That is lossless and needs no special-case firmware logic beyond reading from the shared blob.

Completely white and completely black tiles are stored as sentinels in `map_tile_kinds[]` with no payload bytes at all. The firmware synthesizes those 8192-byte buffers on demand, so blank ocean/land margin tiles no longer cost flash.

Regular InkHUD fixed-grid exports use a more compact block layout instead: one origin tile per zoom (`map_tile_block_zooms[]`, `map_tile_block_tx[]`, `map_tile_block_ty[]`) plus `map_tile_grid_cols` / `map_tile_grid_rows`. The firmware reconstructs each tile's `tx/ty` from its block position, which removes repeated per-tile coordinate metadata without changing any pixels. This compact layout assumes every zoom block has the same tile count, so when you assign different grid sizes per zoom (via **Custom**) the export automatically falls back to the sparse per-tile layout above (`map_tile_grid_cols` = 0), which stores an explicit `tx/ty` per tile. Both layouts are read by the same firmware.

The firmware decompresses tiles on demand into an 8192-byte tile buffer using its existing LZ4 decoder. Map storage remains independent of that buffer size.

### Grid size and flash budget

**Grid size** controls how many tiles are exported per zoom level, centered on the map bullseye. The grid is positioned so the tile containing the bullseye is always inside the exported area. For even-sized grids (2×2, 4×4, etc.) the boxes at different zoom levels are concentric to within one sub-tile width — a fundamental property of the doubling tile coordinate system. The global grid applies to every zoom by default, but each zoom can override it via **Custom** (see the InkHUD export section); a zoom's footprint is `grid × 360° / 2^zoom`, so halving the grid each time you drop a zoom level keeps the footprint constant.

| Grid | Tiles/zoom | Uncompressed | Typical LZ4 |
|---|---|---|---|
| 1×1 | 1 | 8 KB | ~4 KB |
| 2×2 | 4 | 32 KB | ~15 KB |
| 3×3 | 9 | 72 KB | ~32 KB |
| 4×4 | 16 | 128 KB | ~56 KB |
| 5×5 | 25 | 200 KB | ~90 KB |
| 6×6 | 36 | 288 KB | ~130 KB |
| 8×8 | 64 | 512 KB | ~230 KB |

Flash available for tile data (based on real InkHUD builds):

| Target | Available |
|---|---|
| ESP32-S3 16 MB | ~4,150 KB (estimated) |
| ESP32-S3 8 MB | ~1,011 KB (estimated) |
| ESP32-S3 4 MB | ~54 KB (T3S3 build) |
| nRF52840 1 MB | ~47 KB (L1 build) |

Example combinations that fit nRF52840 (~47 KB budget):

- z14 4×4 ≈ 56 KB — tight; use 3×3 per zoom or a single zoom level
- z14 3×3 ≈ 32 KB — fits with room for a second zoom level
- z13 2×2 + z14 3×3 ≈ 47 KB — two zoom levels at nRF budget

The flash bars measure the selected tiles using the same compression, deduplication, overlays, and metadata as the firmware export. Changes to map elements recalculate automatically; cached tiles make repeat calculations and exports faster. The byte count measures map data, not the text size of `MapTile.h` or the SD card container; firmware budgets can vary by build.

### InkHUD vs InkHUD2

Both modes use the same image pipeline and the same `MapTile.h`/`MapTile.bin` output formats. The difference is in how tiles are selected:

- **InkHUD** — grid centered on the map bullseye. By default every zoom level exports the same grid size (e.g. 4×4) in a square around the center. You can also give each zoom its own grid size via **Custom** (see below) — e.g. z16 = 8×8 and z15 = 4×4 so both cover the same footprint.
- **InkHUD2** — click individual tiles on the map to build a sparse, non-contiguous set across any combination of zoom levels. Useful when you want dense coverage of a specific corridor or route at one zoom level and broader context tiles at another, without paying for a full uniform grid.

**Coverage Boxes** — enable the **Coverage Boxes** toggle (on by default in InkHUD mode) to see solid per-zoom bounding boxes on the preview showing the exact InkHUD tile footprint before exporting. The exported tiles match the overlay boxes exactly — what the overlay shows at each zoom level is what will be in `MapTile.h`.

**Custom zoom selection** — click **Custom** in the InkHUD export settings to reveal per-zoom controls for every zoom level in the min–max range. Each zoom has an include toggle (turn it off to exclude that zoom) and its own grid-size dropdown. Setting different grids per zoom lets coarser zooms cover the same footprint as finer ones — e.g. z16 = 8×8 and z15 = 4×4 both cover the same area (halve the grid for each zoom level you drop). The flash size estimate and coverage overlay update immediately to reflect the active set. When all active zooms share one grid the export stays in the compact fixed-grid layout; when they differ it automatically uses the sparse per-tile layout, which the current firmware already reads — no firmware change needed.

## Markers

The **Markers** section lets you place custom icons on the map that are baked directly into the exported tile images. No firmware changes are needed — the firmware sees them as normal tile pixels.

**Available icons:** Parking, Sun, Star, Home, Fish, Bridge, Picnic, Bathroom, Binoculars, Hunting, Tent, RV, Tree, Group, Car, Campfire, Hospital, Toilet, Heart

**How to place an icon marker:**
1. Set the zoom range — the marker will only appear in tiles at those zoom levels.
2. Click an icon button to select it. The cursor changes to a crosshair and the button highlights.
3. Click anywhere on the map to drop the marker. Placement mode exits automatically.
4. Click the same icon button again to cancel without placing.

**Custom text labels:**
1. Type the label text in the **Label text** field and set the font size in **pt** (default 12).
2. Set the zoom range.
3. Click **Place Label**, then click the map to drop it.

Labels render as black text on a white background rectangle with a black outline. Font size scales with zoom the same way icons do — half the pixel size per zoom level out.

**Moving and editing markers:**
- Click any row in the marker list to select it. A blue highlight appears around it on the map and the cursor changes to a move cursor.
- Drag the marker on the map to reposition it in real time.
- While selected, the controls above populate with the marker's values — editing the **Show at zoom** range (and label text/size for text markers) applies to that marker live, no need to re-place.
- Click the same row again to deselect.

Placed markers appear in the list below the icon picker with their type, zoom range, and coordinates. Click **×** to remove one.

Icons are drawn as white symbols on a black square. Text labels are drawn as black text on a white rectangle with a black outline. Size scales with zoom: half the pixel size per zoom level out.

## Session

**Save Session** and **Load Session** (in the Export panel) save and restore the complete tool state to a JSON file:

- Map center position and zoom level
- All Export Settings (mode, style, zoom range, grid, brightness, contrast)
- Map Elements toggle states
- All placed markers and labels (icon/text, font size, position, zoom range)
- Imported GeoJSON layers (file path, visibility, label toggle, zoom range — re-read from disk on load)
- InkHUD2 selected tile set

Use sessions to switch between different areas or projects without re-configuring everything from scratch.

## Companion Tool — InkHUD Firmware Builder

`InkHUDBuilder.exe` builds and flashes Meshtastic InkHUD firmware directly from the official repo. Point it at the `MapTile.h` this tool generates to bake your custom map tiles into firmware in one step. No Git, Python, or PlatformIO installation required.

→ **[InkHUD Firmware Builder — full documentation](README-firmware-builder.md)**

## Legal Map Sources

A local tool does not make every map source legal. The source must allow offline export, bulk tile generation, and redistribution if you share the output.

Good:

- OpenFreeMap vector tiles with required attribution.
- OpenMapTiles data under their license and attribution terms.
- Protomaps PMTiles extracts under their license.
- A provider API only when the provider explicitly permits bulk/offline use.

Avoid:

- `https://tile.openstreetmap.org/{z}/{x}/{y}.png` for offline bundles.
- Scraping public raster tile servers.
- Assuming "free to view" means "free to bulk download."

This is a practical checklist, not legal advice.

## Attribution

Generated bundles include `manifest.json` and `ATTRIBUTION.txt` with attribution guidance.

Baseline attribution for OSM-derived sources:

```
(c) OpenStreetMap contributors — ODbL 1.0
(c) OpenMapTiles, if using OpenMapTiles schema/data
Terrain Tiles from https://registry.opendata.aws/terrain-tiles/ — if using topo style
```
