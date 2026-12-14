"""Smoke test for the protocol layer.

`api.py` is the module destined for a standalone PyPI package, so it is the
one part of this integration that can be exercised without Home Assistant.
The test stubs `aiohttp`, loads `api.py` directly, and checks the pure
functions plus the met.no client against a recorded payload — never the
network.

Run it with a plain interpreter, no dependencies, no pytest:

    python tests/smoke_test.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# --- stub aiohttp so api.py imports on a bare interpreter -----------------
_aiohttp = types.ModuleType("aiohttp")


class _ClientError(Exception):
    """Stand-in for aiohttp.ClientError."""


_aiohttp.ClientError = _ClientError
_aiohttp.ClientSession = object
_aiohttp.ClientTimeout = lambda **kwargs: kwargs
sys.modules.setdefault("aiohttp", _aiohttp)

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "firms_api", _ROOT / "custom_components" / "nasa_firms" / "api.py"
)
api = importlib.util.module_from_spec(_spec)
# @dataclass resolves annotations through sys.modules, so register before exec.
sys.modules["firms_api"] = api
_spec.loader.exec_module(api)

# const.py holds the defaults and is free of Home Assistant imports as well.
_const_spec = importlib.util.spec_from_file_location(
    "firms_const", _ROOT / "custom_components" / "nasa_firms" / "const.py"
)
const = importlib.util.module_from_spec(_const_spec)
_const_spec.loader.exec_module(const)

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "metno_compact.json").read_text())
# The fixture was recorded at 12:59Z on 2026-07-27; its steps run 12:00-16:00Z.
RECORDED_AT = datetime(2026, 7, 27, 12, 59, tzinfo=timezone.utc)
ORBIT_FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "orbit_omm.json").read_text())
# Two published element sets for Terra, five days apart, either side of a real
# orbit change: the first cannot know about it, the second does.
TERRA_MANEUVER = json.loads(
    (Path(__file__).parent / "fixtures" / "orbit_terra_maneuver.json").read_text()
)

UTC = timezone.utc
FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    """Record one assertion."""
    if ok:
        print(f"  ok   {label}")
        return
    FAILURES.append(label)
    print(f"  FAIL {label} {detail}")


def near(a: float | None, b: float, tol: float = 0.01) -> bool:
    """Float comparison that reads well in a check() call."""
    return a is not None and abs(a - b) <= tol


# --- geometry -------------------------------------------------------------
def test_geometry() -> None:
    """bbox, haversine and bearing."""
    print("geometry")
    lat_s, lon_w, lat_n, lon_e = api.bbox_around(60.0, 10.0, 111.0)
    check("bbox spans 1 degree of latitude", near(lat_n - lat_s, 2.0))
    # cos(60 deg) = 0.5, so the box must be twice as wide in longitude.
    check("bbox widens longitude by 1/cos(lat)", near(lon_e - lon_w, 4.0, 0.02))
    check(
        "bbox does not feed degrees to cos()",
        lon_e > lon_w and lat_n > lat_s,
        f"got {(lat_s, lon_w, lat_n, lon_e)}",
    )

    # Cologne -> Thermi, ~1693 km great circle.
    d = api.haversine_km(50.94, 6.96, 40.54, 23.01)
    check("haversine Cologne->Thermi ~1693 km", near(d, 1693, 5), f"got {d:.1f}")
    check("haversine of a point with itself is 0", near(api.haversine_km(1, 2, 1, 2), 0))

    check("bearing due north is 0", near(api.bearing_deg(40, 23, 41, 23), 0, 0.1))
    check("bearing due east is 90", near(api.bearing_deg(40, 23, 40, 24), 90, 0.5))
    check("bearing due south is 180", near(api.bearing_deg(40, 23, 39, 23), 180, 0.1))
    check("cardinal(0) is N", api.cardinal(0) == "N")
    check("cardinal(348.75) wraps to N", api.cardinal(348.75) == "N")
    check("cardinal(315) is NW", api.cardinal(315) == "NW")
    check("cardinal(-90) is W", api.cardinal(-90) == "W")


def test_smoke_offset() -> None:
    """The angle between the smoke's travel and the fire-to-you line."""
    print("smoke offset")
    off = api.smoke_offset
    # Fire NE of you, wind at the fire from the NE: it blows the smoke SW,
    # straight along the line to you.
    check("wind blowing down the line reads 0", near(off(45.0, 45.0), 0.0))
    check("wind blowing away up the line reads 180", near(off(225.0, 45.0), 180.0))
    check("wind across the line reads 90", near(off(135.0, 45.0), 90.0))
    # The wording thresholds sit at 60 and 120 — the boundary must be exact.
    check("the card's towards/past boundary is exact", near(off(105.0, 45.0), 60.0))
    # The 0/360 wrap: a fire almost due north, wind from just past north.
    check("wraps across north", near(off(10.0, 350.0), 20.0))
    check("and symmetrically", near(off(350.0, 10.0), 20.0))
    check("negative bearings normalise", near(off(-90.0, 45.0), 135.0))
    check(
        "every combination lands in 0..180",
        all(
            0.0 <= off(float(w), float(f)) <= 180.0
            for w in range(0, 360, 30)
            for f in range(0, 360, 30)
        ),
    )


# --- a search centre that follows someone ----------------------------------
def _contains(outer: tuple, inner: tuple, slack: float = 1e-6) -> bool:
    """Whether one (lat_s, lon_w, lat_n, lon_e) box lies inside another."""
    return (
        outer[0] <= inner[0] + slack
        and outer[1] <= inner[1] + slack
        and outer[2] >= inner[2] - slack
        and outer[3] >= inner[3] - slack
    )


def test_coarse_bbox() -> None:
    """The box NASA sees for a followed entry hides the exact position."""
    print("coarse bbox")
    coarse, exact = api.coarse_bbox_around, api.bbox_around
    check("the grid is a tenth of a degree", near(api.FOLLOW_GRID_DEG, 0.1, 1e-9))
    for label, lat, lon in (
        ("mid-cell", 43.62, 3.93),
        ("just inside a cell edge", 43.649, 3.949),
        ("exactly on a cell edge", 43.65, 3.95),
        ("at 70 N", 70.04, 25.04),
        ("in the southern hemisphere", -33.94, 151.24),
        ("west of Greenwich", 38.54, -121.46),
    ):
        check(
            f"the full radius stays inside the box, {label}",
            _contains(coarse(lat, lon, 100.0), exact(lat, lon, 100.0)),
            f"coarse {coarse(lat, lon, 100.0)} exact {exact(lat, lon, 100.0)}",
        )
    check(
        "a small radius is covered too",
        _contains(coarse(43.649, 3.949, 5.0), exact(43.649, 3.949, 5.0)),
    )
    a, b = coarse(43.61, 3.91, 100.0), coarse(43.64, 3.94, 100.0)
    check("two positions in one cell give the identical box", a == b, f"{a} vs {b}")
    check(
        "the next cell gives a different one",
        coarse(43.61, 3.91, 100.0) != coarse(43.71, 3.91, 100.0),
    )
    lat_s, lon_w, lat_n, lon_e = coarse(43.62, 3.93, 100.0)
    check(
        "the box is centred on the grid, not on the person",
        near((lat_s + lat_n) / 2, 43.6, 1e-6) and near((lon_w + lon_e) / 2, 3.9, 1e-6),
        f"centre {(lat_s + lat_n) / 2}/{(lon_w + lon_e) / 2}",
    )
    ex = exact(43.62, 3.93, 100.0)
    check(
        "and only slightly larger than the exact one",
        (lat_n - lat_s) - (ex[2] - ex[0]) <= 0.1 + 1e-6
        and (lon_e - lon_w) - (ex[3] - ex[1]) <= 0.12,
        f"lat +{(lat_n - lat_s) - (ex[2] - ex[0]):.4f} "
        f"lon +{(lon_e - lon_w) - (ex[3] - ex[1]):.4f}",
    )


def test_search_centre() -> None:
    """Where an entry searches, when it follows someone and when it does not."""
    print("search centre")
    fixed = api.SearchCentre(43.60, 3.90, "Europe")
    check("a fixed centre reports the configured point", fixed.source == "configured")
    check("a fixed centre ignores positions", fixed.update(48.85, 2.35) is False)
    check(
        "and stays exactly where it was",
        (fixed.latitude, fixed.longitude, fixed.region) == (43.60, 3.90, "Europe"),
    )
    check(
        "a fixed centre keeps today's exact box",
        fixed.bbox(100.0) == api.bbox_around(43.60, 3.90, 100.0),
    )

    centre = api.SearchCentre(43.60, 3.90, "Europe", following=True)
    check("before any fix it is the configured point", centre.source == "configured")
    check(
        "no position before any fix stays 'configured', not 'last_known'",
        centre.update(None, None) is False and centre.source == "configured",
    )
    check("a usable position is adopted", centre.update(48.85, 2.35) is True)
    check(
        "the centre is then the entity's position",
        (centre.latitude, centre.longitude, centre.source) == (48.85, 2.35, "entity"),
    )
    check(
        "a followed centre asks for the coarse box",
        centre.bbox(100.0) == api.coarse_bbox_around(48.85, 2.35, 100.0),
    )
    check("numeric strings are accepted", centre.update("48.86", "2.36") is True)
    check("and parsed", near(centre.latitude, 48.86, 1e-9))

    for label, lat, lon in (
        ("missing coordinates", None, None),
        ("half a position", 48.0, None),
        ("text", "unknown", "unknown"),
        ("NaN", float("nan"), 2.0),
        ("infinity", 48.0, float("inf")),
        ("a latitude off the globe", 123.0, 2.0),
        ("a longitude off the globe", 48.0, 512.0),
        ("a point no FIRMS region covers", 72.0, -40.0),
    ):
        applied = centre.update(lat, lon)
        check(
            f"{label} keeps the last position",
            applied is False
            and near(centre.latitude, 48.86, 1e-9)
            and near(centre.longitude, 2.36, 1e-9)
            and centre.region == "Europe",
            f"got {centre.latitude}/{centre.longitude} {centre.region}",
        )
        check(f"{label} reads as 'last_known'", centre.source == "last_known")

    check(
        "asking whether a position would be adopted changes nothing",
        centre.accepts(43.60, 3.90) is True
        and centre.accepts(72.0, -40.0) is False
        and centre.accepts(None, None) is False
        and centre.source == "last_known"
        and near(centre.latitude, 48.86, 1e-9),
    )
    check("a fixed centre accepts nothing", fixed.accepts(48.85, 2.35) is False)
    check("a new fix recovers", centre.update(43.60, 3.90) and centre.source == "entity")
    # Marrakesh lies south of Europe's extent: only the African service has it.
    check("crossing into another service is a usable position", centre.update(31.6, -8.0))
    check(
        "the region follows",
        centre.region == "Northern_and_Central_Africa",
        f"got {centre.region}",
    )
    check("and comes back", centre.update(43.60, 3.90) and centre.region == "Europe")


async def test_firms_region_switch() -> None:
    """A client can be pointed at another regional service between fetches."""
    print("firms region switch")
    client = api.FirmsClient(object(), "k", "Europe")
    client.set_region("Northern_and_Central_Africa")
    check("the region is replaced", client.region == "Northern_and_Central_Africa")


