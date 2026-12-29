import hashlib
import json
import struct
import tempfile
import unittest
from pathlib import Path

import build_region_pack as brp


SYNTHETIC_OSM = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6">
  <node id="1" lat="-37.8000" lon="-72.7000" />
  <node id="2" lat="-37.8000" lon="-72.6950" />
  <node id="3" lat="-37.8050" lon="-72.6950" />
  <node id="4" lat="-37.8060" lon="-72.6940" />
  <node id="5" lat="-37.8100" lon="-72.6940" />
  <node id="6" lat="-37.8150" lon="-72.6900" />
  <!-- Footway-only node and isolated node must be pruned -->
  <node id="7" lat="-37.8020" lon="-72.6980" />
  <node id="8" lat="-37.8025" lon="-72.6985" />
  <node id="9" lat="-37.8090" lon="-72.6990" />

  <way id="101">
    <nd ref="1" /><nd ref="2" />
    <tag k="highway" v="primary" />
    <tag k="name" v="Av. Caupolicán" />
    <tag k="maxspeed" v="50" />
  </way>
  <way id="102">
    <nd ref="2" /><nd ref="3" />
    <tag k="highway" v="secondary" />
    <tag k="name" v="Los Confines" />
    <tag k="oneway" v="yes" />
  </way>
  <way id="103">
    <nd ref="3" /><nd ref="4" />
    <tag k="highway" v="tertiary" />
    <tag k="name" v="Rotonda Sur" />
    <tag k="junction" v="roundabout" />
  </way>
  <way id="104">
    <nd ref="4" /><nd ref="5" />
    <tag k="highway" v="trunk" />
    <tag k="name" v="Acceso Peaje" />
    <tag k="oneway" v="yes" />
    <tag k="toll" v="yes" />
  </way>
  <way id="105">
    <nd ref="7" /><nd ref="8" />
    <tag k="highway" v="footway" />
    <tag k="name" v="Sendero Peatonal" />
  </way>
