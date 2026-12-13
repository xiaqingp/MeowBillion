import os
import re
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

import auth
import cache as app_cache
import database
import server
from server import app


ROOT = Path(__file__).resolve().parents[1]


class OverviewCacheTests(unittest.TestCase):
    def setUp(self):
        self.original_db = database.DB_FILE
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        database.DB_FILE = os.path.join(self.tmpdir.name, "finance.db")
        app_cache.clear_all()
        database.init_db()
        app.config.update(TESTING=True, SECRET_KEY="test-overview-cache")
        self.client = app.test_client()
        conn = database.get_db()
        try:
            self.user_a = auth.create_user(conn, "a@example.com", "password123", "User A", "admin")
            self.user_b = auth.create_user(conn, "b@example.com", "password123", "User B", "user")
            conn.execute(
                """
                INSERT INTO accounts (account_id, user_id, name, type, balance_current, institution_name, active)
                VALUES ('acc-a', ?, 'Checking A', 'depository', 1000.0, 'Bank A', 1),
                       ('acc-b', ?, 'Checking B', 'depository', 5000.0, 'Bank B', 1)
                """,
                (self.user_a, self.user_b),
            )
            conn.execute(
                """
                INSERT INTO transactions
                    (transaction_id, user_id, date, merchant, amount, direction, account_name, type, ipay, pending, reviewed, is_reimbursement)
                VALUES
                    ('tx-a1', ?, '2026-12-05', 'Flight', 120.0, 'outflow', 'acc-a', 'Travel', -120.0, 0, 1, 1),
                    ('tx-a2', ?, '2026-12-06', 'Salary', 2000.0, 'inflow', 'acc-a', 'Income', 2000.0, 0, 1, 0),
                    ('tx-a3', ?, '2026-12-07', 'Groceries', 80.0, 'outflow', 'acc-a', 'Food', -80.0, 0, 1, 0),
                    ('tx-b1', ?, '2026-12-05', 'Hotel B', 500.0, 'outflow', 'acc-b', 'Travel', -500.0, 0, 1, 1)
                """,
                (self.user_a, self.user_a, self.user_a, self.user_b),
            )
            conn.commit()
        finally:
            conn.close()
        app_cache.clear_all()

    def tearDown(self):
        app_cache.clear_all()
        database.DB_FILE = self.original_db
        self.tmpdir.cleanup()

    def _login(self, user_id):
        with self.client.session_transaction() as sess:
            sess["user_id"] = user_id

    def test_overview_endpoints_serve_from_memory_cache_without_scanning_financial_tables(self):
        self._login(self.user_a)
        endpoints = [
            "/api/monthly_analysis",
            "/api/reimbursement_summary",
            "/api/allocation_accounts",
            "/api/allocation_history",
        ]
        # Prime caches
        for ep in endpoints:
            res = self.client.get(ep)
            self.assertEqual(res.status_code, 200)

        # Warm reads MUST hit cache (0 misses, 0 builds) and touch only version tables.
        for ep in endpoints:
            with self.assertLogs("meowbillion.perf", level="INFO") as captured:
                res = self.client.get(ep)
            self.assertEqual(res.status_code, 200)
            log_line = captured.output[-1]
            self.assertIn("cache_hit=1 ", log_line, f"{ep} missed warm cache: {log_line}")
            self.assertIn("cache_miss=0 ", log_line, f"{ep} rebuilt on warm cache: {log_line}")
            self.assertIn("db_conn=1 ", log_line, f"{ep} opened extra DB connections: {log_line}")
            self.assertIn("sql_n=2 ", log_line, f"{ep} ran extra SQL beyond BEGIN + version check: {log_line}")

    def test_mobile_last_used_at_and_sync_metadata_do_not_invalidate_financial_caches(self):
        # Prime caches for user_a
        self._login(self.user_a)
        for ep in ("/api/allocation_accounts", "/api/allocation_history", "/api/monthly_analysis", "/api/reimbursement_summary"):
            self.assertEqual(self.client.get(ep).status_code, 200)

        # Simulate mobile last_used_at update + sync_metadata update + WAL checkpoint
        conn = database.get_db()
        try:
            conn.execute(
                """
                INSERT INTO mobile_session_tokens
                    (id, user_id, token_hash, device_name, created_at, expires_at, last_used_at)
                VALUES ('tok-1', ?, 'h-1', 'Phone', '2026-12-01', '2027-01-01', '2026-12-01')
                """,
                (self.user_a,),
            )
            conn.execute("UPDATE mobile_session_tokens SET last_used_at = '2026-12-13T10:00:00+00:00' WHERE id = 'tok-1'")
            conn.execute(
                "INSERT OR REPLACE INTO sync_metadata (key, value) VALUES (?, ?)",
                (f"{self.user_a}:last_sync_time", "2026-12-13 10:00:00"),
            )
            conn.commit()
        finally:
            conn.close()
        database.checkpoint_wal()

        # ALL 4 financial caches MUST still hit with 0 rebuilds!
        for ep in ("/api/allocation_accounts", "/api/allocation_history", "/api/monthly_analysis", "/api/reimbursement_summary"):
            with self.assertLogs("meowbillion.perf", level="INFO") as captured:
                res = self.client.get(ep)
            self.assertEqual(res.status_code, 200)
            log_line = captured.output[-1]
            self.assertIn("cache_hit=1 ", log_line, f"{ep} was invalidated by non-financial write: {log_line}")
            self.assertIn("cache_miss=0 ", log_line, f"{ep} rebuilt after non-financial write: {log_line}")

    def test_domain_isolation_ledger_write_preserves_portfolio_cache_and_vice_versa(self):
        conn = database.get_db()
        try:
            conn.execute("UPDATE transactions SET reviewed = 0 WHERE transaction_id = 'tx-a3'")
            conn.commit()
        finally:
            conn.close()

        self._login(self.user_a)
        for ep in ("/api/allocation_accounts", "/api/monthly_analysis", "/api/reimbursement_summary"):
            self.assertEqual(self.client.get(ep).status_code, 200)

        # Mutate ledger (update transaction category) -> portfolio cache MUST stay warm!
        self.assertEqual(
            self.client.post(
                "/api/update_transaction",
                json={"transaction_id": "tx-a3", "type": "Other"},
            ).status_code,
            200,
        )
        with self.assertLogs("meowbillion.perf", level="INFO") as captured:
            self.assertEqual(self.client.get("/api/allocation_accounts").status_code, 200)
        self.assertIn("cache_hit=1 ", captured.output[-1])
        self.assertIn("cache_miss=0 ", captured.output[-1])
        # Meanwhile ledger cache MUST have invalidated and recomputed!
        with self.assertLogs("meowbillion.perf", level="INFO") as captured:
            self.assertEqual(self.client.get("/api/monthly_analysis").status_code, 200)
        self.assertIn("cache_miss=1 ", captured.output[-1])

        # Re-warm monthly_analysis, then mutate portfolio (manual asset) -> ledger cache MUST stay warm!
        self.assertEqual(self.client.get("/api/monthly_analysis").status_code, 200)
        self.assertEqual(
            self.client.post(
                "/api/manual_assets",
                json={"asset_id": "home-1", "name": "Home", "value": 500000, "percentages": {"Real Estate": 100}},
            ).status_code,
            200,
        )
        with self.assertLogs("meowbillion.perf", level="INFO") as captured:
            self.assertEqual(self.client.get("/api/monthly_analysis").status_code, 200)
        self.assertIn("cache_hit=1 ", captured.output[-1])
        self.assertIn("cache_miss=0 ", captured.output[-1])

    def test_db_file_replacement_restore_auto_invalidates_cache(self):
        self._login(self.user_a)
        self.assertEqual(self.client.get("/api/reimbursement_summary").get_json()["to_be_reimbursed"], 120.0)

        # Simulate atomic backup restore replacing finance.db with a new file/inode
        restored_path = os.path.join(self.tmpdir.name, "restored.db")
        src = sqlite3.connect(database.DB_FILE)
        dst = sqlite3.connect(restored_path)
        try:
            src.backup(dst)
            # Clear reimbursement in the restored backup WITHOUT bumping version higher than current
            dst.execute("DELETE FROM transactions WHERE transaction_id = 'tx-a1'")
            dst.execute("UPDATE user_data_versions SET ledger_version = 0 WHERE user_id = ?", (self.user_a,))
            dst.commit()
        finally:
            dst.close()
            src.close()
        os.replace(restored_path, database.DB_FILE)

        # Even with identical version number, new file inode MUST invalidate old cache!
        self.assertEqual(self.client.get("/api/reimbursement_summary").get_json()["to_be_reimbursed"], 0.0)

    def test_mutating_api_invalidates_only_acting_user_without_recomputing_on_write(self):
        self._login(self.user_a)
        self.assertEqual(self.client.get("/api/reimbursement_summary").get_json()["to_be_reimbursed"], 120.0)
        self._login(self.user_b)
        self.assertEqual(self.client.get("/api/reimbursement_summary").get_json()["to_be_reimbursed"], 500.0)

        # User A creates a new reimbursement transaction via API
        self._login(self.user_a)
        create_res = self.client.post(
            "/api/create_manual_transaction",
            json={
                "date": "2026-12-10",
                "merchant": "Client Lunch",
                "amount": 55.0,
                "direction": "outflow",
                "type": "Food",
                "is_reimbursement": True,
            },
        )
        self.assertEqual(create_res.status_code, 200)

        # Cache-Aside: User A's ledger version bumped so old reimbursement_summary is now stale/missing
        self.assertIs(app_cache.get(self.user_a, "reimbursement_summary", deps=("ledger",)), app_cache._MISSING)
        # User A's next read reflects updated amount
        self.assertEqual(self.client.get("/api/reimbursement_summary").get_json()["to_be_reimbursed"], 175.0)

        # User B's cached value remains isolated and warm (hit without rebuild)
        self._login(self.user_b)
        with self.assertLogs("meowbillion.perf", level="INFO") as captured:
            self.assertEqual(self.client.get("/api/reimbursement_summary").get_json()["to_be_reimbursed"], 500.0)
        self.assertIn("cache_hit=1 ", captured.output[-1])
        self.assertIn("cache_miss=0 ", captured.output[-1])

    def test_external_db_edit_auto_invalidates_cache_via_file_fingerprint(self):
        self._login(self.user_a)
        self.assertEqual(self.client.get("/api/reimbursement_summary").get_json()["to_be_reimbursed"], 120.0)

        # Modify DB directly out-of-band (bypassing Flask routes and app_cache.invalidate_user)
        conn = sqlite3.connect(database.DB_FILE)
        try:
            conn.execute(
                """
                INSERT INTO transactions
                    (transaction_id, user_id, date, merchant, amount, direction, account_name, type, ipay, pending, reviewed, is_reimbursement)
                VALUES ('tx-ext', ?, '2026-12-11', 'External Taxi', 45.0, 'outflow', 'acc-a', 'Travel', -45.0, 0, 1, 1)
                """,
                (self.user_a,),
            )
            conn.commit()
        finally:
            conn.close()

        self.assertEqual(self.client.get("/api/reimbursement_summary").get_json()["to_be_reimbursed"], 165.0)

    def test_external_db_edit_during_cache_build_does_not_publish_stale_value(self):
        # Simulate external DB modification happening *between* fp_before and fp_after.
        def racy_builder():
            time.sleep(0.015)  # advance past coarse filesystem mtime tick
            conn = sqlite3.connect(database.DB_FILE)
            try:
                conn.execute(
                    """
                    INSERT INTO transactions
                        (transaction_id, user_id, date, merchant, amount, direction, account_name, type, ipay, pending, reviewed, is_reimbursement)
                    VALUES ('tx-race', ?, '2026-12-12', 'Race Expense', 75.0, 'outflow', 'acc-a', 'Travel', -75.0, 0, 1, 1)
                    """,
                    (self.user_a,),
                )
                conn.commit()
            finally:
                conn.close()
            return {"to_be_reimbursed": 120.0}  # stale snapshot computed before external write

        val = app_cache.get_or_set(self.user_a, "reimbursement_summary", racy_builder, deps=("ledger",))
        self.assertEqual(val["to_be_reimbursed"], 120.0)
        # Because ledger_version changed during build, stale value MUST NOT be stored in cache
        self.assertIs(app_cache.get(self.user_a, "reimbursement_summary", deps=("ledger",)), app_cache._MISSING)
        # Subsequent real endpoint read sees the fresh DB total (120 + 75 = 195)
        self._login(self.user_a)
        self.assertEqual(self.client.get("/api/reimbursement_summary").get_json()["to_be_reimbursed"], 195.0)

    def test_background_warmup_populates_caches_outside_request_context(self):
        server.warm_overview_caches([self.user_a])
        self._login(self.user_a)

        for ep in ("/api/allocation_accounts", "/api/allocation_history", "/api/monthly_analysis", "/api/reimbursement_summary"):
            with self.assertLogs("meowbillion.perf", level="INFO") as captured:
                self.assertEqual(self.client.get(ep).status_code, 200)
            log_line = captured.output[-1]
            self.assertIn("cache_hit=1 ", log_line, f"Pre-warmed {ep} missed cache: {log_line}")
            self.assertIn("cache_miss=0 ", log_line, f"Pre-warmed {ep} rebuilt: {log_line}")

    def test_current_month_only_monthly_analysis_matches_full_payload(self):
        # Add edge-case categories (Mortgage, Tax, Rentals, Internal Transfer, Pending)
        conn = database.get_db()
        try:
            conn.execute(
                """
                INSERT INTO transactions
                    (transaction_id, user_id, date, merchant, amount, direction, account_name, type, ipay, pending, reviewed, is_reimbursement)
                VALUES
                    ('tx-mort', ?, '2026-12-08', 'Mortgage Co', 1000.0, 'outflow', 'acc-a', 'Mortgage', -1000.0, 0, 1, 0),
                    ('tx-tax', ?, '2026-12-09', 'IRS', 250.0, 'outflow', 'acc-a', 'Tax', -250.0, 0, 1, 0),
                    ('tx-rent', ?, '2026-12-10', 'Rental Repair', 300.0, 'outflow', 'acc-a', 'Rentals', -300.0, 0, 1, 0),
                    ('tx-xfer', ?, '2026-12-11', 'Transfer', 500.0, 'outflow', 'acc-a', 'Internal Transfer', -500.0, 0, 1, 0),
                    ('tx-pend', ?, '2026-12-12', 'Pending Coffee', 15.0, 'outflow', 'acc-a', 'Food', -15.0, 1, 0, 0)
                """,
                (self.user_a, self.user_a, self.user_a, self.user_a, self.user_a),
            )
            conn.commit()
        finally:
            conn.close()
        app_cache.clear_all()

        self._login(self.user_a)
        # 1. Cold summary (monthly_analysis full cache NOT populated yet)
        cold_summary = self.client.get("/api/monthly_analysis?current_month_only=1&month=2026-12").get_json()
        # 2. Populate full monthly_analysis cache
        full = self.client.get("/api/monthly_analysis").get_json()
        # 3. Warm full-cache summary hit
        warm_summary = self.client.get("/api/monthly_analysis?current_month_only=1&month=2026-12").get_json()

        self.assertTrue(cold_summary["summary_only"])
        self.assertTrue(warm_summary["summary_only"])
        self.assertEqual(len(cold_summary["months"]), 1)
        full_dec = next(row for row in full["months"] if row["month"] == "2026-12")
        self.assertEqual(cold_summary["months"][0], full_dec)
        self.assertEqual(warm_summary["months"][0], full_dec)
        self.assertEqual(cold_summary, warm_summary)

    def test_current_month_only_with_zero_transactions_matches_between_cold_and_warm_cache(self):
        self._login(self.user_a)
        app_cache.clear_all()

        # Cold summary for a month with zero transactions (e.g., start of next month)
        cold_empty = self.client.get("/api/monthly_analysis?current_month_only=1&month=2027-01").get_json()
        # Populate full cache (only has 2026-12)
        self.assertEqual(self.client.get("/api/monthly_analysis").status_code, 200)
        # Warm full-cache hit for the same zero-transaction month
        warm_empty = self.client.get("/api/monthly_analysis?current_month_only=1&month=2027-01").get_json()

        expected_row = {
            "month": "2027-01",
            "income": 0.0,
            "expense": 0.0,
            "expense_ex_mortgage": 0.0,
            "living_expense": 0.0,
            "net_savings": 0.0,
            "savings_rate": 0.0,
        }
        expected = {"months": [expected_row], "recent_months": [expected_row], "summary_only": True}
        self.assertEqual(cold_empty, expected)
        self.assertEqual(warm_empty, expected)

    def test_reimbursement_partial_index_and_consistent_es_module_versions(self):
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
        self.assertIn("idx_transactions_user_reimbursement", indexes)

        html = (ROOT / "index.html").read_text(encoding="utf-8")
        match = re.search(r'src="app\.js\?v=([^"]+)"', html)
        self.assertIsNotNone(match, "index.html must load versioned app.js")
        version = match.group(1)

        js_files = [ROOT / "app.js", *sorted((ROOT / "modules").glob("*.js"))]
        specifier_pattern = re.compile(r"""(?:from\s+|import\s*\(\s*)['"](\.\.?/[^'"]+\.js(?:\?v=[^'"]+)?)['"]""")
        for js_file in js_files:
            content = js_file.read_text(encoding="utf-8")
            for spec in specifier_pattern.findall(content):
                self.assertTrue(
                    spec.endswith(f"?v={version}"),
                    f"{js_file.name} import '{spec}' must end with ?v={version} to share module instances and immutable cache",
                )


if __name__ == "__main__":
    unittest.main()