# --- FIRMS parsing --------------------------------------------------------
# --- regions --------------------------------------------------------------
def test_regions() -> None:
    """Which FIRMS service serves a point follows from the point."""
    print("regions")
    where = api.region_for
    check("southern France is Europe", where(43.60, 3.90) == "Europe")
    check("Thessaloniki is Europe", where(40.54, 23.01) == "Europe")
    check(
        "California is the contiguous USA",
        where(38.5, -121.5) == "USA_contiguous_and_Hawaii",
    )
    check("Tokyo is Russia_Asia", where(35.7, 139.7) == "Russia_Asia")
    check("Sydney is Australia_NewZealand", where(-33.9, 151.2) == "Australia_NewZealand")
    check(
        "Nairobi is Northern_and_Central_Africa",
        where(-1.3, 36.8) == "Northern_and_Central_Africa",
    )
    # Istanbul lies in Europe and in Russia_Asia at once: 6 degrees inside
    # Europe's eastern edge, 3 inside Russia_Asia's western one.
    check("an overlap goes to whichever the point is deeper inside", where(41.0, 29.0) == "Europe")
    # Greenland falls between Canada's eastern edge and Europe's western one.
    check("an uncovered spot is None, not a guess", where(72.0, -40.0) is None)
    check("open ocean is None too", where(0.0, -150.0) is None)
    check(
        "the name that returned HTTP 400 is gone",
        "Russia_and_Asia" not in api.REGION_BOUNDS,
    )
    check(
        "every extent is a sane box",
        all(
            w < e and s < n and -180 <= w and e <= 180 and -90 <= s and n <= 90
            for w, s, e, n in api.REGION_BOUNDS.values()
        ),
    )


def test_retired_satellites() -> None:
    """Suomi NPP stopped delivering on 2026-11-02 and is gone everywhere.

    Its WFS layers still answer, with zero features in every region, so
    nothing about a fetch gives it away. What would: a selector offering it,
    an overpass that yields no data, or an entry left with no satellite at all.
    """
    print("retired satellites")
    supported = api.supported_satellites
    default = const.DEFAULT_SATELLITES
    check("Suomi NPP is not offered any more", "snpp" not in api.SATELLITES)
    check(
        "every default is on offer",
        bool(default) and set(default) <= set(api.SATELLITES),
        f"got {default}",
    )
    check(
        "passes are predicted for exactly the satellites on offer",
        set(api.ORBIT_SATELLITES) == set(api.SATELLITES),
        f"got {set(api.ORBIT_SATELLITES) ^ set(api.SATELLITES)}",
    )
    check(
        "an entry on the old default keeps the two that deliver",
        supported(["noaa20", "noaa21", "snpp"], default) == ["noaa20", "noaa21"],
    )
    check(
        "an entry on Suomi NPP alone moves to the defaults",
        supported(["snpp"], default) == default,
    )
    check(
        "nothing the user left out is added while something remains",
        supported(["snpp", "modis"], default) == ["modis"],
    )
    check(
        "a selection without retired satellites is left alone",
        supported(["modis", "noaa21"], default) == ["modis", "noaa21"],
    )
    # Terra stopped on 2026-12-01. It shared the MODIS layer with Aqua, so the
    # layer keeps delivering and only the spacecraft behind it changed.
    spacecraft = {s.key for group in api.ORBIT_SATELLITES.values() for s in group}
    check("no pass is predicted for Terra", "terra" not in spacecraft, f"got {spacecraft}")
    check("the selector does not promise Terra", "Terra" not in api.SATELLITES["modis"])
    check("MODIS itself stays on offer, for Aqua", "Aqua" in api.SATELLITES["modis"])


def test_confidence() -> None:
    """VIIRS letters and MODIS percentages collapse onto one scale."""
    print("confidence")
    check("VIIRS 'h' is high", api.normalize_confidence("h") == "high")
    check("VIIRS 'nominal' is nominal", api.normalize_confidence("nominal") == "nominal")
    check("MODIS 95 is high", api.normalize_confidence(95) == "high")
    check("MODIS 50 is nominal", api.normalize_confidence(50) == "nominal")
    check("MODIS 10 is low", api.normalize_confidence(10) == "low")
    check("numeric string is parsed", api.normalize_confidence("85") == "high")
    check("None stays None", api.normalize_confidence(None) is None)
    check("garbage stays None", api.normalize_confidence("banana") is None)


def test_intensity() -> None:
    """FRP falls into four absolute bands, boundaries included."""
    print("intensity")
    band = api.intensity_for_frp
    check("100 MW is extreme", band(100.0) == "extreme")
    check("above 100 stays extreme", band(4321.0) == "extreme")
    check("50 MW is high", band(50.0) == "high")
    check("just under 100 is high", band(99.9) == "high")
    check("10 MW is moderate", band(10.0) == "moderate")
    check("just under 50 is moderate", band(49.9) == "moderate")
    check("under 10 is low", band(9.9) == "low")
    check("zero is low, not missing", band(0.0) == "low")
    check("no reading is None, not a band", band(None) is None)
    # Every band must have a picture, or a fire silently loses its marker.
    labels = {label for _, label in api.FRP_BANDS}
    check("bands and labels line up", labels == {"extreme", "high", "moderate", "low"})


def test_ignore_zones() -> None:
    """Detections inside a user zone are dropped; broken zones are ignored."""
    print("ignore zones")
    inside = api.in_ignored_zone
    zone = {"latitude": 43.60, "longitude": 3.90, "radius": 1000, "name": "Plant"}
    check("a detection at the centre is inside", inside(43.60, 3.90, [zone]))
    # ~700 m north, still within a 1 km radius.
    check("a detection 700 m away is inside", inside(43.6063, 3.90, [zone]))
    # ~2.2 km north, well outside.
    check("a detection 2 km away is outside", not inside(43.62, 3.90, [zone]))
    check("no zones means nothing is ignored", not inside(43.60, 3.90, []))
    check("None instead of a list is safe", not inside(43.60, 3.90, None))

    far = {"latitude": 0.0, "longitude": 0.0, "radius": 1000, "name": "Elsewhere"}
    check("any matching zone is enough", inside(43.60, 3.90, [far, zone]))

    # A half-written zone must not take an update down or swallow everything.
    broken = [
        {"latitude": 43.60, "name": "no longitude"},
        {"latitude": "x", "longitude": "y", "radius": 1000},
        {"latitude": 43.60, "longitude": 3.90, "radius": None},
    ]
    check("a malformed zone is skipped, not fatal", not inside(43.60, 3.90, broken))
    check("and does not stop a valid one", inside(43.60, 3.90, [*broken, zone]))


def test_persistent_sources() -> None:
    """A learned source is hidden; anything brighter than it still shows.

    The numbers mirror the calibration this rule came from: an industrial cell
    is recognised by a long calendar span, and the brightness test is relative
    to the cell's own history rather than to any megawatt constant.
    """
    print("persistent sources")
    today = date(2026, 7, 31)

    key = api.source_cell_key
    check(
        "neighbouring points share a cell",
        key(43.6000, 3.9000) == key(43.6002, 3.9002),
    )
    check(
        "points 3 km apart do not",
        key(43.6000, 3.9000) != key(43.6300, 3.9000),
    )

    # A week of activity is not a source, however busy.
    young = api.PersistentSources()
    young.record(
        [(43.60, 3.90, 5.0, f"2026-07-{day:02d}") for day in range(20, 28)], today
    )
    check("a week of detections is not a source", not young.is_suppressed(43.60, 3.90, 5.0))

    # Spread the same handful of days across three months instead.
    sources = api.PersistentSources()
    plant_days = ["2026-05-02", "2026-05-20", "2026-06-11", "2026-06-30", "2026-07-24"]
    sources.record([(43.60, 3.90, 10.0, d) for d in plant_days], today)
    check("five days across 60+ is a source", sources.is_suppressed(43.60, 3.90, 10.0))
    check("a routine detection is suppressed", sources.is_suppressed(43.60, 3.90, 25.0))
    # Baseline is 10 MW, so the ceiling sits at 30 MW.
    check("one just over the ceiling is shown", not sources.is_suppressed(43.60, 3.90, 31.0))
    check(
        "the Bordeaux case: 168 MW on a 10 MW source is shown",
        not sources.is_suppressed(43.60, 3.90, 168.5),
    )
    check("a cell with no history is untouched", not sources.is_suppressed(1.0, 1.0, 1.0))

    # One busy day cannot raise the baseline: the day contributes its peak and
    # nothing more, which is what keeps a fire from teaching the cell to hide it.
    loud = api.PersistentSources()
    loud.record(
        [(43.60, 3.90, 10.0, d) for d in plant_days]
        + [(43.60, 3.90, 400.0, "2026-07-26") for _ in range(300)],
        today,
    )
    check("300 detections in one day do not move the median",
          loud.is_suppressed(43.60, 3.90, 25.0))
    check("and that day's own fire still shows",
          not loud.is_suppressed(43.60, 3.90, 400.0))

    # A cell whose readings are all zero must not end up with a zero ceiling.
    quiet = api.PersistentSources()
    quiet.record([(43.60, 3.90, 0.0, d) for d in plant_days], today)
    check("a zero baseline still suppresses its own zeroes",
          quiet.is_suppressed(43.60, 3.90, 0.0))
    check("but not a real fire on top of it",
          not quiet.is_suppressed(43.60, 3.90, 500.0))

    # Ageing out: nothing recorded for long enough and the span collapses.
    aged = api.PersistentSources()
    aged.record([(43.60, 3.90, 10.0, d) for d in plant_days], date(2027, 1, 1))
    check("a source that stopped ages out of the window",
          not aged.is_suppressed(43.60, 3.90, 10.0))

    restored = api.PersistentSources.from_dict(sources.as_dict())
    check("the store round-trips the decision",
          restored.is_suppressed(43.60, 3.90, 10.0)
          and not restored.is_suppressed(43.60, 3.90, 168.5))
    check("a malformed store does not raise",
          api.PersistentSources.from_dict({"bogus": {}, "x:y": {"a": 1}}).tracked_cells
          == 0)
    check("None instead of a store is safe",
          api.PersistentSources.from_dict(None).tracked_cells == 0)
    check("a detection with no date is skipped",
          api.PersistentSources().record([(43.6, 3.9, 5.0, "")], today) is None)


def test_clustering() -> None:
    """Detections of the same fire collapse into one cluster."""
    print("clustering")
    h = api.FirmsHotspot
    # Two detections 300 m apart plus one 5 km away.
    points = [
        (h(latitude=43.600, longitude=3.900, satellite="noaa20", frp=12.0, confidence="nominal"), 5.0),
        (h(latitude=43.602, longitude=3.901, satellite="snpp", frp=30.0, confidence="high"), 5.1),
        (h(latitude=43.650, longitude=3.900, satellite="noaa20", frp=4.0, confidence="low"), 9.0),
    ]
    clusters = api.cluster_hotspots(points, 1.0, (43.5, 3.9))
    check("three detections become two fires", len(clusters) == 2, f"got {len(clusters)}")
    first = clusters[0]
    check("merged cluster counts both detections", first.detections == 2)
    check("merged cluster keeps both satellites", first.satellites == ["noaa20", "snpp"])
    check("merged cluster keeps the strongest FRP", near(first.frp, 30.0))
    check("merged cluster keeps the best confidence", first.confidence == "high")
    check("clusters are sorted by distance", clusters[0].distance_km <= clusters[1].distance_km)
    check("cluster carries a bearing", first.bearing is not None)
    check("cluster carries a compass direction", first.direction in api.CARDINALS)

    # Two fires that round to the same 0.01 degree id must stay distinguishable.
    same_id = [
        (h(latitude=44.0000, longitude=4.0000, satellite="noaa20", frp=9.0), 1.0),
        (h(latitude=44.0010, longitude=4.0010, satellite="noaa20", frp=8.0), 1.2),
    ]
    collided = api.cluster_hotspots(same_id, 0.05, (44.0, 4.0))
    check("colliding ids stay unique", len({c.id for c in collided}) == len(collided))

    check("no detections means no clusters", api.cluster_hotspots([], 1.0, (0, 0)) == [])


