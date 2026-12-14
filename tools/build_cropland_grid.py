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
