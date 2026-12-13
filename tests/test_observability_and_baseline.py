import os
import tempfile
import unittest

import auth
import cache as app_cache
import database
import perf
from server import app


class ObservabilityAndBaselineTests(unittest.TestCase):
    def setUp(self):
        self.original_db = database.DB_FILE
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        database.DB_FILE = os.path.join(self.tmpdir.name, "finance.db")
        app_cache.clear_all()
        database.init_db()
        app.config.update(TESTING=True, SECRET_KEY="test-observability")
        self.client = app.test_client()
        conn = database.get_db()
        try:
            self.user_id = auth.create_user(conn, "secret.user@example.com", "password123", "Secret Name", "admin")
            conn.execute(
                """
                INSERT INTO accounts (account_id, user_id, name, type, subtype, balance_current, institution_name, active)
                VALUES
                    ('chk-1', ?, 'Checking', 'depository', 'checking', 2500.50, 'Bank A', 1),
                    ('cc-1', ?, 'Card', 'credit', 'credit card', 500.25, 'Bank B', 1)
                """,
                (self.user_id, self.user_id),
            )
            conn.execute(
                """
                INSERT INTO transactions
                    (transaction_id, user_id, date, merchant, amount, direction, account_name, type, ipay, pending, reviewed, is_reimbursement)
                VALUES
                    ('t1', ?, '2026-12-01', 'SuperSecretMerchantXYZ', 4321.99, 'inflow', 'chk-1', 'Income', 4321.99, 0, 1, 0),
                    ('t2', ?, '2026-12-03', 'PrivateClinicABC', 321.50, 'outflow', 'cc-1', 'Health', -321.50, 0, 1, 0),
                    ('t3', ?, '2026-12-04', 'WorkFlightReimb', 199.75, 'outflow', 'cc-1', 'Travel', -199.75, 0, 1, 1)
                """,
                (self.user_id, self.user_id, self.user_id),
            )
            conn.commit()
        finally:
            conn.close()
        app_cache.clear_all()

    def tearDown(self):
        app_cache.clear_all()
        database.DB_FILE = self.original_db
        self.tmpdir.cleanup()

    def test_perf_log_records_metrics_tracing_headers_and_redacts_sensitive_data(self):
        login_res = self.client.post(
            "/api/auth/mobile/login",
            json={"email": "secret.user@example.com", "password": "password123", "device_name": "TestPhone"},
        )
        token = login_res.get_json()["access_token"]
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept-Encoding": "gzip",
            "X-Dashboard-Load-Id": "load99ab",
            "X-Request-Id": "req11cd",
            "X-Request-Attempt": "2",
        }

        with self.assertLogs("meowbillion.perf", level="INFO") as captured:
            res = self.client.get(
                "/api/transactions?query=SuperSecretMerchantXYZ&reviewed_filter=all",
                headers=headers,
            )
        self.assertEqual(res.status_code, 200)
        log_line = captured.output[-1]

        for field in (
            "[perf]",
            "method=GET",
            "path=/api/transactions",
            "status=200",
            "dur_ms=",
            "db_conn=",
            "sql_n=",
            "sql_ms=",
            "cache_hit=",
            "cache_miss=",
            "build_ms=",
            "sf_wait_ms=",
            "bytes=",
            "gzip_ms=",
            "load_id=load99ab",
            "req_id=req11cd",
            "attempt=2",
        ):
            self.assertIn(field, log_line)
        self.assertNotIn("sql_n=0 ", log_line)

        # Must never log sensitive data (tokens, merchants, amounts, emails, query strings)
        for sensitive in (
            token,
            "SuperSecretMerchantXYZ",
            "PrivateClinicABC",
            "4321.99",
            "secret.user@example.com",
            "query=",
        ):
            self.assertNotIn(sensitive, log_line)

    def test_unsafe_trace_headers_are_sanitized(self):
        self.assertEqual(perf.sanitize_trace_header("bad\nline injection"), "-")
        with self.client.session_transaction() as sess:
            sess["user_id"] = self.user_id

        with self.assertLogs("meowbillion.perf", level="INFO") as captured:
            res = self.client.get(
                "/api/reimbursement_summary",
                headers={
                    "X-Dashboard-Load-Id": "bad space injection",
                    "X-Request-Id": "a" * 100,
                    "X-Request-Attempt": "1;DROP TABLE",
                },
            )
        self.assertEqual(res.status_code, 200)
        log_line = captured.output[-1]
        self.assertIn("load_id=-", log_line)
        self.assertIn("req_id=-", log_line)
        self.assertIn("attempt=-", log_line)
        self.assertNotIn("injection", log_line)

    def test_financial_calculation_regression_baseline(self):
        with self.client.session_transaction() as sess:
            sess["user_id"] = self.user_id

        alloc = self.client.get("/api/allocation_accounts").get_json()
        self.assertAlmostEqual(alloc["asset_total"], 2500.50, places=2)
        self.assertAlmostEqual(alloc["liabilities"], 500.25, places=2)
        self.assertAlmostEqual(alloc["net_worth"], 2000.25, places=2)
        self.assertAlmostEqual(alloc["totals"]["Cash"], 2500.50, places=2)

        monthly = self.client.get("/api/monthly_analysis").get_json()
        dec = next(row for row in monthly["months"] if row["month"] == "2026-12")
        self.assertAlmostEqual(dec["income"], 4321.99, places=2)
        self.assertAlmostEqual(dec["expense"], 321.50, places=2)
        self.assertAlmostEqual(dec["net_savings"], 4000.49, places=2)

        reimb = self.client.get("/api/reimbursement_summary").get_json()
        self.assertAlmostEqual(reimb["to_be_reimbursed"], 199.75, places=2)


if __name__ == "__main__":
    unittest.main()