def test_field_fire_rule() -> None:
    """Small daytime fires on cropland, and everything that keeps one visible."""
    print("field fires: rule")
    check("13:30 UTC at 3.9 E is day", api.is_daytime("2026-11-21T13:30:00Z", 3.9) is True)
    check("01:30 UTC at 3.9 E is night", api.is_daytime("2026-11-21T01:30:00Z", 3.9) is False)
    check("01:30 UTC at 170 E is day", api.is_daytime("2026-11-21T01:30:00Z", 170.0) is True)
    check("no time is unknown", api.is_daytime(None, 3.9) is None)
    # The shape _parse_feature() actually stores, built from acq_date and
    # acq_time. The ISO form above is what a future FIRMS field would carry.
    check("the stored format reads as day", api.is_daytime("2026-11-21 13:30 UTC", 3.9) is True)
    check("the stored format reads as night", api.is_daytime("2026-11-21 01:30 UTC", 3.9) is False)
    check("garbage is unknown", api.is_daytime("yesterday", 3.9) is None)

    def spot(frp, when="2026-11-21 13:30 UTC", sat="noaa21", dlat=0.0):
        return (
            api.FirmsHotspot(43.70 + dlat, 4.20, sat, frp=frp, acq_datetime=when),
            31.0,
        )

    def one(spots):
        return api.cluster_hotspots(spots, 1.0, (43.60, 3.90))[0]

    small = one([spot(4.2), spot(3.0, dlat=0.003)])
    check("small daytime fire on cropland is a field fire", api.is_field_fire(small, True))
    check("same fire off cropland is not", not api.is_field_fire(small, False))
    check("15 MW is not below 15", not api.is_field_fire(one([spot(15.0)]), True))
    check("14.9 MW is", api.is_field_fire(one([spot(14.9)]), True))
    check(
        "a night detection keeps it visible",
        not api.is_field_fire(
            one([spot(4.2), spot(3.0, when="2026-11-22 01:30 UTC")]), True
        ),
    )
    four = one([spot(4.0, dlat=d) for d in (0.0, 0.002, 0.004, 0.006)])
    check("four detections in one overpass keep it visible", not api.is_field_fire(four, True))
    twice = one(
        [
            spot(4.0),
            spot(3.0, dlat=0.002),
            spot(4.0, sat="noaa20", when="2026-11-21 12:40 UTC"),
            spot(3.0, sat="noaa20", when="2026-11-21 12:40 UTC", dlat=0.002),
        ]
    )
    check("two per overpass, seen twice, is still a field fire", api.is_field_fire(twice, True))
    check("missing FRP keeps it visible", not api.is_field_fire(one([spot(None)]), True))
    check(
        "one member without FRP keeps it visible",
        not api.is_field_fire(one([spot(4.0), spot(None, dlat=0.002)]), True),
    )
    check("missing time keeps it visible", not api.is_field_fire(one([spot(4.2, when=None)]), True))
    close = api.cluster_hotspots(
        [
            (
                api.FirmsHotspot(
                    43.61, 3.91, "noaa21", frp=4.2, acq_datetime="2026-11-21 13:30 UTC"
                ),
                1.4,
            )
        ],
        1.0,
        (43.60, 3.90),
    )[0]
    check("closer than 10 km is never a field fire", not api.is_field_fire(close, True))


def test_field_fire_line_and_missing_time() -> None:
    """Review findings: a fire line must not be hidden in pieces, nor a timeless detection."""
    print("field fires: fire lines and missing times")
    origin = (43.60, 3.90)

    def line(n, step_deg, strongest=0, sat="noaa21", minute=30):
        # A row of pixels running north; `strongest` picks which one leads.
        return [
            (
                api.FirmsHotspot(
                    43.70 + i * step_deg,
                    4.20,
                    sat,
                    frp=6.0 if i == strongest else 4.0,
                    acq_datetime=f"2026-11-21 13:{minute:02d} UTC",
                ),
                31.0 + i * step_deg * 111.0,
            )
            for i in range(n)
        ]

    def hidden_of(spots):
        clusters = api.cluster_hotspots(spots, 1.0, origin)
        _, hidden = api.split_field_fires(clusters, {c.id: True for c in clusters})
        return len(clusters), len(hidden)

    # VIIRS pixels are 375 m apart: 0.0034 degrees of latitude.
    for n, lead in ((8, 0), (12, 0), (8, 4)):
        count, hidden = hidden_of(line(n, 0.0034, lead))
        check(f"a line of {n} VIIRS pixels (strongest #{lead}) is not hidden", hidden == 0, f"{hidden} of {count} clusters hidden")
    count, hidden = hidden_of(line(6, 0.010))
    check("six MODIS pixels 1.1 km apart are not hidden", hidden == 0, f"{hidden} of {count}")
    count, hidden = hidden_of(line(3, 0.0034))
    check("three pixels in a row still are a field fire", (count, hidden) == (1, 1), f"{hidden} of {count}")

    # One pass can straddle a minute boundary.
    spots = line(3, 0.0034, minute=30) + [
        (api.FirmsHotspot(43.70 + i * 0.0034, 4.203, "noaa21", frp=4.0, acq_datetime="2026-11-21 13:31 UTC"), 31.0)
        for i in range(2)
    ]
    count, hidden = hidden_of(spots)
    check("five pixels across a minute boundary are one pass", hidden == 0, f"{hidden} of {count}")

    # Two separate small burns 5 km apart stay two field fires.
    far = line(2, 0.0034) + [
        (api.FirmsHotspot(43.75, 4.20, "noaa21", frp=4.0, acq_datetime="2026-11-21 13:30 UTC"), 35.0),
        (api.FirmsHotspot(43.7534, 4.20, "noaa21", frp=4.0, acq_datetime="2026-11-21 13:30 UTC"), 35.3),
    ]
    check("two small burns 5 km apart are both field fires", hidden_of(far) == (2, 2), f"{hidden_of(far)}")

    # A date without a time of day is not a daytime detection.
    check("a bare date is unknown, not midnight", api.is_daytime("2026-11-21", 135.0) is None)
    feature = {
        "geometry": {"coordinates": [135.0, -30.0]},
        "properties": {"acq_date": "2026-11-21", "frp": 4.0, "confidence": "n"},
    }
    parsed = api.FirmsClient._parse_feature(feature, "noaa21")
    check("a feature without acq_time gets no invented time", parsed is not None and "00:00" not in (parsed.acq_datetime or ""), f"{parsed and parsed.acq_datetime!r}")
    check("and is therefore never daytime", api.is_daytime(parsed.acq_datetime, parsed.longitude) is None)
    feature["properties"]["acq_time"] = "0"
    parsed = api.FirmsClient._parse_feature(feature, "noaa21")
    check("a real midnight pass keeps its time", parsed.acq_datetime == "2026-11-21 00:00 UTC", f"{parsed.acq_datetime!r}")
    check("and midnight UTC at 135 E is day", api.is_daytime(parsed.acq_datetime, 135.0) is True)


def test_hidden_fire_keeps_its_id() -> None:
    """A field fire that grows comes back as the fire it was, not as a new one."""
    print("field fires: hiding and coming back")
    origin = (43.60, 3.90)

    def at(lat, lon, frp, when, dist=31.0):
        return (api.FirmsHotspot(lat, lon, "noaa21", frp=frp, acq_datetime=when), dist)

    day1 = api.cluster_hotspots(
        [
            at(43.700, 4.200, 4.0, "2026-11-21 13:30 UTC"),
            at(43.900, 4.600, 4.0, "2026-11-21 13:30 UTC", 65.0),
        ],
        1.0,
        origin,
    )
    field, forest = day1
    visible, hidden = api.split_field_fires(day1, {field.id: True, forest.id: False})
    check("the fire on cropland is hidden", [c.id for c in hidden] == [field.id])
    check("the other one stays", [c.id for c in visible] == [forest.id])
    visible, hidden = api.split_field_fires(day1, {})
    check("without a grid answer nothing is hidden", len(visible) == 2 and not hidden)
    visible, hidden = api.split_field_fires([], {})
    check("no fires, nothing to split", visible == [] and hidden == [])

    # The coordinator hands ALL of yesterday's clusters to the next cycle,
    # hidden ones included. That is what this pins: were the hidden fire left
    # out, it would come back under a fresh id and as a brand-new entity.
    day2 = api.cluster_hotspots(
        [at(43.702, 4.203, 60.0, "2026-11-22 01:30 UTC", 31.2)], 1.0, origin, day1
    )
    visible, hidden = api.split_field_fires(day2, {day2[0].id: True})
    check("grown and burning at night it is visible", len(visible) == 1 and not hidden)
    check("and it kept its id", day2[0].id == field.id, f"{day2[0].id} vs {field.id}")


def test_id_carry_over() -> None:
    """A fire keeps its id while its centroid drifts."""
    print("id carry-over")
    h = api.FirmsHotspot
    origin = (43.5, 3.9)

    def one(lat: float, lon: float, frp: float = 10.0, dist: float = 5.0):
        return [(h(latitude=lat, longitude=lon, satellite="noaa20", frp=frp), dist)]

    # 43.604 rounds to 43.60, 43.606 to 43.61: the exact grid line that used to
    # destroy the entity and build a new one.
    first = api.cluster_hotspots(one(43.604, 3.900), 1.0, origin)
    drifted = api.cluster_hotspots(one(43.606, 3.900), 1.0, origin, first)
    check("the drifting centroid would change the raw id",
          api.cluster_hotspots(one(43.606, 3.900), 1.0, origin)[0].id != first[0].id)
    check("but the id is carried over instead", drifted[0].id == first[0].id,
          f"{first[0].id} -> {drifted[0].id}")

    # Far enough away that it is a different fire, not the same one moving.
    moved_far = api.cluster_hotspots(one(43.900, 3.900), 1.0, origin, first)
    check("a fire beyond the radius gets a fresh id", moved_far[0].id != first[0].id)

    # Two neighbours ~1.1 km apart: each must keep its own id, not swap.
    pair = [
        (h(latitude=44.000, longitude=4.000, satellite="noaa20", frp=20.0), 5.0),
        (h(latitude=44.010, longitude=4.000, satellite="noaa20", frp=10.0), 6.0),
    ]
    base = api.cluster_hotspots(pair, 0.6, origin)
    check("two neighbours are two fires", len(base) == 2)
    nudged = [
        (h(latitude=44.001, longitude=4.000, satellite="noaa20", frp=20.0), 5.0),
        (h(latitude=44.011, longitude=4.000, satellite="noaa20", frp=10.0), 6.0),
    ]
    after = api.cluster_hotspots(nudged, 0.6, origin, base)
    by_lat = {round(c.latitude, 3): c.id for c in after}
    check("the near neighbour keeps its own id", by_lat[44.001] == base[0].id)
    check("the far neighbour keeps its own id", by_lat[44.011] == base[1].id)
    check("no id is handed out twice", len({c.id for c in after}) == 2)

    # A newcomer next to a survivor must not inherit anything.
    grown = api.cluster_hotspots(
        one(43.604, 3.900) + [(h(latitude=43.700, longitude=3.900, satellite="snpp", frp=5.0), 7.0)],
        1.0, origin, first,
    )
    check("the survivor keeps its id", first[0].id in {c.id for c in grown})
    check("the newcomer gets its own", len({c.id for c in grown}) == 2)

    # An id belonging to a fire that went out must not be reused.
    gone = api.cluster_hotspots(one(43.700, 3.900, dist=7.0), 1.0, origin, first)
    check("a fire that went out does not donate its id", gone[0].id != first[0].id)

    # Without a previous cycle nothing changes -- the pre-0.4.0 behaviour.
    check("no previous set means ids are derived as before",
          api.cluster_hotspots(one(43.606, 3.900), 1.0, origin)[0].id == "43.61/3.90")

    # Carried ids win over freshly derived ones when they collide.
    collide_before = api.cluster_hotspots(one(44.0000, 4.0000), 1.0, origin)
    collide_after = api.cluster_hotspots(
        [
            (h(latitude=44.0010, longitude=4.0000, satellite="noaa20", frp=20.0), 5.0),
            (h(latitude=44.0040, longitude=4.0000, satellite="snpp", frp=1.0), 9.0),
        ],
        0.2, origin, collide_before,
    )
    check("a carried id is never renamed",
          collide_before[0].id in {c.id for c in collide_after})
    check("the colliding newcomer is the one suffixed",
          len({c.id for c in collide_after}) == 2)


