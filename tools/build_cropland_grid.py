"""Rebuild the bundled cropland grid from ESA WorldCover.

The integration tells a fire on cropland from one anywhere else by looking it
up in a world grid of 0.02 degree cells (about 2 km), one bit per cell: set
where at least half of the cell is cropland. This script produces that file,
so refreshing it is one reproducible command:

    uv run --with rasterio --with numpy python tools/build_cropland_grid.py

Nothing here runs inside Home Assistant - this is a maintainer tool, and the
two libraries above are imported inside main() so that the packing half stays
importable by the smoke test without them.

Source: ESA WorldCover 10 m 2021 v200, class 40 "Cropland". That class is
annual crops only: olive groves, orchards and vineyards are mapped as tree
cover or shrubland and therefore count as "not cropland" here.

Licence: CC BY 4.0. The credit ships in const.ATTRIBUTION_CROPLAND and in the
README; do not drop either when refreshing the data.

File format, little-endian (the reader is CroplandGrid in api.py):

    6 bytes   magic b"NFCL1\\n"
    uint16    cells per degree            (50)
    uint16    tile size in degrees        (3)
    uint32    number of tiles N
    N times   int16 south-west latitude, int16 south-west longitude,
              uint32 offset from file start, uint32 length
    blobs     zlib-compressed bitmaps, one per tile: 150 rows north to south,
              150 columns west to east, row-major, most significant bit
              first, no padding between rows (22,500 bits -> 2,813 bytes)

Tiles without any cropland are left out.

Measured on the build of 2026-12-14: 2,651 land tiles read, 1,191 of them
with cropland, 3,015,138 cropland cells, file 0.78 MB. Loading it takes about
23 ms and holds about 1 MB (the compressed tiles plus up to sixteen unpacked
ones). The run itself takes around ten minutes with a cache directory.
"""
from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path

MAGIC = b"NFCL1\n"
CELLS_PER_DEGREE = 50
TILE_DEGREES = 3
TILE_CELLS = CELLS_PER_DEGREE * TILE_DEGREES
TILE_BYTES = (TILE_CELLS * TILE_CELLS + 7) // 8
CROPLAND_CLASS = 40
MIN_SHARE = 0.5

TARGET = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "nasa_firms"
    / "cropland.bin"
)


def pack_grid(tiles: dict[tuple[int, int], bytes]) -> bytes:
    """Serialise tiles keyed by south-west corner into the file format above."""
    kept = {
        corner: bitmap for corner, bitmap in sorted(tiles.items()) if any(bitmap)
    }
    for corner, bitmap in kept.items():
        if len(bitmap) != TILE_BYTES:
            raise ValueError(f"tile {corner} has {len(bitmap)} bytes, not {TILE_BYTES}")
    blobs = [zlib.compress(bitmap, 9) for bitmap in kept.values()]
    header = MAGIC + struct.pack("<HHI", CELLS_PER_DEGREE, TILE_DEGREES, len(kept))
    offset = len(header) + 12 * len(kept)
    index = b""
    for (lat, lon), blob in zip(kept, blobs):
        index += struct.pack("<hhII", lat, lon, offset, len(blob))
        offset += len(blob)
    return header + index + b"".join(blobs)


SOURCE = (
    "https://esa-worldcover.s3.eu-central-1.amazonaws.com/v200/2021/map/"
    "ESA_WorldCover_10m_2021_v200_{tile}_Map.tif"
)
# WorldCover tiles are 36,000 pixels a side. Overview level 2 is that divided
# by eight: 4,500 pixels, so one grid cell is a block of exactly 30 x 30.
OVERVIEW_LEVEL = 2
OVERVIEW_SIDE = 4500
WORKERS = 12
ATTEMPTS = 4


def tile_name(lat: int, lon: int) -> str:
    """WorldCover's name for the tile with this south-west corner."""
    return (
        f"{'N' if lat >= 0 else 'S'}{abs(lat):02d}"
        f"{'E' if lon >= 0 else 'W'}{abs(lon):03d}"
    )