</osm>
"""

TEST_BBOX = (-37.82, -37.79, -72.71, -72.68)


class BuildRegionPackTest(unittest.TestCase):
    def test_build_aroute_from_xml_and_byte_level_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            osm_file = tmp_dir / "angol.osm"
            osm_file.write_text(SYNTHETIC_OSM, encoding="utf-8")
            aroute_file = tmp_dir / "cl-araucania.aroute"

            stats = brp.build_aroute_from_osm(osm_file, aroute_file, TEST_BBOX, cell_size_e6=20_000)
            # 5 drivable nodes (1..5); footway nodes (7,8) and isolated node (9) pruned
            self.assertEqual(stats["nodeCount"], 5)
            # bidirectional(2) + oneway(1) + roundabout(1) + toll_oneway(1) = 5 directed edges
            self.assertEqual(stats["edgeCount"], 5)
            self.assertFalse((tmp_dir / "cl-araucania.aroute.tmp").exists())

            verified = brp.verify_aroute_binary(aroute_file)
            self.assertEqual(verified["nodeCount"], 5)
            self.assertEqual(verified["edgeCount"], 5)

            data = aroute_file.read_bytes()
            (
                magic,
                version,
                _min_lat_e6,
                _max_lat_e6,
                _min_lon_e6,
                _max_lon_e6,
                node_count,
                edge_count,
                grid_rows,
                grid_cols,
                _cell_size_e6,
                str_off,
                grid_off,
            ) = brp.HEADER_STRUCT.unpack_from(data, 0)

            self.assertEqual(magic, b"AROUTE01")
            self.assertEqual(version, 1)
            self.assertEqual(str_off, 64 + node_count * 24 + edge_count * 16 * 2)
            self.assertEqual(len(data), grid_off + grid_rows * grid_cols * 8 + node_count * 4)

            # Decode UTF-8 strings and verify accented Spanish street name
            (str_count,) = struct.unpack_from(">i", data, str_off)
            str_data_start = str_off + 4 + str_count * 4
            decoded_strings = []
            for i in range(str_count):
                (rel,) = struct.unpack_from(">i", data, str_off + 4 + i * 4)
                pos = str_data_start + rel
                (slen,) = struct.unpack_from(">H", data, pos)
                decoded_strings.append(data[pos + 2 : pos + 2 + slen].decode("utf-8"))
            self.assertIn("Av. Caupolicán", decoded_strings)
            self.assertIn("Los Confines", decoded_strings)

            # Verify forward vs reverse edge flags parity
            fwd_off = 64 + node_count * 24
            rev_off = fwd_off + edge_count * 16
            fwd_flags = [brp.EDGE_STRUCT.unpack_from(data, fwd_off + i * 16)[4] for i in range(edge_count)]
            rev_flags = [brp.EDGE_STRUCT.unpack_from(data, rev_off + i * 16)[4] for i in range(edge_count)]
            self.assertEqual(sorted(fwd_flags), sorted(rev_flags))
            self.assertIn(brp.EDGE_FLAG_ROUNDABOUT, fwd_flags)
            self.assertIn(brp.EDGE_FLAG_TOLL, fwd_flags)

            # Verify grid covers every node exactly once
            total_in_grid = 0
            for c in range(grid_rows * grid_cols):
                _st, cnt = brp.GRID_CELL_STRUCT.unpack_from(data, grid_off + c * 8)
                total_in_grid += cnt
            self.assertEqual(total_in_grid, node_count)

    def test_empty_osm_fails_without_leaving_corrupt_aroute(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            osm_file = tmp_dir / "empty.osm"
            osm_file.write_text(
                '<?xml version="1.0"?><osm><node id="1" lat="-37.8" lon="-72.7"/></osm>',
                encoding="utf-8",
            )
            aroute_file = tmp_dir / "empty.aroute"
            with self.assertRaises(ValueError):
                brp.build_aroute_from_osm(osm_file, aroute_file, TEST_BBOX)
            self.assertFalse(aroute_file.exists())

    def test_catalog_emission_skip_pmtiles_and_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            out_dir = tmp_dir / "dist"
            out_dir.mkdir()
            osm_file = tmp_dir / "angol.osm"
            osm_file.write_text(SYNTHETIC_OSM, encoding="utf-8")

            # 1) --skip-pmtiles with NO .pmtiles on disk -> builds .aroute but skips catalog entry
            rc = brp.main(
                [
                    "--region",
                    "cl-araucania",
                    "--out-dir",
                    str(out_dir),
                    "--base-url",
                    "https://cdn.example.org/maps/",
                    "--osm-input",
                    str(osm_file),
                    "--skip-pmtiles",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue((out_dir / "cl-araucania.aroute").is_file())
            self.assertFalse((out_dir / "catalog.json").exists())

            # 2) Seed existing catalog + valid .pmtiles -> emits valid merged catalog.json
            existing_catalog = {
                "schemaVersion": 1,
                "updatedAt": "2026-01-01T00:00:00Z",
                "regions": [
                    {
                        "id": "cl-biobio",
                        "countryCode": "CL",
                        "countryName": "Chile",
                        "name": "Biobío",
                        "version": "2026.01",
                        "minLat": -38.5,
                        "maxLat": -36.4,
                        "minLon": -73.7,
                        "maxLon": -70.95,
                        "pmtilesUrl": "https://cdn.example.org/maps/cl-biobio.pmtiles",
                        "pmtilesSizeBytes": 1000,
                    }
                ],
            }
            (out_dir / "catalog.json").write_text(json.dumps(existing_catalog), encoding="utf-8")
            pmtiles_bytes = b"PMTiles\x03" + b"\x00" * 128
            pmtiles_path = out_dir / "cl-araucania.pmtiles"
            pmtiles_path.write_bytes(pmtiles_bytes)

            rc = brp.main(
                [
                    "--region",
                    "cl-araucania",
                    "--out-dir",
                    str(out_dir),
                    "--base-url",
                    "https://cdn.example.org/maps/",
                    "--osm-input",
                    str(osm_file),
                    "--skip-pmtiles",
                    "--merge-existing-catalog",
                ]
            )
            self.assertEqual(rc, 0)
            catalog = json.loads((out_dir / "catalog.json").read_text(encoding="utf-8"))
            self.assertEqual(catalog["schemaVersion"], 1)
            ids = {r["id"] for r in catalog["regions"]}
            self.assertEqual(ids, {"cl-araucania", "cl-biobio"})

            araucania = next(r for r in catalog["regions"] if r["id"] == "cl-araucania")
            self.assertEqual(araucania["pmtilesUrl"], "https://cdn.example.org/maps/cl-araucania.pmtiles")
            self.assertEqual(araucania["arouteUrl"], "https://cdn.example.org/maps/cl-araucania.aroute")
            self.assertEqual(araucania["pmtilesSha256"], hashlib.sha256(pmtiles_bytes).hexdigest())
            self.assertEqual(len(araucania["arouteSha256"]), 64)
            self.assertNotIn("//cl-araucania", araucania["pmtilesUrl"])

    def test_validation_rejects_unsafe_inputs(self):
        self.assertFalse(brp.is_safe_region_id("../evil"))
        self.assertFalse(brp.is_safe_region_id("CL_Araucania"))
        self.assertTrue(brp.is_safe_region_id("cl-araucania"))
        self.assertTrue(brp.is_safe_region_id("cl-completo"))
        with self.assertRaises(ValueError):
            brp.validate_bbox({"minLat": -37.0, "maxLat": -38.0, "minLon": -73.0, "maxLon": -72.0})
        with self.assertRaises(ValueError):
            brp.normalize_base_url("http://insecure.example.org/maps")

    def test_repo_regions_config_is_valid(self):
        cfg_path = Path(__file__).resolve().parent / "regions_config.json"
        cfg = brp.load_config(cfg_path)
        self.assertEqual(
            cfg.get("defaultBaseUrl"),
            "https://github.com/AureonDrive/offline-maps/releases/download/offline-maps-v1",
        )
        regions = cfg["regions"]
        self.assertFalse(any(r["id"] == "cl-macrozona-sur" for r in regions))
        chile_individual = [r for r in regions if r["countryCode"] == "CL" and not r.get("isCountryPack")]
        country_packs = [r for r in regions if r.get("isCountryPack")]
        latam_examples = [r for r in regions if r["countryCode"] != "CL"]
        self.assertEqual(len(chile_individual), 16)
        self.assertTrue(all(r.get("enabled") is True for r in chile_individual))
        self.assertEqual(len(country_packs), 1)
        self.assertEqual(country_packs[0]["id"], "cl-completo")
        self.assertTrue(country_packs[0].get("enabled") is True)
        self.assertEqual(len(latam_examples), 5)
        self.assertTrue(all(r.get("enabled") is False for r in latam_examples))

    def test_country_pack_flag_propagates_to_catalog_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            pm = Path(tmp) / "cl-completo.pmtiles"
            pm.write_bytes(b"PMTiles\x03" + b"\x00" * 128)
            region = {
                "id": "cl-completo",
                "countryCode": "CL",
                "countryName": "Chile",
                "name": "Chile Completo",
                "isCountryPack": True,
                "bbox": {"minLat": -56.0, "maxLat": -17.5, "minLon": -75.7, "maxLon": -66.4},
            }
            entry = brp.build_catalog_entry(region, "2026.12", "https://cdn.example.org", pm, None)
            self.assertTrue(entry.get("isCountryPack"))


if __name__ == "__main__":
    unittest.main()