# --- met.no parsing -------------------------------------------------------
def test_parse_wind() -> None:
    """Wind is read from the forecast step closest to the moment asked."""
    print("parse_wind")
    wind = api.parse_wind(FIXTURE, RECORDED_AT)
    check("wind is found in the recorded payload", wind is not None)
    # 12:59 is one minute from the 13:00 step and 59 from the 12:00 one.
    check("closest step wins, not timeseries[0]", wind.time == "2026-07-27T13:00:00Z")
    check("wind bearing comes from wind_from_direction", near(wind.bearing, 333.7))
    check("wind speed comes through in m/s", near(wind.speed, 5.0))

    # The sensor renders this bearing as a compass point next to the degrees.
    check("wind bearing maps onto a compass point", api.cardinal(wind.bearing) == "NNW")

    earlier = api.parse_wind(FIXTURE, datetime(2026, 7, 27, 12, 5, tzinfo=UTC))
    check("earlier ask picks the earlier step", earlier.time == "2026-07-27T12:00:00Z")

    stale = api.parse_wind(FIXTURE, RECORDED_AT + timedelta(days=2))
    check("a forecast that no longer covers now returns None", stale is None)

    check("empty payload returns None", api.parse_wind({}, RECORDED_AT) is None)
    check("garbage payload returns None", api.parse_wind({"properties": 7}, RECORDED_AT) is None)
    check(
        "a step without wind returns None",
        api.parse_wind(
            {"properties": {"timeseries": [{"time": "2026-07-27T13:00:00Z", "data": {}}]}},
            RECORDED_AT,
        )
        is None,
    )
    check(
        "an unparsable timestamp is skipped, not fatal",
        api.parse_wind(
            {
                "properties": {
                    "timeseries": [
                        {"time": "not a time", "data": {}},
                        FIXTURE["properties"]["timeseries"][1],
                    ]
                }
            },
            RECORDED_AT,
        )
        is not None,
    )


# --- clients --------------------------------------------------------------
class FakeResponse:
    """Just enough of an aiohttp response for the client."""

    def __init__(self, status: int, body: str = "", headers: dict | None = None) -> None:
        self.status = status
        self._body = body
        self.headers = headers or {}

    async def text(self) -> str:
        return self._body


class FakeSession:
    """Hands out canned responses and records what was asked for."""

    def __init__(self, *responses) -> None:
        self._responses = list(responses)
        self.calls: list[dict] = []

    async def get(self, url, params=None, headers=None):
        self.calls.append({"url": url, "params": params, "headers": headers})
        if not self._responses:
            raise AssertionError("client made more requests than the test expected")
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


BODY = json.dumps(FIXTURE)
UA = "ha-nasa-firms/0.3.0 github.com/bangboomben/ha-nasa-firms"


def ok_response(
    expires: str = "Mon, 27 Jul 2026 13:29:37 GMT",
    last_modified: str = "Mon, 27 Jul 2026 12:59:07 GMT",
) -> FakeResponse:
    """A 200 with the caching headers met.no really sends."""
    return FakeResponse(
        200,
        BODY,
        {"Expires": expires, "Last-Modified": last_modified},
    )


async def test_firms_client_failures() -> None:
    """FIRMS failure paths carry a message a person can act on.

    satellite_errors publishes these strings verbatim, and the timeout case
    is the one that actually happens: three real occurrences in a week on the
    live instance, every one reading "FIRMS request failed: " with nothing
    after the colon, because str() of a TimeoutError is empty.
    """
    print("FIRMS client: failures")
    bbox = (43.0, 3.0, 44.0, 4.0)

    session = FakeSession(TimeoutError())
    client = api.FirmsClient(session, "key", "Europe")
    try:
        await client.fetch("noaa20", api.WINDOW_24H, bbox)
        check("timeout raises FirmsError", False, "no exception")
    except api.FirmsError as err:
        check("timeout raises FirmsError", True)
        check("and the message says so", "timed out" in str(err), f"got {err!r}")
    # Only rejections hop hosts; an outage must not double the wait.
    check("a timeout does not try the second host", len(session.calls) == 1)

    client = api.FirmsClient(
        FakeSession(_ClientError("connection reset")), "key", "Europe"
    )
    try:
        await client.fetch("noaa20", api.WINDOW_24H, bbox)
        check("connection error raises FirmsError", False, "no exception")
    except api.FirmsError as err:
        check("connection error raises FirmsError", True)
        check("keeping the error's own text", "connection reset" in str(err))

    client = api.FirmsClient(FakeSession(FakeResponse(500, "boom", {})), "key", "Europe")
    try:
        await client.fetch("noaa20", api.WINDOW_24H, bbox)
        check("HTTP 500 raises FirmsError", False, "no exception")
    except api.FirmsError as err:
        check("HTTP 500 raises FirmsError", True)
        check("naming the status", "500" in str(err))

    # FirmsRefusedError subclasses FirmsError, so getting the plain kind here
    # would never lead to a new key being asked for. A refusal only counts
    # once both hosts said no — the fallback itself is test_firms_host_fallback.
    client = api.FirmsClient(
        FakeSession(FakeResponse(403, "denied", {}), FakeResponse(403, "denied", {})),
        "key",
        "Europe",
    )
    try:
        await client.fetch("noaa20", api.WINDOW_24H, bbox)
        check("HTTP 403 from both hosts raises FirmsRefusedError", False, "no exception")
    except api.FirmsRefusedError as err:
        check("HTTP 403 from both hosts raises FirmsRefusedError", True)
        check(
            "naming both hosts and NASA's answer",
            "firms.modaps" in str(err)
            and "firms2.modaps" in str(err)
            and "denied" in str(err),
            f"got {err!r}",
        )
        check(
            "and that a used-up limit reads the same",
            "transaction limit" in str(err),
            f"got {err!r}",
        )
    except api.FirmsError as err:
        check("HTTP 403 from both hosts raises FirmsRefusedError", False, f"got FirmsError: {err}")


async def test_firms_refusal_is_not_a_verdict() -> None:
    """A refused MAP_KEY is not known to be a bad one.

    Recorded on 2026-12-14. A key that had been fetching all morning drew
    this from both hosts once its transaction limit was used up, and a key
    that was never registered draws the same status and the same sentence.
    The client cannot tell them apart, so it must not behave as if it could:
    whichever host knows the key is still the one to ask next time.
    """
    print("FIRMS client: a refusal is not a verdict")
    bbox = (43.0, 3.0, 44.0, 4.0)
    empty = json.dumps({"type": "FeatureCollection", "features": []})
    limit = FakeResponse(403, "Exceeding allowed transaction limit.", {})

    session = FakeSession(
        FakeResponse(403, "Exceeding allowed transaction limit.", {}),  # firms
        FakeResponse(200, empty, {}),  # firms2 knows the key
        limit,  # firms2, limit used up
        limit,  # firms never knew it and says the same
        FakeResponse(200, empty, {}),  # firms2, ten minutes later
    )
    client = api.FirmsClient(session, "key", "Europe")
    await client.fetch("noaa20", api.WINDOW_24H, bbox)
    try:
        await client.fetch("noaa20", api.WINDOW_24H, bbox)
        check("a used-up limit raises FirmsRefusedError", False, "no exception")
    except api.FirmsRefusedError as err:
        check("a used-up limit raises FirmsRefusedError", True)
        check("quoting NASA's sentence", "transaction limit" in str(err), f"got {err!r}")
    except api.FirmsError as err:
        check("a used-up limit raises FirmsRefusedError", False, f"got {err!r}")
    check(
        "the host that knows the key was asked first",
        session.calls[2]["url"].startswith("https://firms2.modaps"),
        f"got {session.calls[2]['url']}",
    )
    result = await client.fetch("noaa20", api.WINDOW_24H, bbox)
    check("the next cycle fetches again", result == [])
    check(
        "from the host that knows the key, in one request",
        len(session.calls) == 5
        and session.calls[4]["url"].startswith("https://firms2.modaps"),
        f"got {[c['url'][:22] for c in session.calls]}",
    )


def test_key_refusals() -> None:
    """How long a refusal may last before it stops looking like a used-up limit.

    One answer cannot separate a bad key from a spent limit; time can. The
    limit is counted over ten minutes, so a refusal that is still there an
    hour later is no longer that — and a key that works again clears it.
    """
    print("FIRMS client: how long a refusal may last")
    start = datetime(2026, 12, 14, 10, 47, tzinfo=UTC)
    grace = api.KEY_REFUSAL_GRACE
    cycle = const.UPDATE_INTERVAL

    def poll(watch, *minutes, key="a"):
        """Refuse the key at each of these minutes; the last verdict counts."""
        return [watch.refused(key, start + timedelta(minutes=m)) for m in minutes][-1]

    watch = api.KeyRefusals()
    check("the first refusal is not a reason to ask for a key", not poll(watch, 0))
    check("nor is one a quarter of an hour later", not poll(watch, 15))
    poll(watch, 30, 45)
    check(
        "nor just short of the grace period",
        not watch.refused("a", start + grace - timedelta(seconds=1)),
    )
    check("once it has lasted that long, it is", watch.refused("a", start + grace))
    check("and stays one", watch.refused("a", start + grace + cycle))
    check("another key has its own clock", not watch.refused("b", start + grace))
    check("a key that works again reports that it was refused", watch.accepted("a"))
    check("but only once", not watch.accepted("a"))
    check("a key that was never refused has nothing to report", not watch.accepted("c"))
    check(
        "after that the clock starts over",
        not watch.refused("a", start + grace + 2 * cycle),
    )
    check(
        "the grace period outlasts FIRMS's counting window several times",
        grace >= 4 * api.FIRMS_LIMIT_WINDOW,
        f"got {grace} against {api.FIRMS_LIMIT_WINDOW}",
    )


