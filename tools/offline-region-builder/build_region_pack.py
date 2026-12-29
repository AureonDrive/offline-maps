#!/usr/bin/env python3
"""
Automated offline regional map pack builder for Aureon Drive (3C-3E3).

Produces byte-for-byte compatible artifacts for:
- `MapLibreOfflineCatalogPolicy.kt` (`catalog.json` schemaVersion = 1)
- `OfflineArouteFormat.kt` (`.aroute` v1 "AROUTE01" Big-Endian road graph)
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
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple
import struct

# ---------------------------------------------------------------------------
# Exact parity constants from OfflineArouteFormat.kt
# ---------------------------------------------------------------------------
AROUTE_MAGIC = b"AROUTE01"
AROUTE_FORMAT_VERSION = 1
HEADER_BYTES = 64
NODE_BYTES = 24
EDGE_BYTES = 16
GRID_CELL_BYTES = 8

MAX_AROUTE_FILE_BYTES = 128 * 1024 * 1024
MAX_NODE_COUNT = 2_500_000
MAX_EDGE_COUNT = 8_000_000
MAX_GRID_CELLS = 4_000_000
MAX_STRING_COUNT = 1_000_000

EDGE_FLAG_ROUNDABOUT = 0x01
EDGE_FLAG_TOLL = 0x02

HEADER_STRUCT = struct.Struct(">8siiiiiiiiiqq")
NODE_STRUCT = struct.Struct(">iiiiii")
EDGE_STRUCT = struct.Struct(">iHHBBhi")
GRID_CELL_STRUCT = struct.Struct(">ii")
INT32_STRUCT = struct.Struct(">i")
UINT16_STRUCT = struct.Struct(">H")

assert HEADER_STRUCT.size == HEADER_BYTES
assert NODE_STRUCT.size == NODE_BYTES
assert EDGE_STRUCT.size == EDGE_BYTES
assert GRID_CELL_STRUCT.size == GRID_CELL_BYTES

# ---------------------------------------------------------------------------
# Exact parity constants from MapLibreOfflineCatalogPolicy.kt
# ---------------------------------------------------------------------------
CATALOG_SCHEMA_VERSION = 1
WEBMERCATOR_MAX_LAT = 85.05112878
SAFE_REGION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
PMTILES_MAGIC = b"PMTiles"
PMTILES_MIN_HEADER_BYTES = 127
STREAM_CHUNK_BYTES = 64 * 1024

# Vehicular highway classes -> (roadClass 0..6, default speed km/h)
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
    size = path.stat().st_size
    if size < PMTILES_MIN_HEADER_BYTES:
        return False
    with path.open("rb") as f:
        head = f.read(len(PMTILES_MAGIC))
    return head == PMTILES_MAGIC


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
    Strictly validates an `.aroute` v1 binary file byte-for-byte against
    the invariants enforced by `OfflineArouteFormat.kt`.
    """
    if not path.is_file():
        raise ValueError(f"Missing .aroute file: {path}")
    file_size = path.stat().st_size
    if file_size < HEADER_BYTES or file_size > MAX_AROUTE_FILE_BYTES:
        raise ValueError(f"Invalid .aroute file size: {file_size}")

    with path.open("rb") as f:
        header_raw = f.read(HEADER_BYTES)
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
        ) = HEADER_STRUCT.unpack(header_raw)

        if magic != AROUTE_MAGIC:
            raise ValueError(f"Bad magic: {magic!r}")
        if version != AROUTE_FORMAT_VERSION:
            raise ValueError(f"Unsupported formatVersion: {version}")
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

        expected_str_offset = HEADER_BYTES + node_count * NODE_BYTES + edge_count * EDGE_BYTES * 2
        if string_table_offset != expected_str_offset:
            raise ValueError(
                f"stringTableOffset mismatch: got {string_table_offset}, expected {expected_str_offset}"
            )
        if grid_offset < string_table_offset + 4:
            raise ValueError("gridOffset precedes string table")

        expected_file_size = grid_offset + grid_cells * GRID_CELL_BYTES + node_count * 4
        if file_size != expected_file_size:
            raise ValueError(
                f"Exact file size mismatch: got {file_size}, expected {expected_file_size}"
            )

        # Verify nodes CSR ranges
        f.seek(HEADER_BYTES)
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

        # Verify string table count and UTF-8 entries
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

        # Verify forward & reverse edges
        fwd_edge_start_off = HEADER_BYTES + node_count * NODE_BYTES
        rev_edge_start_off = fwd_edge_start_off + edge_count * EDGE_BYTES
        for label, base_off in (("fwd", fwd_edge_start_off), ("rev", rev_edge_start_off)):
            f.seek(base_off)
            for e_idx in range(edge_count):
                peer_node, _len_m, _time_s, road_class, _flags, _res, name_id = EDGE_STRUCT.unpack(
                    f.read(EDGE_BYTES)
                )
                if not (0 <= peer_node < node_count):
                    raise ValueError(f"{label} edge {e_idx} peer node out of bounds: {peer_node}")
                if not (0 <= road_class <= 6):
                    raise ValueError(f"{label} edge {e_idx} roadClass out of bounds: {road_class}")
                if name_id != -1 and not (0 <= name_id < string_count):
                    raise ValueError(f"{label} edge {e_idx} nameId out of bounds: {name_id}")

        # Verify spatial grid index covers every node exactly once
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
) -> Tuple[List[Tuple[float, float]], List[Tuple[int, int, int, int, int, int, Optional[str]]]]:
    min_lat, max_lat, min_lon, max_lon = bbox
    raw_edges: List[Tuple[int, int, int, int, int, int, Optional[str]]] = []
    used_osm_ids: Set[int] = set()

    for nd_refs, tags in ways:
        profile = _should_keep_way(tags)
        if profile is None or len(nd_refs) < 2:
            continue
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
        name = (tags.get("name") or tags.get("ref") or "").strip() or None

        for i in range(len(nd_refs) - 1):
            a_id = nd_refs[i]
            b_id = nd_refs[i + 1]
            if a_id == b_id:
                continue
            a_coord = node_coords.get(a_id)
            b_coord = node_coords.get(b_id)
            if a_coord is None or b_coord is None:
                continue
            a_lat, a_lon = a_coord
            b_lat, b_lon = b_coord
            if not (min_lat <= a_lat <= max_lat and min_lon <= a_lon <= max_lon):
                continue
            if not (min_lat <= b_lat <= max_lat and min_lon <= b_lon <= max_lon):
                continue

            dist_m = max(1, min(65_535, int(round(haversine_meters(a_lat, a_lon, b_lat, b_lon)))))
            time_s = max(1, min(65_535, int(round(dist_m / speed_mps))))
            flags = 0
            if is_roundabout:
                flags |= EDGE_FLAG_ROUNDABOUT
            if way_toll or a_id in toll_nodes or b_id in toll_nodes:
                flags |= EDGE_FLAG_TOLL

            if direction in (0, 1):
                raw_edges.append((a_id, b_id, dist_m, time_s, road_class, flags, name))
                used_osm_ids.add(a_id)
                used_osm_ids.add(b_id)
            if direction in (0, -1):
                raw_edges.append((b_id, a_id, dist_m, time_s, road_class, flags, name))
                used_osm_ids.add(a_id)
                used_osm_ids.add(b_id)

    if not used_osm_ids or not raw_edges:
        raise ValueError("No drivable roads/nodes found inside bbox; refusing to emit empty .aroute")

    sorted_osm_ids = sorted(used_osm_ids)
    osm_to_idx = {osm_id: idx for idx, osm_id in enumerate(sorted_osm_ids)}
    nodes = [node_coords[osm_id] for osm_id in sorted_osm_ids]
    edges = [
        (osm_to_idx[u], osm_to_idx[v], dist_m, time_s, rc, fl, nm)
        for (u, v, dist_m, time_s, rc, fl, nm) in raw_edges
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


def write_aroute_binary(
    dest_path: Path,
    nodes: List[Tuple[float, float]],
    edges: List[Tuple[int, int, int, int, int, int, Optional[str]]],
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
        if la < min_lat_e6:
            min_lat_e6 = la
        if la > max_lat_e6:
            max_lat_e6 = la
        if lo < min_lon_e6:
            min_lon_e6 = lo
        if lo > max_lon_e6:
            max_lon_e6 = lo
    if min_lat_e6 == max_lat_e6:
        max_lat_e6 += 1_000
    if min_lon_e6 == max_lon_e6:
        max_lon_e6 += 1_000

    grid_rows = max(1, ((max_lat_e6 - min_lat_e6) // cell_size_e6) + 1)
    grid_cols = max(1, ((max_lon_e6 - min_lon_e6) // cell_size_e6) + 1)
    grid_cells = grid_rows * grid_cols
    if grid_cells > MAX_GRID_CELLS:
        raise ValueError(
            f"gridCellCount {grid_cells} exceeds MAX_GRID_CELLS ({MAX_GRID_CELLS}); increase --cell-size-e6"
        )

    # Deduplicated UTF-8 string table
    str_to_id: Dict[str, int] = {}
    str_bytes_list: List[bytes] = []

    def intern(name: Optional[str]) -> int:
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

    fwd_adj: List[List[Tuple[int, int, int, int, int, int]]] = [[] for _ in range(node_count)]
    rev_adj: List[List[Tuple[int, int, int, int, int, int]]] = [[] for _ in range(node_count)]
    for u, v, length_m, time_s, rc, flags, name in edges:
        name_id = intern(name)
        fwd_adj[u].append((v, length_m, time_s, rc, flags, name_id))
        rev_adj[v].append((u, length_m, time_s, rc, flags, name_id))

    grid_buckets: List[List[int]] = [[] for _ in range(grid_cells)]
    for idx in range(node_count):
        row = max(0, min(grid_rows - 1, (node_lat_e6[idx] - min_lat_e6) // cell_size_e6))
        col = max(0, min(grid_cols - 1, (node_lon_e6[idx] - min_lon_e6) // cell_size_e6))
        grid_buckets[row * grid_cols + col].append(idx)

    string_offsets: List[int] = []
    running_str_off = 0
    for b in str_bytes_list:
        string_offsets.append(running_str_off)
        running_str_off += 2 + len(b)

    string_table_offset = HEADER_BYTES + node_count * NODE_BYTES + edge_count * 2 * EDGE_BYTES
    grid_offset = string_table_offset + 4 + len(str_bytes_list) * 4 + running_str_off
    expected_total_size = grid_offset + grid_cells * GRID_CELL_BYTES + node_count * 4
    if expected_total_size > MAX_AROUTE_FILE_BYTES:
        raise ValueError(
            f"Projected .aroute size {expected_total_size} exceeds MAX_AROUTE_FILE_BYTES ({MAX_AROUTE_FILE_BYTES})"
        )

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_name(dest_path.name + ".tmp")
    try:
        with tmp_path.open("wb") as f:
            # 1. Header (64 B)
            f.write(
                HEADER_STRUCT.pack(
                    AROUTE_MAGIC,
                    AROUTE_FORMAT_VERSION,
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
                )
            )
            # 2. Nodes (24 B each)
            fwd_cursor = 0
            rev_cursor = 0
            for idx in range(node_count):
                fc = len(fwd_adj[idx])
                rc = len(rev_adj[idx])
                f.write(
                    NODE_STRUCT.pack(
                        node_lat_e6[idx],
                        node_lon_e6[idx],
                        fwd_cursor,
                        fc,
                        rev_cursor,
                        rc,
                    )
                )
                fwd_cursor += fc
                rev_cursor += rc
            # 3. Forward edges (16 B each)
            for idx in range(node_count):
                for target, lm, ts, rc, fl, nid in fwd_adj[idx]:
                    f.write(EDGE_STRUCT.pack(target, lm, ts, rc, fl, 0, nid))
            # 4. Reverse edges (16 B each)
            for idx in range(node_count):
                for source, lm, ts, rc, fl, nid in rev_adj[idx]:
                    f.write(EDGE_STRUCT.pack(source, lm, ts, rc, fl, 0, nid))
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


def load_config(config_path: Path) -> Dict:
    data = json.loads(config_path.read_text(encoding="utf-8"))
    if "regions" not in data or not isinstance(data["regions"], list):
        raise ValueError("regions_config.json must contain a 'regions' list")
    seen_ids: Set[str] = set()
    for reg in data["regions"]:
        rid = reg.get("id", "")
        if not isinstance(rid, str) or not is_safe_region_id(rid):
            raise ValueError(f"Unsafe or invalid region id: {rid!r}")
        if rid in seen_ids:
            raise ValueError(f"Duplicate region id: {rid}")
        seen_ids.add(rid)
        validate_bbox(reg["bbox"])
        osm_url = reg.get("osmSourceUrl", "")
        if osm_url and not str(osm_url).startswith("https://"):
            raise ValueError(f"osmSourceUrl must start with https:// for region {rid}")
    return data


def build_arg_parser() -> argparse.ArgumentParser:
    script_dir = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(
        description="Build offline regional .pmtiles + .aroute v1 packs and catalog.json for Aureon Drive."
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
                f"[aroute] OK {aroute_dest.name} "
                f"(nodes={stats['nodeCount']}, edges={stats['edgeCount']}, bytes={stats['fileSizeBytes']})"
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
