import json
import re
import unittest
from pathlib import Path

from server import app


ROOT = Path(__file__).resolve().parents[1]


class MobileResponsiveWebTests(unittest.TestCase):
    def test_pwa_manifest_is_valid_linked_and_served(self):
        manifest_path = ROOT / "manifest.json"
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "MeowBillion")
        self.assertEqual(manifest["display"], "standalone")
        self.assertEqual(manifest["theme_color"], "#0ABAB5")
        self.assertGreaterEqual(len(manifest["icons"]), 1)

        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('rel="manifest" href="manifest.json', html)
        self.assertIn('viewport-fit=cover', html)
        self.assertIn('name="theme-color" content="#0ABAB5"', html)

        client = app.test_client()
        with client.get("/manifest.json") as res:
            self.assertEqual(res.status_code, 200)
            self.assertEqual(json.loads(res.data)["short_name"], "MeowBillion")

    def test_all_seven_views_are_reachable_from_mobile_navigation(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        bottom_section = html.split('id="mobile-bottom-nav"', 1)[1].split('<!-- Application Script -->', 1)[0]
        mobile_views = set(re.findall(r'data-view="([^"]+)"', bottom_section))
        expected_views = {
            "dashboard",
            "monthly-analysis",
            "transactions",
            "travel-analysis",
            "rental-analysis",
            "category-config",
            "settings",
        }
        self.assertEqual(mobile_views, expected_views)
        self.assertIn('id="mobile-more-signout"', bottom_section)

    def test_mobile_chrome_is_hidden_on_desktop_and_isolated_to_768px_media_query(self):
        css = (ROOT / "styles.css").read_text(encoding="utf-8")
        marker = "MOBILE RESPONSIVE ADAPTATION"
        self.assertIn(marker, css)
        mobile_block = css.split(marker, 1)[1]
        before_media, after_media = mobile_block.split("@media (max-width: 768px)", 1)

        # Desktop defaults MUST hide all mobile-only elements so desktop (>768px) is untouched.
        for selector in (
            ".mobile-brand-chip",
            ".mobile-filter-toggle-btn",
            ".mobile-bottom-nav",
            ".mobile-more-backdrop",
            ".mobile-more-sheet",
        ):
            self.assertIn(selector, before_media)
        self.assertIn("display: none;", before_media)

        # Mobile media query covers all 7 views and key mobile ergonomics.
        for expected in (
            "min-height: 100dvh;",
            ".sidebar {\n        display: none !important;",
            ".mobile-bottom-nav {",
            "grid-template-columns: repeat(2, minmax(0, 1fr));",
            ".filter-card:not(.mobile-filters-open)",
            "grid-template-columns: repeat(6, minmax(0, 1fr));",
            ".transaction-table tbody > tr.detail-row[style*=\"table-row\"]",
            ".analysis-grid {\n        grid-template-columns: minmax(0, 1fr);",
            ".category-config-grid {\n        grid-template-columns: minmax(0, 1fr);",
            ".settings-schedule-form {\n        grid-template-columns: minmax(0, 1fr);",
            "position: sticky;\n        left: 0;",
            "table-layout: auto;\n        min-width: max-content;",
            "tr:not(.detail-row):not(.create-form-row):not(.create-trigger-row):has(> td[colspan])",
            "max-width: 124px;",
            "max-width: 138px;",
        ):
            self.assertIn(expected, after_media)

    def test_app_js_wires_mobile_navigation_more_sheet_and_filter_badge(self):
        js = (ROOT / "app.js").read_text(encoding="utf-8")
        for snippet in (
            "function setupMobileNavigation()",
            "function setMobileMoreSheetOpen(open)",
            "function updateMobileFilterBadge()",
            "mobile-more-user-name",
            "mobile-more-signout",
            "mobile-filters-open",
        ):
            self.assertIn(snippet, js)


if __name__ == "__main__":
    unittest.main()