def test_key_refusals_with_gaps() -> None:
    """Two refusals with an outage in between are not an hour of refusal.

    While FIRMS cannot be reached nobody learns whether it would still refuse
    the key, so that time proves nothing. A single cycle lost to a timeout is
    the exception: FIRMS has those, and starting over each time would keep a
    key that really is bad from ever being asked about.
    """
    print("FIRMS client: refusals with a gap between them")
    start = datetime(2026, 12, 14, 10, 47, tzinfo=UTC)

    def poll(watch, *minutes):
        return [watch.refused("a", start + timedelta(minutes=m)) for m in minutes]

    watch = api.KeyRefusals()
    poll(watch, 0)
    check("one refusal after a long outage does not ask for a key", poll(watch, 75) == [False])
    check(
        "the hour counts from the refusal after the outage",
        poll(watch, 90, 105, 120, 135) == [False, False, False, True],
    )

    watch = api.KeyRefusals()
    check(
        "one cycle lost to a timeout does not start the hour over",
        poll(watch, 0, 15, 47, 62) == [False, False, False, True],
    )

    watch = api.KeyRefusals()
    check("with the question already asked", poll(watch, 0, 15, 30, 45, 60)[-1])
    poll(watch, 200)
    check("an outage does not keep it from being withdrawn", watch.accepted("a"))

    # The gap is measured in polling intervals, and nothing else ties the two
    # together: poll less often than the gap and the hour would never fill up.
    check(
        "the gap forgives one lost cycle and not two",
        2 * const.UPDATE_INTERVAL + timedelta(minutes=2)
        <= api.KEY_REFUSAL_MAX_GAP
        < 3 * const.UPDATE_INTERVAL,
        f"got {api.KEY_REFUSAL_MAX_GAP} against {const.UPDATE_INTERVAL}",
    )


async def test_firms_host_fallback() -> None:
    """A MAP_KEY rejected by one FIRMS host is retried on the other.

    The two FIRMS hostnames do not accept the same keys (issue #2): a key
    can fetch data on firms2 while firms answers HTTP 403, and the other way
    round. The client must ask the second host before giving up, and then
    keep using the one that said yes.
    """
    print("FIRMS client: host fallback")
    bbox = (43.0, 3.0, 44.0, 4.0)
    empty = json.dumps({"type": "FeatureCollection", "features": []})
    rejected = "MAP_KEY is invalid or your have exceeded your transaction/time limit."

    session = FakeSession(
        FakeResponse(403, rejected, {}),
        FakeResponse(200, empty, {}),
        FakeResponse(200, empty, {}),
    )
    client = api.FirmsClient(session, "key", "Europe")
    result = await client.fetch("noaa20", api.WINDOW_24H, bbox)
    check("a key only the second host knows still fetches", result == [])
    check(
        "the first ask goes to firms",
        session.calls[0]["url"].startswith("https://firms.modaps"),
        f"got {session.calls[0]['url']}",
    )
    check(
        "the rejection is retried on firms2",
        session.calls[1]["url"].startswith("https://firms2.modaps"),
        f"got {session.calls[1]['url']}",
    )

    await client.fetch("noaa20", api.WINDOW_24H, bbox)
    check("the accepting host is remembered", len(session.calls) == 3)
    check(
        "and asked first from then on",
        session.calls[2]["url"].startswith("https://firms2.modaps"),
        f"got {session.calls[2]['url']}",
    )

    # The HTML "invalid MAP_KEY" page is a rejection too, not a parse error.
    session = FakeSession(
        FakeResponse(200, "<html>Invalid MAP_KEY. Register at ...</html>", {}),
        FakeResponse(200, empty, {}),
    )
    client = api.FirmsClient(session, "key", "Europe")
    result = await client.fetch("noaa20", api.WINDOW_24H, bbox)
    check("an HTML rejection also falls through to the second host", result == [])
    check("with exactly one retry", len(session.calls) == 2)


async def test_client_request() -> None:
    """The outgoing request honours the terms of service."""
    print("met.no client: request shape")
    session = FakeSession(ok_response())
    client = api.MetNoClient(session, UA)
    wind = await client.wind_at(43.6012, 3.8987, RECORDED_AT)
    check("wind comes back", wind is not None)
    call = session.calls[0]
    check("hits the compact endpoint", call["url"] == api.METNO_URL)
    check("identifies itself", call["headers"].get("User-Agent") == UA)
    check(
        "no If-Modified-Since on the first request",
        "If-Modified-Since" not in call["headers"],
    )
    check(
        "coordinates are rounded to ~1 km",
        call["params"] == {"lat": "43.6000", "lon": "3.9000"},
        f"got {call['params']}",
    )
    check(
        "coordinates stay within met.no's 4-decimal limit",
        all(len(v.split(".")[1]) <= 4 for v in call["params"].values()),
    )


async def test_client_caching() -> None:
    """Expires is respected, then If-Modified-Since keeps the refresh cheap."""
    print("met.no client: caching")
    session = FakeSession(ok_response(), FakeResponse(304, "", {}))
    client = api.MetNoClient(session, UA)
    await client.wind_at(43.60, 3.90, RECORDED_AT)

    # Same fire, 15 minutes later: still inside the Expires window.
    await client.wind_at(43.60, 3.90, RECORDED_AT + timedelta(minutes=15))
    check("no second request before Expires", len(session.calls) == 1, f"{len(session.calls)} calls")

    # Past Expires: ask again, but conditionally.
    wind = await client.wind_at(43.60, 3.90, RECORDED_AT + timedelta(minutes=45))
    check("refetches once Expires has passed", len(session.calls) == 2)
    check(
        "echoes the stored Last-Modified verbatim",
        session.calls[1]["headers"].get("If-Modified-Since")
        == "Mon, 27 Jul 2026 12:59:07 GMT",
    )
    check("a 304 keeps serving the cached forecast", wind is not None)

    # A second fire is its own request with its own cache entry — it must
    # neither reuse the first fire's forecast nor destroy it.
    session2 = FakeSession(ok_response(), ok_response())
    client2 = api.MetNoClient(session2, UA)
    await client2.wind_at(43.60, 3.90, RECORDED_AT)
    await client2.wind_at(40.54, 23.01, RECORDED_AT)
    check("a second fire is a fresh request", len(session2.calls) == 2)
    check(
        "without the first fire's If-Modified-Since",
        "If-Modified-Since" not in session2.calls[1]["headers"],
    )
    # Returning to either fire inside its Expires window costs nothing —
    # the alternation that made a one-slot cache miss on every call.
    await client2.wind_at(43.60, 3.90, RECORDED_AT + timedelta(minutes=15))
    await client2.wind_at(40.54, 23.01, RECORDED_AT + timedelta(minutes=15))
    check("alternating between fires hits both caches", len(session2.calls) == 2)

    # Past Expires, each fire refreshes with its own Last-Modified.
    session3 = FakeSession(
        ok_response(last_modified="Mon, 27 Jul 2026 12:59:07 GMT"),
        ok_response(last_modified="Mon, 27 Jul 2026 12:41:00 GMT"),
        FakeResponse(304, "", {}),
        FakeResponse(304, "", {}),
    )
    client3 = api.MetNoClient(session3, UA)
    await client3.wind_at(43.60, 3.90, RECORDED_AT)
    await client3.wind_at(40.54, 23.01, RECORDED_AT)
    later = RECORDED_AT + timedelta(minutes=45)
    await client3.wind_at(43.60, 3.90, later)
    await client3.wind_at(40.54, 23.01, later)
    check(
        "each fire refreshes with its own Last-Modified",
        session3.calls[2]["headers"].get("If-Modified-Since")
        == "Mon, 27 Jul 2026 12:59:07 GMT"
        and session3.calls[3]["headers"].get("If-Modified-Since")
        == "Mon, 27 Jul 2026 12:41:00 GMT",
    )


async def test_client_cache_bounds() -> None:
    """The cache is bounded, and recency decides who falls out."""
    print("met.no client: cache bounds")
    size = api.WEATHER_CACHE_SIZE
    session = FakeSession(*[ok_response() for _ in range(size + 2)])
    client = api.MetNoClient(session, UA)

    # Fill every slot with distinct coordinates.
    for i in range(size):
        await client.wind_at(40.0 + i, 3.90, RECORDED_AT)
    check("filling the cache is one request per point", len(session.calls) == size)

    # Touch the oldest entry so it becomes the newest...
    await client.wind_at(40.0, 3.90, RECORDED_AT + timedelta(minutes=5))
    check("a cache hit costs no request", len(session.calls) == size)

    # ...then overflow the cache by one.
    await client.wind_at(40.0 + size, 3.90, RECORDED_AT + timedelta(minutes=5))
    check("one past the cap is a fresh request", len(session.calls) == size + 1)

    # The touched entry survived the eviction; the untouched oldest did not.
    await client.wind_at(40.0, 3.90, RECORDED_AT + timedelta(minutes=6))
    check("a hit refreshes recency, so the touched point survives",
          len(session.calls) == size + 1)
    await client.wind_at(41.0, 3.90, RECORDED_AT + timedelta(minutes=6))
    check("the least-recently-used point is the one evicted",
          len(session.calls) == size + 2)


async def test_client_backoff_is_global() -> None:
    """One throttle silences every coordinate, not just the one that hit it."""
    print("met.no client: backoff covers every coordinate")
    session = FakeSession(ok_response(), FakeResponse(429, "slow down", {}), ok_response())
    client = api.MetNoClient(session, UA)
    await client.wind_at(43.60, 3.90, RECORDED_AT)
    try:
        await client.wind_at(40.54, 23.01, RECORDED_AT)
        check("the throttle still raises WeatherError", False, "no exception")
    except api.WeatherError:
        check("the throttle still raises WeatherError", True)

    # A coordinate the client has never seen must not tempt it into a request.
    wind = await client.wind_at(45.00, 7.00, RECORDED_AT + timedelta(minutes=5))
    check("a throttle on one fire silences all of them", len(session.calls) == 2)
    check("an unknown fire reports no wind meanwhile", wind is None)

    # What was cached before the throttle is still served from memory.
    wind = await client.wind_at(43.60, 3.90, RECORDED_AT + timedelta(minutes=5))
    check("a fire cached before the throttle keeps its wind", wind is not None)
    check("still without a request", len(session.calls) == 2)

    # Once the hour is up, requests resume.
    after = RECORDED_AT + api.WEATHER_RATE_LIMIT_BACKOFF + timedelta(minutes=1)
    wind = await client.wind_at(45.00, 7.00, after)
    check("requests resume after the backoff", len(session.calls) == 3)
    check("and the wind comes back", wind is not None)


async def test_client_failures() -> None:
    """Failure paths raise WeatherError and never hammer met.no."""
    print("met.no client: failures")
    session = FakeSession(FakeResponse(429, "slow down", {}))
    client = api.MetNoClient(session, UA)
    try:
        await client.wind_at(43.60, 3.90, RECORDED_AT)
        check("429 raises WeatherError", False, "no exception")
    except api.WeatherError:
        check("429 raises WeatherError", True)
    except Exception as err:  # noqa: BLE001 - the test is the assertion
        check("429 raises WeatherError", False, f"got {type(err).__name__}")

    # Throttled means throttled: nothing goes out for an hour.
    wind = await client.wind_at(43.60, 3.90, RECORDED_AT + timedelta(minutes=15))
    check("backs off after a 429", len(session.calls) == 1, f"{len(session.calls)} calls")
    check("and reports no wind meanwhile", wind is None)

    for label, canned in (
        ("connection error", _ClientError("boom")),
        ("timeout", TimeoutError()),
        ("HTTP 500", FakeResponse(500, "server error", {})),
        ("non-JSON body", FakeResponse(200, "<html>nope</html>", {})),
    ):
        client = api.MetNoClient(FakeSession(canned), UA)
        try:
            await client.wind_at(43.60, 3.90, RECORDED_AT)
            check(f"{label} raises WeatherError", False, "no exception")
        except api.WeatherError:
            check(f"{label} raises WeatherError", True)
        except Exception as err:  # noqa: BLE001 - the test is the assertion
            check(f"{label} raises WeatherError", False, f"got {type(err).__name__}")

    # The same blank-message trap as on the FIRMS side.
    client = api.MetNoClient(FakeSession(TimeoutError()), UA)
    try:
        await client.wind_at(43.60, 3.90, RECORDED_AT)
        check("a timeout names itself", False, "no exception")
    except api.WeatherError as err:
        check("a timeout names itself", "timed out" in str(err), f"got {err!r}")

    check(
        "WeatherError is not a FirmsError",
        not issubclass(api.WeatherError, api.FirmsError),
    )


