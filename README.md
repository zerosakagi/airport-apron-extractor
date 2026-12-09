# Airport apron extractor

Finds an airport or airbase in OpenStreetMap (OSM) and makes an annotated image. Use it as a desktop app (`airport_apron_extractor_gui.py`) or from the command line (`airport_apron_extractor.py`).

![Sample output: Halim Perdanakusuma (WIHH)](docs/sample_WIHH.jpg)

*Sample output for Halim Perdanakusuma (WIHH), default simple mode. OSM data as of December 2026; not surveyed.*

**Default image (simple):** only the essentials are highlighted.

- **Runway(s)**: reference, length, true heading
- **Apron(s)**: area of each apron, plus the total
- **Control tower**: position, if it is mapped in OSM or given with `--tower=`
- A **north arrow** and a **scale bar**

**`--full` image:** also shows terminals, hangars, taxiways and the aerodrome boundary. Its panel adds apron length × width and the distance from each apron to the tower.

Both modes also write a CSV and a JSON file containing **all** measurements: runways, aprons, terminals, hangars and tower distances.

## Windows executables (no Python needed)

Download from the [Releases page](https://github.com/zerosakagi/airport-apron-extractor/releases):

| File | What it is |
|---|---|
| `AirportApronExtractor.exe` | The desktop app. Double-click to start. |
| `airport-apron-extractor-cli.exe` | The command line tool. Run it in a terminal with the same options as the Python script, e.g. `.\airport-apron-extractor-cli.exe WIHH` |

- Both write `output\` and `_tile_cache\` next to the `.exe` (the CLI: in the current folder).
- They are unsigned. Windows SmartScreen may warn on first start ("More info" → "Run anyway"), and some antivirus tools flag PyInstaller builds. If you prefer, build them yourself from the source: `pip install pyinstaller`, then `.\build_exe.ps1`.
- Internet access is still needed (see the services below).

## Requirements (Python version)

- Python 3.8+ with `requests` and `Pillow`. No API keys and no GIS libraries.

  ```powershell
  pip install -r requirements.txt
  ```

- Internet access to these free services:

| Purpose | Service |
|---|---|
| Find the airport by name | Photon (photon.komoot.io), then Nominatim as a fallback |
| Find the airport by ICAO/IATA code, download features | Overpass API (overpass-api.de and mirrors) |
| Satellite basemap | Esri World Imagery |
| Map basemap (`--basemap osm`) | tile.openstreetmap.org |

Only the airport name or code is sent to these services. No local documents are uploaded.

## Desktop app (GUI)

```powershell
python airport_apron_extractor_gui.py
```

![The desktop app](docs/gui.jpg)

1. Type a name, ICAO or IATA code and press **Search** (or Enter).
2. Pick the right match from the list.
3. Set the options if needed: basemap, format, map size, a tower position, the detailed image, the information panel on or off, and its colour (black or white).
4. Press **Generate image** (or double-click the match). The result is shown in the window; **Open image** and **Open folder** open the files.

The GUI uses tkinter, which comes with Python, so it needs nothing beyond `requirements.txt`. It writes the same image, CSV and JSON files as the command line.

## Command line

Run from this folder:

```powershell
python airport_apron_extractor.py WIHH
```

```powershell
python airport_apron_extractor.py "Soekarno-Hatta airport"
```

```powershell
python airport_apron_extractor.py "Halim" --list
```

```powershell
python airport_apron_extractor.py "Halim" --pick 3 --basemap osm --format jpg
```

| Option | Meaning |
|---|---|
| `airport` | Name, ICAO code (4 letters), or IATA code (3 letters) |
| `--list` | Only list the matching candidates |
| `--pick N` | Use candidate N from the list (default 1) |
| `--basemap satellite\|osm\|none` | Background (default `satellite`) |
| `--size PX` | Target size of the map's longest side (default 2000) |
| `--format png\|jpg` | Image format |
| `--tower=LAT,LON` | Set the tower position by hand, if OSM has no tower or has it wrong. Write it with `=` so a negative latitude isn't read as an option. |
| `--full` | Detailed image (terminals, hangars, taxiways, boundary, tower distance lines) |
| `--no-panel` | Map only, without the information panel. A small data credit stays in the corner; measurements still go to the CSV/JSON. |
| `--theme dark\|light` | Information panel colour: `dark` (black, default) or `light` (white) |
| `--overpass-url=URL` | Another Overpass API server to try first (can be repeated) |
| `--refresh` | Download fresh OSM data. Otherwise OSM replies are reused from the local cache for 7 days, so changing only the display options (panel, colour, basemap, size) is fast and works even when the Overpass servers are busy. |
| `--no-clip` | Keep features outside the aerodrome boundary |
| `--no-taxiways`, `--no-hangar-labels` | Declutter the `--full` image |
| `--max-rows N` | Rows per apron table (and hangar table, in `--full`) in the image. The full list is always in the CSV. |
| `--out DIR` | Output folder (default `output/`) |

Outputs go to `output/<ICAO>_<name>.png`, `..._measurements.csv` and `..._measurements.json`. Map tiles and OSM replies are cached in `_tile_cache/`. Git ignores both folders.

## How measurements are made

- **Coordinates**: positions are projected onto a local flat plane at the airport (WGS84 radii at the airport's latitude). Over an airport-sized area the projection error is far below 0.1 %.
- **Area**: polygon area by the shoelace formula, minus any holes.
- **Length × width** of polygons: the minimum-area bounding rectangle (rotating calipers on the convex hull). For irregular shapes, such as an L-shaped apron, this is an **envelope**, not the usable dimensions.
- **Runways mapped as a centreline**: length is the polyline length. Width comes from the OSM `width` tag; if there is none, the table shows `n/a*` and the runway is drawn 45 m wide for display only.
- **Headings** are **true** headings taken from the geometry. They are not magnetic and not the published QFU.
- **Apron to tower**: `c` is the distance to the apron centroid, `e` is the distance to the nearest apron edge.
- **North arrow**: the image uses Web Mercator, so north is straight up.

## Limits (read before using any number)

- All features come from **volunteer OSM mapping**. A feature that isn't mapped doesn't appear. Halim (WIHH) and Soekarno-Hatta (WIII) have **no control tower in OSM**, so add one with `--tower=`.
- "Apron area" is the **gross mapped `aeroway=apron` polygon**. Usable stand area, clearances, restrictions and markings are **UNKNOWN** from OSM.
- Military parts of airbases are often mapped incompletely.
- **The free Overpass servers are sometimes overloaded or down** for hours. The tool then tries every server up to 3 times (about 1–2 minutes, shown in the log). If they all fail:
  - an airport you generated before still works: its saved OSM data is used, even when older than 7 days, and the log says so;
  - searching by **name** still works (it uses Photon/Nominatim); searching by **ICAO/IATA code** needs Overpass;
  - you can add another Overpass server with `--overpass-url=URL`;
  - otherwise try again later.
- Nothing here is surveyed or official data. **Not for operational, flight-planning or certification use.** For official data, use the AIP / aerodrome chart from the relevant authority.

## Licence

- **Code:** MIT (see [LICENSE](LICENSE)).
- **OSM data:** © OpenStreetMap contributors, ODbL 1.0.
- **Imagery:** Esri, Maxar, Earthstar Geographics, used under Esri's terms of use. The OSM tile basemap follows the OSM tile usage policy.
- The credit line is printed on every image. Keep it if you share an image.

## Outputs and git

Generated files in `output/` are **not tracked by git** (see `.gitignore`). Re-create any image by running the tool again. For example, `python airport_apron_extractor.py WIHH` gives the Halim sample.

The two README pictures in `docs/` are the only images tracked: a reduced copy of the Halim output, and a screenshot of the GUI.
