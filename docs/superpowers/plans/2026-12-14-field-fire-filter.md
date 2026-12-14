# Cropland attribute and field-fire filter — implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every fire says whether it lies on cropland, and one optional switch hides small daytime fires on cropland.

**Architecture:** A bundled world grid "cropland yes/no" (2 km cells) is read by a small lookup class in `api.py`, shared by all config entries like the place index. The rule is a pure function in `api.py` over a cluster plus the grid answer; the coordinator applies it after clustering, counts what it hides and keeps hidden fires in the id carry-over so they return under the same id.

**Tech stack:** Python standard library only at runtime (`zlib`, `struct`, `threading`). `rasterio` and `numpy` only in the build tool under `tools/`, never imported by the integration.

**Spec:** `docs/TASK-field-fire-filter.md`

## Global constraints

- Do not start before PR 10 (CelesTrak) and the Suomi NPP/quota fix are on `main`; branch from `main` after both.
- `custom_components/nasa_firms/api.py` stays free of Home Assistant imports.
- Code, comments, commits, README in English. No AI co-author trailers in commits.
- Rule thresholds are fixed and copied from the spec: daytime, at most 3 detections per overpass, every detection below 15 MW, cropland cell, more than 10 km from the centre.
- The switch is off by default. No further options, no sliders.
- Options text in plain language, no technical terms (no "FRP", no "land cover").
- No verdict wording anywhere: "on cropland" is a location fact.
- Tests first, in `tests/smoke_test.py`, run with `python tests/smoke_test.py`. Register every new test function in `main()`.
- Never use the live installation's MAP_KEY for downloads.
- No merge, release, version bump or deploy without the maintainer's word.

## Review focus

1. Grid file missing or cut short by an interrupted HACS download: fires still update, nothing is hidden, the attribute is absent, one warning. (Task 2)
2. Fire exactly at 180° longitude or beyond 60° S / 84° N, where the grid has no tile: answer is "not cropland", no exception. (Task 2)
3. A detection without FRP or without acquisition time: the fire is never hidden. (Task 1)
4. A hidden fire that grows: it reappears under the same id it had before it was hidden. (Task 4)
5. Day/night near the date line: a pass at 01:30 UTC at 170° E is early afternoon locally and counts as day. (Task 1)

---

### Task 1: Rule primitives

**Files:**
- Modify: `custom_components/nasa_firms/api.py` (next to `cluster_hotspots`)
- Test: `tests/smoke_test.py`

**Interfaces:**
- Produces:
  - `FIELD_FIRE_MAX_PASS_DETECTIONS = 3`, `FIELD_FIRE_MAX_FRP = 15.0`, `FIELD_FIRE_MIN_DISTANCE_KM = 10.0`
  - `is_daytime(acq_datetime: str | None, longitude: float) -> bool | None` — local solar hour `(utc_hour + longitude / 15) % 24` in `[6, 18)`; `None` when the time is missing or unparseable.
  - Two new `FirmsCluster` fields with defaults, filled by `cluster_hotspots`: `all_daytime: bool = False` (true only if every member detection is daytime; a member with unknown time makes it false), `max_pass_detections: int = 0` (largest number of member detections sharing one `(satellite, acq_datetime)`), `max_frp: float | None = None` (highest member FRP; `None` if any member has no FRP).
  - `is_field_fire(cluster: FirmsCluster, on_cropland: bool) -> bool`

- [ ] **Step 1: Write the failing test `test_field_fire_rule`**

```python
def test_field_fire_rule() -> None:
    print("field fires: rule")
    check("13:30 UTC at 3.9 E is day", api.is_daytime("2026-11-21T13:30:00Z", 3.9) is True)
    check("01:30 UTC at 3.9 E is night", api.is_daytime("2026-11-21T01:30:00Z", 3.9) is False)
    check("01:30 UTC at 170 E is day", api.is_daytime("2026-11-21T01:30:00Z", 170.0) is True)
    check("no time is unknown", api.is_daytime(None, 3.9) is None)

    def spot(frp, when="2026-11-21T13:30:00Z", sat="noaa21", dlat=0.0):
        return (api.FirmsHotspot(43.70 + dlat, 4.20, sat, frp=frp, acq_datetime=when), 31.0)

    def one(spots):
        return api.cluster_hotspots(spots, 1.0, (43.60, 3.90))[0]

    small = one([spot(4.2), spot(3.0, dlat=0.003)])
    check("small daytime fire on cropland is a field fire", api.is_field_fire(small, True))
    check("same fire off cropland is not", not api.is_field_fire(small, False))
    check("15 MW is not below 15", not api.is_field_fire(one([spot(15.0)]), True))
    check("a night detection keeps it visible",
          not api.is_field_fire(one([spot(4.2), spot(3.0, when="2026-11-22T01:30:00Z")]), True))
    four = one([spot(4.0, dlat=d) for d in (0.0, 0.002, 0.004, 0.006)])
    check("four detections in one overpass keep it visible", not api.is_field_fire(four, True))
    twice = one([spot(4.0), spot(3.0, dlat=0.002), spot(4.0, sat="noaa20", when="2026-11-21T12:40:00Z"),
                 spot(3.0, sat="noaa20", when="2026-11-21T12:40:00Z", dlat=0.002)])
    check("two per overpass, seen twice, is still a field fire", api.is_field_fire(twice, True))
    check("missing FRP keeps it visible", not api.is_field_fire(one([spot(None)]), True))
    check("missing time keeps it visible", not api.is_field_fire(one([spot(4.2, when=None)]), True))
    near = api.cluster_hotspots([(api.FirmsHotspot(43.61, 3.91, "noaa21", frp=4.2,
            acq_datetime="2026-11-21T13:30:00Z"), 1.4)], 1.0, (43.60, 3.90))[0]
    check("closer than 10 km is never a field fire", not api.is_field_fire(near, True))
```

