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

SANTIAGO_SYNTHETIC_OSM = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6">
  <node id="1" lat="-33.4450" lon="-70.6600" />
  <node id="2" lat="-33.4450" lon="-70.6550" />
  <node id="3" lat="-33.4500" lon="-70.6550" />
  <node id="4" lat="-33.4510" lon="-70.6540" />
  <way id="201">
    <nd ref="1" /><nd ref="2" />
    <tag k="highway" v="primary" />
    <tag k="name" v="Av. Alameda" />
    <tag k="maxspeed" v="50" />
  </way>
  <way id="202">
    <nd ref="2" /><nd ref="3" />
    <tag k="highway" v="secondary" />
    <tag k="name" v="Paseo Ahumada" />
    <tag k="oneway" v="yes" />
  </way>
  <way id="203">
    <nd ref="3" /><nd ref="4" />
    <tag k="highway" v="tertiary" />
    <tag k="name" v="Calle Bandera" />
  </way>
</osm>
"""


class BuildRegionPackTest(unittest.TestCase):
    def test_build_aroute_v2_from_xml_and_byte_level_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            osm_file = tmp_dir / "angol.osm"
            osm_file.write_text(SYNTHETIC_OSM, encoding="utf-8")
            aroute_file = tmp_dir / "cl-araucania.aroute"

            stats = brp.build_aroute_from_osm(osm_file, aroute_file, TEST_BBOX, cell_size_e6=20_000)
            self.assertEqual(stats["nodeCount"], 5)
            self.assertEqual(stats["edgeCount"], 5)
            self.assertEqual(stats["geomCount"], 0)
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
                geom_off,
            ) = brp.HEADER_V2_STRUCT.unpack_from(data, 0)

            self.assertEqual(magic, b"AROUTE01")
            self.assertEqual(version, 2)
            self.assertEqual(str_off, 72 + node_count * 24 + edge_count * 20 * 2)
            self.assertEqual(geom_off, grid_off + grid_rows * grid_cols * 8 + node_count * 4)
            # geomCount == 0 occupies exactly 8 bytes
            self.assertEqual(len(data), geom_off + 8)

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

            # Verify forward vs reverse edge flags parity (never inverted)
            fwd_off = 72 + node_count * 24
            rev_off = fwd_off + edge_count * 20
            fwd_flags = [brp.EDGE_V2_STRUCT.unpack_from(data, fwd_off + i * 20)[4] for i in range(edge_count)]
            rev_flags = [brp.EDGE_V2_STRUCT.unpack_from(data, rev_off + i * 20)[4] for i in range(edge_count)]
            self.assertEqual(sorted(fwd_flags), sorted(rev_flags))
            self.assertIn(brp.EDGE_FLAG_ROUNDABOUT, fwd_flags)
            self.assertIn(brp.EDGE_FLAG_TOLL, fwd_flags)

    def test_contraction_dedup_loop_and_zigzag_roundtrip(self):
        # ZigZag + LEB128 exact round-trip including negative deltas
        for val in (0, 1, -1, 127, -128, 12_345, -54_321, 1_000_000, -1_000_000):
            encoded = brp.encode_varint_u32(brp.zigzag_encode_32(val))
            decoded_u, _ = brp.decode_varint_u32(encoded, 0, len(encoded))
            self.assertEqual(brp.zigzag_decode_32(decoded_u), val)

        # Curved bidirectional way should contract interior nodes & deduplicate geometry to 1 entry
        curved_osm = """<?xml version="1.0" encoding="UTF-8"?>
        <osm version="0.6">
          <node id="1" lat="-37.8000" lon="-72.7000" />
          <node id="2" lat="-37.8008" lon="-72.6990" />
          <node id="3" lat="-37.8012" lon="-72.6980" />
          <node id="4" lat="-37.8000" lon="-72.6970" />
          <way id="10">
            <nd ref="1"/><nd ref="2"/><nd ref="3"/><nd ref="4"/>
            <tag k="highway" v="secondary"/><tag k="name" v="Curva"/>
          </way>
        </osm>"""
        with tempfile.TemporaryDirectory() as tmp:
            osm_f = Path(tmp) / "curved.osm"
            osm_f.write_text(curved_osm, encoding="utf-8")
            out_f = Path(tmp) / "curved.aroute"
            stats = brp.build_aroute_from_osm(osm_f, out_f, TEST_BBOX)
            self.assertEqual(stats["nodeCount"], 2)
            self.assertEqual(stats["edgeCount"], 2)
            self.assertEqual(stats["geomCount"], 1)

        # Closed loop promotes midpoint -> no self-loops
        loop_osm = """<?xml version="1.0" encoding="UTF-8"?>
        <osm version="0.6">
          <node id="1" lat="-37.8000" lon="-72.7000" />
          <node id="2" lat="-37.8000" lon="-72.6995" />
          <node id="3" lat="-37.8005" lon="-72.6995" />
          <node id="4" lat="-37.8005" lon="-72.7000" />
          <way id="20">
            <nd ref="1"/><nd ref="2"/><nd ref="3"/><nd ref="4"/><nd ref="1"/>
            <tag k="highway" v="tertiary"/><tag k="junction" v="roundabout"/>
          </way>
        </osm>"""
        with tempfile.TemporaryDirectory() as tmp:
            osm_f = Path(tmp) / "loop.osm"
            osm_f.write_text(loop_osm, encoding="utf-8")
            out_f = Path(tmp) / "loop.aroute"
            stats = brp.build_aroute_from_osm(osm_f, out_f, TEST_BBOX)
            self.assertGreaterEqual(stats["nodeCount"], 2)
            self.assertGreaterEqual(stats["edgeCount"], 2)

    def test_adaptive_grid_cell_size_for_continental_bbox(self):
        adapted = brp.choose_adaptive_cell_size_e6(-56_000_000, -17_480_000, -75_700_000, -66_400_000, 20_000)
        rows = ((-17_480_000 - (-56_000_000)) // adapted) + 1
        cols = ((-66_400_000 - (-75_700_000)) // adapted) + 1
        self.assertLessEqual(rows * cols, brp.ADAPTIVE_TARGET_GRID_CELLS)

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
            centro_osm_file = tmp_dir / "santiago.osm"
            centro_osm_file.write_text(SANTIAGO_SYNTHETIC_OSM, encoding="utf-8")

            rc = brp.main(
                [
                    "--region", "cl-sur",
                    "--out-dir", str(out_dir),
                    "--base-url", "https://cdn.example.org/maps/",
                    "--osm-input", str(osm_file),
                    "--skip-pmtiles",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue((out_dir / "cl-sur.aroute").is_file())
            self.assertFalse((out_dir / "catalog.json").exists())

            pmtiles_bytes = b"PMTiles\x03" + b"\x00" * 128
            (out_dir / "cl-sur.pmtiles").write_bytes(pmtiles_bytes)
            (out_dir / "cl-centro.pmtiles").write_bytes(pmtiles_bytes)

            # Simulate rebuild_catalog=true: start clean, merge 2 regions in sequence
            rc = brp.main(
                [
                    "--region", "cl-sur",
                    "--out-dir", str(out_dir),
                    "--base-url", "https://cdn.example.org/maps/",
                    "--osm-input", str(osm_file),
                    "--skip-pmtiles",
                    "--merge-existing-catalog",
                ]
            )
            self.assertEqual(rc, 0)
            rc = brp.main(
                [
                    "--region", "cl-centro",
                    "--out-dir", str(out_dir),
                    "--base-url", "https://cdn.example.org/maps/",
                    "--osm-input", str(centro_osm_file),
                    "--skip-pmtiles",
                    "--merge-existing-catalog",
                ]
            )
            self.assertEqual(rc, 0)
            catalog = json.loads((out_dir / "catalog.json").read_text(encoding="utf-8"))
            self.assertEqual(catalog["schemaVersion"], 1)
            self.assertEqual({r["id"] for r in catalog["regions"]}, {"cl-sur", "cl-centro"})
            sur = next(r for r in catalog["regions"] if r["id"] == "cl-sur")
            centro = next(r for r in catalog["regions"] if r["id"] == "cl-centro")
            self.assertEqual(sur["pmtilesSha256"], hashlib.sha256(pmtiles_bytes).hexdigest())
            self.assertEqual(len(sur["arouteSha256"]), 64)
            self.assertNotIn("//cl-sur", sur["pmtilesUrl"])
            self.assertEqual(centro["includes"], ["cl-rm"])
            self.assertEqual(centro["coreBbox"], [-72.85, -36.2, -69.75, -32.2])
            self.assertIn("Valparaíso", centro["subtitle"])

            # Retrocompatibility when subtitle, includes, coreBbox are omitted
            minimal_entry = brp.build_catalog_entry(
                region={
                    "id": "xx-min",
                    "countryCode": "XX",
                    "countryName": "Test",
                    "name": "Minimal",
                    "bbox": {"minLat": -10.0, "maxLat": -9.0, "minLon": -70.0, "maxLon": -69.0},
                },
                version="2026.12",
                base_url="https://cdn.example.org/maps",
                pmtiles_path=out_dir / "cl-sur.pmtiles",
                aroute_path=None,
            )
            self.assertNotIn("subtitle", minimal_entry)
            self.assertNotIn("includes", minimal_entry)
            self.assertNotIn("coreBbox", minimal_entry)

    def test_validation_rejects_unsafe_inputs(self):
        self.assertFalse(brp.is_safe_region_id("../evil"))
        self.assertFalse(brp.is_safe_region_id("CL_Araucania"))
        self.assertTrue(brp.is_safe_region_id("cl-araucania"))
        self.assertTrue(brp.is_safe_region_id("cl-completo"))
        with self.assertRaises(ValueError):
            brp.validate_bbox({"minLat": -37.0, "maxLat": -38.0, "minLon": -73.0, "maxLon": -72.0})
        with self.assertRaises(ValueError):
            brp.normalize_base_url("http://insecure.example.org/maps")

    def test_load_config_validation_errors(self):
        base_reg = {
            "id": "r-a",
            "countryCode": "CL",
            "countryName": "Chile",
            "name": "A",
            "bbox": {"minLat": -35.0, "maxLat": -34.0, "minLon": -72.0, "maxLon": -71.0},
        }
        cases = [
            # coreBbox outside bbox
            [{"id": "r-a", **base_reg, "coreBbox": {"minLat": -36.0, "maxLat": -34.0, "minLon": -72.0, "maxLon": -71.0}}],
            # non-string subtitle
            [{**base_reg, "subtitle": 123}],
            # unknown include id
            [{**base_reg, "includes": ["missing-id"]}],
            # unsafe include id
            [{**base_reg, "includes": ["../evil"]}],
            # duplicate include id
            [{**base_reg, "id": "r-a", "includes": ["r-b", "r-b"]}, {**base_reg, "id": "r-b"}],
            # self-include
            [{**base_reg, "includes": ["r-a"]}],
            # cycle a -> b -> a
            [{**base_reg, "id": "r-a", "includes": ["r-b"]}, {**base_reg, "id": "r-b", "includes": ["r-a"]}],
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for idx, regs in enumerate(cases):
                cfg_file = Path(tmp) / f"bad_{idx}.json"
                cfg_file.write_text(json.dumps({"regions": regs}), encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"Case {idx} should fail validation"):
                    brp.load_config(cfg_file)

    def test_repo_regions_config_is_valid(self):
        cfg_path = Path(__file__).resolve().parent / "regions_config.json"
        raw_bytes = cfg_path.read_bytes()
        self.assertFalse(raw_bytes.startswith(b"\xef\xbb\xbf"), "regions_config.json must not have UTF-8 BOM")
        raw_text = raw_bytes.decode("utf-8")
        for expected_word in ("Región", "Tarapacá", "Valparaíso", "Ñuble", "Biobío", "La Araucanía", "Los Ríos", "Aysén"):
            self.assertIn(expected_word, raw_text)

        cfg = brp.load_config(cfg_path)
        self.assertEqual(
            cfg.get("defaultBaseUrl"),
            "https://github.com/AureonDrive/offline-maps/releases/download/offline-maps-v1",
        )
        regions = cfg["regions"]
        expected_cl_ids = ["cl-rm", "cl-norte", "cl-centro", "cl-sur", "cl-austral", "cl-completo"]
        cl_regions = [r for r in regions if r["countryCode"] == "CL"]
        self.assertEqual([r["id"] for r in cl_regions], expected_cl_ids)
        self.assertTrue(all(r.get("enabled") is True for r in cl_regions))
        self.assertTrue(all(bool(r.get("subtitle")) for r in cl_regions))

        by_id = {r["id"]: r for r in cl_regions}
        self.assertTrue(by_id["cl-completo"].get("isCountryPack") is True)
        self.assertEqual(by_id["cl-centro"]["includes"], ["cl-rm"])
        self.assertEqual(
            by_id["cl-completo"]["includes"],
            ["cl-rm", "cl-norte", "cl-centro", "cl-sur", "cl-austral"],
        )
        # Positive latitudinal overlap between neighboring macrozones
        self.assertGreater(by_id["cl-centro"]["bbox"]["maxLat"], by_id["cl-norte"]["bbox"]["minLat"])
        self.assertGreater(by_id["cl-sur"]["bbox"]["maxLat"], by_id["cl-centro"]["bbox"]["minLat"])
        self.assertGreater(by_id["cl-austral"]["bbox"]["maxLat"], by_id["cl-sur"]["bbox"]["minLat"])

        latam_examples = [r for r in regions if r["countryCode"] != "CL"]
        self.assertEqual(len(latam_examples), 5)
        self.assertTrue(all(r.get("enabled") is False for r in latam_examples))


if __name__ == "__main__":
    unittest.main()
