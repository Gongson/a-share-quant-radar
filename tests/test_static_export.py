import json
import shutil
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path

from pipeline.build_report import render_report
from pipeline.build_static import PLACEHOLDER, build_static
from pipeline.run_daily import extract_candidates

ROOT = Path(__file__).resolve().parent.parent


@contextmanager
def temp_workspace():
    # Keep temporary trees inside the session workspace: on Windows, tempfile
    # cleanup outside the workspace can hit sandbox ACL denials.
    path = ROOT / ".tmp-tests" / uuid.uuid4().hex
    path.mkdir(parents=True, exist_ok=True)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def minimal_payload(**quality_overrides):
    quality = {
        "is_demo": False, "is_smoke": False, "production_ready": True,
        "coverage": {}, "limitations": [],
    }
    quality.update(quality_overrides)
    return {
        "as_of": "2026-12-29", "generated_at": "2026-12-30T07:00:00+08:00",
        "snapshot_id": "20261229-test", "mode": "unified-live", "title": "测试",
        "market": {"scores": {"T": 32.2, "H": 38.5, "F": 58.2, "V": 57.5, "R": 21.4},
                   "state": {"title": "全面退潮 / 冰点"}, "risk_gate": {"permission": "回避", "reasons": ["冰点"]},
                   "indicators": [], "scores_reliable": True},
        "industry": {"selected": ["D1"], "eligible_count": 1, "candidate_count": 1,
                     "candidates": [{"id": "D1", "name": "测试方向", "type_label": "概念题材",
                                     "dir_score": 60.0, "hot": 70.0, "state": "确认热点",
                                     "rank": 1, "selected": True, "effective_members": 16}]},
        "stock": {"candidates": [], "final_top20": []},
        "parameters": {}, "quality": quality,
    }


class StaticExportTests(unittest.TestCase):
    def make_public(self, root: Path, template: str | None = None) -> Path:
        public = root / "public"
        public.mkdir()
        (public / "index.html").write_text(
            template if template is not None
            else f'<html><script id="initial-data" type="application/json">{PLACEHOLDER}</script></html>',
            encoding="utf-8")
        (public / "app.js").write_text("// app", encoding="utf-8")
        (public / "styles.css").write_text("body{}", encoding="utf-8")
        return public

    def test_exports_injected_html_assets_data_and_report(self):
        with temp_workspace() as root:
            public = self.make_public(root)
            dashboard = root / "dashboard.json"
            dashboard.write_text(json.dumps(minimal_payload(), ensure_ascii=False), encoding="utf-8")
            summary = build_static(dashboard, root / "dist", public)
            html = (root / "dist" / "index.html").read_text(encoding="utf-8")
            self.assertNotIn(PLACEHOLDER, html)
            self.assertIn("20261229-test", html)
            self.assertIn('"mode":"unified-live"', html)
            self.assertTrue((root / "dist" / "app.js").is_file())
            self.assertTrue((root / "dist" / "styles.css").is_file())
            self.assertTrue((root / "dist" / ".nojekyll").is_file())
            data = json.loads((root / "dist" / "data" / "unified_dashboard.json").read_text(encoding="utf-8"))
            self.assertEqual(data["as_of"], "2026-12-29")
            report = (root / "dist" / "report.md").read_text(encoding="utf-8")
            self.assertIn("测试方向", report)
            self.assertIn("全面退潮", report)
            self.assertFalse(summary["isDemo"])

    def test_script_breakout_is_escaped(self):
        with temp_workspace() as root:
            public = self.make_public(root)
            payload = minimal_payload()
            payload["market"]["state"]["title"] = "</script><script>alert(1)</script>&\u2028"
            dashboard = root / "dashboard.json"
            dashboard.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            build_static(dashboard, root / "dist", public)
            html = (root / "dist" / "index.html").read_text(encoding="utf-8")
            self.assertNotIn("</script><script>alert(1)</script>", html)
            self.assertIn("\\u003c/script\\u003e\\u003cscript\\u003ealert(1)", html)
            self.assertIn("\\u0026", html)
            self.assertIn("\\u2028", html)

    def test_refuses_demo_smoke_and_non_production_by_default(self):
        cases = [
            minimal_payload(is_demo=True),
            minimal_payload(is_smoke=True),
            minimal_payload(production_ready=False),
        ]
        for payload in cases:
            with self.subTest(payload=payload["quality"]):
                with temp_workspace() as root:
                    public = self.make_public(root)
                    dashboard = root / "dashboard.json"
                    dashboard.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                    with self.assertRaises(SystemExit):
                        build_static(dashboard, root / "dist", public)

    def test_requires_exactly_one_placeholder(self):
        for template in ("<html>no placeholder</html>", PLACEHOLDER + PLACEHOLDER):
            with self.subTest(template=template):
                with temp_workspace() as root:
                    public = self.make_public(root, template)
                    dashboard = root / "dashboard.json"
                    dashboard.write_text(json.dumps(minimal_payload()), encoding="utf-8")
                    with self.assertRaises(SystemExit):
                        build_static(dashboard, root / "dist", public)


class CandidateExtractionTests(unittest.TestCase):
    def test_unions_only_selected_direction_members(self):
        payload = {
            "selected": ["A", "B"],
            "direction_members": {"A": ["000001.SZ", "000002.SZ"], "B": ["000002.SZ"], "C": ["999999.SZ"]},
        }
        selected, codes = extract_candidates(payload)
        self.assertEqual(selected, ["A", "B"])
        self.assertEqual(codes, ["000001.SZ", "000002.SZ"])

    def test_accepts_object_selected_and_no_padding(self):
        payload = {"selected": [{"id": "B"}], "directionMembers": {"B": []}}
        selected, codes = extract_candidates(payload)
        self.assertEqual(selected, ["B"])
        self.assertEqual(codes, [])

    def test_report_handles_empty_layers(self):
        text = render_report({"as_of": "x", "market": {}, "industry": {}, "stock": {}, "quality": {}})
        self.assertIn("当日没有符合准入条件的方向", text)
        self.assertIn("当日没有通过硬门槛的候选", text)


if __name__ == "__main__":
    unittest.main()