- [ ] **Step 2: Run `python tests/smoke_test.py`** — expected: fails with `AttributeError: ... has no attribute 'is_daytime'`.
- [ ] **Step 3: Implement the constants, `is_daytime`, the three cluster fields in `cluster_hotspots`, and `is_field_fire`.** The distance test is `cluster.distance_km > FIELD_FIRE_MIN_DISTANCE_KM`. Existing cluster tests must stay green: the new fields have defaults.
- [ ] **Step 4: Run `python tests/smoke_test.py`** — expected: `all checks passed`.
- [ ] **Step 5: Commit** — `Add the field-fire rule to the protocol layer`.

### Task 2: Cropland grid reader and writer

**Files:**
- Modify: `custom_components/nasa_firms/api.py` (after `PlaceIndex`)
- Create: `tools/build_cropland_grid.py` (writer half only in this task)
- Test: `tests/smoke_test.py`

**File format `cropland.bin`** (little-endian):

```
6 bytes   magic b"NFCL1\n"
uint16    cells per degree            (50, i.e. 0.02 degree cells)
uint16    tile size in degrees        (3)
uint32    number of tiles N
N times   int16 south-west latitude, int16 south-west longitude,
          uint32 offset from file start, uint32 length
blobs     zlib-compressed bitmaps, one per tile: 150 rows north to south,
          150 columns west to east, row-major, most significant bit first,
          no padding between rows (22,500 bits -> 2,813 bytes)
```

Tiles without any cropland are left out. A set bit means at least half of the cell is cropland.

**Interfaces:**
- Produces:
  - `tools/build_cropland_grid.py`: `pack_grid(tiles: dict[tuple[int, int], bytes]) -> bytes` (keys are south-west corners, values raw 2,813-byte bitmaps). No third-party import at module level.
  - `api.CROPLAND_FILE = Path(__file__).with_name("cropland.bin")`
  - `api.CroplandDataError(Exception)`
  - `api.CroplandGrid(path: Path | str | None = None)` with `load() -> None` (blocking, idempotent, raises `CroplandDataError` once then stays silent, guarded by a lock like `PlaceIndex.load`), `loaded: bool`, `is_cropland(latitude: float, longitude: float) -> bool | None` (`None` when not loaded; `False` where no tile exists). Keeps the file bytes in memory and decodes tiles on demand into a small LRU (16 tiles).

- [ ] **Step 1: Write the failing tests `test_cropland_grid` and `test_cropland_grid_failures`**

