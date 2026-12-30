import unittest
from unittest.mock import patch
from pathlib import Path

from pipeline.manifest import (
    SCHEMA_VERSION,
    artifact_record,
    build_manifest,
    validate_manifest,
    write_manifest,
)
from pipeline.source_registry import ALL_LAYERS, SOURCES, endpoints_for, registry


class RegistryTests(unittest.TestCase):
    def test_unique_and_all_layers_covered(self):
        reg = registry()
        names = [s.name for s in reg]
        self.assertEqual(len(names), len(set(names)))
        self.assertGreaterEqual(len(reg), 30)
        for layer in ALL_LAYERS:
            self.assertTrue(endpoints_for(layer))

    def test_shared_market_panel_is_used_by_all_three_layers(self):
        for name in ("daily", "adj_factor", "daily_basic", "trade_cal"):
            self.assertTrue(any(s.name == name for s in SOURCES))
            self.assertEqual(len(next(s for s in SOURCES if s.name == name).layers), 3)

    def test_candidate_news_only_stock_layer(self):
        spec = next(s for s in SOURCES if s.name == "major_news")
        self.assertEqual(spec.layers, frozenset({"stock"}))


class ManifestTests(unittest.TestCase):
    def sample(self, artifact):
        endpoints = {s.name: {"status": "ok", "calls": 1, "rows": 10, "params": {"asof": "20261230"}}
                     for s in SOURCES}
        return build_manifest(
            as_of="20261230",
            endpoints=endpoints,
            artifacts=[artifact],
            fetch_started_at="2026-12-31T07:00:00+08:00",
            fetch_finished_at="2026-12-31T07:01:00+08:00",
            quality={"trading_day_complete": True, "warnings": []},
        )

    def test_manifest_hash_is_stable(self):
        p = Path(__file__).resolve().parent.parent / "README.md"
        art = artifact_record(p)
        m1 = self.sample(art)
        m2 = self.sample(art)
        self.assertEqual(m1["snapshot_id"], m2["snapshot_id"])
        self.assertTrue(m1["snapshot_id"].startswith("20261230-"))
        self.assertEqual(m1["schema_version"], SCHEMA_VERSION)
        self.assertEqual(art["sha256"], artifact_record(p)["sha256"])

    def test_missing_or_failed_endpoint_is_invalid(self):
        art = {"path": "x", "sha256": "a" * 64}
        m = self.sample(art)
        m["endpoints"]["daily"]["status"] = "failed"
        errors = validate_manifest(m)
        self.assertTrue(any("daily" in e for e in errors))

    def test_expected_endpoint_validation(self):
        art = {"path": "x", "sha256": "a" * 64}
        m = self.sample(art)
        self.assertIn("missing endpoint fake", validate_manifest(m, ["daily", "fake"]))

    def test_write_requires_valid_manifest(self):
        art = {"path": "x", "sha256": "a" * 64}
        m = self.sample(art)
        out = Path(__file__).resolve().parent.parent / "docs" / "manifest-test.json"
        with patch("pathlib.Path.write_text") as write_mock:
            write_manifest(m, out)
            self.assertEqual(write_mock.call_count, 1)
            written = write_mock.call_args.args[0]
            self.assertIn("snapshot_id", written)
        m["endpoints"]["daily"]["status"] = "bad"
        with self.assertRaises(ValueError):
            write_manifest(m, Path("unused.json"))  # validation happens before writing


if __name__ == "__main__":
    unittest.main()