def _exists(url: str) -> bool:
    """Whether the bucket has this tile. Open sea has none, and that is a 404."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, method="HEAD")
    for attempt in range(ATTEMPTS):
        try:
            with urllib.request.urlopen(request, timeout=60):
                return True
        except urllib.error.HTTPError as err:
            if err.code in (403, 404):
                return False
            if attempt == ATTEMPTS - 1:
                raise
        except OSError:
            if attempt == ATTEMPTS - 1:
                raise
    return False


def _build_tile(corner: tuple[int, int], cache: Path | None) -> bytes | None:
    """One tile's bitmap, or None where WorldCover has no tile."""
    import numpy as np
    import rasterio

    lat, lon = corner
    name = tile_name(lat, lon)
    cached = cache / f"{name}.bits" if cache else None
    if cached is not None and cached.exists():
        data = cached.read_bytes()
        return data or None
    url = SOURCE.format(tile=name)
    if not _exists(url):
        if cached is not None:
            cached.write_bytes(b"")
        return None
    for attempt in range(ATTEMPTS):
        try:
            with rasterio.open(url, overview_level=OVERVIEW_LEVEL) as dataset:
                pixels = dataset.read(1)
            break
        except Exception:  # noqa: BLE001 - rasterio wraps network errors loosely
            if attempt == ATTEMPTS - 1:
                raise
    if pixels.shape != (OVERVIEW_SIDE, OVERVIEW_SIDE):
        raise ValueError(f"{name}: unexpected overview shape {pixels.shape}")
    block = OVERVIEW_SIDE // TILE_CELLS
    share = (
        (pixels == CROPLAND_CLASS)
        .astype(np.float32)
        .reshape(TILE_CELLS, block, TILE_CELLS, block)
        .mean(axis=(1, 3))
    )
    bitmap = np.packbits(share >= MIN_SHARE).tobytes()
    if cached is not None:
        cached.write_bytes(bitmap)
    return bitmap


def main(argv: list[str]) -> int:
    """Build the grid. Optional arguments: target file, then a cache directory.

    The cache holds one small file per finished tile, so an interrupted run
    picks up where it stopped instead of fetching the planet again.
    """
    import os
    from concurrent.futures import ThreadPoolExecutor

    os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
    os.environ.setdefault("GDAL_HTTP_MAX_RETRY", "4")
    os.environ.setdefault("GDAL_HTTP_RETRY_DELAY", "2")
    target = Path(argv[1]) if len(argv) > 1 else TARGET
    cache = Path(argv[2]) if len(argv) > 2 else None
    if cache is not None:
        cache.mkdir(parents=True, exist_ok=True)

    # WorldCover spans 60 S to 84 N; whatever is missing in between is sea.
    corners = [
        (lat, lon)
        for lat in range(-60, 84, TILE_DEGREES)
        for lon in range(-180, 180, TILE_DEGREES)
    ]
    tiles: dict[tuple[int, int], bytes] = {}
    with ThreadPoolExecutor(WORKERS) as pool:
        results = pool.map(lambda corner: _build_tile(corner, cache), corners)
        for done, (corner, bitmap) in enumerate(zip(corners, results), 1):
            if bitmap is not None:
                tiles[corner] = bitmap
            if done % 200 == 0:
                print(f"{done}/{len(corners)} corners, {len(tiles)} land tiles", flush=True)

    packed = pack_grid(tiles)
    target.write_bytes(packed)
    kept = sum(1 for bitmap in tiles.values() if any(bitmap))
    cells = sum(bin(int.from_bytes(bitmap, "big")).count("1") for bitmap in tiles.values())
    print(
        f"{len(tiles)} land tiles, {kept} with cropland, "
        f"{cells} cropland cells ({100 * cells / (max(len(tiles), 1) * TILE_CELLS**2):.1f} % of land tiles), "
        f"{len(packed) / 1e6:.2f} MB -> {target}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