```python
def _grid_file(tmp, cells):
    tool = _load_tool("build_cropland_grid")          # helper: importlib load from tools/
    bitmap = bytearray(2813)
    for row, col in cells:
        bit = row * 150 + col
        bitmap[bit // 8] |= 0x80 >> (bit % 8)
    path = Path(tmp) / "cropland.bin"
    path.write_bytes(tool.pack_grid({(42, 3): bytes(bitmap)}))
    return path

def test_cropland_grid() -> None:
    print("cropland grid: lookup")
    with tempfile.TemporaryDirectory() as tmp:
        # tile 42..45 N, 3..6 E; row 0 is the northernmost 0.02 degree strip
        grid = api.CroplandGrid(_grid_file(tmp, [(0, 0), (149, 149), (65, 60)]))
        check("unloaded grid answers None", grid.is_cropland(43.70, 4.20) is None)
        grid.load()
        check("north-west corner cell", grid.is_cropland(44.99, 3.01) is True)
        check("south-east corner cell", grid.is_cropland(42.01, 5.99) is True)
        check("cell at 43.69 N 4.21 E", grid.is_cropland(43.69, 4.21) is True)
        check("its neighbour is not cropland", grid.is_cropland(43.69, 4.23) is False)
        check("a tile that is not in the file", grid.is_cropland(40.54, 23.01) is False)
        check("the date line does not raise", grid.is_cropland(10.0, 180.0) is False)
        check("the pole does not raise", grid.is_cropland(89.9, 0.0) is False)

def test_cropland_grid_failures() -> None:
    print("cropland grid: failure modes")
    missing = api.CroplandGrid(Path(__file__).parent / "no-such-file.bin")
    for label in ("a missing grid raises CroplandDataError", "a second load stays silent"):
        try:
            missing.load(); check(label, label.startswith("a second"))
        except api.CroplandDataError:
            check(label, label.startswith("a missing"))
    check("a failed grid answers None", missing.is_cropland(43.7, 4.2) is None)
    with tempfile.TemporaryDirectory() as tmp:
        good = _grid_file(tmp, [(0, 0)]).read_bytes()
        for name, data in (("wrong magic", b"XXXXXX" + good[6:]), ("cut short", good[:40]),
                           ("blob is not zlib", good[:-20] + b"\x00" * 20)):
            path = Path(tmp) / f"{name}.bin"; path.write_bytes(data)
            grid = api.CroplandGrid(path)
            try:
                grid.load()
                answer = grid.is_cropland(44.99, 3.01)
                check(f"{name}: no exception escapes the lookup", answer in (None, False))
            except api.CroplandDataError:
                check(f"{name}: reported as CroplandDataError", True)
```

- [ ] **Step 2: Run the smoke test** — expected: fails, `build_cropland_grid` not found.
- [ ] **Step 3: Implement `pack_grid` in the tool and `CroplandGrid` in `api.py`.** A tile that fails to decompress is treated as "no cropland" and logged once; it must not raise from `is_cropland`.
- [ ] **Step 4: Run the smoke test** — expected: `all checks passed`.
- [ ] **Step 5: Commit** — `Add the cropland grid reader and its file format`.

### Task 3: Build and ship the grid

**Files:**
- Modify: `tools/build_cropland_grid.py` (builder half)
- Create: `custom_components/nasa_firms/cropland.bin`

- [ ] **Step 1: Add `main()` to the tool.** Source: ESA WorldCover 10 m 2021 v200, public bucket `https://esa-worldcover.s3.eu-central-1.amazonaws.com/v200/2021/map/ESA_WorldCover_10m_2021_v200_<N|S><lat><E|W><lon>_Map.tif`, one file per 3 degree tile. Read overview level 2 (4500 x 4500 pixels) with `rasterio`, class value 40 is cropland, average over 30 x 30 pixel blocks, set the bit where the share is at least 0.5. Take the tile list from the bucket's grid index; if that file is not where expected, iterate all 3 degree corners from 60 S to 84 N and skip 404s. Import `rasterio` and `numpy` inside `main()`. Print the number of tiles kept, the file size, and the share of set bits.
- [ ] **Step 2: Run it** — `uv run --with rasterio --with numpy python tools/build_cropland_grid.py custom_components/nasa_firms/cropland.bin`. Expect roughly an hour and a file of 1–6 MB. If it exceeds 8 MB, stop and report to the maintainer instead of shipping it.
- [ ] **Step 3: Check the result against known ground**

```python
g = api.CroplandGrid(); g.load()
assert g.is_cropland(43.60, 4.45) is True     # Camargue rice fields
assert g.is_cropland(43.95, 3.60) is False    # Cevennes forest
assert g.is_cropland(43.30, 5.00) is False    # Fos industrial zone / water
```

Add these three as checks to `test_cropland_grid` under a guard that skips them when the shipped file is absent. If one fails, look at the map before changing the assertion.
- [ ] **Step 4: Measure** load time and memory of `CroplandGrid().load()` plus ten lookups (`tracemalloc`), and write both numbers into the tool's docstring.
- [ ] **Step 5: Commit** — `Ship the cropland grid`.

### Task 4: Wire it into Home Assistant

**Files:**
- Modify: `const.py`, `__init__.py`, `coordinator.py`, `config_flow.py`, `geo_location.py`, `sensor.py`, `diagnostics.py`, `strings.json`, `translations/en.json`, `translations/de.json`
- Test: `tests/smoke_test.py` (the id carry-over only; the rest is verified live)

