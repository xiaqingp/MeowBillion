import gzip
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import auth
import database
from server import app


ROOT = Path(__file__).resolve().parents[1]


class PerformanceOptimizationTests(unittest.TestCase):
    def setUp(self):
        self.original_db = database.DB_FILE
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        database.DB_FILE = os.path.join(self.tmpdir.name, "finance.db")
        database.init_db()
        app.config.update(TESTING=True, SECRET_KEY="test-perf-opt")
        self.client = app.test_client()
        conn = database.get_db()
        try:
            self.user_id = auth.create_user(conn, "perfopt@example.com", "password123", "Perf", "admin")
            conn.commit()
        finally:
            conn.close()

    def tearDown(self):
        database.DB_FILE = self.original_db
        self.tmpdir.cleanup()

    def test_gzip_compression_and_static_cache_headers(self):
        index_res = self.client.get("/", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(index_res.status_code, 200)
        self.assertEqual(index_res.headers.get("Cache-Control"), "no-cache")
        self.assertEqual(index_res.headers.get("Content-Encoding"), "gzip")
        self.assertIn("Accept-Encoding", index_res.headers.get("Vary", ""))
        self.assertIn(b"MeowBillion", gzip.decompress(index_res.data))

        versioned_js = self.client.get("/app.js?v=20261212", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(versioned_js.status_code, 200)
        self.assertIn("immutable", versioned_js.headers.get("Cache-Control", ""))
        self.assertEqual(versioned_js.headers.get("Content-Encoding"), "gzip")
        self.assertIn(b"ensureViewLoaded", gzip.decompress(versioned_js.data))

        vendor_js = self.client.get("/vendor/lucide.min.js?v=20261212", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(vendor_js.status_code, 200)
        self.assertIn("immutable", vendor_js.headers.get("Cache-Control", ""))
        self.assertEqual(vendor_js.headers.get("Content-Encoding"), "gzip")
        self.assertIn(b"createIcons", gzip.decompress(vendor_js.data))

        module_js = self.client.get("/modules/api.js", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(module_js.status_code, 200)
        self.assertIn("max-age=300", module_js.headers.get("Cache-Control", ""))
        self.assertEqual(module_js.headers.get("Content-Encoding"), "gzip")

    def test_index_html_avoids_render_blocking_external_scripts(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        plaid_service = (ROOT / "modules" / "plaid-service.js").read_text(encoding="utf-8")
        app_js = (ROOT / "app.js").read_text(encoding="utf-8")

        self.assertNotIn("unpkg.com/lucide", html)
        self.assertNotIn("cdn.plaid.com/link/v2/stable/link-initialize.js", html)
        self.assertIn('defer src="vendor/lucide.min.js', html)
        self.assertIn('defer src="vendor/chart.umd.min.js', html)
        self.assertIn("ensurePlaidLinkLoaded", plaid_service)
        self.assertIn("ensurePlaidLinkLoaded", app_js)

    def test_empty_transactions_query_short_circuits_and_index_exists(self):
        conn = database.get_db()
        try:
            indexes = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='transactions'"
                ).fetchall()
            }
        finally:
            conn.close()
        self.assertIn("idx_transactions_user_reviewed_date", indexes)

        with self.client.session_transaction() as sess:
            sess["user_id"] = self.user_id

        traced = []
        original_connect = sqlite3.connect

        def tracing_connect(*args, **kwargs):
            c = original_connect(*args, **kwargs)
            c.set_trace_callback(traced.append)
            return c

        sqlite3.connect = tracing_connect
        try:
            res = self.client.get("/api/transactions?page=1&limit=50&reviewed_filter=needs_review")
        finally:
            sqlite3.connect = original_connect

        self.assertEqual(res.status_code, 200)
        payload = res.get_json()
        self.assertEqual(payload["total_count"], 0)
        self.assertEqual(payload["transactions"], [])
        self.assertFalse(
            any("LEFT JOIN accounts" in sql for sql in traced),
            f"Empty count should skip data query: {traced}",
        )

    def test_init_app_lazy_loads_active_view_only(self):
        app_js = (ROOT / "app.js").read_text(encoding="utf-8")
        init_app = app_js.split("async function initApp()", 1)[1].split("function showApp", 1)[0]

        self.assertIn("ensureViewLoaded(initialView)", init_app)
        self.assertNotIn("renderTravelAnalysis()", init_app)
        self.assertNotIn("renderRentalAnalysis()", init_app)
        self.assertNotIn("renderMonthlyAnalysis()", init_app)
        self.assertNotIn("fetchConnectionsApi()", init_app)


if __name__ == "__main__":
    unittest.main()
