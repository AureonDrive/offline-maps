#!/usr/bin/env python3
"""
Automated offline regional map pack builder for Aureon Drive (3C-3E3 / .aroute v2).

Produces byte-for-byte compatible artifacts for:
- `MapLibreOfflineCatalogPolicy.kt` (`catalog.json` schemaVersion = 1)
- `OfflineArouteFormat.kt` (`.aroute` v2 "AROUTE01" Big-Endian contracted road graph
  with shared ZigZag/LEB128 geometry table)
- MapLibre `.pmtiles` vector archives (via official `pmtiles extract` CLI)

Zero external dependencies are required for `.osm` XML parsing, `.aroute`
binary verification, SHA-256 hashing, atomic writes, and `catalog.json` generation.
`osmium` (`pyosmium`) is required only when compiling `.osm.pbf` inputs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

# ---------------------------------------------------------------------------
# Exact parity constants from OfflineArouteFormat.kt (v1 read + v2 default write)
# ---------------------------------------------------------------------------
AROUTE_MAGIC = b"AROUTE01"
AROUTE_FORMAT_VERSION_V1 = 1
AROUTE_FORMAT_VERSION_V2 = 2
AROUTE_FORMAT_VERSION = AROUTE_FORMAT_VERSION_V2

HEADER_BYTES_V1 = 64
HEADER_BYTES_V2 = 72
NODE_BYTES = 24
EDGE_BYTES_V1 = 16
EDGE_BYTES_V2 = 20
GRID_CELL_BYTES = 8

MAX_AROUTE_FILE_BYTES = 384 * 1024 * 1024
MAX_NODE_COUNT = 4_000_000
MAX_EDGE_COUNT = 10_000_000
MAX_GRID_CELLS = 4_000_000
ADAPTIVE_TARGET_GRID_CELLS = 1_000_000
MAX_STRING_COUNT = 1_000_000
MAX_GEOM_COUNT = 10_000_000

EDGE_FLAG_ROUNDABOUT = 0x01
EDGE_FLAG_TOLL = 0x02
EDGE_FLAG_GEOM_REVERSED = 0x04

MAX_CONTRACTED_EDGE_METERS = 800.0
DOUGLAS_PEUCKER_EPSILON_METERS = 2.0

HEADER_V1_STRUCT = struct.Struct(">8s10i2q")
HEADER_V2_STRUCT = struct.Struct(">8s10i3q")
NODE_STRUCT = struct.Struct(">iiiiii")
EDGE_V1_STRUCT = struct.Struct(">iHHBBhi")
EDGE_V2_STRUCT = struct.Struct(">iHHBBhii")
GRID_CELL_STRUCT = struct.Struct(">ii")
INT32_STRUCT = struct.Struct(">i")
UINT16_STRUCT = struct.Struct(">H")

assert HEADER_V1_STRUCT.size == HEADER_BYTES_V1
assert HEADER_V2_STRUCT.size == HEADER_BYTES_V2
assert NODE_STRUCT.size == NODE_BYTES
assert EDGE_V1_STRUCT.size == EDGE_BYTES_V1
assert EDGE_V2_STRUCT.size == EDGE_BYTES_V2
assert GRID_CELL_STRUCT.size == GRID_CELL_BYTES

# ---------------------------------------------------------------------------
# Exact parity constants from MapLibreOfflineCatalogPolicy.kt
# ---------------------------------------------------------------------------
CATALOG_SCHEMA_VERSION = 1
WEBMERCATOR_MAX_LAT = 85.05112878
SAFE_REGION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
PMTILES_MAGIC = b"PMTiles"
PMTILES_MIN_HEADER_BYTES = 127
STREAM_CHUNK_BYTES = 64 * 1024

HIGHWAY_PROFILE: Dict[str, Tuple[int, float]] = {
    "motorway": (0, 110.0),
    "motorway_link": (0, 60.0),
    "trunk": (1, 95.0),
    "trunk_link": (1, 55.0),
    "primary": (2, 80.0),
    "primary_link": (2, 50.0),
    "secondary": (3, 65.0),
    "secondary_link": (3, 45.0),
    "tertiary": (4, 50.0),
    "tertiary_link": (4, 40.0),
    "residential": (5, 35.0),
    "living_street": (5, 20.0),
    "unclassified": (6, 40.0),
    "road": (6, 40.0),
}

NAMED_MAXSPEED_KMH: Dict[str, float] = {
    "cl:urban": 50.0,
    "cl:rural": 100.0,
    "cl:motorway": 120.0,
    "ar:urban": 40.0,
    "ar:rural": 110.0,
    "ar:motorway": 130.0,
    "br:urban": 60.0,
    "br:rural": 100.0,
    "br:motorway": 110.0,
    "living_street": 20.0,
}

MAXSPEED_NUM_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(km/h|kph|kmh|mph)?\s*$", re.IGNORECASE)
DISALLOWED_ACCESS = {"private", "no"}


def is_safe_region_id(region_id: str) -> bool:
    return bool(SAFE_REGION_ID_RE.match(region_id))


def validate_bbox(bbox: Dict[str, float]) -> Tuple[float, float, float, float]:
    min_lat = float(bbox["minLat"])
    max_lat = float(bbox["maxLat"])
    min_lon = float(bbox["minLon"])
    max_lon = float(bbox["maxLon"])
    for v in (min_lat, max_lat, min_lon, max_lon):
        if not math.isfinite(v):
            raise ValueError(f"Non-finite bbox coordinate: {v}")
    if min_lat >= max_lat:
        raise ValueError(f"Invalid bbox: minLat ({min_lat}) must be < maxLat ({max_lat})")
    if min_lon >= max_lon:
        raise ValueError(f"Invalid bbox: minLon ({min_lon}) must be < maxLon ({max_lon})")
    if min_lat < -WEBMERCATOR_MAX_LAT or max_lat > WEBMERCATOR_MAX_LAT:
        raise ValueError(f"Latitude out of WebMercator range [-{WEBMERCATOR_MAX_LAT}, {WEBMERCATOR_MAX_LAT}]")
    if min_lon < -180.0 or max_lon > 180.0:
        raise ValueError("Longitude out of range [-180, 180]")
    return min_lat, max_lat, min_lon, max_lon


def normalize_base_url(raw: str) -> str:
    url = raw.strip().rstrip("/")
    if not url.startswith("https://"):
        raise ValueError(f"Base URL must start with https:// (got: {raw!r})")
    return url


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    d_lat = math.radians(lat2 - lat1)
    d_lon = math.radians(lon2 - lon1)
    r_lat1 = math.radians(lat1)
    r_lat2 = math.radians(lat2)
    a = (
        math.sin(d_lat / 2.0) ** 2
        + math.cos(r_lat1) * math.cos(r_lat2) * math.sin(d_lon / 2.0) ** 2
    )
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _perp_distance_meters(
    pt: Tuple[float, float],
    a: Tuple[float, float],
    b: Tuple[float, float],
) -> float:
    lat0 = (a[0] + b[0]) * 0.5
    cos_lat = max(0.1, math.cos(math.radians(lat0)))
    ax = (a[1] - pt[1]) * 111_320.0 * cos_lat
    ay = (a[0] - pt[0]) * 111_320.0
    bx = (b[1] - pt[1]) * 111_320.0 * cos_lat
    by = (b[0] - pt[0]) * 111_320.0
    dx = bx - ax
    dy = by - ay
    len_sq = dx * dx + dy * dy
    if len_sq <= 1e-6:
        return math.hypot(ax, ay)
    t = max(0.0, min(1.0, -(ax * dx + ay * dy) / len_sq))
    return math.hypot(ax + t * dx, ay + t * dy)


def simplify_intermediate_dp(
    start: Tuple[float, float],
    intermediates: List[Tuple[float, float]],
    end: Tuple[float, float],
    epsilon_m: float = DOUGLAS_PEUCKER_EPSILON_METERS,
) -> List[Tuple[float, float]]:
    if not intermediates:
        return []
    full = [start] + intermediates + [end]
    keep = [False] * len(full)
    keep[0] = True
    keep[-1] = True
    stack = [(0, len(full) - 1)]
    while stack:
        lo, hi = stack.pop()
        if hi - lo <= 1:
            continue
        max_d = -1.0
        max_i = -1
        a = full[lo]
        b = full[hi]
        for i in range(lo + 1, hi):
            d = _perp_distance_meters(full[i], a, b)
            if d > max_d:
                max_d = d
                max_i = i
        if max_d > epsilon_m and max_i > 0:
            keep[max_i] = True
            stack.append((lo, max_i))
            stack.append((max_i, hi))
    return [full[i] for i in range(1, len(full) - 1) if keep[i]]


def zigzag_encode_32(val: int) -> int:
    v = val & 0xFFFFFFFF
    if v & 0x80000000:
        v_signed = v - 0x100000000
    else:
        v_signed = v
    return ((v_signed << 1) ^ (v_signed >> 31)) & 0xFFFFFFFF


def zigzag_decode_32(encoded: int) -> int:
    u = encoded & 0xFFFFFFFF
    res = (u >> 1) ^ -(u & 1)
    # Keep signed 32-bit
    res &= 0xFFFFFFFF
    if res & 0x80000000:
        res -= 0x100000000
    return res


def encode_varint_u32(val: int) -> bytes:
    v = val & 0xFFFFFFFF
    out = bytearray()
    while v >= 0x80:
        out.append((v & 0x7F) | 0x80)
        v >>= 7
    out.append(v)
    return bytes(out)


def decode_varint_u32(data: bytes, pos: int, end: int) -> Tuple[int, int]:
    result = 0
    shift = 0
    for _ in range(5):
        if pos >= end:
            raise ValueError("Truncated LEB128 varint in geometry table")
        b = data[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            return result & 0xFFFFFFFF, pos
        shift += 7
    raise ValueError("LEB128 varint exceeds 5 bytes in geometry table")


def parse_maxspeed_kmh(raw: Optional[str], default_kmh: float) -> float:
    if not raw:
        return default_kmh
    clean = raw.strip().lower()
    if clean in NAMED_MAXSPEED_KMH:
        return NAMED_MAXSPEED_KMH[clean]
    if clean in ("none", "signals", "variable", "walk"):
        return default_kmh
    m = MAXSPEED_NUM_RE.match(clean)
    if not m:
        return default_kmh
    value = float(m.group(1))
    unit = (m.group(2) or "km/h").lower()
    if unit == "mph":
        value *= 1.60934
    if 5.0 <= value <= 160.0:
        return value
    return default_kmh


def sha256_file_streaming(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(STREAM_CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def is_valid_pmtiles_file(path: Path) -> bool:
    if not path.is_file():
        return False
    if path.stat().st_size < PMTILES_MIN_HEADER_BYTES:
        return False
    with path.open("rb") as f:
        return f.read(len(PMTILES_MAGIC)) == PMTILES_MAGIC


def truncate_utf8_bytes(text: str, max_bytes: int = 65_535) -> bytes:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return raw
    truncated = raw[:max_bytes]
    while truncated:
        try:
            return truncated.decode("utf-8").encode("utf-8")
        except UnicodeDecodeError:
            truncated = truncated[:-1]
    return b""


def atomic_write_bytes_text(dest: Path, content: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def verify_aroute_binary(path: Path) -> Dict[str, int]:
    """
    Strictly validates an `.aroute` **v2** binary file byte-for-byte against
    the invariants enforced by `OfflineArouteFormat.kt`.
    """
    if not path.is_file():
        raise ValueError(f"Missing .aroute file: {path}")
    file_size = path.stat().st_size
    if file_size < HEADER_BYTES_V2 or file_size > MAX_AROUTE_FILE_BYTES:
        raise ValueError(f"Invalid .aroute v2 file size: {file_size}")

    with path.open("rb") as f:
        (
            magic,
            version,
            min_lat_e6,
            max_lat_e6,
            min_lon_e6,
            max_lon_e6,
            node_count,
            edge_count,
            grid_rows,
            grid_cols,
            cell_size_e6,
            string_table_offset,
            grid_offset,
            geom_table_offset,
        ) = HEADER_V2_STRUCT.unpack(f.read(HEADER_BYTES_V2))

        if magic != AROUTE_MAGIC:
            raise ValueError(f"Bad magic: {magic!r}")
        if version != AROUTE_FORMAT_VERSION_V2:
            raise ValueError(f"Expected formatVersion=2, got {version}")
        if min_lat_e6 >= max_lat_e6 or min_lon_e6 >= max_lon_e6:
            raise ValueError("Invalid header bbox ordering")
        if min_lat_e6 < -90_000_000 or max_lat_e6 > 90_000_000:
            raise ValueError("Header latitude out of bounds")
        if min_lon_e6 < -180_000_000 or max_lon_e6 > 180_000_000:
            raise ValueError("Header longitude out of bounds")
        if not (1 <= node_count <= MAX_NODE_COUNT):
            raise ValueError(f"nodeCount out of bounds: {node_count}")
        if not (0 <= edge_count <= MAX_EDGE_COUNT):
            raise ValueError(f"edgeCount out of bounds: {edge_count}")
        if grid_rows <= 0 or grid_cols <= 0 or cell_size_e6 <= 0:
            raise ValueError("Invalid grid dimensions")
        grid_cells = grid_rows * grid_cols
        if not (1 <= grid_cells <= MAX_GRID_CELLS):
            raise ValueError(f"gridCellCount out of bounds: {grid_cells}")

        expected_str_offset = HEADER_BYTES_V2 + node_count * NODE_BYTES + edge_count * EDGE_BYTES_V2 * 2
        if string_table_offset != expected_str_offset:
            raise ValueError(
                f"stringTableOffset mismatch: got {string_table_offset}, expected {expected_str_offset}"
            )
        if grid_offset < string_table_offset + 4:
            raise ValueError("gridOffset precedes string table")

        expected_geom_offset = grid_offset + grid_cells * GRID_CELL_BYTES + node_count * 4
        if geom_table_offset != expected_geom_offset:
            raise ValueError(
                f"geometryTableOffset mismatch: got {geom_table_offset}, expected {expected_geom_offset}"
            )
        if geom_table_offset > file_size - 8:
            raise ValueError("geometryTableOffset exceeds file size")

        # Verify nodes CSR ranges
        f.seek(HEADER_BYTES_V2)
        fwd_total = 0
        rev_total = 0
        for idx in range(node_count):
            lat_e6, lon_e6, fwd_start, fwd_cnt, rev_start, rev_cnt = NODE_STRUCT.unpack(
                f.read(NODE_BYTES)
            )
            if not (min_lat_e6 <= lat_e6 <= max_lat_e6 and min_lon_e6 <= lon_e6 <= max_lon_e6):
                raise ValueError(f"Node {idx} coordinates outside header bbox")
            if fwd_start != fwd_total or fwd_cnt < 0 or fwd_start + fwd_cnt > edge_count:
                raise ValueError(f"Invalid forward CSR range on node {idx}")
            if rev_start != rev_total or rev_cnt < 0 or rev_start + rev_cnt > edge_count:
                raise ValueError(f"Invalid reverse CSR range on node {idx}")
            fwd_total += fwd_cnt
            rev_total += rev_cnt
        if fwd_total != edge_count or rev_total != edge_count:
            raise ValueError("CSR edge totals do not match edgeCount")

        # Verify string table
        f.seek(string_table_offset)
        (string_count,) = INT32_STRUCT.unpack(f.read(4))
        if not (0 <= string_count <= MAX_STRING_COUNT):
            raise ValueError(f"stringCount out of bounds: {string_count}")
        string_data_start = string_table_offset + 4 + string_count * 4
        if string_data_start > grid_offset:
            raise ValueError("String offset table overlaps grid")
        offsets = [INT32_STRUCT.unpack(f.read(4))[0] for _ in range(string_count)]
        for sid, rel_off in enumerate(offsets):
            pos = string_data_start + rel_off
            if rel_off < 0 or pos + 2 > grid_offset:
                raise ValueError(f"String {sid} offset out of bounds")
            f.seek(pos)
            (str_len,) = UINT16_STRUCT.unpack(f.read(2))
            if pos + 2 + str_len > grid_offset:
                raise ValueError(f"String {sid} length out of bounds")
            f.read(str_len).decode("utf-8")

        # Verify geometry table (geomCount + 1 offsets + ZigZag/LEB128 blobs)
        f.seek(geom_table_offset)
        (geom_count,) = INT32_STRUCT.unpack(f.read(4))
        if not (0 <= geom_count <= MAX_GEOM_COUNT):
            raise ValueError(f"geomCount out of bounds: {geom_count}")
        geom_data_start = geom_table_offset + 4 + (geom_count + 1) * 4
        if geom_data_start > file_size:
            raise ValueError("Geometry offset table overflows file")
        geom_offsets = [INT32_STRUCT.unpack(f.read(4))[0] for _ in range(geom_count + 1)]
        if geom_offsets[0] != 0:
            raise ValueError("geomOffsets[0] must be 0")
        for g_i in range(geom_count):
            if geom_offsets[g_i + 1] < geom_offsets[g_i]:
                raise ValueError(f"Non-monotonic geomOffsets at {g_i}")
        if geom_data_start + geom_offsets[geom_count] != file_size:
            raise ValueError(
                f"Geometry table size mismatch: end={geom_data_start + geom_offsets[geom_count]}, file={file_size}"
            )
        raw_geom = f.read(geom_offsets[geom_count])
        for g_i in range(geom_count):
            g_start = geom_offsets[g_i]
            g_end = geom_offsets[g_i + 1]
            if g_end - g_start < 10:
                raise ValueError(f"Geometry entry {g_i} too short")
            (pt_cnt,) = UINT16_STRUCT.unpack_from(raw_geom, g_start)
            if pt_cnt <= 0:
                raise ValueError(f"Geometry entry {g_i} has 0 points")
            lat_e6, lon_e6 = struct.unpack_from(">ii", raw_geom, g_start + 2)
            pos = g_start + 10
            if not (min_lat_e6 <= lat_e6 <= max_lat_e6 and min_lon_e6 <= lon_e6 <= max_lon_e6):
                raise ValueError(f"Geometry {g_i} first point out of header bbox")
            for _ in range(1, pt_cnt):
                z_lat, pos = decode_varint_u32(raw_geom, pos, g_end)
                z_lon, pos = decode_varint_u32(raw_geom, pos, g_end)
                lat_e6 += zigzag_decode_32(z_lat)
                lon_e6 += zigzag_decode_32(z_lon)
                if not (min_lat_e6 <= lat_e6 <= max_lat_e6 and min_lon_e6 <= lon_e6 <= max_lon_e6):
                    raise ValueError(f"Geometry {g_i} point out of header bbox")
            if pos != g_end:
                raise ValueError(f"Geometry {g_i} trailing bytes")

        # Verify forward & reverse edges v2
        fwd_edge_start_off = HEADER_BYTES_V2 + node_count * NODE_BYTES
        rev_edge_start_off = fwd_edge_start_off + edge_count * EDGE_BYTES_V2
        for label, base_off in (("fwd", fwd_edge_start_off), ("rev", rev_edge_start_off)):
            f.seek(base_off)
            for e_idx in range(edge_count):
                peer_node, len_m, time_s, road_class, _flags, _res, name_id, geom_id = EDGE_V2_STRUCT.unpack(
                    f.read(EDGE_BYTES_V2)
                )
                if not (0 <= peer_node < node_count):
                    raise ValueError(f"{label} edge {e_idx} peer node out of bounds: {peer_node}")
                if not (1 <= len_m <= 65_535) or not (1 <= time_s <= 65_535):
                    raise ValueError(f"{label} edge {e_idx} invalid len/time: {len_m}/{time_s}")
                if not (0 <= road_class <= 6):
                    raise ValueError(f"{label} edge {e_idx} roadClass out of bounds: {road_class}")
                if name_id != -1 and not (0 <= name_id < string_count):
                    raise ValueError(f"{label} edge {e_idx} nameId out of bounds: {name_id}")
                if geom_id != -1 and not (0 <= geom_id < geom_count):
                    raise ValueError(f"{label} edge {e_idx} geomId out of bounds: {geom_id}")

        # Verify spatial grid
        f.seek(grid_offset)
        grid_cursor = 0
        for cell_idx in range(grid_cells):
            n_start, n_cnt = GRID_CELL_STRUCT.unpack(f.read(GRID_CELL_BYTES))
            if n_start != grid_cursor or n_cnt < 0 or n_start + n_cnt > node_count:
                raise ValueError(f"Invalid grid cell {cell_idx} range")
            grid_cursor += n_cnt
        if grid_cursor != node_count:
            raise ValueError(f"Grid entry count {grid_cursor} != nodeCount {node_count}")
        seen_nodes: Set[int] = set()
        for _ in range(node_count):
            (nid,) = INT32_STRUCT.unpack(f.read(4))
            if not (0 <= nid < node_count) or nid in seen_nodes:
                raise ValueError(f"Invalid or duplicate node ID in grid: {nid}")
            seen_nodes.add(nid)

    return {
        "fileSizeBytes": file_size,
        "nodeCount": node_count,
        "edgeCount": edge_count,
        "stringCount": string_count,
        "geomCount": geom_count,
        "gridRows": grid_rows,
        "gridCols": grid_cols,
    }


def _should_keep_way(tags: Dict[str, str]) -> Optional[Tuple[int, float]]:
    hw = tags.get("highway")
    if not hw or hw not in HIGHWAY_PROFILE:
        return None
    if tags.get("access") in DISALLOWED_ACCESS:
        return None
    if tags.get("motor_vehicle") in DISALLOWED_ACCESS:
        return None
    return HIGHWAY_PROFILE[hw]


def _extract_edges_from_ways(
    ways: List[Tuple[List[int], Dict[str, str]]],
    node_coords: Dict[int, Tuple[float, float]],
    toll_nodes: Set[int],
    bbox: Tuple[float, float, float, float],
) -> Tuple[
    List[Tuple[float, float]],
    List[Tuple[int, int, int, int, int, int, Optional[str], List[Tuple[float, float]]]],
]:
    min_lat, max_lat, min_lon, max_lon = bbox

    def in_bbox(nid: int) -> bool:
        c = node_coords.get(nid)
        return c is not None and min_lat <= c[0] <= max_lat and min_lon <= c[1] <= max_lon

    # Step A: count node occurrences across all drivable ways to find anchors
    node_occ: Dict[int, int] = defaultdict(int)
    valid_ways: List[Tuple[List[int], Dict[str, str]]] = []
    for nd_refs, tags in ways:
        if _should_keep_way(tags) is None or len(nd_refs) < 2:
            continue
        valid_ways.append((nd_refs, tags))
        for nid in nd_refs:
            if in_bbox(nid):
                node_occ[nid] += 1

    anchors: Set[int] = {nid for nid, cnt in node_occ.items() if cnt > 1}
    anchors.update(nid for nid in toll_nodes if in_bbox(nid))

    for nd_refs, _tags in valid_ways:
        in_refs = [nid for nid in nd_refs if in_bbox(nid)]
        if len(in_refs) >= 2:
            anchors.add(in_refs[0])
            anchors.add(in_refs[-1])
            # Promote midpoint of closed loop so we never emit self-loop A -> A
            if in_refs[0] == in_refs[-1] and len(in_refs) >= 3:
                anchors.add(in_refs[len(in_refs) // 2])

    # Contract sub-chains between anchors within each way (cutting at <= 800 m)
    # Record as mutable dicts keyed by chain index for Step B degree-2 contraction
    chains: List[Dict] = []
    for nd_refs, tags in valid_ways:
        profile = _should_keep_way(tags)
        assert profile is not None
        road_class, default_speed = profile
        speed_kmh = parse_maxspeed_kmh(tags.get("maxspeed"), default_speed)
        speed_mps = max(1.0, speed_kmh / 3.6)

        is_roundabout = tags.get("junction") == "roundabout"
        oneway_tag = tags.get("oneway", "").strip().lower()
        hw = tags.get("highway", "")
        if oneway_tag in ("yes", "1", "true"):
            direction = 1
        elif oneway_tag in ("-1", "reverse"):
            direction = -1
        elif oneway_tag == "no":
            direction = 0
        elif is_roundabout or hw == "motorway":
            direction = 1
        else:
            direction = 0

        way_toll = tags.get("toll", "").strip().lower() == "yes"
        base_flags = EDGE_FLAG_ROUNDABOUT if is_roundabout else 0
        if way_toll:
            base_flags |= EDGE_FLAG_TOLL
        name = (tags.get("name") or tags.get("ref") or "").strip() or None

        chain_start: Optional[int] = None
        intermediates: List[int] = []
        accum_dist = 0.0
        accum_time = 0.0
        prev_nid: Optional[int] = None

        def flush_chain(end_nid: int) -> None:
            nonlocal chain_start, intermediates, accum_dist, accum_time
            if chain_start is None or chain_start == end_nid or accum_dist <= 0.0:
                return
            flags = base_flags
            if chain_start in toll_nodes or end_nid in toll_nodes:
                flags |= EDGE_FLAG_TOLL
            inter_coords = [node_coords[x] for x in intermediates]
            if direction == 0:
                chains.append({
                    "u": chain_start, "v": end_nid, "dist": accum_dist, "time": accum_time,
                    "rc": road_class, "flags": flags, "speed": speed_kmh, "name": name,
                    "geom": inter_coords, "bidir": True,
                })
            elif direction == 1:
                chains.append({
                    "u": chain_start, "v": end_nid, "dist": accum_dist, "time": accum_time,
                    "rc": road_class, "flags": flags, "speed": speed_kmh, "name": name,
                    "geom": inter_coords, "bidir": False,
                })
            else:
                chains.append({
                    "u": end_nid, "v": chain_start, "dist": accum_dist, "time": accum_time,
                    "rc": road_class, "flags": flags, "speed": speed_kmh, "name": name,
                    "geom": list(reversed(inter_coords)), "bidir": False,
                })

        for nid in nd_refs:
            if not in_bbox(nid):
                if chain_start is not None and prev_nid is not None and prev_nid != chain_start:
                    flush_chain(prev_nid)
                chain_start = None
                intermediates = []
                accum_dist = 0.0
                accum_time = 0.0
                prev_nid = None
                continue

            if chain_start is None:
                chain_start = nid
                prev_nid = nid
                intermediates = []
                accum_dist = 0.0
                accum_time = 0.0
                continue

            if nid == prev_nid:
                continue

            p_coord = node_coords[prev_nid]  # type: ignore[index]
            c_coord = node_coords[nid]
            seg_d = haversine_meters(p_coord[0], p_coord[1], c_coord[0], c_coord[1])
            seg_t = seg_d / speed_mps

            if accum_dist > 0.0 and accum_dist + seg_d > MAX_CONTRACTED_EDGE_METERS:
                flush_chain(prev_nid)  # type: ignore[arg-type]
                chain_start = prev_nid
                intermediates = []
                accum_dist = seg_d
                accum_time = seg_t
            else:
                if prev_nid != chain_start:
                    intermediates.append(prev_nid)  # type: ignore[arg-type]
                accum_dist += seg_d
                accum_time += seg_t

            if nid in anchors:
                flush_chain(nid)
                chain_start = nid
                intermediates = []
                accum_dist = 0.0
                accum_time = 0.0

            prev_nid = nid

        if chain_start is not None and prev_nid is not None and prev_nid != chain_start and accum_dist > 0.0:
            flush_chain(prev_nid)

    # Step B: contract degree-2 nodes split across consecutive ways with identical attributes
    active = [True] * len(chains)
    incident: Dict[int, Set[int]] = defaultdict(set)
    for idx, ch in enumerate(chains):
        incident[ch["u"]].add(idx)
        incident[ch["v"]].add(idx)

    def has_parallel(a: int, b: int, bidir: bool) -> bool:
        for ei in incident[a]:
            if not active[ei]:
                continue
            ec = chains[ei]
            if ec["u"] == a and ec["v"] == b:
                return True
            if (bidir or ec["bidir"]) and ec["u"] == b and ec["v"] == a:
                return True
        return False

    for b_node in list(incident.keys()):
        if b_node in toll_nodes:
            continue
        inc = [i for i in incident[b_node] if active[i]]
        if len(inc) != 2:
            continue
        i1, i2 = inc
        c1, c2 = chains[i1], chains[i2]
        if c1["rc"] != c2["rc"] or c1["flags"] != c2["flags"] or c1["name"] != c2["name"]:
            continue
        if abs(c1["speed"] - c2["speed"]) > 1.0:
            continue
        if c1["dist"] + c2["dist"] > MAX_CONTRACTED_EDGE_METERS:
            continue
        if c1["bidir"] and c2["bidir"]:
            a_node = c1["v"] if c1["u"] == b_node else c1["u"]
            c_node = c2["v"] if c2["u"] == b_node else c2["u"]
            if a_node == c_node or has_parallel(a_node, c_node, True):
                continue
            g1 = list(reversed(c1["geom"])) if c1["u"] == b_node else list(c1["geom"])
            g2 = list(c2["geom"]) if c2["u"] == b_node else list(reversed(c2["geom"]))
            c1["u"], c1["v"] = a_node, c_node
            c1["dist"] += c2["dist"]
            c1["time"] += c2["time"]
            c1["geom"] = g1 + [node_coords[b_node]] + g2
            active[i2] = False
            incident[b_node].discard(i1)
            incident[b_node].discard(i2)
            incident[c_node].discard(i2)
            incident[c_node].add(i1)
        elif not c1["bidir"] and not c2["bidir"]:
            if c1["v"] == b_node and c2["u"] == b_node:
                in_c, out_c, out_i = c1, c2, i2
            elif c2["v"] == b_node and c1["u"] == b_node:
                in_c, out_c, out_i = c2, c1, i1
            else:
                continue
            a_node, c_node = in_c["u"], out_c["v"]
            if a_node == c_node or has_parallel(a_node, c_node, False):
                continue
            in_i = i1 if in_c is c1 else i2
            in_c["v"] = c_node
            in_c["dist"] += out_c["dist"]
            in_c["time"] += out_c["time"]
            in_c["geom"] = list(in_c["geom"]) + [node_coords[b_node]] + list(out_c["geom"])
            active[out_i] = False
            incident[b_node].discard(in_i)
            incident[b_node].discard(out_i)
            incident[c_node].discard(out_i)
            incident[c_node].add(in_i)

    # Step C: simplify intermediate points (DP epsilon=2m) and emit directed edges
    raw_edges: List[Tuple[int, int, int, int, int, int, Optional[str], List[Tuple[float, float]]]] = []
    used_osm_ids: Set[int] = set()
    for idx, ch in enumerate(chains):
        if not active[idx]:
            continue
        u, v = ch["u"], ch["v"]
        if u == v:
            continue
        dist_m = max(1, min(65_535, int(round(ch["dist"]))))
        time_s = max(1, min(65_535, int(round(ch["time"]))))
        simplified = simplify_intermediate_dp(
            node_coords[u], ch["geom"], node_coords[v], DOUGLAS_PEUCKER_EPSILON_METERS
        )
        raw_edges.append((u, v, dist_m, time_s, ch["rc"], ch["flags"], ch["name"], simplified))
        used_osm_ids.add(u)
        used_osm_ids.add(v)
        if ch["bidir"]:
            raw_edges.append((v, u, dist_m, time_s, ch["rc"], ch["flags"], ch["name"], list(reversed(simplified))))

    if not used_osm_ids or not raw_edges:
        raise ValueError("No drivable roads/nodes found inside bbox; refusing to emit empty .aroute")

    sorted_osm_ids = sorted(used_osm_ids)
    osm_to_idx = {osm_id: idx for idx, osm_id in enumerate(sorted_osm_ids)}
    nodes = [node_coords[osm_id] for osm_id in sorted_osm_ids]
    edges = [
        (osm_to_idx[u], osm_to_idx[v], dist_m, time_s, rc, fl, nm, geom)
        for (u, v, dist_m, time_s, rc, fl, nm, geom) in raw_edges
    ]
    return nodes, edges


def _read_osm_xml(
    osm_path: Path,
    bbox: Tuple[float, float, float, float],
) -> Tuple[List[Tuple[List[int], Dict[str, str]]], Dict[int, Tuple[float, float]], Set[int]]:
    min_lat, max_lat, min_lon, max_lon = bbox
    node_coords: Dict[int, Tuple[float, float]] = {}
    toll_nodes: Set[int] = set()
    ways: List[Tuple[List[int], Dict[str, str]]] = []

    context = ET.iterparse(str(osm_path), events=("end",))
    for _event, elem in context:
        tag = elem.tag
        if tag == "node":
            nid = int(elem.attrib["id"])
            lat = float(elem.attrib["lat"])
            lon = float(elem.attrib["lon"])
            if min_lat <= lat <= max_lat and min_lon <= lon <= max_lon:
                node_coords[nid] = (lat, lon)
                for child in elem:
                    if child.tag == "tag" and child.attrib.get("k") == "barrier" and child.attrib.get("v") == "toll_booth":
                        toll_nodes.add(nid)
            elem.clear()
        elif tag == "way":
            nd_refs: List[int] = []
            tags: Dict[str, str] = {}
            for child in elem:
                if child.tag == "nd":
                    nd_refs.append(int(child.attrib["ref"]))
                elif child.tag == "tag":
                    tags[child.attrib["k"]] = child.attrib["v"]
            if _should_keep_way(tags) is not None:
                ways.append((nd_refs, tags))
            elem.clear()
    return ways, node_coords, toll_nodes


def _read_osm_pbf(
    pbf_path: Path,
    bbox: Tuple[float, float, float, float],
) -> Tuple[List[Tuple[List[int], Dict[str, str]]], Dict[int, Tuple[float, float]], Set[int]]:
    try:
        import osmium  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "Compiling .osm.pbf files requires pyosmium. Install with: pip install -r tools/offline-region-builder/requirements.txt"
        ) from exc

    min_lat, max_lat, min_lon, max_lon = bbox
    ways: List[Tuple[List[int], Dict[str, str]]] = []
    needed_nodes: Set[int] = set()
    toll_nodes: Set[int] = set()

    class WayAndTollHandler(osmium.SimpleHandler):  # type: ignore
        def node(self, n):
            if n.tags.get("barrier") == "toll_booth":
                toll_nodes.add(int(n.id))

        def way(self, w):
            tags = {t.k: t.v for t in w.tags}
            if _should_keep_way(tags) is not None:
                refs = [int(nd.ref) for nd in w.nodes]
                ways.append((refs, tags))
                needed_nodes.update(refs)

    WayAndTollHandler().apply_file(str(pbf_path), locations=False)

    node_coords: Dict[int, Tuple[float, float]] = {}

    class NodeCoordHandler(osmium.SimpleHandler):  # type: ignore
        def node(self, n):
            nid = int(n.id)
            if nid in needed_nodes and n.location.valid():
                lat = float(n.location.lat)
                lon = float(n.location.lon)
                if min_lat <= lat <= max_lat and min_lon <= lon <= max_lon:
                    node_coords[nid] = (lat, lon)

    NodeCoordHandler().apply_file(str(pbf_path), locations=False)
    return ways, node_coords, toll_nodes


def choose_adaptive_cell_size_e6(
    min_lat_e6: int,
    max_lat_e6: int,
    min_lon_e6: int,
    max_lon_e6: int,
    requested_cell_size_e6: int,
) -> int:
    safe_cell = max(1_000, requested_cell_size_e6)
    span_lat = max(1, max_lat_e6 - min_lat_e6)
    span_lon = max(1, max_lon_e6 - min_lon_e6)
    rows = (span_lat // safe_cell) + 1
    cols = (span_lon // safe_cell) + 1
    if rows * cols <= ADAPTIVE_TARGET_GRID_CELLS:
        return safe_cell
    area = float(span_lat) * float(span_lon)
    adapted = int(math.ceil(math.sqrt(area / float(ADAPTIVE_TARGET_GRID_CELLS))))
    safe_cell = max(safe_cell, adapted)
    while (((span_lat // safe_cell) + 1) * ((span_lon // safe_cell) + 1)) > ADAPTIVE_TARGET_GRID_CELLS:
        safe_cell = int(math.ceil(safe_cell * 1.1))
    return safe_cell


def write_aroute_binary(
    dest_path: Path,
    nodes: List[Tuple[float, float]],
    edges: List[Tuple[int, int, int, int, int, int, Optional[str], List[Tuple[float, float]]]],
    bbox: Tuple[float, float, float, float],
    cell_size_e6: int = 20_000,
) -> Dict[str, int]:
    if cell_size_e6 <= 0:
        raise ValueError(f"cell_size_e6 must be > 0 (got {cell_size_e6})")
    if not nodes or not edges:
        raise ValueError("Cannot write empty .aroute graph")

    node_count = len(nodes)
    edge_count = len(edges)
    if node_count > MAX_NODE_COUNT:
        raise ValueError(f"nodeCount {node_count} exceeds MAX_NODE_COUNT ({MAX_NODE_COUNT})")
    if edge_count > MAX_EDGE_COUNT:
        raise ValueError(f"edgeCount {edge_count} exceeds MAX_EDGE_COUNT ({MAX_EDGE_COUNT})")

    b_min_lat, b_max_lat, b_min_lon, b_max_lon = bbox
    min_lat_e6 = int(round(b_min_lat * 1_000_000.0))
    max_lat_e6 = int(round(b_max_lat * 1_000_000.0))
    min_lon_e6 = int(round(b_min_lon * 1_000_000.0))
    max_lon_e6 = int(round(b_max_lon * 1_000_000.0))

    node_lat_e6: List[int] = []
    node_lon_e6: List[int] = []
    for lat, lon in nodes:
        la = int(round(lat * 1_000_000.0))
        lo = int(round(lon * 1_000_000.0))
        node_lat_e6.append(la)
        node_lon_e6.append(lo)
        min_lat_e6 = min(min_lat_e6, la)
        max_lat_e6 = max(max_lat_e6, la)
        min_lon_e6 = min(min_lon_e6, lo)
        max_lon_e6 = max(max_lon_e6, lo)
    for _u, _v, _lm, _ts, _rc, _fl, _nm, geom in edges:
        for lat, lon in geom:
            la = int(round(lat * 1_000_000.0))
            lo = int(round(lon * 1_000_000.0))
            min_lat_e6 = min(min_lat_e6, la)
            max_lat_e6 = max(max_lat_e6, la)
            min_lon_e6 = min(min_lon_e6, lo)
            max_lon_e6 = max(max_lon_e6, lo)
    if min_lat_e6 == max_lat_e6:
        max_lat_e6 += 1_000
    if min_lon_e6 == max_lon_e6:
        max_lon_e6 += 1_000

    effective_cell_e6 = choose_adaptive_cell_size_e6(
        min_lat_e6, max_lat_e6, min_lon_e6, max_lon_e6, cell_size_e6
    )
    grid_rows = max(1, ((max_lat_e6 - min_lat_e6) // effective_cell_e6) + 1)
    grid_cols = max(1, ((max_lon_e6 - min_lon_e6) // effective_cell_e6) + 1)
    grid_cells = grid_rows * grid_cols
    if grid_cells > MAX_GRID_CELLS:
        raise ValueError(f"gridCellCount {grid_cells} exceeds MAX_GRID_CELLS ({MAX_GRID_CELLS})")

    # Deduplicated UTF-8 string table
    str_to_id: Dict[str, int] = {}
    str_bytes_list: List[bytes] = []

    def intern_str(name: Optional[str]) -> int:
        if not name:
            return -1
        clean = name.strip()
        if not clean:
            return -1
        existing = str_to_id.get(clean)
        if existing is not None:
            return existing
        if len(str_bytes_list) >= MAX_STRING_COUNT:
            return -1
        sid = len(str_bytes_list)
        str_to_id[clean] = sid
        str_bytes_list.append(truncate_utf8_bytes(clean))
        return sid

    # Deduplicated ZigZag/LEB128 geometry table
    geom_key_to_id: Dict[Tuple[Tuple[int, int], ...], int] = {}
    geom_blobs: List[bytes] = []

    def intern_geom(pts: List[Tuple[float, float]]) -> Tuple[int, bool]:
        if not pts:
            return -1, False
        clamped = pts[:65_535]
        key = tuple((int(round(la * 1_000_000.0)), int(round(lo * 1_000_000.0))) for la, lo in clamped)
        existing = geom_key_to_id.get(key)
        if existing is not None:
            return existing, False
        rev_key = tuple(reversed(key))
        existing_rev = geom_key_to_id.get(rev_key)
        if existing_rev is not None:
            return existing_rev, True
        if len(geom_blobs) >= MAX_GEOM_COUNT:
            return -1, False
        gid = len(geom_blobs)
        geom_key_to_id[key] = gid
        buf = bytearray()
        buf.extend(UINT16_STRUCT.pack(len(key)))
        prev_la, prev_lo = key[0]
        buf.extend(struct.pack(">ii", prev_la, prev_lo))
        for la, lo in key[1:]:
            buf.extend(encode_varint_u32(zigzag_encode_32(la - prev_la)))
            buf.extend(encode_varint_u32(zigzag_encode_32(lo - prev_lo)))
            prev_la, prev_lo = la, lo
        geom_blobs.append(bytes(buf))
        return gid, False

    fwd_adj: List[List[Tuple[int, int, int, int, int, int, int]]] = [[] for _ in range(node_count)]
    rev_adj: List[List[Tuple[int, int, int, int, int, int, int]]] = [[] for _ in range(node_count)]
    for u, v, length_m, time_s, rc, flags, name, geom in edges:
        name_id = intern_str(name)
        geom_id, is_rev = intern_geom(geom)
        final_flags = flags | (EDGE_FLAG_GEOM_REVERSED if is_rev else 0)
        lm = max(1, min(65_535, length_m))
        ts = max(1, min(65_535, time_s))
        # CRITICAL: revEdge stores identical flags and geom_id (NEVER invert EDGE_FLAG_GEOM_REVERSED).
        fwd_adj[u].append((v, lm, ts, rc, final_flags, name_id, geom_id))
        rev_adj[v].append((u, lm, ts, rc, final_flags, name_id, geom_id))

    grid_buckets: List[List[int]] = [[] for _ in range(grid_cells)]
    for idx in range(node_count):
        row = max(0, min(grid_rows - 1, (node_lat_e6[idx] - min_lat_e6) // effective_cell_e6))
        col = max(0, min(grid_cols - 1, (node_lon_e6[idx] - min_lon_e6) // effective_cell_e6))
        grid_buckets[row * grid_cols + col].append(idx)

    string_offsets: List[int] = []
    running_str_off = 0
    for b in str_bytes_list:
        string_offsets.append(running_str_off)
        running_str_off += 2 + len(b)

    geom_offsets: List[int] = []
    running_geom_off = 0
    for blob in geom_blobs:
        geom_offsets.append(running_geom_off)
        running_geom_off += len(blob)
    geom_offsets.append(running_geom_off)

    string_table_offset = HEADER_BYTES_V2 + node_count * NODE_BYTES + edge_count * 2 * EDGE_BYTES_V2
    grid_offset = string_table_offset + 4 + len(str_bytes_list) * 4 + running_str_off
    geom_table_offset = grid_offset + grid_cells * GRID_CELL_BYTES + node_count * 4
    expected_total_size = geom_table_offset + 4 + (len(geom_blobs) + 1) * 4 + running_geom_off
    if expected_total_size > MAX_AROUTE_FILE_BYTES:
        raise ValueError(
            f"Projected .aroute size {expected_total_size} exceeds MAX_AROUTE_FILE_BYTES ({MAX_AROUTE_FILE_BYTES})"
        )

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_name(dest_path.name + ".tmp")
    try:
        with tmp_path.open("wb") as f:
            # 1. Header v2 (72 B)
            f.write(
                HEADER_V2_STRUCT.pack(
                    AROUTE_MAGIC,
                    AROUTE_FORMAT_VERSION_V2,
                    min_lat_e6,
                    max_lat_e6,
                    min_lon_e6,
                    max_lon_e6,
                    node_count,
                    edge_count,
                    grid_rows,
                    grid_cols,
                    effective_cell_e6,
                    string_table_offset,
                    grid_offset,
                    geom_table_offset,
                )
            )
            # 2. Nodes (24 B each)
            fwd_cursor = 0
            rev_cursor = 0
            for idx in range(node_count):
                fc = len(fwd_adj[idx])
                rc = len(rev_adj[idx])
                f.write(NODE_STRUCT.pack(node_lat_e6[idx], node_lon_e6[idx], fwd_cursor, fc, rev_cursor, rc))
                fwd_cursor += fc
                rev_cursor += rc
            # 3. Forward edges v2 (20 B each)
            for idx in range(node_count):
                for target, lm, ts, rc, fl, nid, gid in fwd_adj[idx]:
                    f.write(EDGE_V2_STRUCT.pack(target, lm, ts, rc, fl, 0, nid, gid))
            # 4. Reverse edges v2 (20 B each — identical flags & geomId)
            for idx in range(node_count):
                for source, lm, ts, rc, fl, nid, gid in rev_adj[idx]:
                    f.write(EDGE_V2_STRUCT.pack(source, lm, ts, rc, fl, 0, nid, gid))
            # 5. String table
            f.write(INT32_STRUCT.pack(len(str_bytes_list)))
            for off in string_offsets:
                f.write(INT32_STRUCT.pack(off))
            for b in str_bytes_list:
                f.write(UINT16_STRUCT.pack(len(b)))
                f.write(b)
            # 6. Spatial grid index
            grid_cursor = 0
            for bucket in grid_buckets:
                f.write(GRID_CELL_STRUCT.pack(grid_cursor, len(bucket)))
                grid_cursor += len(bucket)
            for bucket in grid_buckets:
                for nid in bucket:
                    f.write(INT32_STRUCT.pack(nid))
            # 7. Geometry table (v2)
            f.write(INT32_STRUCT.pack(len(geom_blobs)))
            for off in geom_offsets:
                f.write(INT32_STRUCT.pack(off))
            for blob in geom_blobs:
                f.write(blob)

            f.flush()
            os.fsync(f.fileno())

        stats = verify_aroute_binary(tmp_path)
        os.replace(tmp_path, dest_path)
        return stats
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def build_aroute_from_osm(
    osm_path: Path,
    dest_path: Path,
    bbox: Tuple[float, float, float, float],
    cell_size_e6: int = 20_000,
) -> Dict[str, int]:
    lower_name = osm_path.name.lower()
    if lower_name.endswith(".osm.pbf") or lower_name.endswith(".pbf"):
        ways, node_coords, toll_nodes = _read_osm_pbf(osm_path, bbox)
    else:
        ways, node_coords, toll_nodes = _read_osm_xml(osm_path, bbox)
    nodes, edges = _extract_edges_from_ways(ways, node_coords, toll_nodes, bbox)
    return write_aroute_binary(dest_path, nodes, edges, bbox, cell_size_e6=cell_size_e6)


def extract_pmtiles(
    pmtiles_source: str,
    dest_path: Path,
    bbox: Tuple[float, float, float, float],
) -> None:
    pmtiles_bin = shutil.which("pmtiles")
    if not pmtiles_bin:
        raise RuntimeError(
            "pmtiles CLI not found in PATH. Install from https://github.com/protomaps/go-pmtiles/releases"
        )
    min_lat, max_lat, min_lon, max_lon = bbox
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_name(dest_path.name + ".tmp")
    cmd = [
        pmtiles_bin,
        "extract",
        pmtiles_source,
        str(tmp_path),
        f"--bbox={min_lon},{min_lat},{max_lon},{max_lat}",
    ]
    try:
        subprocess.run(cmd, check=True)
        if not is_valid_pmtiles_file(tmp_path):
            raise ValueError(f"Extracted .pmtiles is invalid or smaller than {PMTILES_MIN_HEADER_BYTES} bytes")
        os.replace(tmp_path, dest_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def build_catalog_entry(
    region: Dict,
    version: str,
    base_url: str,
    pmtiles_path: Path,
    aroute_path: Optional[Path],
) -> Dict:
    min_lat, max_lat, min_lon, max_lon = validate_bbox(region["bbox"])
    entry: Dict = {
        "id": region["id"],
        "countryCode": str(region["countryCode"]).upper(),
        "countryName": str(region["countryName"]),
        "name": str(region["name"]),
        "version": version,
        "minLat": min_lat,
        "maxLat": max_lat,
        "minLon": min_lon,
        "maxLon": max_lon,
        "pmtilesUrl": f"{base_url}/{region['id']}.pmtiles",
        "pmtilesSizeBytes": pmtiles_path.stat().st_size,
        "pmtilesSha256": sha256_file_streaming(pmtiles_path),
    }
    subtitle = region.get("subtitle")
    if isinstance(subtitle, str) and subtitle.strip():
        entry["subtitle"] = subtitle.strip()
    raw_includes = region.get("includes")
    if isinstance(raw_includes, list) and raw_includes:
        deduped_includes: List[str] = []
        seen_inc: Set[str] = set()
        for inc in raw_includes:
            if isinstance(inc, str):
                inc_id = inc.strip()
                if inc_id and inc_id != region["id"] and inc_id not in seen_inc:
                    seen_inc.add(inc_id)
                    deduped_includes.append(inc_id)
        if deduped_includes:
            entry["includes"] = deduped_includes
    raw_core = region.get("coreBbox")
    if raw_core is not None:
        c_min_lat, c_max_lat, c_min_lon, c_max_lon = validate_bbox(raw_core)
        # Standard [minLon, minLat, maxLon, maxLat] order matching MapLibreOfflineCatalogPolicy.kt
        entry["coreBbox"] = [c_min_lon, c_min_lat, c_max_lon, c_max_lat]
    if aroute_path is not None and aroute_path.is_file():
        entry["arouteUrl"] = f"{base_url}/{region['id']}.aroute"
        entry["arouteSizeBytes"] = aroute_path.stat().st_size
        entry["arouteSha256"] = sha256_file_streaming(aroute_path)
    if region.get("isCountryPack", False):
        entry["isCountryPack"] = True
    return entry


def write_catalog_json(
    catalog_path: Path,
    new_entries: List[Dict],
    merge_existing: bool = False,
) -> Dict:
    merged: Dict[str, Dict] = {}
    if merge_existing and catalog_path.is_file():
        try:
            existing = json.loads(catalog_path.read_text(encoding="utf-8"))
            for item in existing.get("regions", []):
                rid = item.get("id")
                if isinstance(rid, str) and is_safe_region_id(rid):
                    merged[rid] = item
        except (OSError, json.JSONDecodeError):
            pass

    for entry in new_entries:
        merged[entry["id"]] = entry

    ordered = sorted(merged.values(), key=lambda r: (r["countryName"].lower(), r["name"].lower()))
    catalog = {
        "schemaVersion": CATALOG_SCHEMA_VERSION,
        "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "regions": ordered,
    }
    atomic_write_bytes_text(catalog_path, json.dumps(catalog, ensure_ascii=False, indent=2) + "\n")
    return catalog


def _detect_includes_cycle(includes_map: Dict[str, List[str]]) -> None:
    # 0 = unvisited, 1 = visiting, 2 = visited
    state: Dict[str, int] = {}

    def dfs(node: str) -> None:
        state[node] = 1
        for child in includes_map.get(node, []):
            st = state.get(child, 0)
            if st == 1:
                raise ValueError(f"Cycle detected in 'includes' involving {node} -> {child}")
            if st == 0:
                dfs(child)
        state[node] = 2

    for rid in includes_map:
        if state.get(rid, 0) == 0:
            dfs(rid)


def load_config(config_path: Path) -> Dict:
    data = json.loads(config_path.read_text(encoding="utf-8"))
    if "regions" not in data or not isinstance(data["regions"], list):
        raise ValueError("regions_config.json must contain a 'regions' list")
    seen_ids: Set[str] = set()
    includes_map: Dict[str, List[str]] = {}
    for reg in data["regions"]:
        rid = reg.get("id", "")
        if not isinstance(rid, str) or not is_safe_region_id(rid):
            raise ValueError(f"Unsafe or invalid region id: {rid!r}")
        if rid in seen_ids:
            raise ValueError(f"Duplicate region id: {rid}")
        seen_ids.add(rid)
        b_min_lat, b_max_lat, b_min_lon, b_max_lon = validate_bbox(reg["bbox"])
        osm_url = reg.get("osmSourceUrl", "")
        if osm_url and not str(osm_url).startswith("https://"):
            raise ValueError(f"osmSourceUrl must start with https:// for region {rid}")

        if "subtitle" in reg and reg["subtitle"] is not None:
            if not isinstance(reg["subtitle"], str):
                raise ValueError(f"subtitle must be a string for region {rid}")
            reg["subtitle"] = reg["subtitle"].strip()
        else:
            reg["subtitle"] = ""

        if "coreBbox" in reg and reg["coreBbox"] is not None:
            c_min_lat, c_max_lat, c_min_lon, c_max_lon = validate_bbox(reg["coreBbox"])
            if (
                c_min_lat < b_min_lat
                or c_max_lat > b_max_lat
                or c_min_lon < b_min_lon
                or c_max_lon > b_max_lon
            ):
                raise ValueError(f"coreBbox must be contained within bbox for region {rid}")
        else:
            reg.setdefault("coreBbox", None)

        if "includes" in reg and reg["includes"] is not None:
            raw_inc = reg["includes"]
            if not isinstance(raw_inc, list):
                raise ValueError(f"includes must be a list for region {rid}")
            seen_inc: Set[str] = set()
            clean_inc: List[str] = []
            for inc in raw_inc:
                if not isinstance(inc, str) or not is_safe_region_id(inc):
                    raise ValueError(f"Invalid include id {inc!r} in region {rid}")
                if inc == rid:
                    raise ValueError(f"Region {rid} cannot include itself")
                if inc in seen_inc:
                    raise ValueError(f"Duplicate include id {inc!r} in region {rid}")
                seen_inc.add(inc)
                clean_inc.append(inc)
            reg["includes"] = clean_inc
            includes_map[rid] = clean_inc
        else:
            reg["includes"] = []
            includes_map[rid] = []

    for rid, inc_list in includes_map.items():
        for inc in inc_list:
            if inc not in seen_ids:
                raise ValueError(f"Unknown include id {inc!r} referenced by region {rid}")
    _detect_includes_cycle(includes_map)
    return data


def build_arg_parser() -> argparse.ArgumentParser:
    script_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(
        description="Build offline regional .pmtiles + .aroute v2 packs and catalog.json for Aureon Drive."
    )
    parser.add_argument("--config", type=Path, default=script_dir / "regions_config.json")
    parser.add_argument("--region", action="append", default=[], help="Region ID to build (repeatable)")
    parser.add_argument("--all", action="store_true", help="Build all regions with enabled=true")
    parser.add_argument("--out-dir", type=Path, default=Path("dist"))
    parser.add_argument("--base-url", type=str, default=None, help="Public https:// base URL for catalog.json")
    parser.add_argument("--pmtiles-source", type=str, default=None, help="Source .pmtiles file or URL for extract")
    parser.add_argument("--osm-input", type=Path, default=None, help="Direct .osm or .osm.pbf input override")
    parser.add_argument("--version", type=str, default=datetime.now(timezone.utc).strftime("%Y.%m"))
    parser.add_argument("--cell-size-e6", type=int, default=20_000)
    parser.add_argument("--skip-pmtiles", action="store_true")
    parser.add_argument("--skip-aroute", action="store_true")
    parser.add_argument("--merge-existing-catalog", action="store_true")
    return parser


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = build_arg_parser().parse_args(list(argv) if argv is not None else None)
    if args.cell_size_e6 <= 0:
        print("ERROR: --cell-size-e6 must be > 0", file=sys.stderr)
        return 2

    config = load_config(args.config)
    base_url = normalize_base_url(args.base_url or config.get("defaultBaseUrl", ""))

    regions_by_id = {r["id"]: r for r in config["regions"]}
    if args.all:
        selected = [r for r in config["regions"] if r.get("enabled", False)]
    elif args.region:
        selected = []
        for rid in args.region:
            if not is_safe_region_id(rid):
                print(f"ERROR: unsafe region id: {rid!r}", file=sys.stderr)
                return 2
            if rid not in regions_by_id:
                print(f"ERROR: unknown region id: {rid}", file=sys.stderr)
                return 2
            selected.append(regions_by_id[rid])
    else:
        print("ERROR: specify --region <id> or --all", file=sys.stderr)
        return 2

    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    catalog_entries: List[Dict] = []

    for reg in selected:
        rid = reg["id"]
        bbox = validate_bbox(reg["bbox"])
        pmtiles_dest = out_dir / f"{rid}.pmtiles"
        aroute_dest = out_dir / f"{rid}.aroute"

        if not args.skip_pmtiles:
            if not args.pmtiles_source:
                print(f"ERROR: --pmtiles-source is required for region {rid}", file=sys.stderr)
                return 2
            extract_pmtiles(args.pmtiles_source, pmtiles_dest, bbox)
            print(f"[pmtiles] OK {pmtiles_dest.name} ({pmtiles_dest.stat().st_size} bytes)")

        aroute_built: Optional[Path] = None
        if not args.skip_aroute:
            if args.osm_input is None:
                print(f"ERROR: --osm-input is required to build {rid}.aroute", file=sys.stderr)
                return 2
            stats = build_aroute_from_osm(
                osm_path=args.osm_input,
                dest_path=aroute_dest,
                bbox=bbox,
                cell_size_e6=args.cell_size_e6,
            )
            aroute_built = aroute_dest
            print(
                f"[aroute-v2] OK {aroute_dest.name} "
                f"(nodes={stats['nodeCount']}, edges={stats['edgeCount']}, "
                f"geoms={stats['geomCount']}, bytes={stats['fileSizeBytes']})"
            )

        if is_valid_pmtiles_file(pmtiles_dest):
            catalog_entries.append(
                build_catalog_entry(
                    region=reg,
                    version=args.version,
                    base_url=base_url,
                    pmtiles_path=pmtiles_dest,
                    aroute_path=aroute_built if aroute_built is not None else (aroute_dest if aroute_dest.is_file() else None),
                )
            )
        else:
            print(
                f"[catalog] SKIP {rid}: no valid {pmtiles_dest.name} present on disk (--skip-pmtiles). "
                "Refusing to emit an incomplete catalog.json entry."
            )

    if catalog_entries:
        catalog_path = out_dir / "catalog.json"
        write_catalog_json(catalog_path, catalog_entries, merge_existing=args.merge_existing_catalog)
        print(f"[catalog] OK {catalog_path} ({len(catalog_entries)} updated region(s))")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