**Interfaces:**
- Consumes: `api.CroplandGrid`, `api.is_field_fire`, `api.cluster_hotspots(..., previous=...)`.
- Produces:
  - `const.CONF_HIDE_FIELD_FIRES = "hide_field_fires"`, `DEFAULT_HIDE_FIELD_FIRES = False`, `DATA_CROPLAND`
  - `FirmsData.on_cropland: dict[str, bool]` (cluster id -> answer; empty when the grid is unavailable), `FirmsData.hidden_field_fires: int`
  - Fire attribute `on_cropland` (absent when unknown, like `smoke_offset`); hotspots sensor attribute `hidden_field_fires`.

- [ ] **Step 1: Write the failing test `test_hidden_fire_keeps_its_id`**

```python
def test_hidden_fire_keeps_its_id() -> None:
    print("field fires: id survives being hidden")
    origin = (43.60, 3.90)
    day1 = api.cluster_hotspots([(api.FirmsHotspot(43.700, 4.200, "noaa21", frp=4.0,
             acq_datetime="2026-11-21T13:30:00Z"), 31.0)], 1.0, origin)
    check("day one is a field fire", api.is_field_fire(day1[0], True))
    # The coordinator passes ALL clusters as `previous`, hidden ones included.
    day2 = api.cluster_hotspots([(api.FirmsHotspot(43.702, 4.203, "noaa21", frp=60.0,
             acq_datetime="2026-11-22T01:30:00Z"), 31.2)], 1.0, origin, day1)
    check("grown at night it is visible", not api.is_field_fire(day2[0], True))
    check("and it kept its id", day2[0].id == day1[0].id)
```

- [ ] **Step 2: Run the smoke test** — expected: passes already if Task 1 is right; it pins the contract the coordinator relies on. If it fails, fix Task 1's cluster fields, not the test.
- [ ] **Step 3: Coordinator.** One shared `CroplandGrid` in `hass.data` (same pattern as `_async_place_index`). After `cluster_hotspots`: look up every cluster in an executor job (the first call loads the file); on `CroplandDataError` log one warning, latch it, leave `on_cropland` empty. Set `self._previous_clusters` to **all** clusters. If the option is on, drop those where `is_field_fire(cluster, on_cropland[id])` from `data.clusters` and `clusters_by_id`, and count them in `hidden_field_fires`. Place and wind lookups run on the visible clusters only.
- [ ] **Step 4: Options, entities, diagnostics.** Add the switch to the `filters` step after `auto_ignore`. Fire attribute `on_cropland` only when known. Sensor attribute `hidden_field_fires` after `auto_ignored_detections`. Diagnostics: the option, the counter, `cropland_grid_loaded`.
- [ ] **Step 5: Texts** (identical in `strings.json` and `translations/en.json`):
  - label: `Hide field fires`
  - description: `Hides small fires that burn on cropland during the day. These are usually farmers burning crop residue. Fires closer than 10 km are always shown. If a fire grows or keeps burning at night, it appears again. Olive groves, orchards and vineyards do not count as cropland.`
  - German label: `Feldfeuer ausblenden`
  - German description: `Blendet kleine Feuer aus, die tagsüber auf Ackerland brennen. Meist verbrennen dort Bauern Erntereste. Feuer näher als 10 km siehst du immer. Wird ein Feuer größer oder brennt es nachts weiter, erscheint es wieder. Olivenhaine, Obstwiesen und Weinberge zählen nicht als Ackerland.`
- [ ] **Step 6: Run the smoke test and `python -m compileall custom_components`** — expected: `all checks passed`, no errors.
- [ ] **Step 7: Commit** — `Add the cropland attribute and the field-fire switch`.

### Task 5: Documentation and live check

**Files:**
- Modify: `README.md`, `docs/dashboard.md`, `CLAUDE.md`

- [ ] **Step 1: README.** A short section in plain language: what the switch does, the five conditions as one sentence, the limits from the spec (olive groves, one overpass later, tested in southern Europe only), the two new attributes, and the attribution `© ESA WorldCover project / Contains modified Copernicus Sentinel data (2021) processed by ESA WorldCover consortium` (CC BY 4.0).
- [ ] **Step 2: Dashboard card.** Add one line to the nearest-fire card in `docs/dashboard.md`, shown only when `on_cropland` is true: `On cropland. Small daytime fires there are usually field burns; that is not certain.` Examples use the southern France entry only.
- [ ] **Step 3: CLAUDE.md.** Record the decisions not to reopen: fixed thresholds, one switch, the 10 km protection, why the rule counts per overpass, and that the grid is annual crops only.
- [ ] **Step 4: Open the PR** and wait for green Hassfest and HACS checks.
- [ ] **Step 5: Live check, only with the maintainer's go-ahead.** On the live instance: fires carry `on_cropland`; with the switch on, `hidden_field_fires` is plausible against the map; a night detection is not hidden; with `cropland.bin` renamed the fires still update and one warning appears. Report the numbers, not "works".
- [ ] **Step 6: Commit** — `Document the field-fire switch`.