def test_place_index() -> None:
    """The bundled place dataset, and the banded search over it."""
    print("place names")
    index = api.PlaceIndex()
    index.load()
    check("dataset loads", index.loaded)
    check("dataset holds six figures of places", len(index) > 100_000, f"got {len(index)}")

    # Sorted by latitude is not decoration: the search bisects on it.
    lats = index._lats
    check(
        "dataset is sorted by latitude",
        all(lats[i] <= lats[i + 1] for i in range(0, len(lats) - 1, 97)),
    )

    # The reference entry. Montpellier sits ~2.3 km from 43.60/3.90.
    match = index.nearest(43.60, 3.90)
    check("reference entry resolves to Montpellier", match is not None and match.name == "Montpellier", f"got {match}")
    check("reference entry knows its country", match is not None and match.country == "FR")
    check("reference distance ~2.3 km", match is not None and near(match.distance_km, 2.3, 0.3), f"got {match}")

    # Names are held as one UTF-8 blob plus offsets, so the one thing that can
    # go wrong is slicing a multi-byte character in half. Thérmi carries an
    # accent, and the structural checks below cover the rest of the table.
    accented = index.nearest(40.54, 23.01)
    check(
        "a non-ASCII name survives the blob round-trip",
        accented is not None and accented.name == "Thérmi",
        f"got {accented}",
    )
    check(
        "offsets end exactly at the end of the blob",
        index._offsets[-1] == len(index._names),
        f"{index._offsets[-1]} vs {len(index._names)}",
    )
    check(
        "there is one offset per place, plus the closing one",
        len(index._offsets) == len(index) + 1,
        f"{len(index._offsets)} vs {len(index) + 1}",
    )
    decoded = 0
    for i in range(0, len(index), 331):  # a spread-out sample, not a hot loop
        try:
            name = index._place_at(i, 0.0).name
        except UnicodeDecodeError:
            check("every sampled name decodes", False, f"place {i} broke")
            break
        if name:
            decoded += 1
    else:
        check("every sampled name decodes and is non-empty", decoded > 400, f"got {decoded}")

    # Sparse country: the answer is legitimately far away and must say so
    # rather than being hidden or capped.
    outback = index.nearest(-25.34, 131.03)
    check("outback resolves to Yulara", outback is not None and outback.name == "Yulara", f"got {outback}")
    check("outback distance is ~12 km", outback is not None and near(outback.distance_km, 11.8, 1.0), f"got {outback}")

    # Empty ocean: every band expands and the last one spans the globe, so
    # there is always an answer, however remote.
    pacific = index.nearest(0.0, -140.0)
    check("empty ocean still resolves", pacific is not None, f"got {pacific}")
    check("empty ocean is honestly far", pacific is not None and pacific.distance_km > 500, f"got {pacific}")

    # The band search must agree with brute force, including where the naive
    # implementations break: across the antimeridian and at the pole.
    for label, lat, lon in (
        ("antimeridian", -16.5, 179.9),
        ("north pole", 89.9, 0.0),
        ("southern France", 43.60, 3.90),
    ):
        best_index, best_km = -1, 1e18
        for i in range(len(index._lats)):
            km = api.haversine_km(lat, lon, index._lats[i], index._lons[i])
            if km < best_km:
                best_index, best_km = i, km
        expected = index._place_at(best_index, best_km)
        got = index.nearest(lat, lon)
        check(
            f"banded search matches a full scan at the {label}",
            got is not None and got.name == expected.name,
            f"got {got}, full scan says {expected.name} at {best_km:.1f} km",
        )

    # Repeat lookups come out of the cache, and the cache is bounded.
    before = len(index._cache)
    index.nearest(43.60, 3.90)
    check("a repeat lookup adds no cache entry", len(index._cache) == before)
    for i in range(api.PLACE_CACHE_SIZE + 50):
        index.nearest(10.0 + i * 0.01, 10.0)
    check(
        "cache stays bounded",
        len(index._cache) <= api.PLACE_CACHE_SIZE,
        f"got {len(index._cache)}",
    )


def test_place_index_concurrent_load() -> None:
    """Two config entries load the shared index at the same moment.

    This is not hypothetical: entries set up concurrently, each reaches the
    index from its own executor thread, and the very first cycle of both runs
    before anything is loaded. An earlier version marked the index as failed
    for the duration of the load, so whichever entry arrived second saw a
    permanently-failed index and went the whole session without place names —
    which is exactly how it behaved on a live two-entry instance.
    """
    print("place names: concurrent load")
    import threading

    index = api.PlaceIndex()
    start = threading.Barrier(4)
    results: list[object] = [None] * 4
    errors: list[BaseException] = []

    def worker(slot: int) -> None:
        try:
            start.wait(timeout=30)
            results[slot] = index.nearest(43.60, 3.90)
        except BaseException as err:  # noqa: BLE001 - the test is the assertion
            errors.append(err)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    check("no thread raised", not errors, f"got {errors[:1]}")
    check("the index ends up loaded", index.loaded)
    check(
        "every caller gets the answer, not just the first",
        all(r is not None and r.name == "Montpellier" for r in results),
        f"got {results}",
    )


def test_place_index_failures() -> None:
    """A broken dataset costs place names and nothing else."""
    print("place names: failure modes")
    missing = api.PlaceIndex(Path(__file__).parent / "no-such-file.csv.gz")
    try:
        missing.load()
        check("a missing dataset raises PlaceDataError", False, "no exception")
    except api.PlaceDataError as err:
        check("a missing dataset raises PlaceDataError", True)
        check("the error names the file", "no-such-file" in str(err), f"got {err!r}")

    # Latched: the second call is silent, so a broken install does not warn
    # every fifteen minutes for as long as Home Assistant runs.
    try:
        missing.load()
        check("a second load stays silent", True)
    except api.PlaceDataError:
        check("a second load stays silent", False, "raised again")
    check("a failed index reports itself unloaded", not missing.loaded)
    check("a failed index resolves nothing", missing.nearest(43.6, 3.9) is None)

    # An interrupted HACS download is the realistic corruption, and it must
    # not escape as something the update cycle would treat as a fire failure.
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        broken = Path(tmp) / "places.csv.gz"
        broken.write_bytes(b"\x1f\x8b\x08\x00 this is not a gzip stream at all")
        index = api.PlaceIndex(broken)
        try:
            index.load()
            check("a corrupt dataset raises PlaceDataError", False, "no exception")
        except api.PlaceDataError:
            check("a corrupt dataset raises PlaceDataError", True)
        except Exception as err:  # noqa: BLE001 - the test is the assertion
            check(
                "a corrupt dataset raises PlaceDataError",
                False,
                f"leaked {type(err).__name__}",
            )
        check("a corrupt dataset resolves nothing", index.nearest(43.6, 3.9) is None)

        # Truncated mid-stream: valid header, cut body.
        good = api.PLACES_FILE.read_bytes()
        half = Path(tmp) / "half.csv.gz"
        half.write_bytes(good[: len(good) // 2])
        try:
            api.PlaceIndex(half).load()
            check("a truncated dataset raises PlaceDataError", False, "no exception")
        except api.PlaceDataError:
            check("a truncated dataset raises PlaceDataError", True)
        except Exception as err:  # noqa: BLE001 - the test is the assertion
            check(
                "a truncated dataset raises PlaceDataError",
                False,
                f"leaked {type(err).__name__}",
            )

    check(
        "PlaceDataError is not a FirmsError",
        not issubclass(api.PlaceDataError, api.FirmsError),
    )



# --- satellite observation prediction -----------------------------------
class OrbitResponse:
    """Async context-manager response for the CelesTrak client."""

    def __init__(
        self, status: int, payload: object, headers: dict | None = None
    ) -> None:
        self.status = status
        self._body = json.dumps(payload) if not isinstance(payload, str) else payload
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def text(self) -> str:
        return self._body


class OrbitSession:
    """Canned synchronous get() returning async context managers."""

    def __init__(self, *responses: OrbitResponse) -> None:
        self.responses = list(responses)
        self.calls: list[str] = []

    def get(self, url, timeout=None):
        self.calls.append(url)
        if not self.responses:
            raise AssertionError("orbit client made more requests than expected")
        nxt = self.responses.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt


class SlowOrbitResponse(OrbitResponse):
    """Answers after `turns` of the event loop, so requests can overlap."""

    def __init__(self, turns: int, status: int, payload: object) -> None:
        super().__init__(status, payload)
        self.turns = turns

    async def __aenter__(self):
        for _ in range(self.turns):
            await asyncio.sleep(0)
        return self


class TimingOutOrbitSession:
    """A session whose every request times out, as aiohttp would raise it."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def get(self, url, timeout=None):
        self.calls.append(url)
        raise asyncio.TimeoutError()


def _load_tool(name: str):
    """Import a script from tools/ without it being a package."""
    path = Path(__file__).resolve().parent.parent / "tools" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"tool_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _grid_file(tmp: str, cells: list[tuple[int, int]]) -> Path:
    """A one-tile grid, 42..45 N and 3..6 E, with the given (row, col) set."""
    tool = _load_tool("build_cropland_grid")
    bitmap = bytearray(2813)
    for row, col in cells:
        bit = row * 150 + col
        bitmap[bit // 8] |= 0x80 >> (bit % 8)
    path = Path(tmp) / "cropland.bin"
    path.write_bytes(tool.pack_grid({(42, 3): bytes(bitmap)}))
    return path


def test_cropland_grid() -> None:
    """The lookup finds the right cell, and never raises for a place off the map."""
    print("cropland grid: lookup")
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        # Row 0 is the northernmost 0.02 degree strip of the tile.
        grid = api.CroplandGrid(_grid_file(tmp, [(0, 0), (149, 149), (65, 60)]))
        check("an unloaded grid answers None", grid.is_cropland(43.70, 4.20) is None)
        grid.load()
        check("a loaded grid says so", grid.loaded)
        check("north-west corner cell", grid.is_cropland(44.99, 3.01) is True)
        check("south-east corner cell", grid.is_cropland(42.01, 5.99) is True)
        check("cell at 43.69 N 4.21 E", grid.is_cropland(43.69, 4.21) is True)
        check("its neighbour is not cropland", grid.is_cropland(43.69, 4.23) is False)
        check("the row below is not cropland", grid.is_cropland(43.67, 4.21) is False)
        check("a tile that is not in the file", grid.is_cropland(40.54, 23.01) is False)
        check("the date line does not raise", grid.is_cropland(10.0, 180.0) is False)
        check("west of the date line does not raise", grid.is_cropland(10.0, -180.0) is False)
        check("the pole does not raise", grid.is_cropland(90.0, 0.0) is False)
        check("the south pole does not raise", grid.is_cropland(-90.0, 0.0) is False)
        check("the tile's north edge belongs to the tile above", grid.is_cropland(45.0, 3.01) is False)

    shipped = api.CroplandGrid()
    try:
        shipped.load()
    except api.CroplandDataError:
        print("  --   shipped grid not present, ground checks skipped")
        return
    check("Camargue rice fields are cropland", shipped.is_cropland(43.60, 4.45) is True)
    check("Cevennes forest is not", shipped.is_cropland(44.15, 3.60) is False)
    check("open sea is not", shipped.is_cropland(43.00, 4.50) is False)


def test_cropland_grid_failures() -> None:
    """A broken grid costs the cropland answer and nothing else."""
    print("cropland grid: failure modes")
    import tempfile

    missing = api.CroplandGrid(Path(__file__).parent / "no-such-file.bin")
    try:
        missing.load()
        check("a missing grid raises CroplandDataError", False, "no exception")
    except api.CroplandDataError as err:
        check("a missing grid raises CroplandDataError", True)
        check("the error names the file", "no-such-file" in str(err), f"got {err!r}")
    try:
        missing.load()
        check("a second load stays silent", True)
    except api.CroplandDataError:
        check("a second load stays silent", False, "raised again")
    check("a failed grid reports itself unloaded", not missing.loaded)
    check("a failed grid answers None", missing.is_cropland(43.7, 4.2) is None)
    check("CroplandDataError is not a FirmsError", not issubclass(api.CroplandDataError, api.FirmsError))

    with tempfile.TemporaryDirectory() as tmp:
        good = _grid_file(tmp, [(0, 0)]).read_bytes()
        broken = {
            "wrong magic": b"XXXXXX" + good[6:],
            "cut inside the header": good[:10],
            "cut inside the index": good[:20],
            "cut inside a tile": good[:40],
            "a tile that is not zlib": good[:-20] + b"\x00" * 20,
            "an empty file": b"",
        }
        for name, data in broken.items():
            path = Path(tmp) / "broken.bin"
            path.write_bytes(data)
            grid = api.CroplandGrid(path)
            try:
                grid.load()
                check(f"{name} raises CroplandDataError", False, "no exception")
            except api.CroplandDataError:
                check(f"{name} raises CroplandDataError", True)
            except Exception as err:  # noqa: BLE001 - the point of the test
                check(f"{name} raises CroplandDataError", False, f"{type(err).__name__}")
            check(f"{name}: the lookup answers None", grid.is_cropland(44.99, 3.01) is None)


def test_orbit_parsing_and_drift() -> None:
    """OMM parsing and short-horizon drift against a recorded SGP4 vector."""
    print("satellite orbits: parsing and drift")
    elements = api._parse_omm_json(ORBIT_FIXTURE)
    check("OMM epoch is UTC", elements.epoch.tzinfo is not None)
    check("OMM eccentricity parsed", near(elements.ecc, 0.0007417, 1e-9))
    check("OMM mean motion positive", elements.n > 0.0)

    for label, broken in (
        ("missing field", {k: v for k, v in ORBIT_FIXTURE.items() if k != "MEAN_MOTION"}),
        ("bad number", {**ORBIT_FIXTURE, "MEAN_MOTION": "banana"}),
        ("bad eccentricity", {**ORBIT_FIXTURE, "ECCENTRICITY": 1.2}),
    ):
        try:
            api._parse_omm_json(broken)
            check(f"malformed OMM: {label}", False, "no exception")
        except api.OrbitError:
            check(f"malformed OMM: {label}", True)

    # Reference SGP4 TEME vector for the recorded ISS element set at
    # 2019-12-09 20:42:00Z. The lightweight propagator is intentionally not
    # SGP4, but at this ~4 h horizon it should stay comfortably within 15 km.
    # This assertion catches applying J2 mean-anomaly drift a second time.
    when = datetime(2019, 12, 9, 20, 42, tzinfo=UTC)
    got = api._kepler_eci(elements, when)
    reference = (-6088.92, -936.13, -2866.44)
    drift_km = sum((a - b) ** 2 for a, b in zip(got, reference)) ** 0.5
    check("4 h propagation drift stays under 15 km", drift_km < 15.0, f"got {drift_km:.1f} km")


def test_orbit_element_age_limit() -> None:
    """The age limit, held against the worst real case on record.

    Raising ORBIT_ELEMENT_MAX_AGE far enough to matter fails here, which is the
    point: the number is a measurement, not a preference.
    """
    print("satellite orbits: age limit")
    # Not in ORBIT_SATELLITES any more, but still the case this was measured on.
    terra = api.OrbitSatellite("terra", "Terra", 25994, 2330.0)
    before = api._parse_omm_json(TERRA_MANEUVER["before"])
    after = api._parse_omm_json(TERRA_MANEUVER["after"])
    now = before.epoch + api.ORBIT_ELEMENT_MAX_AGE
    _, stale = api._predict_spacecraft(terra, before, 43.6, 3.9, now)
    _, truth = api._predict_spacecraft(terra, after, 43.6, 3.9, now)
    off = abs((stale.closest - truth.closest).total_seconds())
    check("elements at the age limit still find the pass", off < 180, f"off by {off:.0f} s")
    check("the case is a real slip, not a trivial one", off > 60, f"off by {off:.0f} s")


def test_configured_spacecraft() -> None:
    """Configured FIRMS sources expand to the right physical spacecraft."""
    print("satellite orbits: configured spacecraft")
    expand = api.CelesTrakClient._configured_spacecraft
    default = expand(["noaa20", "noaa21", "snpp"])
    check("a retired source predicts no passes", [s.key for s in default] == ["noaa20", "noaa21"])
    modis = expand(["modis"])
    check("MODIS predicts Aqua's passes only", [s.key for s in modis] == ["aqua"])
    deduped = expand(["noaa20", "noaa20", "modis"])
    check("duplicate sources do not duplicate spacecraft", len({s.norad_id for s in deduped}) == len(deduped))
    check("unknown source is ignored", expand(["unknown"]) == [])


def test_orbit_cooldown_rules() -> None:
    """Retry-After parsing and the two-tier cooldown, as pure functions."""
    print("satellite orbits: cooldown rules")
    parse = api._parse_retry_after
    check("missing Retry-After is None", parse(None) is None)
    check("empty Retry-After is None", parse("") is None)
    check("delay-seconds is parsed", parse("120") == timedelta(seconds=120))
    check("surrounding space is tolerated", parse("  90 ") == timedelta(seconds=90))
    check("nonsense is None, not zero", parse("soon") is None)

    # HTTP-date form. Built relative to now so the test does not rot.
    future = datetime.now(UTC) + timedelta(minutes=30)
    stamp = future.strftime("%a, %d %b %Y %H:%M:%S GMT")
    parsed = parse(stamp)
    check(
        "HTTP-date form lands within a minute",
        parsed is not None and abs(parsed - timedelta(minutes=30)) < timedelta(minutes=1),
        f"got {parsed}",
    )
    past = (datetime.now(UTC) - timedelta(hours=2)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    check("a past HTTP-date gives a negative delta", parse(past) < timedelta(0))

    cooldown = api._orbit_cooldown
    # A refusal aimed at this client costs the full day, header or not.
    check("403 gets the long cooldown", cooldown(403, None) == api.ORBIT_HTTP_COOLDOWN)
    check("404 gets the long cooldown", cooldown(404, None) == api.ORBIT_HTTP_COOLDOWN)
    check(
        "403 ignores Retry-After",
        cooldown(403, "60") == api.ORBIT_HTTP_COOLDOWN,
    )
    check(
        "an unknown status is treated as aimed at us",
        cooldown(418, None) == api.ORBIT_HTTP_COOLDOWN,
    )
    # A busy server is a passing condition.
    for status in (429, 500, 502, 503, 504):
        check(
            f"{status} gets the short cooldown",
            cooldown(status, None) == api.ORBIT_BUSY_COOLDOWN,
        )
    check(
        "the short cooldown is genuinely shorter",
        api.ORBIT_BUSY_COOLDOWN < api.ORBIT_HTTP_COOLDOWN,
    )
    # Retry-After decides, but only inside the two bounds.
    check(
        "a longer Retry-After is honoured",
        cooldown(503, str(int(timedelta(hours=3).total_seconds()))) == timedelta(hours=3),
    )
    check(
        "a five-second Retry-After cannot start a retry loop",
        cooldown(503, "5") == api.ORBIT_BUSY_COOLDOWN,
    )
    check(
        "a week-long Retry-After is capped at a day",
        cooldown(429, str(int(timedelta(days=7).total_seconds())))
        == api.ORBIT_HTTP_COOLDOWN,
    )
    check(
        "an unparseable header falls back to the short cooldown",
        cooldown(503, "whenever") == api.ORBIT_BUSY_COOLDOWN,
    )


async def test_orbit_timeout_message() -> None:
    """A timed-out orbit request must say so, not trail off after a colon."""
    print("satellite orbits: timeout message")
    sat = api.ORBIT_SATELLITES["noaa20"][0]
    client = api.CelesTrakClient(TimingOutOrbitSession())
    try:
        await client._elements(sat)
        check("a timeout raises OrbitError", False, "no exception")
    except api.OrbitHTTPError:
        check("a timeout is not mistaken for an HTTP refusal", False, "got OrbitHTTPError")
    except api.OrbitError as err:
        message = str(err)
        check("a timeout raises OrbitError", True)
        # The v0.9.0 bug: str(TimeoutError) is empty, so the message logged as
        # "CelesTrak request failed: " with nothing after the colon.
        check("the message is not left dangling", not message.rstrip().endswith(":"), repr(message))
        check("the message names the timeout", "timed out" in message, repr(message))
        check(
            "the message names the limit",
            str(api.ORBIT_TIMEOUT) in message,
            repr(message),
        )
    # Not an HTTP refusal, but still a failed request, and CelesTrak's rule
    # covers those too. It used to arm nothing, so a server that hung instead of
    # answering was asked again every 15 minutes for as long as it hung -- and
    # each attempt held the fire data back for the whole timeout.
    try:
        await client._elements(sat)
        check("a held timeout still raises", False, "no exception")
    except api.OrbitHTTPError:
        check("a held timeout still raises", False, "got OrbitHTTPError")
    except api.OrbitError as err:
        check("a held timeout still raises", "timed out" in str(err), repr(str(err)))
    check("a timeout is not retried during the cooldown", len(client._session.calls) == 1)
    held = (client._blocked_until or datetime.now(UTC)) - datetime.now(UTC)
    check(
        "a timeout holds for about an hour",
        timedelta(minutes=55) < held <= api.ORBIT_BUSY_COOLDOWN,
        f"got {held}",
    )


async def test_orbit_client_policy() -> None:
    """Two-hour cache and non-200 stop/cooldown without network access."""
    print("satellite orbits: CelesTrak policy")
    sat = api.ORBIT_SATELLITES["noaa20"][0]
    payload = [ORBIT_FIXTURE]

    session = OrbitSession(OrbitResponse(200, payload), OrbitResponse(200, payload))
    client = api.CelesTrakClient(session)
    first = await client._elements(sat)
    second = await client._elements(sat)
    check("two-hour cache avoids a second download", len(session.calls) == 1)
    check("cached elements are reused", first == second)
    check("FORMAT=JSON is explicit", "FORMAT=JSON" in session.calls[0])
    check("celestrak.org domain is used", session.calls[0].startswith("https://celestrak.org/"))

    # Age the cache beyond the policy TTL: exactly one new request is allowed.
    client._element_cache[sat.norad_id] = (
        datetime.now(UTC) - api.ORBIT_ELEMENT_TTL - timedelta(seconds=1),
        first,
    )
    await client._elements(sat)
    check("expired cache fetches once", len(session.calls) == 2)

    blocked_session = OrbitSession(OrbitResponse(503, "busy"), OrbitResponse(200, payload))
    blocked = api.CelesTrakClient(blocked_session)
    try:
        await blocked._elements(sat)
        check("non-200 raises OrbitHTTPError", False, "no exception")
    except api.OrbitHTTPError as err:
        check("non-200 raises OrbitHTTPError", err.status == 503)
    try:
        await blocked._elements(sat)
        check("blocked request still reports status", False, "no exception")
    except api.OrbitHTTPError as err:
        check("blocked request still reports status", err.status == 503)
    check("non-200 is not retried during cooldown", len(blocked_session.calls) == 1)
    # A busy server is a passing condition: an hour, not a day. This is what
    # kept the observation times missing all day on the live instance after
    # CelesTrak was answering 200 again within the half hour.
    held = blocked._blocked_until - datetime.now(UTC)
    check(
        "503 holds for about an hour, not a day",
        timedelta(minutes=55) < held <= api.ORBIT_BUSY_COOLDOWN,
        f"got {held}",
    )

    # Simulate that cooldown elapsing without sleeping.
    blocked._blocked_until = datetime.now(UTC) - timedelta(seconds=1)
    await blocked._elements(sat)
    check("a fresh attempt is allowed once the cooldown lapses", len(blocked_session.calls) == 2)

    # A refusal aimed at this client still costs a full day.
    refused_session = OrbitSession(OrbitResponse(403, "denied"))
    refused = api.CelesTrakClient(refused_session)
    try:
        await refused._elements(sat)
        check("403 raises OrbitHTTPError", False, "no exception")
    except api.OrbitHTTPError as err:
        check("403 raises OrbitHTTPError", err.status == 403)
    held_403 = refused._blocked_until - datetime.now(UTC)
    check(
        "403 still holds for a full day",
        timedelta(hours=23, minutes=55) < held_403 <= api.ORBIT_HTTP_COOLDOWN,
        f"got {held_403}",
    )

    # And the server's own Retry-After is read off the response.
    asked_session = OrbitSession(
        OrbitResponse(503, "busy", {"Retry-After": str(3 * 3600)})
    )
    asked = api.CelesTrakClient(asked_session)
    try:
        await asked._elements(sat)
    except api.OrbitHTTPError:
        pass
    held_asked = asked._blocked_until - datetime.now(UTC)
    check(
        "Retry-After from the response is honoured",
        timedelta(hours=2, minutes=55) < held_asked <= timedelta(hours=3),
        f"got {held_asked}",
    )


def orbit_record(age: timedelta, **changes) -> dict:
    """The recorded element set, re-dated so its epoch lies `age` in the past."""
    epoch = (datetime.now(UTC) - age).replace(tzinfo=None)
    return {**ORBIT_FIXTURE, "EPOCH": epoch.isoformat(), **changes}


def age_orbit_cache(client, by: timedelta = timedelta(hours=3)) -> None:
    """Make every cached set look downloaded `by` ago, epochs untouched."""
    for norad, (_, elements) in list(client._element_cache.items()):
        client._element_cache[norad] = (datetime.now(UTC) - by, elements)


async def orbit_client_holding(age: timedelta, *later, sources=("noaa20",)):
    """A client with expired downloads of `age`-old elements, then `later`."""
    record = [orbit_record(age)]
    session = OrbitSession(*(OrbitResponse(200, record) for _ in sources), *later)
    client = api.CelesTrakClient(session)
    for source in sources:
        await client._elements(api.ORBIT_SATELLITES[source][0])
    age_orbit_cache(client)
    session.calls.clear()
    return client, session


async def test_orbit_outage_keeps_predicting() -> None:
    """A failed refresh falls back to the elements already in hand.

    The live instance lost its observation times 13 times in 30 days, mostly an
    hour at a go, while holding elements two hours old that were good for days.
    """
    print("satellite orbits: outages")
    sat = api.ORBIT_SATELLITES["noaa20"][0]
    other = api.ORBIT_SATELLITES["noaa21"][0]
    limit = api.ORBIT_ELEMENT_MAX_AGE
    hour = timedelta(hours=1)

    for label, failure in (
        ("503", OrbitResponse(503, "busy")),
        ("403", OrbitResponse(403, "denied")),
        ("timeout", asyncio.TimeoutError()),
        ("connection error", _ClientError("connection reset")),
        ("unusable body", OrbitResponse(200, "No GP data found")),
    ):
        client, session = await orbit_client_holding(6 * hour, failure)
        held = client._element_cache[sat.norad_id][1]
        try:
            got = await client._elements(sat)
            check(f"{label}: the held elements are used", got is held)
        except api.OrbitError as err:
            check(f"{label}: the held elements are used", False, f"raised {err!r}")
        check(f"{label}: one attempt was made", len(session.calls) == 1)
        check(f"{label}: the cause is on record", bool(client.status()["last_failure"]))

    # The whole point: the sensor keeps its value, and costs no extra request.
    sources = ["noaa20", "noaa21"]
    client, session = await orbit_client_holding(
        6 * hour, asyncio.TimeoutError(), sources=sources
    )
    try:
        schedule = await client.schedule(43.6, 3.9, sources)
        check("an outage still yields a next observation", schedule.next is not None)
    except api.OrbitError as err:
        check("an outage still yields a next observation", False, f"raised {err!r}")
    check(
        "one failure stops the other spacecraft from asking",
        len(session.calls) == 1,
        f"got {len(session.calls)} requests",
    )

    # A hold must not hide elements that never needed a refresh.
    session = OrbitSession(
        OrbitResponse(200, [orbit_record(hour)]), OrbitResponse(503, "busy")
    )
    client = api.CelesTrakClient(session)
    fresh = await client._elements(sat)
    try:
        await client._elements(other)
        check("a spacecraft never fetched still raises", False, "no exception")
    except api.OrbitHTTPError as err:
        check("a spacecraft never fetched still raises", err.status == 503)
    try:
        check("a hold leaves fresh elements usable", await client._elements(sat) is fresh)
    except api.OrbitError as err:
        check("a hold leaves fresh elements usable", False, f"raised {err!r}")

    # Either side of the limit, which counts from the epoch: that is what the
    # prediction drifts from, however recently the file was downloaded.
    client, _ = await orbit_client_holding(limit - hour, OrbitResponse(503, "busy"))
    try:
        await client._elements(sat)
        check("elements just inside the limit are used", True)
    except api.OrbitError as err:
        check("elements just inside the limit are used", False, f"raised {err!r}")
    client, _ = await orbit_client_holding(limit + hour, OrbitResponse(503, "busy"))
    try:
        await client._elements(sat)
        check("elements past the limit are refused", False, "no exception")
    except api.OrbitHTTPError as err:
        check("elements past the limit are refused", err.status == 503)

    # And nothing stays stale once CelesTrak answers again.
    client, session = await orbit_client_holding(
        6 * hour, OrbitResponse(503, "busy"), OrbitResponse(200, [orbit_record(hour)])
    )
    stale = client._element_cache[sat.norad_id][1]
    try:
        await client._elements(sat)
        client._blocked_until = datetime.now(UTC) - timedelta(seconds=1)
        renewed = await client._elements(sat)
        check("the next good answer replaces them", renewed.epoch > stale.epoch)
        check("a good answer lifts the hold", client._blocked_until is None)
    except api.OrbitError as err:
        check("the next good answer replaces them", False, f"raised {err!r}")

    # Two entries ask at the same moment and only one gets through, as seen on
    # the live instance on 2026-12-11. The server is evidently up, so the other
    # spacecraft must not wait out an hour -- worst right after a restart, when
    # there are no older elements to fall back on.
    good = [orbit_record(hour)]
    session = OrbitSession(
        SlowOrbitResponse(1, 503, "busy"),
        SlowOrbitResponse(5, 200, good),
        OrbitResponse(200, good),
    )
    client = api.CelesTrakClient(session)
    await asyncio.gather(
        client._elements(sat), client._elements(sat), return_exceptions=True
    )
    check("both requests were under way at once", len(session.calls) == 2)
    try:
        await client._elements(other)
        check("a good answer beside a failed one lifts the hold", True)
    except api.OrbitError as err:
        check("a good answer beside a failed one lifts the hold", False, f"raised {err!r}")


async def test_orbit_status() -> None:
    """Diagnostics can tell a healthy client from one living off old elements."""
    print("satellite orbits: status")
    client = api.CelesTrakClient(OrbitSession())
    check(
        "an unused client reports nothing held",
        client.status() == {"holding_off_until": None, "last_failure": None, "elements": {}},
        repr(client.status()),
    )
    client, _ = await orbit_client_holding(
        timedelta(hours=6), OrbitResponse(503, "busy"), OrbitResponse(200, [ORBIT_FIXTURE])
    )
    await client._elements(api.ORBIT_SATELLITES["noaa20"][0])
    status = client.status()
    held = client._element_cache[43013][1]
    check("an outage names its cause", status["last_failure"] == "CelesTrak HTTP 503", repr(status))
    check("and when it will ask again", status["holding_off_until"] == client._blocked_until)
    check("elements are listed by satellite", list(status["elements"]) == ["noaa20"], repr(status))
    check("with the epoch predictions start from", status["elements"]["noaa20"]["epoch"] == held.epoch)
    check(
        "and the last successful download",
        datetime.now(UTC) - status["elements"]["noaa20"]["downloaded"] > timedelta(hours=2),
    )
    client._blocked_until = datetime.now(UTC) - timedelta(seconds=1)
    check("a lapsed hold is not reported as one", client.status()["holding_off_until"] is None)
    await client._elements(api.ORBIT_SATELLITES["noaa20"][0])
    check("recovery clears the cause", client.status()["last_failure"] is None)


def main() -> int:
    """Run everything and report."""
    test_geometry()
    test_smoke_offset()
    test_regions()
    test_coarse_bbox()
    test_search_centre()
    asyncio.run(test_firms_region_switch())
    test_retired_satellites()
    test_confidence()
    test_intensity()
    test_ignore_zones()
    test_persistent_sources()
    test_clustering()
    test_field_fire_rule()
    test_field_fire_line_and_missing_time()
    test_hidden_fire_keeps_its_id()
    test_id_carry_over()
    test_parse_wind()
    test_place_index()
    test_place_index_concurrent_load()
    test_place_index_failures()
    test_cropland_grid()
    test_cropland_grid_failures()
    test_orbit_parsing_and_drift()
    test_orbit_cooldown_rules()
    test_orbit_element_age_limit()
    test_configured_spacecraft()
    asyncio.run(test_firms_client_failures())
    asyncio.run(test_firms_host_fallback())
    asyncio.run(test_firms_refusal_is_not_a_verdict())
    test_key_refusals()
    test_key_refusals_with_gaps()
    asyncio.run(test_client_request())
    asyncio.run(test_client_caching())
    asyncio.run(test_client_cache_bounds())
    asyncio.run(test_client_backoff_is_global())
    asyncio.run(test_client_failures())
    asyncio.run(test_orbit_client_policy())
    asyncio.run(test_orbit_timeout_message())
    asyncio.run(test_orbit_outage_keeps_predicting())
    asyncio.run(test_orbit_status())
    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILED: {', '.join(FAILURES)}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
